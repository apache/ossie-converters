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

from collections.abc import Mapping
from typing import Any

import yaml

from ossie_unity_catalog.errors import Result
from ossie_unity_catalog.names import (
    column_type,
    expression_sql,
    full_name,
    qualify_source,
    synonyms_of,
    uc_ident,
)
from ossie_unity_catalog.options import ConvertOptions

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
        table, view = _dataset_objects(dataset, catalog_name, schema_name, options, result)
        tables.append(table)
        dataset_tables[str(dataset["name"])] = full_name(catalog_name, schema_name, table["name"])
        if view is not None:
            metric_views.append(view)
            tables.append(view["table"])

    model_metrics = list(model.get("metrics") or [])
    if model_metrics:
        metric_views.append(
            _model_metric_view(
                model, model_metrics, catalog_name, schema_name, dataset_tables, result
            )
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
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    dataset_name = str(dataset["name"])
    source = str(dataset["source"])
    src_catalog, src_schema, src_table, is_sql = qualify_source(source, catalog_name, schema_name)
    table_name = uc_ident(dataset_name)
    columns = [
        _column(field, index, dataset_name, result)
        for index, field in enumerate(dataset.get("fields") or [])
    ]
    properties = {
        "ossie.dataset": dataset_name,
        "ossie.source": source,
    }
    if dataset.get("primary_key"):
        properties["ossie.primary_key"] = ",".join(dataset["primary_key"])
    if synonyms_of(dataset):
        properties["ossie.synonyms"] = ",".join(synonyms_of(dataset))

    table: dict[str, Any] = {
        "name": table_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "columns": columns,
        "comment": dataset.get("description") or dataset_name,
        "properties": properties,
    }
    if is_sql:
        table["table_type"] = "VIEW"
        table["view_definition"] = source
        result.warn(
            "VIEW_SOURCE",
            "dataset source is a SQL query; emitted as a VIEW payload",
            f"datasets[{dataset_name}]",
        )
    else:
        table["table_type"] = "EXTERNAL"
        table["data_source_format"] = "PARQUET"
        if options.storage_location:
            table["storage_location"] = options.storage_location.rstrip("/") + f"/{table_name}"
        else:
            result.warn(
                "STORAGE_LOCATION",
                "EXTERNAL table payload has no storage_location; set one before creating the table",
                f"datasets[{dataset_name}]",
            )
        # Keep the original three-part source when the Ossie name already named a table.
        if (src_catalog, src_schema, src_table) != (catalog_name, schema_name, table_name):
            properties["ossie.source_table"] = full_name(src_catalog, src_schema, src_table)

    view = None
    metrics = list(dataset.get("metrics") or [])
    fields = list(dataset.get("fields") or [])
    if fields or metrics:
        view = _dataset_metric_view(dataset, table, catalog_name, schema_name, result)
    return table, view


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
        "type_json": f'{{"name":"{type_name.lower()}","type":"{type_text}"}}',
        "position": index,
        "nullable": True,
        "comment": field.get("description") or str(field["name"]),
    }
    if precision is not None:
        column["type_precision"] = precision
        column["type_scale"] = scale
    sql = expression_sql(field)
    if sql and sql != field["name"] and sql != name:
        column["comment"] = (
            f"{column['comment']} Expression: {sql}"
            if column.get("comment")
            else f"Expression: {sql}"
        )
    return column


def _dataset_metric_view(
    dataset: Mapping[str, Any],
    table: Mapping[str, Any],
    catalog_name: str,
    schema_name: str,
    result: Result[Any],
) -> dict[str, Any]:
    dataset_name = str(dataset["name"])
    source = full_name(catalog_name, schema_name, table["name"])
    dimensions = []
    for field in dataset.get("fields") or []:
        expr = expression_sql(field) or str(field["name"])
        item: dict[str, Any] = {"name": str(field["name"]), "expr": expr}
        if field.get("description"):
            item["comment"] = field["description"]
        synonyms = synonyms_of(field)
        if synonyms:
            item["synonyms"] = synonyms
        dimensions.append(item)
    measures = []
    for metric in dataset.get("metrics") or []:
        expr = expression_sql(metric)
        if not expr:
            result.warn(
                "METRIC_EXPRESSION",
                "metric has no expression; omitted from the metric view",
                f"datasets[{dataset_name}].metrics[{metric.get('name')}]",
            )
            continue
        item = {"name": str(metric["name"]), "expr": expr}
        if metric.get("description"):
            item["comment"] = metric["description"]
        synonyms = synonyms_of(metric)
        if synonyms:
            item["synonyms"] = synonyms
        measures.append(item)
    yaml_body = {
        "version": METRIC_VIEW_VERSION,
        "source": source,
        "dimensions": dimensions,
        "measures": measures,
    }
    view_name = f"{table['name']}_metrics"
    definition = yaml.safe_dump(yaml_body, sort_keys=False, allow_unicode=True)
    columns = [
        {
            "name": uc_ident(item["name"]),
            "type_name": "STRING",
            "type_text": "string",
            "position": index,
            "nullable": True,
            "comment": item.get("comment") or item["name"],
        }
        for index, item in enumerate(dimensions + measures)
    ]
    table_payload = {
        "name": view_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "table_type": "METRIC_VIEW",
        "columns": columns,
        "comment": f"Metric view for Ossie dataset {dataset_name}",
        "view_definition": definition,
        "properties": {
            "ossie.dataset": dataset_name,
            "ossie.metric_view": "dataset",
        },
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
    dataset_tables: Mapping[str, str],
    result: Result[Any],
) -> dict[str, Any]:
    first_table = next(iter(dataset_tables.values()))
    result.warn(
        "MODEL_METRIC_SOURCE",
        "model-scoped metrics use a metric view sourced from the first dataset table; "
        "cross-dataset expressions stay as Ossie SQL in the measure comment",
        "metrics",
    )
    measures = []
    for metric in metrics:
        expr = expression_sql(metric) or str(metric["name"])
        item: dict[str, Any] = {
            "name": str(metric["name"]),
            "expr": expr,
            "comment": metric.get("description") or f"Ossie model metric {metric['name']}: {expr}",
        }
        synonyms = synonyms_of(metric)
        if synonyms:
            item["synonyms"] = synonyms
        measures.append(item)
    yaml_body = {
        "version": METRIC_VIEW_VERSION,
        "source": first_table,
        "dimensions": [],
        "measures": measures,
    }
    view_name = f"{uc_ident(str(model['name']))}_metrics"
    definition = yaml.safe_dump(yaml_body, sort_keys=False, allow_unicode=True)
    columns = [
        {
            "name": uc_ident(item["name"]),
            "type_name": "STRING",
            "type_text": "string",
            "position": index,
            "nullable": True,
            "comment": item.get("comment") or item["name"],
        }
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
        "properties": {"ossie.metric_view": "model"},
    }
    return {
        "name": view_name,
        "full_name": full_name(catalog_name, schema_name, view_name),
        "yaml": yaml_body,
        "table": table_payload,
    }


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
