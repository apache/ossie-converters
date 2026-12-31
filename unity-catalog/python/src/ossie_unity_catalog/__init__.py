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

"""Apache Ossie converter for Unity Catalog Open Source."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ossie_unity_catalog import _ossie_unity_catalog as native
from ossie_unity_catalog.client import UnityCatalogClient, deploy_bundle
from ossie_unity_catalog.errors import (
    ConversionError,
    ConversionWarning,
    Result,
    UnityCatalogApiError,
)
from ossie_unity_catalog.options import ConvertOptions

SOURCE_MODES = ("governed", "bypass-metric-view-governance")
DEFAULT_SOURCE_MODE = "governed"

__all__ = [
    "ConversionError",
    "ConversionWarning",
    "ConvertOptions",
    "DEFAULT_SOURCE_MODE",
    "Result",
    "SOURCE_MODES",
    "UnityCatalogApiError",
    "UnityCatalogClient",
    "convert_ossie_to_unity_catalog",
    "convert_unity_catalog_to_ossie",
    "deploy_bundle",
]


def convert_ossie_to_unity_catalog(
    source: str | Path | Mapping[str, Any],
    *,
    options: ConvertOptions | None = None,
) -> Result[dict[str, Any]]:
    """Convert an Ossie semantic model into a deterministic Unity Catalog bundle."""
    resolved = options or ConvertOptions()
    kind, payload = encode_source(source)
    try:
        raw = native.to_unity_catalog(
            payload,
            catalog=resolved.catalog,
            schema=resolved.schema,
            storage_location=resolved.storage_location,
            include_dataset_tables=resolved.include_dataset_tables,
            source_kind=kind,
        )
    except native.ConversionError as error:
        raise ConversionError(str(error)) from error
    return result_from_json(raw)


def convert_unity_catalog_to_ossie(
    source: str | Path | Mapping[str, Any],
    *,
    source_mode: str = DEFAULT_SOURCE_MODE,
) -> Result[dict[str, Any]]:
    """Convert a Unity Catalog bundle back to Ossie."""
    kind, payload = encode_source(source)
    try:
        raw = native.from_unity_catalog(payload, source_mode=source_mode, source_kind=kind)
    except native.ConversionError as error:
        raise ConversionError(str(error)) from error
    return result_from_json(raw)


def encode_source(source: str | Path | Mapping[str, Any]) -> tuple[str, Any]:
    if isinstance(source, Mapping):
        return "json", json.dumps(source)
    path = Path(source)
    if path.exists():
        return "path", str(path)
    return "text", str(source)


def result_from_json(raw: str) -> Result[dict[str, Any]]:
    payload = json.loads(raw)
    warnings = [
        ConversionWarning(item["code"], item["message"], item.get("path") or "")
        for item in payload.get("warnings") or []
    ]
    return Result(payload["value"], warnings)


def dump_yaml(value: Mapping[str, Any] | list[Any]) -> str:
    """Serialize a mapping with the converter's deterministic YAML emitter."""
    try:
        return native.dump_yaml_json(json.dumps(value))
    except native.ConversionError as error:
        raise ConversionError(str(error)) from error


def write_bundle(bundle: Mapping[str, Any], output: Path) -> None:
    try:
        native.write_bundle_dir(json.dumps(bundle), str(output))
    except native.ConversionError as error:
        raise ConversionError(str(error)) from error


def read_bundle(path: Path) -> dict[str, Any]:
    try:
        return json.loads(native.read_bundle_json(str(path)))
    except native.ConversionError as error:
        raise ConversionError(str(error)) from error


def validate_bundle(bundle: Mapping[str, Any]) -> None:
    try:
        native.validate_bundle_json(json.dumps(bundle))
    except native.ConversionError as error:
        raise ConversionError(str(error)) from error
