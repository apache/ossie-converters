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

"""Property Graph export, round-trip and CLI regression tests."""

from copy import deepcopy
from pathlib import Path
import warnings

import pytest
import yaml

from ossie_bigquery import cli
from ossie_bigquery.bigquery_to_ossie import convert_bigquery_to_ossie
from ossie_bigquery.ossie_to_bigquery import convert_ossie_to_bigquery
from ossie_bigquery.ossie_to_lookml import OssieConversionError


def _field(name, sql=None):
    return {"name": name, "expression": {"sql": sql or f"source.{name}"}}


def _metric(name, sql):
    return {"name": name, "expression": {"sql": sql}}


@pytest.fixture
def model():
    return {
        "version": "0.3.0.dev0",
        "name": "SalesGraph",
        "datasets": [
            {
                "name": "Sales",
                "source": "retail.Sales",
                "primary_key": ["sale_id"],
                "fields": [_field("sale_id"), _field("customer_id"), _field("amount")],
                "metrics": [_metric("total_revenue", "SUM(amount)")],
            },
            {
                "name": "Customers",
                "source": "retail.Customers",
                "primary_key": ["customer_id"],
                "fields": [_field("customer_id"), _field("name")],
            },
        ],
        "relationships": [
            {
                "name": "PurchasedBy",
                "from": "Sales",
                "to": "Customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
                "cardinality": "ManyToOne",
            }
        ],
    }


def _export(model, **kwargs):
    return convert_ossie_to_bigquery(yaml.safe_dump(model), **kwargs)


def _round_trip(model):
    return yaml.safe_load(convert_bigquery_to_ossie(_export(model)))


def _metric_sql(model, dataset=0, metric=0):
    return model["datasets"][dataset]["metrics"][metric]["expression"][
        "nonportable_dialects"
    ][0]["expression"]


def test_exports_sales_keys_relationships_and_metrics(model):
    ddl = _export(model)
    result = _round_trip(model)
    assert "CREATE PROPERTY GRAPH `SalesGraph`" in ddl
    assert (
        "DESTINATION KEY (`customer_id`) REFERENCES `Customers` (`customer_id`)" in ddl
    )
    assert result["datasets"][0]["primary_key"] == ["sale_id"]
    assert result["datasets"][0]["metrics"][0]["name"] == "total_revenue"
    assert _metric_sql(result) == "SUM(amount)"
    relationship = result["relationships"][0]
    assert (relationship["from"], relationship["to"]) == ("Sales", "Customers")
    assert relationship["from_columns"] == relationship["to_columns"] == ["customer_id"]
    assert relationship["cardinality"] == "ManyToOne"


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(amount)",
        "AVG(amount)",
        "MIN(amount)",
        "MAX(amount)",
        "COUNT(amount)",
        "COUNT(DISTINCT customer_id)",
        "SUM(DISTINCT amount)",
        "SUM(amount) / NULLIF(COUNT(amount), 0)",
    ],
)
def test_supported_aggregates(model, sql):
    model["datasets"][0]["metrics"] = [_metric("revenue", sql)]
    assert _round_trip(model)["datasets"][0]["metrics"][0]["name"] == "revenue"


def test_count_star_uses_a_real_primary_key_property(model):
    model["datasets"][0]["metrics"] = [_metric("sales_count", "COUNT(*)")]
    result = _round_trip(model)
    sql = _metric_sql(result)
    assert "*" not in sql
    assert "COUNT(" in sql
    assert sql == "COUNT(sale_id)"
    assert len(result["datasets"][0]["fields"]) == 3


@pytest.mark.parametrize(
    "sql",
    [
        "AVG(COALESCE(amount, 0))",
        "SUM(CASE WHEN amount > 5 THEN amount ELSE 0 END)",
        "SUM(amount + 1)",
    ],
)
def test_scalar_aggregate_inputs_become_properties(model, sql):
    model["datasets"][0]["metrics"] = [_metric("revenue", sql)]
    with warnings.catch_warnings(record=True) as caught:
        result = _round_trip(model)
    assert "revenue_input" in _metric_sql(result)
    assert any(
        field["name"] == "revenue_input" for field in result["datasets"][0]["fields"]
    )
    assert not any("unmatched rows" in str(warning.message) for warning in caught)


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(amount) FILTER (WHERE amount > 0)",
        "COUNT(*) FILTER (WHERE amount > 0)",
        "COUNT(DISTINCT customer_id) FILTER (WHERE amount > 0)",
    ],
)
def test_filter_becomes_a_conditional_property(model, sql):
    model["datasets"][0]["metrics"] = [_metric("positive_revenue", sql)]
    ddl = _export(model)
    assert "FILTER" not in ddl
    assert "CASE WHEN" in ddl
    assert "positive_revenue_input" in _metric_sql(_round_trip(model))


def test_composite_keys_and_relationships(model):
    for dataset in model["datasets"]:
        dataset["fields"].append(_field("tenant_id"))
        dataset["primary_key"].insert(0, "tenant_id")
    model["relationships"][0]["from_columns"].insert(0, "tenant_id")
    model["relationships"][0]["to_columns"].insert(0, "tenant_id")
    result = _round_trip(model)
    assert result["datasets"][0]["primary_key"] == ["tenant_id", "sale_id"]
    assert result["relationships"][0]["from_columns"] == ["tenant_id", "customer_id"]


def test_physical_key_names_are_resolved_from_fields(model):
    model["datasets"][0]["fields"][0] = _field("sale_id", "source.transaction_id")
    assert "KEY (`transaction_id`)" in _export(model)


