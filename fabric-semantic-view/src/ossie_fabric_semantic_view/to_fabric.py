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

"""Export: one Apache Ossie model -> one Fabric semantic view YAML file.

The file holds only what Fabric publishes: datasets with `name`, `source` and
`description`; relationships with one column per side and one filter path between
any two datasets; metrics with a DAX expression. Everything else Fabric would omit
with a warning, or refuse, is left out of the file and reported as an issue.
"""

from __future__ import annotations

from typing import Any

from .issues import ConversionError, ConversionResult
from .model import (
    DAX,
    FABRIC_VERSION,
    OSSIE_VERSION,
    column_of_field,
    dax_column_references,
    dax_for,
    dax_of,
    dax_supports,
    portable_sql,
    quoted,
    split_source,
    sql_aggregate,
)

_OMITTED_DATASET = ("primary_key", "unique_keys", "ai_context", "nonportable_extensions")
_FIELD_DETAIL = ("dimension", "label", "display_name", "description", "ai_context", "extended_metadata", "nonportable_extensions")


def ossie_to_fabric(document: dict, name: str | None = None) -> ConversionResult:
    """Convert one flat Ossie ``0.3.0.dev0`` document to one Fabric semantic view document."""
    _check(document)
    result = ConversionResult({})
    out = result.document
    out["version"] = FABRIC_VERSION
    out["name"] = name or document["name"]
    if isinstance(document.get("description"), str):
        out["description"] = document["description"]
    _omitted(document, ("ai_context", "nonportable_extensions"), "model", result)

    datasets: dict[str, dict] = {}       # Ossie dataset name -> Ossie dataset, for those written
    columns: dict[str, dict[str, str | None]] = {}
    written = []
    for ds in document["datasets"]:
        fabric = _dataset(ds, result)
        if fabric is None:
            continue
        datasets[ds["name"]] = ds
        columns[ds["name"]] = {f["name"]: column_of_field(f) for f in ds.get("fields") or [] if isinstance(f, dict)}
        written.append(fabric)
    if not written:
        raise ConversionError("no dataset of the model can be written as a Fabric semantic view dataset")
    out["datasets"] = written

    relationships, unique_targets = _relationships(document.get("relationships") or [], datasets, columns, result)
    if relationships:
        out["relationships"] = relationships

    for ds in datasets.values():
        _dataset_keys(ds, unique_targets, result)

    metrics = _metrics(document, datasets, columns, result)
    if metrics:
        out["metrics"] = metrics
    _unused_fields(datasets, columns, relationships, metrics, result)
    return result


def _unused_fields(datasets, columns, relationships, metrics, result) -> None:
    """Report plain-column fields the view does not mention: a re-import cannot see them."""
    used = {(r["from"], r["from_columns"][0]) for r in relationships} | {(r["to"], r["to_columns"][0]) for r in relationships}
    for metric in metrics:
        used.update(dax_column_references(metric["expression"]["dialects"][0]["expression"]))
    for name in datasets:
        unused = [f for f, column in columns[name].items() if column is not None and (name, column) not in used]
        if unused:
            result.add("fields_not_in_view", f"dataset '{name}'",
                       f"field {', '.join(unused)}: a view declares no columns (Fabric reads every column of the table) "
                       "and no written relationship or metric uses these, so a re-import will not see them")


def _check(document: Any) -> None:
    if not isinstance(document, dict):
        raise ConversionError("an Ossie document must be a mapping")
    if "semantic_model" in document:
        raise ConversionError("legacy `semantic_model` wrapper; migrate to the flat 0.3.0.dev0 shape first")
    if document.get("version") != OSSIE_VERSION:
        raise ConversionError(f"expected Ossie version {OSSIE_VERSION}, found {document.get('version')!r}")
    if not isinstance(document.get("name"), str) or not document["name"]:
        raise ConversionError("the Ossie model has no name")
    if not isinstance(document.get("datasets"), list) or not document["datasets"]:
        raise ConversionError("the Ossie model has no datasets")


def _omitted(obj: dict, keys: tuple[str, ...], where: str, result: ConversionResult) -> None:
    present = [k for k in keys if obj.get(k) not in (None, [], {}, "")]
    if present:
        result.add("omitted", where, f"{', '.join(present)}: Fabric does not publish this; left out of the view")


# -------------------------------------------------------------------------- datasets


