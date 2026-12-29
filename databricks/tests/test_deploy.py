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

import copy

import pytest
import yaml
from conftest import assert_golden, fixture, warnings_of

from ossie_databricks import (
    ConversionError,
    compile_ossie_wide_table_query,
    convert_ossie_model_from_databricks,
    deploy_ossie_model_to_databricks,
)


def _deploy(model, catalog="main"):
    return deploy_ossie_model_to_databricks(model, catalog=catalog, schema="sales")


def test_retail():
    result = _deploy(fixture("retail.ossie.yaml"))
    assert_golden("deploy_retail", {"files": result.value, "warnings": warnings_of(result)})


@pytest.mark.parametrize("char", ["a", "金", "🛒"])
@pytest.mark.parametrize("length", [254, 255, 256])
def test_display_name_limit(char, length):
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    orders = model["datasets"][0]
    title = char * length
    orders["fields"][2]["display_name"] = title
    orders["metrics"][0]["display_name"] = title
    result = _deploy(model)
    view = yaml.safe_load(result.value["metric_views/orders.yaml"])
    assert view["dimensions"][2]["display_name"] == title[:255]
    assert view["measures"][0]["display_name"] == title[:255]
    stored = yaml.safe_load(result.value["retail.ossie.yaml"])["datasets"][0]
    assert stored["fields"][2]["display_name"] == title
    assert stored["metrics"][0]["display_name"] == title
    warnings = [w for w in result.warnings if w.code == "DISPLAY_NAME_TRUNCATED"]
    expected = ["datasets[orders].fields[Order Date]", "datasets[orders].metrics[revenue]"]
    assert [w.path for w in warnings] == (expected if length > 255 else [])
    for warning in warnings:
        assert "255" in warning.message


def test_truncated_titles_keep_distinct_members_and_independent_warnings():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    orders = model["datasets"][0]
    prefix = "x" * 255
    orders["fields"][0]["display_name"] = prefix + "A"
    orders["fields"][1]["display_name"] = prefix + "B"
    orders["fields"][2]["label"] = prefix + "C"
    orders["fields"][0]["ai_context"] = {"synonyms": [prefix + "D"]}
    result = _deploy(model)
    fields = yaml.safe_load(result.value["metric_views/orders.yaml"])["dimensions"]
    assert [(f["name"], f["expr"], f.get("display_name")) for f in fields[:2]] == [
        ("order_id", "o_orderkey", prefix),
        ("customer_id", "o_custkey", prefix),
    ]
    assert "display_name" not in fields[2]
    assert [
        (w.path, w.code) for w in result.warnings if w.path.startswith("datasets[orders].fields")
    ] == [
        ("datasets[orders].fields[order_id]", "DISPLAY_NAME_TRUNCATED"),
        ("datasets[orders].fields[order_id]", "SYNONYMS_TRUNCATED"),
        ("datasets[orders].fields[customer_id]", "DISPLAY_NAME_TRUNCATED"),
    ]


def test_compiled_view_warns_only_for_members_of_the_query():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    title = "x" * 256
    model["datasets"][0]["metrics"][0]["display_name"] = title
    model["datasets"][1]["fields"][0]["display_name"] = title
    result = compile_ossie_wide_table_query(model, {"metrics": ["orders.revenue"]})
    assert [w.path for w in result.warnings if w.code == "DISPLAY_NAME_TRUNCATED"] == [
        "datasets[orders].metrics[revenue]"
    ]
    assert title[:255] in result.value[0]
    assert title not in result.value[0]


def test_query_source():
    result = _deploy(fixture("sources.ossie.yaml"))
    view = result.value["metric_views/customer_totals.yaml"]
    assert "source: |-\n  SELECT o_custkey, SUM(o_totalprice) AS total\n" in view
    assert "  GROUP BY o_custkey\ndimensions:" in view
    assert warnings_of(result) == [
        "[METRIC_NOT_PORTABLE] at datasets[customer_totals].metrics[total]: the portable "
        "expression reads source columns, which the metric view does not expose; the metric only "
        "evaluates the measure"
    ]


