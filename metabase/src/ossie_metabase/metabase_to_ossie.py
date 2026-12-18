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

"""Metabase Representation Format / bundle → Apache Ossie."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._common import (
    OSSIE_VERSION,
    ConversionError,
    clean_text,
    dump_yaml,
    expression_block,
    metabase_extension,
    portable_sql,
    qualify_aggregate_sql,
    slug_dataset_name,
    source_for,
    table_ref_parts,
)
from .issues import IssueLog, IssueType
from .load import SemanticBundle, load_input
from .mbql import (
    AggregateFailure,
    extract_native_sql,
    extract_simple_aggregate_from_mbql,
)
from .types import (
    field_extension_payload,
    is_foreign_key,
    is_primary_key,
    is_time_field,
    ossie_datatype,
)


def metabase_to_ossie(
    path: str | Path,
    *,
    model_name: str | None = None,
) -> tuple[str, IssueLog]:
    """Convert a Metabase input path to Ossie YAML text and an issue log."""
    bundle = load_input(path)
    document, issues = bundle_to_ossie(bundle, model_name=model_name)
    return dump_yaml(document), issues


def bundle_to_ossie(
    bundle: SemanticBundle,
    *,
    model_name: str | None = None,
) -> tuple[dict[str, Any], IssueLog]:
    issues = IssueLog()
    for origin, reason in bundle.skipped:
        issues.add(IssueType.ENTITY_SKIPPED, origin, reason)

    datasets_by_key: dict[tuple[str | None, str | None, str], dict[str, Any]] = {}
    dataset_name_by_key: dict[tuple[str | None, str | None, str], str] = {}

    for table in bundle.tables:
        db = table.get("db_id") or bundle.database
        schema = table.get("schema")
        name = table.get("name")
        if not name:
            issues.add(IssueType.ENTITY_SKIPPED, "<table>", "table missing name")
            continue
        key = (None if db is None else str(db), None if schema in (None, "null") else str(schema), str(name))
        ds_name = slug_dataset_name(str(name), key[1])
        dataset_name_by_key[key] = ds_name
        dataset: dict[str, Any] = {
            "name": ds_name,
            "source": source_for(key[0], key[1], str(name)),
            "fields": [],
        }
        description = clean_text(table.get("description"))
        if description:
            dataset["description"] = description
        display = clean_text(table.get("display_name"))
        ext: dict[str, Any] = {"entity": "table"}
        if table.get("entity_id"):
            ext["entity_id"] = table["entity_id"]
        if display:
            ext["display_name"] = display
        if db:
            ext["database"] = db
        if schema not in (None, "null"):
            ext["schema"] = schema
        dataset["nonportable_extensions"] = [metabase_extension(ext)]
        datasets_by_key[key] = dataset

    for field in bundle.fields:
        db, schema, table, _fname = _field_table_key(field)
        if table is None:
            issues.add(
                IssueType.ENTITY_SKIPPED,
                str(field.get("name") or "<field>"),
                "field missing table_id",
            )
            continue
        key = (db, schema, table)
        dataset = datasets_by_key.get(key)
        if dataset is None:
            ds_name = slug_dataset_name(table, schema)
            dataset = {
                "name": ds_name,
                "source": source_for(db, schema, table),
                "fields": [],
                "nonportable_extensions": [
                    metabase_extension(
                        {
                            "entity": "table",
                            "inferred_from_field": True,
                            "database": db,
                            "schema": schema,
                        }
                    )
                ],
            }
            datasets_by_key[key] = dataset
            dataset_name_by_key[key] = ds_name

        ossie_field = _convert_field(field, issues)
        if ossie_field is None:
            continue
        dataset["fields"].append(ossie_field)

    for key, dataset in datasets_by_key.items():
        pk_fields = [
            f["name"]
            for f in dataset["fields"]
            if _field_is_pk_marked(f)
        ]
        if pk_fields:
            dataset["primary_key"] = pk_fields

    relationships: list[dict[str, Any]] = []
    for field in bundle.fields:
        rel = _relationship_from_fk(field, dataset_name_by_key, issues)
        if rel:
            relationships.append(rel)

    metrics: list[dict[str, Any]] = []
    for measure in bundle.measures:
        metric = _convert_measure(measure, dataset_name_by_key, issues)
        if metric:
            ds_name = metric.pop("_dataset", None)
            if ds_name and ds_name in {d["name"] for d in datasets_by_key.values()}:
                for dataset in datasets_by_key.values():
                    if dataset["name"] == ds_name:
                        dataset.setdefault("metrics", []).append(metric)
                        break
            else:
                metrics.append(metric)

    for card in bundle.metrics:
        metric = _convert_metric_card(card, dataset_name_by_key, issues)
        if metric:
            ds_name = metric.pop("_dataset", None)
            if ds_name:
                expr = metric.get("expression")
                sql = portable_sql(expr)
                if sql:
                    metric["expression"] = expression_block(
                        qualify_aggregate_sql(sql, ds_name)
                    )
            metrics.append(metric)

    for model_card in bundle.models:
        issues.add(
            IssueType.ENTITY_SKIPPED,
            str(model_card.get("name") or "<model>"),
            "Card type model is recorded only; SQL/MBQL model bodies are out of scope for v1",
        )

    if not datasets_by_key:
        raise ConversionError(
            "no tables/fields found to convert; provide Representation Format "
            "YAML with Table/Field entities or a compact bundle with tables"
        )

    name = model_name or bundle.name or bundle.database or "metabase_model"
    inferred_db = bundle.database
    if not inferred_db and datasets_by_key:
        inferred_db = next(iter(datasets_by_key))[0]

    document: dict[str, Any] = {
        "version": OSSIE_VERSION,
        "name": str(name).replace(" ", "_").lower(),
        "datasets": list(datasets_by_key.values()),
    }
    if relationships:
        document["relationships"] = relationships
    if metrics:
        document["metrics"] = metrics
    ext_data: dict[str, Any] = {"source_path": bundle.source_path}
    if inferred_db:
        ext_data["database"] = inferred_db
    document["nonportable_extensions"] = [metabase_extension(ext_data)]
    return document, issues


def _field_table_key(
    field: dict[str, Any],
) -> tuple[str | None, str | None, str | None, str | None]:
    table_id = field.get("table_id")
    if isinstance(table_id, list) and len(table_id) >= 3:
        db, schema, table = table_ref_parts(table_id)
        return db, schema, table, field.get("name")
    return None, None, None, field.get("name")


def _convert_field(
    field: dict[str, Any], issues: IssueLog
) -> dict[str, Any] | None:
    name = field.get("name")
    if not name:
        issues.add(IssueType.ENTITY_SKIPPED, "<field>", "field missing name")
        return None

    base_type = field.get("base_type")
    effective = field.get("effective_type")
    semantic = field.get("semantic_type")
    datatype = ossie_datatype(
        None if base_type is None else str(base_type),
        None if effective is None else str(effective),
    )

    ossie_field: dict[str, Any] = {
        "name": str(name),
        "expression": expression_block(str(name)),
    }
    description = clean_text(field.get("description"))
    if description:
        ossie_field["description"] = description
    if datatype:
        ossie_field["datatype"] = datatype

    time = is_time_field(
        None if base_type is None else str(base_type),
        None if semantic is None else str(semantic),
        None if effective is None else str(effective),
    )
    ossie_field["dimension"] = {"is_time": time}

    ext = field_extension_payload(field)
    if is_primary_key(None if semantic is None else str(semantic)):
        ext["is_primary_key"] = True
    if is_foreign_key(None if semantic is None else str(semantic)):
        ext["is_foreign_key"] = True
        if field.get("fk_target_field_id") is not None:
            ext["fk_target_field_id"] = field["fk_target_field_id"]

    ossie_field["nonportable_extensions"] = [metabase_extension(ext)]
    return ossie_field


def _field_is_pk_marked(ossie_field: dict[str, Any]) -> bool:
    for ext in ossie_field.get("nonportable_extensions") or []:
        if ext.get("vendor_name") == "METABASE":
            data = ext.get("data") or {}
            if data.get("is_primary_key"):
                return True
            if data.get("semantic_type") in {"type/PK", "type/EntityKey"}:
                return True
    return False


def _relationship_from_fk(
    field: dict[str, Any],
    dataset_name_by_key: dict[tuple[str | None, str | None, str], str],
    issues: IssueLog,
) -> dict[str, Any] | None:
    semantic = field.get("semantic_type")
    if not is_foreign_key(None if semantic is None else str(semantic)):
        return None
    target = field.get("fk_target_field_id")
    if not isinstance(target, list) or len(target) < 4:
        issues.add(
            IssueType.PARTIAL_MAPPING,
            str(field.get("name") or "<fk>"),
            "FK without fk_target_field_id; no relationship emitted",
        )
        return None

    from_db, from_schema, from_table, _ = _field_table_key(field)
    to_db = None if target[0] is None else str(target[0])
    to_schema = None if target[1] in (None, "null") else str(target[1])
    to_table = str(target[2])
    to_field = str(target[3])
    from_key = (from_db, from_schema, from_table) if from_table else None
    to_key = (to_db, to_schema, to_table)

    if not from_key or from_key not in dataset_name_by_key or to_key not in dataset_name_by_key:
        issues.add(
            IssueType.PARTIAL_MAPPING,
            str(field.get("name") or "<fk>"),
            "FK endpoints not both present as datasets; relationship skipped",
        )
        return None

    from_ds = dataset_name_by_key[from_key]
    to_ds = dataset_name_by_key[to_key]
    fname = str(field.get("name"))
    return {
        "name": f"{from_ds}_to_{to_ds}_via_{fname}".lower(),
        "from": from_ds,
        "to": to_ds,
        "cardinality": "ManyToOne",
        "from_columns": [fname],
        "to_columns": [to_field],
        "nonportable_extensions": [
            metabase_extension(
                {
                    "entity": "fk",
                    "fk_target_field_id": target,
                }
            )
        ],
    }


def _convert_measure(
    measure: dict[str, Any],
    dataset_name_by_key: dict[tuple[str | None, str | None, str], str],
    issues: IssueLog,
) -> dict[str, Any] | None:
    name = measure.get("name") or "<measure>"
    definition = measure.get("definition")
    if not isinstance(definition, dict):
        issues.add(
            IssueType.MEASURE_NOT_CONVERTIBLE,
            str(name),
            "measure missing definition",
        )
        return None

    result = extract_simple_aggregate_from_mbql(definition)
    if isinstance(result, AggregateFailure):
        issues.add(
            IssueType.MEASURE_NOT_CONVERTIBLE,
            str(name),
            f"{result.reason}; raw definition kept only in the issue log, not as an Ossie metric",
        )
        return None

    return _metric_from_aggregate(
        name=str(name),
        aggregate_sql=result.sql,
        description=clean_text(measure.get("description")),
        entity="measure",
        entity_id=measure.get("entity_id"),
        table_id=measure.get("table_id"),
        dataset_name_by_key=dataset_name_by_key,
        extra={
            "op": result.op,
            "field_name": result.field_name,
            "creator_id": measure.get("creator_id"),
        },
    )


def _convert_metric_card(
    card: dict[str, Any],
    dataset_name_by_key: dict[tuple[str | None, str | None, str], str],
    issues: IssueLog,
) -> dict[str, Any] | None:
    name = card.get("name") or "<metric>"
    query = card.get("dataset_query")
    if not isinstance(query, dict):
        issues.add(
            IssueType.METRIC_NOT_CONVERTIBLE,
            str(name),
            "metric card missing dataset_query",
        )
        return None

    card_ext = {
        "entity_id": card.get("entity_id"),
        "database_id": card.get("database_id"),
        "creator_id": card.get("creator_id"),
        "collection_id": card.get("collection_id"),
    }

    native = extract_native_sql(query)
    if not isinstance(native, AggregateFailure):
        return {
            "name": _metric_name(str(name)),
            "expression": expression_block(native),
            "description": clean_text(card.get("description")),
            "nonportable_extensions": [
                metabase_extension(
                    {
                        "entity": "metric",
                        "query_kind": "native",
                        **{k: v for k, v in card_ext.items() if v is not None},
                    }
                )
            ],
        }

    result = extract_simple_aggregate_from_mbql(query)
    if isinstance(result, AggregateFailure):
        issues.add(
            IssueType.METRIC_NOT_CONVERTIBLE,
            str(name),
            f"{result.reason}; native also unavailable ({native.reason})",
        )
        return None

    return _metric_from_aggregate(
        name=str(name),
        aggregate_sql=result.sql,
        description=clean_text(card.get("description")),
        entity="metric",
        entity_id=card.get("entity_id"),
        table_id=_table_id_from_aggregate(result.source_table),
        dataset_name_by_key=dataset_name_by_key,
        extra={
            "op": result.op,
            "field_name": result.field_name,
            **{k: v for k, v in card_ext.items() if v is not None and k != "entity_id"},
        },
    )


def _table_id_from_aggregate(
    source_table: tuple[str | None, str | None, str | None] | None,
) -> list[Any] | None:
    if not source_table or source_table[2] is None:
        return None
    return [source_table[0], source_table[1], source_table[2]]


def _metric_from_aggregate(
    *,
    name: str,
    aggregate_sql: str,
    description: str | None,
    entity: str,
    entity_id: Any,
    table_id: Any,
    dataset_name_by_key: dict[tuple[str | None, str | None, str], str],
    extra: dict[str, Any],
) -> dict[str, Any]:
    metric: dict[str, Any] = {
        "name": _metric_name(name),
        "expression": expression_block(aggregate_sql),
        "nonportable_extensions": [
            metabase_extension(
                {
                    "entity": entity,
                    "entity_id": entity_id,
                    "table_id": table_id,
                    **{k: v for k, v in extra.items() if v is not None},
                }
            )
        ],
    }
    if description:
        metric["description"] = description
    ds = _dataset_for_table_id(table_id, dataset_name_by_key)
    if ds:
        metric["_dataset"] = ds
    return metric


def _dataset_for_table_id(
    table_id: Any,
    dataset_name_by_key: dict[tuple[str | None, str | None, str], str],
) -> str | None:
    db, schema, table = table_ref_parts(table_id)
    if table is None:
        return None
    return dataset_name_by_key.get((db, schema, table))


def _metric_name(name: str) -> str:
    return name.strip().replace(" ", "_").lower()
