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

"""Portable DATEDIFF must bind two operands and no date-part field."""

import pytest

from ossie_holistics import ossie_to_aml, sqlrefs

PARTS = ("year", "quarter", "month", "week", "day", "hour", "minute", "second")
PORTABLE = "OSSIE_SQL_2026"


def convert(body, target, *, override=None):
    expression = {"sql": body}
    if override:
        expression["nonportable_dialects"] = [{"dialect": target, "expression": override}]
    document = {
        "name": "shop",
        "datasets": [
            {
                "name": "sales",
                "source": "public.sales",
                "fields": [{"name": n, "expression": {"sql": n}} for n in ("a", "b", "week")],
            }
        ],
        "metrics": [{"name": "elapsed", "expression": expression}],
    }
    result = ossie_to_aml.convert(document, target, data_source_name="warehouse")
    model = dict(result.files)["sales.model.aml"]
    return model.split("measure elapsed {")[1].split("definition: @sql ")[1].split(";;")[
        0
    ], result.issues


@pytest.mark.parametrize("part", PARTS)
@pytest.mark.parametrize("target", sorted(sqlrefs.SQLGLOT_DIALECT))
def test_export_portable_datediff(target, part):
    call = f"SUM(DATEDIFF({part}, sales.a, sales.b))"
    body, issues = convert(call, target)
    start, end = "{{ a }}", "{{ b }}"
    assert "#SOURCE" not in body and "{{ week }}" not in body
    assert start in body and end in body
    if target in ("ANSI_SQL", "BIGQUERY") or (part == "week" and target in ("SNOWFLAKE", "REDSHIFT")):
        assert issues.has_errors()
        assert any("DATEDIFF" in i.message and target in (i.remedy or "") for i in issues.issues)
        assert body == f"SUM(DATEDIFF({part}, {start}, {end}))"
        return

    assert not issues.has_errors()
    if target == PORTABLE:
        assert body == f"SUM(DATEDIFF({part}, {start}, {end}))"
    elif target == "CLICKHOUSE":
        assert body.lower() == f"sum(datediff('{part}', {start}, {end}))"
    elif target in ("SNOWFLAKE", "REDSHIFT"):
        assert body == f"SUM(DATEDIFF({part.upper()}, {start}, {end}))"
    else:
        left = f"DATE_TRUNC('{part.upper()}', {start})"
        right = f"DATE_TRUNC('{part.upper()}', {end})"
        if target == "POSTGRES":
            assert body.index(right) < body.index(left)
        elif target == "TRINO":
            assert body == f"SUM(DATE_DIFF('{part.upper()}', {left}, {right}))"
        else:
            assert body == f"SUM(DATEDIFF({part.upper()}, {left}, {right}))"


def test_only_the_unit_is_special():
    sql = "DaTeDiFf(/* part */ WeEk, COALESCE(t.week, a), b) + DATEDIFF(day, b, week)"
    assert [sql[c.start : c.end] for c in sqlrefs.columns(sql, PORTABLE)] == [
        "t.week",
        "a",
        "b",
        "b",
        "week",
    ]
    assert sqlrefs.window_grouping(f"SUM(x) OVER (ORDER BY {sql})", PORTABLE) == [
        "t.week",
        "a",
        "b",
        "week",
    ]
    rendered = sqlrefs.transpile(sql, PORTABLE, "POSTGRES")
    assert "DATE_TRUNC('WEEK', COALESCE(t.week, a))" in rendered
    assert "DATE_TRUNC('DAY', week)" in rendered


@pytest.mark.parametrize(
    "args",
    [
        "a, b",
        "day, a, b, c",
        "fortnight, a, b",
        "'day', a, b",
        '"week", a, b',
        "t.week, a, b",
        "day, , b",
        "day, , a, b",
        ",day,a,b",
        "day,a,b,",
        "day, *, b",
        "day, a, t.*",
    ],
)
def test_invalid_portable_calls_are_not_rendered_as_valid_sql(args):
    with pytest.raises(sqlrefs.UnparseableSQL):
        sqlrefs.transpile(f"DATEDIFF({args})", PORTABLE, "POSTGRES")


def test_explicit_target_wins_and_literals_are_untouched():
    body, issues = convert(
        "SUM(DATEDIFF(week, sales.a, sales.b))",
        "POSTGRES",
        override="MAX(sales.week) + LENGTH('DATEDIFF(day, a, b)')",
    )
    assert not issues.has_errors()
    assert body == "MAX({{ week }}) + LENGTH('DATEDIFF(day, a, b)')"
    assert sqlrefs.columns("DATEDIFF(a, b)", "ANSI_SQL") == sqlrefs.columns("DATEDIFF(a, b)", "POSTGRES")


def test_nested_calls_and_qualified_names():
    sql = "DATEDIFF(day, CASE WHEN DATEDIFF(week, a, b) > 0 THEN a ELSE b END, c)"
    assert sqlrefs.transpile(sql, PORTABLE, "CLICKHOUSE").lower() == (
        "datediff('day', case when datediff('week', a, b) > 0 then a else b end, c)"
    )
    assert (
        sqlrefs.transpile("tools.DATEDIFF(day, a, b)", PORTABLE, "POSTGRES")
        == "tools.DATEDIFF(day, a, b)"
    )
    with pytest.raises(sqlrefs.UnparseableSQL):
        sqlrefs.transpile('"DATEDIFF"(week, a, b)', PORTABLE, "POSTGRES")