@pytest.mark.parametrize("foreign_key_first", [True, False])
def test_self_relationship(model, foreign_key_first):
    model["relationships"] = [
        {
            "name": "RelatedSale",
            "from": "Sales",
            "to": "Sales",
            "from_columns": ["customer_id"],
            "to_columns": ["sale_id"],
        }
    ]
    if not foreign_key_first:
        model["relationships"][0].update(
            cardinality="OneToMany",
            from_columns=["sale_id"],
            to_columns=["customer_id"],
        )
    result = _round_trip(model)
    assert result["relationships"][0]["from_columns"] == ["customer_id"]
    assert result["relationships"][0]["to_columns"] == ["sale_id"]


def test_one_to_many_reverses_the_edge_table(model):
    relationship = model["relationships"][0]
    relationship.update(
        {
            "from": "Customers",
            "to": "Sales",
            "from_columns": ["customer_id"],
            "to_columns": ["customer_id"],
            "cardinality": "OneToMany",
        }
    )
    relationship = _round_trip(model)["relationships"][0]
    assert (relationship["from"], relationship["to"], relationship["cardinality"]) == (
        "Customers",
        "Sales",
        "OneToMany",
    )


@pytest.mark.parametrize("kind,index", [("fields", 2), ("metrics", 0)])
def test_property_metadata_and_extensions_survive(model, kind, index):
    entity = model["datasets"][0][kind][index]
    entity.update(
        description="Revenue in ¥; owner's total",
        ai_context={"synonyms": ["売上", "sales"]},
        nonportable_extensions=[
            {
                "vendor_name": "BIGQUERY",
                "data": {
                    "extensions": [
                        {"key": "unit", "value": "JPY"},
                        {"key": "unit", "value": "円"},
                    ]
                },
            }
        ],
    )
    result = _round_trip(model)["datasets"][0][kind][index]
    for key in ["description", "ai_context", "nonportable_extensions"]:
        assert result[key] == entity[key]


def test_helper_names_do_not_collide_with_fields_or_metrics(model):
    model["datasets"][0]["fields"].append(_field("revenue_input"))
    model["datasets"][0]["metrics"] = [
        _metric("revenue", "AVG(COALESCE(amount, 0))"),
        _metric("revenue_input_2", "COUNT(*)"),
    ]
    assert "revenue_input_3" in _export(model)


@pytest.mark.parametrize(
    "sql,reason",
    [
        ("STDDEV(amount)", "unsupported measure aggregate"),
        ("SUM(amount) OVER ()", "window functions"),
        ("SUM(Customers.amount)", "references another dataset"),
        ("SUM(not_declared)", "unknown field"),
        ("SUM(amount) + customer_id", "properties must be inside aggregates"),
        ("SUM(SUM(amount))", "nested aggregates"),
        ("COUNT(1)", "literal COUNT"),
        ("amount", "must contain an aggregate"),
        ("AGG(source.total)", "unsupported measure aggregate"),
        ("SUM((SELECT amount))", "subqueries"),
    ],
)
def test_unsupported_metrics_are_warned_and_omitted(model, sql, reason):
    model["datasets"][0]["metrics"] = [_metric("bad", sql)]
    with pytest.warns(UserWarning, match=reason):
        result = _round_trip(model)
    assert not result["datasets"][0].get("metrics")
    assert not any(
        "bad_input" == item["name"] for item in result["datasets"][0]["fields"]
    )


def test_multi_dataset_root_metrics_are_warned_and_omitted(model):
    model["metrics"] = [
        _metric("global_revenue", "SUM(Sales.amount) + COUNT(Customers.customer_id)")
    ]
    with pytest.warns(UserWarning, match="model-root metric"):
        assert "global_revenue" not in _export(model)


def test_bad_primary_key_is_an_error(model):
    model["datasets"][0].pop("primary_key")
    with pytest.raises(OssieConversionError, match="primary_key is required"):
        _export(model)


def test_computed_key_is_an_error(model):
    model["datasets"][0]["fields"][0] = _field("sale_id", "source.sale_id + 1")
    with pytest.raises(OssieConversionError, match="physical source column"):
        _export(model)


@pytest.mark.parametrize(
    "source",
    [
        "SELECT * FROM Sales",
        "Sales; DROP TABLE Customers",
        "",
        None,
        "retail.Sales AS x",
    ],
)
def test_nonphysical_sources_are_errors(model, source):
    model["datasets"][0]["source"] = source
    with pytest.raises(OssieConversionError, match="physical table name"):
        _export(model)


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"from": "missing"}, "unknown endpoint"),
        ({"from_columns": []}, "non-zero length"),
        ({"to_columns": ["missing"]}, "physical source column"),
        ({"cardinality": "ManyToMany"}, "unsupported cardinality"),
        ({"to_columns": ["name"]}, "target primary_key"),
        ({"name": "Sales"}, "Duplicate graph element"),
    ],
)
def test_invalid_relationships_are_errors(model, change, reason):
    model["relationships"][0].update(change)
    with pytest.raises(OssieConversionError, match=reason):
        _export(model)


def test_duplicate_names_are_errors(model):
    model["datasets"][0]["metrics"][0]["name"] = "amount"
    with pytest.raises(OssieConversionError, match="duplicate field or metric"):
        _export(model)


