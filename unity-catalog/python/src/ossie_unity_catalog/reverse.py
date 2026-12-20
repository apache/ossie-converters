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

"""Rebuild an Ossie semantic model from a Unity Catalog bundle."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ossie_unity_catalog.errors import ConversionError, Result
from ossie_unity_catalog.names import _looks_like_sql

OSSIE_VERSION = "0.3.0.dev0"

COLUMN_TO_OSSIE = {
    "STRING": "String",
    "LONG": "Integer",
    "INT": "Integer",
    "DECIMAL": "Decimal",
    "DOUBLE": "Float",
    "FLOAT": "Float",
    "BOOLEAN": "Boolean",
    "DATE": "Date",
    "TIMESTAMP": "DateTimeTz",
    "TIMESTAMP_NTZ": "DateTime",
}

PROPERTY_TO_OSSIE = {
    "STRING": "String",
    "INT": "Integer",
    "DECIMAL": "Decimal",
    "FLOAT": "Float",
    "BOOLEAN": "Boolean",
    "DATE": "Date",
    "DATETIME": "DateTime",
    "URI": "String",
}


def bundle_to_ossie(bundle: Mapping[str, Any]) -> Result[dict[str, Any]]:
    """Rebuild the Ossie document recorded by the bundle's source_kind."""
    result: Result[dict[str, Any]] = Result({})
    result.value = _semantic_from_bundle(bundle, result)
    return result