def test_object_without_a_databricks_expression_is_rejected():
    """A metric view without one of its members would give the rewritten model another meaning."""
    model = yaml.safe_load(fixture("sources.ossie.yaml"))
    dax = {"nonportable_dialects": [{"dialect": "DAX", "expression": "COUNTROWS(orders)"}]}
    model["datasets"][0]["metrics"] = [
        {"name": "rows", "expression": dax},
        {"name": "trimmed", "expression": {"sql": "COUNT(TRIM(source.o_orderstatus))"}},
    ]
    with pytest.raises(ConversionError) as error:
        _deploy(model)
    assert str(error.value) == (
        "dataset orders has no metric view:\n"
        "  metrics[rows]: no DATABRICKS entry and no sql; the DAX text is not read as "
        "Databricks SQL\n"
        "  metrics[trimmed]: no verified translation for TRIM"
    )


def test_other_dialect_entry_is_not_read():
    """`deploy` reads `sql` and the `DATABRICKS` entry. Another entry is not Databricks SQL."""
    model = yaml.safe_load(fixture("databricks_first.ossie.yaml"))
    with pytest.raises(ConversionError, match=r"fields\[status\].*the ANSI_SQL text is not read"):
        _deploy(model)
    status = next(f for f in model["datasets"][0]["fields"] if f["name"] == "status")
    status["expression"]["nonportable_dialects"][0]["dialect"] = "OSSIE_SQL_2026"
    with pytest.raises(ConversionError, match=r"the OSSIE_SQL_2026 text is not read"):
        _deploy(model)


def test_datasets_are_distinct_names_on_databricks():
    model = yaml.safe_load(fixture("sources.ossie.yaml"))
    for name in ("order lines", "Order Lines"):
        model["datasets"].append({**model["datasets"][0], "name": name})
    with pytest.raises(ConversionError, match="order lines and Order Lines are one name"):
        _deploy(model)


def test_names_are_quoted():
    model = fixture("sources.ossie.yaml").replace("name: orders", "name: order lines")
    view = _deploy(model, catalog="dev-catalog").value["metric_views/order lines.yaml"]
    assert view.startswith("# Metric view: `dev-catalog`.sales.`order lines`\nversion: '1.1'\n")


def test_dataset_name_must_be_a_file_name():
    model = fixture("sources.ossie.yaml").replace("name: orders", "name: a/b")
    with pytest.raises(ConversionError, match="file name"):
        _deploy(model)


def test_target_cannot_equal_source():
    # The orders dataset reads main.raw.orders; deploying into main.raw would make the
    # metric view read its own source table.
    with pytest.raises(ConversionError, match="read by a dataset source"):
        deploy_ossie_model_to_databricks(
            fixture("sources.ossie.yaml"), catalog="main", schema="raw"
        )


def test_query_source_cannot_read_the_target():
    # A query source that reads the table the dataset deploys onto is also a collision.
    model = {
        "version": "0.3.0.dev0",
        "name": "q",
        "datasets": [
            {
                "name": "orders",
                "source": "SELECT * FROM main.sales.orders WHERE o_orderstatus = 'F'",
                "fields": [{"name": "order_id", "expression": {"sql": "o_orderkey"}}],
            }
        ],
    }
    with pytest.raises(ConversionError, match="read by a dataset source"):
        deploy_ossie_model_to_databricks(model, catalog="main", schema="sales")


def test_multi_table_query_source_is_not_a_collision():
    # A query source naming several dotted tables must not crash or read as one table.
    model = {
        "version": "0.3.0.dev0",
        "name": "joins",
        "datasets": [
            {
                "name": "joined",
                "source": "SELECT o.o_custkey FROM main.raw.orders o "
                "JOIN main.raw.customers c ON o.o_custkey = c.c_custkey",
                "fields": [{"name": "customer_id", "expression": {"sql": "o_custkey"}}],
            }
        ],
    }
    result = _deploy(model)
    assert "metric_views/joined.yaml" in result.value


