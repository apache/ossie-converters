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

"""Shared helpers for the Metabase converter."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

OSSIE_VERSION = "0.3.0.dev0"
VENDOR = "METABASE"

# Compact single-file companion format (not Representation Format).
BUNDLE_KEY = "ossie_metabase_bundle"
BUNDLE_VERSION = 1


class ConversionError(ValueError):
    """Input is not a Metabase semantic bundle this converter can read."""


def load_yaml_text(text: str) -> Any:
    return yaml.safe_load(text)


def dump_yaml(document: Any) -> str:
    """Dump YAML; quote ``lib/*`` keys to match Representation Format examples."""
    text = yaml.safe_dump(
        document,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    return re.sub(r'(?m)^(\s*(?:- )?)(lib/[\w./-]+):', r'\1"\2":', text)


def read_yaml_file(path: Path) -> Any:
    return load_yaml_text(path.read_text(encoding="utf-8"))


def as_mapping(value: Any, label: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConversionError(f"{label} must be a mapping")
    return value


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def slug_dataset_name(table_name: str, schema: str | None = None) -> str:
    """Ossie dataset names are identifiers; keep them simple and stable."""
    base = table_name.strip()
    if schema and str(schema).lower() not in {"", "null", "none", "public"}:
        return f"{schema}_{base}".replace(" ", "_").lower()
    return base.replace(" ", "_").lower()


def table_ref_parts(table_id: Any) -> tuple[str | None, str | None, str | None]:
    """Parse Metabase table_id [database, schema, table] (schema may be null)."""
    if isinstance(table_id, list) and len(table_id) >= 3:
        db, schema, table = table_id[0], table_id[1], table_id[2]
        schema_s = None if schema in (None, "null") else str(schema)
        return (
            None if db is None else str(db),
            schema_s,
            None if table is None else str(table),
        )
    if isinstance(table_id, str):
        return None, None, table_id
    return None, None, None


def field_ref_parts(
    field_id: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Parse Metabase field_id [database, schema, table, field]."""
    if isinstance(field_id, list) and len(field_id) >= 4:
        db, schema, table, field = field_id[0], field_id[1], field_id[2], field_id[3]
        schema_s = None if schema in (None, "null") else str(schema)
        return (
            None if db is None else str(db),
            schema_s,
            None if table is None else str(table),
            None if field is None else str(field),
        )
    return None, None, None, None


def source_for(db: str | None, schema: str | None, table: str) -> str:
    parts = [p for p in (db, schema, table) if p]
    return ".".join(parts)


def serdes_model(document: dict[str, Any]) -> str | None:
    meta = document.get("serdes/meta")
    if isinstance(meta, list) and meta:
        first = meta[0]
        if isinstance(first, dict):
            model = first.get("model")
            return str(model) if model else None
    return None


def metabase_extension(data: dict[str, Any]) -> dict[str, Any]:
    return {"vendor_name": VENDOR, "data": data}


def expression_block(sql: str) -> dict[str, Any]:
    return {"sql": sql}


def portable_sql(expression: Any) -> str | None:
    """Prefer top-level ``sql``, then ``OSSIE_SQL_2026``, then ``ANSI_SQL``."""
    if not isinstance(expression, dict):
        return None
    primary = expression.get("sql")
    if isinstance(primary, str) and primary.strip():
        return primary.strip()

    by_dialect: dict[str, str] = {}
    for entry in as_list(expression.get("nonportable_dialects")):
        if not isinstance(entry, dict):
            continue
        text = entry.get("expression")
        dialect = entry.get("dialect")
        if not isinstance(text, str) or not text.strip():
            continue
        if not isinstance(dialect, str) or not dialect.strip():
            continue
        by_dialect[dialect.strip().upper()] = text.strip()

    for dialect in ("OSSIE_SQL_2026", "ANSI_SQL"):
        if dialect in by_dialect:
            return by_dialect[dialect]
    return None


def qualify_aggregate_sql(sql: str, dataset: str) -> str:
    """Qualify bare field refs for a model-scoped metric (``dataset.field``)."""
    text = sql.strip()
    if re.match(r"(?is)^COUNT\s*\(\s*\*\s*\)$", text):
        return text

    match = re.match(
        r"(?is)^(COUNT\s*\(\s*DISTINCT\s+|SUM\s*\(\s*|AVG\s*\(\s*|MIN\s*\(\s*|"
        r"MAX\s*\(\s*|STDDEV\s*\(\s*|VARIANCE\s*\(\s*|COUNT\s*\(\s*)"
        r"([A-Za-z_][\w]*)\s*\)$",
        text,
    )
    if not match:
        return text
    field = match.group(2)
    if "." in field:
        return text
    return f"{match.group(1)}{dataset}.{field})"
