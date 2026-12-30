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
import sqlglot

from ossie_thoughtspot.expressions.portable import _OssieSql, lower_portable
from ossie_thoughtspot.issues import IssueLog


def _lower(expr: str) -> tuple[str | None, list[str]]:
    log = IssueLog()
    out = lower_portable(expr, lambda key: ("D", key), log, object_ref="metric:probe")
    return out, [i["code"] for i in log.as_dicts()]


@pytest.mark.parametrize("cast", ["CAST", "TRY_CAST"])
@pytest.mark.parametrize("target", [
    "DECIMAL(10 2, 1)", "NUMERIC(10, 1 2)", "dec(10 /* , */ 2)",
    '"NUMBER"(10 2)', "fixed(1 2)", "DECIMAL(10, x)", "DECIMAL(1 + 2)",
    '"DECIMAL"(10 2)', "DECIMAL(10 .2)", "NUMERIC(1.2.3)", "DECIMAL(.5.3)",
    "DECIMAL(1..3)", "DECIMAL(1.2e2.3)", "DECIMAL(. 5)", "DECIMAL(10, 2, 1)",
])
def test_cast_does_not_drop_or_join_type_parameters(cast, target):
    out, codes = _lower(f"1 + {cast}(x AS {target})")
    assert out is None
    assert codes == ["TS-EXPR-ANSI-UNSTRUCTURED"]


@pytest.mark.parametrize(("target", "parameters"), [
    ("DECIMAL(10)", "10"), ("numeric(10, 2)", "10, 2"),
    ('"DECIMAL"(12, 3)', "12, 3"),
])
def test_cast_keeps_each_numeric_parameter(target, parameters):
    out, codes = _lower(f"CAST(x AS {target})")
    assert out == f'sql_double_op ( "CAST({{0}} AS DECIMAL({parameters}))" , [D::x] )'
    assert codes == ["TS-EXPR-PASSTHROUGH"]


def test_decimal_syntax_keeps_a_leading_dot_and_an_exponent():
    tree = sqlglot.parse_one("CAST(x AS DECIMAL(.5, 1e2))", read=_OssieSql)
    assert tree.to.sql() == "DECIMAL(0.5, 1e2)"


@pytest.mark.parametrize("expr", [
    "CASE WHEN a b END",
    "CASE x WHEN 1 2 END",
    "CASE WHEN a THEN 1 WHEN b 2 ELSE 3 END",
    "CASE WHEN CASE WHEN a THEN b END 2 END",
    "CASE WHEN a /* THEN */ b END",
    "CASE WHEN a 1 WHEN b THEN 2 END",
    "CASE WHEN a THEN CASE WHEN b 2 END ELSE 3 END",
    "CAST(x AS INT",
    "CAST(x AS DECIMAL(10, 2)",
    "TRY_CAST(x AS INTEGER /* ) */",
    'CAST(")" AS INT',
    "SUM(amount) FILTER (amount > 0)",
    "COUNT(*) FILTER (/* WHERE */ x > 0)",
    "SUM(x) FILTER (WHERE x > 0) + MAX(y) FILTER (y > 0)",
    'COUNT(DISTINCT x) FILTER ("where" > 0)',
])
def test_missing_sql_syntax_is_not_inferred(expr):
    log = IssueLog()
    assert lower_portable(expr, lambda key: ("D", key), log, object_ref="metric:probe") is None
    assert [(issue.code, issue.object_ref) for issue in log.issues] == [
        ("TS-EXPR-ANSI-UNSTRUCTURED", "metric:probe"),
    ]


@pytest.mark.parametrize("expr", [
    "CASE WHEN a THEN CASE WHEN b THEN x END ELSE 0 END",
    "CASE WHEN CASE WHEN a THEN b END THEN x END",
    "CASE x WHEN 1 THEN 2 WHEN 3 THEN 4 END",
    'CASE WHEN "when" THEN "end" END',
    "CASE WHEN a THEN 'WHEN END' END",
    "CAST(x AS DECIMAL(10, 2))",
    "TRY_CAST(x AS DECIMAL(10 /* , 3 */, 2))",
    "CAST(CAST(x AS DECIMAL(10, 2)) AS NUMERIC(12, 3))",
    "'AS DECIMAL(10 2)'",
    'CAST(")" AS INT)',
    'CAST("(" AS INT)',
    "TRY_CAST(x AS INTEGER /* ) */)",
    "SUM(amount) FILTER (WHERE amount > 0)",
    "COALESCE('FILTER (x)', 'PARTITION BY )')",
])
def test_complete_clauses_keep_their_formulas(expr):
    formula, codes = _lower(expr)
    assert formula is not None
    assert "TS-EXPR-ANSI-UNSTRUCTURED" not in codes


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


