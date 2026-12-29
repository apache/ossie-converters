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

"""Import: Fabric semantic view -> Apache Ossie."""

import json

import pytest
from conftest import FIXTURES, fixture_body

from ossie_fabric_semantic_view import (
    ConversionError,
    dump_yaml,
    fabric_to_ossie,
    load_yaml,
    ossie_to_fabric,
)
from ossie_fabric_semantic_view.model import sql_references

RETAIL = FIXTURES / "retail"


def retail_view():
    return load_yaml(fixture_body(RETAIL / "retail.semantic_view.yaml"))


def test_retail_view_imports_to_the_expected_document():
    result = fabric_to_ossie(retail_view())
    assert result.issues == []
    assert dump_yaml(result.document) == fixture_body(RETAIL / "retail.ossie.yaml")


def test_import_validates_against_the_ossie_schema(ossie_validator):
    document = fabric_to_ossie(retail_view()).document
    errors = [e.message for e in ossie_validator.iter_errors(document)]
    assert errors == []


def test_columns_used_become_fields_and_to_columns_become_keys():
    datasets = {d["name"]: d for d in fabric_to_ossie(retail_view()).document["datasets"]}
    assert datasets["customers"]["primary_key"] == ["customer_id"]
    assert datasets["dates"]["primary_key"] == ["date"]
    assert "primary_key" not in datasets["sales"]
    fields = {f["name"]: f["expression"]["sql"] for f in datasets["sales"]["fields"]}
    # Every column a relationship or a DAX metric names, quoted when it is not plain.
    assert fields == {
        "customer_id": "customer_id",
        "product_id": "product_id",
        "order date": '"order date"',
        "net_amount": "net_amount",
        "order_id": "order_id",
    }


def test_single_table_aggregations_become_dataset_metrics_with_portable_sql():
    document = fabric_to_ossie(retail_view()).document
    sales = next(d for d in document["datasets"] if d["name"] == "sales")
    sql = {m["name"]: m["expression"]["sql"] for m in sales["metrics"]}
    assert sql == {"Total Net Sales": "SUM(net_amount)", "Order Count": "COUNT(DISTINCT order_id)", "Sales Lines": "COUNT(*)"}
    # The DAX stays beside the SQL, so the export writes it back unchanged.
    assert all(m["expression"]["nonportable_dialects"][0]["dialect"] == "DAX" for m in sales["metrics"])
    # DISTINCTCOUNT counts BLANK and SQL's COUNT(DISTINCT) skips NULL: no SQL is claimed.
    root = {m["name"]: m["expression"] for m in document["metrics"]}
    assert set(root) == {"Average Order Value", "Products Sold"}
    assert all("sql" not in e for e in root.values())


def test_a_view_split_across_files_imports_like_one_file():
    view = retail_view()
    first = {k: view[k] for k in ("version", "name", "description", "datasets")}
    second = {"version": view["version"], "name": "retail_part_2", "relationships": view["relationships"]}
    third = {"version": view["version"], "name": "retail_part_3", "description": view["description"], "metrics": view["metrics"]}
    assert fabric_to_ossie([first, second, third]).document == fabric_to_ossie(view).document


def test_different_top_level_descriptions_are_refused_as_fabric_does():
    view = retail_view()
    other = {"version": view["version"], "name": "x", "description": "something else", "metrics": view["metrics"]}
    with pytest.raises(ConversionError, match="different top-level descriptions"):
        fabric_to_ossie([view, other])


def test_undeclared_tables_are_read_in_dbo_and_reported():
    view = {
        "version": "0.2.0.dev0",
        "name": "metrics_only",
        "relationships": [
            {"name": "r", "from": "sales", "to": "stores", "from_columns": ["store_id"], "to_columns": ["store_id"]},
        ],
        "metrics": [{"name": "Rows", "expression": {"dialects": [{"dialect": "DAX", "expression": "COUNTROWS(sales)"}]}}],
    }
    result = fabric_to_ossie(view)
    sources = {d["name"]: d["source"] for d in result.document["datasets"]}
    assert sources == {"sales": "dbo.sales", "stores": "dbo.stores"}
    assert result.codes == ["dataset_inferred", "dataset_inferred"]


def test_several_to_columns_on_one_table_become_unique_keys():
    view = {
        "version": "0.2.0.dev0",
        "name": "roles",
        "datasets": [{"name": "flights", "source": "dbo.flights"}, {"name": "airports", "source": "dbo.airports"}],
        "relationships": [
            {"name": "origin", "from": "flights", "to": "airports", "from_columns": ["origin"], "to_columns": ["code"]},
            {"name": "origin_id", "from": "flights", "to": "airports", "from_columns": ["origin_id"], "to_columns": ["id"]},
        ],
    }
    result = fabric_to_ossie(view)
    airports = result.document["datasets"][1]
    assert "primary_key" not in airports and airports["unique_keys"] == [["code"], ["id"]]
    assert result.codes == ["several_to_columns"]


