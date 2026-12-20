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

"""Map an Ossie semantic model onto Unity Catalog catalogs, tables, and metric views."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from ossie_unity_catalog.errors import ConversionError, Result
from ossie_unity_catalog.names import (
    column_type,
    full_name,
    qualify_source,
    spark_expression,
    synonyms_of,
    type_json,
    uc_ident,
)
from ossie_unity_catalog.options import ConvertOptions
from ossie_unity_catalog.yaml_emit import dump_yaml

# Unity Catalog OSS metric views use Spark's YAML dialect, version 0.1.
# Databricks managed metric views use a different YAML version; that mapping
# lives in the databricks/ converter.
METRIC_VIEW_VERSION = "0.1"


def build_catalog(
    model: Mapping[str, Any], options: ConvertOptions, result: Result[Any]
) -> dict[str, Any]:
    """OpenAPI-conformant catalog, schema, table, metric-view, and tag payloads."""
    catalog_name = uc_ident(options.catalog)
    schema_name = uc_ident(options.schema or str(model["name"]))
    tables: list[dict[str, Any]] = []
    metric_views: list[dict[str, Any]] = []
    dataset_tables: dict[str, str] = {}

    for dataset in model["datasets"]:
        _reject_column_collisions(dataset)
        table, view, mapped = _dataset_objects(dataset, catalog_name, schema_name, options, result)
        if table is not None:
            tables.append(table)
        dataset_tables[str(dataset["name"])] = mapped
        if view is not None:
            metric_views.append(view)
            tables.append(view["table"])

    model_metrics = list(model.get("metrics") or [])
    if model_metrics:
        metric_views.append(
            _model_metric_view(model, model_metrics, catalog_name, schema_name, result)
        )
        tables.append(metric_views[-1]["table"])

    return {
        "catalog": {
            "name": catalog_name,
            "comment": model.get("description") or f"Ossie model {model['name']}",
            "properties": {
                "ossie.model": str(model["name"]),
                "ossie.version": str(model.get("version") or ""),
            },
        },
        "schema": {
            "name": schema_name,
            "catalog_name": catalog_name,
            "comment": model.get("description") or f"Ossie model {model['name']}",
            "properties": {"ossie.model": str(model["name"])},
        },
        "tables": tables,
        "metric_views": metric_views,
        "dataset_tables": dataset_tables,
    }


def _dataset_objects(
    dataset: Mapping[str, Any],
    catalog_name: str,
    schema_name: str,
    options: ConvertOptions,
    result: Result[Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    dataset_name = str(dataset["name"])
    source = str(dataset["source"])
    src_catalog, src_schema, src_table, is_sql = qualify_source(source, catalog_name, schema_name)
    table_name = uc_ident(dataset_name)
    columns = [
        _column(field, index, dataset_name, result)
        for index, field in enumerate(dataset.get("fields") or [])
    ]
    properties = _dataset_properties(dataset)

    table: dict[str, Any] | None = {
        "name": table_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "columns": columns,
        "comment": dataset.get("description") or dataset_name,
        "properties": properties,
    }
    mapped = source
    if is_sql:
        table["table_type"] = "VIEW"
        table["view_definition"] = source
        mapped = full_name(catalog_name, schema_name, table_name)
        result.warn(
            "VIEW_SOURCE",
            "dataset source is a SQL query; emitted as a VIEW payload",
            f"datasets[{dataset_name}]",
        )
    elif options.include_dataset_tables:
        table["table_type"] = "EXTERNAL"
        table["data_source_format"] = "PARQUET"
        mapped = full_name(catalog_name, schema_name, table_name)
        if options.storage_location:
            table["storage_location"] = options.storage_location.rstrip("/") + f"/{table_name}"
        else:
            result.warn(
                "STORAGE_LOCATION",
                "EXTERNAL table payload has no storage_location; set one before creating the table",
                f"datasets[{dataset_name}]",
            )
        if (src_catalog, src_schema, src_table) != (catalog_name, schema_name, table_name):
            properties["ossie.source_table"] = full_name(src_catalog, src_schema, src_table)
    else:
        table = None

    view = None
    metrics = list(dataset.get("metrics") or [])
    fields = list(dataset.get("fields") or [])
    if fields or metrics:
        view = _dataset_metric_view(dataset, table_name, catalog_name, schema_name, result)
    return table, view, mapped


def _reject_column_collisions(dataset: Mapping[str, Any]) -> None:
    seen: dict[str, str] = {}
    dataset_name = str(dataset["name"])
    for field in dataset.get("fields") or []:
        original = str(field["name"])
        column = uc_ident(original)
        previous = seen.get(column)
        if previous is not None and previous != original:
            raise ConversionError(
                f"dataset {dataset_name!r} fields {previous!r} and {original!r} "
                f"normalize to the same Unity Catalog column {column!r}"
            )
        seen[column] = original


def _dataset_properties(dataset: Mapping[str, Any]) -> dict[str, str]:
    properties = {
        "ossie.dataset": str(dataset["name"]),
        "ossie.source": str(dataset["source"]),
        "ossie.fields": json.dumps(_field_records(dataset), separators=(",", ":"), sort_keys=True),
    }
    if dataset.get("description"):
        properties["ossie.description"] = str(dataset["description"])
    if dataset.get("primary_key"):
        properties["ossie.primary_key"] = json.dumps(
            list(dataset["primary_key"]), separators=(",", ":")
        )
    if synonyms_of(dataset):
        properties["ossie.synonyms"] = ",".join(synonyms_of(dataset))
    return properties


def _field_records(dataset: Mapping[str, Any]) -> list[dict[str, Any]]:
    records = []
    for field in dataset.get("fields") or []:
        record: dict[str, Any] = {"name": str(field["name"])}
        if field.get("datatype"):
            record["datatype"] = field["datatype"]
        if field.get("description"):
            record["description"] = field["description"]
        if isinstance(field.get("expression"), Mapping):
            record["expression"] = field["expression"]
        if "display_name" in field and field["display_name"] is not None:
            record["display_name"] = field["display_name"]
        if isinstance(field.get("extended_metadata"), Mapping):
            record["extended_metadata"] = field["extended_metadata"]
        records.append(record)
    return records


def _column(
    field: Mapping[str, Any], index: int, dataset_name: str, result: Result[Any]
) -> dict[str, Any]:
    name = uc_ident(str(field["name"]))
    type_name, type_text, precision, scale = column_type(field.get("datatype"))
    if field.get("datatype") in {"Time", "Opaque"} or not field.get("datatype"):
        if not field.get("datatype"):
            result.warn(
                "UNKNOWN_TYPE",
                "field has no datatype; column emitted as STRING",
                f"datasets[{dataset_name}].fields[{field['name']}]",
            )
        elif field.get("datatype") == "Time":
            result.warn(
                "TIME_AS_STRING",
                "Ossie Time has no Unity Catalog column type; emitted as STRING",
                f"datasets[{dataset_name}].fields[{field['name']}]",
            )
    column: dict[str, Any] = {
        "name": name,
        "type_name": type_name,
        "type_text": type_text,
        "type_json": type_json(name, type_name, type_text),
        "position": index,
        "nullable": True,
        "comment": field.get("description") or str(field["name"]),
    }
    if precision is not None:
        column["type_precision"] = precision
        column["type_scale"] = scale
    chosen = spark_expression(field)
    sql = chosen[0] if chosen else None
    if sql and sql != field["name"] and sql != name:
        column["comment"] = (
            f"{column['comment']} Expression: {sql}"
            if column.get("comment")
            else f"Expression: {sql}"
        )
    return column


def _dataset_metric_view(
    dataset: Mapping[str, Any],
    table_name: str,
    catalog_name: str,
    schema_name: str,
    result: Result[Any],
) -> dict[str, Any]:
    dataset_name = str(dataset["name"])
    source = str(dataset["source"])
    dimensions = []
    comments: dict[str, str] = {}
    for field in dataset.get("fields") or []:
        chosen = spark_expression(field)
        if chosen is None:
            result.warn(
                "NONPORTABLE_EXPRESSION",
                "field has no SQL or Spark-runnable dialect; omitted from the metric view",
                f"datasets[{dataset_name}].fields[{field.get('name')}]",
            )
            continue
        item = {"name": str(field["name"]), "expr": chosen[0]}
        dimensions.append(item)
        if field.get("description"):
            comments[str(field["name"])] = str(field["description"])
    measures = []
    for metric in dataset.get("metrics") or []:
        chosen = spark_expression(metric)
        if chosen is None:
            result.warn(
                "METRIC_EXPRESSION",
                "metric has no SQL or Spark-runnable dialect; omitted from the metric view",
                f"datasets[{dataset_name}].metrics[{metric.get('name')}]",
            )
            continue
        measures.append({"name": str(metric["name"]), "expr": chosen[0]})
        if metric.get("description"):
            comments[str(metric["name"])] = str(metric["description"])
    yaml_body = {
        "version": METRIC_VIEW_VERSION,
        "source": source,
        "dimensions": dimensions,
        "measures": measures,
    }
    view_name = f"{table_name}_metrics"
    definition = dump_yaml(yaml_body)
    columns = [
        _view_column(item["name"], index, comments.get(item["name"]))
        for index, item in enumerate(dimensions + measures)
    ]
    properties = _dataset_properties(dataset)
    properties["ossie.metric_view"] = "dataset"
    properties["ossie.metrics"] = json.dumps(
        _metric_records(dataset.get("metrics") or []), separators=(",", ":"), sort_keys=True
    )
    table_payload = {
        "name": view_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "table_type": "METRIC_VIEW",
        "columns": columns,
        "comment": f"Metric view for Ossie dataset {dataset_name}",
        "view_definition": definition,
        "view_dependencies": {
            "dependencies": [{"table": {"table_full_name": yaml_body["source"]}}]
        },
        "properties": properties,
    }
    return {
        "name": view_name,
        "full_name": full_name(catalog_name, schema_name, view_name),
        "yaml": yaml_body,
        "table": table_payload,
    }


def _model_metric_view(
    model: Mapping[str, Any],
    metrics: list[Mapping[str, Any]],
    catalog_name: str,
    schema_name: str,
    result: Result[Any],
) -> dict[str, Any]:
    datasets = list(model.get("datasets") or [])
    sources = {str(dataset["name"]): str(dataset["source"]) for dataset in datasets}
    referenced: list[str] = []
    measures = []
    comments: dict[str, str] = {}
    for metric in metrics:
        chosen = spark_expression(metric)
        if chosen is None:
            result.warn(
                "METRIC_EXPRESSION",
                "metric has no SQL or Spark-runnable dialect; omitted from the metric view",
                f"metrics[{metric.get('name')}]",
            )
            continue
        measures.append({"name": str(metric["name"]), "expr": chosen[0]})
        if metric.get("description"):
            comments[str(metric["name"])] = str(metric["description"])
        for name in sources:
            if name not in referenced and re.search(rf"\b{re.escape(name)}\.", chosen[0]):
                referenced.append(name)
    if not referenced and datasets:
        referenced = [str(datasets[0]["name"])]
        result.warn(
            "MODEL_METRIC_SOURCE",
            "model metrics name no dataset; the view reads the first dataset source",
            "metrics",
        )
    dependency_sources = [sources[name] for name in referenced if name in sources]
    source = dependency_sources[0] if dependency_sources else ""
    yaml_body = {
        "version": METRIC_VIEW_VERSION,
        "source": source,
        "dimensions": [],
        "measures": measures,
    }
    view_name = f"{uc_ident(str(model['name']))}_metrics"
    definition = dump_yaml(yaml_body)
    columns = [
        _view_column(item["name"], index, comments.get(item["name"]))
        for index, item in enumerate(measures)
    ]
    table_payload = {
        "name": view_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "table_type": "METRIC_VIEW",
        "columns": columns,
        "comment": f"Model-scoped metrics for Ossie model {model['name']}",
        "view_definition": definition,
        "view_dependencies": {
            "dependencies": [
                {"table": {"table_full_name": item}} for item in dependency_sources or [source]
            ]
        },
        "properties": {
            "ossie.metric_view": "model",
            "ossie.metrics": json.dumps(
                _metric_records(metrics), separators=(",", ":"), sort_keys=True
            ),
        },
    }
    return {
        "name": view_name,
        "full_name": full_name(catalog_name, schema_name, view_name),
        "yaml": yaml_body,
        "table": table_payload,
    }


def _view_column(name: str, index: int, comment: str | None) -> dict[str, Any]:
    column_name = uc_ident(name)
    return {
        "name": column_name,
        "type_name": "STRING",
        "type_text": "string",
        "type_json": type_json(column_name, "STRING", "string"),
        "position": index,
        "nullable": True,
        "comment": comment or name,
    }


def _metric_records(metrics: list[Any]) -> list[dict[str, Any]]:
    records = []
    for metric in metrics:
        record: dict[str, Any] = {"name": str(metric["name"])}
        if metric.get("description"):
            record["description"] = metric["description"]
        if isinstance(metric.get("expression"), Mapping):
            record["expression"] = metric["expression"]
        records.append(record)
    return records


def domain_tags(
    catalog_payload: Mapping[str, Any], tag_key: str, model_name: str
) -> list[dict[str, Any]]:
    """Tag the schema and every table so they join the domain."""
    schema = catalog_payload["schema"]
    schema_full = f"{schema['catalog_name']}.{schema['name']}"
    tags = [
        {
            "securable_type": "schema",
            "full_name": schema_full,
            "tag_key": tag_key,
            "tag_value": model_name,
        }
    ]
    for table in catalog_payload["tables"]:
        tags.append(
            {
                "securable_type": "table",
                "full_name": full_name(table["catalog_name"], table["schema_name"], table["name"]),
                "tag_key": tag_key,
                "tag_value": model_name,
            }
        )
    return tags