@pytest.mark.parametrize("expr", [
    "x BETWEEN 1 5",
    "x BETWEEN SYMMETRIC 1 5",
    "x BETWEEN ASYMMETRIC 1 5",
    "x NOT BETWEEN AsYmMeTrIc /* lower */ 1 5 AND flag",
    "x BETWEEN asymmetric + 1 5 AND flag",
    'x NOT BETWEEN "symmetric" 5 AND flag',
    "x BETWEEN t.asymmetric 5 AND flag",
    "x NOT BETWEEN 1 5",
    "x between 1 /* AND */ 5",
    "x BETWEEN 1 5 AND y > 0",
    "x BETWEEN 1 AND 5 OR y NOT BETWEEN 2 9",
    "x BETWEEN CASE WHEN a AND b THEN 1 ELSE 0 END 5",
    'x BETWEEN 1 5 OR "AND"(a, b)',
    "CASE WHEN x BETWEEN 1 5 THEN 1 ELSE 0 END",
])
def test_between_requires_its_own_separator(expr):
    log = IssueLog()
    assert lower_portable(expr, lambda key: ("D", key), log, object_ref="metric:probe") is None
    assert [(issue.code, issue.object_ref) for issue in log.issues] == [
        ("TS-EXPR-ANSI-UNSTRUCTURED", "metric:probe"),
    ]


@pytest.mark.parametrize("expr, expected", [
    ("x BETWEEN asymmetric AND 5", "[D::x] between [D::asymmetric] and 5"),
    ("x BETWEEN asymmetric + 1 AND 5", "[D::x] between ([D::asymmetric] + 1) and 5"),
    ("x NOT BETWEEN SyMmEtRiC - 1 AND 5", "not ( [D::x] between ([D::SyMmEtRiC] - 1) and 5 )"),
    ("x BETWEEN symmetric.low AND t.high", "[D::x] between [D::symmetric.low] and [D::t.high]"),
    ('x BETWEEN "asymmetric" AND 5', '[D::x] between [D::"asymmetric"] and 5'),
    ("x BETWEEN 'asymmetric' AND 'z'", "[D::x] between 'asymmetric' and 'z'"),
    ("x BETWEEN 1 AND 5", "[D::x] between 1 and 5"),
    ("x NOT BETWEEN 1 AND 5", "not ( [D::x] between 1 and 5 )"),
    ("x between -2 /* lower */ and 1 + 3", "[D::x] between (- 2) and (1 + 3)"),
    ('x BETWEEN "AND" AND y', '[D::x] between [D::"AND"] and [D::y]'),
    ("x BETWEEN 1 AND 5 AND y > 0", "([D::x] between 1 and 5) and ([D::y] > 0)"),
    ("x BETWEEN CASE WHEN a AND b THEN 1 ELSE 0 END AND 5",
     "[D::x] between ( if ( [D::a] and [D::b] ) then 1 else 0 ) and 5"),
])
def test_between_keeps_each_bound_and_the_outer_predicate(expr, expected):
    assert _lower(expr) == (expected, [])


def test_between_does_not_discard_an_unresolved_lower_bound():
    log = IssueLog()
    out = lower_portable(
        "x BETWEEN asymmetric + 1 AND 5",
        lambda key: ("D", key) if key == "x" else None,
        log, object_ref="metric:probe",
    )
    assert out is None
    assert [(issue.code, issue.object_ref) for issue in log.issues] == [
        ("TS-EXPR-ANSI-UNRESOLVED", "metric:probe"),
    ]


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
        # unknown, so the warehouse's own MOD.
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