def test_model_metrics_and_relationships_are_semantic_objects_not_omissions():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][0]["metrics"] = [
        m for m in model["datasets"][0]["metrics"] if m["name"] != "discount"
    ]
    original = copy.deepcopy(model)
    result = _deploy(model)
    assert result.warnings == []
    rewritten = yaml.safe_load(result.value["retail.ossie.yaml"])
    assert rewritten["metrics"] == original["metrics"]
    assert rewritten["relationships"] == original["relationships"]
    view = yaml.safe_load(result.value["metric_views/orders.yaml"])
    assert "joins" not in view
    assert not {"revenue_per_customer", "average_amount"} & {m["name"] for m in view["measures"]}
    assert model == original


@pytest.mark.parametrize(
    "missing,dialect",
    [
        (missing, dialect)
        for missing in ("source_column", "unexported_field")
        for dialect in (None, "DATABRICKS", "ANSI_SQL")
    ]
    + [("unexported_metric", dialect) for dialect in (None, "DATABRICKS")],
)
def test_model_metric_cannot_read_an_unexposed_view_member(dialect, missing):
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    dataset = model["datasets"][0]
    if missing == "source_column":
        expression = "SUM(orders.o_totalprice)"
        unavailable = "o_totalprice"
    elif missing == "unexported_field":
        dataset["fields"].append(
            {
                "name": "hidden_value",
                "expression": {"nonportable_dialects": [{"dialect": "DAX", "expression": "1"}]},
            }
        )
        expression = "SUM(orders.hidden_value)"
        unavailable = "hidden_value"
    else:
        dataset["metrics"].append(
            {
                "name": "hidden_measure",
                "expression": {"nonportable_dialects": [{"dialect": "DAX", "expression": "1"}]},
            }
        )
        expression = (
            "MEASURE(orders.hidden_measure)"
            if dialect == "DATABRICKS"
            else "AGG(orders.hidden_measure)"
        )
        unavailable = "hidden_measure"
    model["metrics"] = [
        {
            "name": "unavailable",
            "expression": (
                {"sql": expression}
                if dialect is None
                else {"nonportable_dialects": [{"dialect": dialect, "expression": expression}]}
            ),
        }
    ]
    # A member without a Databricks expression is rejected before the model metrics are checked.
    exposed = missing == "source_column"
    match = "cannot be evaluated over the metric views" if exposed else "has no metric view"
    with pytest.raises(ConversionError, match=match) as error:
        _deploy(model)
    assert not exposed or "unavailable" in str(error.value)
    assert unavailable in str(error.value)


def test_model_metric_keeps_qualified_case_insensitive_and_measure_references():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["metrics"][0]["expression"]["sql"] = (
        "AGG(ORDERS.REVENUE) / COUNT(DISTINCT CUSTOMERS.CUSTOMER_ID)"
    )
    model["metrics"][1]["expression"]["sql"] = "AVG(orders.amount)"
    result = _deploy(model)
    assert yaml.safe_load(result.value["retail.ossie.yaml"])["metrics"] == model["metrics"]


def test_non_sql_model_metric_is_retained_without_an_omission_warning():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["metrics"] = [
        {
            "name": "dax",
            "expression": {
                "nonportable_dialects": [{"dialect": "DAX", "expression": "COUNTROWS(Orders)"}],
            },
        }
    ]
    result = _deploy(model)
    assert not any(w.path.startswith("metrics[") for w in result.warnings)
    assert yaml.safe_load(result.value["retail.ossie.yaml"])["metrics"] == model["metrics"]