@pytest.mark.parametrize(
    "source", ["[", "[]", "{}", "version: old", "version: 0.3.0.dev0\ndatasets: []"]
)
def test_invalid_documents_are_errors(source):
    with pytest.raises(OssieConversionError):
        convert_ossie_to_bigquery(source)


def test_export_is_deterministic_and_does_not_mutate_input(model):
    original = deepcopy(model)
    assert _export(model) == _export(model)
    assert model == original


def test_official_fixture_reimports_without_metric_loss():
    path = Path(__file__).parent / "fixtures" / "school_graph.sql"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        imported = yaml.safe_load(convert_bigquery_to_ossie(path.read_text()))
        result = _round_trip(imported)
    assert [
        [metric["name"] for metric in dataset.get("metrics", [])]
        for dataset in result["datasets"]
    ] == [
        [metric["name"] for metric in dataset.get("metrics", [])]
        for dataset in imported["datasets"]
    ]
    assert len(result["relationships"]) == len(imported["relationships"])


@pytest.mark.parametrize("structured", [False, True])
def test_export_cli_and_reimport_cli(model, tmp_path, structured):
    if structured:
        for dataset in model["datasets"]:
            dataset["source"] = {
                "kind": "table",
                "identifier": ["retail", dataset["name"]],
            }
    source = tmp_path / "sales.yaml"
    graph = tmp_path / "sales.sql"
    result = tmp_path / "roundtrip.yaml"
    source.write_text(yaml.safe_dump(model), encoding="utf-8-sig")
    cli.main(
        [
            "ossie-to-bigquery",
            "-i",
            str(source),
            "-o",
            str(graph),
            "--graph-name",
            "my-project.retail.Graph",
        ]
    )
    assert "CREATE PROPERTY GRAPH `my-project`.`retail`.`Graph`" in graph.read_text()
    cli.main(["bigquery-to-ossie", "-i", str(graph), "-o", str(result)])
    assert yaml.safe_load(result.read_text())["name"] == "Graph"


def test_export_cli_error_does_not_write_output(model, tmp_path, capsys):
    source = tmp_path / "sales.yaml"
    graph = tmp_path / "sales.sql"
    model["datasets"][0]["source"] = "SELECT 1"
    source.write_text(yaml.safe_dump(model))
    with pytest.raises(SystemExit) as error:
        cli.main(["ossie-to-bigquery", "-i", str(source), "-o", str(graph)])
    assert error.value.code == 1
    assert "Error:" in capsys.readouterr().err
    assert not graph.exists()


@pytest.mark.parametrize(
    "sql",
    [
        "source.amount AS renamed",
        "source.amount; SELECT 1",
        "source.*",
        "source.amount +",
    ],
)
def test_invalid_field_expressions_fail_without_invalid_ddl(model, sql):
    model["datasets"][0]["fields"][2]["expression"]["sql"] = sql
    with pytest.raises(OssieConversionError):
        _export(model)


@pytest.mark.parametrize(
    "sql", ["SUM(amount ORDER BY amount)", "SUM(amount); SELECT 1", "SUM(amount) +"]
)
def test_invalid_metric_syntax_is_warned_and_omitted(model, sql):
    model["datasets"][0]["metrics"][0]["expression"]["sql"] = sql
    with pytest.warns(UserWarning, match="Skipping"):
        assert "MEASURE(" not in _export(model)


def test_uses_bigquery_dialect_before_portable_sql(model):
    model["datasets"][0]["metrics"][0]["expression"] = {
        "sql": "SUM(amount) * 2",
        "nonportable_dialects": [{"dialect": "BIGQUERY", "expression": "SUM(amount)"}],
    }
    assert _metric_sql(_round_trip(model)) == "SUM(amount)"


def test_unsupported_dialect_does_not_become_bigquery_sql(model):
    model["datasets"][0]["metrics"][0]["expression"] = {
        "nonportable_dialects": [
            {"dialect": "OSSIE_SQL_2026", "expression": "SUM(amount)"}
        ],
    }
    with pytest.warns(UserWarning):
        assert "MEASURE(" not in _export(model)


def test_unknown_field_dialect_is_a_clear_error(model):
    model["datasets"][0]["fields"][0]["expression"] = {
        "nonportable_dialects": [{"dialect": "UNKNOWN", "expression": "physical_id"}],
    }
    with (
        pytest.warns(UserWarning),
        pytest.raises(OssieConversionError, match="no BigQuery-compatible"),
    ):
        _export(model)


def test_non_bigquery_extensions_are_warned(model):
    model["datasets"][0]["fields"][0]["nonportable_extensions"] = [
        {"vendor_name": "OTHER", "data": {"x": 1}}
    ]
    with pytest.warns(UserWarning, match="non-BIGQUERY extension"):
        _export(model)


def test_one_to_one_cardinality_loss_is_explicit(model):
    model["relationships"][0]["cardinality"] = "OneToOne"
    with pytest.warns(UserWarning, match="does not retain OneToOne"):
        assert _round_trip(model)["relationships"][0]["cardinality"] == "ManyToOne"


def test_portable_date_translation_resolves_physical_column_types(model):
    model["datasets"][0]["fields"] += [
        {
            "name": "sale_date",
            "datatype": "Date",
            "expression": {"sql": "source.booked_on"},
        },
        _field("next_day", "DATEADD(day, 1, source.booked_on)"),
    ]
    model["datasets"][0]["metrics"] = [
        _metric("first_next_day", "MIN(DATEADD(day, 1, sale_date))")
    ]
    with pytest.warns(UserWarning, match="datatype"):
        ddl = _export(model)
    assert "DATE_ADD(source.booked_on" not in ddl
    assert "DATE_ADD(booked_on, INTERVAL 1 DAY)" in ddl
    assert "DATE_ADD(sale_date" not in ddl


