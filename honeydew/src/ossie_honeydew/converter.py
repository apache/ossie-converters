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

"""
Bidirectional converter between Ossie and Honeydew semantic model formats.

Ossie → Honeydew: Converts a single Ossie YAML file into a Honeydew workspace
    directory (multiple YAML files per entity).

Honeydew → Ossie: Reads a Honeydew workspace directory and produces an Ossie YAML.

Usage:
    ossie-honeydew ossie-to-honeydew -i input.yaml -o output_dir/
    ossie-honeydew honeydew-to-ossie -i workspace_dir/ -o output.yaml
"""

import argparse
import json
import os
import re
import sys
import warnings
from typing import Any

import yaml

SUPPORTED_OSSIE_VERSION = "0.3.0.dev0"
HONEYDEW_VENDOR = "HONEYDEW"
_OSSIE_METADATA_SECTION = "ossie"
# Workspaces written before the Ossie rebrand named the section "osi". Still
# read it, so exporting such a workspace does not silently drop the fields it
# preserves (ai_context, label, unique_keys, custom_extensions).
_LEGACY_OSSIE_METADATA_SECTION = "osi"
_HD_ATTR_KEYS = ("display_name", "hidden", "folder", "format_string", "timegrain")

# Ossie's portable datatype vocabulary (core-spec 'datatypes' enum) mapped onto
# Honeydew's (bool, date, float, number, string, time, timestamp). Honeydew's
# "number" is integral and "float" is approximate, so Decimal — exact base-10,
# but not integral — maps to "float" as the closest available type. Honeydew has
# no timezone-aware type, so DateTimeTz also lands on "timestamp". "Opaque" is
# left out on purpose: it carries no portable meaning, so those fields keep
# falling back to the dimension-shape heuristic.
_OSSIE_TO_HONEYDEW_DATATYPE = {
    "String": "string",
    "Integer": "number",
    "Decimal": "float",
    "Float": "float",
    "Boolean": "bool",
    "Date": "date",
    "Time": "time",
    "DateTime": "timestamp",
    "DateTimeTz": "timestamp",
}


class HoneydewConversionError(Exception):
    """Raised when conversion between Ossie and Honeydew fails."""


# ─────────────────────────────────────────────────────────────────────────────
# Ossie → Honeydew
# ─────────────────────────────────────────────────────────────────────────────


def convert_ossie_to_honeydew(ossie_yaml_str: str) -> dict[str, str]:
    """Convert an Ossie YAML string to a Honeydew workspace file tree.

    Returns a dict mapping relative file paths to their YAML content strings.
    The caller writes these to disk under the desired output directory.

    Honeydew workspace structure produced::

        workspace.yml
        schema/<entity>/
            <entity>.yml
            datasets/<entity>.yml
            attributes/<field>.yml   (computed fields only)
            metrics/<metric>.yml

    ``ai_context`` is mapped to Honeydew's native fields (``description``,
    ``labels``, and the AI metadata section); the structured form is also
    stored in ``metadata`` for lossless round-tripping. ``unique_keys`` and
    non-Honeydew ``nonportable_extensions`` have no direct Honeydew equivalent and
    are stored in the Honeydew ``metadata`` section under a section named
    ``"ossie"`` so they can be recovered on the return trip.

    Args:
        ossie_yaml_str: Ossie YAML document as a string.

    Returns:
        Dict of {relative_path: yaml_content}.

    Raises:
        HoneydewConversionError: On invalid or unsupported input.
    """
    root = yaml.safe_load(ossie_yaml_str)
    if not isinstance(root, dict):
        raise HoneydewConversionError("Invalid Ossie YAML: expected a mapping at the root")

    version_str = str(root.get("version", ""))
    if version_str != SUPPORTED_OSSIE_VERSION:
        raise HoneydewConversionError(
            f"Unsupported Ossie version '{version_str}'. Supported: {SUPPORTED_OSSIE_VERSION}"
        )

    if "semantic_model" in root:
        raise HoneydewConversionError(
            "Legacy 'semantic_model' wrappers are not supported; "
            "place the model properties directly at the document root"
        )

    if "dialects" in root or "vendors" in root:
        raise HoneydewConversionError("Root dialects and vendors are not supported by the Ossie spec")
    return _model_to_files(root)


def _model_to_files(sm: dict[str, Any]) -> dict[str, str]:
    name = sm.get("name")
    if not name:
        raise HoneydewConversionError("Missing 'name' in Ossie document")

    files: dict[str, str] = {}

    workspace: dict[str, Any] = {"type": "workspace", "name": name}
    if sm.get("description"):
        workspace["description"] = sm["description"]

    # Preserve model-level ai_context and non-HONEYDEW nonportable_extensions.
    model_ai_ctx = sm.get("ai_context")
    model_ext = [e for e in (sm.get("nonportable_extensions") or []) if e.get("vendor_name") != HONEYDEW_VENDOR]
    ws_meta = _build_ossie_metadata(
        ai_context=model_ai_ctx,
        custom_extensions=model_ext or None,
    )
    if ws_meta:
        workspace["metadata"] = [ws_meta]

    files["workspace.yml"] = _dump(workspace)

    datasets = sm.get("datasets") or []
    metrics = sm.get("metrics") or []
    relationships = sm.get("relationships") or []

    entity_names = [ds["name"] for ds in datasets if ds.get("name")]

    # Group Ossie relationships by from-entity
    rel_by_entity: dict[str, list[dict[str, Any]]] = {}
    for rel in relationships:
        from_ds = rel.get("from")
        if from_ds:
            rel_by_entity.setdefault(from_ds, []).append(rel)

    # Assign model-root metrics to entities (honours HONEYDEW entity hint for round-trips)
    metric_by_entity = _assign_metrics_to_entities(metrics, entity_names)

    for ds in datasets:
        entity_name = ds.get("name")
        if not entity_name:
            continue
        dataset_metrics = _dataset_scoped_metrics(ds)
        if dataset_metrics:
            metric_by_entity.setdefault(entity_name, []).extend(dataset_metrics)

    for ds in datasets:
        entity_name = ds.get("name")
        if not entity_name:
            raise HoneydewConversionError("Dataset missing 'name'")
        files.update(
            _dataset_to_files(
                ds,
                rel_by_entity.get(entity_name, []),
                metric_by_entity.get(entity_name, []),
            )
        )

    return files


