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

"""Convert Ossie semantic model to GoodData declarative LDM."""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass
from typing import Any

from ossie_gooddata.datatype_mapping import ossie_to_gooddata_datatype
from ossie_gooddata.models import (
    GdAttribute,
    GdDataset,
    GdDataSourceTableId,
    GdDateInstance,
    GdDeclarativeModel,
    GdFact,
    GdGrain,
    GdGranularitiesFormatting,
    GdLabel,
    GdLdm,
    GdReference,
    GdReferenceIdentifier,
    GdReferenceSource,
    GdReferenceTarget,
)

# Regex to extract fact/label references from MAQL expressions
_MAQL_LABEL_RE = re.compile(r"\{label/([^.]+)\.([^}]+)\}")
_MAQL_FACT_RE = re.compile(r"\{fact/([^.]+)\.([^}]+)\}")


def ossie_to_gooddata(
    ossie_model: dict[str, Any],
    data_source_id: str = "default",
) -> GdDeclarativeModel:
    """Convert an Ossie semantic model dict to a GoodData declarative model.

    Args:
        ossie_model: Parsed Ossie YAML as a dict.
        data_source_id: GoodData data source ID to use for table references.

    Returns:
        GdDeclarativeModel ready to serialize and PUT to the declarative API.
    """
    datasets: list[GdDataset] = []
    date_instances: list[GdDateInstance] = []

    if not isinstance(ossie_model, dict):
        raise ValueError("Ossie input must be a mapping")
    if "semantic_model" in ossie_model:
        raise ValueError("Ossie model properties must be at the root; semantic_model wrappers are not supported")
    if "dialects" in ossie_model or "vendors" in ossie_model:
        raise ValueError("Root dialects and vendors are not supported by the Ossie spec")
    if not isinstance(ossie_model.get("name"), str) or not isinstance(ossie_model.get("datasets"), list):
        raise ValueError("Ossie input requires name and datasets at the root")

    sm = ossie_model
    relationships = _directed_relationships(sm)
    relationship_map = _build_relationship_map(relationships)
    # Index logical keys before emitting references to later datasets.
    target_info = _build_target_info(sm, relationships)

    for ds in sm.get("datasets", []):
        gd_ds, date_inst = _convert_ossie_dataset(
            ds, relationship_map, target_info, data_source_id,
        )
        if date_inst:
            date_instances.append(date_inst)
        else:
            datasets.append(gd_ds)

    return GdDeclarativeModel(ldm=GdLdm(datasets=datasets, date_instances=date_instances))


@dataclass
class _DatasetKeys:
    is_date: bool
    columns: dict[str, str]
    attributes: dict[str, str]
    by_column: dict[str, str]
    grain: list[str]

    def field_name(self, key: str) -> str:
        # As in Ossie's validator, the first declaration owns the folded
        # name. Only undeclared references can fall back to physical keys.
        folded = key.casefold()
        return next((name for name in self.columns if name.casefold() == folded), key)

    def attribute(self, name: str) -> str | None:
        name = self.field_name(name)
        # Older exports used physical keys. Never let a source column
        # on another field shadow a declared field with the same name.
        if name in self.columns:
            return self.attributes.get(name)
        return self.by_column.get(name)


def _build_target_info(
    sm: dict[str, Any], relationships: list[dict[str, Any]],
) -> dict[str, _DatasetKeys]:
    targets: dict[str, set[str]] = {}
    target_keys: dict[str, list[list[str]]] = {}
    for rel in relationships:
        to_columns = rel.get("to_columns", rel.get("from_columns", []))
        targets.setdefault(rel["to"], set()).update(to_columns)
        if rel.get("cardinality", "ManyToOne") in ("ManyToOne", "OneToOne"):
            target_keys.setdefault(rel["to"], []).append(to_columns)

    info = {}
    for ds in sm.get("datasets", []):
        ds_name = ds["name"]
        if _is_date_dataset(ds):
            info[ds_name] = _DatasetKeys(True, {}, {}, {}, [])
            continue
        fields = ds.get("fields", [])
        columns = {field["name"]: _get_source_column(field) for field in fields}
        keys = _DatasetKeys(False, columns, {}, {}, [])
        info[ds_name] = keys
        required = {keys.field_name(k) for k in targets.get(ds_name, set()).union(ds.get("primary_key", []))}
        for field in fields:
            name = field["name"]
            keys.columns[name] = _physical_column(field, keys.columns[name])
            src = keys.columns[name]
            if field.get("dimension") is not None or _detect_type_from_maql(field) == "attribute":
                if src in keys.by_column:
                    raise ValueError(
                        f"Dataset '{ds_name}': source column '{src}' maps to multiple attributes."
                    )
                keys.attributes[name] = keys.by_column[src] = f"attr.{ds_name}.{name}"
        # GoodData references and grain both require attributes. A key field
        # over a column that already has an attribute uses that attribute.
        for name in keys.columns:
            if name in required and name not in keys.attributes:
                src = keys.columns[name]
                keys.attributes[name] = keys.by_column.setdefault(src, f"attr.{ds_name}.{name}")
        grain_key = ds.get("primary_key") or []
        if not grain_key:
            # A many-to-one or one-to-one relationship joins on fields that
            # are unique in its target, so one such key can be the grain.
            candidates = {frozenset(map(keys.field_name, key)) for key in target_keys.get(ds_name, [])}
            if len(candidates) == 1:
                grain_key = target_keys[ds_name][0]
        grain = (keys.attribute(key) for key in grain_key)
        keys.grain = list(dict.fromkeys(attribute for attribute in grain if attribute is not None))
    return info