def test_aql_does_not_pass_the_date_part_through_as_a_metric():
    from ossie_holistics import aql

    sql = "SUM(DATEDIFF(week, orders.placed, shipments.shipped))"
    assert not aql.translates(sql, PORTABLE)


def test_metric_named_like_part_cannot_move_a_measure_to_another_model():
    result = ossie_to_aml.convert(
        {
            "name": "shop",
            "datasets": [{"name": n, "source": n} for n in ("orders", "costs")],
            "metrics": [
                {"name": "week", "expression": {"sql": "SUM(costs.amount)"}},
                {"name": "elapsed", "expression": {"sql": "SUM(DATEDIFF(week, orders.a, orders.b))"}},
            ],
        },
        "CLICKHOUSE",
        data_source_name="warehouse",
    )
    assert not result.issues.has_errors()
    assert "measure elapsed {" in dict(result.files)["orders.model.aml"]


@pytest.mark.parametrize("literal", ["NULL", "'2024-01-01'"])
def test_postgres_can_resolve_the_truncation_of_a_literal(literal):
    body, issues = convert(f"SUM(DATEDIFF(day, {literal}, sales.b))", "POSTGRES")
    assert not issues.has_errors()
    assert f"DATE_TRUNC('DAY', CAST({literal} AS TIMESTAMP))" in body


@pytest.mark.parametrize("args", ["DATEADD(day, 1, a), b", "a, COALESCE(b, DATEADD(day, 1, c))"])
def test_untranslated_dateadd_cannot_introduce_a_second_false_column(args):
    with pytest.raises(sqlrefs.UnparseableSQL, match="DATEADD"):
        sqlrefs.transpile(f"DATEDIFF(week, {args})", PORTABLE, "POSTGRES")


def test_an_unrelated_date_diff_is_not_an_ossie_datediff():
    sql = "DATE_DIFF(b, a, week)"
    assert sqlrefs.transpile(sql, PORTABLE, "POSTGRES") == sqlrefs.transpile(sql, "ANSI_SQL", "POSTGRES")


def test_unsupported_rendering_does_not_poison_the_next_export():
    sql = "SUM(DATEDIFF(week, sales.a, sales.b))"
    _, issues = convert(sql, "BIGQUERY")
    assert issues.has_errors()
    body, issues = convert(sql, "BIGQUERY", override="SUM(DATE_DIFF(sales.b, sales.a, ISOWEEK))")
    assert not issues.has_errors()
    assert body == "SUM(DATE_DIFF({{ b }}, {{ a }}, ISOWEEK))"


@pytest.mark.parametrize("sql", ["DATEDIFF(day a, b)", "DATEDIFF(day, a b)", "DATEDIFF(day, a, b"])
def test_incomplete_call_is_not_silently_repaired(sql):
    with pytest.raises(sqlrefs.UnparseableSQL):
        sqlrefs.transpile(sql, PORTABLE, "POSTGRES")


def test_error_is_visible_to_the_cli_and_a_retry_can_use_a_target_body(tmp_path):
    from ossie_holistics import _yaml
    from ossie_holistics.cli import main

    field = {"name": "duration", "expression": {"sql": "DATEDIFF(week, a, b)"}}
    doc = {"name": "shop", "datasets": [{"name": "orders", "source": "orders", "fields": [field]}]}
    path = tmp_path / "model.yaml"
    issues = tmp_path / "issues.yaml"
    args = [
        "to-aml",
        str(path),
        "-o",
        str(tmp_path / "aml"),
        "--issues",
        str(issues),
        "--data-source-name",
        "warehouse",
        "--sql-dialect",
        "SNOWFLAKE",
        "--force",
    ]
    path.write_text(_yaml.dump(doc))
    assert main(args) == 1
    assert any(
        i["severity"] == "ERROR" and i["object_ref"] == "orders.duration"
        for i in _yaml.load(issues.read_text())
    )
    field["expression"]["nonportable_dialects"] = [
        {"dialect": "SNOWFLAKE", "expression": "DATEDIFF(week, a, b)"}
    ]
    path.write_text(_yaml.dump(doc))
    assert main(args) == 0
    assert (
        "DATEDIFF(week, {{ #SOURCE.a }}, {{ #SOURCE.b }})"
        in (tmp_path / "aml/orders.model.aml").read_text()
    )


def test_nested_failure_names_the_inner_call_that_blocked_rendering():
    # The outer expression depends on the result of the inner date comparison.
    sql = "DATEDIFF(week, a, CASE WHEN DATEDIFF(month, c, b) > 0 THEN b ELSE c END)"
    with pytest.raises(sqlrefs.UnparseableSQL, match=r"DATEDIFF\(MONTH, .*BIGQUERY"):
        sqlrefs.transpile(sql, PORTABLE, "BIGQUERY")
