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

"""The DDL of each test model, pinned in `tests/fixtures/expected/<name>.sql`.

The models in `tests/fixtures/` are Ossie 0.1.1 cases (keys, sales, single, window, keyless,
and two examples of Ossie 0.1.1 converters) in 0.3 form, each with a header that says what 0.3
changed, and `shop`, the running example of the README. Two more are read from the pinned
apache/ossie checkout (`UPSTREAM`). A golden holds
the warnings, as SQL comments, then the DDL.

Run with `UPDATE_GOLDEN=1` to rewrite the goldens from the current output, then review the
change with `git diff`.
"""

import os
import re
from pathlib import Path

import pytest

from ossie_phoenixai import convert_ossie_to_phoenixai

FIXTURES = Path(__file__).parent / "fixtures"
EXPECTED = FIXTURES / "expected"
OSSIE = Path(__file__).resolve().parents[2] / "ossie"
UPDATE = os.environ.get("UPDATE_GOLDEN") == "1"


def _spec_complete_example() -> str:
    """The YAML of the "Complete Example" section of core-spec/spec.md."""
    text = (OSSIE / "core-spec" / "spec.md").read_text(encoding="utf-8")
    section = text[text.index("\n## Complete Example\n") :]
    start = section.index("```yaml\n") + len("```yaml\n")
    return section[start : section.index("```\n", start)]


# Documents of the pinned apache/ossie checkout. Their sources are `<db>.public.<table>`, which
# reads as catalog `<db>`, database `public`; each is converted with the source
# `<db>.<table>`, a database and a table.
UPSTREAM = {
    "spec_complete_example": _spec_complete_example,
    "tpcds_semantic_model": lambda: (OSSIE / "examples" / "tpcds_semantic_model.yaml").read_text(
        encoding="utf-8"
    ),
}
CASES = sorted([path.stem for path in FIXTURES.glob("*.yaml")] + list(UPSTREAM))


def model_text(name: str) -> str:
    if name not in UPSTREAM:
        return (FIXTURES / f"{name}.yaml").read_text(encoding="utf-8")
    text, count = re.subn(
        r"^(\s*source: )(\w+)\.public\.(\w+)$", r"\1\2.\3", UPSTREAM[name](), flags=re.M
    )
    assert count, f"{name}: no <db>.public.<table> source to rewrite"
    return text


_LICENSE = "".join(
    f"-- {line[2:]}".rstrip() + "\n" for line in Path(__file__).read_text().splitlines()[:16]
)


def golden_text(name: str) -> str:
    result = convert_ossie_to_phoenixai(
        model_text(name),
        database="osi_base",
        view_database="osi_views",
    )
    warnings = "".join(f"-- {warning}\n" for warning in result.warnings)
    if warnings:
        warnings += "\n"
    return f"{_LICENSE}\n{warnings}{result.sql}"


@pytest.mark.meta
def test_every_fixture_has_a_golden():
    assert CASES
    assert sorted(path.stem for path in EXPECTED.glob("*.sql")) == CASES


@pytest.mark.parametrize("name", CASES)
@pytest.mark.shape(
    "conv.ddl-layout",
    "conv.description-format",
    "conv.statement-order",
    "conv.view-names",
    "conv.helper-names",
)
def test_golden(name):
    actual = golden_text(name)
    path = EXPECTED / f"{name}.sql"
    if UPDATE:
        path.write_text(actual, encoding="utf-8")
    assert actual == path.read_text(encoding="utf-8"), (
        f"{path.name} differs; run UPDATE_GOLDEN=1 uv run pytest and review the diff"
    )
