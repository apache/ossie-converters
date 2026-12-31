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

import re
from collections.abc import Mapping
from typing import Any

from ossie_unity_catalog.errors import ConversionError, Result
from ossie_unity_catalog.names import _looks_like_sql, uc_ident

OSSIE_VERSION = "0.3.0.dev0"
SOURCE_MODES = ("governed", "unpacked")
DEFAULT_SOURCE_MODE = "governed"
# Ossie dialect catalog and the databricks/ converter both use DATABRICKS for
# Spark SQL MEASURE() expressions. SPARK_SQL and DATABRICKS_SQL are not catalog tokens.
MEASURE_DIALECT = "DATABRICKS"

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

_SIMPLE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_COUNT_IF = re.compile(r"\bCOUNT_IF\s*\(", re.IGNORECASE)
_SQL_WORDS = {
    "ALL",
    "AND",
    "AS",
    "ASC",
    "AVG",
    "BETWEEN",
    "BY",
    "CASE",
    "CAST",
    "COALESCE",
    "COUNT",
    "CURRENT_DATE",
    "CURRENT_TIMESTAMP",
    "DATE",
    "DAY",
    "DESC",
    "DISTINCT",
    "ELSE",
    "END",
    "ESCAPE",
    "EXISTS",
    "EXTRACT",
    "FALSE",
    "FILTER",
    "FIRST",
    "FROM",
    "GROUP",
    "HAVING",
    "HOUR",
    "IF",
    "IN",
    "INTERVAL",
    "IS",
    "LAST",
    "LIKE",
    "MAX",
    "MIN",
    "MINUTE",
    "MONTH",
    "NOT",
    "NULL",
    "NULLIF",
    "NULLS",
    "ON",
    "OR",
    "ORDER",
    "OVER",
    "PARTITION",
    "SECOND",
    "SELECT",
    "SUM",
    "THEN",
    "TIMESTAMP",
    "TRUE",
    "WHEN",
    "WHERE",
    "WITH",
    "YEAR",
}


def parse_source_mode(source_mode: str | None) -> str:
    """Return a supported reverse source mode, defaulting to governed."""
    mode = (source_mode or DEFAULT_SOURCE_MODE).strip().lower()
    if mode not in SOURCE_MODES:
        raise ConversionError(
            f"source_mode must be one of {', '.join(SOURCE_MODES)}; got {source_mode!r}"
        )
    return mode


def bundle_to_ossie(
    bundle: Mapping[str, Any], *, source_mode: str = DEFAULT_SOURCE_MODE
) -> Result[dict[str, Any]]:
    """Rebuild the Ossie document recorded by the bundle's source_kind."""
    result: Result[dict[str, Any]] = Result({})
    result.value = _semantic_from_bundle(bundle, result, parse_source_mode(source_mode))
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


def _semantic_from_bundle(
    bundle: Mapping[str, Any], result: Result[Any], source_mode: str
) -> dict[str, Any]:
    catalog = bundle.get("catalog") or {}
    model_name = (catalog.get("properties") or {}).get("ossie.model") or "unity_catalog_model"
    if source_mode == "governed":
        datasets = _governed_datasets(bundle, result)
    else:
        datasets = _unpacked_datasets(bundle, result)

    if not datasets:
        # Ontology-only reverse still needs a semantic model only when requested.
        result.warn("NO_TABLES", "bundle has no Ossie dataset tables")

    dataset_names = {dataset["name"] for dataset in datasets}
    relationships = [
        rel
        for rel in _relationships_from_catalog(catalog)
        if rel.get("from") in dataset_names and rel.get("to") in dataset_names
    ]

    if source_mode == "unpacked":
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


def _unpacked_datasets(bundle: Mapping[str, Any], result: Result[Any]) -> list[dict[str, Any]]:
    datasets = []
    for table in _dataset_sources(bundle):
        properties = table.get("properties") or {}
        dataset_name = properties["ossie.dataset"]
        records = _json_list(properties.get("ossie.fields"))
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
                description = record.get("description")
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
        _copy_dataset_metadata(dataset, table, properties, dataset_name)
        metrics = _dataset_metrics(bundle, dataset_name)
        if metrics:
            dataset["metrics"] = metrics
        datasets.append(dataset)
    return datasets


