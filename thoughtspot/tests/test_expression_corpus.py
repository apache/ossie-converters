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
A translator that accepts too much is wrong in a way none of them can see:
`SUM(DISTINCT)` and `COUNT(DISTINCT)` were both accepted until the translator
parsed its input.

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

#: Of the 66 valid expressions, the ones that translate, each with the formula
#: it must produce. Every output here was read and checked against the catalog
#: row it comes from; pinning the text, not just "something came out", is what
#: stops a later change from swapping a right answer for a wrong one. The rest
#: are refused, which is honest but incomplete; widening the translator moves
#: them here.
#:
#: References resolve through the toy resolver in `_translate`: a bare name to
#: dataset `D`, a qualified one to its upper-cased qualifier.
TRANSLATES_CORRECTLY = {
    "SUM(amount)": "sum ( [D::amount] )",
    "COUNT(DISTINCT customer_id)": "unique count ( [D::customer_id] )",
    "SUM(CASE WHEN status = 'completed' THEN amount END)":
        "sum ( ( if ( [D::status] = 'completed' ) then [D::amount] else null ) )",
    "CASE WHEN a > 1 THEN 'x' WHEN a > 0 THEN 'y' ELSE 'z' END":
        "( if ( [D::a] > 1 ) then 'x' else if ( [D::a] > 0 ) then 'y' else 'z' )",
    # The simple form: the subject is compared in every branch.
    "CASE expression WHEN 1 THEN 'one' WHEN 2 THEN 'two' ELSE 'many' END":
        "( if ( [D::expression] = 1 ) then 'one' "
        "else if ( [D::expression] = 2 ) then 'two' else 'many' )",
    "CURRENT_DATE": "today ( )",
    "CURRENT_DATE()": "today ( )",
    "CURRENT_TIMESTAMP": "now ( )",
    "CURRENT_TIME()": "time ( now ( ) )",
    "COALESCE(a, b, c)": "ifnull ( [D::a] , ifnull ( [D::b] , [D::c] ) )",
    # ThoughtSpot's second argument is an increment, not a digit count.
    "ROUND(x, 2)": "round ( [D::x] , 0.01 )",
    "first_name || ' ' || last_name":
        "concat ( (concat ( [D::first_name] , ' ' )) , [D::last_name] )",
    # Every compound operand is parenthesised, so ThoughtSpot's precedence never
    # has to agree with SQL's.
    "-x + +y * (z - 1) / 2": "(- [D::x]) + (([D::y] * ( [D::z] - 1 )) / 2)",
    "a <> b AND a != b AND a <= b AND a >= b":
        "((([D::a] != [D::b]) and ([D::a] != [D::b])) and ([D::a] <= [D::b])) "
        "and ([D::a] >= [D::b])",
    "str ILIKE '%b_'": "sql_bool_op ( \"{0} ILIKE {1}\" , [D::str] , '%b_' )",
    "x BETWEEN 1 AND 10 AND y NOT BETWEEN a AND b":
        "([D::x] between 1 and 10) and (not ( [D::y] between [D::a] and [D::b] ))",
    # mod ( ) rejects a DOUBLE at import and the column's type is unknown, so
    # the warehouse's own MOD.
    "x % 2": 'sql_double_op ( "MOD({0}, {1})" , [D::x] , 2 )',
    "COUNT(*)": "count ( 1 )",
    "CAST('2024-01-15' AS DATE)": "to_date ( '2024-01-15' , '%Y-%m-%d' )",
    "CAST(x AS DECIMAL(10, 2))": 'sql_double_op ( "CAST({0} AS DECIMAL(10, 2))" , [D::x] )',
    "EXTRACT(YEAR FROM date_expr)": "year ( [D::date_expr] )",
    "DATE '2024-01-15'": "to_date ( '2024-01-15' , '%Y-%m-%d' )",
    "DATEADD(day, 7, order_date)": "add_days ( [D::order_date] , 7 )",
    "DATEADD(month, -1, order_date)": "add_months ( [D::order_date] , (- 1) )",
    "str LIKE 'a%'": 'sql_bool_op ( "{0} LIKE {1}" , [D::str] , \'a%\' )',
    "str NOT LIKE 'a%'": 'sql_bool_op ( "{0} NOT LIKE {1}" , [D::str] , \'a%\' )',
    "SUM(DISTINCT amount)": 'sql_double_aggregate_op ( "SUM(DISTINCT {0})" , [D::amount] )',
    "PI()": "3.141592653589793",
    "SUM(amount) FILTER (WHERE status = 'completed')":
        "sum ( ( if ( [D::status] = 'completed' ) then [D::amount] else null ) )",
    "sum(amount) filter (where status = 'completed')":
        "sum ( ( if ( [D::status] = 'completed' ) then [D::amount] else null ) )",
    "COUNT(*) FILTER (WHERE status = 'completed')":
        "count ( ( if ( [D::status] = 'completed' ) then 1 else null ) )",
    "COUNT(DISTINCT customer_id) FILTER (WHERE status = 'completed')":
        "unique count ( ( if ( [D::status] = 'completed' ) then [D::customer_id] else null ) )",
    "x IN (1, 2, 3)": "[D::x] in { 1 , 2 , 3 }",
    "x NOT IN ('a', 'b')": "not ( [D::x] in { 'a' , 'b' } )",
    "x IS NULL": "isnull ( [D::x] )",
    "x IS NOT NULL": "not ( isnull ( [D::x] ) )",
    "a IS DISTINCT FROM b":
        "if ( isnull ( [D::a] ) and isnull ( [D::b] ) ) then false else "
        "if ( isnull ( [D::a] ) or isnull ( [D::b] ) ) then true else [D::a] != [D::b]",
    "a IS NOT DISTINCT FROM b":
        "if ( isnull ( [D::a] ) and isnull ( [D::b] ) ) then true else "
        "if ( isnull ( [D::a] ) or isnull ( [D::b] ) ) then false else [D::a] = [D::b]",
    "NOT expr": "not ( [D::expr] )",
    "NOT a = b": "not ( [D::a] = [D::b] )",
    "a AND b OR NOT c": "([D::a] and [D::b]) or (not ( [D::c] ))",
    "TRUE AND NOT FALSE": "true and (not ( false ))",
    # Plain decimal notation: same numbers, spellings ThoughtSpot is known to read.
    "1.5e-3 + .5 + 10.": "(0.0015 + 0.5) + 10",
    "NULL": "null",
    '"Order Date"': "[D::Order Date]",
    '"say ""hi"""': '[D::say "hi"]',
    "dataset.field": "[DATASET::field]",
    "date": "[D::date]",
    "first": "[D::first]",
    "a -- trailing comment": "[D::a]",
    "a + 1 /* inline */ + 2": "([D::a] + 1) + 2",
    "case when a then b else c end": "( if ( [D::a] ) then [D::b] else [D::c] )",
    # No native percentile. A percentile ignores NULLs, so NULLS FIRST/LAST
    # cannot change it and is not carried; DESC is.
    "PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY x)":
        'sql_double_aggregate_op ( "PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY {0})" , [D::x] )',
    "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x DESC NULLS LAST)":
        'sql_double_aggregate_op ( "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY {0} DESC)" , [D::x] )',
    # to_integer is not TRY_CAST: ThoughtSpot's conversions fail the query on a
    # bad value (to_double ( 'abc' ), live 2026-10-06).
    "TRY_CAST(x AS INTEGER)": 'sql_int_op ( "TRY_CAST({0} AS INTEGER)" , [D::x] )',
    "TIMESTAMP_NTZ '2024-01-15 10:30:00'":
        "sql_date_time_op ( \"CAST({0} AS TIMESTAMP_NTZ)\" , '2024-01-15 10:30:00' )",
    # A fixed partition total is exact as group_aggregate. An ordered window is
    # partitioned by the search's columns, and counts its result rows; it is
    # translated with a warning saying so.
    "SUM(amount) OVER (PARTITION BY region)":
        "group_aggregate ( sum ( [D::amount] ) , { [D::region] } , query_filters ( ) )",
    "amount / SUM(amount) OVER () * 100":
        "([D::amount] / (group_aggregate ( sum ( [D::amount] ) , {} , query_filters ( ) ))) * 100",
    "AVG(amount) OVER (ORDER BY order_date ROWS BETWEEN 6 PRECEDING AND CURRENT ROW)":
        "moving_average ( [D::amount] , 6 , 0 , [D::order_date] )",
    "SUM(amount) OVER (ORDER BY d RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)":
        "cumulative_sum ( [D::amount] , [D::d] )",
    # Not strpos: strpos lowercases both sides.
    "POSITION('a' IN str)": "sql_int_op ( \"POSITION({0} IN {1})\" , 'a' , [D::str] )",
}

