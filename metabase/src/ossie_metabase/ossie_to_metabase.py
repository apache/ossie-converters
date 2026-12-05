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

"""Apache Ossie → Metabase Representation Format–shaped YAML files."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from ._common import (
    BUNDLE_KEY,
    BUNDLE_VERSION,
    VENDOR,
    ConversionError,
    as_list,
    as_mapping,
    clean_text,
    dump_yaml,
    load_yaml_text,
)
from .issues import IssueLog, IssueType

_AGG_RE = re.compile(
    r"^\s*(COUNT)\s*\(\s*\*\s*\)\s*$"
    r"|^\s*COUNT\s*\(\s*DISTINCT\s+([A-Za-z_][\w]*)\s*\)\s*$"
    r"|^\s*(SUM|AVG|MIN|MAX|STDDEV|VARIANCE)\s*\(\s*([A-Za-z_][\w]*)\s*\)\s*$",
    re.IGNORECASE,
)

# Representation Format creator_id is a User FK (email).
DEFAULT_CREATOR_ID = "ossie-metabase@example.com"


def ossie_to_metabase(
    ossie_yaml: str,
    *,
    database: str | None = None,
    as_bundle: bool = False,
) -> tuple[dict[str, str], IssueLog]:
    """Convert Ossie YAML to a mapping of relative path → YAML text.

    When ``as_bundle`` is true, returns a single ``bundle.yaml`` compact file
    instead of a Representation Format directory tree.
    """
    document = load_yaml_text(ossie_yaml)
    if not isinstance(document, dict):
        raise ConversionError("Ossie document must be a mapping")

    issues = IssueLog()
    db_name = database or _infer_database(document) or "Database"
    datasets = as_list(document.get("datasets"))
    if not datasets:
        raise ConversionError("Ossie document has no datasets")

    if as_bundle:
        bundle = _to_compact_bundle(document, db_name, issues)
        return {"bundle.yaml": dump_yaml(bundle)}, issues

    files: dict[str, str] = {}
    for dataset in datasets:
        ds = as_mapping(dataset, "datasets[]")
        table_files = _dataset_to_files(ds, db_name, issues)
        files.update(table_files)

    for metric in as_list(document.get("metrics")):
        m = as_mapping(metric, "metrics[]")
        path, content = _root_metric_to_card(m, db_name, issues)
        if path:
            files[path] = content

    if not files:
        raise ConversionError("nothing to export")
    return files, issues


def write_metabase_tree(
    files: dict[str, str], output_dir: str | Path
) -> None:
    """Write path→content mapping under ``output_dir``."""
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _infer_database(document: dict[str, Any]) -> str | None:
    for ext in as_list(document.get("nonportable_extensions")):
        if isinstance(ext, dict) and ext.get("vendor_name") == VENDOR:
            data = ext.get("data") or {}
            if data.get("database"):
                return str(data["database"])
    for dataset in as_list(document.get("datasets")):
        if not isinstance(dataset, dict):
            continue
        source = dataset.get("source")
        if isinstance(source, str) and "." in source:
            return source.split(".", 1)[0]
        for ext in as_list(dataset.get("nonportable_extensions")):
            if isinstance(ext, dict) and ext.get("vendor_name") == VENDOR:
                data = ext.get("data") or {}
                if data.get("database"):
                    return str(data["database"])
    return None


def _dataset_to_files(
    dataset: dict[str, Any],
    db_name: str,
    issues: IssueLog,
) -> dict[str, str]:
    name = dataset.get("name")
    if not name:
        issues.add(IssueType.ENTITY_SKIPPED, "<dataset>", "dataset missing name")
        return {}

    schema, table = _schema_table_from_dataset(dataset, str(name))
    if schema:
        base = (
            f"databases/{_slug(db_name)}/schemas/{_slug(schema)}/tables/{_slug(table)}"
        )
    else:
        base = f"databases/{_slug(db_name)}/tables/{_slug(table)}"

    table_doc: dict[str, Any] = {
        "name": table,
        "db_id": db_name,
        "serdes/meta": [{"model": "Table"}],
    }
    if schema is not None:
        table_doc["schema"] = schema
    description = clean_text(dataset.get("description"))
    if description:
        table_doc["description"] = description

    files = {f"{base}/{_slug(table)}.yaml": dump_yaml(table_doc)}

    pk = set(as_list(dataset.get("primary_key")))
    for field in as_list(dataset.get("fields")):
        f = as_mapping(field, "fields[]")
        fname = f.get("name")
        if not fname:
            continue
        field_doc = _field_to_metabase(f, db_name, schema, table, pk)
        files[f"{base}/fields/{_slug(str(fname))}.yaml"] = dump_yaml(field_doc)

    for metric in as_list(dataset.get("metrics")):
        m = as_mapping(metric, "metrics[]")
        measure = _metric_to_measure(m, db_name, schema, table, issues)
        if measure is None:
            continue
        mname = measure["name"]
        files[f"{base}/measures/{_slug(mname)}.yaml"] = dump_yaml(measure)

    return files


def _schema_table_from_dataset(
    dataset: dict[str, Any], fallback_name: str
) -> tuple[str | None, str]:
    for ext in as_list(dataset.get("nonportable_extensions")):
        if isinstance(ext, dict) and ext.get("vendor_name") == VENDOR:
            data = ext.get("data") or {}
            schema = data.get("schema")
            source = dataset.get("source")
            if isinstance(source, str) and source:
                parts = source.split(".")
                table = parts[-1]
                if len(parts) >= 3:
                    schema = parts[-2]
                elif data.get("schema") is not None:
                    schema = data.get("schema")
                return (None if schema in (None, "null") else str(schema), table)
            if data.get("schema") is not None:
                return (
                    None if data["schema"] in (None, "null") else str(data["schema"]),
                    fallback_name,
                )
    source = dataset.get("source")
    if isinstance(source, str) and source:
        parts = source.split(".")
        if len(parts) >= 3:
            return parts[-2], parts[-1]
        return None, parts[-1]
    return None, fallback_name


def _field_to_metabase(
    field: dict[str, Any],
    db_name: str,
    schema: str | None,
    table: str,
    primary_keys: set[Any],
) -> dict[str, Any]:
    name = str(field["name"])
    base_type, database_type, semantic_type = _types_from_field(field, primary_keys)
    doc: dict[str, Any] = {
        "name": name,
        "base_type": base_type,
        "database_type": database_type,
        "table_id": [db_name, schema, table],
        "serdes/meta": [{"model": "Field"}],
    }
    description = clean_text(field.get("description"))
    if description:
        doc["description"] = description
    if semantic_type:
        doc["semantic_type"] = semantic_type

    for ext in as_list(field.get("nonportable_extensions")):
        if isinstance(ext, dict) and ext.get("vendor_name") == VENDOR:
            data = ext.get("data") or {}
            for key in (
                "base_type",
                "effective_type",
                "database_type",
                "semantic_type",
                "fk_target_field_id",
                "display_name",
            ):
                if data.get(key) is not None:
                    doc[key] = data[key]
    return doc


def _types_from_field(
    field: dict[str, Any], primary_keys: set[Any]
) -> tuple[str, str, str | None]:
    for ext in as_list(field.get("nonportable_extensions")):
        if isinstance(ext, dict) and ext.get("vendor_name") == VENDOR:
            data = ext.get("data") or {}
            base = data.get("base_type") or "type/Text"
            dbtype = data.get("database_type") or "VARCHAR"
            semantic = data.get("semantic_type")
            return str(base), str(dbtype), None if semantic is None else str(semantic)

    datatype = field.get("datatype")
    mapping = {
        "Integer": ("type/Integer", "INTEGER"),
        "Float": ("type/Float", "DOUBLE PRECISION"),
        "Decimal": ("type/Decimal", "DECIMAL"),
        "String": ("type/Text", "VARCHAR"),
        "Boolean": ("type/Boolean", "BOOLEAN"),
        "Date": ("type/Date", "DATE"),
        "DateTime": ("type/DateTime", "TIMESTAMP"),
        "DateTimeTz": ("type/DateTimeWithTZ", "TIMESTAMPTZ"),
        "Time": ("type/Time", "TIME"),
    }
    base, dbtype = mapping.get(str(datatype), ("type/Text", "VARCHAR"))
    semantic = None
    if field.get("name") in primary_keys:
        semantic = "type/PK"
    dim = field.get("dimension") or {}
    if isinstance(dim, dict) and dim.get("is_time") and semantic is None:
        if base in {"type/DateTime", "type/DateTimeWithTZ"}:
            semantic = "type/CreationTimestamp"
    return base, dbtype, semantic


def _metric_to_measure(
    metric: dict[str, Any],
    db_name: str,
    schema: str | None,
    table: str,
    issues: IssueLog,
) -> dict[str, Any] | None:
    name = metric.get("name")
    if not name:
        return None
    sql = _first_sql(metric)
    if not sql:
        issues.add(
            IssueType.METRIC_NOT_CONVERTIBLE,
            str(name),
            "no SQL expression to export as a Measure",
        )
        return None
    aggregation = _sql_to_aggregation(sql, db_name, schema, table)
    if aggregation is None:
        issues.add(
            IssueType.METRIC_NOT_CONVERTIBLE,
            str(name),
            f"SQL not a simple aggregate exportable to Measure: {sql!r}",
        )
        return None

    display = str(name).replace("_", " ").title()
    entity_id = _synthetic_entity_id(str(name))
    creator_id = DEFAULT_CREATOR_ID
    for ext in as_list(metric.get("nonportable_extensions")):
        if isinstance(ext, dict) and ext.get("vendor_name") == VENDOR:
            data = ext.get("data") or {}
            if data.get("entity_id"):
                entity_id = data["entity_id"]
            if data.get("creator_id"):
                creator_id = str(data["creator_id"])

    doc: dict[str, Any] = {
        "name": display,
        "entity_id": entity_id,
        "creator_id": creator_id,
        "table_id": [db_name, schema, table],
        "definition": {
            "lib/type": "mbql/query",
            "database": db_name,
            "stages": [
                {
                    "lib/type": "mbql.stage/mbql",
                    "source-table": [db_name, schema, table],
                    "aggregation": [aggregation],
                }
            ],
        },
        "serdes/meta": [{"model": "Measure"}],
    }
    description = clean_text(metric.get("description"))
    if description:
        doc["description"] = description
    return doc


def _root_metric_to_card(
    metric: dict[str, Any],
    db_name: str,
    issues: IssueLog,
) -> tuple[str | None, str]:
    name = metric.get("name")
    if not name:
        return None, ""
    sql = _first_sql(metric)
    if not sql:
        issues.add(
            IssueType.METRIC_NOT_CONVERTIBLE,
            str(name),
            "root metric has no SQL expression",
        )
        return None, ""

    entity_id = _synthetic_entity_id(str(name))
    creator_id = DEFAULT_CREATOR_ID
    table_id = None
    collection_id = None
    for ext in as_list(metric.get("nonportable_extensions")):
        if isinstance(ext, dict) and ext.get("vendor_name") == VENDOR:
            data = ext.get("data") or {}
            if data.get("entity_id"):
                entity_id = data["entity_id"]
            if data.get("creator_id"):
                creator_id = str(data["creator_id"])
            if data.get("database_id"):
                db_name = str(data["database_id"])
            if data.get("table_id"):
                table_id = data["table_id"]
            if data.get("collection_id"):
                collection_id = data["collection_id"]

    display = str(name).replace("_", " ").title()
    dataset_query = _dataset_query_for_sql(sql, db_name, table_id, issues, str(name))
    if dataset_query is None:
        return None, ""

    card: dict[str, Any] = {
        "name": display,
        "entity_id": entity_id,
        "creator_id": creator_id,
        "display": "scalar",
        "type": "metric",
        "database_id": db_name,
        "dataset_query": dataset_query,
        "visualization_settings": {},
        "serdes/meta": [{"model": "Card"}],
    }
    if collection_id:
        card["collection_id"] = collection_id
    description = clean_text(metric.get("description"))
    if description:
        card["description"] = description
    path = f"collections/main/queries/{_slug(str(name))}.yaml"
    return path, dump_yaml(card)


def _dataset_query_for_sql(
    sql: str,
    db_name: str,
    table_id: Any,
    issues: IssueLog,
    metric_name: str,
) -> dict[str, Any] | None:
    """Build a dataset_query: simple aggregates → pMBQL; SELECT/WITH → native."""
    schema = None
    table = None
    if isinstance(table_id, list) and len(table_id) >= 3:
        schema = None if table_id[1] in (None, "null") else str(table_id[1])
        table = str(table_id[2])
        if table_id[0] is not None:
            db_name = str(table_id[0])

    aggregation = None
    if table is not None:
        aggregation = _sql_to_aggregation(sql, db_name, schema, table)

    if aggregation is not None and table is not None:
        return {
            "lib/type": "mbql/query",
            "database": db_name,
            "stages": [
                {
                    "lib/type": "mbql.stage/mbql",
                    "source-table": [db_name, schema, table],
                    "aggregation": [aggregation],
                }
            ],
        }

    if re.match(r"(?is)^\s*(with|select)\b", sql):
        return {
            "lib/type": "mbql/query",
            "database": db_name,
            "stages": [
                {
                    "lib/type": "mbql.stage/native",
                    "native": sql,
                }
            ],
        }

    issues.add(
        IssueType.METRIC_NOT_CONVERTIBLE,
        metric_name,
        f"cannot build a Metabase dataset_query from SQL fragment {sql!r} "
        f"without a source table; export skipped",
    )
    return None


def _first_sql(metric: dict[str, Any]) -> str | None:
    expr = metric.get("expression")
    if not isinstance(expr, dict):
        return None
    for entry in as_list(expr.get("nonportable_dialects")):
        if isinstance(entry, dict) and isinstance(entry.get("expression"), str):
            return entry["expression"].strip()
    return None


def _sql_to_aggregation(
    sql: str, db_name: str, schema: str | None, table: str
) -> list[Any] | None:
    match = _AGG_RE.match(sql.strip())
    if not match:
        return None
    if match.group(1):
        return ["count", {}]
    if match.group(2):
        field = match.group(2)
        return [
            "distinct",
            {},
            [
                "field",
                {"base-type": "type/Integer"},
                [db_name, schema, table, field],
            ],
        ]
    op = match.group(3).lower()
    field = match.group(4)
    op_map = {
        "sum": "sum",
        "avg": "avg",
        "min": "min",
        "max": "max",
        "stddev": "stddev",
        "variance": "var",
    }
    mbql_op = op_map.get(op)
    if not mbql_op:
        return None
    base_type = "type/Float"
    if mbql_op in {"min", "max"}:
        base_type = "type/Float"
    return [
        mbql_op,
        {},
        [
            "field",
            {"base-type": base_type},
            [db_name, schema, table, field],
        ],
    ]


def _to_compact_bundle(
    document: dict[str, Any], db_name: str, issues: IssueLog
) -> dict[str, Any]:
    tables = []
    measures = []
    metrics = []
    for dataset in as_list(document.get("datasets")):
        ds = as_mapping(dataset, "datasets[]")
        schema, table = _schema_table_from_dataset(ds, str(ds.get("name")))
        pk = set(as_list(ds.get("primary_key")))
        fields = [
            _field_to_metabase(as_mapping(f, "fields[]"), db_name, schema, table, pk)
            for f in as_list(ds.get("fields"))
            if isinstance(f, dict) and f.get("name")
        ]
        table_row: dict[str, Any] = {
            "name": table,
            "db_id": db_name,
            "fields": fields,
        }
        if schema is not None:
            table_row["schema"] = schema
        description = clean_text(ds.get("description"))
        if description:
            table_row["description"] = description
        tables.append(table_row)
        for metric in as_list(ds.get("metrics")):
            m = as_mapping(metric, "metrics[]")
            measure = _metric_to_measure(m, db_name, schema, table, issues)
            if measure:
                measures.append(measure)

    for metric in as_list(document.get("metrics")):
        m = as_mapping(metric, "metrics[]")
        path, content = _root_metric_to_card(m, db_name, issues)
        if content:
            metrics.append(yaml.safe_load(content))

    return {
        BUNDLE_KEY: BUNDLE_VERSION,
        "name": document.get("name"),
        "database": db_name,
        "tables": tables,
        "measures": measures,
        "metrics": metrics,
    }


def _slug(value: str) -> str:
    text = value.strip().lower().replace(" ", "_")
    return re.sub(r"[^a-z0-9_\-]+", "_", text) or "item"


def _synthetic_entity_id(name: str) -> str:
    """Stable 21-char NanoID-shaped id for a given name."""
    import hashlib

    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz-"
    chars = []
    value = int(digest[:16], 16)
    for _ in range(21):
        chars.append(alphabet[value % 64])
        value //= 64
    return "".join(chars)
