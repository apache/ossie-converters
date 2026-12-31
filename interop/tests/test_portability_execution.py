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

"""Tests for the report-only execution check behind the core portability grader.

Each test grades an input document against a returned document whose metric was
rewritten, then checks what running both expressions in DuckDB found. Tests use
the pinned M0-M3 and M6 fixtures where they fit. A test that depends on how a
fixture writes a metric sets that metric itself, so a later
submodule bump cannot change what it checks. Tests that execute SQL are skipped
when duckdb or sqlglot is not installed; the last test simulates that case.
"""

import copy
import importlib.util
import json
import os
import subprocess
import sys

import pytest

from interop import portability_execution as execute

grade = execute.grader()

requires_engine = pytest.mark.skipif(
    importlib.util.find_spec("duckdb") is None
    or importlib.util.find_spec("sqlglot") is None,
    reason="duckdb and sqlglot are needed to execute expressions",
)

PORTABILITY_DIR = os.path.join(execute.ROOT, "ossie", "compliance", "portability")


def _fixture(relative_path):
    return grade._load(os.path.join(PORTABILITY_DIR, relative_path))


def _bare(document):
    """A copy of ``document`` whose metrics name fields without the dataset qualifier.

    The submodule's bare fixtures carry the bare form as dataset-scoped metrics, so
    they no longer pair with the model-scoped qualified fixtures by name.
    """
    returned = copy.deepcopy(document)
    for metric in returned["metrics"]:
        expr = metric["expression"]
        expr["sql"] = expr["sql"].replace("sales.", "")
    return returned


def _with_metric(document, name, expression, dialect=None):
    """A copy of ``document`` with metric ``name`` set to one expression: the portable
    ``sql``, or else an entry under ``dialect``."""
    returned = copy.deepcopy(document)
    for metric in returned["metrics"]:
        if metric["name"] == name:
            metric["expression"] = (
                {"sql": expression}
                if dialect is None
                else {"nonportable_dialects": [{"dialect": dialect, "expression": expression}]}
            )
    return returned


def _sales(fields, metric_expression):
    """A one-dataset document; ``fields`` is a list of (name, datatype), each a bare column."""
    return {
        "version": "0.2.0.dev0",
        "name": "t",
        "datasets": [
            {
                "name": "sales",
                "source": "db.sales",
                "fields": [
                    {
                        "name": n,
                        "expression": {"sql": str(n)},
                        "datatype": d,
                    }
                    for n, d in fields
                ],
            }
        ],
        "metrics": [
            {
                "name": "m",
                "expression": {"sql": metric_expression},
            }
        ],
    }


def _run(fields, authored, returned, **kwargs):
    report = execute.check(_sales(fields, authored), _sales(fields, returned), **kwargs)
    assert len(report.findings) == 1, [(f.name, f.outcome) for f in report.findings]
    return report.findings[0]


AMOUNT_STATUS = [("amount", "Decimal"), ("status", "String")]
ELSE_ZERO = "SUM(CASE WHEN sales.status = 'completed' THEN sales.amount ELSE 0 END)"
NO_ELSE = "SUM(CASE WHEN sales.status = 'completed' THEN sales.amount END)"


@requires_engine
def test_issue_20_else_zero_differs_from_no_else_on_a_group_with_no_match():
    # apache/ossie-converters #20: SUM(CASE ... ELSE 0 END) gives 0 where no row
    # matches; without ELSE 0 it gives NULL.
    src = _with_metric(
        _fixture("m3/m3_filtered_agg_qualified.ossie.yaml"),
        "completed_amount",
        ELSE_ZERO,
    )
    returned = _with_metric(src, "completed_amount", NO_ELSE)
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.DIFFERENT
    assert 1 <= len(finding.rows) <= 4
    assert (finding.authored_result, finding.returned_result) == (0, None)
    status = finding.columns.index("status")
    assert all(row[status] != "completed" for row in finding.rows)


@requires_engine
def test_dbt_count_rewrite_differs_on_an_empty_table():
    # What the dbt converter returns today for COUNT(sales.order_id), see
    # apache/ossie-converters@62a3066 dbt/src/ossie_dbt/msi_to_ossie.py:325.
    src = _fixture("m2/m2_aggregates_qualified.ossie.yaml")
    rewrite = "SUM(CASE WHEN sales.order_id IS NOT NULL THEN 1 ELSE 0 END)"
    (finding,) = execute.check(src, _with_metric(src, "count_orders", rewrite)).findings
    assert finding.outcome == execute.DIFFERENT
    assert finding.rows == []
    assert (finding.authored_result, finding.returned_result) == (0, None)
    assert "empty table" in finding.detail


@requires_engine
def test_m6_datediff_distinguishes_an_extra_day():
    src = _fixture("m6/m6_date_scalars.ossie.yaml")
    changed = _with_metric(
        src,
        "avg_fulfillment_days",
        "AVG(DATEDIFF(day, sales.order_date, sales.ship_date)) + 1",
    )
    (finding,) = execute.check(src, changed).findings
    assert finding.outcome == execute.DIFFERENT
    assert len(finding.rows) == 1
    assert finding.returned_result == finding.authored_result + 1