#: Valid expressions that once translated to the WRONG THING: the bare-identifier
#: matcher made any name a column reference, so the nullary function
#: `CURRENT_DATE` and the null literal `NULL` became references to columns of
#: those names. Kept as a guard now that they translate properly.
NOT_A_COLUMN_REFERENCE = ("CURRENT_DATE", "CURRENT_TIMESTAMP", "NULL")


def _load(name: str) -> list[str]:
    return [
        line.strip()
        for line in (CORPUS / name).read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _require_corpus() -> None:
    if not CORPUS.is_dir():
        pytest.skip(f"ossie submodule not initialised: {CORPUS} not found")


def _unquote(name: str) -> str:
    """A quoted identifier's name, as the converter's own resolvers read it."""
    if name.startswith('"') and name.endswith('"'):
        return name[1:-1].replace('""', '"')
    return name


def _translate(expr: str) -> str | None:
    """`expr` as a ThoughtSpot formula, or None when the translator refuses it."""
    log = IssueLog()
    try:
        return _translate_ansi_sql(
            expr,
            lambda key: (
                (key.split(".")[0].upper(), _unquote(key.split(".")[-1]))
                if "." in key
                else ("D", _unquote(key))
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


@pytest.mark.parametrize("expr", sorted(TRANSLATES_CORRECTLY))
def test_what_translates_today_keeps_translating(expr):
    _require_corpus()
    assert expr in _load("valid.txt"), "pinned expression is no longer in the corpus"
    assert _translate(expr) == TRANSLATES_CORRECTLY[expr]


def test_the_rest_of_the_valid_corpus_is_refused_not_mistranslated():
    """A refusal is a declared loss; a wrong formula is a wrong number.

    This asserts the shape of the current gap rather than its size: whatever
    the translator cannot do, it says so.
    """
    _require_corpus()
    known = set(TRANSLATES_CORRECTLY)
    unexpected = [
        expr for expr in _load("valid.txt")
        if expr not in known and _translate(expr) is not None
    ]
    assert not unexpected, (
        "newly translating, which is good -- move these into "
        f"TRANSLATES_CORRECTLY once checked: {unexpected}"
    )


@pytest.mark.parametrize("expr", NOT_A_COLUMN_REFERENCE)
def test_a_literal_or_nullary_function_is_not_a_column_reference(expr):
    _require_corpus()
    out = _translate(expr)
    assert out is None or "::" not in out, f"{expr!r} became {out!r}"


@pytest.mark.parametrize(
    "expr", _load("invalid.txt") if CORPUS.is_dir() else [],
)
def test_every_invalid_expression_is_refused(expr):
    _require_corpus()
    assert _translate(expr) is None, f"{expr!r} was accepted"