@pytest.mark.parametrize(
    "expression",
    [
        "MEASURE(orders.revenue) / COUNT(DISTINCT customers.customer_id)",
        "MEASURE(ORDERS.REVENUE) + MEASURE(orders.big_orders)",
        "MEASURE(orders.revenue)",
        "MEASURE(orders.`revenue`) + COUNT_IF(orders.status = 'X')",
        "MEASURE(orders.revenue) OVER (PARTITION BY orders.status)",
        "MEASURE(orders.revenue) FILTER (WHERE orders.status = 'X')",
        "my_udfs.MEASURE(orders.amount)",
        "catalog.my_udfs.MEASURE(orders.amount)",
    ],
)
def test_native_model_metric_can_evaluate_generated_measures(expression):
    model = yaml.safe_load(fixture("databricks_first.ossie.yaml"))
    # `deploy` does not read the ANSI_SQL entry of this field.
    status = next(f for f in model["datasets"][0]["fields"] if f["name"] == "status")
    status["expression"] = {"sql": "o_orderstatus"}
    model["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"] = expression
    result = _deploy(model)
    rewritten = yaml.safe_load(result.value["databricks_first.ossie.yaml"])
    assert rewritten["metrics"] == model["metrics"]
    assert not any(w.path.startswith("metrics[") for w in result.warnings)


def test_model_metric_reference_check_honors_portable_expression_precedence():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["metrics"][1]["expression"]["nonportable_dialects"] = [
        {"dialect": "OSSIE_SQL_2026", "expression": "AVG(orders.missing_source_column)"}
    ]
    result = _deploy(model)
    assert yaml.safe_load(result.value["retail.ossie.yaml"])["metrics"] == model["metrics"]


@pytest.mark.parametrize(
    "expression",
    [
        "SUM(orders.revenue)",
        "MEASURE(orders.revenue) + SUM(orders.revenue)",
        "MEASURE(orders.amount)",
        "MEASURE(orders.revenue, orders.discount)",
        "MEASURE()",
        "my_udfs.MEASURE(orders.revenue)",
        "catalog.my_udfs.MEASURE(orders.absent)",
        "MEASURE(orders.revenue) OVER (PARTITION BY orders.absent) + orders.also_absent",
        "MEASURE(orders.revenue) FILTER (WHERE orders.absent > 0) + SUM(orders.revenue)",
    ],
)
def test_native_measure_calls_do_not_make_measures_readable_as_columns(expression):
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["metrics"] = [
        {
            "name": "native",
            "expression": {
                "nonportable_dialects": [{"dialect": "DATABRICKS", "expression": expression}]
            },
        }
    ]
    with pytest.raises(ConversionError, match="cannot be evaluated over the metric views"):
        _deploy(model)


def test_native_measure_call_does_not_hide_other_missing_columns():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["metrics"] = [
        {
            "name": "native",
            "expression": {
                "nonportable_dialects": [
                    {
                        "dialect": "DATABRICKS",
                        "expression": "MEASURE(orders.revenue) + orders.absent",
                    }
                ]
            },
        }
    ]
    with pytest.raises(ConversionError, match="absent"):
        _deploy(model)


@pytest.mark.parametrize("case", ["from", "to", "primary", "unique"])
def test_key_field_without_a_databricks_expression_is_rejected(case):
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["metrics"] = []
    dataset = model["datasets"][1 if case == "to" else 0]
    name = "order_id" if case == "primary" else "customer_id"
    if case in ("from", "to"):
        for item in model["datasets"]:
            item.pop("primary_key", None)
    else:
        model["relationships"] = []
        if case == "unique":
            dataset["unique_keys"] = [["order_id", "customer_id"]]
    next(f for f in dataset["fields"] if f["name"] == name)["expression"] = {
        "nonportable_dialects": [{"dialect": "DAX", "expression": "1"}]
    }
    with pytest.raises(ConversionError, match="has no metric view") as error:
        _deploy(model)
    assert f"fields[{name}]" in str(error.value)


def test_exposed_composite_and_case_insensitive_keys_are_preserved():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][0]["primary_key"] = ["ORDER_ID", "CUSTOMER_ID"]
    model["datasets"][0]["unique_keys"] = [["ORDER_ID", "REGION"]]
    model["relationships"][0]["from_columns"] = ["CUSTOMER_ID"]
    model["relationships"][0]["to_columns"] = ["CUSTOMER_ID"]
    original = copy.deepcopy(model)
    result = _deploy(model)
    rewritten = yaml.safe_load(result.value["retail.ossie.yaml"])
    assert rewritten["relationships"] == original["relationships"]
    for actual, before in zip(rewritten["datasets"], original["datasets"], strict=True):
        assert actual["primary_key"] == before["primary_key"]
        assert actual.get("unique_keys") == before.get("unique_keys")