def _is_date_dataset(ds: dict[str, Any]) -> bool:
    gd_ext = _get_gooddata_extension(ds)
    if gd_ext and gd_ext.get("date_dimension"):
        return True
    return _is_legacy_date_dataset(ds, gd_ext)


def _is_legacy_date_dataset(
    ds: dict[str, Any],
    gd_ext: dict[str, Any] | None = None,
) -> bool:
    """Detect the converter's legacy all-explicit-time date-dataset shape."""
    fields = ds.get("fields", [])
    return bool(fields) and all(_has_explicit_time_role(f) for f in fields) and not gd_ext


def _directed_relationships(sm: dict[str, Any]) -> list[dict[str, Any]]:
    """Relationships, each written from the dataset that holds the reference.

    A GoodData reference is a column on the many side that points at the one
    side. ManyToOne is written that way already; OneToMany is declared from the
    one side, so its endpoints and column lists are swapped.
    """
    directed = []
    for rel in sm.get("relationships", []):
        if rel.get("cardinality") == "OneToMany":
            from_columns = rel.get("from_columns", [])
            directed.append(
                {
                    **rel,
                    "from": rel["to"],
                    "to": rel["from"],
                    "from_columns": rel.get("to_columns", from_columns),
                    "to_columns": from_columns,
                }
            )
        else:
            directed.append(rel)
    return directed