def test_qualified_wildcard_metric_is_warned_and_omitted(model):
    model["datasets"][0]["metrics"] = [_metric("bad", "COUNT(source.*)")]
    with pytest.warns(UserWarning, match="unsupported wildcard"):
        assert "MEASURE(" not in _export(model)


def test_malformed_field_datatype_is_a_conversion_error(model):
    model["datasets"][0]["fields"][0]["datatype"] = ["Integer"]
    with pytest.raises(OssieConversionError, match="datatype must be a string"):
        _export(model)


def test_metric_cannot_shadow_an_implicit_physical_key(model):
    model["datasets"][0]["fields"][0] = _field("sale_id", "source.transaction_id")
    model["datasets"][0]["metrics"] = [_metric("transaction_id", "SUM(amount)")]
    with pytest.raises(OssieConversionError, match="physical key column"):
        _export(model)


def test_metric_cannot_shadow_an_implicit_relationship_column(model):
    model["datasets"][0]["fields"][1] = _field("customer_id", "source.customer_fk")
    model["datasets"][0]["metrics"] = [_metric("customer_fk", "SUM(amount)")]
    with pytest.raises(OssieConversionError, match="physical relationship column"):
        _export(model)


def test_required_physical_column_cannot_resolve_to_a_computed_field(model):
    model["datasets"][0]["fields"][0] = _field("sale_id", "source.transaction_id")
    model["datasets"][0]["fields"].append(
        _field("transaction_id", "source.transaction_id + 1")
    )
    with pytest.raises(OssieConversionError, match="shadows required physical column"):
        _export(model)


def test_generated_property_does_not_shadow_a_physical_relationship_column(model):
    model["datasets"][0]["fields"][1] = _field("customer_id", "source.revenue_input")
    model["datasets"][0]["metrics"] = [_metric("revenue", "AVG(COALESCE(amount,0))")]
    result = _round_trip(model)
    assert result["relationships"][0]["from_columns"] == ["revenue_input"]
    actual = next(
        item
        for item in result["datasets"][0]["fields"]
        if item["name"] == "revenue_input"
    )
    assert (
        actual["expression"]["nonportable_dialects"][0]["expression"] == "revenue_input"
    )
    assert "revenue_input_2" in _metric_sql(result)


def test_aggregate_in_filter_predicate_is_not_emitted_as_a_property(model):
    model["datasets"][0]["metrics"] = [
        _metric("bad", "SUM(amount) FILTER (WHERE SUM(amount)>0)")
    ]
    with pytest.warns(UserWarning, match="FILTER predicate cannot aggregate"):
        assert "MEASURE(" not in _export(model)


def test_source_field_shadow_does_not_reinterpret_a_metric_as_source_columns(model):
    model["datasets"][0]["fields"].append(_field("source", "source.amount"))
    model["datasets"][0]["metrics"] = [_metric("bad", "SUM(source.amount)")]
    with pytest.warns(UserWarning, match="source-column namespace"):
        assert "MEASURE(" not in _export(model)


def test_count_star_does_not_depend_on_the_authored_source_namespace(model):
    model["datasets"][0]["fields"].append(_field("source", "source.amount"))
    model["datasets"][0]["metrics"] = [_metric("rows", "COUNT(*)")]
    assert _metric_sql(_round_trip(model)) == "COUNT(sale_id)"


def test_source_and_declared_field_with_same_name_remain_distinct(model):
    model["datasets"][0]["fields"][2] = _field("amount", "source.amount * 2")
    model["datasets"][0]["metrics"] = [
        _metric("raw_revenue", "SUM(source.amount)"),
        _metric("double_revenue", "SUM(amount)"),
    ]
    result = _round_trip(model)
    assert _metric_sql(result, metric=0) == "SUM(raw_revenue_input)"
    assert _metric_sql(result, metric=1) == "SUM(double_revenue_input)"
    fields = {item["name"]: item for item in result["datasets"][0]["fields"]}
    assert (
        fields["amount"]["expression"]["nonportable_dialects"][0]["expression"]
        == "amount * 2"
    )
    assert (
        fields["raw_revenue_input"]["expression"]["nonportable_dialects"][0][
            "expression"
        ]
        == "`amount`"
    )
    assert (
        fields["double_revenue_input"]["expression"]["nonportable_dialects"][0][
            "expression"
        ]
        == "amount * 2"
    )


def test_graph_wide_field_and_measure_type_collision_is_rejected(model):
    model["datasets"][1]["fields"].append(_field("total_revenue"))
    with pytest.raises(OssieConversionError, match="both fields and measures"):
        _export(model)


def test_generated_property_cannot_shadow_another_nodes_metric(model):
    model["datasets"][0]["metrics"] = [_metric("revenue", "AVG(COALESCE(amount,0))")]
    model["datasets"][1]["metrics"] = [_metric("revenue_input", "COUNT(*)")]
    assert "revenue_input_2" in _metric_sql(_round_trip(model))


