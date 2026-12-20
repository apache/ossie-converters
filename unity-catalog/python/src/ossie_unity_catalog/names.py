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

"""Name, type, and identifier helpers shared by the converter modules."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from typing import Any

from ossie_unity_catalog.errors import ConversionError

# Stable namespace for offline page and table UUIDs.
_UUID_NS = uuid.UUID("6ba7b811-9dad-11d1-80b4-00c04fd430c8")

DOMAIN_ID = re.compile(r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")
UC_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Ossie DataType -> Unity Catalog ColumnTypeName / type_text.
COLUMN_TYPES: dict[str, tuple[str, str]] = {
    "String": ("STRING", "string"),
    "Integer": ("LONG", "bigint"),
    "Decimal": ("DECIMAL", "decimal(38,18)"),
    "Float": ("DOUBLE", "double"),
    "Boolean": ("BOOLEAN", "boolean"),
    "Date": ("DATE", "date"),
    "Time": ("STRING", "string"),
    "DateTime": ("TIMESTAMP_NTZ", "timestamp_ntz"),
    "DateTimeTz": ("TIMESTAMP", "timestamp"),
    "Opaque": ("STRING", "string"),
}

# Ossie DataType -> Unity Ontology PropertyDatatype.
PROPERTY_TYPES: dict[str, str] = {
    "String": "STRING",
    "Integer": "INT",
    "Decimal": "DECIMAL",
    "Float": "FLOAT",
    "Boolean": "BOOLEAN",
    "Date": "DATE",
    "Time": "STRING",
    "DateTime": "DATETIME",
    "DateTimeTz": "DATETIME",
    "Opaque": "STRING",
}

# Built-in Ossie ontology value types -> PropertyDatatype.
BUILTIN_VALUE_TYPES: dict[str, str] = {
    "String": "STRING",
    "Integer": "INT",
    "Decimal": "DECIMAL",
    "Float": "FLOAT",
    "Boolean": "BOOLEAN",
    "Date": "DATE",
    "DateTime": "DATETIME",
}

CARDINALITY_TO_UC = {
    "ManyToOne": "MANY_TO_ONE",
    "OneToMany": "ONE_TO_MANY",
    "OneToOne": "ONE_TO_ONE",
    "ManyToMany": "MANY_TO_MANY",
}

CARDINALITY_FROM_UC = {value: key for key, value in CARDINALITY_TO_UC.items()}

DEFAULT_METASTORE_ID = "00000000-0000-4000-8000-000000000001"


def stable_uuid(*parts: str) -> str:
    """A deterministic UUID derived from the given name parts."""
    return str(uuid.uuid5(_UUID_NS, "/".join(parts)))


def slug_domain_id(name: str) -> str:
    """Turn an Ossie name into a Unity Catalog domain ID."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise ConversionError(f"cannot derive a domain ID from {name!r}")
    if not slug[0].isalpha():
        slug = f"d-{slug}"
    slug = slug[:63].rstrip("-")
    if not DOMAIN_ID.fullmatch(slug):
        raise ConversionError(f"domain ID {slug!r} derived from {name!r} is invalid")
    return slug


def uc_ident(name: str) -> str:
    """Turn an Ossie name into a Unity Catalog catalog, schema, or table name."""
    ident = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_")
    if not ident:
        raise ConversionError(f"cannot derive a Unity Catalog identifier from {name!r}")
    if ident[0].isdigit():
        ident = f"n_{ident}"
    return ident


def split_source(source: str) -> list[str]:
    """Split a dotted source name. A SQL query is returned as a single part."""
    text = source.strip()
    if not text:
        raise ConversionError("dataset source is empty")
    if _looks_like_sql(text):
        return [text]
    parts: list[str] = []
    current: list[str] = []
    quote = ""
    for char in text:
        if quote:
            if char == quote:
                quote = ""
            else:
                current.append(char)
            continue
        if char in {'`', '"'}:
            quote = char
            continue
        if char == ".":
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    parts.append("".join(current).strip())
    return parts


