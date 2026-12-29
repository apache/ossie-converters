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

"""Import: one Fabric semantic view (one or more YAML files) -> one Apache Ossie model.

A semantic view declares no columns: Fabric reads them from the lakehouse tables. Ossie
relationships and keys name fields, so every column the view uses (in a relationship or
a DAX metric) becomes a field whose expression is that column. A relationship's `to`
column must hold unique values for Fabric to publish the view, so it becomes the `to`
dataset's primary key (or one of its unique keys when several columns are used).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from .issues import ConversionError, ConversionResult
from .model import (
    DATATYPES,
    DIALECTS_KEY,
    FABRIC_VERSION,
    OSSIE_SQL,
    OSSIE_VERSION,
    dax_aggregate,
    dax_column_references,
    dax_of,
    dax_only_table,
    dax_table_references,
    expression_entries,
    sql_for,
    sql_identifier,
    sql_references,
)

_ROOT = {"version", "name", "description", "ai_context", "datasets", "relationships", "metrics", "custom_extensions", "nonportable_extensions"}
_DATASET = {"name", "source", "description", "primary_key", "unique_keys", "fields", "ai_context", "custom_extensions", "nonportable_extensions"}
_RELATIONSHIP = {"name", "from", "to", "from_columns", "to_columns", "ai_context", "custom_extensions", "nonportable_extensions"}
_METRIC = {"name", "expression", "description", "datatype", "ai_context", "custom_extensions", "nonportable_extensions"}
_FIELD = {"name", "expression", "dimension", "label", "description", "datatype", "ai_context", "custom_extensions", "nonportable_extensions"}


def fabric_to_ossie(documents: dict | Iterable[dict], name: str | None = None) -> ConversionResult:
    """Convert a Fabric semantic view to one Ossie document.

    ``documents`` is one parsed YAML file or several (a view may be split across files;
    Fabric merges them on publish). ``name`` overrides the model name; Fabric itself
    names the view after its folder and ignores the YAML ``name``. Fabric writes dialect
    entries under ``dialects``; the Ossie document holds them under
    ``nonportable_dialects``, and an ``OSSIE_SQL_2026`` entry becomes the portable ``sql``.
    """
    dialects_key = DIALECTS_KEY
    docs = [documents] if isinstance(documents, dict) else list(documents)
    if not docs:
        raise ConversionError("no semantic view documents were given")
    result = ConversionResult({})
    merged = _merge(docs, result)
    out = result.document
    out["version"] = OSSIE_VERSION
    out["name"] = name or merged["name"]
    if "description" in merged:
        out["description"] = merged["description"]
    if merged.get("ai_context") is not None:
        out["ai_context"] = merged["ai_context"]

    datasets: dict[str, dict] = {}
    for raw in merged["datasets"]:
        ds = _dataset(raw, result, dialects_key)
        if ds is None:
            continue
        if ds["name"] in datasets:
            result.add("duplicate_dataset", f"dataset '{ds['name']}'", "declared twice; the first declaration is kept")
            continue
        datasets[ds["name"]] = ds

    def dataset_for(table: str, where: str) -> dict:
        if table not in datasets:
            # Fabric resolves an undeclared dataset as a table in the dbo schema.
            datasets[table] = {"name": table, "source": f"dbo.{table}"}
            result.add("dataset_inferred", where, f"dataset '{table}' is not declared; read as table dbo.{table}, as Fabric does")
        return datasets[table]

    relationships = []
    keys: dict[str, list[str]] = {}
    for raw in merged["relationships"]:
        rel = _relationship(raw, result)
        if rel is None:
            continue
        where = f"relationship '{rel['name']}'"
        source, target = dataset_for(rel["from"], where), dataset_for(rel["to"], where)
        for column in rel["from_columns"]:
            _field(source, column)
        for column in rel["to_columns"]:
            _field(target, column)
        if len(rel["to_columns"]) == 1 and rel["to_columns"][0] not in keys.setdefault(target["name"], []):
            keys[target["name"]].append(rel["to_columns"][0])
        relationships.append(rel)

    for ds_name, columns in keys.items():
        ds = datasets[ds_name]
        declared = [ds.get("primary_key") or []] + list(ds.get("unique_keys") or [])
        new = [c for c in columns if [c] not in declared]
        if not new:
            continue
        if "primary_key" not in ds and len(columns) == 1:
            ds["primary_key"] = [new[0]]
            continue
        if "primary_key" not in ds and len(new) > 1:
            result.add("several_to_columns", f"dataset '{ds_name}'",
                       f"relationships point at {len(new)} different columns ({', '.join(new)}); "
                       "each is written as a unique key, none as the primary key")
        ds.setdefault("unique_keys", []).extend([c] for c in new)

    metrics = []
    for raw in merged["metrics"]:
        metric = _metric(raw, result, dialects_key)
        if metric is None:
            continue
        where = f"metric '{metric['name']}'"
        dax = dax_of(metric["expression"])
        if dax is None:
            result.add("metric_without_dax", where, "has no DAX expression, so Fabric does not publish it; kept as written")
        else:
            for table, column in dax_column_references(dax):
                _field(dataset_for(table, where), column)
            for table in dax_table_references(dax):
                dataset_for(table, where)
        metrics.append((metric, dax))

    model_metrics = []
    for metric, dax in metrics:
        if "sql" in metric["expression"]:
            home = _sql_scope(metric, dax, datasets, dialects_key, result)
        else:
            home = None if dax is None else _dataset_scope(metric, dax, datasets, dialects_key)
        if home is None:
            model_metrics.append(metric)
        else:
            datasets[home].setdefault("metrics", []).append(metric)

    out["datasets"] = [_ordered(ds, _DATASET_ORDER) for ds in datasets.values()]
    if not out["datasets"]:
        raise ConversionError("the semantic view declares no dataset and uses none")
    if relationships:
        out["relationships"] = relationships
    if model_metrics:
        out["metrics"] = model_metrics
    if merged.get("extensions"):
        out["nonportable_extensions"] = merged["extensions"]
    return result


_DATASET_ORDER = ("name", "source", "primary_key", "unique_keys", "description", "ai_context", "fields", "metrics", "nonportable_extensions")


def _ordered(obj: dict, order: tuple[str, ...]) -> dict:
    return {k: obj[k] for k in order if k in obj}


# --------------------------------------------------------------------------- merging


def _merge(docs: list[dict], result: ConversionResult) -> dict:
    merged: dict[str, Any] = {"datasets": [], "relationships": [], "metrics": [], "extensions": []}
    for index, doc in enumerate(docs):
        where = "model" if len(docs) == 1 else f"file {index + 1}"
        if not isinstance(doc, dict):
            raise ConversionError(f"{where}: a semantic view file must be a mapping")
        if "semantic_model" in doc:
            raise ConversionError(f"{where}: this is an Ossie 0.1 document, not a Fabric semantic view")
        version = doc.get("version")
        if version is None or not isinstance(doc.get("name"), str) or not doc["name"]:
            raise ConversionError(f"{where}: every semantic view file needs `version` and `name`")
        if str(version) != FABRIC_VERSION:
            result.add("unexpected_version", where, f"version {version!r} is not {FABRIC_VERSION}, the version Fabric reads; read as {FABRIC_VERSION}")
        _unknown(doc, _ROOT, where, result)
        merged.setdefault("name", doc["name"])
        if "description" in doc:
            if "description" in merged and merged["description"] != doc["description"]:
                raise ConversionError("the files have different top-level descriptions; Fabric refuses to publish such a view")
            merged["description"] = doc["description"]
        context = doc.get("ai_context")
        if context is not None and merged.setdefault("ai_context", context) != context:
            result.add("conflicting_ai_context", where,
                       "its top-level ai_context differs from that of an earlier file; the first one is kept, this one is not converted")
        merged["extensions"].extend(_extensions(doc, where, result))
        for key in ("datasets", "relationships", "metrics"):
            items = doc.get(key)
            if items is None:
                continue
            if not isinstance(items, list):
                raise ConversionError(f"{where}: `{key}` must be a list")
            merged[key].extend(items)
    return merged


def _unknown(obj: dict, known: set[str], where: str, result: ConversionResult) -> None:
    extra = sorted(set(obj) - known)
    if extra:
        result.add("unknown_property", where, f"{', '.join(extra)} is not a semantic view property; not converted")


def _extensions(obj: dict, where: str, result: ConversionResult) -> list[dict]:
    """`custom_extensions` (data as a JSON string) as Ossie `nonportable_extensions` (data as an object)."""
    out = []
    for key in ("custom_extensions", "nonportable_extensions"):
        for entry in obj.get(key) or []:
            if not isinstance(entry, dict) or not entry.get("vendor_name"):
                result.add("malformed_extension", where, f"an entry under {key} has no vendor_name; not converted")
                continue
            data = entry.get("data")
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except ValueError:
                    data = None
            if not isinstance(data, dict):
                result.add("extension_data_not_object", where,
                           f"{entry['vendor_name']} extension data is not a JSON object; kept under the key 'value'")
                data = {"value": entry.get("data")}
            out.append({"vendor_name": entry["vendor_name"], "data": data})
    return out


# ------------------------------------------------------------------------ constructs


def _dataset(raw: Any, result: ConversionResult, key: str) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("name") or not raw.get("source"):
        result.add("malformed_dataset", "model", "a dataset without `name` or `source` was skipped")
        return None
    where = f"dataset '{raw['name']}'"
    _unknown(raw, _DATASET, where, result)
    ds: dict[str, Any] = {"name": raw["name"], "source": raw["source"]}
    for prop in ("description", "ai_context", "primary_key", "unique_keys"):
        if raw.get(prop) is not None:
            ds[prop] = raw[prop]
    fields = [f for f in (_declared_field(f, where, result, key) for f in raw.get("fields") or []) if f]
    if fields:
        ds["fields"] = fields
    extensions = _extensions(raw, where, result)
    if extensions:
        ds["nonportable_extensions"] = extensions
    return ds


def _declared_field(raw: Any, where: str, result: ConversionResult, key: str) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("name") or not isinstance(raw.get("expression"), dict):
        result.add("malformed_field", where, "a field without `name` or `expression` was skipped")
        return None
    fwhere = f"{where} field '{raw['name']}'"
    _unknown(raw, _FIELD, fwhere, result)
    field = {k: raw[k] for k in ("name", "dimension", "label", "description", "datatype", "ai_context") if raw.get(k) is not None}
    field["expression"] = _expression(raw["expression"], key)
    extensions = _extensions(raw, fwhere, result)
    if extensions:
        field["nonportable_extensions"] = extensions
    return _ordered(field, ("name", "expression", "dimension", "label", "description", "datatype", "ai_context", "nonportable_extensions"))


def _field(ds: dict, column: str) -> None:
    fields = ds.setdefault("fields", [])
    if not any(f["name"] == column for f in fields):
        fields.append({"name": column, "expression": {"sql": sql_identifier(column)}})


def _relationship(raw: Any, result: ConversionResult) -> dict | None:
    required = ("name", "from", "to", "from_columns", "to_columns")
    if not isinstance(raw, dict) or any(not raw.get(k) for k in required):
        result.add("malformed_relationship", "model", "a relationship without " + ", ".join(required) + " was skipped")
        return None
    where = f"relationship '{raw['name']}'"
    _unknown(raw, _RELATIONSHIP, where, result)
    from_columns, to_columns = list(raw["from_columns"]), list(raw["to_columns"])
    if len(from_columns) != len(to_columns):
        result.add("malformed_relationship", where, "from_columns and to_columns differ in length; skipped")
        return None
    if len(from_columns) != 1:
        result.add("composite_relationship", where, "Fabric publishes only one column per side; converted as written")
    rel = {"name": raw["name"], "from": raw["from"], "to": raw["to"], "from_columns": from_columns, "to_columns": to_columns}
    if raw.get("ai_context") is not None:
        rel["ai_context"] = raw["ai_context"]
    extensions = _extensions(raw, where, result)
    if extensions:
        rel["nonportable_extensions"] = extensions
    return rel


def _expression(raw: dict, key: str) -> dict:
    out: dict[str, Any] = {}
    entries = [{"dialect": str(e["dialect"]), "expression": str(e["expression"])} for e in expression_entries(raw) if e.get("dialect")]
    portable = [e for e in entries if e["dialect"] == "OSSIE_SQL_2026"]
    if isinstance(raw.get("sql"), str):
        out["sql"] = raw["sql"]
    elif portable:
        out["sql"] = portable[0]["expression"]
        entries = [e for e in entries if e is not portable[0]]
    if entries:
        out[key] = entries
    return out


def _metric(raw: Any, result: ConversionResult, key: str) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("name") or not isinstance(raw.get("expression"), dict):
        result.add("malformed_metric", "model", "a metric without `name` or `expression` was skipped")
        return None
    where = f"metric '{raw['name']}'"
    _unknown(raw, _METRIC, where, result)
    expression = _expression(raw["expression"], key)
    if not expression:
        result.add("malformed_metric", where, "its expression has no dialect entry; skipped")
        return None
    metric: dict[str, Any] = {"name": raw["name"], "expression": expression}
    if raw.get("description") is not None:
        metric["description"] = raw["description"]
    if raw.get("datatype") is not None:
        if raw["datatype"] in DATATYPES:
            metric["datatype"] = raw["datatype"]
        else:
            result.add("unknown_datatype", where, f"datatype {raw['datatype']!r} is not an Ossie data type; not converted")
    if raw.get("ai_context") is not None:
        metric["ai_context"] = raw["ai_context"]
    extensions = _extensions(raw, where, result)
    if extensions:
        metric["nonportable_extensions"] = extensions
    return metric


def _name_taken(metric: dict, ds: dict) -> bool:
    return metric["name"] in {f["name"] for f in ds.get("fields") or []} | {m["name"] for m in ds.get("metrics") or []}


def _sql_scope(metric: dict, dax: str | None, datasets: dict[str, dict], key: str, result: ConversionResult) -> str | None:
    """Place a metric that carries OSSIE_SQL_2026 where its names resolve.

    A view keeps every metric at its root, but Ossie wants `dataset.field` there and reads
    unqualified names only in a dataset's own metrics. Qualified SQL stays at the root.
    Unqualified SQL moves into the one dataset its DAX reads, when that dataset has all the
    fields it names. Otherwise no scope is right: the text is kept as an opaque dialect
    entry, not as portable `sql`, and reported. Returns the dataset's name, or None for the root.
    """
    expression = metric["expression"]
    references = sql_references(expression["sql"])
    if references and all(len(r) == 2 for r in references):
        targets = [(next((n for n in datasets if r[0].matches(n)), None), r[1]) for r in references]
        if all(name is not None for name, _ in targets):
            for name, column in targets:
                if not any(column.matches(f["name"]) for f in datasets[name].get("fields") or []):
                    _field(datasets[name], column.text)
            return None
    elif references is not None and all(len(r) == 1 for r in references):
        home = None if dax is None else dax_only_table(dax, datasets)
        if home is not None and not _name_taken(metric, datasets[home]):
            fields = [f["name"] for f in datasets[home].get("fields") or []]
            if all(any(r[0].matches(f) for f in fields) for r in references):
                return home
    entry = {"dialect": OSSIE_SQL, "expression": expression.pop("sql")}
    entries = expression.setdefault(key, [])
    if entry not in entries:
        entries.append(entry)
    result.add("sql_not_portable", f"metric '{metric['name']}'",
               "its OSSIE_SQL_2026 expression does not name every column as dataset.field, and no single dataset it belongs to "
               "can be told from its DAX; kept as an opaque dialect entry, not as portable sql")
    return None


def _dataset_scope(metric: dict, dax: str, datasets: dict[str, dict], key: str) -> str | None:
    """Move a single-table aggregation into its dataset, with the portable SQL beside the DAX.

    Returns the dataset's name, or None to keep the metric at the model root.
    """
    parsed = dax_aggregate(dax)
    if parsed is None:
        return None
    function, distinct, table, column = parsed
    ds = datasets[table]
    if _name_taken(metric, ds):
        return None
    reference = None if column is None else sql_identifier(column)
    expression = {"sql": sql_for(function, distinct, reference)}
    expression[key] = metric["expression"][key]
    metric["expression"] = expression
    return table