# The specification's functions with an exact ThoughtSpot form. One row per
# rule, so a change to any of them is a visible diff here.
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
    # NULL if any argument is NULL, the rule agreed for the specification;
    # Databricks's own GREATEST skips a NULL, so the guard is explicit.
    "GREATEST(a, b, c)": "( if ( isnull ( [D::a] ) or isnull ( [D::b] ) or isnull ( [D::c] ) )"
                         " then null else greatest ( [D::a] , [D::b] , [D::c] ) )",
    "LEAST(a, 1)": "( if ( isnull ( [D::a] ) ) then null else least ( [D::a] , 1 ) )",
    "LEAST(1, -2)": "least ( 1 , (- 2) )",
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
    "EXTRACT(QUARTER FROM d)": "quarter_number ( [D::d] )",
    "DATE_PART('month', d)": "month_number ( [D::d] )",
    # ISO, Monday 1 to Sunday 7, as the specification defines the part.
    "EXTRACT(DAYOFWEEK FROM d)": "day_number_of_week ( [D::d] )",
    "DATE_PART('dayofweek', d)": "day_number_of_week ( [D::d] )",
    # truncation. A week starts on Monday whatever the warehouse session says,
    # so not start_of_week, which follows Snowflake's WEEK_START.
    "DATE_TRUNC('day', d)": "date ( [D::d] )",
    "DATE_TRUNC('week', d)": "add_days ( date ( [D::d] ) , 0 - ( day_number_of_week ( [D::d] ) - 1 ) )",
    "DATE_TRUNC('month', d)": "start_of_month ( [D::d] )",
    "DATE_TRUNC(quarter, d)": "start_of_quarter ( [D::d] )",
    "DATE_TRUNC('year', d)": "start_of_year ( [D::d] )",
    # arithmetic: DATEDIFF(part, start, end); ThoughtSpot takes the end first
    "DATEDIFF(day, d, e)": "diff_days ( [D::e] , [D::d] )",
    "DATEDIFF('month', d, e)": "diff_months ( [D::e] , [D::d] )",
    "DATEDIFF(quarter, d, e)": "diff_quarters ( [D::e] , [D::d] )",
    "DATEDIFF(year, d, e)": "diff_years ( [D::e] , [D::d] )",
    # Boundaries crossed, weeks from Monday: diff_weeks's fixed start.
    "DATEDIFF(week, d, e)": "diff_weeks ( [D::e] , [D::d] )",
    "DATEDIFF(minute, d, e)": "diff_minutes ( [D::e] , [D::d] )",
    # No native pi, and BigQuery has no PI() to pass through.
    "PI()": "3.141592653589793",
    "2 * PI()": "2 * 3.141592653589793",
    # No native distinct sum; the catalog's pass-through.
    "SUM(DISTINCT a)": 'sql_double_aggregate_op ( "SUM(DISTINCT {0})" , [D::a] )',
    "SUM(DISTINCT a) FILTER (WHERE b)":
        'sql_double_aggregate_op ( "SUM(DISTINCT {0})" , ( if ( [D::b] ) then [D::a] else null ) )',
    # FILTER as the specification's CASE with no ELSE.
    "SUM(a) FILTER (WHERE s = 'c')": "sum ( ( if ( [D::s] = 'c' ) then [D::a] else null ) )",
    "COUNT(*) FILTER (WHERE s = 'c')": "count ( ( if ( [D::s] = 'c' ) then 1 else null ) )",
    "COUNT(DISTINCT c) FILTER (WHERE s = 'c')":
        "unique count ( ( if ( [D::s] = 'c' ) then [D::c] else null ) )",
    "AVG(a + 1) FILTER (WHERE b)": "average ( ( if ( [D::b] ) then ([D::a] + 1) else null ) )",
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
        # diff_hours counts in UTC, so a half-hour offset moves the boundaries;
        # diff_time counts whole seconds elapsed on Databricks.
        "DATEDIFF(hour, d, e)",
        "DATEDIFF(second, d, e)",
        # Not the specification's: Snowflake's DAYOFWEEK() numbers Sunday 0,
        # and DOW is PostgreSQL's spelling of the same.
        "DAYOFWEEK(d)",
        "EXTRACT(DOW FROM d)",
        # Week numbering is not yet defined by the specification.
        "DATE_PART('week', d)",
        # Whether SECOND keeps the fraction is not yet settled.
        "SECOND(t)",
        "EXTRACT(SECOND FROM t)",
        # DISTINCT only on COUNT and SUM, which have a vetted form.
        "AVG(DISTINCT a)",
        # AGG is only AGG(dataset.metric) in a model-scoped metric, which
        # these lowerings are not.
        "AGG(s.m)",
        # FILTER only on an aggregate that ignores NULL inputs.
        "ROUND(a) FILTER (WHERE b)",
        # A FILTER predicate may not hold an aggregate, nor reference another
        # dataset; only COUNT counts rows.
        "SUM(x) FILTER (WHERE SUM(y) > 1)",
        "SUM(s.x) FILTER (WHERE c.region = 'EU')",
        "SUM(*) FILTER (WHERE s = 'a')",
        "AVG(*) FILTER (WHERE s = 'a')",
        # An aggregate of an aggregate.
        "SUM(DISTINCT SUM(x))",
        "SUM(AGG(s.m))",
        # An argument the specification does not have is refused, not dropped.
        "x BETWEEN SYMMETRIC 5 AND 1",
        "x BETWEEN ASYMMETRIC 1 AND 5",
        "x NOT BETWEEN aSyMmEtRiC /* gap */ NULL AND 5",
        "LENGTH(s, 'bytes')",
        "CONTAINS(s, 'a', 'b')",
        "LEFT(s, 2, 3)",
        "RIGHT(s, 2, 3)",
        # BigQuery's part-last spelling, whose WEEK starts on Sunday.
        "DATE_DIFF(d, e, WEEK)",
        "DATE_ADD(d, 1, DAY)",
        # A row-level pass-through cannot wrap an aggregate.
        "CAST(SUM(x) AS DECIMAL(10, 2))",
        "CAST(SUM(x) AS BIGINT)",
        "MAX(s) LIKE 'a%'",
        "TRIM(MAX(s))",
        "REPLACE(MAX(s), 'a', 'b')",
        "SUBSTRING(MAX(s), n)",
        "EXTRACT(MINUTE FROM MAX(t))",
        # An argument no lowering reads is refused, not dropped.
        "COUNT(x, y)",
        "ROUND(x, 2, 1)",
        "ROUND(x, 2, 'HALF_TO_EVEN')",
        "CAST(x AS INT FORMAT '999')",
        "CAST(x AS INT DEFAULT 0 ON CONVERSION ERROR)",
        "FLOOR(ts TO DAY)",
        # Default precision differs: (38, 0), (10, 0), (38, 9).
        "CAST(x AS DECIMAL)",
        # A part is read only in full and only first: SQL Server reads m as
        # month and y as day of year.
        "DATEDIFF(m, a, b)",
        "DATEADD(y, 1, d)",
        "DATE_TRUNC('y', d)",
        "DATE_TRUNC(d, 'month')",

        # No portable spelling below a day.
        "DATE_TRUNC('hour', t)",
        "DATEADD(quarter, 1, d)",
        "DATEADD(hour, 1, t)",
        # Rendering of dates, decimals and time zones differs by warehouse.
        "CAST(a AS VARCHAR)",
        "CAST(a AS TIMESTAMP)",
        "TRY_CAST(a AS VARCHAR)",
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