def test_rejected_metric_leaves_no_generated_properties(model):
    model["datasets"][0]["metrics"] = [
        _metric("bad", "SUM(amount + 1) + STDDEV(amount)"),
        _metric("good", "SUM(amount + 1)"),
    ]
    with pytest.warns(UserWarning, match="unsupported measure aggregate"):
        result = _round_trip(model)
    assert [item["name"] for item in result["datasets"][0]["metrics"]] == ["good"]
    assert "bad_input" not in {item["name"] for item in result["datasets"][0]["fields"]}
    assert "good_input" in _metric_sql(result)


@pytest.mark.parametrize(
    "relationship_kind", ["ordinary", "aliased", "composite", "self", "one_to_many"]
)
def test_repeated_round_trips_reach_a_fixed_point(relationship_kind, model):
    if relationship_kind == "aliased":
        model["datasets"][0]["fields"][1] = _field("cust_ref", "source.customer_id")
        model["relationships"][0]["from_columns"] = ["cust_ref"]
    elif relationship_kind == "composite":
        for dataset in model["datasets"]:
            dataset["fields"].append(_field("tenant_id"))
            dataset["primary_key"].insert(0, "tenant_id")
        for side in ["from_columns", "to_columns"]:
            model["relationships"][0][side].insert(0, "tenant_id")
    elif relationship_kind == "self":
        model["relationships"][0].update(to="Sales", to_columns=["sale_id"])
    elif relationship_kind == "one_to_many":
        model["relationships"][0].update(
            {
                "from": "Customers",
                "to": "Sales",
                "cardinality": "OneToMany",
            }
        )
    model["datasets"][0]["metrics"] = [
        _metric("n_orders", "COUNT(*)"),
        _metric("n_positive", "COUNT(*) FILTER (WHERE amount > 0)"),
        _metric(
            "n_customers",
            "COUNT(DISTINCT CASE WHEN amount > 0 THEN source.customer_id END)",
        ),
    ]
    ddl = _export(model)
    normalized = []
    field_counts = []
    for _ in range(4):
        imported = yaml.safe_load(convert_bigquery_to_ossie(ddl))
        field_counts.append(
            [len(dataset["fields"]) for dataset in imported["datasets"]]
        )
        ddl = _export(imported)
        normalized.append(ddl)
    assert all(ddl == normalized[0] for ddl in normalized[1:])
    assert all(counts == field_counts[0] for counts in field_counts[1:])


def test_imported_helper_with_quoted_columns_is_reused(model):
    model["datasets"][0]["fields"].append(
        _field("existing_input", "CASE WHEN `amount` > 0 THEN `sale_id` ELSE NULL END")
    )
    model["datasets"][0]["fields"][-1]["expression"] = {
        "nonportable_dialects": [
            {
                "dialect": "BIGQUERY",
                "expression": "CASE WHEN `amount` > 0 THEN `sale_id` ELSE NULL END",
            }
        ],
    }
    model["datasets"][0]["metrics"] = [
        _metric("positive", "COUNT(*) FILTER (WHERE amount > 0)")
    ]
    ddl = _export(model)
    assert "MEASURE(COUNT(`existing_input`))" in ddl
    assert "AS `positive_input`" not in ddl


def test_equivalent_aggregate_inputs_share_one_property(model):
    model["datasets"][0]["metrics"] = [
        _metric("gross", "SUM(amount + 1)"),
        _metric("average", "AVG(amount + 1)"),
    ]
    result = _round_trip(model)
    inputs = [
        f for f in result["datasets"][0]["fields"] if f["name"].endswith("_input")
    ]
    assert len(inputs) == 1
    assert _metric_sql(result, metric=1) == "AVG(gross_input)"


def test_source_column_reuses_its_declared_passthrough_property(model):
    model["datasets"][0]["metrics"] = [_metric("raw", "SUM(source.amount)")]
    result = _round_trip(model)
    assert _metric_sql(result) == "SUM(amount)"
    assert len(result["datasets"][0]["fields"]) == 3


def test_existing_numbered_relationship_names_do_not_grow(model):
    first = model["relationships"][0]
    first["name"] = "Purchase"
    second = deepcopy(first)
    second["name"] = "Purchase_to_Customers_destination"
    model["relationships"].append(second)
    ddl = _export(model)
    normalized = []
    for _ in range(4):
        result = yaml.safe_load(convert_bigquery_to_ossie(ddl))
        assert [r["name"] for r in result["relationships"]] == [
            "Purchase_to_Customers_destination",
            "Purchase_to_Customers_destination_2",
        ]
        ddl = _export(result)
        normalized.append(ddl)
    assert all(ddl == normalized[0] for ddl in normalized[1:])


def test_matching_properties_preserve_literal_case(model):
    model["datasets"][0]["fields"].append(
        _field("lower_input", "CASE WHEN amount > 0 THEN 'usd' END")
    )
    model["datasets"][0]["metrics"] = [
        _metric("upper", "COUNT(CASE WHEN amount > 0 THEN 'USD' END)")
    ]
    result = _round_trip(model)
    assert "upper_input" in _metric_sql(result)
    assert len(result["datasets"][0]["fields"]) == 5


def test_reimport_keeps_the_referenced_matching_property(model):
    model["datasets"][0]["fields"] += [
        _field("first_input", "COALESCE(amount,0)"),
        _field("chosen_input", "COALESCE(amount,0)"),
    ]
    model["datasets"][0]["metrics"] = [_metric("revenue", "SUM(chosen_input)")]
    assert _metric_sql(_round_trip(model)) == "SUM(chosen_input)"