def test_unchanged_key_coverage_advisories_do_not_block_deployment():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["relationships"][0]["to_columns"] = ["segment"]
    assert "retail.ossie.yaml" in _deploy(model).value


def test_deploy_preserves_verifiable_dialect_alternatives_and_warns_on_the_rest():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    metric = model["datasets"][0]["metrics"][0]
    metric["expression"]["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": "SUM(amount)"},
        {"dialect": "BIGQUERY", "expression": "SUM(orders.amount)"},
        {"dialect": "SNOWFLAKE", "expression": "SUM(source.o_totalprice)"},
        {"dialect": "POSTGRES", "expression": "COUNT(*)"},
        {"dialect": "DAX", "expression": "SUM(orders[amount])"},
        {"dialect": "DATABRICKS", "expression": "SUM(amount)"},
    ]
    result = _deploy(model)
    deployed = yaml.safe_load(result.value["retail.ossie.yaml"])
    entries = deployed["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"]
    assert {entry["dialect"] for entry in entries} == {"ANSI_SQL", "BIGQUERY", "DATABRICKS"}
    assert next(entry for entry in entries if entry["dialect"] == "ANSI_SQL")["expression"] == (
        "SUM(amount)"
    )
    assert next(entry for entry in entries if entry["dialect"] == "BIGQUERY")["expression"] == (
        "SUM(orders.amount)"
    )
    assert next(entry for entry in entries if entry["dialect"] == "DATABRICKS")["expression"] == (
        "MEASURE(source.revenue)"
    )
    warnings = [str(w) for w in result.warnings if "metrics[revenue]" in w.path]
    assert any("SNOWFLAKE" in warning for warning in warnings)
    assert any("POSTGRES" in warning for warning in warnings)
    assert any("DAX" in warning for warning in warnings)


def test_deploy_drops_sql_when_the_view_measure_comes_from_the_databricks_entry():
    # The view implements the DATABRICKS entry, so keeping a different `sql` would give the
    # deployed metric two meanings (#508).
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    metric = model["datasets"][0]["metrics"][0]
    metric["expression"] = {
        "sql": "SUM(amount)",
        "nonportable_dialects": [{"dialect": "DATABRICKS", "expression": "SUM(amount) * 1.2"}],
    }
    result = _deploy(model)
    view = yaml.safe_load(result.value["metric_views/orders.yaml"].split("\n", 1)[1])
    assert view["measures"][0]["expr"] == "SUM(amount) * 1.2"
    deployed = yaml.safe_load(result.value["retail.ossie.yaml"])
    expression = deployed["datasets"][0]["metrics"][0]["expression"]
    assert "sql" not in expression
    assert expression["nonportable_dialects"] == [
        {"dialect": "DATABRICKS", "expression": "MEASURE(source.revenue)"}
    ]
    assert any(
        "DATABRICKS expression" in str(warning) and "metrics[revenue]" in warning.path
        for warning in result.warnings
    )


def test_deploy_keeps_sql_when_the_view_measure_is_built_from_it():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    metric = model["datasets"][0]["metrics"][0]
    metric["expression"] = {"sql": "SUM(amount)"}
    deployed = yaml.safe_load(_deploy(model).value["retail.ossie.yaml"])
    assert deployed["datasets"][0]["metrics"][0]["expression"]["sql"] == "SUM(amount)"


def _deploy_revenue(expression):
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][0]["metrics"][0]["expression"] = expression
    result = _deploy(model)
    deployed = yaml.safe_load(result.value["retail.ossie.yaml"])
    return deployed["datasets"][0]["metrics"][0]["expression"], result


