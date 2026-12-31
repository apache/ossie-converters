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

"""Export: Apache Ossie -> Fabric semantic view."""

import copy

import pytest
from conftest import FIXTURES, assert_publishable, fixture_body

from ossie_fabric_semantic_view import (
    ConversionError,
    dump_yaml,
    load_yaml,
    ossie_to_fabric,
)

ORDERS = FIXTURES / "orders"


def orders_model():
    return load_yaml(fixture_body(ORDERS / "orders.ossie.yaml"))


def test_the_orders_fixture_is_a_valid_ossie_document(ossie_validator):
    assert [e.message for e in ossie_validator.iter_errors(orders_model())] == []


def test_orders_exports_to_the_expected_view():
    result = ossie_to_fabric(orders_model())
    assert dump_yaml(result.document) == fixture_body(ORDERS / "orders.semantic_view.yaml")
    expected = load_yaml(fixture_body(ORDERS / "orders.issues.yaml"))
    assert [{"code": i.code, "where": i.where} for i in result.issues] == expected


def test_the_export_holds_only_what_fabric_publishes():
    assert_publishable(ossie_to_fabric(orders_model()).document)


def test_one_to_many_is_written_from_the_many_side():
    view = ossie_to_fabric(orders_model()).document
    rel = next(r for r in view["relationships"] if r["name"] == "customers_to_orders")
    assert (rel["from"], rel["to"]) == ("orders", "customers")


def test_sql_aggregations_translate_to_dax_and_dax_entries_are_kept():
    metrics = {m["name"]: m["expression"]["dialects"][0]["expression"] for m in ossie_to_fabric(orders_model()).document["metrics"]}
    assert metrics["revenue"] == "SUM('order_lines'[amount])"
    assert metrics["line_count"] == "COUNTROWS('order_lines')"
    assert metrics["average_quantity"] == "AVERAGE('order_lines'[quantity])"
    assert metrics["distinct_buyers"] == "DISTINCTCOUNTNOBLANK('orders'[customer_id])"
    assert metrics["revenue_share"] == "DIVIDE([revenue], CALCULATE([revenue], ALL('order_lines')))"


def test_dax_expressions_are_double_quoted_in_the_file():
    text = dump_yaml(ossie_to_fabric(orders_model()).document)
    assert "expression: \"SUM('order_lines'[amount])\"" in text


def test_relationships_name_columns_not_fields():
    model = orders_model()
    orders = next(d for d in model["datasets"] if d["name"] == "orders")
    orders["fields"][0] = {"name": "id", "expression": {"sql": '"Order ID"'}}
    orders["primary_key"] = ["id"]
    model["relationships"][0]["to_columns"] = ["id"]
    rel = ossie_to_fabric(model).document["relationships"][0]
    assert rel["to_columns"] == ["Order ID"]


def test_a_to_side_that_is_not_a_declared_key_is_written_and_reported():
    model = orders_model()
    products = next(d for d in model["datasets"] if d["name"] == "products")
    del products["primary_key"]
    result = ossie_to_fabric(model)
    assert any(r["name"] == "lines_to_products" for r in result.document["relationships"])
    assert ("to_side_not_unique", "relationship 'lines_to_products'") in [(i.code, i.where) for i in result.issues]


def test_one_to_one_is_reported():
    model = orders_model()
    model["relationships"][0]["cardinality"] = "OneToOne"
    assert "one_to_one" in ossie_to_fabric(model).codes


def test_the_input_is_not_changed():
    model = orders_model()
    before = copy.deepcopy(model)
    ossie_to_fabric(model)
    assert model == before


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda d: d.update(version="0.2.0.dev0"), "expected Ossie version"),
        (lambda d: d.update(datasets=[]), "no datasets"),
        (lambda d: d.update(semantic_model=[]), "semantic_model"),
        (lambda d: d.update(datasets=[{"name": "q", "source": "SELECT 1"}]), "no dataset of the model"),
    ],
)
def test_documents_that_cannot_be_exported_are_refused(change, message):
    model = orders_model()
    change(model)
    with pytest.raises(ConversionError, match=message):
        ossie_to_fabric(model)


def test_a_table_source_object_is_read():
    model = orders_model()
    model["datasets"][0]["source"] = {"kind": "table", "identifier": ["sales", "orders"]}
    view = ossie_to_fabric(model).document
    assert view["datasets"][0]["source"] == "sales.orders"


def test_a_table_source_object_with_a_catalog_drops_it_and_says_so():
    model = orders_model()
    model["datasets"][0]["source"] = {"kind": "table", "identifier": ["lake", "sales", "orders"]}
    result = ossie_to_fabric(model)
    assert result.document["datasets"][0]["source"] == "sales.orders"
    assert "source_catalog_dropped" in result.codes


def test_a_source_object_of_another_kind_is_left_out():
    model = orders_model()
    name = model["datasets"][0]["name"]
    model["datasets"][0]["source"] = {"kind": "query", "sql": "SELECT 1"}
    result = ossie_to_fabric(model)
    assert name not in [d["name"] for d in result.document["datasets"]]
    assert "unsupported_source" in result.codes


