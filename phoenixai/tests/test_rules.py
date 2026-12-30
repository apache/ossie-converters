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

"""RULES.md is the registry of the converter's rules; every rule must be covered by a test.

A model or derived rule needs a `rule` test (behavior or invariant); a golden or another `shape`
test does not count for it. A convention needs either. Every test covers a rule or is `meta`.
"""

import re
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import COVERAGE, NOTES

TESTS = Path(__file__).parent
REGISTRY = TESTS.parent / "RULES.md"
_SECTIONS = {
    "Principles": "principle",
    "Model": "model",
    "Platform constraints": "platform",
    "Derived rules": "derived",
    "Conventions": "convention",
}
_ROW = re.compile(r"^\| `([^`]+)` \| ([^|]*?) \| ([^|]*?) \| (.+) \|$")


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str
    sources: tuple[str, ...]
    coverage: str
    statement: str


def read_registry(text: str) -> dict[str, Rule]:
    """The rows of the registry tables whose first cell is an ID in backquotes."""
    rules: dict[str, Rule] = {}
    kind = None
    for line in text.splitlines():
        if line.startswith("## "):
            kind = _SECTIONS.get(line[3:].strip())
        match = _ROW.match(line)
        if match and kind:
            rule_id, sources, coverage, statement = match.groups()
            assert rule_id not in rules, f"{rule_id} is registered twice"
            rules[rule_id] = Rule(
                rule_id,
                kind,
                tuple(s.strip() for s in sources.split(",") if s.strip() not in ("", "-")),
                coverage.strip(),
                statement,
            )
    return rules


RULES = read_registry(REGISTRY.read_text(encoding="utf-8"))


@pytest.mark.meta
def test_the_registry_is_well_formed():
    by_kind = {kind: [r for r in RULES.values() if r.kind == kind] for kind in _SECTIONS.values()}
    assert [r.id for r in by_kind["principle"]] == ["P1", "P2", "P3", "P4", "P5"]
    assert [r.id for r in by_kind["model"]] == ["M1", "M2", "M3", "M4", "M5"]
    assert by_kind["platform"] and by_kind["derived"] and by_kind["convention"]
    for rule in RULES.values():
        if rule.kind in ("principle", "platform"):
            assert rule.sources == () and rule.coverage == "-", rule.id
        elif rule.kind == "convention":
            assert rule.sources == () and rule.coverage == "tests", rule.id
        else:
            assert rule.coverage in ("tests", "external"), rule.id
            # A rule cites the principle that forces it; a derived rule may also cite the model
            # rules and platform constraints it follows from.
            assert any(RULES[s].kind == "principle" for s in rule.sources if s in RULES), rule.id
            allowed = ("principle",) if rule.kind == "model" else ("principle", "model", "platform")
            assert all(s in RULES and RULES[s].kind in allowed for s in rule.sources), rule.id


@pytest.mark.meta
def test_every_rule_is_covered_and_every_test_covers_a_rule(request):
    coverage = request.config.stash[COVERAGE]
    collected = {c.path for c in coverage.values()}
    if collected != {str(path) for path in TESTS.glob("test_*.py")}:
        pytest.skip("the rule check needs every test file collected")
    problems, notes = [], []
    checked = {r.id for r in RULES.values() if r.kind not in ("principle", "platform")}
    for node, test in coverage.items():
        for rule_id in test.rules + test.shapes:
            if rule_id not in checked:
                problems.append(f"{node}: '{rule_id}' is not a rule of RULES.md")
        if not (test.rules or test.shapes or test.meta):
            problems.append(f"{node}: covers no rule and is not marked meta")
    for rule in RULES.values():
        if rule.kind in ("principle", "platform"):
            continue
        behavior = [n for n, t in coverage.items() if rule.id in t.rules]
        shape = [n for n, t in coverage.items() if rule.id in t.shapes]
        if rule.coverage == "external":
            notes.append(f"external  {rule.id}: {rule.statement}")
        if behavior or rule.coverage == "external":
            continue
        if rule.kind == "convention" and shape:
            continue
        problems.append(
            f"{rule.id} ({rule.kind}) is covered only by shape tests"
            if shape
            else f"{rule.id} ({rule.kind}) has no covering test"
        )
    request.config.stash[NOTES] = notes
    assert not problems, "\n".join(problems)
