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

"""Server create rules, metric-view sources, and round-trip fidelity."""

import json

import pytest

from ossie_unity_catalog import (
    ConvertOptions,
    convert_ossie_to_unity_catalog,
    convert_unity_catalog_to_ossie,
)
from ossie_unity_catalog.errors import ConversionError


def test_table_payloads_meet_the_server_create_rules(retail_model):
    bundle = convert_ossie_to_unity_catalog(retail_model).value
    for table in bundle["tables"]:
        for column in table["columns"]:
            field = json.loads(column["type_json"])
            assert field["name"] == column["name"]
            assert field["nullable"] == column["nullable"]
            assert field["metadata"] == {}
        if table["table_type"] == "METRIC_VIEW":
            assert table["view_dependencies"]["dependencies"]


def test_metric_view_reads_the_dataset_source():
    field = {"name": "order_id", "expression": {"sql": "o_id"}, "datatype": "Integer"}
    dataset = {"name": "orders", "source": "sales.public.orders", "fields": [field]}
    model = {"version": "0.3.0.dev0", "name": "shop", "datasets": [dataset]}
    bundle = convert_ossie_to_unity_catalog(model).value
    view = bundle["metric_views"][0]
    assert view["yaml"]["source"] == "sales.public.orders"
    assert not any(table["table_type"] == "EXTERNAL" for table in bundle["tables"])
    stubbed = convert_ossie_to_unity_catalog(
        model, options=ConvertOptions(include_dataset_tables=True)
    ).value
    assert any(table["table_type"] == "EXTERNAL" for table in stubbed["tables"])
    assert stubbed["metric_views"][0]["yaml"]["source"] == "sales.public.orders"


def test_metric_view_members_fit_version_0_1(retail_model):
    bundle = convert_ossie_to_unity_catalog(retail_model).value
    for view in bundle["metric_views"]:
        assert view["yaml"]["version"] == "0.1"
        for member in view["yaml"]["dimensions"] + view["yaml"]["measures"]:
            assert set(member) == {"name", "expr"}
    restored = convert_unity_catalog_to_ossie(bundle).value
    orders = next(dataset for dataset in restored["datasets"] if dataset["name"] == "orders")
    revenue = next(metric for metric in orders["metrics"] if metric["name"] == "total_revenue")
    assert revenue.get("description")


def test_vendor_expression_is_not_made_portable():
    dax = {"dialect": "DAX", "expression": "SUM('Sales'[Amount])"}
    field = {"name": "amount", "expression": {"nonportable_dialects": [dax]}}
    dataset = {"name": "orders", "source": "sales.public.orders", "fields": [field]}
    model = {"version": "0.3.0.dev0", "name": "shop", "datasets": [dataset]}
    bundle = convert_ossie_to_unity_catalog(model).value
    dimensions = bundle["metric_views"][0]["yaml"]["dimensions"]
    assert dax["expression"] not in [item["expr"] for item in dimensions]
    restored = convert_unity_catalog_to_ossie(bundle).value
    for item in restored["datasets"][0]["fields"]:
        assert item["expression"].get("sql") != dax["expression"]
        assert item["expression"]["nonportable_dialects"] == [dax]


def test_reversed_relationships_keep_verbalizes(flights_ontology):
    bundle = convert_ossie_to_unity_catalog(flights_ontology).value
    restored = convert_unity_catalog_to_ossie(bundle).value
    relationships = [r for c in restored["concepts"] for r in c.get("relationships", [])]
    assert all(r.get("verbalizes") for r in relationships)
    assert "{Flight} was canceled" not in restored.get("requires", [])
    flight = next(concept for concept in restored["concepts"] if concept["name"] == "Flight")
    canceled = next(rel for rel in flight["relationships"] if rel["name"] == "canceled")
    assert canceled["verbalizes"] == ["{Flight} was canceled"]
    assert "roles" not in canceled


def test_colliding_field_names_are_rejected():
    dataset = {
        "name": "items",
        "source": "sales.public.items",
        "fields": [
            {"name": "item id", "expression": {"sql": "a1"}},
            {"name": "item_id", "expression": {"sql": "a2"}},
        ],
    }
    model = {"version": "0.3.0.dev0", "name": "shop", "datasets": [dataset]}
    with pytest.raises(ConversionError, match="item id.*item_id"):
        convert_ossie_to_unity_catalog(model)


def test_delimited_keys_round_trip():
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "buyers",
                "source": "sales.public.buyers",
                "primary_key": ["acct,id", "site"],
                "fields": [
                    {"name": "buyer=key", "expression": {"sql": "buyer_key"}},
                    {"name": "site", "expression": {"sql": "site"}},
                    {"name": "acct,id", "expression": {"sql": "acct_id"}},
                ],
            },
            {
                "name": "orders",
                "source": "sales.public.orders",
                "fields": [
                    {"name": "id", "expression": {"sql": "id"}},
                    {"name": "store", "expression": {"sql": "store"}},
                ],
            },
        ],
        "relationships": [
            {
                "name": "buyer",
                "from": "orders",
                "to": "buyers",
                "from_columns": ["id", "store"],
                "to_columns": ["buyer=key", "site"],
            }
        ],
    }
    bundle = convert_ossie_to_unity_catalog(model).value
    restored = convert_unity_catalog_to_ossie(bundle).value
    buyers = next(dataset for dataset in restored["datasets"] if dataset["name"] == "buyers")
    assert buyers["primary_key"] == ["acct,id", "site"]
    relationship = restored["relationships"][0]
    assert relationship["from_columns"] == ["id", "store"]
    assert relationship["to_columns"] == ["buyer=key", "site"]