@requires_engine
def test_datediff_counts_from_start_to_end_with_a_column_named_day():
    finding = _run(
        [("day", "Date"), ("shipped", "Date")],
        "AVG(DATEDIFF(day, sales.day, sales.shipped))",
        "AVG(DATEDIFF('DAY', shipped, day))",
    )
    assert finding.outcome == execute.DIFFERENT
    (row,) = finding.rows
    values = dict(zip(finding.columns, row))
    days = (values["shipped"] - values["day"]).days
    assert days != 0
    assert (finding.authored_result, finding.returned_result) == (days, -days)


@requires_engine
def test_datediff_does_not_turn_a_qualified_column_into_a_unit():
    src = _fixture("m6/m6_date_scalars.ossie.yaml")
    changed = _with_metric(
        src,
        "avg_fulfillment_days",
        "AVG(DATEDIFF(sales.day, sales.order_date, sales.ship_date))",
    )
    (finding,) = execute.check(src, changed, all_rewrites=True).findings
    assert finding.outcome == execute.NOT_RUN
    assert "'day' is not a field" in finding.detail


@requires_engine
def test_bare_and_qualified_variants_of_every_rung_are_same_on_test_data():
    pairs = [
        ("m0/m0_ossiesql_qualified.ossie.yaml", 1),
        ("m2/m2_aggregates_qualified.ossie.yaml", 6),
        ("m3/m3_filtered_agg_qualified.ossie.yaml", 1),
        ("m6/m6_date_scalars.ossie.yaml", 1),
    ]
    for qualified, metric_count in pairs:
        report = execute.check(
            _bare(_fixture(qualified)), _fixture(qualified), all_rewrites=True
        )
        outcomes = [(f.name, f.outcome) for f in report.findings]
        assert len(outcomes) == metric_count, outcomes
        assert all(outcome == execute.SAME_ON_TEST_DATA for _, outcome in outcomes), (
            outcomes
        )


@requires_engine
def test_rewrite_proved_cosmetic_is_run_only_on_request():
    returned = _fixture("m0/m0_ossiesql_qualified.ossie.yaml")
    src = _bare(returned)
    assert grade._equivalent_tree("SUM(amount)", "SUM(sales.amount)") is True
    assert execute.check(src, returned).findings == []
    assert len(execute.check(src, returned, all_rewrites=True).findings) == 1


@requires_engine
def test_the_graders_verdict_decides_what_is_skipped():
    # "cosmetic" is read from the grader's finding, not compared again here, so a
    # grader that compares with more context (a dataset qualifier, a dialect) and
    # calls an equal-looking pair a review gets that pair executed.
    returned = _fixture("m0/m0_ossiesql_qualified.ossie.yaml")
    src = _bare(returned)
    graded = grade.grade(src, returned)
    (rewritten,) = [
        f for f in graded.findings if f.kind == "metric" and f.outcome == grade.REWRITTEN
    ]
    assert rewritten.detail.startswith("cosmetic")
    assert execute.check(src, returned, graded=graded).findings == []
    rewritten.detail = "review: normalized trees differ; returned 'SUM(sales.amount)'"
    (finding,) = execute.check(src, returned, graded=graded).findings
    assert finding.outcome == execute.SAME_ON_TEST_DATA


def _sql_form(document, text):
    """A copy of a ``_sales`` document whose metric is written in the ``sql`` form."""
    returned = copy.deepcopy(document)
    returned["metrics"][0]["expression"] = {"sql": text}
    return returned


@requires_engine
@pytest.mark.parametrize("part", ["year", "quarter", "month", "week", "day", "hour", "minute", "second"])
@pytest.mark.parametrize("column_named_part", [False, True])
def test_portable_datediff_counts_boundaries_in_both_directions(part, column_named_part):
    # Midnight is also a Monday, the start of a quarter and the start of a year.
    # Two tenths of a second cross one boundary of each supported part.
    field = part if column_named_part else "row_id"
    src = _sales([(field, "Integer")], "")
    early = "CAST('2017-12-31 23:59:59.9' AS TIMESTAMP)"
    late = "CAST('2018-01-01 00:00:00.1' AS TIMESTAMP)"
    forward = _sql_form(src, f"MAX(DATEDIFF({part}, {early}, {late}))")
    reverse = _sql_form(src, f"MAX(DATEDIFF({part}, {late}, {early}))")

    (finding,) = execute.check(forward, reverse).findings
    assert finding.outcome == execute.DIFFERENT, finding.detail
    assert (finding.authored_result, finding.returned_result) == (1, -1)


@requires_engine
@pytest.mark.parametrize("datatype", ["Date", "DateTime"])
@pytest.mark.parametrize("part, divisor", [("week", 7), ("year", 365)])
def test_generated_dates_distinguish_boundaries_from_whole_elapsed_units(datatype, part, divisor):
    src = _sales([("order_date", datatype), ("ship_date", datatype)], "")
    dates = "sales.order_date, sales.ship_date"
    authored = _sql_form(src, f"MAX(DATEDIFF({part}, {dates}))")
    returned = _sql_form(src, f"MAX(TRUNC(DATEDIFF(day, {dates}) / {divisor}))")

    (finding,) = execute.check(authored, returned).findings
    assert finding.outcome == execute.DIFFERENT, finding.detail
    assert len(finding.rows) == 1
    assert abs(finding.authored_result) == 1
    assert finding.returned_result == 0