def _dataset_tables(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    tables = []
    for table in bundle.get("tables") or []:
        properties = table.get("properties") or {}
        if properties.get("ossie.dataset") and table.get("table_type") != "METRIC_VIEW":
            tables.append(table)
    return tables


def _dataset_sources(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Dataset tables, plus dataset metric views for sources that have no table."""
    tables = _dataset_tables(bundle)
    seen = {
        str((table.get("properties") or {}).get("ossie.dataset"))
        for table in tables
        if (table.get("properties") or {}).get("ossie.dataset")
    }
    views = []
    for view in bundle.get("metric_views") or []:
        table = view.get("table") or {}
        properties = table.get("properties") or {}
        name = properties.get("ossie.dataset")
        if properties.get("ossie.metric_view") == "dataset" and name and name not in seen:
            seen.add(str(name))
            views.append(table)
    return tables + views


def _json_list(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, Mapping)]
    try:
        import json

        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(loaded, list):
        return [item for item in loaded if isinstance(item, Mapping)]
    return []


def _primary_key(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    text = str(raw)
    if text.startswith("["):
        try:
            import json

            loaded = json.loads(text)
        except ValueError:
            loaded = None
        if isinstance(loaded, list):
            return [str(item) for item in loaded]
    return text.split(",")


def _view_comments(bundle: Mapping[str, Any], dataset_name: str) -> dict[str, str]:
    comments: dict[str, str] = {}
    for view in bundle.get("metric_views") or []:
        table = view.get("table") or {}
        properties = table.get("properties") or {}
        if properties.get("ossie.dataset") != dataset_name:
            continue
        for column in table.get("columns") or []:
            comment = column.get("comment")
            if comment and comment != column.get("name"):
                comments[str(column["name"])] = str(comment)
                comments[str(comment)] = str(comment)
    return comments


def _semantic_from_bundle(bundle: Mapping[str, Any], result: Result[Any]) -> dict[str, Any]:
    catalog = bundle.get("catalog") or {}
    model_name = (catalog.get("properties") or {}).get("ossie.model") or "unity_catalog_model"
    datasets = []
    for table in _dataset_sources(bundle):
        properties = table.get("properties") or {}
        dataset_name = properties["ossie.dataset"]
        records = _json_list(properties.get("ossie.fields"))
        comments = _view_comments(bundle, dataset_name)
        fields = []
        if records:
            for record in records:
                field: dict[str, Any] = {"name": record["name"]}
                if record.get("expression"):
                    field["expression"] = record["expression"]
                else:
                    field["expression"] = {"sql": record["name"]}
                if record.get("datatype"):
                    field["datatype"] = record["datatype"]
                description = record.get("description") or comments.get(record["name"])
                if description:
                    field["description"] = description
                if "display_name" in record and record["display_name"] is not None:
                    field["display_name"] = record["display_name"]
                if isinstance(record.get("extended_metadata"), Mapping):
                    field["extended_metadata"] = record["extended_metadata"]
                fields.append(field)
        else:
            dimensions = _dataset_dimensions(bundle, dataset_name)
            for column in table.get("columns") or []:
                dimension = dimensions.get(column["name"])
                field_name = dimension["name"] if dimension else column["name"]
                expression = dimension["expr"] if dimension else column["name"]
                field = {
                    "name": field_name,
                    "expression": {"sql": expression},
                }
                datatype = COLUMN_TO_OSSIE.get(column.get("type_name") or "")
                if datatype:
                    field["datatype"] = datatype
                comment = column.get("comment")
                if comment and comment != column["name"] and comment != field_name:
                    field["description"] = comment.split(" Expression: ")[0]
                fields.append(field)
        source = properties.get("ossie.source") or (
            f"{table['catalog_name']}.{table['schema_name']}.{table['name']}"
        )
        dataset: dict[str, Any] = {
            "name": dataset_name,
            "source": source,
            "fields": fields,
        }
        predicate = _dataset_metric_view_filter(bundle, dataset_name)
        if predicate:
            dataset["source"] = _source_with_filter(str(source), predicate)
            result.warn(
                "METRIC_VIEW_FILTER",
                "metric view filter "
                f'"{predicate}" was applied via a SELECT * ... WHERE source wrapper',
                f"datasets[{dataset_name}]",
            )
        description = properties.get("ossie.description")
        if description:
            dataset["description"] = description
        elif table.get("comment") and table["comment"] != dataset_name:
            dataset["description"] = table["comment"]
        primary = _primary_key(properties.get("ossie.primary_key"))
        if primary:
            dataset["primary_key"] = primary
        metrics = _dataset_metrics(bundle, dataset_name)
        if metrics:
            dataset["metrics"] = metrics
        datasets.append(dataset)

    if not datasets:
        # Ontology-only reverse still needs a semantic model only when requested.
        result.warn("NO_TABLES", "bundle has no Ossie dataset tables")

    dataset_names = {dataset["name"] for dataset in datasets}
    relationships = [
        rel
        for rel in _relationships_from_catalog(catalog)
        if rel.get("from") in dataset_names and rel.get("to") in dataset_names
    ]

    _warn_model_metric_view_filters(bundle, result)
    model_metrics = _model_metrics(bundle)
    document: dict[str, Any] = {
        "version": OSSIE_VERSION,
        "name": model_name,
        "datasets": datasets
        or [
            {
                "name": "placeholder",
                "source": "placeholder",
                "fields": [{"name": "id", "expression": {"sql": "id"}}],
            }
        ],
    }
    description = catalog.get("comment")
    if description:
        document["description"] = description
    if relationships:
        document["relationships"] = relationships
    if model_metrics:
        document["metrics"] = model_metrics
    document["nonportable_extensions"] = [
        {
            "vendor_name": "UNITY_CATALOG",
            "data": {
                "catalog": catalog.get("name"),
            },
        }
    ]
    return document


def _metric_view_yaml(view: Mapping[str, Any]) -> Mapping[str, Any]:
    yaml_body = view.get("yaml")
    if isinstance(yaml_body, str):
        import yaml

        yaml_body = yaml.safe_load(yaml_body)
    if isinstance(yaml_body, Mapping):
        return yaml_body
    definition = (view.get("table") or {}).get("view_definition")
    if isinstance(definition, str) and definition.strip():
        import yaml

        loaded = yaml.safe_load(definition)
        if isinstance(loaded, Mapping):
            return loaded
    return {}


def _metric_view_filter(view: Mapping[str, Any] | None) -> str:
    if not view:
        return ""
    raw = _metric_view_yaml(view).get("filter")
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _dataset_metric_view_filter(bundle: Mapping[str, Any], dataset_name: str) -> str:
    for view in bundle.get("metric_views") or []:
        properties = (view.get("table") or {}).get("properties") or {}
        if properties.get("ossie.dataset") != dataset_name:
            continue
        if properties.get("ossie.metric_view") != "dataset":
            continue
        predicate = _metric_view_filter(view)
        if predicate:
            return predicate
        definition = (view.get("table") or {}).get("view_definition")
        if isinstance(definition, str) and definition.strip():
            import yaml

            loaded = yaml.safe_load(definition)
            if isinstance(loaded, Mapping) and isinstance(loaded.get("filter"), str):
                return loaded["filter"].strip()
    return ""


def _source_with_filter(source: str, predicate: str) -> str:
    text = source.strip()
    if _looks_like_sql(text):
        return f"SELECT * FROM ({text}) AS _mv WHERE {predicate}"
    return f"SELECT * FROM {text} WHERE {predicate}"


def _warn_model_metric_view_filters(bundle: Mapping[str, Any], result: Result[Any]) -> None:
    for view in bundle.get("metric_views") or []:
        properties = (view.get("table") or {}).get("properties") or {}
        if properties.get("ossie.metric_view") != "model":
            continue
        predicate = _metric_view_filter(view)
        if not predicate:
            definition = (view.get("table") or {}).get("view_definition")
            if isinstance(definition, str) and definition.strip():
                import yaml

                loaded = yaml.safe_load(definition)
                if isinstance(loaded, Mapping) and isinstance(loaded.get("filter"), str):
                    predicate = loaded["filter"].strip()
        if predicate:
            result.warn(
                "METRIC_VIEW_FILTER",
                f'model metric view filter "{predicate}" has no Ossie dataset source to wrap',
                f"metric_views[{view.get('name')}]",
            )


def _dataset_dimensions(bundle: Mapping[str, Any], dataset_name: str) -> dict[str, dict[str, str]]:
    """Field name and expression per metric-view dimension, keyed by column name.

    Calculated fields keep their SQL in the dataset metric view; the table column
    only carries the field name.
    """
    from ossie_unity_catalog.names import uc_ident

    dimensions: dict[str, dict[str, str]] = {}
    for view in bundle.get("metric_views") or []:
        properties = (view.get("table") or {}).get("properties") or {}
        if properties.get("ossie.dataset") != dataset_name:
            continue
        if properties.get("ossie.metric_view") != "dataset":
            continue
        yaml_body = view.get("yaml")
        if isinstance(yaml_body, str):
            import yaml

            yaml_body = yaml.safe_load(yaml_body)
        if not isinstance(yaml_body, Mapping):
            continue
        for dimension in yaml_body.get("dimensions") or []:
            if not isinstance(dimension, Mapping) or "name" not in dimension:
                continue
            name = str(dimension["name"])
            expr = dimension.get("expr")
            try:
                column = uc_ident(name)
            except ConversionError:
                column = name
            dimensions[column] = {
                "name": name,
                "expr": str(expr) if isinstance(expr, str) and expr else name,
            }
    return dimensions


def _dataset_metrics(bundle: Mapping[str, Any], dataset_name: str) -> list[dict[str, Any]]:
    metrics = []
    for view in bundle.get("metric_views") or []:
        table = view.get("table") or {}
        properties = table.get("properties") or {}
        if properties.get("ossie.dataset") != dataset_name:
            continue
        records = _json_list(properties.get("ossie.metrics"))
        comments = {
            column["name"]: column.get("comment")
            for column in table.get("columns") or []
            if column.get("comment")
        }
        if records:
            for record in records:
                metric: dict[str, Any] = {"name": record["name"]}
                if record.get("expression"):
                    metric["expression"] = record["expression"]
                description = record.get("description") or comments.get(record["name"])
                if description and description != record["name"]:
                    metric["description"] = description
                metrics.append(metric)
            return metrics
        for measure in (view.get("yaml") or {}).get("measures") or []:
            metric = {
                "name": measure["name"],
                "expression": {"sql": measure["expr"]},
            }
            description = measure.get("comment") or comments.get(measure["name"])
            if description:
                metric["description"] = description
            metrics.append(metric)
    return metrics


def _model_metrics(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    metrics = []
    for view in bundle.get("metric_views") or []:
        table = view.get("table") or {}
        properties = table.get("properties") or {}
        if properties.get("ossie.metric_view") != "model":
            continue
        records = _json_list(properties.get("ossie.metrics"))
        comments = {
            column["name"]: column.get("comment")
            for column in table.get("columns") or []
            if column.get("comment")
        }
        if records:
            for record in records:
                metric: dict[str, Any] = {"name": record["name"]}
                if record.get("expression"):
                    metric["expression"] = record["expression"]
                description = record.get("description") or comments.get(record["name"])
                if description and description != record["name"]:
                    metric["description"] = description
                metrics.append(metric)
            return metrics
        for measure in (view.get("yaml") or {}).get("measures") or []:
            metric = {
                "name": measure["name"],
                "expression": {"sql": measure["expr"]},
            }
            description = measure.get("comment") or comments.get(measure["name"])
            if description:
                metric["description"] = description
            metrics.append(metric)
    return metrics


def _relationships_from_catalog(catalog: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = (catalog.get("properties") or {}).get("ossie.relationships")
    if not raw:
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, Mapping)]
    try:
        import json

        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(loaded, list):
        return [item for item in loaded if isinstance(item, Mapping)]
    return []
