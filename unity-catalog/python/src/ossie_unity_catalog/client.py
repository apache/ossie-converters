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

"""REST client for a Unity Catalog OSS server.

The client uses the standard library so conversion stays offline-testable.
A transport can be injected for tests.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from ossie_unity_catalog.errors import UnityCatalogApiError

BASE_PATH = "/api/2.1/unity-catalog"

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


class UnityCatalogClient:
    """Call Unity Catalog REST APIs for catalogs, schemas, and tables."""

    def __init__(
        self,
        uri: str,
        token: str | None = None,
        transport: Transport | None = None,
    ) -> None:
        self.uri = uri.rstrip("/")
        self.token = token
        self._transport = transport or _urllib_transport

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
    ) -> Any:
        query = f"?{urlencode(params)}" if params else ""
        url = f"{self.uri}{BASE_PATH}{path}{query}"
        headers = {"Accept": "application/json"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        status, _, raw = self._transport(method, url, headers, payload)
        if status >= 400:
            raise _api_error(status, raw)
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def metastore_id(self) -> str:
        summary = self.request("GET", "/metastore_summary")
        return str(summary["metastore_id"])

    def create_catalog(self, payload: Mapping[str, Any]) -> Any:
        return self.request("POST", "/catalogs", body=payload)

    def create_schema(self, payload: Mapping[str, Any]) -> Any:
        return self.request("POST", "/schemas", body=payload)

    def create_table(self, payload: Mapping[str, Any]) -> Any:
        return self.request("POST", "/tables", body=payload)

    def delete_schema(self, catalog: str, schema: str) -> Any:
        return self.request("DELETE", f"/schemas/{_segment(catalog)}.{_segment(schema)}")

    def delete_catalog(self, catalog: str) -> Any:
        return self.request("DELETE", f"/catalogs/{_segment(catalog)}")


def deploy_bundle(client: UnityCatalogClient, bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Create catalog, schema, and table objects from a bundle."""
    created: dict[str, Any] = {}
    catalog_created = False
    schema_created = False
    try:
        if bundle.get("catalog"):
            created["catalog"] = client.create_catalog(bundle["catalog"])
            catalog_created = True
        if bundle.get("schema"):
            created["schema"] = client.create_schema(bundle["schema"])
            schema_created = True
        created["tables"] = [client.create_table(table) for table in bundle.get("tables") or []]
    except UnityCatalogApiError:
        _rollback_catalog(client, bundle, catalog_created, schema_created)
        raise
    return created


def _rollback_catalog(
    client: UnityCatalogClient,
    bundle: Mapping[str, Any],
    catalog_created: bool,
    schema_created: bool,
) -> None:
    """Drop a catalog or schema this deploy created before a table create failed."""
    schema = bundle.get("schema") or {}
    catalog = bundle.get("catalog") or {}
    if schema_created and schema.get("catalog_name") and schema.get("name"):
        try:
            client.delete_schema(str(schema["catalog_name"]), str(schema["name"]))
        except UnityCatalogApiError as error:
            raise UnityCatalogApiError(
                error.status,
                error.error_code,
                f"table create failed and schema rollback failed: {error.message}",
            ) from error
    if catalog_created and catalog.get("name"):
        try:
            client.delete_catalog(str(catalog["name"]))
        except UnityCatalogApiError as error:
            raise UnityCatalogApiError(
                error.status,
                error.error_code,
                f"table create failed and catalog rollback failed: {error.message}",
            ) from error


def _segment(value: str) -> str:
    if not value or value in {".", ".."}:
        raise ValueError("path segment must not be empty, . or ..")
    return quote(value, safe="")


def _urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, dict[str, str], bytes]:
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request) as response:
            return response.status, dict(response.headers), response.read()
    except HTTPError as error:
        return error.code, dict(error.headers or {}), error.read()
    except URLError as error:
        raise UnityCatalogApiError(0, "UNAVAILABLE", str(error.reason)) from error


def _api_error(status: int, raw: bytes) -> UnityCatalogApiError:
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        body = {}
    return UnityCatalogApiError(
        status,
        str(body.get("error_code") or "UNKNOWN"),
        str(body.get("message") or raw.decode("utf-8", errors="replace")),
    )