@requires_engine
def test_portable_datediff_in_a_calculated_field_counts_monday_boundaries():
    src = _sales([("n", "Integer")], "MAX(sales.weeks)")
    src["datasets"][0]["fields"].append({
        "name": "weeks",
        "datatype": "Integer",
        "expression": {"sql": "DATEDIFF(week, CAST('2026-01-04' AS DATE), CAST('2026-01-05' AS DATE))"},
    })
    returned = _with_metric(src, "m", "MAX(sales.weeks) + 1")
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.DIFFERENT, finding.detail
    assert (finding.authored_result, finding.returned_result) == (1, 2)


@requires_engine
@pytest.mark.parametrize(
    "tag, end_column",
    [("OSSIE_SQL_2026", "month"), ("sql", "sales.month"), ("sql", '"month"')],
)
def test_datediff_keeps_end_first_columns_on_the_default_reader(tag, end_column):
    # On the default reader this form means end, start, unit; "month" is a date column.
    src = _sales([("month", "Date")], "")
    text = f"MAX(DATEDIFF({end_column}, CAST('2026-01-01' AS DATE), DAY))"
    reference = "MAX(DATEDIFF(day, CAST('2026-01-01' AS DATE), sales.month)) + 1"
    authored = _sql_form(src, text) if tag == "sql" else _with_metric(src, "m", text, tag)
    returned = _sql_form(src, reference)
    finding = execute._check_metric("m", authored, returned)
    assert finding.outcome == execute.DIFFERENT, finding.detail
    assert finding.returned_result == finding.authored_result + 1


@requires_engine
def test_the_portable_sql_form_is_executed():
    src = _sql_form(_sales(AMOUNT_STATUS, ELSE_ZERO), ELSE_ZERO)
    finding = execute._check_metric("m", src, _sql_form(src, NO_ELSE))
    assert finding.outcome == execute.DIFFERENT
    assert (finding.authored_result, finding.returned_result) == (0, None)


@requires_engine
@pytest.mark.parametrize(
    "returned_sql, returned_ansi",
    [(NO_ELSE, ELSE_ZERO), (NO_ELSE, "SUM(sales.amount)"), (ELSE_ZERO, NO_ELSE)],
)
def test_execute_the_rewrite_selected_by_the_grader(returned_sql, returned_ansi):
    src = _sales(AMOUNT_STATUS, ELSE_ZERO)
    returned = _sales(AMOUNT_STATUS, returned_sql)
    src["metrics"][0]["expression"]["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": ELSE_ZERO}
    ]
    returned["metrics"][0]["expression"]["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": returned_ansi}
    ]

    findings = execute.check(src, returned).findings
    if returned_sql == ELSE_ZERO:
        assert findings == []
        return
    (finding,) = findings
    assert finding.outcome == execute.DIFFERENT
    assert (finding.authored_result, finding.returned_result) == (0, None)


def test_the_sql_form_is_ossie_sql_2026_and_shadows_that_entry():
    expression = {
        "nonportable_dialects": [
            {"dialect": "ANSI_SQL", "expression": "SUM(a)"},
            {"dialect": "OSSIE_SQL_2026", "expression": "SUM(b)"},
        ],
        "sql": "SUM(c)",
    }
    assert execute._portable_text(expression) == ("OSSIE_SQL_2026", "SUM(c)")
    assert execute._portable_text(expression, "ANSI_SQL") == ("OSSIE_SQL_2026", "SUM(c)")
    del expression["sql"]
    assert execute._portable_text(expression) == ("OSSIE_SQL_2026", "SUM(b)")
    del expression["nonportable_dialects"][1]
    assert execute._portable_text(expression) == (None, None)
    assert execute._portable_text({"sql": "  "}) == (None, None)


def _comparison_model():
    src = _sales([("n", "Integer")], "")
    src["datasets"][0]["fields"][0]["expression"] = {"sql": "n"}
    return src


@requires_engine
@pytest.mark.parametrize("function", ["GREATEST", "LEAST"])
def test_portable_comparison_propagates_null(function):
    src = _comparison_model()
    authored = _sql_form(src, f"MAX({function}(1, NULL))")
    returned = _sql_form(src, "MAX(1)")
    (finding,) = execute.check(authored, returned).findings
    assert finding.outcome == execute.DIFFERENT, finding.detail
    assert (finding.authored_result, finding.returned_result) == (None, 1)


@requires_engine
@pytest.mark.parametrize("function", ["GREATEST", "LEAST"])
def test_portable_comparison_in_a_calculated_field(function):
    src = _sql_form(_comparison_model(), "COUNT(sales.clamped)")
    src["datasets"][0]["fields"].append(
        {
            "name": "clamped",
            "datatype": "Integer",
            "expression": {"sql": f"{function}(0, n, 1)"},
        }
    )
    returned = _sql_form(src, "COUNT(*)")
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.DIFFERENT, finding.detail
    assert finding.rows == [(None,)]
    assert (finding.authored_result, finding.returned_result) == (0, 1)