def _fields_to_honeydew(
    fields: list[dict[str, Any]],
    entity_name: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify Ossie fields into Honeydew dataset attributes and calculated attributes."""
    dataset_attrs: list[dict[str, Any]] = []
    calc_attrs: list[dict[str, Any]] = []

    for field in fields:
        field_name = field.get("name")
        if not field_name:
            raise HoneydewConversionError(f"Field missing 'name' in dataset '{entity_name}'")

        expr = _pick_expression(field.get("expression"), field_name)
        if not expr or not expr.strip():
            continue

        datatype = _ossie_field_to_honeydew_datatype(field)
        field_desc = field.get("description")
        field_label = field.get("label")
        field_ai_ctx = field.get("ai_context")
        field_ext = [e for e in (field.get("nonportable_extensions") or []) if e.get("vendor_name") != HONEYDEW_VENDOR]

        # Merge ai_context instructions into description; keep full object in metadata
        effective_desc = field_desc
        if isinstance(field_ai_ctx, str) and field_ai_ctx:
            effective_desc = f"{field_desc}\n{field_ai_ctx}" if field_desc else field_ai_ctx
        elif isinstance(field_ai_ctx, dict) and field_ai_ctx.get("instructions"):
            instr = field_ai_ctx["instructions"]
            effective_desc = f"{field_desc}\n{instr}" if field_desc else instr

        # Build labels: Ossie label + ai_context synonyms
        labels: list[str] = []
        if field_label:
            labels.append(field_label)
        if isinstance(field_ai_ctx, dict):
            for syn in (field_ai_ctx.get("synonyms") or []):
                if syn not in labels:
                    labels.append(syn)

        field_meta = _build_ossie_metadata(
            ai_context=field_ai_ctx if isinstance(field_ai_ctx, dict) else None,
            label=field_label if field_label and not isinstance(field_ai_ctx, dict) else None,
            custom_extensions=field_ext or None,
        )

        hd_hint = _get_honeydew_extension(field)
        force_calc = hd_hint.get("type") == "calculated_attribute"

        if _is_simple_identifier(expr) and not force_calc:
            attr: dict[str, Any] = {"column": expr, "name": field_name, "datatype": datatype}
            if effective_desc:
                attr["description"] = effective_desc
            if labels:
                attr["labels"] = labels
            if field_meta:
                attr["metadata"] = [field_meta]
            for k in _HD_ATTR_KEYS:
                if k in hd_hint:
                    attr[k] = hd_hint[k]
            dataset_attrs.append(attr)
        else:
            calc: dict[str, Any] = {
                "type": "calculated_attribute",
                "entity": entity_name,
                "name": field_name,
                "datatype": datatype,
                "sql": expr,
            }
            if effective_desc:
                calc["description"] = effective_desc
            if labels:
                calc["labels"] = labels
            if field_meta:
                calc["metadata"] = [field_meta]
            for k in _HD_ATTR_KEYS:
                if k in hd_hint:
                    calc[k] = hd_hint[k]
            calc_attrs.append(calc)

    return dataset_attrs, calc_attrs


def _dataset_to_files(
    ds: dict[str, Any],
    relations: list[dict[str, Any]],
    metrics: list[tuple[dict[str, Any], str, bool]],
) -> dict[str, str]:
    entity_name = ds["name"]
    base = f"schema/{entity_name}"
    files: dict[str, str] = {}

    primary_key = ds.get("primary_key") or []
    unique_keys = ds.get("unique_keys")
    # A unique key over the primary key's columns (in any order) is re-derived from
    # the entity's keys on the Honeydew → Ossie path, so don't persist it as metadata — that
    # would inject a redundant metadata block on a Honeydew → Ossie → Honeydew round-trip.
    if unique_keys:
        pk_cols = set(primary_key)
        unique_keys = [uk for uk in unique_keys if set(uk) != pk_cols] or None
    description = ds.get("description")
    ai_context = ds.get("ai_context")
    fields = ds.get("fields") or []
    ds_ext = [e for e in (ds.get("nonportable_extensions") or []) if e.get("vendor_name") != HONEYDEW_VENDOR]
    field_names = {
        f["name"] for f in fields if isinstance(f, dict) and isinstance(f.get("name"), str) and f["name"]
    }

    # ── entity YAML ────────────────────────────────────────────────────────────
    entity_dict: dict[str, Any] = {"type": "entity", "name": entity_name}
    if description:
        entity_dict["description"] = description
    if primary_key:
        entity_dict["keys"] = list(primary_key)
    entity_dict["key_dataset"] = entity_name

    # Restore Honeydew-specific entity fields from HONEYDEW custom_extension
    entity_hd_hint = _get_honeydew_extension(ds)
    for key in ("owner", "display_name", "hidden", "folder"):
        if key in entity_hd_hint:
            entity_dict[key] = entity_hd_hint[key]
    if "labels" in entity_hd_hint:
        entity_dict["labels"] = entity_hd_hint["labels"]

    honeydew_relations = []
    for rel in relations:
        hr = _ossie_relation_to_honeydew(rel)
        if hr is not None:
            honeydew_relations.append(hr)
    entity_dict["relations"] = honeydew_relations

    # Preserve Ossie fields that have no Honeydew native equivalent
    entity_meta = _build_ossie_metadata(
        ai_context=ai_context,
        unique_keys=unique_keys,
        custom_extensions=ds_ext or None,
    )
    if entity_meta:
        entity_dict["metadata"] = [entity_meta]

    files[f"{base}/{entity_name}.yml"] = _dump(entity_dict)

    # ── classify fields into dataset attributes vs calculated attributes ────────
    dataset_attrs, calc_attrs = _fields_to_honeydew(fields, entity_name)

    # ── dataset YAML ───────────────────────────────────────────────────────────
    source = ds.get("source", "")
    if not isinstance(source, str):
        raise HoneydewConversionError(f"Dataset {entity_name!r} requires a source string for Honeydew export")
    source_sql, dataset_type = _parse_ossie_source(source)
    dataset_dict: dict[str, Any] = {
        "type": "dataset",
        "entity": entity_name,
        "name": entity_name,
        "sql": source_sql,
        "dataset_type": dataset_type,
        "attributes": dataset_attrs,
    }
    if description:
        dataset_dict["description"] = description

    files[f"{base}/datasets/{entity_name}.yml"] = _dump(dataset_dict)

    # ── calculated_attribute YAMLs ─────────────────────────────────────────────
    for calc in calc_attrs:
        files[f"{base}/attributes/{calc['name']}.yml"] = _dump(calc)

    # ── metric YAMLs ────────────────────────────────────────────────────────────
    for metric, sql, dataset_scoped in metrics:
        mname = metric["name"]
        if mname in field_names:
            warnings.warn(
                f"Metric '{mname}' and field '{mname}' share a name on dataset "
                f"'{entity_name}'; fields and metrics share one namespace"
            )
        calc_names = {c["name"] for c in calc_attrs if c.get("name")}
        export_sql = (
            _qualify_dataset_metric_sql(
                sql, entity_name, field_names, calculated_names=calc_names
            )
            if dataset_scoped
            else sql
        )
        metric_dict: dict[str, Any] = {
            "type": "metric",
            "entity": entity_name,
            "name": mname,
            "datatype": "number",
            "sql": export_sql,
        }
        if metric.get("description"):
            metric_dict["description"] = metric["description"]

        metric_ai_ctx = metric.get("ai_context")
        if isinstance(metric_ai_ctx, str) and metric_ai_ctx:
            existing = metric_dict.get("description", "")
            metric_dict["description"] = f"{existing}\n{metric_ai_ctx}".strip() if existing else metric_ai_ctx

        metric_ext = [e for e in (metric.get("nonportable_extensions") or []) if e.get("vendor_name") != HONEYDEW_VENDOR]
        metric_meta = _build_ossie_metadata(
            ai_context=metric_ai_ctx,
            custom_extensions=metric_ext or None,
            dataset_scoped=dataset_scoped,
        )
        if metric_meta:
            metric_dict["metadata"] = [metric_meta]

        metric_path = f"{base}/metrics/{mname}.yml"
        if metric_path in files:
            warnings.warn(
                f"Metric '{mname}' in entity '{entity_name}' is defined more than once; later definition wins"
            )
        files[metric_path] = _dump(metric_dict)

    return files


def _ossie_relation_to_honeydew(rel: dict[str, Any]) -> dict[str, Any] | None:
    rel_name = rel.get("name", "")
    to_ds = rel.get("to")
    if not to_ds:
        warnings.warn(f"Relationship '{rel_name}' missing 'to', skipping")
        return None

    from_cols = rel.get("from_columns") or []
    to_cols = rel.get("to_columns") or []

    if len(from_cols) != len(to_cols):
        raise HoneydewConversionError(
            f"Relationship '{rel_name}': from_columns and to_columns length mismatch "
            f"({len(from_cols)} vs {len(to_cols)})"
        )

    cardinality = rel.get("cardinality", "ManyToOne")
    if cardinality == "OneToOne":
        raise HoneydewConversionError(
            f"Relationship '{rel_name}': cardinality OneToOne cannot be represented "
            "by Honeydew; choose a many-to-one direction or model a combined entity"
        )
    cardinalities = {"ManyToOne": "many-to-one", "OneToMany": "one-to-many"}
    if not isinstance(cardinality, str) or cardinality not in cardinalities:
        raise HoneydewConversionError(
            f"Relationship '{rel_name}': invalid cardinality {cardinality!r}; "
            "expected ManyToOne or OneToMany"
        )
    honeydew_rel: dict[str, Any] = {
        "target_entity": to_ds,
        "rel_type": cardinalities[cardinality],
    }
    if rel.get("name"):
        honeydew_rel["name"] = rel["name"]
    if from_cols:
        honeydew_rel["connection"] = [
            {"src_field": fc, "target_field": tc}
            for fc, tc in zip(from_cols, to_cols)
        ]
    else:
        hd_ext = _get_honeydew_extension(rel)
        if hd_ext.get("connection_expr"):
            honeydew_rel["connection_expr"] = {"sql": hd_ext["connection_expr"]}
        else:
            warnings.warn(
                f"Relationship '{rel_name}' has no from_columns and no connection_expr; "
                "Honeydew will not be able to resolve the join"
            )
    return honeydew_rel


def _pick_expression(expression: Any, element_name: str) -> str | None:
    """Prefer top-level SQL, then ANSI_SQL. Tagged OSSIE_SQL_2026 entries are opaque.

    Warn when falling back to the first usable expression from another dialect.
    """
    if expression is None:
        return None
    if not isinstance(expression, dict):
        warnings.warn(f"'{element_name}': 'expression' must be a mapping; skipping")
        return None

    sql = expression.get("sql")
    if isinstance(sql, str) and sql.strip():
        return sql

    saw_opaque = False
    first_expr = None
    for entry in expression.get("nonportable_dialects") or []:
        if not isinstance(entry, dict):
            continue
        expr = entry.get("expression")
        if not isinstance(expr, str) or not expr.strip():
            continue
        dialect = entry.get("dialect")
        dialect = dialect.upper() if isinstance(dialect, str) else ""
        if dialect == "ANSI_SQL":
            return expr
        if dialect == "OSSIE_SQL_2026":
            saw_opaque = True
            continue
        if first_expr is None:
            first_expr = expr

    if first_expr is not None:
        warnings.warn(f"'{element_name}': no usable sql or ANSI_SQL expression; using first available")
    elif saw_opaque:
        warnings.warn(f"'{element_name}': no usable SQL expression; skipping opaque OSSIE_SQL_2026 entry")
    return first_expr


def _ossie_field_to_honeydew_datatype(field: dict[str, Any]) -> str:
    """Pick the Honeydew datatype for an Ossie field.

    A Honeydew datatype round-tripped through a ``HONEYDEW`` custom extension
    wins, then the field's declared ``datatype``. Fields that declare none (or
    declare ``Opaque``) fall back to inferring the type from the shape of
    ``dimension``.
    """
    hd_ext = _get_honeydew_extension(field)
    if hd_ext.get("datatype"):
        return hd_ext["datatype"]
    declared = field.get("datatype")
    if isinstance(declared, str) and declared in _OSSIE_TO_HONEYDEW_DATATYPE:
        return _OSSIE_TO_HONEYDEW_DATATYPE[declared]
    dimension = field.get("dimension")
    if isinstance(dimension, dict) and dimension.get("is_time"):
        return "timestamp"
    if dimension is not None:
        return "string"
    return "number"


def _is_simple_identifier(expr: str) -> bool:
    return bool(re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", expr.strip()))


def _parse_ossie_source(source: str) -> tuple[str, str]:
    source = (source or "").strip()
    if not source:
        return ("", "table")
    upper = source.upper()
    if upper.startswith(("SELECT ", "SELECT\n", "SELECT\t", "WITH ", "WITH\n", "WITH\t")):
        return (source, "sql")
    return (source, "table")


def _assign_metrics_to_entities(
    metrics: list[dict[str, Any]],
    entity_names: list[str],
) -> dict[str, list[tuple[dict[str, Any], str, bool]]]:
    """Group exportable model-root metrics with the SQL used to assign and write them.

    Each value is ``(metric, sql, dataset_scoped=False)``.

    Priority:
    1. HONEYDEW ``custom_extension`` entity hint (preserves round-trip placement)
    2. First ``entity.column`` pattern in the selected SQL expression
    3. First entity in the model (with a warning)
    """
    entity_set = set(entity_names)
    result: dict[str, list[tuple[dict[str, Any], str, bool]]] = {}

    for metric in metrics:
        mname = metric.get("name")
        if not mname:
            continue
        sql = _pick_expression(metric.get("expression"), mname)
        if not sql or not sql.strip():
            continue

        hinted = _get_honeydew_extension(metric).get("entity")
        assigned = (
            hinted if hinted and hinted in entity_set else _find_entity_in_expression(sql, entity_set)
        )

        # Priority 3: fallback
        if assigned is None:
            if entity_names:
                assigned = entity_names[0]
                warnings.warn(
                    f"Metric '{mname}': no entity reference found in expression; "
                    f"assigning to '{assigned}'"
                )
            else:
                warnings.warn(f"Metric '{mname}': no entities to assign to, skipping")
                continue

        result.setdefault(assigned, []).append((metric, sql, False))

    return result


def _dataset_scoped_metrics(
    dataset: dict[str, Any],
) -> list[tuple[dict[str, Any], str, bool]]:
    """Exportable ``datasets[].metrics`` with the SQL used to write them."""
    field_names = {
        f["name"]
        for f in (dataset.get("fields") or [])
        if isinstance(f, dict) and isinstance(f.get("name"), str) and f["name"]
    }
    result: list[tuple[dict[str, Any], str, bool]] = []
    for metric in dataset.get("metrics") or []:
        if not isinstance(metric, dict):
            continue
        mname = metric.get("name")
        if not mname:
            continue
        sql = _pick_expression(metric.get("expression"), mname)
        if not sql or not sql.strip():
            continue
        _warn_undeclared_bare_names(sql, mname, field_names, dataset.get("name") or "")
        result.append((metric, sql, True))
    return result


def _find_entity_in_expression(expr: str, entity_names: set[str]) -> str | None:
    for match in re.finditer(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\.([a-zA-Z_][a-zA-Z0-9_]*)\b", expr):
        if match.group(1) in entity_names:
            return match.group(1)
    return None


_SQL_BARE_KEYWORDS = frozenset(
    {
        "SUM",
        "COUNT",
        "AVG",
        "MIN",
        "MAX",
        "MEDIAN",
        "STDDEV",
        "STDDEV_POP",
        "STDDEV_SAMP",
        "VAR_POP",
        "VAR_SAMP",
        "VARIANCE",
        "COALESCE",
        "NULLIF",
        "CAST",
        "CASE",
        "WHEN",
        "THEN",
        "ELSE",
        "END",
        "AND",
        "OR",
        "NOT",
        "IN",
        "IS",
        "LIKE",
        "ILIKE",
        "BETWEEN",
        "EXISTS",
        "DISTINCT",
        "FILTER",
        "WHERE",
        "AS",
        "TRUE",
        "FALSE",
        "NULL",
        "OVER",
        "PARTITION",
        "BY",
        "ORDER",
        "ASC",
        "DESC",
        "ROWS",
        "RANGE",
        "PRECEDING",
        "FOLLOWING",
        "CURRENT",
        "ROW",
        "UNBOUNDED",
        "GROUP",
        "DEFAULT",
        "DIV0",
        "LISTAGG",
        "ARRAY_AGG",
        "BOOL_OR",
        "BOOL_AND",
        "ANY_VALUE",
        "MAX_BY",
        "MIN_BY",
        "TIME_METRIC",
        "AGG",
        "GET_FIELD_SELECTION",
        "DATE",
        "TIME",
        "TIMESTAMP",
        "TIMESTAMPTZ",
        "DATETIME",
        "INTERVAL",
        "YEAR",
        "MONTH",
        "DAY",
        "HOUR",
        "MINUTE",
        "SECOND",
        "VARCHAR",
        "CHAR",
        "TEXT",
        "STRING",
        "INTEGER",
        "INT",
        "BIGINT",
        "SMALLINT",
        "TINYINT",
        "DECIMAL",
        "NUMERIC",
        "NUMBER",
        "FLOAT",
        "DOUBLE",
        "REAL",
        "BOOLEAN",
        "BOOL",
        "BINARY",
        "VARBINARY",
        "BYTEA",
        "JSON",
        "JSONB",
        "UUID",
    }
)

_QUOTED_OR_COMMENT = re.compile(
    r"'(?:[^']|'')*'"
    r"|`(?:[^`]|``)*`"
    r"|--[^\n]*"
    r"|/\*.*?\*/",
    re.DOTALL,
)
_BARE_IDENT = re.compile(r"(?<![.\w])([A-Za-z_][A-Za-z0-9_]*)\b(?!\s*\()(?!\s*\.)")
_SOURCE_COL = re.compile(r"(?<![.\w])source\.([A-Za-z_][A-Za-z0-9_]*)\b", re.IGNORECASE)
_SOURCE_COL_QUOTED = re.compile(
    r'(?<![.\w])(?:"source"|source)\s*\.\s*(?:"([A-Za-z_][A-Za-z0-9_]*)"|([A-Za-z_][A-Za-z0-9_]*)\b)',
    re.IGNORECASE,
)
_DQ_IDENT = re.compile(
    r'(?<![.\w])"([A-Za-z_][A-Za-z0-9_]*)"(?!\s*\()(?!\s*\.)'
)
_AS_IDENT = re.compile(
    r'(?<![.\w])AS\s+(?:"([A-Za-z_][A-Za-z0-9_]*)"|([A-Za-z_][A-Za-z0-9_]*))\b',
    re.IGNORECASE,
)


def _sql_code_spans(sql: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = 0
    for quoted in _QUOTED_OR_COMMENT.finditer(sql):
        if pos < quoted.start():
            spans.append((pos, quoted.start()))
        pos = quoted.end()
    if pos < len(sql):
        spans.append((pos, len(sql)))
    return spans


def _finditer_outside_literals(pattern: re.Pattern[str], sql: str):
    for start, end in _sql_code_spans(sql):
        for match in pattern.finditer(sql, start, end):
            yield match


def _sub_outside_literals(
    pattern: re.Pattern[str],
    repl,
    sql: str,
) -> str:
    parts: list[str] = []
    pos = 0
    for start, end in _sql_code_spans(sql):
        parts.append(sql[pos:start])
        parts.append(pattern.sub(repl, sql[start:end]))
        pos = end
    parts.append(sql[pos:])
    return "".join(parts)


def _as_protected_spans(sql: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in _finditer_outside_literals(_AS_IDENT, sql):
        start = match.start(1) if match.start(1) >= 0 else match.start(2)
        end = match.end(1) if match.start(1) >= 0 else match.end(2)
        spans.append((start, end))
    return spans


def _span_overlaps(start: int, end: int, protected: list[tuple[int, int]]) -> bool:
    for p_start, p_end in protected:
        if start < p_end and end > p_start:
            return True
    return False


def _normalize_ossie_quoted_idents(sql: str) -> str:
    """Unquote Ossie double-quoted identifiers (``"amount"``, ``"source"."amount"``)."""

    def replace_source(match: re.Match[str]) -> str:
        col = match.group(1) or match.group(2)
        return f"source.{col}"

    result = _sub_outside_literals(_SOURCE_COL_QUOTED, replace_source, sql)
    return _sub_outside_literals(_DQ_IDENT, lambda m: m.group(1), result)


def _warn_undeclared_bare_names(
    sql: str,
    metric_name: str,
    field_names: set[str],
    dataset_name: str,
) -> None:
    sql = _normalize_ossie_quoted_idents(sql)
    protected = _as_protected_spans(sql)
    for match in _finditer_outside_literals(_BARE_IDENT, sql):
        if _span_overlaps(match.start(1), match.end(1), protected):
            continue
        name = match.group(1)
        if name.upper() in _SQL_BARE_KEYWORDS:
            continue
        if name.lower() == "source":
            continue
        if name in field_names:
            continue
        scope = f"dataset '{dataset_name}' " if dataset_name else ""
        warnings.warn(
            f"Metric '{metric_name}' on {scope}uses unqualified name '{name}' "
            "which is not a declared field of the dataset"
        )


def _qualify_dataset_metric_sql(
    sql: str,
    entity_name: str,
    field_names: set[str],
    calculated_names: set[str] | None = None,
) -> str:
    """Rewrite dataset-metric SQL to Honeydew ``entity.attribute`` form."""
    calculated_names = calculated_names or set()
    result = _normalize_ossie_quoted_idents(sql)

    def replace_source(match: re.Match[str]) -> str:
        col = match.group(1)
        if col in calculated_names:
            warnings.warn(
                f"Dataset-scoped metric rewrites source.{col} to {entity_name}.{col}, "
                f"but '{col}' is a calculated field; Honeydew may resolve it to the "
                "calculated attribute instead of the source column"
            )
        return f"{entity_name}.{col}"

    result = _sub_outside_literals(_SOURCE_COL, replace_source, result)

    for name in sorted(field_names, key=len, reverse=True):
        pattern = re.compile(
            rf"(?<![.\w]){re.escape(name)}\b(?!\s*\()(?!\s*\.)"
        )
        protected = _as_protected_spans(result)
        pieces: list[str] = []
        cursor = 0
        for match in _finditer_outside_literals(pattern, result):
            pieces.append(result[cursor : match.start()])
            if _span_overlaps(match.start(), match.end(), protected):
                pieces.append(match.group(0))
            else:
                pieces.append(f"{entity_name}.{name}")
            cursor = match.end()
        pieces.append(result[cursor:])
        result = "".join(pieces)
    return result


def _dequalify_dataset_metric_sql(
    sql: str,
    entity_name: str,
    field_names: set[str],
    calculated_names: set[str] | None = None,
) -> str:
    """Restore Honeydew ``entity.attr`` to bare field or ``source.col`` form."""
    calculated_names = calculated_names or set()
    pattern = re.compile(
        rf"(?<![.\w]){re.escape(entity_name)}\.([A-Za-z_][A-Za-z0-9_]*)\b"
    )

    def replace(match: re.Match[str]) -> str:
        col = match.group(1)
        if col in calculated_names:
            return f"source.{col}"
        if col in field_names:
            return col
        return f"source.{col}"

    return _sub_outside_literals(pattern, replace, sql)


# ─────────────────────────────────────────────────────────────────────────────
# Honeydew → Ossie
# ─────────────────────────────────────────────────────────────────────────────


def convert_honeydew_to_ossie(workspace_dir: str) -> str:
    """Convert a Honeydew workspace directory to an Ossie YAML string.

    Reads workspace.yml and all entity subdirectories under schema/. Honeydew
    fields with no Ossie equivalent (``owner``, ``display_name``, ``hidden``,
    ``format_string``, ``timegrain``, attribute ``labels``) are preserved in a
    HONEYDEW ``custom_extension`` so they survive a round-trip back to Honeydew.

    Args:
        workspace_dir: Path to the Honeydew workspace root.

    Returns:
        Ossie YAML document string.

    Raises:
        HoneydewConversionError: On missing workspace.yml.
    """
    workspace_path = os.path.join(workspace_dir, "workspace.yml")
    if not os.path.exists(workspace_path):
        raise HoneydewConversionError(f"workspace.yml not found in '{workspace_dir}'")

    with open(workspace_path, encoding="utf-8-sig") as f:
        workspace = yaml.safe_load(f) or {}

    model_name = workspace.get("name") or os.path.basename(workspace_dir.rstrip("/\\"))
    model_description = workspace.get("description")
    ws_ossie_meta = _read_ossie_metadata(workspace)

    schema_dir = os.path.join(workspace_dir, "schema")
    entity_dirs: list[str] = []
    if os.path.isdir(schema_dir):
        entity_dirs = sorted(
            d for d in os.listdir(schema_dir)
            if os.path.isdir(os.path.join(schema_dir, d))
        )

    ossie_datasets: list[dict[str, Any]] = []
    ossie_relationships: list[dict[str, Any]] = []
    ossie_metrics: list[dict[str, Any]] = []
    dataset_metrics_by_entity: dict[str, list[dict[str, Any]]] = {}
    seen_relationships: set[tuple] = set()

    for entity_name in entity_dirs:
        entity_dir = os.path.join(schema_dir, entity_name)
        entity_data = _read_entity_dir(entity_dir, entity_name)

        ossie_datasets.append(_entity_to_ossie_dataset(entity_data))

        for rel in entity_data["relations"]:
            ossie_rel = _honeydew_relation_to_ossie(
                rel, entity_name, seen_relationships
            )
            if ossie_rel is not None:
                ossie_relationships.append(ossie_rel)

        for metric in entity_data["metrics"]:
            ossie_m, dataset_scoped = _honeydew_metric_to_ossie(metric, entity_name)
            if ossie_m is None:
                continue
            if dataset_scoped:
                dataset_metrics_by_entity.setdefault(entity_name, []).append(ossie_m)
            else:
                ossie_metrics.append(ossie_m)

    for ds in ossie_datasets:
        scoped = dataset_metrics_by_entity.get(ds["name"])
        if not scoped:
            continue
        fields = ds.get("fields") or []
        field_names = {
            f["name"]
            for f in fields
            if isinstance(f, dict) and isinstance(f.get("name"), str) and f["name"]
        }
        calculated_names = {
            f["name"]
            for f in fields
            if isinstance(f, dict)
            and isinstance(f.get("name"), str)
            and f["name"]
            and _get_honeydew_extension(f).get("type") == "calculated_attribute"
        }
        for metric in scoped:
            dialects = (metric.get("expression") or {}).get("nonportable_dialects") or []
            if not dialects:
                continue
            expr = dialects[0].get("expression")
            if isinstance(expr, str) and expr:
                dialects[0]["expression"] = _dequalify_dataset_metric_sql(
                    expr,
                    ds["name"],
                    field_names,
                    calculated_names=calculated_names,
                )
        ds["metrics"] = scoped

    sm: dict[str, Any] = {"name": model_name, "datasets": ossie_datasets}
    if model_description:
        sm["description"] = str(model_description).strip()
    if ws_ossie_meta.get("ai_context"):
        sm["ai_context"] = ws_ossie_meta["ai_context"]

    restored_ws_ext = ws_ossie_meta.get("custom_extensions") or []
    if restored_ws_ext:
        sm["nonportable_extensions"] = restored_ws_ext

    if ossie_relationships:
        sm["relationships"] = ossie_relationships
    if ossie_metrics:
        sm["metrics"] = ossie_metrics

    root: dict[str, Any] = {
        "version": SUPPORTED_OSSIE_VERSION,
        **sm,
    }
    return _dump(root)


def _read_entity_dir(entity_dir: str, entity_name: str) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": entity_name,
        "description": None,
        "keys": [],
        "key_dataset": None,
        "relations": [],
        "primary_dataset": None,
        "calculated_attributes": [],
        "metrics": [],
        "ossie_meta": {},
        "honeydew_extra": {},
    }

    entity_yml = os.path.join(entity_dir, f"{entity_name}.yml")
    if os.path.exists(entity_yml):
        with open(entity_yml, encoding="utf-8-sig") as f:
            ey = yaml.safe_load(f) or {}
        data["keys"] = _coerce_list(ey.get("keys"))
        data["description"] = ey.get("description")
        data["key_dataset"] = ey.get("key_dataset")
        data["relations"] = ey.get("relations") or []
        data["ossie_meta"] = _read_ossie_metadata(ey)
        data["honeydew_extra"] = {
            k: ey[k] for k in ("owner", "display_name", "hidden", "folder", "labels")
            if k in ey
        }

    datasets_dir = os.path.join(entity_dir, "datasets")
    if os.path.isdir(datasets_dir):
        all_ds: list[dict[str, Any]] = []
        for fn in sorted(os.listdir(datasets_dir)):
            if fn.endswith((".yml", ".yaml")):
                with open(os.path.join(datasets_dir, fn), encoding="utf-8-sig") as f:
                    all_ds.append(yaml.safe_load(f) or {})
        if len(all_ds) > 1:
            warnings.warn(
                f"Entity '{entity_name}' has {len(all_ds)} dataset files; "
                "only the primary dataset will be converted",
                stacklevel=2,
            )
        for ds in all_ds:
            if ds.get("name") == data["key_dataset"] or data["primary_dataset"] is None:
                data["primary_dataset"] = ds
            if ds.get("name") == data["key_dataset"]:
                break

    attrs_dir = os.path.join(entity_dir, "attributes")
    if os.path.isdir(attrs_dir):
        for fn in sorted(os.listdir(attrs_dir)):
            if fn.endswith((".yml", ".yaml")):
                with open(os.path.join(attrs_dir, fn), encoding="utf-8-sig") as f:
                    data["calculated_attributes"].append(yaml.safe_load(f) or {})

    metrics_dir = os.path.join(entity_dir, "metrics")
    if os.path.isdir(metrics_dir):
        for fn in sorted(os.listdir(metrics_dir)):
            if fn.endswith((".yml", ".yaml")):
                with open(os.path.join(metrics_dir, fn), encoding="utf-8-sig") as f:
                    data["metrics"].append(yaml.safe_load(f) or {})

    return data


def _entity_to_ossie_dataset(entity_data: dict[str, Any]) -> dict[str, Any]:
    entity_name = entity_data["name"]
    ds: dict[str, Any] = {"name": entity_name}

    if entity_data.get("description"):
        ds["description"] = str(entity_data["description"]).strip()

    primary_ds = entity_data.get("primary_dataset")
    ds["source"] = (primary_ds.get("sql") or "").strip() if primary_ds else entity_name

    keys = entity_data.get("keys") or []
    if keys:
        ds["primary_key"] = list(keys)

    # Restore Ossie-only fields preserved in Honeydew metadata
    ossie_meta = entity_data.get("ossie_meta") or {}
    if ossie_meta.get("ai_context"):
        ds["ai_context"] = ossie_meta["ai_context"]

    # A Honeydew entity's keys uniquely identify its rows — Honeydew enforces this
    # and validates that relationships join to those keys — so surface them as a
    # unique key as well as the primary key. Union with any unique keys preserved
    # from an Ossie source, de-duplicated as column sets.
    unique_keys = [list(uk) for uk in (ossie_meta.get("unique_keys") or [])]
    if keys and frozenset(keys) not in {frozenset(uk) for uk in unique_keys}:
        unique_keys.append(list(keys))
    if unique_keys:
        ds["unique_keys"] = unique_keys

    restored_ext = list(ossie_meta.get("custom_extensions") or [])
    honeydew_extra = entity_data.get("honeydew_extra") or {}
    if honeydew_extra:
        restored_ext.append({"vendor_name": HONEYDEW_VENDOR, "data": honeydew_extra})
    if restored_ext:
        ds["nonportable_extensions"] = restored_ext

    # Build fields
    fields: list[dict[str, Any]] = []
    seen: set[str] = set()

    if primary_ds:
        for attr in primary_ds.get("attributes") or []:
            col = attr.get("column") or attr.get("name") or ""
            aname = attr.get("name") or col
            if not aname or aname in seen:
                continue
            seen.add(aname)

            field: dict[str, Any] = {
                "name": aname,
                "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": col}]},
            }
            datatype = attr.get("datatype") or "string"
            dim = _honeydew_datatype_to_ossie_dimension(datatype)
            if dim is not None:
                field["dimension"] = dim
            if attr.get("description"):
                field["description"] = str(attr["description"]).strip()

            attr_ossie_meta = _read_ossie_metadata(attr)
            attr_labels = attr.get("labels") or []

            # Restore ai_context (structured form takes priority)
            # Only synthesise synonyms from labels when they are native Honeydew labels
            # (i.e. ossie_meta has no 'label' key, meaning the label didn't come from Ossie)
            if attr_ossie_meta.get("ai_context"):
                field["ai_context"] = attr_ossie_meta["ai_context"]
            elif attr_labels and "label" not in attr_ossie_meta:
                field["ai_context"] = {"synonyms": list(attr_labels)}

            # Restore label: prefer ossie_meta (exact round-trip), else first Honeydew label
            # Don't set label when labels came from ai_context.synonyms (ossie_meta has ai_context)
            if "label" in attr_ossie_meta:
                field["label"] = attr_ossie_meta["label"]
            elif attr_labels and not attr_ossie_meta.get("ai_context"):
                field["label"] = attr_labels[0]

            # Honeydew-specific metadata → HONEYDEW custom_extension
            attr_honeydew_extra = {
                k: attr[k] for k in ("display_name", "hidden", "folder", "format_string", "timegrain")
                if k in attr
            }
            if datatype == "bool":
                attr_honeydew_extra["datatype"] = datatype
            if len(attr_labels) > 1:
                attr_honeydew_extra["labels"] = attr_labels

            all_ext = list(attr_ossie_meta.get("custom_extensions") or [])
            if attr_honeydew_extra:
                all_ext.append({"vendor_name": HONEYDEW_VENDOR, "data": attr_honeydew_extra})
            if all_ext:
                field["nonportable_extensions"] = all_ext

            fields.append(field)

    for calc in entity_data.get("calculated_attributes") or []:
        aname = calc.get("name") or ""
        if not aname or aname in seen:
            continue
        seen.add(aname)

        sql = (calc.get("sql") or "").strip()
        datatype = calc.get("datatype") or "string"

        field = {
            "name": aname,
            "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]},
        }
        dim = _honeydew_datatype_to_ossie_dimension(datatype)
        if dim is not None:
            field["dimension"] = dim
        if calc.get("description"):
            cleaned = str(calc["description"]).strip()
            if cleaned:
                field["description"] = cleaned

        calc_ossie_meta = _read_ossie_metadata(calc)
        calc_labels = calc.get("labels") or []

        if calc_ossie_meta.get("ai_context"):
            field["ai_context"] = calc_ossie_meta["ai_context"]
        elif calc_labels and "label" not in calc_ossie_meta:
            field["ai_context"] = {"synonyms": list(calc_labels)}

        if "label" in calc_ossie_meta:
            field["label"] = calc_ossie_meta["label"]
        elif calc_labels and not calc_ossie_meta.get("ai_context"):
            field["label"] = calc_labels[0]

        calc_honeydew_extra = {
            k: calc[k] for k in ("display_name", "hidden", "folder", "format_string", "timegrain")
            if k in calc
        }
        if datatype == "bool":
            calc_honeydew_extra["datatype"] = datatype

        all_calc_ext = list(calc_ossie_meta.get("custom_extensions") or [])
        # Always mark as calculated_attribute so Ossie → Honeydew routes it correctly
        all_calc_ext.append({
            "vendor_name": HONEYDEW_VENDOR,
            "data": dict({"type": "calculated_attribute", "entity": entity_name}, **calc_honeydew_extra),
        })
        field["nonportable_extensions"] = all_calc_ext

        fields.append(field)

    if fields:
        ds["fields"] = fields

    return ds


def _honeydew_datatype_to_ossie_dimension(datatype: str) -> dict[str, Any] | None:
    dt = (datatype or "").lower()
    if dt in ("date", "timestamp", "time"):
        return {"is_time": True}
    if dt in ("bool", "string"):
        return {"is_time": False}
    return None  # number / float → Ossie fact (no dimension key)


def _honeydew_relation_to_ossie(
    rel: dict[str, Any],
    entity_name: str,
    seen: set[tuple],
) -> dict[str, Any] | None:
    target = rel.get("target_entity")
    if not target:
        warnings.warn(f"Entity '{entity_name}': relation missing target_entity, skipping")
        return None

    rel_type = (rel.get("rel_type") or "many-to-one").lower()
    connection = rel.get("connection") or []
    connection_expr = rel.get("connection_expr")

    if rel_type == "many-to-one":
        from_entity, to_entity = entity_name, target
        from_cols = [c.get("src_field", "") for c in connection]
        to_cols = [c.get("target_field", "") for c in connection]
    elif rel_type == "one-to-many":
        from_entity, to_entity = target, entity_name
        from_cols = [c.get("target_field", "") for c in connection]
        to_cols = [c.get("src_field", "") for c in connection]
    else:
        from_entity, to_entity = entity_name, target
        from_cols = [c.get("src_field", "") for c in connection]
        to_cols = [c.get("target_field", "") for c in connection]

    dedup_key = (from_entity, to_entity, tuple(from_cols), tuple(to_cols))
    if dedup_key in seen:
        return None
    seen.add(dedup_key)

    rel_name = rel.get("name") or f"{from_entity}_to_{to_entity}"

    ossie_rel: dict[str, Any] = {"name": rel_name, "from": from_entity, "to": to_entity}
    if from_cols:
        ossie_rel["from_columns"] = from_cols
        ossie_rel["to_columns"] = to_cols

    if connection_expr and not connection:
        sql_expr = (connection_expr.get("sql") or "") if isinstance(connection_expr, dict) else str(connection_expr)
        ossie_rel["nonportable_extensions"] = [
            {"vendor_name": HONEYDEW_VENDOR, "data": {"connection_expr": sql_expr}}
        ]

    return ossie_rel


def _honeydew_metric_to_ossie(
    metric: dict[str, Any], entity_name: str
) -> tuple[dict[str, Any] | None, bool]:
    """Convert a Honeydew metric to Ossie.

    Returns ``(ossie_metric, dataset_scoped)``.
    """
    mname = metric.get("name") or ""
    if not mname:
        return None, False

    sql = (metric.get("sql") or "").strip()
    if not sql:
        warnings.warn(f"Metric '{mname}' in entity '{entity_name}' has no SQL, skipping")
        return None, False

    metric_ossie_meta = _read_ossie_metadata(metric)
    dataset_scoped = bool(metric_ossie_meta.get("dataset_scoped"))

    ossie_m: dict[str, Any] = {
        "name": mname,
        "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]},
    }
    if not dataset_scoped:
        ossie_m["nonportable_extensions"] = [
            {"vendor_name": HONEYDEW_VENDOR, "data": {"entity": entity_name}}
        ]

    if metric.get("description"):
        cleaned = str(metric["description"]).strip()
        if cleaned:
            ossie_m["description"] = cleaned

    if metric_ossie_meta.get("ai_context"):
        ossie_m["ai_context"] = metric_ossie_meta["ai_context"]

    restored_ext = metric_ossie_meta.get("custom_extensions") or []
    if restored_ext:
        existing = list(ossie_m.get("nonportable_extensions") or [])
        ossie_m["nonportable_extensions"] = existing + list(restored_ext)

    return ossie_m, dataset_scoped


# ─────────────────────────────────────────────────────────────────────────────
# Ossie metadata helpers — store/restore Ossie fields in Honeydew metadata sections
# ─────────────────────────────────────────────────────────────────────────────


def _build_ossie_metadata(
    *,
    ai_context: Any = None,
    label: str | None = None,
    unique_keys: Any = None,
    custom_extensions: list | None = None,
    dataset_scoped: bool = False,
) -> dict[str, Any] | None:
    """Build a Honeydew metadata entry that stores Ossie-only fields for round-tripping."""
    items: list[dict[str, Any]] = []

    if ai_context is not None:
        val = ai_context if isinstance(ai_context, str) else json.dumps(ai_context)
        items.append({"name": "ai_context", "value": val})
    if label is not None:
        items.append({"name": "label", "value": label})
    if unique_keys:
        items.append({"name": "unique_keys", "value": json.dumps(unique_keys)})
    if custom_extensions:
        items.append({"name": "custom_extensions", "value": json.dumps(custom_extensions)})
    if dataset_scoped:
        items.append({"name": "dataset_scoped", "value": "true"})

    if not items:
        return None
    return {"name": _OSSIE_METADATA_SECTION, "metadata": items}


def _read_ossie_metadata(obj: dict[str, Any]) -> dict[str, Any]:
    """Read Ossie-preserved fields from a Honeydew object's 'ossie' metadata section."""
    for section in (obj.get("metadata") or []):
        if (section.get("name") or "") not in (
            _OSSIE_METADATA_SECTION,
            _LEGACY_OSSIE_METADATA_SECTION,
        ):
            continue
        result: dict[str, Any] = {}
        for item in (section.get("metadata") or []):
            key = item.get("name") or ""
            raw = item.get("value")
            if key == "ai_context":
                try:
                    result[key] = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    result[key] = raw
            elif key == "label":
                result[key] = raw
            elif key == "dataset_scoped":
                result[key] = str(raw).strip().lower() in ("true", "1", "yes")
            elif key in ("unique_keys", "custom_extensions"):
                try:
                    result[key] = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    warnings.warn(f"Could not parse Ossie metadata field '{key}': {raw!r}")
        return result
    return {}