def _dataset(ds: Any, result: ConversionResult) -> dict | None:
    if not isinstance(ds, dict) or not ds.get("name") or not ds.get("source"):
        result.add("malformed_dataset", "model", "a dataset without `name` or `source` was skipped")
        return None
    where = f"dataset '{ds['name']}'"
    parts = split_source(ds["source"])
    if parts is None and not isinstance(ds["source"], str):
        result.add("unsupported_source", where, "its source is not a table reference this converter reads; the dataset is left out")
        return None
    if parts is None:
        result.add("query_source", where, "its source is a query; a semantic view reads lakehouse tables only, so the dataset is left out")
        return None
    shown = ds["source"] if isinstance(ds["source"], str) else ".".join(parts)
    if len(parts) == 1:
        source = f"dbo.{parts[0]}"
        result.add("source_schema_added", where, f"source {shown!r} has no schema; written as {source}, the schema Fabric assumes")
    elif len(parts) == 2:
        source = f"{parts[0]}.{parts[1]}"
    elif len(parts) == 3:
        source = f"{parts[1]}.{parts[2]}"
        result.add("source_catalog_dropped", where,
                   f"source {shown!r} names a catalog; written as {source}, since a view reads the tables of its own lakehouse")
    else:
        result.add("unsupported_source", where, f"source {shown!r} has more than three parts; the dataset is left out")
        return None
    fabric = {"name": ds["name"], "source": source}
    if isinstance(ds.get("description"), str):
        fabric["description"] = ds["description"]
    for field in ds.get("fields") or []:
        if not isinstance(field, dict) or not field.get("name"):
            continue
        fwhere = f"{where} field '{field['name']}'"
        if column_of_field(field) is None:
            result.add("computed_field", fwhere, "is not a plain column; a semantic view takes its columns from the table, so it is left out")
        else:
            _omitted(field, _FIELD_DETAIL, fwhere, result)
    _omitted(ds, ("ai_context", "nonportable_extensions"), where, result)
    return fabric


def _dataset_keys(ds: dict, unique_targets: set[tuple[str, str]], result: ConversionResult) -> None:
    """Report keys that no written relationship implies; a view cannot hold keys."""
    columns = {f["name"]: column_of_field(f) for f in ds.get("fields") or [] if isinstance(f, dict)}
    keys = [ds["primary_key"]] if ds.get("primary_key") else []
    keys += list(ds.get("unique_keys") or [])
    lost = []
    for key in keys:
        implied = len(key) == 1 and (ds["name"], columns.get(key[0])) in unique_targets
        text = "(" + ", ".join(key) + ")"
        if not implied and text not in lost:
            lost.append(text)
    if lost:
        result.add("key_not_kept", f"dataset '{ds['name']}'",
                   f"key {', '.join(lost)} is not the target of a written relationship, and a view holds no keys; left out")


# --------------------------------------------------------------------- relationships


def _relationships(items, datasets, columns, result):
    out = []
    unique_targets: set[tuple[str, str]] = set()
    parent: dict[str, str] = {name: name for name in datasets}

    def root(name: str) -> str:
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    names = set()
    for rel in items:
        if not isinstance(rel, dict) or not rel.get("name"):
            result.add("malformed_relationship", "model", "a relationship without a name was skipped")
            continue
        where = f"relationship '{rel['name']}'"
        source, target = rel.get("from"), rel.get("to")
        from_fields, to_fields = list(rel.get("from_columns") or []), list(rel.get("to_columns") or [])
        if source not in datasets or target not in datasets:
            result.add("dataset_not_written", where, "joins a dataset that is not in the view; left out")
            continue
        if len(from_fields) != 1 or len(to_fields) != 1:
            result.add("composite_relationship", where,
                       f"joins on {len(from_fields)} columns; a semantic view relates one column per side, so it is left out "
                       "(a single combined key column on both tables would make it fit)")
            continue
        cardinality = rel.get("cardinality", "ManyToOne")
        if cardinality == "OneToMany":
            source, target, from_fields, to_fields = target, source, to_fields, from_fields
        elif cardinality == "OneToOne":
            result.add("one_to_one", where, "is one-to-one; written from `from` (many side in Fabric) to `to`")
        from_column = columns[source].get(from_fields[0])
        to_column = columns[target].get(to_fields[0])
        if from_column is None or to_column is None:
            result.add("not_a_column", where, "a side is not a plain column field of its dataset; left out")
            continue
        if root(source) == root(target):
            result.add("second_filter_path", where,
                       "would add a second filter path between datasets already joined; every relationship in a view is active, "
                       "so only the first path is written")
            continue
        if rel["name"] in names:
            result.add("duplicate_name", where, "a relationship of this name is already written; left out")
            continue
        if not _declared_unique(datasets[target], to_fields[0]):
            result.add("to_side_not_unique", where,
                       f"'{to_fields[0]}' is not a declared single-column key of '{target}'; Fabric requires unique values on the `to` side")
        parent[root(source)] = root(target)
        names.add(rel["name"])
        unique_targets.add((target, to_column))
        out.append({"name": rel["name"], "from": source, "to": target, "from_columns": [from_column], "to_columns": [to_column]})
        _omitted(rel, ("ai_context", "nonportable_extensions"), where, result)
    return out, unique_targets


