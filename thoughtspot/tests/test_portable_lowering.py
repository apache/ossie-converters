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
"""Cases where parsing produced a plausible formula with the wrong meaning.

Each was emitted by the first version of `expressions.portable`, and none
raised an issue: the parse succeeded, a catalog row matched, and a formula came
out. They are pinned here as refusals or as the correct output, so the wrong
answer cannot come back quietly.
"""
from __future__ import annotations

import pytest

from ossie_thoughtspot.expressions.portable import lower_portable
from ossie_thoughtspot.issues import IssueLog


def _lower(expr: str) -> tuple[str | None, list[str]]:
    log = IssueLog()
    out = lower_portable(expr, lambda key: ("D", key), log, object_ref="metric:probe")
    return out, [i["code"] for i in log.as_dicts()]


@pytest.mark.parametrize(
    "expr",
    [
        # A worked example, not a template: the bucket count is hard-coded.
        # Emitted `NTILE(4) OVER (ORDER BY SUM(10))`.
        "NTILE(10)",
        # `if ( x > 0 ) then 1 else if ( x < 0 ) then -1 else 0` returns 0 for
        # a NULL input; SQL returns NULL.
        "SIGN(x)",
        # Divides with safe_divide, so base 1 gives 0 rather than NULL.
        "LOG(b, x)",
        # A pass-through row nothing has checked yet.
        "SPLIT_PART(s, ',', 1)",
    ],
)
def test_a_catalog_row_that_is_not_vetted_is_refused(expr):
    out, codes = _lower(expr)
    assert out is None
    assert codes == ["TS-EXPR-ANSI-UNMATCHED"]


def test_a_simple_case_compares_its_subject_in_every_branch():
    # Emitted `( if ( 1 ) then 'a' else null )`: the subject was dropped.
    out, _ = _lower("CASE x WHEN 1 THEN 'a' WHEN 2 THEN 'b' END")
    assert out == "( if ( [D::x] = 1 ) then 'a' else if ( [D::x] = 2 ) then 'b' else null )"


def test_a_vendor_function_is_looked_up_by_its_own_name():
    # sqlglot parses ZEROIFNULL as an Anonymous node, whose sql_name() is
    # "ANONYMOUS", so the catalog lookup missed and a vetted row was refused.
    assert _lower("ZEROIFNULL(x)")[0] == "ifnull ( [D::x] , 0 )"


def test_a_compound_argument_keeps_its_grouping():
    # NULLIFZERO's template embeds its argument in `= 0` and `else`, so an
    # ungrouped `a + b` would regroup as `a + b = 0`.
    assert _lower("NULLIFZERO(a + b)")[0] == (
        "if ( ([D::a] + [D::b]) = 0 ) then null else ([D::a] + [D::b])"
    )


def test_or_over_and_keeps_sql_precedence_explicitly():
    assert _lower("a OR b AND c")[0] == "[D::a] or ([D::b] and [D::c])"


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("'plain'", "'plain'"),
        # Emitted `'it's'`, which ends the literal early.
        ("'it''s'", "\"it's\""),
    ],
)
def test_a_string_literal_is_written_so_it_reads_back_whole(expr, expected):
    assert _lower(expr)[0] == expected


@pytest.mark.parametrize("expr", ["'it''s \"x\"'", "'a\\b'"])
def test_a_string_literal_with_no_verified_spelling_is_refused(expr):
    assert _lower(expr)[0] is None


@pytest.mark.parametrize(
    "expr,expected",
    [
        # mod ( ) rejects a DOUBLE operand at import and the column's type is
        # unknown, so the warehouse's own MOD; ts-cli's sqlf_mod does the same.
        ("x % 2", 'sql_double_op ( "MOD({0}, {1})" , [D::x] , 2 )'),
        ("MOD(x, y)", 'sql_double_op ( "MOD({0}, {1})" , [D::x] , [D::y] )'),
        # Both integers: mod ( ) is safe.
        ("7 % 2", "mod ( 7 , 2 )"),
        # A row-level pass-through cannot wrap an aggregate.
        ("SUM(x) % 7", "mod ( (sum ( [D::x] )) , 7 )"),
    ],
)
def test_modulo_uses_native_mod_only_where_it_is_safe(expr, expected):
    assert _lower(expr)[0] == expected


def test_a_three_part_reference_is_refused_rather_than_truncated():
    # Emitted `[SCHEMA::Field]`: the dataset part was dropped.
    assert _lower('schema.dataset."Field"')[0] is None


def test_an_unresolved_reference_keeps_its_own_code():
    log = IssueLog()
    out = lower_portable("SUM(missing)", lambda key: None, log, object_ref="metric:probe")
    assert out is None
    assert [i["code"] for i in log.as_dicts()] == ["TS-EXPR-ANSI-UNRESOLVED"]