def _build_relationship_map(
    relationships: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Build a map of from_dataset_name -> list of relationship dicts."""
    rel_map: dict[str, list[dict[str, Any]]] = {}
    for rel in relationships:
        from_ds = rel["from"]
        rel_map.setdefault(from_ds, []).append(rel)
    return rel_map


def _convert_ossie_dataset(
    ds: dict[str, Any],
    relationship_map: dict[str, list[dict[str, Any]]],
    target_info: dict[str, _DatasetKeys],
    data_source_id: str,
) -> tuple[GdDataset, GdDateInstance | None]:
    """Convert an Ossie dataset to a GoodData dataset or date instance."""
    ds_name = ds["name"]
    source = ds.get("source", ds_name)
    if not isinstance(source, str):
        raise ValueError(f"Dataset {ds_name!r} requires a source string for GoodData export")

    # Check if this is a date dimension via nonportable_extensions
    gd_ext = _get_gooddata_extension(ds)
    if gd_ext and gd_ext.get("date_dimension"):
        return _placeholder_dataset(ds_name), _convert_to_date_instance(ds, gd_ext)

    # Preserve the legacy explicit-is_time heuristic for date datasets. The
    # general temporal datatype default does not imply this GoodData-specific
    # dataset kind.
    fields = ds.get("fields", [])
    if _is_legacy_date_dataset(ds, gd_ext):
        return _placeholder_dataset(ds_name), _convert_to_date_instance_from_fields(ds)

    # Regular dataset
    attributes: list[GdAttribute] = []
    facts: list[GdFact] = []

    keys = target_info[ds_name]
    for field_def in fields:
        if keys.attributes.get(field_def["name"]) == f"attr.{ds_name}.{field_def['name']}":
            attributes.append(_convert_to_attribute(field_def, ds_name))
        else:
            facts.append(_convert_to_fact(field_def, ds_name))

    grain = [GdGrain(id=attribute, type="attribute") for attribute in keys.grain]

    # Convert relationships from this dataset to GoodData references
    references = []
    for rel in relationship_map.get(ds_name, []):
        references.append(_convert_relationship(rel, target_info))

    # Build data source table reference from source string
    ds_table_id = _parse_source_to_table_id(source, data_source_id)

    return (
        GdDataset(
            id=ds_name,
            title=_get_title(ds),
            grain=grain,
            references=references,
            attributes=attributes,
            facts=facts,
            description=ds.get("description", ""),
            data_source_table_id=ds_table_id,
        ),
        None,
    )


def _convert_to_date_instance(ds: dict[str, Any], gd_ext: dict[str, Any]) -> GdDateInstance:
    """Convert an Ossie dataset with date_dimension extension to a GoodData date instance."""
    return GdDateInstance(
        id=ds["name"],
        title=_get_title(ds),
        description=ds.get("description", ""),
        granularities=gd_ext.get("granularities", ["DAY", "WEEK", "MONTH", "QUARTER", "YEAR"]),
        granularities_formatting=GdGranularitiesFormatting(),
    )


def _convert_to_date_instance_from_fields(ds: dict[str, Any]) -> GdDateInstance:
    """Convert an all-time-dimension Ossie dataset to a GoodData date instance."""
    return GdDateInstance(
        id=ds["name"],
        title=_get_title(ds),
        description=ds.get("description", ""),
        granularities=["DAY", "WEEK", "MONTH", "QUARTER", "YEAR"],
        granularities_formatting=GdGranularitiesFormatting(),
    )


def _convert_to_attribute(field_def: dict[str, Any], dataset_id: str) -> GdAttribute:
    """Convert an Ossie field (dimension) to a GoodData attribute."""
    field_name = field_def["name"]
    source_col = _physical_column(field_def, _get_source_column(field_def))
    attr_id = f"attr.{dataset_id}.{field_name}"

    # Check for label info in nonportable_extensions
    gd_ext = _get_gooddata_extension(field_def)
    labels: list[GdLabel] = []
    if gd_ext and "labels" in gd_ext:
        for lb_def in gd_ext["labels"]:
            labels.append(
                GdLabel(
                    id=lb_def["id"],
                    title=lb_def.get("title", lb_def["id"]),
                    source_column=lb_def.get("source_column", source_col),
                    value_type=lb_def.get("value_type", "TEXT"),
                )
            )

    return GdAttribute(
        id=attr_id,
        title=_get_title(field_def, fallback=field_name),
        source_column=source_col,
        description=field_def.get("description", ""),
        source_column_data_type=ossie_to_gooddata_datatype(
            field_def.get("datatype"),
            default="STRING",
            field_name=field_name,
            extension_type=gd_ext.get("source_column_data_type") if gd_ext else None,
        ),
        sort_column=gd_ext.get("sort_column") if gd_ext else None,
        sort_direction=gd_ext.get("sort_direction") if gd_ext else None,
        labels=labels,
    )


def _convert_to_fact(field_def: dict[str, Any], dataset_id: str) -> GdFact:
    """Convert an Ossie field (non-dimension) to a GoodData fact."""
    field_name = field_def["name"]
    source_col = _physical_column(field_def, _get_source_column(field_def))
    gd_ext = _get_gooddata_extension(field_def)

    return GdFact(
        id=f"fact.{dataset_id}.{field_name}",
        title=_get_title(field_def, fallback=field_name),
        source_column=source_col,
        description=field_def.get("description", ""),
        source_column_data_type=ossie_to_gooddata_datatype(
            field_def.get("datatype"),
            default="NUMERIC",
            field_name=field_name,
            extension_type=gd_ext.get("source_column_data_type") if gd_ext else None,
        ),
    )


def _get_source_column(field_def: dict[str, Any]) -> str:
    """Extract the source column name from an Ossie field's expression.

    The ANSI_SQL entry wins, then the portable top-level ``sql`` (OSSIE_SQL_2026).
    """
    expression = field_def.get("expression", {})
    for dialect_expr in expression.get("nonportable_dialects", []):
        if dialect_expr.get("dialect") == "ANSI_SQL":
            return dialect_expr["expression"]
    portable = expression.get("sql")
    if isinstance(portable, str) and portable:
        return portable
    return field_def["name"]


def _physical_column(field_def: dict[str, Any], sql: str) -> str:
    """Validate SQL but preserve native names and the no-SQL fallback."""
    if sql == field_def["name"]:
        expression = field_def.get("expression", {})
        dialects = expression.get("nonportable_dialects", [])
        if any(d.get("dialect") == "ANSI_SQL" for d in dialects):
            # Native GoodData names are stored verbatim beside a MAQL reference.
            if any(
                d.get("dialect") == "MAQL"
                and (_MAQL_LABEL_RE.fullmatch(d["expression"]) or _MAQL_FACT_RE.fullmatch(d["expression"]))
                for d in dialects
            ):
                return sql
        elif not isinstance(expression.get("sql"), str) or not expression["sql"]:
            return sql

    text = sql.strip()
    if re.fullmatch(r'"(?:[^"]|"")+"', text):
        return text[1:-1].replace('""', '"')
    if re.fullmatch(r"[^\W\d][\w$]*", text) and text.upper() not in {
        "NULL", "TRUE", "FALSE", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP",
        "CURRENT_USER", "CURRENT_CATALOG", "CURRENT_SCHEMA", "SESSION_USER", "SYSTEM_USER",
        "LOCALTIME", "LOCALTIMESTAMP", "USER",
    }:
        return text
    raise ValueError(
        f"Field '{field_def['name']}': GoodData sourceColumn requires a single column identifier, got {sql!r}"
    )


def _detect_type_from_maql(field_def: dict[str, Any]) -> str:
    """Detect whether a field is an attribute or fact from its MAQL expression."""
    for dialect_expr in field_def.get("expression", {}).get("nonportable_dialects", []):
        if dialect_expr.get("dialect") == "MAQL":
            expr = dialect_expr["expression"]
            if _MAQL_FACT_RE.search(expr):
                return "fact"
            if _MAQL_LABEL_RE.search(expr):
                return "attribute"
    return "fact"


def _get_gooddata_extension(obj: dict[str, Any]) -> dict[str, Any] | None:
    """Extract the GOODDATA custom extension data from an Ossie object."""
    for ext in obj.get("nonportable_extensions", []):
        if ext.get("vendor_name") == "GOODDATA":
            return ext.get("data", {})
    return None


def _get_title(obj: dict[str, Any], fallback: str = "") -> str:
    """Get a title from an Ossie object, preferring ai_context synonyms."""
    ctx = obj.get("ai_context")
    if isinstance(ctx, dict):
        synonyms = ctx.get("synonyms", [])
        if synonyms:
            return synonyms[0]
    return obj.get("description", "") or obj.get("name", "") or fallback


def _has_explicit_time_role(field_def: dict[str, Any]) -> bool:
    dim = field_def.get("dimension")
    return isinstance(dim, dict) and dim.get("is_time") is True


def _convert_relationship(
    rel: dict[str, Any],
    target_info: dict[str, _DatasetKeys],
) -> GdReference:
    to_ds = rel["to"]
    from_columns: list[str] = rel.get("from_columns", [])
    to_columns: list[str] = rel.get("to_columns", from_columns)

    target_meta = target_info.get(to_ds)
    source = target_info[rel["from"]]
    sources: list[GdReferenceSource] = []
    for from_col, to_col in zip(from_columns, to_columns):
        if target_meta and target_meta.is_date:
            target = GdReferenceTarget(id=to_ds, type="date")
        else:
            attr_id = target_meta.attribute(to_col) if target_meta else None
            if attr_id is None:
                raise ValueError(
                    f"Relationship '{rel.get('name', from_col)}': target column "
                    f"'{to_col}' not found as a field of dataset '{to_ds}'."
                )
            target = GdReferenceTarget(id=attr_id, type="attribute")
        column = source.columns.get(source.field_name(from_col), from_col)
        sources.append(GdReferenceSource(column=column, target=target))

    targets = [item.target.id for item in sources if item.target.type == "attribute"]
    if targets and set(targets) != set(target_meta.grain):
        warnings.warn(
            f"Relationship '{rel.get('name', to_ds)}' joins on {targets}, but GoodData references "
            f"point at the grain of '{to_ds}', which is {target_meta.grain or 'empty'}.",
            stacklevel=2,
        )

    return GdReference(
        identifier=GdReferenceIdentifier(id=to_ds, type="dataset"),
        sources=sources,
        multivalue=_is_multivalue(rel),
    )


def _is_multivalue(rel: dict[str, Any]) -> bool:
    gd_ext = _get_gooddata_extension(rel)
    return bool(gd_ext and gd_ext.get("multivalue"))


def _parse_source_to_table_id(source: str, data_source_id: str) -> GdDataSourceTableId:
    """Parse an Ossie source string into a GoodData DataSourceTableId."""
    parts = source.split(".")
    if len(parts) >= 3:
        # source_id.schema.table or more
        return GdDataSourceTableId(
            id=parts[-1],
            data_source_id=parts[0],
            path=parts[1:],
        )
    if len(parts) == 2:
        return GdDataSourceTableId(
            id=parts[-1],
            data_source_id=parts[0],
            path=[parts[-1]],
        )
    return GdDataSourceTableId(
        id=source,
        data_source_id=data_source_id,
    )


def _placeholder_dataset(name: str) -> GdDataset:
    """Return an empty placeholder — only used as first element of the tuple when returning a date instance."""
    return GdDataset(id=name, title=name)
