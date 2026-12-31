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

"""Catalog, metric-view, and knowledge mapping for a semantic model."""

from ossie_unity_catalog import ConvertOptions, convert_ossie_to_unity_catalog
from ossie_unity_catalog.names import slug_domain_id


def test_retail_model_emits_catalog_tables_and_metric_views(retail_model):
    result = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    )
    bundle = result.value
    assert bundle["catalog"]["name"] == "ossie"
    assert bundle["schema"]["name"] == "retail_model"
    dataset_tables = [
        table
        for table in bundle["tables"]
        if (table.get("properties") or {}).get("ossie.dataset")
        and table["table_type"] != "METRIC_VIEW"
    ]
    assert dataset_tables == []
    stubbed = convert_ossie_to_unity_catalog(
        retail_model,
        options=ConvertOptions(storage_location="file:///tmp/ossie", include_dataset_tables=True),
    ).value
    dataset_tables = [
        table
        for table in stubbed["tables"]
        if (table.get("properties") or {}).get("ossie.dataset")
        and table["table_type"] != "METRIC_VIEW"
    ]
    names = {table["properties"]["ossie.dataset"] for table in dataset_tables}
    assert {"customers", "orders", "returns"} <= names
    orders = next(table for table in dataset_tables if table["name"] == "orders")
    assert orders["table_type"] == "EXTERNAL"
    assert {column["name"] for column in orders["columns"]} >= {"order_id", "amount"}
    views = {view["name"] for view in bundle["metric_views"]}
    assert "orders_metrics" in views
    orders_view = next(view for view in bundle["metric_views"] if view["name"] == "orders_metrics")
    assert orders_view["yaml"]["version"] == "0.1"
    assert any(measure["name"] == "total_revenue" for measure in orders_view["yaml"]["measures"])
    assert bundle["domain"]["domain_id"] == slug_domain_id("retail_model")
    class_pages = [page for page in bundle["pages"] if page["page_type"] == "CLASS"]
    assert {page["display_name"] for page in class_pages} >= {"orders", "customers"}
    property_pages = [page for page in bundle["pages"] if page["page_type"] == "PROPERTY"]
    assert any(page["display_name"] == "amount" for page in property_pages)
    relationship_pages = [page for page in bundle["pages"] if page["page_type"] == "RELATIONSHIP"]
    assert relationship_pages
    assert bundle["snippets"]
    assert bundle["tags"]
    assert "uc:Domain" in bundle["turtle"]
    assert "[] a uc:ExportPage ." in bundle["turtle"]


def test_conversion_is_deterministic(retail_model):
    options = ConvertOptions(storage_location="file:///tmp/ossie")
    first = convert_ossie_to_unity_catalog(retail_model, options=options).value
    second = convert_ossie_to_unity_catalog(retail_model, options=options).value
    assert first["pages"] == second["pages"]
    assert first["turtle"] == second["turtle"]
    assert first["tables"] == second["tables"]