@requires_engine
@pytest.mark.parametrize("function, expected", [("GREATEST", 3), ("LEAST", 1)])
def test_portable_comparison_without_nulls(function, expected):
    src = _comparison_model()
    authored = _sql_form(src, f"MAX({function}(2, 1, 3))")
    returned = _sql_form(src, f"MAX({expected})")
    finding = execute._check_metric("m", authored, returned)
    assert finding.outcome == execute.SAME_ON_TEST_DATA, finding.detail


@requires_engine
@pytest.mark.parametrize("tag", ["ANSI_SQL", "OSSIE_SQL_2026", "DATABRICKS"])
def test_tagged_comparisons_keep_existing_dialect_behavior(tag):
    src = _comparison_model()
    authored = _with_metric(src, "m", "MAX(GREATEST(NULL, 1) + LEAST(2, NULL))", tag)
    returned = _with_metric(src, "m", "MAX(3)", tag)
    finding = execute._check_metric("m", authored, returned)
    if tag == "DATABRICKS":
        expected = execute.NOT_RUN
    elif tag == "ANSI_SQL":
        expected = execute.SAME_ON_TEST_DATA if tag in grade.PORTABLE_DIALECTS else execute.NOT_RUN
    else:
        # A tagged OSSIE_SQL_2026 entry can be opaque. Use a plain aggregate
        # to check whether this executor runs it at all.
        control = execute._check_metric("m", returned, returned)
        assert control.outcome in (execute.SAME_ON_TEST_DATA, execute.NOT_RUN), control.detail
        expected = control.outcome
        if expected == execute.NOT_RUN:
            assert finding.detail == control.detail
    assert finding.outcome == expected, finding.detail
    if expected == execute.NOT_RUN:
        assert finding.detail.startswith("vendor dialect:"), finding.detail


@requires_engine
def test_portable_comparison_with_a_conflicting_tagged_entry():
    src = _comparison_model()
    authored = _with_metric(src, "m", "MAX(3)", "OSSIE_SQL_2026")
    authored["metrics"][0]["expression"]["sql"] = "MAX(GREATEST(NULL, 1) + LEAST(2, NULL))"
    returned = _sql_form(src, "MAX(3)")
    finding = execute._check_metric("m", authored, returned)
    assert finding.outcome == execute.DIFFERENT, finding.detail
    assert (finding.authored_result, finding.returned_result) == (None, 3)


@requires_engine
def test_nullif_on_a_zero_count_agrees_because_division_by_zero_is_null():
    # The check runs with ieee_floating_point_ops = false, so 1 / 0 is NULL and
    # the NULLIF guard changes nothing. Under DuckDB defaults (checked on 1.5.5)
    # 1 / 0 is inf and the two forms would differ where COUNT(DISTINCT ...) is 0;
    # that is the engine, not the meaning (apache/ossie-converters#24).
    fields = [("a", "Decimal"), ("b", "Integer")]
    finding = _run(
        fields,
        "SUM(sales.a) / COUNT(DISTINCT sales.b)",
        "SUM(sales.a) / NULLIF(COUNT(DISTINCT sales.b), 0)",
    )
    assert finding.outcome == execute.SAME_ON_TEST_DATA


@requires_engine
def test_division_by_zero_is_null_and_division_stays_fractional():
    import duckdb

    con = execute.connect(duckdb)
    assert con.execute("SELECT 1 / 0, 7 / 2").fetchone() == (None, 3.5)


@requires_engine
def test_datediff_counts_day_boundaries_not_elapsed_days():
    # One second across midnight is one day boundary and no whole elapsed day.
    finding = _run(
        [("a", "DateTime"), ("b", "DateTime")],
        "SUM(DATEDIFF(day, sales.a, sales.b))",
        "SUM(TRUNC(EXTRACT(EPOCH FROM (sales.b - sales.a)) / 86400))",
    )
    assert finding.outcome == execute.DIFFERENT
    (row,) = finding.rows
    values = dict(zip(finding.columns, row))
    assert values["a"].date() != values["b"].date()
    assert abs(values["b"] - values["a"]).total_seconds() == 1
    assert abs(finding.authored_result) == 1
    assert finding.returned_result == 0


@requires_engine
def test_count_star_differs_from_count_column_with_nulls():
    finding = _run([("order_id", "Integer")], "COUNT(*)", "COUNT(sales.order_id)")
    assert finding.outcome == execute.DIFFERENT
    assert finding.rows == [(None,)]
    assert (finding.authored_result, finding.returned_result) == (1, 0)


def _date_metric(sql, datatype="Date"):
    document = _sales([("d", datatype)], sql)
    document["datasets"][0]["fields"][0]["expression"] = {"sql": "d"}
    document["metrics"][0]["expression"] = {"sql": sql}
    return document


@requires_engine
@pytest.mark.parametrize(
    "part", ["EXTRACT(DAYOFWEEK FROM sales.d)", "DATE_PART('dayofweek', sales.d)"]
)
@pytest.mark.parametrize("day, weekday", [("2026-01-04", 7), ("2026-01-05", 1)])
def test_portable_iso_weekday(part, day, weekday):
    # Dropping a redundant weekday check must not change the count.
    condition = f"sales.d = DATE '{day}'"
    src = _date_metric(f"COUNT(CASE WHEN {condition} AND {part} = {weekday} THEN 1 END)")
    returned = _date_metric(f"COUNT(CASE WHEN {condition} THEN 1 END)")
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.SAME_ON_TEST_DATA