@pytest.mark.parametrize("expr", [
    # A quote inside one comment no longer pairs with a quote in the next,
    # which blanked the :: between them as if it were a string.
    "x /* it's */ ::INT /* it's */",
    "x -- it's\n::INT -- it's",
])
def test_a_cast_spelling_between_comments_is_still_seen(expr):
    out, codes = _lower(expr)
    assert out is None
    assert codes == ["TS-EXPR-ANSI-UNSTRUCTURED"]


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        # Each was refused as a placeholder or cast found inside quoted text.
        ("s ILIKE '%@x.com%'", "sql_bool_op ( \"{0} ILIKE {1}\" , [D::s] , '%@x.com%' )"),
        # Each negation is read from the node it belongs to, so two cancel.
        ("s NOT ILIKE 'a%'", "sql_bool_op ( \"{0} NOT ILIKE {1}\" , [D::s] , 'a%' )"),
        ("NOT s NOT ILIKE 'a'", "sql_bool_op ( \"{0} ILIKE {1}\" , [D::s] , 'a' )"),
        ("NOT s NOT LIKE 'a'", "sql_bool_op ( \"{0} LIKE {1}\" , [D::s] , 'a' )"),
        ("NOT s ILIKE 'a'", "sql_bool_op ( \"{0} NOT ILIKE {1}\" , [D::s] , 'a' )"),
        # Comments are blanked before the pre-check, so neither a quote nor a
        # keyword inside one is read.
        ("a -- trailing ?", "[D::a]"),
        ("x LIKE 'a' /* ESCAPE */", "sql_bool_op ( \"{0} LIKE {1}\" , [D::x] , 'a' )"),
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


@pytest.mark.parametrize("expr", [
    "x IN (,1, 9)",
    "x NOT IN (1,,9)",
    "SUM(,x)",
    "COUNT(DISTINCT ,x)",
    "COALESCE(x,,,9)",
    "SUM(x) OVER (PARTITION BY ,y)",
    "ROW_NUMBER() OVER (ORDER BY x,,y)",
    "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY ,x)",
    "CAST(x AS DECIMAL(,2))",
    "ROUND(COALESCE(x, /* no value */ ,9), 2)",
    "SUM(x) OVER (ORDER BY -- missing key\n ,y)",
    "COUNT(DISTINCT /* no argument */ ,x)",
])
def test_missing_list_item_is_reported_before_lowering(expr):
    log = IssueLog()
    assert lower_portable(expr, lambda key: ("D", key), log, object_ref="metric:probe") is None
    assert len(log.issues) == 1
    issue = log.issues[0]
    assert issue.code == "TS-EXPR-ANSI-UNSTRUCTURED"
    assert issue.object_ref == "metric:probe"
    assert "empty list item" in issue.message


@pytest.mark.parametrize("expr", [
    "SUM(/* , */ x)",
    "COALESCE('a,,b', 'c')",
    'COALESCE("a,,b", x)',
    "x NOT IN (1, NULL, 9)",
    "COUNT(DISTINCT x)",
    "CURRENT_DATE()",
])
def test_list_check_keeps_existing_translations(expr):
    formula, codes = _lower(expr)
    assert formula is not None
    assert "TS-EXPR-ANSI-UNSTRUCTURED" not in codes
