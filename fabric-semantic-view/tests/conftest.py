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

"""Shared paths and helpers.

The Ossie schema and the TPC-DS example come from the `ossie` submodule at the
repository root. Set OSSIE_ROOT to another apache/ossie checkout to use that one;
tests that need it are skipped when neither is present.
"""

import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
OSSIE = Path(os.environ.get("OSSIE_ROOT") or ROOT.parent / "ossie")
SCHEMA_PATH = OSSIE / "core-spec" / "ossie-schema.json"
TPCDS_PATH = OSSIE / "examples" / "tpcds_semantic_model.yaml"
_HEADER_END = "# under the License.\n"


def fixture_body(path: Path) -> str:
    """A fixture's text without its ASF header and the comment lines right after it."""
    text = path.read_text(encoding="utf-8")
    marker = text.find(_HEADER_END)
    assert marker != -1, path
    lines = text[marker + len(_HEADER_END) :].splitlines(keepends=True)
    while lines and (not lines[0].strip() or lines[0].startswith("#")):
        lines.pop(0)
    return "".join(lines)


@pytest.fixture(scope="session")
def ossie_validator():
    if not SCHEMA_PATH.is_file():
        pytest.skip(f"no Ossie schema at {SCHEMA_PATH}; run git submodule update --init or set OSSIE_ROOT")
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


@pytest.fixture(scope="session")
def tpcds_text():
    if not TPCDS_PATH.is_file():
        pytest.skip(f"no TPC-DS example at {TPCDS_PATH}")
    return TPCDS_PATH.read_text(encoding="utf-8")


# What a semantic view publishes (Microsoft Learn, "Semantic view YAML syntax reference",
# ms.date 2026-10-20). Everything else is omitted with a warning, or fails.
FABRIC_ROOT = {"version", "name", "description", "datasets", "relationships", "metrics"}
FABRIC_DATASET = {"name", "source", "description"}
FABRIC_RELATIONSHIP = {"name", "from", "to", "from_columns", "to_columns"}
FABRIC_METRIC = {"name", "description", "expression"}


def assert_publishable(view: dict) -> None:
    """The export holds only constructs Fabric publishes, within Fabric's rules."""
    assert set(view) <= FABRIC_ROOT and view["version"] == "0.2.0.dev0" and view["name"]
    names = set()
    for ds in view["datasets"]:
        assert set(ds) <= FABRIC_DATASET and ds["name"] not in names
        assert len(ds["source"].split(".")) == 2
        names.add(ds["name"])
    pairs = set()
    for rel in view.get("relationships", []):
        assert set(rel) == FABRIC_RELATIONSHIP
        assert len(rel["from_columns"]) == 1 and len(rel["to_columns"]) == 1
        assert rel["from"] in names and rel["to"] in names
        pair = frozenset((rel["from"], rel["to"]))
        assert pair not in pairs
        pairs.add(pair)
    seen = set()
    for metric in view.get("metrics", []):
        assert set(metric) <= FABRIC_METRIC
        assert metric["name"].casefold() not in seen | {n.casefold() for n in names}
        seen.add(metric["name"].casefold())
        (entry,) = metric["expression"]["dialects"]
        assert entry["dialect"] == "DAX" and entry["expression"].strip()