@requires_engine
def test_ansi_weekday_keeps_the_default_reader():
    src = _date_metric("")
    sunday = "sales.d = DATE '2026-01-04'"
    sql = f"COUNT(CASE WHEN {sunday} AND EXTRACT(DAYOFWEEK FROM sales.d) = 0 THEN 1 END)"
    authored = _with_metric(src, "m", sql, "ANSI_SQL")
    returned = _date_metric(f"COUNT(CASE WHEN {sunday} THEN 1 END)")
    finding = execute._check_metric("m", authored, returned)
    if "ANSI_SQL" not in grade.PORTABLE_DIALECTS:
        assert finding.outcome == execute.NOT_RUN
        return
    assert finding.outcome == execute.SAME_ON_TEST_DATA, finding.detail


@requires_engine
@pytest.mark.parametrize("datatype", ["Date", "DateTime"])
@pytest.mark.parametrize("part", ["EXTRACT(DAYOFWEEK FROM d)", "DATE_PART('dayofweek', d)"])
def test_portable_sunday_is_exercised_in_calculated_fields(datatype, part):
    src = _date_metric("COUNT(CASE WHEN sales.weekday = 7 THEN 1 END)", datatype)
    src["datasets"][0]["fields"].append(
        {
            "name": "weekday",
            "expression": {"sql": part},
            "datatype": "Integer",
        }
    )
    returned = copy.deepcopy(src)
    returned["metrics"][0]["expression"]["sql"] = "COUNT(CASE WHEN sales.weekday > 7 THEN 1 END)"
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.DIFFERENT
    assert (finding.authored_result, finding.returned_result) == (1, 0)


@requires_engine
def test_calculated_field_runs_through_the_dataset_view():
    src = _fixture("m1/m1_scalar_field.ossie.yaml")
    same = _with_metric(src, "total_amount", "SUM(sales.amount_with_tax) / 1.1")
    assert execute.check(src, same).findings[0].outcome == execute.SAME_ON_TEST_DATA
    changed = _with_metric(src, "total_amount", "SUM(sales.amount_with_tax)")
    assert execute.check(src, changed).findings[0].outcome == execute.DIFFERENT


@pytest.mark.parametrize(
    "fields, authored, returned",
    [
        (
            [("d", "Date")],
            "COUNT(CASE WHEN d >= DATE '2026-06-01' THEN 1 END)",
            "COUNT(CASE WHEN d > '2026-06-01' THEN 1 END)",
        ),
        (
            [("t", "DateTime")],
            "COUNT(CASE WHEN t < '2026-06-01 12:00:00' THEN 1 END)",
            "COUNT(CASE WHEN t <= '2026-06-01 12:00:00' THEN 1 END)",
        ),
        (
            [("x", "Integer")],
            "SUM(x) FILTER (WHERE x >= -5)",
            "SUM(x) FILTER (WHERE x > -5)",
        ),
        (
            [("x", "Decimal")],
            "SUM(x) FILTER (WHERE x > 4.5)",
            "SUM(x) FILTER (WHERE x >= 5)",
        ),
        ([("x", "Decimal")], "ROUND(SUM(x), 3)", "SUM(x)"),
        (
            [("s", "String")],
            "COUNT(CASE WHEN s ILIKE 'completed' THEN 1 END)",
            "COUNT(CASE WHEN s LIKE 'completed' THEN 1 END)",
        ),
        (
            [("s", "String")],
            "COUNT(CASE WHEN TRIM(s) = 'completed' THEN 1 END)",
            "COUNT(CASE WHEN s = 'completed' THEN 1 END)",
        ),
    ],
)
@requires_engine
def test_test_data_reaches_both_sides_of_each_literal(fields, authored, returned):
    assert _run(fields, authored, returned).outcome == execute.DIFFERENT


@requires_engine
def test_non_aggregate_return_is_different_not_a_crash():
    for returned in ("amount", "1"):
        finding = _run(AMOUNT_STATUS, "SUM(amount)", returned)
        assert finding.outcome == execute.DIFFERENT
        assert "returned fails: does not run as an aggregate" in finding.detail


@pytest.mark.parametrize(
    "fields, literal",
    [
        ([("d", "Date")], "DATE '9999-12-31'"),
        ([("d", "Date")], "DATE '0001-01-01'"),
        ([("t", "DateTime")], "'9999-12-31 23:59:59'"),
    ],
)
@requires_engine
def test_literals_at_the_end_of_the_calendar_do_not_crash(fields, literal):
    column = fields[0][0]
    authored = f"COUNT(CASE WHEN {column} < {literal} THEN 1 END)"
    returned = f"COUNT(CASE WHEN {column} <= {literal} THEN 1 END)"
    assert _run(fields, authored, returned).outcome == execute.DIFFERENT


@requires_engine
def test_both_sides_failing_on_the_same_rows_counts_as_agreeing():
    cases = [
        ([("x", "Decimal")], "SUM(LN(x))", "SUM(LN(x)) * 1"),
        ([("x", "Float")], "SUM(SQRT(x))", "SUM(SQRT(x)) + 0"),
        (
            AMOUNT_STATUS,
            "SUM(CAST(status AS INTEGER))",
            "SUM(CAST(status AS INTEGER)) * 1",
        ),
    ]
    for fields, authored, returned in cases:
        finding = _run(fields, authored, returned)
        assert finding.outcome == execute.SAME_ON_TEST_DATA, finding
        assert "both sides fail on" in finding.detail
        assert "and an empty table" in finding.detail
        assert "fail on the empty table" not in finding.detail
    finding = _run([("x", "Decimal")], "SUM(LN(x))", "SUM(LN(x)) * 2")
    assert finding.outcome == execute.DIFFERENT