def _governed_datasets(bundle: Mapping[str, Any], result: Result[Any]) -> list[dict[str, Any]]:
    datasets = []
    seen: set[str] = set()
    for view in bundle.get("metric_views") or []:
        table = view.get("table") or {}
        properties = table.get("properties") or {}
        if properties.get("ossie.metric_view") != "dataset":
            continue
        dataset_name = str(properties.get("ossie.dataset") or table.get("name") or "")
        if not dataset_name or dataset_name in seen:
            continue
        seen.add(dataset_name)
        datasets.append(_governed_dataset(bundle, view, dataset_name, result))
    for table in _dataset_tables(bundle):
        properties = table.get("properties") or {}
        dataset_name = str(properties.get("ossie.dataset") or "")
        if not dataset_name or dataset_name in seen:
            continue
        seen.add(dataset_name)
        datasets.append(_unpacked_table_dataset(bundle, table, dataset_name, result))
    return datasets


def _governed_dataset(
    bundle: Mapping[str, Any],
    view: Mapping[str, Any],
    dataset_name: str,
    result: Result[Any],
) -> dict[str, Any]:
    table = view.get("table") or {}
    properties = table.get("properties") or {}
    catalog_name = table.get("catalog_name") or (bundle.get("catalog") or {}).get("name") or ""
    schema_name = table.get("schema_name") or (bundle.get("schema") or {}).get("name") or ""
    view_name = table.get("name") or view.get("name") or ""
    source = f"{catalog_name}.{schema_name}.{view_name}"
    dimensions = _view_dimensions(view)
    records = {
        str(record["name"]): record
        for record in _json_list(properties.get("ossie.fields"))
        if record.get("name")
    }
    fields = []
    seen_fields: set[str] = set()
    for dimension in dimensions:
        name = dimension["name"]
        seen_fields.add(name)
        fields.append(_governed_field(name, records.get(name) or {}))
    # Fields omitted from the metric view, such as vendor-only dialects, keep
    # their names so relationships remain valid. Do not invent portable sql for
    # a column the metric view does not expose.
    for name, record in records.items():
        if name not in seen_fields:
            field = _unexposed_governed_field(name, record)
            if field is None:
                result.warn(
                    "FIELD_UNEXPOSED",
                    "field is not exposed on the metric view and has no dialect "
                    "expression; omitted",
                    f"datasets[{dataset_name}].fields[{name}]",
                )
                continue
            result.warn(
                "FIELD_UNEXPOSED",
                "field is not exposed on the metric view; dialect expressions "
                "were kept without portable sql",
                f"datasets[{dataset_name}].fields[{name}]",
            )
            fields.append(field)
    dataset: dict[str, Any] = {
        "name": dataset_name,
        "source": source,
        "fields": fields,
    }
    _copy_dataset_metadata(dataset, table, properties, dataset_name)
    metrics = _governed_metrics(view, dataset_name, dimensions, result)
    if metrics:
        dataset["metrics"] = metrics
    return dataset


def _governed_field(name: str, record: Mapping[str, Any]) -> dict[str, Any]:
    field: dict[str, Any] = {
        "name": name,
        "expression": {"sql": _ossie_ident(name)},
    }
    _copy_field_metadata(field, record)
    return field


def _unexposed_governed_field(name: str, record: Mapping[str, Any]) -> dict[str, Any] | None:
    """Keep dialect-only expressions for a field the metric view does not expose."""
    expression = record.get("expression")
    if not isinstance(expression, Mapping):
        return None
    dialects = [
        entry
        for entry in expression.get("nonportable_dialects") or []
        if isinstance(entry, Mapping) and entry.get("dialect") and entry.get("expression")
    ]
    if not dialects:
        return None
    field: dict[str, Any] = {
        "name": name,
        "expression": {"nonportable_dialects": dialects},
    }
    _copy_field_metadata(field, record)
    return field


