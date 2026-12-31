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

from ossie_unity_catalog.catalog import build_catalog
from ossie_unity_catalog.document import OssieDocument, parse_ossie
from ossie_unity_catalog.errors import ConversionError, Result
from ossie_unity_catalog.options import ConvertOptions
from ossie_unity_catalog.reverse import DEFAULT_SOURCE_MODE, bundle_to_ossie


def convert_ossie_to_unity_catalog(
    source: str | Path | Mapping[str, Any],
    *,
    options: ConvertOptions | None = None,
) -> Result[dict[str, Any]]:
    """Convert an Ossie semantic model into a deterministic Unity Catalog bundle."""
    document = parse_ossie(source)
    if document.kind == "bundle":
        raise ConversionError("input is already a Unity Catalog bundle")
    return document_to_bundle(document, options or ConvertOptions())


def document_to_bundle(document: OssieDocument, options: ConvertOptions) -> Result[dict[str, Any]]:
    result: Result[dict[str, Any]] = Result({})
    if document.semantic_model is None:
        raise ConversionError("Unity Catalog conversion needs an Ossie semantic model")
    catalog_payload = build_catalog(document.semantic_model, options, result)
    bundle: dict[str, Any] = {
        "format": "ossie-unity-catalog",
        "format_version": "1",
        "source_kind": document.kind,
        "catalog": catalog_payload["catalog"],
        "schema": catalog_payload["schema"],
        "tables": catalog_payload["tables"],
        "metric_views": catalog_payload["metric_views"],
        "warnings": [],
    }
    bundle["warnings"] = [str(warning) for warning in result.warnings]
    result.value = bundle
    return result


def convert_unity_catalog_to_ossie(
    source: str | Path | Mapping[str, Any],
    *,
    source_mode: str = DEFAULT_SOURCE_MODE,
) -> Result[dict[str, Any]]:
    """Convert a Unity Catalog bundle back to Ossie."""
    if isinstance(source, Mapping):
        data = dict(source)
        if _is_bundle(data):
            return bundle_to_ossie(data, source_mode=source_mode)
        raise ConversionError("mapping is not a Unity Catalog bundle")
    path = Path(source)
    if path.is_dir():
        bundle_path = path / "bundle.json"
        if not bundle_path.is_file():
            raise ConversionError(f"{path} has no bundle.json")
        from ossie_unity_catalog.document import load_document

        return bundle_to_ossie(load_document(bundle_path), source_mode=source_mode)
    from ossie_unity_catalog.document import load_document

    data = load_document(path if path.exists() else str(source))
    if _is_bundle(data):
        return bundle_to_ossie(data, source_mode=source_mode)
    raise ConversionError("input is not a Unity Catalog bundle")


def _is_bundle(data: Mapping[str, Any]) -> bool:
    return data.get("format") == "ossie-unity-catalog" or (
        "tables" in data and ("catalog" in data or "metric_views" in data)
    )
