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

"""Load and classify Apache Ossie semantic-model documents."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from ossie_unity_catalog.errors import ConversionError
from ossie_unity_catalog.names import source_text

DocumentKind = Literal["semantic_model", "bundle"]


@dataclass(frozen=True)
class OssieDocument:
    """One Ossie semantic model, or a Unity Catalog bundle."""

    kind: DocumentKind
    data: dict[str, Any]
    semantic_model: dict[str, Any] | None = None


def load_document(source: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    """Read a YAML or JSON document into a mapping."""
    if isinstance(source, Mapping):
        return dict(source)
    path = Path(source)
    text = path.read_text(encoding="utf-8-sig") if path.exists() else str(source)
    try:
        data = json.loads(text) if text.lstrip().startswith("{") else yaml.safe_load(text)
    except (yaml.YAMLError, json.JSONDecodeError) as error:
        raise ConversionError(f"invalid document: {error}") from error
    if not isinstance(data, dict):
        raise ConversionError("the document is not a mapping")
    return data


def classify(data: Mapping[str, Any]) -> DocumentKind:
    if "datasets" in data:
        return "semantic_model"
    if data.get("format") == "ossie-unity-catalog" or (
        "tables" in data and ("catalog" in data or "metric_views" in data)
    ):
        return "bundle"
    if "concepts" in data or "concept_mappings" in data:
        raise ConversionError(
            "ontology and mapping documents need the Unity Catalog /knowledge APIs, "
            "which are not in Unity Catalog OSS v0.8.0"
        )
    raise ConversionError("document is not an Ossie semantic model or Unity Catalog bundle")


def parse_ossie(source: str | Path | Mapping[str, Any]) -> OssieDocument:
    """Classify a semantic model or Unity Catalog bundle."""
    data = load_document(source)
    kind = classify(data)
    if kind == "bundle":
        return OssieDocument(kind="bundle", data=data)
    _require_semantic_model(data)
    return OssieDocument(kind="semantic_model", data=data, semantic_model=data)


def _require_semantic_model(data: Mapping[str, Any]) -> None:
    if not data.get("name"):
        raise ConversionError("semantic model is missing name")
    datasets = data.get("datasets")
    if not isinstance(datasets, list) or not datasets:
        raise ConversionError("semantic model needs a non-empty datasets array")
    for dataset in datasets:
        if not isinstance(dataset, Mapping) or not dataset.get("name"):
            raise ConversionError("each dataset needs a name")
        if not dataset.get("source"):
            raise ConversionError(f"dataset {dataset.get('name')!r} is missing source")
        source_text(dataset.get("source"))


def dump_yaml(data: Mapping[str, Any]) -> str:
    from ossie_unity_catalog.yaml_emit import dump_yaml as emit

    return emit(dict(data))


def dump_json(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
