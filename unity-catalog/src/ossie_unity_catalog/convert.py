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

"""Convert Ossie documents to a Unity Catalog bundle and back."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ossie_unity_catalog.catalog import build_catalog, domain_tags
from ossie_unity_catalog.document import OssieDocument, parse_ossie
from ossie_unity_catalog.errors import ConversionError, Result
from ossie_unity_catalog.knowledge import build_knowledge
from ossie_unity_catalog.options import ConvertOptions
from ossie_unity_catalog.reverse import bundle_to_ossie
from ossie_unity_catalog.turtle import export_turtle, import_turtle


def convert_ossie_to_unity_catalog(
    source: str | Path | Mapping[str, Any],
    *,
    options: ConvertOptions | None = None,
    semantic_model: str | Path | Mapping[str, Any] | None = None,
    ontology: str | Path | Mapping[str, Any] | None = None,
    mapping: str | Path | Mapping[str, Any] | None = None,
) -> Result[dict[str, Any]]:
    """Convert an Ossie document into a deterministic Unity Catalog bundle."""
    document = parse_ossie(
        source, semantic_model=semantic_model, ontology=ontology, mapping=mapping
    )
    if document.kind == "bundle":
        raise ConversionError("input is already a Unity Catalog bundle")
    return document_to_bundle(document, options or ConvertOptions())


def document_to_bundle(document: OssieDocument, options: ConvertOptions) -> Result[dict[str, Any]]:
    result: Result[dict[str, Any]] = Result({})
    catalog_payload = None
    if document.semantic_model is not None:
        catalog_payload = build_catalog(document.semantic_model, options, result)
    knowledge = build_knowledge(
        model=document.semantic_model,
        ontology=document.ontology,
        mapping=document.mapping,
        catalog_payload=catalog_payload,
        options=options,
        result=result,
    )
    tags = []
    if catalog_payload is not None:
        tags = domain_tags(
            catalog_payload,
            knowledge["domain"]["create"]["tag_key"],
            str((document.semantic_model or {}).get("name") or ""),
        )
    bundle: dict[str, Any] = {
        "format": "ossie-unity-catalog",
        "format_version": "1",
        "source_kind": document.kind,
        "metastore_id": options.metastore_id,
        "domain": knowledge["domain"],
        "pages": knowledge["pages"],
        "page_links": _dedupe_links(knowledge["page_links"]),
        "source": knowledge["source"],
        "snippets": knowledge["snippets"],
        "tags": tags,
        "warnings": [],
    }
    if catalog_payload is not None:
        bundle["catalog"] = catalog_payload["catalog"]
        bundle["schema"] = catalog_payload["schema"]
        bundle["tables"] = catalog_payload["tables"]
        bundle["metric_views"] = catalog_payload["metric_views"]
    else:
        bundle["tables"] = []
        bundle["metric_views"] = []
    bundle["turtle"] = export_turtle(bundle, options.metastore_id)
    bundle["warnings"] = [str(warning) for warning in result.warnings]
    result.value = bundle
    return result


def convert_unity_catalog_to_ossie(
    source: str | Path | Mapping[str, Any],
) -> Result[dict[str, Any]]:
    """Convert a Unity Catalog bundle or Turtle export back to Ossie."""
    if isinstance(source, Mapping):
        data = dict(source)
        if "pages" in data and ("tables" in data or "domain" in data):
            return bundle_to_ossie(data)
        raise ConversionError("mapping is not a Unity Catalog bundle")
    path = Path(source)
    if path.is_dir():
        bundle_path = path / "bundle.json"
        if not bundle_path.is_file():
            raise ConversionError(f"{path} has no bundle.json")
        from ossie_unity_catalog.document import load_document

        return bundle_to_ossie(load_document(bundle_path))
    text = path.read_text(encoding="utf-8") if path.exists() else str(source)
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("format:"):
        from ossie_unity_catalog.document import load_document

        data = load_document(path if path.exists() else text)
        if "pages" in data:
            return bundle_to_ossie(data)
    knowledge = import_turtle(text)
    bundle = {
        "source_kind": "ontology",
        "domain": knowledge["domain"],
        "pages": knowledge["pages"],
        "page_links": knowledge["page_links"],
        "tables": [],
        "metric_views": [],
    }
    return bundle_to_ossie(bundle)


def convert_ossie_to_turtle(
    source: str | Path | Mapping[str, Any],
    *,
    options: ConvertOptions | None = None,
    semantic_model: str | Path | Mapping[str, Any] | None = None,
    ontology: str | Path | Mapping[str, Any] | None = None,
    mapping: str | Path | Mapping[str, Any] | None = None,
) -> Result[str]:
    converted = convert_ossie_to_unity_catalog(
        source,
        options=options,
        semantic_model=semantic_model,
        ontology=ontology,
        mapping=mapping,
    )
    return Result(converted.value["turtle"], converted.warnings)


def _dedupe_links(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str, str]] = set()
    result = []
    for link in links:
        key = (link["page"], link["category"], link["asset_type"], link["asset_id"])
        if key in seen:
            continue
        seen.add(key)
        result.append(link)
    result.sort(key=lambda item: (item["page"], item["category"], item["asset_id"]))
    return result
