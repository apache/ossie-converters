# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Reordering a document's arrays does not change the conversion.

The README says that datasets, fields, metrics and relationships are processed in name order.
Each test model and each upstream document that converts is converted again with those arrays
shuffled, and must give the same DDL and the same warnings.
"""

import copy
import random
import re
import zlib
from pathlib import Path

import pytest
import yaml
from test_convert import case_twins
from test_examples import EXPECTED, OSSIE

from ossie_phoenixai import WarningCode, convert_ossie_to_phoenixai

FIXTURES = Path(__file__).parent / "fixtures"
# Shuffles per document. Each conversion runs the Ossie validator, so the test stays small.
SHUFFLES = 2

DOCUMENTS = {
    **{f"fixtures/{path.name}": path for path in sorted(FIXTURES.glob("*.yaml"))},
    **{name: OSSIE / name for name, expected in EXPECTED.items() if isinstance(expected, list)},
}

_NAMED = ("datasets", "fields", "metrics", "relationships")


def _convert(document):
    text = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    return convert_ossie_to_phoenixai(text, database="osi_base", view_database="osi_views")


def _shuffle(document, rng):
    """Shuffle every array the README says is read in name order."""
    for name in ("datasets", "metrics", "relationships"):
        rng.shuffle(document.get(name) or [])
    for dataset in document["datasets"]:
        rng.shuffle(dataset.get("fields") or [])
        rng.shuffle(dataset.get("metrics") or [])


def _named_path(document, path):
    """A warning's path with each array index replaced by the element's name, so the same
    element has the same path in both orders: `datasets[1].fields[0]` -> `datasets[t].fields[a]`.
    """
    parts, element = [], document
    for part in path.split("."):
        match = re.fullmatch(r"(\w+)\[(\d+)\]", part)
        if match and match.group(1) in _NAMED:
            element = element[match.group(1)][int(match.group(2))]
            part = f"{match.group(1)}[{element['name']}]"
        parts.append(part)
    return ".".join(parts)


def _warnings(document, result):
    """The warnings, by element name. NONPORTABLE_EXTENSION_IGNORED warnings come first, in
    document order (the converter walks the document for them), so they are compared as a
    multiset; every other warning is made in name order, so their order is compared too."""
    named = [(w.code, _named_path(document, w.path), w.message) for w in result.warnings]
    extensions = [w for w in named if w[0] == WarningCode.NONPORTABLE_EXTENSION_IGNORED]
    return sorted(extensions), [w for w in named if w not in extensions]


def _assert_same_conversion(document, shuffled):
    expected, result = _convert(document), _convert(shuffled)
    assert result.sql == expected.sql
    assert _warnings(shuffled, result) == _warnings(document, expected)


@pytest.mark.parametrize("name", sorted(DOCUMENTS))
@pytest.mark.rule("det.order")
def test_reordering_the_arrays_does_not_change_the_conversion(name):
    document = yaml.safe_load(DOCUMENTS[name].read_text(encoding="utf-8"))
    expected = _convert(document)
    for shuffle in range(SHUFFLES):
        shuffled = copy.deepcopy(document)
        _shuffle(shuffled, random.Random(zlib.crc32(name.encode()) + shuffle))
        result = _convert(shuffled)
        assert result.sql == expected.sql
        assert _warnings(shuffled, result) == _warnings(document, expected)


@pytest.mark.rule("det.order", "names.fold")
def test_names_that_fold_alike_are_ordered_as_written():
    document = case_twins()
    for seed in range(SHUFFLES):
        shuffled = copy.deepcopy(document)
        _shuffle(shuffled, random.Random(seed))
        _assert_same_conversion(document, shuffled)


@pytest.mark.rule("det.order", "desc.extensions-warned")
def test_extension_warnings_follow_the_document_order():
    extensions = [{"vendor_name": "X", "data": {}}]
    document = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [
            {
                "name": "t",
                "source": "db.t",
                "fields": [
                    {"name": n, "expression": {"sql": n}, "nonportable_extensions": extensions}
                    for n in ("a", "b")
                ],
            }
        ],
    }
    reversed_ = copy.deepcopy(document)
    reversed_["datasets"][0]["fields"].reverse()
    paths = [_named_path(reversed_, w.path) for w in _convert(reversed_).warnings]
    assert paths == [
        "datasets[t].fields[b].nonportable_extensions",
        "datasets[t].fields[a].nonportable_extensions",
    ]
    _assert_same_conversion(document, reversed_)
