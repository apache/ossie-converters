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

"""Date units stay keywords while date operands become Cube column references."""

import pytest
import yaml
from _util import by_name

from ossie_cube import IssueType, convert_cube_to_ossie, convert_ossie_to_cube
from ossie_cube.expressions import (
    date_unit_spans,
    replace_bare_identifiers,
    unqualified_column_names,
)


def _expression(text, dialect):
    if dialect == "sql+opaque":
        return {"sql": text, **_expression("ignored", "OSSIE_SQL_2026")}
    if dialect == "sql":
        return {"sql": text}
    return {"nonportable_dialects": [{"dialect": dialect, "expression": text}]}


def _model(text, dialect, scope):
    dataset = {
        "name": "ticket",
        "source": "support.public.ticket",
        "primary_key": ["id"],
        "fields": [
            {
                "name": name,
                "datatype": datatype,
                "expression": _expression(name, dialect),
            }
            for name, datatype in [
                ("id", "Integer"),
                ("created_at", "DateTime"),
                ("resolved_at", "DateTime"),
                ("day", "DateTime"),
            ]
        ],
    }
    model = {"version": "0.3.0.dev0", "name": "support", "datasets": [dataset]}
    item = {
        "name": "elapsed",
        "datatype": "Integer",
        "expression": _expression(text, dialect),
    }
    if scope == "field":
        dataset["fields"].append(item)
    else:
        owner = dataset if scope == "dataset" else model
        owner["metrics"] = [item]
    return model


@pytest.mark.parametrize(
    "dialect", ["sql", "sql+opaque", "ANSI_SQL", "SNOWFLAKE", "DATABRICKS"]
)
@pytest.mark.parametrize("scope", ["field", "model", "dataset"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "DATEDIFF(day, created_at, resolved_at)",
            "DATEDIFF(day, {CUBE}.created_at, {CUBE}.resolved_at)",
        ),
        ("DATEADD(day, 7, created_at)", "DATEADD(day, 7, {CUBE}.created_at)"),
        (
            "DATEDIFF(day, created_at, '2024-12-31')",
            "DATEDIFF(day, {CUBE}.created_at, '2024-12-31')",
        ),
        (
            "DATEADD(day, -1, DATEADD(month, 1, created_at))",
            "DATEADD(day, -1, DATEADD(month, 1, {CUBE}.created_at))",
        ),
        (
            "DATEADD(day, DATEDIFF(day, created_at, resolved_at), created_at)",
            "DATEADD(day, DATEDIFF(day, {CUBE}.created_at, {CUBE}.resolved_at), {CUBE}.created_at)",
        ),
        (
            "DATEDIFF(day, created_at, day)",
            "DATEDIFF(day, {CUBE}.created_at, {CUBE}.day)",
        ),
        ("DATEADD(day, 7, day)", "DATEADD(day, 7, {CUBE}.day)"),
    ],
)
def test_date_operands_are_qualified_without_qualifying_the_unit(
    dialect, scope, text, expected
):
    if scope == "model":
        # Model metrics bind declared fields with dataset-qualified names.
        for name in ["created_at", "resolved_at"]:
            text = text.replace(name, f"ticket.{name}")
        if text.endswith(", day)"):
            text = text[:-4] + "ticket.day)"
    if scope != "field":
        text = f"AVG({text})"
    model = _model(text, dialect, scope)
    files, _ = convert_ossie_to_cube(
        yaml.safe_dump(model), dialect=None if dialect in ("sql", "sql+opaque") else dialect
    )
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    member = by_name(cube["dimensions" if scope == "field" else "measures"])["elapsed"]
    if scope != "field":
        assert member["type"] == "avg"
    # Check the native SQL, since parked metadata can hide a broken export on reimport.
    assert member["sql"] == expected
    restored, _ = convert_cube_to_ossie(files)
    owner = yaml.safe_load(restored)
    if scope != "model":
        owner = owner["datasets"][0]
    item = by_name(owner["fields" if scope == "field" else "metrics"])["elapsed"]
    assert item["expression"] == _expression(text, dialect)