def _declared_unique(ds: dict, field: str) -> bool:
    keys = [ds.get("primary_key") or []] + list(ds.get("unique_keys") or [])
    return [field] in keys


# --------------------------------------------------------------------------- metrics


def _metrics(document, datasets, columns, result):
    candidates = []
    for ds_name, ds in datasets.items():
        for metric in ds.get("metrics") or []:
            candidates.append((metric, ds_name))
    for ds in document["datasets"]:
        if isinstance(ds, dict) and ds.get("name") not in datasets and ds.get("metrics"):
            for metric in ds["metrics"]:
                result.add("dataset_not_written", f"metric '{metric.get('name')}'", f"belongs to dataset '{ds.get('name')}', which is not in the view; left out")
    for metric in document.get("metrics") or []:
        candidates.append((metric, None))

    tables = {name.casefold() for name in datasets}
    taken: set[str] = set()
    out = []
    for metric, scope in candidates:
        if not isinstance(metric, dict) or not metric.get("name"):
            result.add("malformed_metric", "model", "a metric without a name was skipped")
            continue
        where = f"metric '{metric['name']}'"
        key = metric["name"].casefold()
        if key in tables:
            result.add("metric_name_clash", where, "has the name of a dataset; Fabric refuses it, so it is left out")
            continue
        if key in taken:
            result.add("metric_name_clash", where, "differs only in case from another metric (or repeats it); Fabric refuses it, so it is left out")
            continue
        dax, unsupported = dax_of(metric.get("expression")), None
        if dax is None:
            dax, unsupported = _translate(metric.get("expression"), scope, datasets, columns)
        if unsupported:
            result.add("unsupported_datatype", where, f"{unsupported}; left out")
            continue
        if dax is None:
            result.add("no_dax", where,
                       "has no DAX expression and its SQL is not a single aggregation this converter translates; Fabric publishes "
                       "only DAX metrics, so it is left out")
            continue
        taken.add(key)
        fabric: dict[str, Any] = {"name": metric["name"]}
        if isinstance(metric.get("description"), str):
            fabric["description"] = metric["description"]
        fabric["expression"] = {"dialects": [{"dialect": DAX, "expression": quoted(dax)}]}
        out.append(fabric)
        _omitted(metric, ("datatype", "display_name", "ai_context", "extended_metadata", "nonportable_extensions"), where, result)
    return out


def _translate(expression, scope, datasets, columns) -> tuple[str | None, str | None]:
    """(DAX, None), (None, why DAX has no equivalent for the field's data type) or (None, None)."""
    sql = portable_sql(expression)
    parsed = sql_aggregate(sql) if sql is not None else None
    if parsed is None:
        return None, None
    function, distinct, parts = parsed
    if parts is None:                          # COUNT(*)
        return (dax_for(function, distinct, scope, None) if scope else None), None
    table, name = scope, parts[-1]
    if scope is None:
        if len(parts) != 2 or parts[0] not in datasets:
            return None, None
        table = parts[0]
    elif len(parts) == 2 and parts[0] not in ("source", scope):
        return None, None
    physical = scope is not None and len(parts) == 2 and parts[0] == "source"
    column = name if physical else columns[table].get(name)
    if column is None:
        return None, None
    datatype = _datatype(datasets[table], name, physical)
    if not dax_supports(function, datatype):
        return None, f"{function} of the {datatype} field '{name}' has no equivalent DAX aggregation"
    return dax_for(function, distinct, table, column, datatype), None


def _datatype(ds: dict, name: str, physical: bool) -> str | None:
    """The data type declared for a field, or for the fields on a physical column when they agree."""
    fields = [f for f in ds.get("fields") or [] if isinstance(f, dict)]
    found = {f.get("datatype") for f in fields if (column_of_field(f) if physical else f.get("name")) == name}
    return found.pop() if len(found) == 1 else None
