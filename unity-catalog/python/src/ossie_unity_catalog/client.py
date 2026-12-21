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

Conversion, HTTP, and rollback live in the Rust library. This module translates
arguments, results, and errors, and forwards an optional Python transport.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from ossie_unity_catalog import _ossie_unity_catalog as native
from ossie_unity_catalog.errors import UnityCatalogApiError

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
        self._transport = transport
        self._native = native.UnityCatalogClient(self.uri, token=token, transport=transport)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
    ) -> Any:
        try:
            raw = self._native.request(
                method, path, params=dict(params) if params else None, body=body
            )
        except native.UnityCatalogApiError as error:
            raise _api_error(error) from error
        if raw in {"", "null"}:
            return None
        return json.loads(raw)

    def metastore_id(self) -> str:
        try:
            return str(self._native.metastore_id())
        except native.UnityCatalogApiError as error:
            raise _api_error(error) from error

    def create_catalog(self, payload: Mapping[str, Any]) -> Any:
        return self.request("POST", "/catalogs", body=payload)

    def create_schema(self, payload: Mapping[str, Any]) -> Any:
        return self.request("POST", "/schemas", body=payload)

    def create_table(self, payload: Mapping[str, Any]) -> Any:
        return self.request("POST", "/tables", body=payload)

    def delete_schema(self, catalog: str, schema: str) -> Any:
        return self.request("DELETE", f"/schemas/{catalog}.{schema}")

    def delete_catalog(self, catalog: str) -> Any:
        return self.request("DELETE", f"/catalogs/{catalog}")


def deploy_bundle(client: UnityCatalogClient, bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Create catalog, schema, and table objects from a bundle."""
    try:
        raw = client._native.deploy_bundle(json.dumps(bundle))
    except native.UnityCatalogApiError as error:
        raise _api_error(error) from error
    created = json.loads(raw)
    if not isinstance(created, dict):
        raise UnityCatalogApiError(0, "UNKNOWN", "deploy did not return an object")
    return created


def _api_error(error: BaseException) -> UnityCatalogApiError:
    return UnityCatalogApiError(
        int(getattr(error, "status", 0) or 0),
        str(getattr(error, "error_code", "UNKNOWN") or "UNKNOWN"),
        str(getattr(error, "message", error)),
    )