@pytest.mark.parametrize(
    "dialect", [None, "ANSI_SQL", "OSSIE_SQL_2026", "SNOWFLAKE", "DATABRICKS"]
)
def test_unit_is_not_reported_as_a_column(dialect):
    assert unqualified_column_names(
        "DATEDIFF(day, created_at, resolved_at)", dialect
    ) == {"created_at", "resolved_at"}
    assert unqualified_column_names("DATEADD(day, 7, created_at)", dialect) == {
        "created_at"
    }


def test_native_bigquery_keeps_its_unit_last_argument_order():
    model = _model("DATE_DIFF(day, created_at, DAY)", "BIGQUERY", "field")
    files, _ = convert_ossie_to_cube(yaml.safe_dump(model), dialect="BIGQUERY")
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    assert by_name(cube["dimensions"])["elapsed"]["sql"] == (
        "DATE_DIFF({CUBE}.day, {CUBE}.created_at, DAY)"
    )


@pytest.mark.parametrize("model_scope", [False, True])
def test_import_without_a_source_dialect_preserves_the_date_unit(model_scope):
    files = {
        "model.yml": yaml.safe_dump(
            {
                "cubes": [
                    {
                        "name": "ticket",
                        "sql_table": "support.public.ticket",
                        "dimensions": [
                            {
                                "name": "id",
                                "type": "number",
                                "sql": "id",
                                "primary_key": True,
                            }
                        ],
                        "measures": [
                            {
                                "name": "elapsed",
                                "type": "avg",
                                "sql": "DATEDIFF(day, created_at, resolved_at)",
                            }
                        ],
                    }
                ]
            }
        )
    }
    returned, _ = convert_cube_to_ossie(files, scope_native_metrics=not model_scope)
    document = yaml.safe_load(returned)
    metric = (document if model_scope else document["datasets"][0])["metrics"][0]
    qualifier = "ticket" if model_scope else "source"
    assert metric["expression"]["nonportable_dialects"][0]["expression"] == (
        f"AVG(DATEDIFF(day, {qualifier}.created_at, {qualifier}.resolved_at))"
    )


def test_composite_metric_glue_does_not_resolve_a_date_unit_as_a_field():
    model = _model("DATEADD(day, SUM(ticket.id), MAX(day))", "sql", "model")
    # The column named day belongs to another cube, so the aggregates are decomposed.
    model["datasets"][0]["fields"] = [
        f for f in model["datasets"][0]["fields"] if f["name"] != "day"
    ]
    model["datasets"].append(
        {
            "name": "calendar",
            "source": "support.public.calendar",
            "fields": [
                {"name": "day", "datatype": "DateTime", "expression": {"sql": "day"}}
            ],
        }
    )
    files, _ = convert_ossie_to_cube(yaml.safe_dump(model), base_cube="ticket")
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    sql = by_name(cube["measures"])["elapsed"]["sql"]
    assert sql.startswith("DATEADD(day, ")
    assert "{calendar}.day" not in sql


@pytest.mark.parametrize("prefix", ["", " ", "\n"])
@pytest.mark.parametrize(
    "tail", ["revenue", "(revenue)", "tax_rate", "(tax_rate)", "day"]
)
def test_composite_metric_tail_keeps_its_whole_expression_bindings(prefix, tail):
    model = _model(
        f"{prefix}SUM(ticket.id) / COUNT(DISTINCT calendar.id) * {tail}", "sql", "model"
    )
    model["datasets"][0]["fields"].append(
        {"name": "tax_rate", "datatype": "Decimal", "expression": {"sql": "tax_rate"}}
    )
    model["datasets"].append(
        {
            "name": "calendar",
            "source": "support.public.calendar",
            "fields": [
                {"name": "id", "datatype": "Integer", "expression": {"sql": "id"}}
            ],
        }
    )
    model["metrics"].append(
        {"name": "revenue", "expression": {"sql": "SUM(ticket.id)"}}
    )
    files, _ = convert_ossie_to_cube(yaml.safe_dump(model), base_cube="ticket")
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    sql = by_name(cube["measures"])["elapsed"]["sql"]
    expected = (
        tail.replace("revenue", "{revenue}")
        .replace("tax_rate", "{CUBE}.tax_rate")
        .replace("day", "{CUBE}.day")
    )
    assert sql.endswith(" * " + expected)