# The specification's functions ported from ts-cli's Snowflake and Databricks
# translators, each in the form both emit. One row per rule, so a change to
# any of them is a visible diff here.
PORTED = {
    # strings
    "LENGTH(s)": "strlen ( [D::s] )",
    "LEFT(s, 2)": "left ( [D::s] , 2 )",
    "RIGHT(s, 2)": "right ( [D::s] , 2 )",
    "CONCAT(a, b, c)": "concat ( [D::a] , [D::b] , [D::c] )",
    "CONTAINS(s, 'x')": "contains ( [D::s] , 'x' )",
    "STARTSWITH(s, 'x')": "( strpos ( [D::s] , 'x' ) = 1 )",
    "ENDSWITH(s, 'x')":
        "( substr ( [D::s] , strlen ( [D::s] ) - strlen ( 'x' ) , strlen ( 'x' ) ) = 'x' )",
    # SQL counts from 1, ThoughtSpot's substr from 0.
    "SUBSTRING(s, 2, 3)": "substr ( [D::s] , 1 , 3 )",
    "SUBSTR(s, 2, 3)": "substr ( [D::s] , 1 , 3 )",
    "SUBSTRING(s, 2)": "substr ( [D::s] , 1 , strlen ( [D::s] ) )",
    "SUBSTRING(s, n, 3)": 'sql_string_op ( "SUBSTRING({0}, {1}, {2})" , [D::s] , [D::n] , 3 )',
    "TRIM(s)": 'sql_string_op ( "TRIM({0})" , [D::s] )',
    "LTRIM(s)": 'sql_string_op ( "LTRIM({0})" , [D::s] )',
    "RTRIM(s)": 'sql_string_op ( "RTRIM({0})" , [D::s] )',
    "REPLACE(s, 'a', 'b')": "sql_string_op ( \"REPLACE({0}, {1}, {2})\" , [D::s] , 'a' , 'b' )",
    # LIKE: case-sensitive, so through the warehouse; the pattern is bound.
    "s LIKE 'a%'": "sql_bool_op ( \"{0} LIKE {1}\" , [D::s] , 'a%' )",
    "s NOT LIKE 'a%'": "sql_bool_op ( \"{0} NOT LIKE {1}\" , [D::s] , 'a%' )",
    "NOT s LIKE 'a%'": "sql_bool_op ( \"{0} NOT LIKE {1}\" , [D::s] , 'a%' )",
    "s LIKE 'O''B%'": "sql_bool_op ( \"{0} LIKE {1}\" , [D::s] , \"O'B%\" )",
    # math
    "FLOOR(a)": "floor ( [D::a] )",
    "CEIL(a)": "ceil ( [D::a] )",
    "CEILING(a)": "ceil ( [D::a] )",
    "SQRT(a)": "sqrt ( [D::a] )",
    "POWER(a + 1, 2)": "pow ( ([D::a] + 1) , 2 )",
    "LN(a)": "ln ( [D::a] )",
    "GREATEST(a, b, c)": "greatest ( [D::a] , [D::b] , [D::c] )",
    "LEAST(a, 1)": "least ( [D::a] , 1 )",
    # conditionals
    "IF(a > 1, b, c)": "( if ( ([D::a] > 1) ) then [D::b] else [D::c] )",
    "IFF(a > 1, b, c)": "( if ( ([D::a] > 1) ) then [D::b] else [D::c] )",
    "NVL2(a, b, c)": "if ( not ( isnull ( [D::a] ) ) ) then [D::b] else [D::c]",
    # counts
    "COUNT(*)": "count ( 1 )",
    "COUNT(1)": "count ( 1 )",
    # casts
    "CAST(a AS INT)": "to_integer ( [D::a] )",
    "CAST(a AS INTEGER)": "to_integer ( [D::a] )",
    "CAST(a AS DOUBLE)": "to_double ( [D::a] )",
    "CAST(a AS BOOLEAN)": "to_bool ( [D::a] )",
    "CAST(a AS DATE)": "to_date ( [D::a] )",
    "CAST(a AS BIGINT)": 'sql_int_op ( "CAST({0} AS BIGINT)" , [D::a] )',
    "CAST(a AS DECIMAL(10, 2))": 'sql_double_op ( "CAST({0} AS DECIMAL(10, 2))" , [D::a] )',
    # date parts
    "YEAR(d)": "year ( [D::d] )",
    "QUARTER(d)": "quarter_number ( [D::d] )",
    "MONTH(d)": "month_number ( [D::d] )",
    "DAY(d)": "day ( [D::d] )",
    "DAYOFYEAR(d)": "day_number_of_year ( [D::d] )",
    "HOUR(t)": "hour_of_day ( [D::t] )",
    "MINUTE(t)": 'sql_int_op ( "EXTRACT(MINUTE FROM {0})" , [D::t] )',
    "SECOND(t)": 'sql_int_op ( "EXTRACT(SECOND FROM {0})" , [D::t] )',
    "EXTRACT(QUARTER FROM d)": "quarter_number ( [D::d] )",
    "DATE_PART('month', d)": "month_number ( [D::d] )",
    # truncation; 'week' is Monday in both the specification and ThoughtSpot
    "DATE_TRUNC('day', d)": "date ( [D::d] )",
    "DATE_TRUNC('week', d)": "start_of_week ( [D::d] )",
    "DATE_TRUNC('month', d)": "start_of_month ( [D::d] )",
    "DATE_TRUNC(quarter, d)": "start_of_quarter ( [D::d] )",
    "DATE_TRUNC('year', d)": "start_of_year ( [D::d] )",
    # arithmetic: DATEDIFF(part, start, end); ThoughtSpot takes the end first
    "DATEDIFF(day, d, e)": "diff_days ( [D::e] , [D::d] )",
    "DATEDIFF('month', d, e)": "diff_months ( [D::e] , [D::d] )",
    "DATEDIFF(quarter, d, e)": "diff_quarters ( [D::e] , [D::d] )",
    "DATEDIFF(year, d, e)": "diff_years ( [D::e] , [D::d] )",
    "DATEADD(day, 7, d)": "add_days ( [D::d] , 7 )",
    "DATEADD(week, 2, d)": "add_days ( [D::d] , ( 2 * 7 ) )",
    "DATEADD(month, n, d)": "add_months ( [D::d] , [D::n] )",
    "DATEADD(year, 1, d)": "add_months ( [D::d] , ( 1 * 12 ) )",
}


