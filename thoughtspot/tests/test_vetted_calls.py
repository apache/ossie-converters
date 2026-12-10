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
"""Each vetted catalog row, pinned as it was when it was vetted.

`portable._VETTED_CALLS` lists the call rows a parsed expression may be lowered
through. Vetting judged a row's template and its NULL behaviour, so the
judgement holds only while the row is unchanged. A catalog edit to a vetted
row therefore fails here, and the fix is to re-check the row and then move the
pin, in the same commit. Without this, the next `nullif` would arrive as a
template edit to a row everyone believes was checked.

A row that is not vetted needs nothing: it is refused, so the catalog can grow
freely and nothing here goes stale silently. A row added to the list must be
added here too, which is the prompt to record why it is safe beside it.
"""
from __future__ import annotations

from ossie_thoughtspot.expressions._types import Classification
from ossie_thoughtspot.expressions.catalog import CATALOG
from ossie_thoughtspot.expressions.portable import _VETTED_CALLS

D, P = Classification.DIRECT, Classification.PASSTHROUGH

#: catalog key -> (classification, template) as vetted. Reasons are recorded
#: beside `_VETTED_CALLS` in portable.py.
VETTED_AS = {
    "ABS(x)": (D, "abs ( {0} )"),
    "APPROX_COUNT_DISTINCT(expr)": (P, "APPROX_COUNT_DISTINCT({0})"),
    "AVG(expr)": (D, "average ( {0} )"),
    "COALESCE(expr1, expr2, ...)": (D, "ifnull ( {0} , {1} )"),
    "COUNT(expr)": (D, "count ( {0} )"),
    "LOWER(str)": (P, "LOWER({0})"),
    "MAX(expr)": (D, "max ( {0} )"),
    "MEDIAN(expr)": (D, "median ( {0} )"),
    "MIN(expr)": (D, "min ( {0} )"),
    "NULLIF(expr1, expr2)": (D, "if ( {0} = {1} ) then null else {0}"),
    "NVL2(expr, not_null_result, null_result)": (
        D, "if ( not ( isnull ( {0} ) ) ) then {1} else {2}"),
    "NULLIFZERO(expr)": (D, "if ( {0} = 0 ) then null else {0}"),
    "STDDEV(expr)": (D, "stddev ( {0} )"),
    "STDDEV_POP(expr)": (P, "STDDEV_POP({0})"),
    "STDDEV_SAMP(expr)": (D, "stddev ( {0} )"),
    "SUM(expr)": (D, "sum ( {0} )"),
    "UPPER(str)": (P, "UPPER({0})"),
    "VARIANCE(expr)": (D, "variance ( {0} )"),
    "VAR_POP(expr)": (P, "VAR_POP({0})"),
    "VAR_SAMP(expr)": (D, "variance ( {0} )"),
    "ZEROIFNULL(expr)": (D, "ifnull ( {0} , 0 )"),
}

#: Rows whose template is wrong for a general input, handled by bespoke code in
#: portable.py instead. Vetting one would bypass that code silently.
NEVER_VETTED = {
    "ROUND(x, d)": "copies the digit count; ThoughtSpot's argument is an increment",
    "%": "mod ( ) rejects a DOUBLE operand at import",
    "MOD(x, y)": "mod ( ) rejects a DOUBLE operand at import",
}


def test_the_vetted_list_and_its_pins_agree():
    assert set(_VETTED_CALLS) == set(VETTED_AS), (
        "a row was vetted or un-vetted without its pin: "
        f"only listed {sorted(set(_VETTED_CALLS) - set(VETTED_AS))}, "
        f"only pinned {sorted(set(VETTED_AS) - set(_VETTED_CALLS))}"
    )


def test_every_vetted_row_still_exists():
    # A renamed key is refused rather than mistranslated, but it is a silent
    # loss of coverage, so it fails here instead.
    assert sorted(k for k in _VETTED_CALLS if k not in CATALOG) == []


def test_no_vetted_row_has_changed_since_it_was_vetted():
    changed = {
        key: (CATALOG[key].classification, CATALOG[key].template)
        for key, pinned in VETTED_AS.items()
        if key in CATALOG
        and (CATALOG[key].classification, CATALOG[key].template) != pinned
    }
    assert not changed, (
        "re-check these rows' template and NULL behaviour, then move the pin: "
        f"{changed}"
    )


def test_rows_with_bespoke_handling_are_never_vetted():
    assert sorted(set(_VETTED_CALLS) & set(NEVER_VETTED)) == []


def test_every_vetted_call_lowers():
    # The list above says a row may be reached; this says it is. VAR_POP and
    # APPROX_COUNT_DISTINCT were listed and unreachable, because sqlglot names
    # their nodes VARIANCE_POP and APPROX_DISTINCT.
    import re

    from ossie_thoughtspot.expressions.portable import lower_portable
    from ossie_thoughtspot.issues import IssueLog

    def resolve(name):
        return ("D", name)

    for key in sorted(_VETTED_CALLS):
        name, inner = re.match(r"^(\w+)\s*\((.*)\)$", key).groups()
        arity = len([a for a in inner.split(",") if a.strip() and a.strip() != "..."])
        args = ", ".join(f"c{i}" for i in range(max(arity, 1)))
        assert lower_portable(f"{name}({args})", resolve, IssueLog(), object_ref="t") is not None, key
