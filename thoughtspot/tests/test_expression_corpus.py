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
"""The specification's own expression corpus, run against this translator.

`ossie/compliance/expressions/` holds 66 expressions that must parse and 25
that must be rejected. `ossie/validation/validate.py` calls the second file
"the must-reject list for a parser". No converter read either file before
this test.

Both halves matter, and the second is the one nothing else here covers. Every
other test in this suite asks whether a valid input produces the right output.
A translator that accepts too much is wrong in a way none of them can see, and
two expressions from `invalid.txt` are accepted today.

Nothing wrong is pinned as expected. That is how `nullif` survived: ten tests
asserted it as the correct output, so the suite agreed with the defect. Here a
known-wrong result is `xfail(strict=True)`, which asserts what SHOULD happen
and is expected to fail. When the translator is fixed the test passes
unexpectedly, pytest reports XPASS as a failure, and the pin has to be updated
in the commit that earned it. A wrong answer cannot quietly become the
expectation.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ossie_thoughtspot.issues import IssueLog
from ossie_thoughtspot.ossie_to_thoughtspot import _translate_ansi_sql

CORPUS = Path(__file__).resolve().parents[2] / "ossie" / "compliance" / "expressions"

#: Of the 66 valid expressions, the ones that translate correctly today. The
#: rest are refused, which is honest but incomplete; widening the translator
#: moves them here.
TRANSLATES_CORRECTLY = (
    "SUM(amount)",
    "COUNT(DISTINCT customer_id)",
    '"Order Date"',
    '"say ""hi"""',
    "dataset.field",
    "date",
    "first",
)

#: Valid expressions that translate to the WRONG THING rather than being
#: refused. `_SQL_REFERENCE_RE` matches any bare identifier and makes it a
#: column reference, without asking whether it is a column at all. So the
#: nullary function `CURRENT_DATE` and the null literal `NULL` become
#: references to columns of those names, which do not exist.
#:
#: Note `CURRENT_DATE()` with parentheses is correctly refused. The spelling
#: without them is the one that goes wrong, which is why a scan for unsupported
#: FUNCTIONS would not have found this.
WRONGLY_A_COLUMN_REFERENCE = ("CURRENT_DATE", "CURRENT_TIMESTAMP", "NULL")

#: From `invalid.txt`. A bare `DISTINCT` with no operand is malformed, and both
#: are converted into a reference to a column named DISTINCT.
WRONGLY_ACCEPTED = ("SUM(DISTINCT)", "COUNT(DISTINCT)")


def _load(name: str) -> list[str]:
    return [
        line.strip()
        for line in (CORPUS / name).read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _require_corpus() -> None:
    if not CORPUS.is_dir():
        pytest.skip(f"ossie submodule not initialised: {CORPUS} not found")


def _translate(expr: str) -> str | None:
    """`expr` as a ThoughtSpot formula, or None when the translator refuses it."""
    log = IssueLog()
    try:
        return _translate_ansi_sql(
            expr,
            lambda key: (
                (key.split(".")[0].upper(), key.split(".")[-1])
                if "." in key
                else ("D", key)
            ),
            log,
            object_ref="metric:probe",
        )
    except Exception:  # a crash is a refusal for this test's purposes
        return None


def test_the_corpus_is_present_and_the_expected_size():
    """Guards every test below, which iterate over the corpus and would pass
    vacuously against an empty or missing one."""
    _require_corpus()
    assert len(_load("valid.txt")) == 66
    assert len(_load("invalid.txt")) == 25


@pytest.mark.parametrize("expr", TRANSLATES_CORRECTLY)
def test_what_translates_today_keeps_translating(expr):
    _require_corpus()
    assert expr in _load("valid.txt"), "pinned expression is no longer in the corpus"
    assert _translate(expr) is not None


def test_the_rest_of_the_valid_corpus_is_refused_not_mistranslated():
    """A refusal is a declared loss; a wrong formula is a wrong number.

    This asserts the shape of the current gap rather than its size: whatever
    the translator cannot do, it says so. The exceptions are listed above and
    carry their own failing tests.
    """
    _require_corpus()
    known = set(TRANSLATES_CORRECTLY) | set(WRONGLY_A_COLUMN_REFERENCE)
    unexpected = [
        expr for expr in _load("valid.txt")
        if expr not in known and _translate(expr) is not None
    ]
    assert not unexpected, (
        "newly translating, which is good -- move these into "
        f"TRANSLATES_CORRECTLY once checked: {unexpected}"
    )


@pytest.mark.xfail(
    strict=True,
    reason="a literal or nullary function is read as a column reference; "
           "fixed when the translator can tell them apart",
)
@pytest.mark.parametrize("expr", WRONGLY_A_COLUMN_REFERENCE)
def test_a_literal_or_nullary_function_is_not_a_column_reference(expr):
    _require_corpus()
    out = _translate(expr)
    assert out is None or "::" not in out, f"{expr!r} became {out!r}"


@pytest.mark.parametrize(
    "expr",
    [
        pytest.param(
            e,
            marks=pytest.mark.xfail(
                strict=True,
                reason="malformed aggregate accepted: bare DISTINCT read as a column",
            ),
        )
        if e in WRONGLY_ACCEPTED
        else e
        for e in _load("invalid.txt")
    ]
    if CORPUS.is_dir()
    else [],
)
def test_every_invalid_expression_is_refused(expr):
    _require_corpus()
    assert _translate(expr) is None, f"{expr!r} was accepted"