@pytest.mark.parametrize("expr", sorted(PORTED))
def test_a_ported_function_lowers_to_its_ts_cli_form(expr):
    out, _ = _lower(expr)
    assert out == PORTED[expr]


def test_datediff_reads_its_dates_in_the_specifications_order():
    # sqlglot's default reader takes `day` for a column and the end date for
    # the unit; read that way, the two dates swap and the sign flips silently.
    out, _ = _lower("DATEDIFF(day, start_date, end_date)")
    assert out == "diff_days ( [D::end_date] , [D::start_date] )"


@pytest.mark.parametrize(
    "expr",
    [
        # Boundaries crossed on Snowflake, whole weeks elapsed on Databricks.
        "DATEDIFF(week, d, e)",
        "DATEDIFF(hour, d, e)",
        # Numbering is not defined by the specification, and differs.
        "DAYOFWEEK(d)",
        "EXTRACT(DAYOFWEEK FROM d)",
        "DATE_PART('week', d)",
        # No portable spelling below a day.
        "DATE_TRUNC('hour', t)",
        "DATEADD(quarter, 1, d)",
        "DATEADD(hour, 1, t)",
        # Rendering of dates, decimals and time zones differs by warehouse.
        "CAST(a AS VARCHAR)",
        "CAST(a AS TIMESTAMP)",
        "TRY_CAST(a AS INT)",
        # A pattern that is not a literal cannot be checked or bound.
        "s LIKE t",
        # SQL warehouses disagree on a start below 1 and a negative length.
        "SUBSTRING(s, 0, 2)",
        "SUBSTRING(s, 2, -1)",
        "TRIM('x' FROM s)",
        "FLOOR(a, 2)",
    ],
)
def test_a_construct_the_warehouses_disagree_on_is_refused(expr):
    out, codes = _lower(expr)
    assert out is None
    assert codes == ["TS-EXPR-ANSI-UNMATCHED"]


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        # Each was refused as a placeholder or cast found inside quoted text.
        ("s ILIKE '%@x.com%'", "sql_bool_op ( \"{0} ILIKE {1}\" , [D::s] , '%@x.com%' )"),
        ("s = 'Why?'", "[D::s] = 'Why?'"),
        ("s = 'a::b'", "[D::s] = 'a::b'"),
        # This file's resolver keeps the quotes it is handed.
        ('"a?b" + 1', '[D::"a?b"] + 1'),
    ],
)
def test_quoted_text_is_not_read_as_a_placeholder(expr, expected):
    out, _ = _lower(expr)
    assert out == expected


@pytest.mark.parametrize("expr", ["x = ?", "x = @v", "x = :v", "x::int", "s = 'a{b'"])
def test_a_placeholder_outside_quotes_and_any_brace_are_still_refused(expr):
    out, codes = _lower(expr)
    assert out is None
    assert codes == ["TS-EXPR-ANSI-UNSTRUCTURED"]
