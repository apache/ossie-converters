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
)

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


def test_a_tagged_ossie_sql_entry_becomes_the_portable_sql():
    view = retail_view()
    view["metrics"] = [{"name": "Rows", "expression": {"dialects": [
        {"dialect": "OSSIE_SQL_2026", "expression": "COUNT(*)"},
        {"dialect": "DAX", "expression": "COUNTROWS(sales)"},
    ]}}]
    metric = fabric_to_ossie(view).document["metrics"][0]
    assert metric["expression"] == {
        "sql": "COUNT(*)",
        "nonportable_dialects": [{"dialect": "DAX", "expression": "COUNTROWS(sales)"}],
    }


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