def _get_honeydew_extension(obj: dict[str, Any]) -> dict[str, Any]:
    """Extract the HONEYDEW nonportable_extensions entry data from an Ossie object."""
    for ext in (obj.get("nonportable_extensions") or []):
        if ext.get("vendor_name") == HONEYDEW_VENDOR:
            data = ext.get("data") or {}
            return data if isinstance(data, dict) else {}
    return {}


# ─────────────────────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────────────────────


def _coerce_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _dump(data: Any) -> str:
    return yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)


def _check_safe_path(output_abs: str, rel_path: str) -> bool:
    """Return True iff the resolved path stays inside output_abs."""
    full = os.path.normpath(os.path.join(output_abs, rel_path))
    return full.startswith(output_abs + os.sep)


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bidirectional Ossie ↔ Honeydew semantic model converter"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p1 = sub.add_parser("ossie-to-honeydew", help="Convert Ossie YAML → Honeydew workspace")
    p1.add_argument("-i", "--input", required=True, help="Ossie YAML input file")
    p1.add_argument("-o", "--output", required=True, help="Output directory for Honeydew workspace")

    p2 = sub.add_parser("honeydew-to-ossie", help="Convert Honeydew workspace → Ossie YAML")
    p2.add_argument("-i", "--input", required=True, help="Honeydew workspace directory")
    p2.add_argument("-o", "--output", required=True, help="Ossie YAML output file")

    args = parser.parse_args()

    if args.command == "ossie-to-honeydew":
        with open(args.input, encoding="utf-8-sig") as f:
            ossie_yaml = f.read()
        try:
            files = convert_ossie_to_honeydew(ossie_yaml)
        except HoneydewConversionError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

        output_abs = os.path.abspath(args.output)
        for rel_path, content in files.items():
            if not _check_safe_path(output_abs, rel_path):
                print(f"Error: refusing to write outside output directory: {rel_path}", file=sys.stderr)
                sys.exit(1)
            full_path = os.path.normpath(os.path.join(output_abs, rel_path))
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            with open(full_path, "w", encoding="utf-8") as f:
                f.write(content)
        print(f"Wrote {len(files)} file(s) to {args.output}")

    elif args.command == "honeydew-to-ossie":
        try:
            ossie_yaml = convert_honeydew_to_ossie(args.input)
        except HoneydewConversionError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

        with open(args.output, "w", encoding="utf-8") as f:
            f.write(ossie_yaml)
        print(f"Converted {args.input} → {args.output}")


if __name__ == "__main__":
    main()
