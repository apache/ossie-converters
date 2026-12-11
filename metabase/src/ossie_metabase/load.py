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

"""Load a Metabase Representation Format tree or a compact semantic bundle."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._common import (
    BUNDLE_KEY,
    BUNDLE_VERSION,
    ConversionError,
    as_list,
    as_mapping,
    read_yaml_file,
    serdes_model,
)


@dataclass
class SemanticBundle:
    """Normalized semantic entities ready for conversion."""

    name: str | None = None
    database: str | None = None
    tables: list[dict[str, Any]] = field(default_factory=list)
    fields: list[dict[str, Any]] = field(default_factory=list)
    measures: list[dict[str, Any]] = field(default_factory=list)
    metrics: list[dict[str, Any]] = field(default_factory=list)
    models: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    source_path: str | None = None


def load_input(path: str | Path) -> SemanticBundle:
    """Load a directory (Representation Format tree) or a single YAML/JSON file."""
    root = Path(path)
    if not root.exists():
        raise ConversionError(f"input path does not exist: {root}")

    if root.is_dir():
        return _load_directory(root)

    document = read_yaml_file(root)
    if not isinstance(document, dict):
        raise ConversionError(f"{root} must contain a YAML/JSON mapping")

    if BUNDLE_KEY in document or "tables" in document:
        return _load_compact_bundle(document, source_path=str(root))

    bundle = SemanticBundle(source_path=str(root))
    _ingest_entity(bundle, document, origin=str(root))
    return bundle


def _load_directory(root: Path) -> SemanticBundle:
    bundle = SemanticBundle(source_path=str(root), name=root.name)
    yaml_files = sorted(
        p for p in root.rglob("*") if p.suffix.lower() in {".yaml", ".yml"}
    )
    if not yaml_files:
        raise ConversionError(f"no YAML files under {root}")

    for path in yaml_files:
        try:
            document = read_yaml_file(path)
        except Exception as exc:  # noqa: BLE001 — report and continue
            bundle.skipped.append((str(path), f"failed to parse: {exc}"))
            continue
        if not isinstance(document, dict):
            bundle.skipped.append((str(path), "not a mapping"))
            continue
        _ingest_entity(bundle, document, origin=str(path))

    return bundle


def _ingest_entity(
    bundle: SemanticBundle, document: dict[str, Any], *, origin: str
) -> None:
    model = serdes_model(document)
    card_type = document.get("type")

    if model == "Table" or (
        model is None and "db_id" in document and "name" in document and "fields" in document
    ):
        table = dict(document)
        inline_fields = table.pop("fields", None)
        bundle.tables.append(table)
        if isinstance(inline_fields, list):
            db = table.get("db_id")
            schema = table.get("schema")
            tname = table.get("name")
            for field_doc in inline_fields:
                if not isinstance(field_doc, dict):
                    continue
                enriched = dict(field_doc)
                if "table_id" not in enriched and tname is not None:
                    enriched["table_id"] = [db, schema, tname]
                bundle.fields.append(enriched)
        return

    if model == "Field":
        bundle.fields.append(document)
        return

    if model == "Measure":
        bundle.measures.append(document)
        return

    if model == "Card":
        if card_type == "metric":
            bundle.metrics.append(document)
        elif card_type == "model":
            bundle.models.append(document)
        else:
            bundle.skipped.append(
                (origin, f"Card type {card_type!r} is out of scope for v1")
            )
        return

    quiet = {"Database", "Collection", "Setting", "Timeline", "Channel", "Metabot"}
    reported = {
        "Dashboard",
        "Segment",
        "Snippet",
        "Transform",
        "TransformJob",
        "TransformTag",
        "TransformTest",
        "Action",
        "Document",
        "Glossary",
        "DataApp",
        "PythonLibrary",
    }
    if model in quiet or model is None:
        return
    if model in reported:
        bundle.skipped.append((origin, f"{model} is out of scope for v1"))
        return

    bundle.skipped.append((origin, f"unsupported serdes model {model!r}"))


def _load_compact_bundle(
    document: dict[str, Any], *, source_path: str
) -> SemanticBundle:
    """Single-file companion format documented in docs/bundle-format.md."""
    version = document.get(BUNDLE_KEY)
    if version is not None and version != BUNDLE_VERSION:
        raise ConversionError(
            f"unsupported {BUNDLE_KEY} version {version!r}; expected {BUNDLE_VERSION}"
        )

    bundle = SemanticBundle(
        name=document.get("name"),
        database=document.get("database"),
        source_path=source_path,
    )

    for table in as_list(document.get("tables")):
        table_m = as_mapping(table, "tables[]")
        inline = table_m.get("fields")
        table_copy = {k: v for k, v in table_m.items() if k != "fields"}
        if "serdes/meta" not in table_copy:
            table_copy["serdes/meta"] = [{"model": "Table"}]
        if "db_id" not in table_copy and bundle.database:
            table_copy["db_id"] = bundle.database
        bundle.tables.append(table_copy)
        if isinstance(inline, list):
            for field_doc in inline:
                field_m = as_mapping(field_doc, "fields[]")
                enriched = dict(field_m)
                if "table_id" not in enriched:
                    enriched["table_id"] = [
                        table_copy.get("db_id", bundle.database),
                        table_copy.get("schema"),
                        table_copy.get("name"),
                    ]
                if "serdes/meta" not in enriched:
                    enriched["serdes/meta"] = [{"model": "Field"}]
                bundle.fields.append(enriched)

    for measure in as_list(document.get("measures")):
        m = as_mapping(measure, "measures[]")
        if "serdes/meta" not in m:
            m = {**m, "serdes/meta": [{"model": "Measure"}]}
        bundle.measures.append(m)

    for metric in as_list(document.get("metrics")):
        m = as_mapping(metric, "metrics[]")
        if "serdes/meta" not in m:
            m = {**m, "serdes/meta": [{"model": "Card"}]}
        if "type" not in m:
            m = {**m, "type": "metric"}
        bundle.metrics.append(m)

    for model_doc in as_list(document.get("models")):
        m = as_mapping(model_doc, "models[]")
        if "serdes/meta" not in m:
            m = {**m, "serdes/meta": [{"model": "Card"}]}
        if "type" not in m:
            m = {**m, "type": "model"}
        bundle.models.append(m)

    return bundle
