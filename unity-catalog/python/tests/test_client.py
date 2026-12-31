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

"""Deploy and MCP helpers against an in-memory transport."""

import json
from urllib.parse import urlparse

import pytest

from ossie_unity_catalog import ConvertOptions, convert_ossie_to_unity_catalog
from ossie_unity_catalog.client import UnityCatalogClient, deploy_bundle
from ossie_unity_catalog.errors import ConversionError, UnityCatalogApiError


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, url, headers, body):
        parsed = urlparse(url)
        self.calls.append((method, parsed.path))
        path = parsed.path
        payload = json.loads(body.decode("utf-8")) if body else {}
        if path.endswith("/metastore_summary"):
            return 200, {}, json.dumps({"metastore_id": "meta-1"}).encode()
        if path.endswith("/tables") and method == "POST":
            _validate_table(payload)
            return 200, {}, json.dumps(payload).encode()
        if method == "DELETE" and (
            "/schemas/" in path or "/catalogs/" in path or "/tables/" in path
        ):
            return 200, {}, b"{}"
        return 200, {}, json.dumps(payload or {"ok": True}).encode()


def _validate_table(payload: dict) -> None:
    for column in payload.get("columns") or []:
        field = json.loads(column["type_json"])
        if (
            field.get("name") != column["name"]
            or field.get("nullable") != column["nullable"]
            or field.get("metadata") != {}
            or "type" not in field
        ):
            raise AssertionError(f"invalid type_json for {column['name']}")
    if payload.get("table_type") == "EXTERNAL" and not payload.get("storage_location"):
        raise AssertionError("EXTERNAL table is missing storage_location")
    if payload.get("table_type") == "METRIC_VIEW":
        dependencies = (payload.get("view_dependencies") or {}).get("dependencies") or []
        if not dependencies:
            raise AssertionError("metric view is missing view_dependencies")
        for dependency in dependencies:
            full_name = ((dependency.get("table") or {}).get("table_full_name")) or ""
            if full_name.count(".") != 2:
                raise AssertionError(f"{full_name} is not a catalog.schema.table name")


def test_deploy_bundle_posts_catalog_schema_and_tables(retail_model):
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    ).value
    transport = FakeTransport()
    client = UnityCatalogClient("http://localhost:8080", transport=transport)
    created = deploy_bundle(client, bundle)
    paths = [path for _, path in transport.calls]
    assert any(path.endswith("/catalogs") for path in paths)
    assert any(path.endswith("/schemas") for path in paths)
    assert any(path.endswith("/tables") for path in paths)
    assert created["tables"]


class FailingTransport(FakeTransport):
    def __init__(self, fail_table: str, fail_deletes: bool = False) -> None:
        super().__init__()
        self.fail_table = fail_table
        self.fail_deletes = fail_deletes

    def __call__(self, method, url, headers, body):
        parsed = urlparse(url)
        path = parsed.path
        payload = json.loads(body.decode("utf-8")) if body else {}
        if path.endswith("/tables") and method == "POST" and payload.get("name") == self.fail_table:
            self.calls.append((method, path))
            return (
                400,
                {},
                json.dumps(
                    {
                        "error_code": "INVALID_PARAMETER_VALUE",
                        "message": f"cannot create table {self.fail_table}",
                    }
                ).encode(),
            )
        if method == "DELETE" and self.fail_deletes:
            self.calls.append((method, path))
            return (
                500,
                {},
                json.dumps({"error_code": "INTERNAL", "message": f"cannot delete {path}"}).encode(),
            )
        return super().__call__(method, url, headers, body)


def test_deploy_rolls_back_created_tables_in_reverse_order():
    bundle = {
        "catalog": {"name": "ossie"},
        "schema": {"name": "shop", "catalog_name": "ossie"},
        "tables": [
            {
                "name": "orders",
                "catalog_name": "ossie",
                "schema_name": "shop",
                "table_type": "MANAGED",
                "columns": [],
            },
            {
                "name": "customers",
                "catalog_name": "ossie",
                "schema_name": "shop",
                "table_type": "MANAGED",
                "columns": [],
            },
            {
                "name": "orders_metrics",
                "catalog_name": "ossie",
                "schema_name": "shop",
                "table_type": "METRIC_VIEW",
                "columns": [],
                "view_dependencies": {
                    "dependencies": [{"table": {"table_full_name": "ossie.shop.orders"}}]
                },
            },
        ],
    }
    transport = FailingTransport("orders_metrics")
    client = UnityCatalogClient("http://localhost:8080", transport=transport)
    with pytest.raises(UnityCatalogApiError, match="cannot create table orders_metrics"):
        deploy_bundle(client, bundle)
    deletes = [path for method, path in transport.calls if method == "DELETE"]
    assert deletes == [
        "/api/2.1/unity-catalog/tables/ossie.shop.customers",
        "/api/2.1/unity-catalog/tables/ossie.shop.orders",
        "/api/2.1/unity-catalog/schemas/ossie.shop",
        "/api/2.1/unity-catalog/catalogs/ossie",
    ]


def test_deploy_keeps_original_error_when_rollback_fails():
    bundle = {
        "catalog": {"name": "ossie"},
        "schema": {"name": "shop", "catalog_name": "ossie"},
        "tables": [
            {
                "name": "orders",
                "catalog_name": "ossie",
                "schema_name": "shop",
                "table_type": "MANAGED",
                "columns": [],
            },
            {
                "name": "customers",
                "catalog_name": "ossie",
                "schema_name": "shop",
                "table_type": "MANAGED",
                "columns": [],
            },
        ],
    }
    transport = FailingTransport("customers", fail_deletes=True)
    client = UnityCatalogClient("http://localhost:8080", transport=transport)
    with pytest.raises(UnityCatalogApiError) as raised:
        deploy_bundle(client, bundle)
    message = str(raised.value)
    assert "cannot create table customers" in message
    assert "rollback also failed" in message
    assert "delete table ossie.shop.orders" in message


def test_external_tables_require_storage_location():
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": "sales.public.orders",
                "fields": [{"name": "order_id", "expression": {"sql": "order_id"}}],
            }
        ],
    }
    convert_ossie_to_unity_catalog(model)
    with pytest.raises(ConversionError, match="require --storage-location"):
        convert_ossie_to_unity_catalog(model, options=ConvertOptions(include_dataset_tables=True))