@requires_engine
def test_empty_table_agreement_cannot_hide_failure_on_every_group():
    # Even the group of NULLs fails. Only an empty SUM avoids evaluating the argument.
    value = "-1 - ABS(COALESCE(x, 0))"
    finding = _run([("x", "Integer")], f"SUM(SQRT({value}))", f"SUM(LN({value}))")
    assert finding.outcome == execute.NOT_RUN
    assert "both sides fail on every non-empty group" in finding.detail
    assert "empty table" in finding.detail


@requires_engine
def test_both_sides_fail_even_on_the_empty_table():
    value = "-1 - ABS(COALESCE(SUM(x), 0))"
    finding = _run([("x", "Integer")], f"SQRT({value})", f"LN({value})")
    assert finding.outcome == execute.NOT_RUN
    assert "both sides fail on all test data" in finding.detail


@requires_engine
def test_shared_empty_table_failure_is_reported():
    value = "CASE WHEN COUNT(*) = 0 THEN -1 ELSE 1 END"
    finding = _run([("x", "Integer")], f"SQRT({value})", f"LN({value}) + 1")
    assert finding.outcome == execute.SAME_ON_TEST_DATA
    assert "both sides fail on the empty table" in finding.detail
    assert "and an empty table" not in finding.detail


@requires_engine
def test_shared_failures_are_not_counted_as_matching_results(monkeypatch):
    # One valid result (NULL), one domain error, and a shared empty-table error.
    monkeypatch.setattr(execute, "_test_groups", lambda pools: [[(None,)], [(-1,)]])
    value = "CASE WHEN COUNT(*) = 0 THEN -1 ELSE SUM(x) END"
    finding = _run([("x", "Integer")], f"SQRT({value})", f"SQRT({value}) + 0")
    assert finding.outcome == execute.SAME_ON_TEST_DATA
    assert "same result on 1 of 2 test groups" in finding.detail
    assert "both sides fail on 1 of the groups" in finding.detail
    assert "both sides fail on the empty table" in finding.detail


@requires_engine
def test_difference_on_empty_table_wins_even_if_every_group_fails():
    metric = "SUM(SQRT(-1 - ABS(COALESCE(x, 0))))"
    finding = _run([("x", "Integer")], metric, f"COALESCE({metric}, 0)")
    assert finding.outcome == execute.DIFFERENT
    assert "empty table" in finding.detail
    assert (finding.authored_result, finding.returned_result) == (None, 0)


@requires_engine
def test_difference_survives_shared_empty_table_failure():
    value = "CASE WHEN COUNT(*) = 0 THEN -1 ELSE 1 END"
    finding = _run([("x", "Integer")], f"SQRT({value})", f"LN({value})")
    assert finding.outcome == execute.DIFFERENT
    assert len(finding.rows) == 1
    assert (finding.authored_result, finding.returned_result) == (1, 0)
    assert "both sides fail on the empty table" in finding.detail


@requires_engine
def test_one_side_that_does_not_bind_is_not_run():
    finding = _run(
        AMOUNT_STATUS, "MAX(COALESCE(status, 'n'))", "MAX(COALESCE(status, 0))"
    )
    assert finding.outcome == execute.NOT_RUN
    assert "cannot bind the returned expression" in finding.detail


@requires_engine
def test_one_side_raising_on_some_rows_is_different():
    finding = _run(AMOUNT_STATUS, "SUM(amount)", "SUM(CAST(status AS INTEGER))")
    assert finding.outcome == execute.DIFFERENT
    assert "returned fails: Conversion Error" in finding.detail
    assert len(finding.rows) == 1


@requires_engine
def test_extra_statements_are_refused_and_not_run(tmp_path):
    target = tmp_path / "out.csv"
    smuggled = f"SUM(amount); COPY test_rows TO '{target.as_posix()}'"
    finding = _run(AMOUNT_STATUS, "SUM(amount)", smuggled)
    assert finding.outcome == execute.NOT_RUN
    assert "not a single expression" in finding.detail
    assert not target.exists()