def test_measure_names_are_unique_across_datasets_ignoring_case(model):
    model["datasets"][0]["metrics"] = [_metric("row_count", "COUNT(*)")]
    model["datasets"][1]["metrics"] = [_metric("ROW_COUNT", "COUNT(*)")]
    with pytest.raises(OssieConversionError, match="unique across the graph"):
        _export(model)


def test_renamed_property_uses_input_even_when_shadowing_column_is_undeclared(model):
    model["datasets"][0]["fields"][2] = _field("amount", "source.amount_usd")
    model["datasets"][0]["metrics"] = [_metric("revenue", "SUM(amount)")]
    ddl = _export(model)
    assert "MEASURE(SUM(`revenue_input`))" in ddl
    assert "amount_usd AS `revenue_input`" in ddl
    normalized = _export(yaml.safe_load(convert_bigquery_to_ossie(ddl)))
    assert _export(yaml.safe_load(convert_bigquery_to_ossie(normalized))) == normalized


def test_portable_unknown_function_warns(model):
    model["datasets"][0]["fields"].append(
        _field("year_part", "DATE_PART('year', source.d)")
    )
    with pytest.warns(UserWarning, match="DATE_PART.*not translated"):
        _export(model)


def test_bigquery_nested_source_fields_can_be_projected(model):
    model["datasets"][0]["fields"].append(
        {
            "name": "city",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "BIGQUERY", "expression": "address.city"}
                ]
            },
        }
    )
    assert "address.city AS `city`" in _export(model)


def test_resource_table_sources_are_normalized(model):
    model["datasets"][0]["source"] = (
        "bigquery.googleapis.com/projects/my-project/datasets/retail/tables/Sales"
    )
    assert "`my-project`.`retail`.`Sales`" in _export(model)


@pytest.mark.parametrize(
    "parts",
    [
        ["Sales"],
        ["retail", "Sales"],
        ["my-project", "retail", "Sales"],
        ["retail", "GROUP"],
        ["retail", "Sales 2026"],
        ["retail", "売上"],
        ["retail", " Sales "],
    ],
)
def test_structured_table_sources_match_string_sources(model, parts):
    dataset = model["datasets"][0]
    dataset["source"] = ".".join(f"`{part}`" for part in parts)
    expected = _export(model)
    dataset["source"] = {"kind": "table", "identifier": parts}
    original = deepcopy(model)
    ddl = _export(model)
    assert ddl == expected
    # The owner table is used for both its node and the relationship edge.
    assert ddl.count(".".join(f"`{part}`" for part in parts) + " AS ") == 2
    result = _round_trip(model)
    assert result["datasets"][0]["source"] == ".".join(f"`{part}`" for part in parts)
    assert _metric_sql(result) == "SUM(amount)"
    assert result["relationships"][0]["from"] == "Sales"
    assert result["relationships"][0]["to"] == "Customers"
    assert model == original


@pytest.mark.parametrize(
    "source,reason",
    [
        ({}, "unsupported source kind"),
        ({"kind": "query", "identifier": ["Sales"]}, "unsupported source kind"),
        ({"kind": "TABLE", "identifier": ["Sales"]}, "unsupported source kind"),
        ({"kind": ["table"]}, "unsupported source kind"),
        ({"kind": "table"}, "one to three"),
        ({"kind": "table", "identifier": None}, "one to three"),
        ({"kind": "table", "identifier": []}, "one to three"),
        ({"kind": "table", "identifier": "retail.Sales"}, "must be a list"),
        ({"kind": "table", "identifier": {}}, "must be a list"),
        ({"kind": "table", "identifier": [""]}, "non-empty strings"),
        ({"kind": "table", "identifier": ["retail", None]}, "non-empty strings"),
        ({"kind": "table", "identifier": [1]}, "non-empty strings"),
        ({"kind": "table", "identifier": [True]}, "non-empty strings"),
        ({"kind": "table", "identifier": [["Sales"]]}, "non-empty strings"),
        ({"kind": "table", "identifier": ["a", "b", "c", "d"]}, "one to three"),
        ({"kind": "table", "identifier": ["retail.Sales"]}, "literal dots"),
        ({"kind": "table", "identifier": ["retail", "Sales.2026"]}, "literal dots"),
        (
            {"kind": "table", "identifier": ["Sales"], "query": "SELECT 1"},
            "unsupported table source properties",
        ),
    ],
)
def test_invalid_structured_table_sources_are_errors(model, source, reason):
    model["datasets"][0]["source"] = source
    with pytest.raises(
        OssieConversionError, match="Dataset 'Sales' source:.*" + reason
    ):
        _export(model)


def test_graph_name_still_requires_a_string(model):
    with pytest.raises(OssieConversionError, match="Graph name:.*physical table"):
        _export(model, graph_name={"kind": "table", "identifier": ["Graph"]})


def test_or_replace_is_opt_in(model):
    assert _export(model).startswith("CREATE PROPERTY GRAPH")
    assert _export(model, or_replace=True).startswith(
        "CREATE OR REPLACE PROPERTY GRAPH"
    )


def test_single_dataset_root_metric_is_placed(model):
    model["metrics"] = [_metric("root_revenue", "SUM(Sales.amount)")]
    result = _round_trip(model)
    assert [m["name"] for m in result["datasets"][0]["metrics"]] == [
        "total_revenue",
        "root_revenue",
    ]


def test_many_to_one_edges_follow_logical_from_to(model):
    ddl = _export(model)
    assert "SOURCE KEY (`sale_id`) REFERENCES `Sales` (`sale_id`)" in ddl
    assert (
        "DESTINATION KEY (`customer_id`) REFERENCES `Customers` (`customer_id`)" in ddl
    )