def _copy_field_metadata(field: dict[str, Any], record: Mapping[str, Any]) -> None:
    if record.get("datatype"):
        field["datatype"] = record["datatype"]
    description = record.get("description")
    if description:
        field["description"] = description
    if "display_name" in record and record["display_name"] is not None:
        field["display_name"] = record["display_name"]
    if isinstance(record.get("extended_metadata"), Mapping):
        field["extended_metadata"] = record["extended_metadata"]


def _unpacked_table_dataset(
    bundle: Mapping[str, Any],
    table: Mapping[str, Any],
    dataset_name: str,
    result: Result[Any],
) -> dict[str, Any]:
    properties = table.get("properties") or {}
    records = _json_list(properties.get("ossie.fields"))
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
            description = record.get("description")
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
    _copy_dataset_metadata(dataset, table, properties, dataset_name)
    return dataset


def _copy_dataset_metadata(
    dataset: dict[str, Any],
    table: Mapping[str, Any],
    properties: Mapping[str, Any],
    dataset_name: str,
) -> None:
    description = properties.get("ossie.description")
    if description:
        dataset["description"] = description
    elif table.get("comment") and table["comment"] != dataset_name:
        dataset["description"] = table["comment"]
    primary = _primary_key(properties.get("ossie.primary_key"))
    if primary:
        dataset["primary_key"] = primary


def _view_dimensions(view: Mapping[str, Any]) -> list[dict[str, str]]:
    dimensions = []
    yaml_body = _metric_view_yaml(view)
    for dimension in yaml_body.get("dimensions") or []:
        if not isinstance(dimension, Mapping) or "name" not in dimension:
            continue
        name = str(dimension["name"])
        expr = dimension.get("expr")
        dimensions.append(
            {
                "name": name,
                "expr": str(expr) if isinstance(expr, str) and expr else name,
            }
        )
    return dimensions


def _governed_metrics(
    view: Mapping[str, Any],
    dataset_name: str,
    dimensions: list[dict[str, str]],
    result: Result[Any],
) -> list[dict[str, Any]]:
    table = view.get("table") or {}
    records = {
        str(record["name"]): record
        for record in _json_list((table.get("properties") or {}).get("ossie.metrics"))
        if record.get("name")
    }
    comments = {
        column["name"]: column.get("comment")
        for column in table.get("columns") or []
        if column.get("comment")
    }
    measures = _metric_view_yaml(view).get("measures") or []
    metrics = []
    for measure in measures:
        if not isinstance(measure, Mapping) or "name" not in measure:
            continue
        name = str(measure["name"])
        record = records.get(name) or {}
        expr = measure.get("expr")
        measure_expr = str(expr) if isinstance(expr, str) and expr else name
        metric: dict[str, Any] = {"name": name}
        reason = _nonportable_measure_reason(measure, measure_expr)
        portable = None if reason else _portable_sql(measure_expr, dimensions)
        expression: dict[str, Any] = {
            "nonportable_dialects": [
                {
                    "dialect": MEASURE_DIALECT,
                    "expression": f"MEASURE(source.{_spark_ident(name)})",
                }
            ]
        }
        if portable:
            expression["sql"] = portable
        elif reason:
            result.warn(
                "METRIC_NOT_PORTABLE",
                reason,
                f"datasets[{dataset_name}].metrics[{name}]",
            )
        else:
            result.warn(
                "METRIC_UNEXPOSED_INPUTS",
                "metric uses unexposed inputs; only the Spark SQL MEASURE() expression was emitted",
                f"datasets[{dataset_name}].metrics[{name}]",
            )
        metric["expression"] = expression
        description = record.get("description") or measure.get("comment") or comments.get(name)
        if description and description != name:
            metric["description"] = description
        metrics.append(metric)
    return metrics


def _nonportable_measure_reason(measure: Mapping[str, Any], expression: str) -> str | None:
    """Window measures and COUNT_IF stay Databricks-only, matching databricks/."""
    if measure.get("window"):
        return "measure has a window; only the Spark SQL MEASURE() expression was emitted"
    if _COUNT_IF.search(expression):
        return "measure uses COUNT_IF; only the Spark SQL MEASURE() expression was emitted"
    return None


