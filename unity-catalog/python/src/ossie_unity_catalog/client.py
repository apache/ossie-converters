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

"""REST and MCP client for a Unity Catalog OSS server.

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
MCP_PATH = "/api/2.1/unity-catalog/mcp/ontology"

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


class UnityCatalogClient:
    """Call Unity Catalog REST APIs and the ontology MCP endpoint."""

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
        accept: str = "application/json",
    ) -> Any:
        query = f"?{urlencode(params)}" if params else ""
        url = f"{self.uri}{BASE_PATH}{path}{query}"
        headers = {"Accept": accept}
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
        if accept == "text/turtle":
            return raw.decode("utf-8")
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

    def set_tag(
        self, securable: str, full_name: str, tag_key: str, tag_value: str | None = None
    ) -> Any:
        paths = {
            "catalog": "catalogs",
            "schema": "schemas",
            "table": "tables",
            "function": "functions",
        }
        body = {} if tag_value is None else {"tag_value": tag_value}
        return self.request(
            "PUT",
            f"/{paths[securable]}/{_segment(full_name)}/tags/{_segment(tag_key)}",
            body=body,
        )

    def create_domain(self, domain_id: str, payload: Mapping[str, Any]) -> Any:
        return self.request("POST", "/domains", params={"domain_id": domain_id}, body=payload)

    def create_page(self, payload: Mapping[str, Any]) -> Any:
        body = {key: value for key, value in payload.items() if key != "name"}
        return self.request("POST", "/knowledge/pages", body=body)

    def create_page_asset_link(
        self, page_id: str, category: str, payload: Mapping[str, Any]
    ) -> Any:
        return self.request(
            "POST",
            "/knowledge/pages/"
            f"{_segment(page_id)}/asset-link-categories/{_segment(category)}/asset-links",
            body=payload,
        )

    def update_page(self, page_id: str, fields: Mapping[str, Any]) -> Any:
        return self.request(
            "PATCH",
            f"/knowledge/pages/{_segment(page_id)}",
            params={"update_mask": ",".join(fields)},
            body=fields,
        )

    def create_source(self, payload: Mapping[str, Any]) -> Any:
        return self.request("POST", "/knowledge/sources", body=payload)

    def start_run(self, source_id: str) -> Any:
        return self.request("POST", f"/knowledge/sources/{_segment(source_id)}/runs")

    def merge(self, source_id: str, run_id: str, items: list[Mapping[str, Any]]) -> Any:
        return self.request(
            "POST",
            f"/knowledge/sources/{_segment(source_id)}/merge",
            body={"run_id": run_id, "items": items},
        )

    def finish_run(self, source_id: str, run_id: str) -> Any:
        return self.request(
            "POST",
            f"/knowledge/sources/{_segment(source_id)}/runs/{_segment(run_id)}/finish",
        )

    def export_turtle(self, filter: str | None = None) -> str:
        """Export Turtle, following uc:nextPageToken until the export is complete."""
        pages: list[str] = []
        token: str | None = None
        seen: set[str] = set()
        while True:
            params = {"format": "TURTLE"}
            if filter:
                params["filter"] = filter
            if token:
                params["page_token"] = token
            page = self.request("GET", "/knowledge/export", params=params, accept="text/turtle")
            pages.append(page)
            token = _next_page_token(page)
            if not token:
                break
            if token in seen:
                raise UnityCatalogApiError(0, "PAGINATION", "export repeated a next page token")
            seen.add(token)
        if len(pages) == 1:
            return pages[0]
        return _merge_turtle_pages(pages)

    def list_pages(self, filter: str | None = None) -> Any:
        params = {"page_size": 100}
        if filter:
            params["filter"] = filter
        return self.request("GET", "/knowledge/pages", params=params)

    def mcp(self, method: str, params: Mapping[str, Any] | None = None, rpc_id: int = 1) -> Any:
        """Send one JSON-RPC call to the ontology MCP endpoint."""
        url = f"{self.uri}{MCP_PATH}"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        envelope = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": method,
            "params": dict(params or {}),
        }
        status, _, raw = self._transport("POST", url, headers, json.dumps(envelope).encode("utf-8"))
        if status >= 400:
            raise _api_error(status, raw)
        return json.loads(raw.decode("utf-8"))


def deploy_bundle(
    client: UnityCatalogClient,
    bundle: Mapping[str, Any],
    *,
    publish: bool = False,
) -> dict[str, Any]:
    """Create catalog objects, domain, pages, links, and snippets from a bundle."""
    created: dict[str, Any] = {"pages": {}}
    metastore_id = client.metastore_id()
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
    for tag in bundle.get("tags") or []:
        client.set_tag(
            tag["securable_type"], tag["full_name"], tag["tag_key"], tag.get("tag_value")
        )
    domain = bundle["domain"]
    created["domain"] = client.create_domain(domain["domain_id"], domain["create"])

    pages = list(bundle.get("pages") or [])
    order = {"CLASS": 0, "DEFAULT": 1, "PROPERTY": 2, "RELATIONSHIP": 3}
    pages.sort(
        key=lambda page: (order.get(page.get("page_type") or "DEFAULT", 9), page["display_name"])
    )
    id_map: dict[str, str] = {}

    def create(page: Mapping[str, Any]) -> None:
        payload = dict(page)
        for field in ("applies_to", "origin", "destination"):
            if payload.get(field) in id_map:
                payload[field] = id_map[payload[field]]
        response = client.create_page(payload)
        server_name = response.get("name") or page["name"]
        id_map[page["name"]] = server_name
        created["pages"][page["name"]] = response
        if publish and page.get("state") != "PUBLISHED":
            page_id = server_name.split("/", 1)[-1]
            client.update_page(page_id, {"state": "PUBLISHED"})

    def link_page(link: Mapping[str, Any]) -> None:
        page_name = id_map.get(link["page"], link["page"])
        page_id = page_name.split("/", 1)[-1]
        asset_id = link["asset_id"]
        if link["asset_type"] == "ASSET_TYPE_ACCOUNT_PAGE":
            asset_id = id_map.get(asset_id, asset_id)
        client.create_page_asset_link(
            page_id,
            link["category"],
            {
                "asset_type": link["asset_type"],
                "asset_scope_id": metastore_id,
                "asset_id": asset_id,
            },
        )

    # A PROPERTY page's data_mapping must be one of the DATA_MAPPING links of its
    # class, so CLASS pages and their table mappings are created first.
    class_pages = {page["name"] for page in pages if page.get("page_type") == "CLASS"}
    links = list(bundle.get("page_links") or [])
    early_links = [
        link
        for link in links
        if link.get("category") == "DATA_MAPPING" and link.get("page") in class_pages
    ]
    later_links = [link for link in links if not any(link is early for early in early_links)]

    for page in pages:
        if page.get("page_type") == "CLASS":
            create(page)
    for link in early_links:
        link_page(link)
    for page in pages:
        if page.get("page_type") != "CLASS":
            create(page)
    for link in later_links:
        link_page(link)

    source = client.create_source(bundle["source"])
    source_id = str(source["name"]).split("/", 1)[-1]
    limit = _merge_limit(source)
    run = client.start_run(source_id)
    run_id = str(run["run_id"])
    items = list(bundle.get("snippets") or [])
    _merge_snippets(client, source_id, run_id, items, limit)
    created["source"] = source
    created["run"] = client.finish_run(source_id, run_id)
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


def pull_knowledge(client: UnityCatalogClient, domain_id: str | None = None) -> dict[str, Any]:
    """Pull the Turtle export, optionally filtered to one domain."""
    filter_expr = f'domain = "domains/{domain_id}"' if domain_id else None
    turtle = client.export_turtle(filter_expr)
    from ossie_unity_catalog.turtle import import_turtle

    knowledge = import_turtle(turtle)
    knowledge["turtle"] = turtle
    return knowledge


MAX_MERGE_ITEMS = 1000
MERGE_OK_OUTCOMES = {"CREATED", "REPLACED", "UNCHANGED", "STALE"}
MAX_MERGE_ATTEMPTS = 5


def _merge_limit(source: Any) -> int:
    limit = source.get("max_merge_items") if isinstance(source, Mapping) else None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return MAX_MERGE_ITEMS
    return min(limit, MAX_MERGE_ITEMS)


def _merge_snippets(
    client: UnityCatalogClient,
    source_id: str,
    run_id: str,
    items: list[Mapping[str, Any]],
    limit: int,
) -> None:
    """Merge snippets in batches within max_merge_items and check item outcomes."""
    pending = list(items)
    attempts = 0
    while pending:
        attempts += 1
        retry: list[Mapping[str, Any]] = []
        for start in range(0, len(pending), limit):
            batch = pending[start : start + limit]
            response = client.merge(source_id, run_id, batch)
            retry.extend(_failed_items(batch, response))
        if not retry:
            return
        if attempts >= MAX_MERGE_ATTEMPTS:
            raise UnityCatalogApiError(
                0,
                "MERGE_INCOMPLETE",
                f"{len(retry)} snippet(s) were not merged after {attempts} attempts",
            )
        pending = retry


def _failed_items(batch: list[Mapping[str, Any]], response: Any) -> list[Mapping[str, Any]]:
    if not isinstance(response, Mapping) or not isinstance(response.get("results"), list):
        # Servers that do not report per-item results are trusted on HTTP success.
        return []
    results = response["results"]
    if len(results) != len(batch):
        raise UnityCatalogApiError(
            0,
            "MERGE_INCOMPLETE",
            f"merge returned {len(results)} result(s) for {len(batch)} snippet(s)",
        )
    retry: list[Mapping[str, Any]] = []
    failures: list[str] = []
    for item, result in zip(batch, results, strict=True):
        outcome = result.get("outcome") if isinstance(result, Mapping) else None
        if outcome is None or outcome in MERGE_OK_OUTCOMES:
            continue
        if outcome == "NOT_ATTEMPTED":
            retry.append(item)
            continue
        failures.append(
            f"{item.get('external_id')}: {outcome} {result.get('error_code') or ''} "
            f"{result.get('message') or ''}".strip()
        )
    if failures:
        raise UnityCatalogApiError(0, "MERGE_FAILED", "; ".join(failures))
    return retry


def _next_page_token(turtle: str) -> str | None:
    from rdflib import Graph, URIRef

    graph = Graph()
    graph.parse(data=turtle, format="turtle")
    predicate = URIRef("https://unitycatalog.io/ns/knowledge#nextPageToken")
    for _, obj in graph.subject_objects(predicate):
        return str(obj)
    return None


def _merge_turtle_pages(pages: list[str]) -> str:
    """Combine export pages, renaming blank nodes so pages do not share them."""
    from rdflib import BNode, Graph

    prefixes: dict[str, Any] = {}
    triples: list[tuple[Any, Any, Any]] = []
    for index, page in enumerate(pages):
        graph = Graph()
        graph.parse(data=page, format="turtle")
        for prefix, namespace in graph.namespaces():
            prefixes.setdefault(prefix, namespace)

        def rename(term: Any, index: int = index) -> Any:
            return BNode(f"p{index}_{term}") if isinstance(term, BNode) else term

        for subject, predicate, obj in graph:
            triples.append((rename(subject), predicate, rename(obj)))
    merged = Graph()
    for prefix, namespace in prefixes.items():
        merged.bind(prefix, namespace)
    for triple in sorted(set(triples), key=lambda item: tuple(term.n3() for term in item)):
        merged.add(triple)
    return merged.serialize(format="turtle")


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