def test_element_and_ai_metadata_round_trip(model):
    metadata = {
        "description": "Retail sales",
        "ai_context": {
            "synonyms": ["transactions"],
            "instructions": "Use settled sales.",
            "examples": ["revenue?"],
        },
    }
    model["datasets"][0].update(deepcopy(metadata))
    model["relationships"][0].update(deepcopy(metadata))
    model["relationships"][0].pop("description")
    model["datasets"][0]["fields"][2].update(deepcopy(metadata))
    model["datasets"][0]["metrics"][0].update(deepcopy(metadata))
    result = _round_trip(model)
    for entity in [
        result["datasets"][0],
        result["datasets"][0]["fields"][2],
        result["datasets"][0]["metrics"][0],
    ]:
        assert entity["description"] == metadata["description"]
        assert entity["ai_context"] == metadata["ai_context"]
    assert result["relationships"][0]["ai_context"] == metadata["ai_context"]


@pytest.mark.parametrize(
    "path", ["address.city", "source.address.city", "source.address.region.city"]
)
def test_nested_fields_remain_paths_after_repeated_round_trips(model, path):
    model["datasets"][0]["fields"].append(_field("city", path))
    model["datasets"][0]["metrics"] = [_metric("cities", "COUNT(city)")]
    ddl = _export(model)
    normalized = _export(yaml.safe_load(convert_bigquery_to_ossie(ddl)))
    assert _export(yaml.safe_load(convert_bigquery_to_ossie(normalized))) == normalized
    assert "address." in normalized
    assert "`address.city`" not in normalized


@pytest.mark.parametrize("path", ["source.address.city", "source.address.region.city"])
def test_metric_can_read_a_nested_physical_column(model, path):
    model["datasets"][0]["metrics"] = [_metric("cities", f"COUNT({path})")]
    assert "cities_input" in _metric_sql(_round_trip(model))


@pytest.mark.parametrize("prefix", ["", "//", "https://"])
def test_resource_table_source_prefixes(model, prefix):
    model["datasets"][0]["source"] = (
        prefix + "bigquery.googleapis.com/projects/p/datasets/d/tables/t"
    )
    assert "`p`.`d`.`t` AS `Sales`" in _export(model)


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(amount)",
        "COUNT(*)",
        "SUM(Unknown.amount)",
        "SUM(Sales.amount) + COUNT(Customers.customer_id)",
        "AGG(Sales.total_revenue)",
    ],
)
def test_unplaceable_root_metric_has_explicit_exporter_warning(model, sql):
    model["metrics"] = [_metric("unplaced", sql)]
    with pytest.warns(UserWarning, match="Skipping model-root metric.*exporter"):
        assert "unplaced" not in _export(model)


@pytest.mark.parametrize("dialect", [None, "ANSI_SQL", "BIGQUERY"])
def test_root_metric_preserves_dialect_metadata_and_input(model, dialect):
    metric = _metric("root_total", "SUM(Sales.amount)")
    if dialect:
        metric["expression"] = {
            "nonportable_dialects": [
                {"dialect": dialect, "expression": "SUM(Sales.amount)"}
            ]
        }
    metric["description"] = "Root total"
    model["metrics"] = [metric]
    original = deepcopy(model)
    result = _round_trip(model)
    placed = result["datasets"][0]["metrics"][-1]
    assert placed["name"] == "root_total"
    assert placed["description"] == "Root total"
    assert _metric_sql(result, metric=1) == "SUM(amount)"
    assert model == original


def test_root_and_dataset_measure_names_cannot_collide(model):
    model["metrics"] = [_metric("TOTAL_REVENUE", "SUM(Sales.amount)")]
    with pytest.raises(OssieConversionError, match="duplicate field or metric"):
        _export(model)


def test_cli_can_opt_in_to_replacing_a_graph(tmp_path, model):
    source = tmp_path / "model.yaml"
    target = tmp_path / "graph.sql"
    source.write_text(yaml.safe_dump(model))
    cli.main(
        ["ossie-to-bigquery", "-i", str(source), "-o", str(target), "--or-replace"]
    )
    assert target.read_text().startswith("CREATE OR REPLACE PROPERTY GRAPH")


def test_native_unknown_function_does_not_claim_a_failed_translation(model):
    model["datasets"][0]["fields"].append(
        {
            "name": "custom",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "BIGQUERY", "expression": "MY_FUNCTION(amount)"}
                ]
            },
        }
    )
    with warnings.catch_warnings(record=True) as caught:
        _export(model)
    assert not any("not translated" in str(item.message) for item in caught)


@pytest.mark.parametrize(
    "entries",
    [
        [("examples", "not-json")],
        [("examples", "[1]")],
        [("instructions", "first"), ("instructions", "second")],
        [("examples", '["first"]'), ("examples", '["second"]')],
    ],
)
def test_opaque_or_duplicate_ai_extension_keys_remain_opaque(model, entries):
    entity = model["datasets"][0]
    entity["nonportable_extensions"] = [
        {
            "vendor_name": "BIGQUERY",
            "data": {
                "extensions": [{"key": key, "value": value} for key, value in entries]
            },
        }
    ]
    normalized = _round_trip(model)
    assert (
        normalized["datasets"][0]["nonportable_extensions"]
        == entity["nonportable_extensions"]
    )
    assert (
        _round_trip(normalized)["datasets"][0]["nonportable_extensions"]
        == entity["nonportable_extensions"]
    )


