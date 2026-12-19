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

"""Load and classify Apache Ossie semantic-model, ontology, and mapping documents."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from ossie_unity_catalog.errors import ConversionError

DocumentKind = Literal["semantic_model", "ontology", "mapping", "bundle"]


@dataclass(frozen=True)
class OssieDocument:
    """One Ossie document and the optional companions needed to convert it."""

    kind: DocumentKind
    data: dict[str, Any]
    semantic_model: dict[str, Any] | None = None
    ontology: dict[str, Any] | None = None
    mapping: dict[str, Any] | None = None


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
    if "concepts" in data:
        return "ontology"
    if "concept_mappings" in data:
        return "mapping"
    if "datasets" in data:
        return "semantic_model"
    if "tables" in data and "pages" in data:
        return "bundle"
    raise ConversionError(
        "document is not an Ossie semantic model, ontology, mapping, or Unity Catalog bundle"
    )


def parse_ossie(
    source: str | Path | Mapping[str, Any],
    *,
    semantic_model: str | Path | Mapping[str, Any] | None = None,
    ontology: str | Path | Mapping[str, Any] | None = None,
    mapping: str | Path | Mapping[str, Any] | None = None,
) -> OssieDocument:
    """Classify the primary document and attach optional companions."""
    data = load_document(source)
    kind = classify(data)
    model = load_document(semantic_model) if semantic_model is not None else None
    onto = load_document(ontology) if ontology is not None else None
    mapped = load_document(mapping) if mapping is not None else None

    if kind == "semantic_model":
        _require_semantic_model(data)
        model = data
    elif kind == "ontology":
        _require_ontology(data)
        onto = data
        embedded = data.get("semantic_model")
        if isinstance(embedded, Mapping) and model is None:
            model = dict(embedded)
            _require_semantic_model(model)
    elif kind == "mapping":
        mapped = data
        if model is None or onto is None:
            model, onto = _load_mapping_refs(data, source, model, onto)
    elif kind == "bundle":
        return OssieDocument(kind="bundle", data=data)

    if model is not None:
        _require_semantic_model(model)
    if onto is not None:
        _require_ontology(onto)
    return OssieDocument(
        kind=kind,
        data=data,
        semantic_model=model,
        ontology=onto,
        mapping=mapped,
    )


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


def _require_ontology(data: Mapping[str, Any]) -> None:
    if not data.get("name"):
        raise ConversionError("ontology is missing name")
    concepts = data.get("concepts")
    if not isinstance(concepts, list):
        raise ConversionError("ontology needs a concepts array")


def _load_mapping_refs(
    mapping: Mapping[str, Any],
    source: str | Path | Mapping[str, Any],
    model: dict[str, Any] | None,
    onto: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    base = (
        Path(source).parent
        if isinstance(source, (str, Path)) and Path(str(source)).exists()
        else None
    )
    if model is None:
        model = _load_ref(mapping.get("semantic_model_ref"), base)
    if onto is None:
        onto = _load_ref(mapping.get("ontology_ref"), base)
    if model is None or onto is None:
        raise ConversionError(
            "a mapping document needs --model and --ontology, "
            "or resolvable ontology_ref and semantic_model_ref"
        )
    return model, onto


def _load_ref(ref: Any, base: Path | None) -> dict[str, Any] | None:
    if not isinstance(ref, Mapping):
        return None
    iri = ref.get("iri")
    if not isinstance(iri, str) or not iri:
        return None
    path = Path(iri)
    if not path.is_absolute() and base is not None:
        path = base / path
    if path.is_file():
        return load_document(path)
    return None


def dump_yaml(data: Mapping[str, Any]) -> str:
    from ossie_unity_catalog.yaml_emit import dump_yaml as emit

    return emit(dict(data))


def dump_json(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