@pytest.mark.parametrize("function", ["DATEADD", "DATEDIFF"])
def test_databricks_two_argument_date_call_keeps_its_first_operand(function):
    text = f"{function}(day, SUM(ticket.id)) + MAX(calendar.day)"
    model = _model(text, "DATABRICKS", "model")
    model["datasets"][0]["fields"] = [
        f for f in model["datasets"][0]["fields"] if f["name"] != "day"
    ]
    model["metrics"].append(
        {
            "name": "day",
            "expression": _expression("MAX(ticket.created_at)", "DATABRICKS"),
        }
    )
    model["datasets"].append(
        {
            "name": "calendar",
            "source": "support.public.calendar",
            "fields": [
                {"name": "day", "datatype": "DateTime", "expression": {"sql": "day"}}
            ],
        }
    )
    files, _ = convert_ossie_to_cube(
        yaml.safe_dump(model), base_cube="ticket", dialect="DATABRICKS"
    )
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    sql = by_name(cube["measures"])["elapsed"]["sql"]
    assert sql.startswith(function + "({day}, ")


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "CONCAT('__ossie_ref_0__', username)",
            "CONCAT('__ossie_ref_0__', {CUBE}.username)",
        ),
        (
            "CONCAT('__ossie_ref_0__', ticket.created_at, username)",
            "CONCAT('__ossie_ref_0__', {CUBE}.created_at, {CUBE}.username)",
        ),
    ],
)
def test_literal_that_looks_like_a_reference_marker_is_preserved(text, expected):
    files, _ = convert_ossie_to_cube(yaml.safe_dump(_model(text, "sql", "field")))
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    assert by_name(cube["dimensions"])["elapsed"]["sql"] == expected


def test_bigquery_dotted_path_with_a_unit_named_head_keeps_its_cube_reference():
    model = _model(
        "SUM(ticket.id) / COUNT(calendar.id) * day.`payload.tax_rate`",
        "BIGQUERY",
        "model",
    )
    for name, field in [("calendar", "id"), ("day", "payload")]:
        model["datasets"].append(
            {
                "name": name,
                "source": f"support.public.{name}",
                "fields": [
                    {"name": field, "datatype": "Integer", "expression": {"sql": field}}
                ],
            }
        )
    files, _ = convert_ossie_to_cube(
        yaml.safe_dump(model), base_cube="ticket", dialect="BIGQUERY"
    )
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    assert by_name(cube["measures"])["elapsed"]["sql"].endswith(
        " * {day}.`payload.tax_rate`"
    )


def test_composite_unit_marker_cannot_overwrite_a_real_member():
    model = _model(
        "DATEADD(day, SUM(ticket.id), ticket.__ossie_unit_8__) = MAX(calendar.day)",
        "sql",
        "model",
    )
    model["datasets"][0]["fields"].append(
        {
            "name": "__ossie_unit_8__",
            "datatype": "DateTime",
            "expression": {"sql": "created_at"},
        }
    )
    model["datasets"].append(
        {
            "name": "calendar",
            "source": "support.public.calendar",
            "fields": [
                {"name": "day", "datatype": "DateTime", "expression": {"sql": "day"}}
            ],
        }
    )
    files, _ = convert_ossie_to_cube(yaml.safe_dump(model), base_cube="ticket")
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    sql = by_name(cube["measures"])["elapsed"]["sql"]
    assert sql.startswith("DATEADD(day, ")
    assert "{CUBE.__ossie_unit_8__}" in sql


def test_replacement_value_that_looks_like_a_reference_marker_is_preserved():
    assert (
        replace_bare_identifiers(
            "{other} + amount", {"amount": "__ossie_ref_0__.amount"}
        )
        == "{other} + __ossie_ref_0__.amount"
    )
    model = {
        "version": "0.3.0.dev0",
        "name": "support",
        "datasets": [
            {
                "name": "__ossie_ref_0__",
                "source": "support.public.ref",
                "fields": [
                    {
                        "name": "amount",
                        "datatype": "Decimal",
                        "expression": {"sql": "amount"},
                    }
                ],
            }
        ],
        "metrics": [
            {
                "name": "total",
                "datatype": "Decimal",
                "expression": {"sql": "SUM(amount)"},
            }
        ],
    }
    files, _ = convert_ossie_to_cube(yaml.safe_dump(model))
    cube = yaml.safe_load(files["model/cubes/__ossie_ref_0__.yml"])["cubes"][0]
    assert by_name(cube["measures"])["total"]["sql"] == "{CUBE}.amount"