def test_the_legacy_dialects_key_is_still_read():
    model = orders_model()
    for metric in model.get("metrics") or []:
        expression = metric["expression"]
        if "nonportable_dialects" in expression:
            expression["dialects"] = expression.pop("nonportable_dialects")
    assert ossie_to_fabric(model).document == ossie_to_fabric(orders_model()).document


def test_a_tagged_ossie_sql_entry_is_opaque_under_nonportable_dialects():
    model = orders_model()
    model["metrics"] = [{"name": "tagged", "expression": {"nonportable_dialects": [
        {"dialect": "OSSIE_SQL_2026", "expression": "SUM(order_lines.amount)"}]}}]
    result = ossie_to_fabric(model)
    assert "tagged" not in [m["name"] for m in result.document.get("metrics", [])]
    assert ("no_dax", "metric 'tagged'") in [(i.code, i.where) for i in result.issues]


def test_display_names_and_extended_metadata_are_reported():
    model = orders_model()
    field = model["datasets"][0]["fields"][0]
    field["display_name"] = "Shown name"
    field["extended_metadata"] = {"hidden": True}
    result = ossie_to_fabric(model)
    where = f"dataset '{model['datasets'][0]['name']}' field '{field['name']}'"
    messages = [i.message for i in result.issues if i.where == where and i.code == "omitted"]
    assert messages and "display_name" in messages[0] and "extended_metadata" in messages[0]


def _export_metric(sql, datatype, scope=None, column="paid", name="paid"):
    model = orders_model()
    orders = next(d for d in model["datasets"] if d["name"] == "orders")
    field = {"name": name, "expression": {"sql": column}}
    orders["fields"].append({**field, "datatype": datatype} if datatype else field)
    metric = {"name": "m", "expression": {"sql": sql}}
    (model if scope is None else orders).setdefault("metrics", []).append(metric)
    result = ossie_to_fabric(model)
    dax = [m["expression"]["dialects"][0]["expression"] for m in result.document["metrics"] if m["name"] == "m"]
    return model, dax, [i.code for i in result.issues if i.where == "metric 'm'"]


@pytest.mark.parametrize("datatype", ["Boolean", None, "Opaque"])
def test_count_is_counta_unless_the_type_is_known_to_be_countable(datatype, ossie_validator):
    model, dax, codes = _export_metric("COUNT(orders.paid)", datatype)
    assert [e.message for e in ossie_validator.iter_errors(model)] == []
    assert (dax, codes) == (["COUNTA('orders'[paid])"], [])


@pytest.mark.parametrize("datatype", ["String", "Integer", "Decimal", "Float", "Date", "Time", "DateTime", "DateTimeTz"])
def test_count_stays_count_for_a_countable_type(datatype):
    assert _export_metric("COUNT(orders.paid)", datatype)[1:] == (["COUNT('orders'[paid])"], [])


@pytest.mark.parametrize(("sql", "datatype"), [
    ("MIN(orders.paid)", "Boolean"),
    ("MAX(orders.paid)", "Boolean"),
    ("SUM(orders.paid)", "Boolean"),
    ("AVG(orders.paid)", "Boolean"),
    ("SUM(orders.paid)", "String"),
    ("AVG(orders.paid)", "Date"),
])
def test_an_aggregation_dax_lacks_for_the_type_is_reported_and_left_out(sql, datatype):
    assert _export_metric(sql, datatype)[1:] == ([], ["unsupported_datatype"])


@pytest.mark.parametrize(("sql", "datatype", "dax"), [
    ("MAX(orders.paid)", "Date", "MAX('orders'[paid])"),
    ("MIN(orders.paid)", "String", "MIN('orders'[paid])"),
    ("SUM(orders.paid)", None, "SUM('orders'[paid])"),
    ("COUNT(DISTINCT orders.paid)", "Boolean", "DISTINCTCOUNTNOBLANK('orders'[paid])"),
])
def test_other_aggregations_are_translated_as_before(sql, datatype, dax):
    assert _export_metric(sql, datatype)[1:] == ([dax], [])


@pytest.mark.parametrize("sql", ["COUNT(is_paid)", "COUNT(orders.is_paid)", "COUNT(source.paid_flag)"])
def test_a_dataset_metric_uses_the_type_of_the_field_it_names(sql):
    got = _export_metric(sql, "Boolean", scope="orders", column="paid_flag", name="is_paid")
    assert got[1:] == (["COUNTA('orders'[paid_flag])"], [])


def test_a_dax_entry_is_kept_whatever_the_type():
    model = orders_model()
    orders = next(d for d in model["datasets"] if d["name"] == "orders")
    orders["fields"].append({"name": "paid", "expression": {"sql": "paid"}, "datatype": "Boolean"})
    dax = "MAXA('orders'[paid])"
    model["metrics"].append({"name": "m", "expression": {"sql": "MAX(orders.paid)", "nonportable_dialects": [{"dialect": "DAX", "expression": dax}]}})
    metrics = {m["name"]: m["expression"]["dialects"][0]["expression"] for m in ossie_to_fabric(model).document["metrics"]}
    assert metrics["m"] == dax