def test_custom_extensions_become_nonportable_extensions_with_object_data():
    view = retail_view()
    view["custom_extensions"] = [{"vendor_name": "EXAMPLE_VENDOR", "data": json.dumps({"team": "finance"})}]
    view["datasets"][0]["custom_extensions"] = [{"vendor_name": "EXAMPLE_VENDOR", "data": "not json"}]
    result = fabric_to_ossie(view)
    assert result.document["nonportable_extensions"] == [{"vendor_name": "EXAMPLE_VENDOR", "data": {"team": "finance"}}]
    sales = result.document["datasets"][0]
    assert sales["nonportable_extensions"] == [{"vendor_name": "EXAMPLE_VENDOR", "data": {"value": "not json"}}]
    assert result.codes == ["extension_data_not_object"]


def test_metric_without_dax_is_kept_and_reported():
    view = retail_view()
    view["metrics"] = [{"name": "Rows", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "COUNT(*)"}]}}]
    result = fabric_to_ossie(view)
    assert result.document["metrics"] == [
        {"name": "Rows", "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "COUNT(*)"}]}}
    ]
    assert result.codes == ["metric_without_dax"]


def test_unknown_properties_and_versions_are_reported_not_dropped_silently():
    view = retail_view()
    view["version"] = "0.3.0.dev0"
    view["owner"] = "someone"
    result = fabric_to_ossie(view)
    assert result.codes == ["unexpected_version", "unknown_property"]


def test_dialect_entries_are_written_under_nonportable_dialects():
    text = dump_yaml(fabric_to_ossie(retail_view()).document)
    assert "nonportable_dialects:" in text
    assert not any(line.strip() == "dialects:" for line in text.splitlines())


def sql_view(sql, dax=None, name="Paid"):
    entries = [{"dialect": "OSSIE_SQL_2026", "expression": sql}]
    if dax:
        entries.append({"dialect": "DAX", "expression": dax})
    return {
        "version": "0.2.0.dev0",
        "name": "v",
        "datasets": [{"name": "orders", "source": "dbo.orders"}, {"name": "customers", "source": "dbo.customers"}],
        "metrics": [{"name": name, "expression": {"dialects": entries}}],
    }


PAID_SQL = "SUM(amount) FILTER (WHERE status = 'paid')"
PAID_DAX = "CALCULATE(SUM('orders'[amount]), 'orders'[status] = \"paid\")"


@pytest.mark.parametrize("sql, dax", [
    (PAID_SQL, PAID_DAX),
    ("SUM(Amount)", "SUM(orders[amount])"),
    ("COUNT(*)", "COUNTROWS(orders)"),
])
def test_unqualified_ossie_sql_becomes_a_metric_of_the_one_dataset_its_dax_reads(sql, dax, ossie_validator):
    result = fabric_to_ossie(sql_view(sql, dax))
    assert result.issues == []
    assert "metrics" not in result.document
    (metric,) = result.document["datasets"][0]["metrics"]
    assert metric["expression"] == {"sql": sql, "nonportable_dialects": [{"dialect": "DAX", "expression": dax}]}
    assert [e.message for e in ossie_validator.iter_errors(result.document)] == []
    # The way back keeps the metric.
    back = ossie_to_fabric(result.document)
    assert back.document["metrics"][0]["expression"]["dialects"][0]["expression"] == dax


@pytest.mark.parametrize("dax", [None, "SUM('orders'[amount])"])
def test_qualified_ossie_sql_stays_at_the_root_and_its_columns_become_fields(dax):
    sql = "SUM(orders.amount) FILTER (WHERE Orders.\"order status\" = 'paid')"
    result = fabric_to_ossie(sql_view(sql, dax))
    assert result.codes == ([] if dax else ["metric_without_dax"])
    (metric,) = result.document["metrics"]
    assert metric["expression"]["sql"] == sql
    fields = {f["name"]: f["expression"]["sql"] for f in result.document["datasets"][0]["fields"]}
    assert fields == {"amount": "amount", "order status": '"order status"'}


@pytest.mark.parametrize("sql, dax", [
    (PAID_SQL, None),                                                    # nothing says which dataset
    ("COUNT(*)", None),
    ("SUM(amount)", "SUM('orders'[amount]) / COUNTROWS('customers')"),   # two datasets
    ("SUM(amount)", "SUM('orders'[amount]) + SUMX(customers, 1)"),
    ("SUM(amount)", "SUM('orders'[amount]) + [Other Measure]"),          # a measure may read any table
    ("SUM(net)", "SUM('orders'[amount])"),                               # a name the dataset does not have
    ("SUM(orders.amount) FILTER (WHERE status = 'paid')", PAID_DAX),     # half qualified
    ("SUM(sales.amount)", "SUM('orders'[amount])"),                      # an unknown dataset
    ("SUM(source.amount)", "SUM('orders'[amount])"),
    ("AGG(orders.total)", "SUM('orders'[amount])"),
    ("SUM(amount) @ 1", "SUM('orders'[amount])"),                        # not readable
])
def test_ossie_sql_without_a_scope_is_reported_and_not_called_portable(sql, dax, ossie_validator):
    result = fabric_to_ossie(sql_view(sql, dax))
    assert "sql_not_portable" in result.codes
    (metric,) = result.document["metrics"]
    assert "sql" not in metric["expression"]
    assert {"dialect": "OSSIE_SQL_2026", "expression": sql} in metric["expression"]["nonportable_dialects"]
    assert [e.message for e in ossie_validator.iter_errors(result.document)] == []


def test_ossie_sql_stays_out_of_a_dataset_that_already_has_the_name():
    result = fabric_to_ossie(sql_view("SUM(amount)", "SUM('orders'[amount])", name="amount"))
    assert result.codes == ["sql_not_portable"]
    assert [m["name"] for m in result.document["metrics"]] == ["amount"]


@pytest.mark.parametrize("sql, names", [
    ("SUM(CASE WHEN status = 'it''s' THEN amount ELSE 0 END)", ["status", "amount"]),
    ("SUM(CAST(amount AS DECIMAL(10, 2)))", ["amount"]),
    ("COUNT(*) FILTER (WHERE created >= DATE '2026-01-01' AND EXTRACT(YEAR FROM shipped) = 2026)", ["created", "shipped"]),
    ("AVG(DATEDIFF(day, ordered, shipped))", ["ordered", "shipped"]),
    ("PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount DESC NULLS LAST)", ["amount"]),
    ("SUM(SUM(amount)) OVER (PARTITION BY region ORDER BY day ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)", ["amount", "region", "day"]),
    ("MAX(date) - MIN(range) + SUM(first)", ["date", "range", "first"]),    # keywords only in their own place
    ("SUM(value) /* not_a_name */ -- nor_this", ["value"]),
    ('SUM("order date".x)', ["order date.x"]),
    ("COUNT(DISTINCT customer) IS NOT NULL", ["customer"]),
])
def test_names_in_ossie_sql_are_told_from_keywords(sql, names):
    assert [".".join(p.text for p in r) for r in sql_references(sql)] == names


def test_a_conflicting_ai_context_in_a_second_file_is_reported():
    view = retail_view() | {"ai_context": {"instructions": "first"}}
    base = {"version": view["version"], "name": "part"}
    same, other = base | {"ai_context": {"instructions": "first"}}, base | {"ai_context": {"instructions": "second"}}
    assert fabric_to_ossie([view, same, base]).issues == []
    result = fabric_to_ossie([view, same, other])
    assert result.document["ai_context"] == {"instructions": "first"}
    assert [(i.code, i.where) for i in result.issues] == [("conflicting_ai_context", "file 3")]


@pytest.mark.parametrize(
    "document, message",
    [
        ([], "no semantic view documents"),
        ({"version": "0.2.0.dev0"}, "need"),
        ({"semantic_model": []}, "Ossie 0.1"),
        ({"version": "0.2.0.dev0", "name": "empty"}, "declares no dataset"),
    ],
)
def test_inputs_that_are_not_a_view_are_refused(document, message):
    with pytest.raises(ConversionError, match=message):
        fabric_to_ossie(document)


def test_declared_field_dialects_are_written_under_nonportable_dialects(ossie_validator):
    view = retail_view()
    view["datasets"][0]["fields"] = [{"name": "region_code", "expression": {"dialects": [
        {"dialect": "DAX", "expression": "'x'[region_code]"}]}}]
    document = fabric_to_ossie(view).document
    field = next(f for f in document["datasets"][0]["fields"] if f["name"] == "region_code")
    assert field["expression"] == {"nonportable_dialects": [{"dialect": "DAX", "expression": "'x'[region_code]"}]}
    assert [e.message for e in ossie_validator.iter_errors(document)] == []


def test_counta_is_read_as_sql_count_and_kept_as_dax():
    dax = "COUNTA('orders'[paid])"
    view = {"version": "0.2.0.dev0", "name": "v", "datasets": [{"name": "orders", "source": "dbo.orders"}],
            "metrics": [{"name": "Paid Known", "expression": {"dialects": [{"dialect": "DAX", "expression": dax}]}}]}
    metric = fabric_to_ossie(view).document["datasets"][0]["metrics"][0]
    assert metric["expression"] == {"sql": "COUNT(paid)", "nonportable_dialects": [{"dialect": "DAX", "expression": dax}]}