def test_composite_unit_marker_cannot_overwrite_attributed_cube_name():
    model = _model(
        "DATEADD(day, SUM(ticket.id), other_value) + MAX(calendar.day)",
        "sql",
        "model",
    )
    model["datasets"].extend(
        [
            {
                "name": "__ossie_unit_8__",
                "source": "support.public.unit",
                "fields": [
                    {
                        "name": "other_value",
                        "datatype": "DateTime",
                        "expression": {"sql": "other_value"},
                    }
                ],
            },
            {
                "name": "calendar",
                "source": "support.public.calendar",
                "fields": [
                    {
                        "name": "day",
                        "datatype": "DateTime",
                        "expression": {"sql": "day"},
                    }
                ],
            },
        ]
    )
    files, _ = convert_ossie_to_cube(yaml.safe_dump(model), base_cube="ticket")
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    sql = by_name(cube["measures"])["elapsed"]["sql"]
    assert sql.startswith("DATEADD(day, ")
    assert "{__ossie_unit_8__.other_value}" in sql


@pytest.mark.parametrize(
    ("dialect", "literal"),
    [
        ("BIGQUERY", "r'day'"),
        ("DATABRICKS", "r'day'"),
        ("SNOWFLAKE", "$$day$$"),
    ],
)
def test_date_unit_spans_ignore_raw_and_dollar_quoted_strings(dialect, literal):
    expr = f"SUM(ticket.id) / COUNT(calendar.id) + CASE WHEN status = {literal} THEN 1 ELSE 0 END"
    assert date_unit_spans(expr, dialect) == []


@pytest.mark.parametrize("scope", ["field", "dataset", "model"])
@pytest.mark.parametrize("part", [
    "Extract(DayOfWeek FROM {date})",
    "date_part /* unit */ ('DayOfWeek', {date})",
])
def test_export_warns_when_portable_weekday_is_emitted(scope, part):
    operand = part.format(date="ticket.created_at" if scope == "model" else "created_at")
    sql = operand if scope == "field" else f"SUM({operand})"
    files, issues = convert_ossie_to_cube(yaml.safe_dump(_model(sql, "sql", scope)))
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    member = by_name(cube["dimensions" if scope == "field" else "measures"])["elapsed"]
    assert "dayofweek" in member["sql"].lower()
    warnings = [issue for issue in issues if "DAYOFWEEK" in issue.detail]
    assert len(warnings) == 1
    assert "elapsed" in warnings[0].element_name
    assert "Sunday = 7" in warnings[0].detail


@pytest.mark.parametrize("text", [
    "EXTRACT(YEAR FROM created_at)",
    "DATE_PART('isodow', created_at)",
    "DAYOFWEEK(created_at)",
    "LENGTH('EXTRACT(DAYOFWEEK FROM created_at)')",
    "EXTRACT(YEAR FROM created_at) /* DATE_PART('dayofweek', created_at) */",
])
def test_other_expressions_do_not_warn_about_weekdays(text):
    _, issues = convert_ossie_to_cube(yaml.safe_dump(_model(text, "sql", "field")))
    assert not any("DAYOFWEEK" in issue.detail for issue in issues)


@pytest.mark.parametrize("dialect", ["POSTGRES", "OSSIE_SQL_2026"])
def test_only_top_level_sql_can_trigger_the_weekday_warning(dialect):
    text = "EXTRACT(DAYOFWEEK FROM created_at)"
    model = _model(text, dialect, "field")
    if dialect == "POSTGRES":
        expression = model["datasets"][0]["fields"][-1]["expression"]
        expression["sql"] = text
        expression["nonportable_dialects"][0]["expression"] = "EXTRACT(ISODOW FROM created_at)"
    files, issues = convert_ossie_to_cube(yaml.safe_dump(model), dialect=dialect)
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    dimensions = by_name(cube.get("dimensions") or [])
    if dialect == "POSTGRES":
        assert "ISODOW" in dimensions["elapsed"]["sql"]
    else:
        assert "elapsed" not in dimensions
        assert issues.of_type(IssueType.NO_USABLE_DIALECT)
    assert not any("DAYOFWEEK" in issue.detail for issue in issues)