def test_native_edge_description_uses_an_extension_not_an_invalid_relationship_field(
    model,
):
    model["relationships"][0]["nonportable_extensions"] = [
        {"vendor_name": "BIGQUERY", "data": {"description": "Sales to their customer"}}
    ]
    ddl = _export(model)
    result = yaml.safe_load(convert_bigquery_to_ossie(ddl))
    relationship = result["relationships"][0]
    assert "description" not in relationship
    assert (
        relationship["nonportable_extensions"]
        == model["relationships"][0]["nonportable_extensions"]
    )
    assert "DEFAULT LABEL OPTIONS(description = 'Sales to their customer')" in ddl


@pytest.mark.parametrize("text", ["\n", "a\nb\t", "\\n", "a'b\\c", "日本語\n説明"])
def test_metadata_escapes_survive_default_and_property_options(model, text):
    for entity in [model["datasets"][0], model["datasets"][0]["fields"][2]]:
        entity.update(
            description=text, ai_context={"instructions": text, "examples": [text]}
        )
    result = _round_trip(model)
    for entity in [result["datasets"][0], result["datasets"][0]["fields"][2]]:
        assert entity["description"] == text
        assert entity["ai_context"] == {"instructions": text, "examples": [text]}


def test_numbered_input_properties_above_nine_stay_stable(model):
    model["datasets"][0]["fields"].extend(
        _field("revenue_input" + (f"_{index}" if index > 1 else ""))
        for index in range(1, 12)
    )
    model["datasets"][0]["metrics"] = [_metric("revenue", "SUM(amount + 1)")]
    assert "revenue_input_12" in _metric_sql(_round_trip(model))
    normalized = _export(_round_trip(model))
    assert _export(yaml.safe_load(convert_bigquery_to_ossie(normalized))) == normalized


def test_a_physical_column_named_source_is_not_a_namespace(model):
    model["datasets"][0]["fields"].append(_field("source_value", "source"))
    assert "source AS `source_value`" in _export(model)


def test_one_to_many_import_without_a_referenced_node_key_warns_instead_of_crashing():
    ddl = """CREATE PROPERTY GRAPH G
    NODE TABLES (customers PROPERTIES(customer_id), orders KEY(order_id) PROPERTIES(order_id, customer_id))
    EDGE TABLES (orders AS Contains KEY(order_id)
        SOURCE KEY(customer_id) REFERENCES customers
        DESTINATION KEY(order_id) REFERENCES orders(order_id) NO PROPERTIES)"""
    with pytest.warns(UserWarning) as caught:
        result = yaml.safe_load(convert_bigquery_to_ossie(ddl))
    assert any("without a KEY" in str(item.message) for item in caught)
    assert not result.get("relationships")


@pytest.mark.parametrize("key_kind", ["primary", "foreign"])
def test_struct_leaf_cannot_shadow_a_required_top_level_key(model, key_kind):
    dataset = model["datasets"][0]
    index = 0 if key_kind == "primary" else 1
    physical_name = dataset["fields"][index]["name"]
    alias = physical_name + "_alias"
    dataset["fields"][index] = _field(alias, "source." + physical_name)
    dataset["fields"].append(_field(physical_name, "source.payload." + physical_name))
    if key_kind == "primary":
        dataset["primary_key"] = [alias]
    else:
        model["relationships"][0]["from_columns"] = [alias]
    with pytest.raises(OssieConversionError, match="shadows required physical column"):
        _export(model)


@pytest.mark.parametrize("sql", ["SUM(amount)", "SUM(source.revenue_input.amount)"])
def test_generated_input_avoids_a_struct_source_column_name(model, sql):
    if sql == "SUM(amount)":
        model["datasets"][0]["fields"][2] = _field(
            "amount", "source.revenue_input.amount"
        )
    model["datasets"][0]["metrics"] = [_metric("revenue", sql)]
    ddl = _export(model)
    assert "MEASURE(SUM(`revenue_input_2`))" in ddl
    result = yaml.safe_load(convert_bigquery_to_ossie(ddl))
    helper = next(
        item
        for item in result["datasets"][0]["fields"]
        if item["name"] == "revenue_input_2"
    )
    assert (
        helper["expression"]["nonportable_dialects"][0]["expression"].replace("`", "")
        == "revenue_input.amount"
    )
    normalized = _export(result)
    assert _export(yaml.safe_load(convert_bigquery_to_ossie(normalized))) == normalized


@pytest.mark.parametrize("trailing", ["SELECT 1", "SUM(Sales.customer_id)"])
def test_root_metric_rejects_multiple_statements_instead_of_truncating(model, trailing):
    model["metrics"] = [_metric("invalid_root", "SUM(Sales.amount); " + trailing)]
    with pytest.warns(UserWarning, match="expected exactly one expression"):
        ddl = _export(model)
    assert "invalid_root" not in ddl


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("existing_input", [False, True])
def test_all_metrics_reserve_physical_source_names_before_allocating_inputs(
    model, reverse, existing_input
):
    if existing_input:
        model["datasets"][0]["fields"].append(
            _field("revenue_input", "source.amount + 1")
        )
    metrics = [
        _metric("revenue", "SUM(amount + 1)"),
        _metric("raw", "SUM(source.revenue_input)"),
    ]
    model["datasets"][0]["metrics"] = metrics[::-1] if reverse else metrics
    assert "MEASURE(SUM(`revenue_input_2`))" in _export(model)
