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

from ossie_unity_catalog import ConvertOptions, convert_ossie_to_unity_catalog
from ossie_unity_catalog.client import UnityCatalogClient, deploy_bundle


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.pages = 0

    def __call__(self, method, url, headers, body):
        parsed = urlparse(url)
        self.calls.append((method, parsed.path))
        path = parsed.path
        payload = json.loads(body.decode("utf-8")) if body else {}
        if path.endswith("/metastore_summary"):
            return 200, {}, json.dumps({"metastore_id": "meta-1"}).encode()
        if path.endswith("/mcp/ontology"):
            return (
                200,
                {},
                json.dumps(
                    {"jsonrpc": "2.0", "id": payload.get("id"), "result": {"tools": []}}
                ).encode(),
            )
        if path.endswith("/knowledge/pages") and method == "POST":
            self.pages += 1
            name = f"pages/server-{self.pages}"
            response = dict(payload)
            response["name"] = name
            return 200, {}, json.dumps(response).encode()
        if "/runs/" in path and path.endswith("/finish"):
            return 200, {}, json.dumps({"run_id": "1", "state": "FINISHED"}).encode()
        if path.endswith("/runs") and method == "POST":
            return 200, {}, json.dumps({"run_id": "1"}).encode()
        if path.endswith("/knowledge/sources") and method == "POST":
            return 200, {}, json.dumps({"name": "sources/src-1"}).encode()
        if path.endswith("/tables") and method == "POST":
            _validate_table(payload)
            return 200, {}, json.dumps(payload).encode()
        if method == "DELETE" and ("/schemas/" in path or "/catalogs/" in path):
            return 200, {}, b"{}"
        if path.endswith("/merge"):
            return (
                200,
                {},
                json.dumps(
                    {
                        "results": [
                            {"outcome": "CREATED"} for _ in (payload or {}).get("items") or []
                        ]
                    }
                ).encode(),
            )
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
    if payload.get("table_type") == "METRIC_VIEW":
        dependencies = (payload.get("view_dependencies") or {}).get("dependencies") or []
        if not dependencies:
            raise AssertionError("metric view is missing view_dependencies")


def test_deploy_bundle_posts_catalog_domain_pages_and_snippets(retail_model):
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
    assert any(path.endswith("/domains") for path in paths)
    assert any(path.endswith("/knowledge/pages") for path in paths)
    assert any(path.endswith("/knowledge/sources") for path in paths)
    assert created["pages"]
    listed = client.mcp("tools/list")
    assert listed["result"]["tools"] == []