def test_deploy_keeps_sql_with_the_same_meaning_as_the_databricks_entry():
    # from-databricks fills `sql` by translating the DATABRICKS entry and keeps the entry.
    expression, result = _deploy_revenue(
        {
            "sql": "SUM(amount)",
            "nonportable_dialects": [{"dialect": "DATABRICKS", "expression": "SUM(amount)"}],
        }
    )
    assert expression["sql"] == "SUM(amount)"
    assert expression["nonportable_dialects"] == [
        {"dialect": "DATABRICKS", "expression": "MEASURE(source.revenue)"}
    ]
    assert not any(warning.path.endswith("metrics[revenue]") for warning in result.warnings)


def test_deploy_keeps_sql_that_from_databricks_filled_from_the_entry():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][0]["metrics"][0]["expression"] = {
        "nonportable_dialects": [
            {"dialect": "DATABRICKS", "expression": "SUM(amount) FILTER (WHERE region <> 'X')"}
        ]
    }
    filled = yaml.safe_load(convert_ossie_model_from_databricks(model).value)
    filled_expression = filled["datasets"][0]["metrics"][0]["expression"]
    assert filled_expression["sql"] == "SUM(amount) FILTER(WHERE region <> 'X')"
    expression, _ = _deploy_revenue(filled_expression)
    assert expression["sql"] == "SUM(amount) FILTER(WHERE region <> 'X')"


@pytest.mark.parametrize(
    "sql, entry",
    [
        ("sum( amount )", "SUM(amount)"),
        ("Sum(amount)", "SUM(amount)"),
        ("SUM(amount) FILTER(WHERE region <> 'X')", "SUM(amount)   FILTER (WHERE  region <> 'X')"),
    ],
)
def test_deploy_keeps_sql_that_differs_from_the_entry_only_in_layout_and_case(sql, entry):
    expression, _ = _deploy_revenue(
        {"sql": sql, "nonportable_dialects": [{"dialect": "DATABRICKS", "expression": entry}]}
    )
    assert expression["sql"] == sql


def test_deploy_drops_sql_whose_string_literal_differs_from_the_entry():
    # Case in a string literal is a difference of meaning, unlike case in a name.
    expression, result = _deploy_revenue(
        {
            "sql": "SUM(amount) FILTER(WHERE region <> 'x')",
            "nonportable_dialects": [
                {"dialect": "DATABRICKS", "expression": "SUM(amount) FILTER (WHERE region <> 'X')"}
            ],
        }
    )
    assert "sql" not in expression
    assert any(
        "DATABRICKS expression" in str(warning) and warning.path.endswith("metrics[revenue]")
        for warning in result.warnings
    )


def test_deploy_omits_opaque_ossie_sql_alternative_with_a_warning():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    metric = model["datasets"][0]["metrics"][0]
    metric["expression"]["nonportable_dialects"] = [
        {"dialect": "OSSIE_SQL_2026", "expression": "SUM(amount)"}
    ]
    result = _deploy(model)
    deployed = yaml.safe_load(result.value["retail.ossie.yaml"])
    entries = deployed["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"]
    assert [entry["dialect"] for entry in entries] == ["DATABRICKS"]
    assert any("OSSIE_SQL_2026" in str(warning) for warning in result.warnings)


@pytest.mark.parametrize(
    "expression",
    [
        "SUM(amount) + CASE WHEN EXISTS (SELECT 1) THEN 0 ELSE 0 END",
        "SUM(amount) + CASE WHEN 1 IN (SELECT 1) THEN 0 ELSE 0 END",
        "SUM(amount) + CASE WHEN EXISTS (SELECT 1 UNION SELECT 2) THEN 0 ELSE 0 END",
    ],
    ids=["exists", "in", "exists_union"],
)
def test_deploy_omits_an_alternative_with_any_subquery(expression):
    # EXISTS (SELECT ...) parses to a Select without a Subquery node around it, so the
    # check looks for any query, not only for a Subquery.
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    metric = model["datasets"][0]["metrics"][0]
    metric["expression"]["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": expression}
    ]
    result = _deploy(model)
    deployed = yaml.safe_load(result.value["retail.ossie.yaml"])
    entries = deployed["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"]
    assert [entry["dialect"] for entry in entries] == ["DATABRICKS"]
    assert any(
        "ANSI_SQL" in str(warning) and "metrics[revenue]" in warning.path
        for warning in result.warnings
    )


