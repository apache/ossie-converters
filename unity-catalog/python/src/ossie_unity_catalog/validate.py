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

"""Validate conversion payloads against Unity Catalog OpenAPI schemas."""

from __future__ import annotations

from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from ossie_unity_catalog.errors import ConversionError

_SPEC_CANDIDATES = (
    # Packaged copy, present in an installed wheel.
    Path(str(resources.files("ossie_unity_catalog").joinpath("vendor", "all.yaml"))),
    # Repository checkout copy, shared with the Rust port and the fixtures.
    Path(__file__).resolve().parents[3] / "fixtures" / "vendor" / "unitycatalog" / "all.yaml",
)


def load_openapi(path: Path | None = None) -> dict[str, Any]:
    spec_path = path or next((item for item in _SPEC_CANDIDATES if item.is_file()), None)
    if spec_path is None:
        raise ConversionError("Unity Catalog OpenAPI spec api/all.yaml was not found")
    data = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConversionError("OpenAPI spec is not a mapping")
    return data


def schema_for(spec: Mapping[str, Any], name: str) -> dict[str, Any]:
    schemas = spec["components"]["schemas"]
    if name not in schemas:
        raise ConversionError(f"OpenAPI schema {name} is missing")
    return _resolve(schemas[name], schemas)


def validate_instance(instance: Any, schema: Mapping[str, Any], path: str) -> None:
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(instance), key=lambda error: list(error.path))
    if errors:
        first = errors[0]
        location = "/".join(str(part) for part in first.path)
        raise ConversionError(f"{path}: {first.message} ({location})")


def validate_bundle(bundle: Mapping[str, Any], spec: Mapping[str, Any] | None = None) -> None:
    """Check the payloads the converter emits against api/all.yaml."""
    openapi = spec or load_openapi()
    if bundle.get("catalog"):
        validate_instance(bundle["catalog"], schema_for(openapi, "CreateCatalog"), "catalog")
    if bundle.get("schema"):
        validate_instance(bundle["schema"], schema_for(openapi, "CreateSchema"), "schema")
    for table in bundle.get("tables") or []:
        validate_instance(table, schema_for(openapi, "CreateTable"), f"tables[{table.get('name')}]")
    if bundle.get("domain"):
        validate_instance(bundle["domain"]["create"], schema_for(openapi, "CreateDomain"), "domain")
    page_schema = schema_for(openapi, "Page")
    for page in bundle.get("pages") or []:
        payload = {key: value for key, value in page.items() if value not in (None, [], "")}
        validate_instance(payload, page_schema, f"pages[{page.get('display_name')}]")
        _check_page_rules(page)
    link_schema = schema_for(openapi, "PageAssetLink")
    for link in bundle.get("page_links") or []:
        payload = {
            "asset_type": link["asset_type"],
            "asset_scope_id": bundle.get("metastore_id") or "metastore",
            "asset_id": link["asset_id"],
        }
        validate_instance(payload, link_schema, f"page_links[{link.get('page')}]")
    snippet_schema = schema_for(openapi, "SnippetContent")
    for item in bundle.get("snippets") or []:
        validate_instance(item["snippet"], snippet_schema, f"snippets[{item.get('external_id')}]")
    if bundle.get("source"):
        validate_instance(bundle["source"], schema_for(openapi, "KnowledgeSource"), "source")
    tag_schema = schema_for(openapi, "CreateTag")
    for tag in bundle.get("tags") or []:
        validate_instance(
            {"tag_value": tag.get("tag_value")}, tag_schema, f"tags[{tag.get('full_name')}]"
        )


def _check_page_rules(page: Mapping[str, Any]) -> None:
    page_type = page.get("page_type") or "DEFAULT"
    if page_type == "CLASS" and not (page.get("description") or "").strip():
        raise ConversionError(f"CLASS page {page.get('display_name')!r} needs a description")
    if page_type == "PROPERTY" and (not page.get("datatype") or not page.get("applies_to")):
        raise ConversionError(
            f"PROPERTY page {page.get('display_name')!r} needs datatype and applies_to"
        )
    if page_type == "RELATIONSHIP" and (not page.get("origin") or not page.get("destination")):
        raise ConversionError(
            f"RELATIONSHIP page {page.get('display_name')!r} needs origin and destination"
        )


def _resolve(node: Any, schemas: Mapping[str, Any]) -> Any:
    if isinstance(node, list):
        return [_resolve(item, schemas) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        ref = node["$ref"]
        prefix = "#/components/schemas/"
        if not ref.startswith(prefix):
            raise ConversionError(f"unsupported OpenAPI ref {ref}")
        resolved = _resolve(schemas[ref[len(prefix) :]], schemas)
        extra = {key: _resolve(value, schemas) for key, value in node.items() if key != "$ref"}
        if extra:
            merged = dict(resolved)
            merged.update(extra)
            return merged
        return resolved
    resolved = {key: _resolve(value, schemas) for key, value in node.items()}
    if "allOf" in resolved:
        merged: dict[str, Any] = {}
        for part in resolved["allOf"]:
            if isinstance(part, dict):
                merged.update(part)
        rest = {key: value for key, value in resolved.items() if key != "allOf"}
        merged.update(rest)
        return merged
    return resolved


def vocabulary_terms(path: Path) -> set[str]:
    """Local names declared in knowledge-vocabulary.ttl."""
    terms: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("uc:"):
            terms.add(stripped.split()[0][3:])
    return terms