def _portable_sql(expression: str, dimensions: list[dict[str, str]]) -> str | None:
    mapping: dict[str, str] = {}
    for dimension in dimensions:
        mapping[dimension["name"].lower()] = dimension["name"]
        if _SIMPLE_IDENT.fullmatch(dimension["expr"]):
            mapping.setdefault(dimension["expr"].lower(), dimension["name"])
    refs = _column_refs(expression)
    if refs is None:
        return None
    for qualifier, name in refs:
        if qualifier and qualifier.lower() != "source":
            return None
        if name.lower() not in mapping:
            return None
    return _drop_source_qualifiers(_rewrite_idents(expression, mapping))


def _column_refs(expression: str) -> list[tuple[str, str]] | None:
    refs: list[tuple[str, str]] = []
    index = 0
    text = expression
    length = len(text)
    while index < length:
        char = text[index]
        if char == "'":
            index += 1
            while index < length:
                if text[index] == "'":
                    if index + 1 < length and text[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            else:
                return None
            continue
        if char in {'"', "`"}:
            quote = char
            index += 1
            start = index
            while index < length and text[index] != quote:
                index += 1
            if index >= length:
                return None
            ident = text[start:index]
            index += 1
            look = index
            while look < length and text[look].isspace():
                look += 1
            if look < length and text[look] == "(":
                continue
            refs.append(("", ident))
            continue
        if char.isalpha() or char == "_":
            start = index
            index += 1
            while index < length and (text[index].isalnum() or text[index] == "_"):
                index += 1
            ident = text[start:index]
            look = index
            while look < length and text[look].isspace():
                look += 1
            if look < length and text[look] == "(":
                continue
            if ident.upper() in _SQL_WORDS:
                continue
            qualifier = ""
            prev = start - 1
            while prev >= 0 and text[prev].isspace():
                prev -= 1
            if prev >= 0 and text[prev] == ".":
                prev -= 1
                while prev >= 0 and text[prev].isspace():
                    prev -= 1
                end = prev + 1
                while prev >= 0 and (text[prev].isalnum() or text[prev] == "_"):
                    prev -= 1
                qualifier = text[prev + 1 : end]
            if look < length and text[look] == ".":
                continue
            refs.append((qualifier, ident))
            continue
        index += 1
    return refs


def _rewrite_idents(expression: str, mapping: Mapping[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        ident = match.group(0)
        mapped = mapping.get(ident.lower())
        if not mapped:
            return ident
        start = match.start()
        end = match.end()
        look = end
        while look < len(expression) and expression[look].isspace():
            look += 1
        if look < len(expression) and expression[look] == "(":
            return ident
        if ident.upper() in _SQL_WORDS and ident.lower() not in mapping:
            return ident
        prev = start - 1
        while prev >= 0 and expression[prev].isspace():
            prev -= 1
        if prev >= 0 and expression[prev] == ".":
            return _ossie_ident(mapped)
        if look < len(expression) and expression[look] == ".":
            return ident
        return _ossie_ident(mapped)

    return re.sub(r"[A-Za-z_][A-Za-z0-9_]*", replace, expression)


def _drop_source_qualifiers(expression: str) -> str:
    """Drop metric-view `source.` prefixes so portable SQL names dimensions."""
    out: list[str] = []
    index = 0
    length = len(expression)
    while index < length:
        char = expression[index]
        if char == "'":
            start = index
            index += 1
            while index < length:
                if expression[index] == "'":
                    if index + 1 < length and expression[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            out.append(expression[start:index])
            continue
        if char.isalpha() or char == "_":
            start = index
            index += 1
            while index < length and (expression[index].isalnum() or expression[index] == "_"):
                index += 1
            ident = expression[start:index]
            look = index
            while look < length and expression[look].isspace():
                look += 1
            if ident.lower() == "source" and look < length and expression[look] == ".":
                index = look + 1
                while index < length and expression[index].isspace():
                    index += 1
                continue
            out.append(ident)
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _ossie_ident(name: str) -> str:
    if _SIMPLE_IDENT.fullmatch(name):
        return name
    return '"' + name.replace('"', '""') + '"'


def _spark_ident(name: str) -> str:
    if _SIMPLE_IDENT.fullmatch(name):
        return name
    return "`" + name.replace("`", "``") + "`"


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