def _looks_like_sql(source: str) -> bool:
    head = source.lstrip().split(None, 1)[0].upper() if source.strip() else ""
    return head in {"SELECT", "WITH", "VALUES"} or " " in source.strip()


def qualify_source(source: str, catalog: str, schema: str) -> tuple[str, str, str, bool]:
    """Return catalog, schema, table, and whether the source is a SQL query."""
    parts = split_source(source)
    if len(parts) == 1 and _looks_like_sql(parts[0]):
        return catalog, schema, "", True
    if len(parts) == 1:
        return catalog, schema, uc_ident(parts[0]), False
    if len(parts) == 2:
        return catalog, uc_ident(parts[0]), uc_ident(parts[1]), False
    if len(parts) == 3:
        return uc_ident(parts[0]), uc_ident(parts[1]), uc_ident(parts[2]), False
    raise ConversionError(f"source {source!r} is not a 1- to 3-part name or a SQL query")


def full_name(catalog: str, schema: str, table: str) -> str:
    return f"{catalog}.{schema}.{table}"


def synonyms_of(owner: Mapping[str, Any] | None) -> list[str]:
    """Collect synonyms from ai_context, trimmed, unique, and sorted."""
    if not owner:
        return []
    context = owner.get("ai_context")
    raw = list(context.get("synonyms") or []) if isinstance(context, Mapping) else []
    seen: set[str] = set()
    result: list[str] = []
    for item in raw:
        text = str(item).strip()
        if not text or text in seen:
            continue
        if len(text) > 200:
            text = text[:200]
        seen.add(text)
        result.append(text)
    return sorted(result)[:50]


SPARK_DIALECTS = ("DATABRICKS", "ANSI_SQL")


def expression_sql(owner: Mapping[str, Any]) -> str | None:
    """Any expression text, used for display in pages and snippets."""
    expression = owner.get("expression")
    if not isinstance(expression, Mapping):
        return None
    sql = expression.get("sql")
    if isinstance(sql, str) and sql.strip():
        return sql.strip()
    for entry in expression.get("nonportable_dialects") or []:
        if isinstance(entry, Mapping):
            text = entry.get("expression")
            if isinstance(text, str) and text.strip():
                return text.strip()
    return None


def spark_expression(owner: Mapping[str, Any]) -> tuple[str, str | None] | None:
    """Portable SQL, or a Spark-runnable dialect. Other dialects are omitted.

    The second value is the dialect name when the expression is not portable SQL.
    """
    expression = owner.get("expression")
    if not isinstance(expression, Mapping):
        return None
    sql = expression.get("sql")
    if isinstance(sql, str) and sql.strip():
        return sql.strip(), None
    for dialect in SPARK_DIALECTS:
        for entry in expression.get("nonportable_dialects") or []:
            if not isinstance(entry, Mapping) or entry.get("dialect") != dialect:
                continue
            text = entry.get("expression")
            if isinstance(text, str) and text.strip():
                return text.strip(), dialect
    return None


def type_json(name: str, type_name: str, type_text: str) -> str:
    """Spark StructField JSON accepted by Unity Catalog column validation."""
    import json

    field = {
        "metadata": {},
        "name": name,
        "nullable": True,
        "type": "long" if type_name == "LONG" else type_text,
    }
    return json.dumps(field, separators=(",", ":"))


def column_type(datatype: str | None) -> tuple[str, str, int | None, int | None]:
    """ColumnTypeName, type_text, precision, and scale for an Ossie datatype."""
    name, text = COLUMN_TYPES.get(datatype or "", ("STRING", "string"))
    if name == "DECIMAL":
        return name, text, 38, 18
    return name, text, None, None


def property_datatype(datatype: str | None) -> str:
    return PROPERTY_TYPES.get(datatype or "", "STRING")


def clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    value = text.strip()
    if not value:
        return None
    return value[:limit]


def page_display_name(name: str) -> str:
    text = name.strip()
    if not text:
        raise ConversionError("page display name is empty")
    return text[:200]