def test_deploy_does_not_keep_source_column_when_dataset_is_named_source():
    model = yaml.safe_load(fixture("sources.ossie.yaml"))
    dataset = model["datasets"][1]
    dataset["name"] = "source"
    dataset["metrics"][0]["expression"]["sql"] = "SUM(source.customer_id)"
    dataset["metrics"][0]["expression"]["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": "SUM(source.customer_id)"}
    ]
    result = _deploy(model)
    deployed = yaml.safe_load(result.value["sources.ossie.yaml"])
    expression = deployed["datasets"][1]["metrics"][0]["expression"]
    assert "sql" not in expression
    entries = expression["nonportable_dialects"]
    assert [entry["dialect"] for entry in entries] == ["DATABRICKS"]
    assert any("ANSI_SQL" in str(warning) for warning in result.warnings)


@pytest.mark.parametrize("dataset_name", ["source", "SOURCE"])
def test_source_qualifier_stays_a_source_column_when_dataset_is_named_source(dataset_name):
    # Spec rule 2: `source.amount` is the source column even when the dataset declares a field
    # `amount`. Dropping the qualifier made `gross` read the field, so two metrics with
    # different meanings deployed to the same measure.
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": dataset_name,
                "source": "main.raw.orders",
                "fields": [{"name": "amount", "expression": {"sql": "net_amount"}}],
                "metrics": [
                    {"name": "net", "expression": {"sql": "SUM(amount)"}},
                    {"name": "gross", "expression": {"sql": f"SUM({dataset_name}.amount)"}},
                ],
            }
        ],
    }
    result = _deploy(model)
    view = yaml.safe_load(result.value[f"metric_views/{dataset_name}.yaml"])
    measures = {measure["name"]: measure["expr"] for measure in view["measures"]}
    assert measures == {"net": "SUM(amount)", "gross": f"SUM({dataset_name}.amount)"}


@pytest.mark.parametrize(
    "label, title",
    [(None, None), ("Category", None), (None, "Title"), ("Category", "Title"), ("Title", "Title")],
)
def test_deploy_display_names_are_independent_of_labels(label, title):
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    dataset = model["datasets"][0]
    field = dataset["fields"][2]
    field.pop("label")
    if label:
        field["label"] = label
    if title:
        field["display_name"] = title
        dataset["metrics"][0]["display_name"] = title

    files = _deploy(model).value
    view = yaml.safe_load(files["metric_views/orders.yaml"])
    dimension = view["dimensions"][2]
    measure = view["measures"][0]
    assert dimension.get("display_name") == measure.get("display_name") == title
    assert dimension["expr"] == "CAST(o_orderdate AS DATE)"
    assert measure["expr"] == "SUM(amount)"
    stored = yaml.safe_load(files["retail.ossie.yaml"])["datasets"][0]
    assert stored["fields"][2].get("label") == label
    assert stored["fields"][2].get("display_name") == title
    assert stored["metrics"][0].get("display_name") == title


@pytest.mark.parametrize("parts", [["public.orders"], ["db", "public", "orders"]])
def test_structured_source_is_rejected_when_read(parts):
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": name,
                "source": "shop.raw.users",
                "metrics": [{"name": "total", "expression": {"sql": "COUNT(*)"}}],
            }
            for name in ("users", "orders")
        ],
    }
    model["datasets"][1]["source"] = {"kind": "table", "identifier": parts}
    message = "Dataset 'orders' requires a source string for Databricks export"
    with pytest.raises(ConversionError) as error:
        _deploy(model)
    assert str(error.value) == message
    with pytest.raises(ConversionError) as error:
        compile_ossie_wide_table_query(model, {"metrics": ["orders.total"]})
    assert str(error.value) == message
    result = compile_ossie_wide_table_query(model, {"metrics": ["users.total"]})
    assert "shop.raw.users" in result.value[0]