@requires_engine
def test_subquery_in_a_field_is_refused(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    returned = _sales(AMOUNT_STATUS, "SUM(amount) + 1")
    returned["datasets"][0]["fields"][0]["expression"]["sql"] = (
        f"(SELECT LENGTH(content) FROM read_text('{secret.as_posix()}'))"
    )
    (finding,) = execute.check(_sales(AMOUNT_STATUS, "SUM(amount)"), returned).findings
    assert finding.outcome == execute.NOT_RUN
    assert "subquery or statement" in finding.detail


@requires_engine
def test_connections_have_no_file_access(tmp_path):
    import duckdb

    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    con = execute.connect(duckdb)
    with pytest.raises(duckdb.PermissionException):
        con.execute(f"SELECT * FROM read_text('{secret.as_posix()}')")
    with pytest.raises(duckdb.Error):
        con.execute("SET enable_external_access = true")


@requires_engine
def test_connections_are_in_utc_and_stay_there():
    import duckdb

    con = execute.connect(duckdb)
    assert con.execute("SELECT current_setting('TimeZone')").fetchone() == ("UTC",)
    with pytest.raises(duckdb.Error):
        con.execute("SET TimeZone = 'Asia/Tokyo'")


@requires_engine
def test_a_utc_offset_gets_the_same_verdict_in_every_time_zone():
    # A string with a UTC offset is a TIMESTAMPTZ, so the TIMESTAMP column next
    # to it was read in the machine's time zone: in Tokyo the offset form came
    # out a day apart from the same timestamp without the offset. The zone is
    # read when the process starts, so each one runs in a child process.
    fields = [("ts", "DateTime")]
    documents = [
        _sales(fields, "AVG(DATEDIFF(day, sales.ts, '2026-06-01 23:30:00+00'))"),
        _sales(fields, "AVG(DATEDIFF(day, sales.ts, '2026-06-01 23:30:00'))"),
    ]
    child = (
        "import json, sys\n"
        "from interop import portability_execution as execute\n"
        "src, returned = json.load(sys.stdin)\n"
        "(finding,) = execute.check(src, returned, all_rewrites=True).findings\n"
        "print(finding.outcome, finding.detail)\n"
    )
    for zone in ("UTC", "Asia/Tokyo", "America/Los_Angeles"):
        result = subprocess.run(
            [sys.executable, "-c", child],
            input=json.dumps(documents),
            capture_output=True,
            text=True,
            cwd=execute.ROOT,
            env={**os.environ, "TZ": zone},
            check=True,
        )
        assert result.stdout.startswith(execute.SAME_ON_TEST_DATA), (zone, result)


@requires_engine
def test_unsupported_shapes_are_not_run():
    two = _sales(AMOUNT_STATUS, "SUM(sales.amount)")
    two["datasets"].append(copy.deepcopy(two["datasets"][0]))
    two["datasets"][1]["name"] = "returns"
    cases = [
        (
            two,
            _with_metric(two, "m", "SUM(sales.amount) - SUM(returns.amount)"),
            "more than one dataset",
        ),
        (
            _sales(AMOUNT_STATUS, "SUM(amount)"),
            _sales(AMOUNT_STATUS, "SUM(SUM(amount)) OVER ()"),
            "window",
        ),
        (
            _sales(AMOUNT_STATUS, "SUM(amount)"),
            _sales(AMOUNT_STATUS, "(SELECT SUM(amount) FROM sales)"),
            "subquery",
        ),
        (
            _sales(AMOUNT_STATUS, "SUM(amount)"),
            _sales(AMOUNT_STATUS, "SUM(amount"),
            "could not parse",
        ),
    ]
    for src, returned, reason in cases:
        (finding,) = execute.check(src, returned).findings
        assert finding.outcome == execute.NOT_RUN, finding
        assert reason in finding.detail, finding.detail


@requires_engine
def test_vendor_dialect_is_not_run():
    src = _fixture("m0/m0_ossiesql_qualified.ossie.yaml")
    returned = _with_metric(src, "total_amount", "SUM('Sales'[Amount])", dialect="DAX")
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.NOT_RUN
    assert "vendor dialect" in finding.detail


@requires_engine
def test_numeric_field_name_and_reserved_column_name_do_not_break_the_check():
    fields = [(2024, "Integer"), ("_test_row", "Integer")]
    finding = _run(fields, 'SUM("2024") + SUM(_test_row)', 'SUM("2024" + _test_row)')
    assert finding.outcome == execute.DIFFERENT


@requires_engine
def test_rejected_document_produces_a_note():
    # The grader rejects only a missing or empty return, which is what interop
    # passes when an export fails.
    report = execute.check(_sales(AMOUNT_STATUS, "SUM(amount)"), {})
    assert report.rejected is True
    assert "REJECTED" in execute._format(report)


@requires_engine
def test_main_json_emits_json_values(tmp_path, capsys):
    src = _with_metric(
        _fixture("m3/m3_filtered_agg_qualified.ossie.yaml"),
        "completed_amount",
        ELSE_ZERO,
    )
    source = tmp_path / "input.json"
    source.write_text(json.dumps(src), encoding="utf-8")
    path = tmp_path / "returned.json"
    path.write_text(
        json.dumps(_with_metric(src, "completed_amount", NO_ELSE)), encoding="utf-8"
    )
    assert (
        execute.main(["--input", str(source), "--returned", str(path), "--json"]) == 0
    )
    output = json.loads(capsys.readouterr().out)
    (finding,) = output["findings"]
    assert finding["outcome"] == execute.DIFFERENT
    assert (finding["authored_result"], finding["returned_result"]) == (0, None)
    assert finding["rows"] == [[1, "other"]]
    assert output["summary"] == {execute.DIFFERENT: 1}


def test_missing_duckdb_is_not_run(monkeypatch):
    monkeypatch.setitem(sys.modules, "duckdb", None)
    src = _fixture("m3/m3_filtered_agg_qualified.ossie.yaml")
    returned = _with_metric(src, "completed_amount", "SUM(sales.amount)")
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.NOT_RUN
    assert "duckdb is not installed" in finding.detail


def test_main_reports_an_unreadable_document_as_a_harness_error(tmp_path, capsys):
    source = os.path.join(PORTABILITY_DIR, "m0", "m0_sum_bare.ossie.yaml")
    missing = tmp_path / "missing.json"
    assert execute.main(["--input", source, "--returned", str(missing)]) == 2
    assert "error:" in capsys.readouterr().err


def _scoped(authored, returned, metric_name="total"):
    """Two documents whose metric lives in ``datasets[].metrics`` of ``sales``, a
    second dataset declaring a shared ``amount``, and a grade naming the metric
    ``sales.<metric>`` as the grader does since apache/ossie#631. The pinned grader
    may not key it that way yet, so the grade is built here."""

    def document(expression):
        doc = _sales(AMOUNT_STATUS, "SUM(amount)")
        doc.pop("metrics")
        doc["datasets"][0]["metrics"] = [
            {
                "name": metric_name,
                "expression": {"sql": expression},
            }
        ]
        doc["datasets"].append(
            {
                "name": "refunds",
                "source": "db.refunds",
                "fields": [
                    {
                        "name": "amount",
                        "expression": {"sql": "amount"},
                        "datatype": "Decimal",
                    }
                ],
            }
        )
        return doc

    graded = grade.Report()
    graded.findings = [
        grade.Finding("metric", f"sales.{metric_name}", grade.REWRITTEN, detail="")
    ]
    return document(authored), document(returned), graded


@requires_engine
@pytest.mark.parametrize("qualifier", ["source", "SOURCE"])
def test_scoped_source_column_does_not_read_a_dataset_named_source(qualifier):
    src, returned, _ = _scoped(
        f"SUM({qualifier}.amount)", f"SUM({qualifier}.amount * 2)"
    )
    for doc in (src, returned):
        other = doc["datasets"][1]
        other["name"] = "source"
        # Comparing on this dataset would make both sums zero.
        other["fields"][0]["expression"] = {"sql": "amount * 0"}

    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.NOT_RUN
    assert "source column" in finding.detail


@requires_engine
def test_model_metric_can_read_a_dataset_named_source():
    src = _sales(AMOUNT_STATUS, "SUM(source.amount)")
    src["datasets"][0]["name"] = "source"
    returned = _with_metric(src, "m", "SUM(source.amount * 2)")
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.DIFFERENT


@requires_engine
def test_a_dataset_scoped_metric_is_found_and_run():
    # A bare name in a dataset-scoped metric is the home dataset's, even though
    # ``refunds`` declares ``amount`` too.
    src, returned, graded = _scoped(
        "SUM(amount)", "SUM(CASE WHEN status = 'x' THEN amount END)"
    )
    (finding,) = execute.check(src, returned, graded=graded).findings
    assert finding.name == "sales.total"
    assert finding.outcome == execute.DIFFERENT


@requires_engine
def test_scoped_count_star_uses_its_declaring_dataset():
    src, returned, _ = _scoped("COUNT(*)", "COUNT(amount)")
    (finding,) = execute.check(src, returned).findings
    assert finding.name == "sales.total"
    assert finding.outcome == execute.DIFFERENT
    assert (finding.authored_result, finding.returned_result) == (1, 0)


@requires_engine
def test_model_scoped_count_star_still_needs_an_unambiguous_dataset():
    src, returned, _ = _scoped("COUNT(*)", "COUNT(sales.amount)")
    for document in (src, returned):
        document["metrics"] = document["datasets"][0].pop("metrics")
    (finding,) = execute.check(src, returned).findings
    assert finding.outcome == execute.NOT_RUN
    assert "metric references no dataset" in finding.detail


@requires_engine
def test_a_dataset_scoped_metric_requalified_is_same():
    src, returned, graded = _scoped("SUM(amount)", "SUM(sales.amount)")
    (finding,) = execute.check(src, returned, graded=graded).findings
    assert finding.outcome == execute.SAME_ON_TEST_DATA


@requires_engine
def test_a_dataset_scoped_metric_reading_another_dataset_is_not_run():
    src, returned, graded = _scoped("SUM(amount)", "SUM(refunds.amount)")
    (finding,) = execute.check(src, returned, graded=graded).findings
    assert finding.outcome == execute.NOT_RUN
    assert "authored over 'sales', returned over 'refunds'" in finding.detail


def test_a_dataset_scoped_metric_missing_on_return_is_not_run():
    src, returned, graded = _scoped("SUM(amount)", "SUM(amount)")
    returned["datasets"][0]["metrics"][0]["name"] = "renamed"
    (finding,) = execute.check(src, returned, graded=graded).findings
    assert finding.outcome == execute.NOT_RUN


def test_a_precomputed_grade_is_used_as_given():
    src = _fixture("m0/m0_sum_bare.ossie.yaml")
    returned = _fixture("m0/m0_ossiesql_qualified.ossie.yaml")
    graded = grade.grade(src, returned)
    graded.findings = []
    assert execute.check(src, returned, all_rewrites=True, graded=graded).findings == []


def test_a_missing_submodule_names_the_fix(tmp_path):
    with pytest.raises(FileNotFoundError, match="git submodule update --init"):
        execute.grader(tmp_path)