def test_explicit_warehouse_weekday_with_matching_portable_text_is_quiet():
    sql = "EXTRACT(DAYOFWEEK FROM created_at)"
    model = _model(sql, "SNOWFLAKE", "field")
    model["datasets"][0]["fields"][-1]["expression"]["sql"] = sql
    _, issues = convert_ossie_to_cube(yaml.safe_dump(model), dialect="SNOWFLAKE")
    assert not any("DAYOFWEEK" in issue.detail for issue in issues)


def test_stashed_sql_replacing_portable_weekday_is_quiet():
    from ossie_cube._common import write_stash

    model = _model("EXTRACT(DAYOFWEEK FROM created_at)", "sql", "field")
    field = model["datasets"][0]["fields"][-1]
    write_stash(field, {"sql": "EXTRACT(ISODOW FROM {CUBE}.created_at)"})
    files, issues = convert_ossie_to_cube(yaml.safe_dump(model))
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    assert "ISODOW" in by_name(cube["dimensions"])["elapsed"]["sql"]
    assert not any("DAYOFWEEK" in issue.detail for issue in issues)


def test_repeated_weekday_in_metric_reports_one_issue():
    sql = ("SUM(CASE WHEN EXTRACT(DAYOFWEEK FROM created_at) = 7 "
           "OR DATE_PART('dayofweek', resolved_at) = 7 THEN 1 ELSE 0 END)")
    _, issues = convert_ossie_to_cube(yaml.safe_dump(_model(sql, "sql", "dataset")))
    assert sum("DAYOFWEEK" in issue.detail for issue in issues) == 1


def test_export_warns_when_weekday_moves_into_a_cube_filter():
    text = "SUM(CASE WHEN (EXTRACT(DAYOFWEEK FROM ticket.created_at) = 7) THEN ticket.id END)"
    files, issues = convert_ossie_to_cube(yaml.safe_dump(_model(text, "sql", "model")))
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    measure = by_name(cube["measures"])["elapsed"]
    assert "DAYOFWEEK" in measure["filters"][0]["sql"]
    assert sum("DAYOFWEEK" in issue.detail for issue in issues) == 1


def test_geo_half_weekday_warning_uses_the_dimension_issue_name():
    from ossie_cube._common import write_stash

    model = _model("DATE_PART('dayofweek', created_at)", "sql", "field")
    fields = model["datasets"][0]["fields"]
    latitude = fields[-1]
    latitude["name"] = "home_latitude"
    longitude = {"name": "home_longitude", "datatype": "Float", "expression": {"sql": "resolved_at"}}
    fields.append(longitude)
    write_stash(latitude, {"geo": {"of": "home", "part": "latitude"}})
    write_stash(longitude, {"geo": {"of": "home", "part": "longitude"}})
    files, issues = convert_ossie_to_cube(yaml.safe_dump(model))
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    assert "dayofweek" in by_name(cube["dimensions"])["home"]["latitude"]["sql"].lower()
    assert [issue.element_name for issue in issues if "DAYOFWEEK" in issue.detail] == [
        "ticket.home_latitude"]


def test_member_reading_a_weekday_through_a_reference_is_not_reported():
    model = _model("EXTRACT(DAYOFWEEK FROM created_at)", "sql", "field")
    model["datasets"][0]["fields"].append(
        {"name": "is_weekend", "datatype": "Boolean", "expression": {"sql": "ticket.elapsed IN (6, 7)"}})
    files, issues = convert_ossie_to_cube(yaml.safe_dump(model))
    cube = yaml.safe_load(files["model/cubes/ticket.yml"])["cubes"][0]
    assert by_name(cube["dimensions"])["is_weekend"]["sql"] == "{CUBE.elapsed} IN (6, 7)"
    assert [issue.element_name for issue in issues if "DAYOFWEEK" in issue.detail] == [
        "ticket.elapsed"]
