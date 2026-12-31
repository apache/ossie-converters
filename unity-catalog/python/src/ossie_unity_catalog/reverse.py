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

"""Rebuild an Ossie semantic model or ontology from a Unity Catalog bundle."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ossie_unity_catalog.errors import ConversionError, Result
from ossie_unity_catalog.names import CARDINALITY_FROM_UC, _looks_like_sql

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
    kind = bundle.get("source_kind") or _infer_kind(bundle)
    if kind == "ontology":
        result.value = _ontology_from_bundle(bundle, result)
        if bundle.get("semantic_model") or _dataset_tables(bundle):
            result.value["semantic_model"] = _semantic_from_bundle(bundle, result)
    elif kind == "mapping":
        result.value = _semantic_from_bundle(bundle, result)
        result.warn(
            "MAPPING_REVERSE",
            "mapping documents reverse to the semantic model; "
            "concept mappings stay in UNITY_CATALOG extensions",
        )
    else:
        result.value = _semantic_from_bundle(bundle, result)
    return result


def _infer_kind(bundle: Mapping[str, Any]) -> str:
    pages = bundle.get("pages") or []
    has_tables = bool(_dataset_tables(bundle))
    class_pages = [page for page in pages if page.get("page_type") == "CLASS"]
    if class_pages and not has_tables:
        return "ontology"
    return "semantic_model"


def _dataset_tables(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    tables = []
    for table in bundle.get("tables") or []:
        properties = table.get("properties") or {}
        if properties.get("ossie.dataset") and table.get("table_type") != "METRIC_VIEW":
            tables.append(table)
    return tables


def _dataset_sources(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Dataset tables when present, otherwise the dataset metric views."""
    tables = _dataset_tables(bundle)
    if tables:
        return tables
    views = []
    seen: set[str] = set()
    for view in bundle.get("metric_views") or []:
        table = view.get("table") or {}
        properties = table.get("properties") or {}
        name = properties.get("ossie.dataset")
        if properties.get("ossie.metric_view") == "dataset" and name and name not in seen:
            seen.add(name)
            views.append(table)
    return views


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
    model_name = (
        (catalog.get("properties") or {}).get("ossie.model")
        or ((bundle.get("domain") or {}).get("create") or {}).get("subtitle")
        or "unity_catalog_model"
    )
    datasets = []
    dataset_by_class = {}
    pages = {page["name"]: page for page in bundle.get("pages") or []}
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

    relationships = []
    class_by_page = {
        page["name"]: page["display_name"]
        for page in bundle.get("pages") or []
        if page.get("page_type") == "CLASS"
    }
    dataset_names = {dataset["name"] for dataset in datasets}
    for page in bundle.get("pages") or []:
        if page.get("page_type") != "RELATIONSHIP":
            continue
        origin = class_by_page.get(page.get("origin") or "")
        destination = class_by_page.get(page.get("destination") or "")
        if origin not in dataset_names or destination not in dataset_names:
            continue
        rel: dict[str, Any] = {
            "name": page["display_name"],
            "from": origin,
            "to": destination,
            "from_columns": _join_columns(page, side="from"),
            "to_columns": _join_columns(page, side="to"),
        }
        cardinality = CARDINALITY_FROM_UC.get(page.get("cardinality") or "")
        if cardinality and cardinality != "ManyToMany":
            rel["cardinality"] = cardinality
        relationships.append(rel)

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
                "domain_id": (bundle.get("domain") or {}).get("domain_id"),
                "catalog": catalog.get("name"),
            },
        }
    ]
    del dataset_by_class, pages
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


def _join_columns(page: Mapping[str, Any], side: str) -> list[str]:
    body = page.get("body") or ""
    for line in body.splitlines():
        if line.startswith("Join-Keys: "):
            try:
                import json

                loaded = json.loads(line[len("Join-Keys: ") :])
            except ValueError:
                loaded = None
            if isinstance(loaded, Mapping) and isinstance(loaded.get(side), list):
                return [str(item) for item in loaded[side]]
    for line in body.splitlines():
        if line.startswith("Join: "):
            pairs = [part.strip() for part in line[6:].split(",")]
            columns = []
            for pair in pairs:
                if "=" not in pair:
                    continue
                left, right = [item.strip() for item in pair.split("=", 1)]
                columns.append(left if side == "from" else right)
            if columns:
                return columns
    return ["id"]


def _ontology_from_bundle(bundle: Mapping[str, Any], result: Result[Any]) -> dict[str, Any]:
    pages = list(bundle.get("pages") or [])
    classes = [page for page in pages if page.get("page_type") == "CLASS"]
    if not classes:
        raise ConversionError("bundle has no CLASS pages to rebuild an ontology")
    by_name = {page["name"]: page for page in pages}
    children: dict[str, list[str]] = {}
    for link in bundle.get("page_links") or []:
        if link.get("category") == "CHILD_OF":
            children.setdefault(link["page"], []).append(link["asset_id"])

    concepts = []
    for page in classes:
        concept: dict[str, Any] = {
            "name": page["display_name"],
            "type": "EntityType",
        }
        if (
            page.get("description")
            and page["description"] != f"Ossie entity type {page['display_name']}"
        ):
            concept["description"] = page["description"]
        identified = _body_value(page, "Identified by: ")
        if identified:
            concept["identify_by"] = [
                part.strip() for part in identified.split(",") if part.strip()
            ]
        parents = []
        for parent_id in children.get(page["name"], []):
            parent = by_name.get(parent_id)
            if parent:
                parents.append(parent["display_name"])
        if parents:
            concept["extends"] = parents
        relationships = []
        for prop in pages:
            if prop.get("page_type") == "PROPERTY" and prop.get("applies_to") == page["name"]:
                value_name = PROPERTY_TO_OSSIE.get(prop.get("datatype") or "STRING", "String")
                item = {
                    "name": prop["display_name"],
                    "roles": [{"concept": value_name}],
                    "multiplicity": "ManyToOne",
                    "verbalizes": [
                        _verbalizes(
                            prop,
                            f"{{{page['display_name']}}} has {{{prop['display_name']}}}",
                        )
                    ],
                }
                derived = _body_value(prop, "Derived by: ")
                if derived:
                    item["derived_by"] = [derived]
                relationships.append(item)
        for rel in pages:
            if rel.get("page_type") == "RELATIONSHIP" and rel.get("origin") == page["name"]:
                destination = by_name.get(rel.get("destination") or "")
                if not destination:
                    result.warn(
                        "MISSING_DESTINATION",
                        "relationship page has no destination class",
                        rel["name"],
                    )
                    continue
                item: dict[str, Any] = {
                    "name": rel["display_name"],
                    "roles": [{"concept": destination["display_name"]}],
                    "verbalizes": [
                        _verbalizes(
                            rel,
                            f"{{{page['display_name']}}} has {{{destination['display_name']}}}",
                        )
                    ],
                }
                cardinality = CARDINALITY_FROM_UC.get(rel.get("cardinality") or "")
                if cardinality in {"ManyToOne", "OneToOne"}:
                    item["multiplicity"] = cardinality
                derived = _body_value(rel, "Derived by: ")
                if derived:
                    item["derived_by"] = [derived]
                relationships.append(item)
        for rule in pages:
            if rule.get("page_type") != "DEFAULT":
                continue
            display = str(rule.get("display_name") or "")
            prefix = f"{page['display_name']}."
            if display.startswith(prefix) and display[len(prefix) :]:
                relationships.append(
                    {
                        "name": display[len(prefix) :],
                        "verbalizes": [
                            _verbalizes(rule, f"{{{page['display_name']}}} has {display}")
                        ],
                    }
                )
        if relationships:
            concept["relationships"] = relationships
        concepts.append(concept)

    for snippet in bundle.get("snippets") or []:
        external = str(snippet.get("external_id") or "")
        if external.startswith("valuetype:"):
            result.warn(
                "VALUE_TYPE",
                "value types are not restored as ontology concepts",
                external,
            )

    domain = bundle.get("domain") or {}
    name = (domain.get("create") or {}).get("subtitle") or domain.get("domain_id") or "ontology"
    document: dict[str, Any] = {
        "version": OSSIE_VERSION,
        "name": name,
        "concepts": concepts,
    }
    description = (domain.get("create") or {}).get("description")
    if description:
        document["description"] = description
    unary_names = {
        f"{concept['name']}.{rel['name']}"
        for concept in concepts
        for rel in concept.get("relationships") or []
        if not rel.get("roles")
    }
    rules = []
    for page in pages:
        if page.get("page_type") != "DEFAULT":
            continue
        display = str(page.get("display_name") or "")
        if display in unary_names:
            continue
        if display.endswith(" constraint"):
            result.warn(
                "CONCEPT_REQUIRES",
                "concept-level constraints are restored on the ontology",
                display,
            )
        body = page.get("body") or page.get("description")
        if body:
            rules.append(str(body))
    if rules:
        document["requires"] = rules
    document["annotations"] = {"unity_catalog": {"domain_id": domain.get("domain_id")}}
    return document


def _body_value(page: Mapping[str, Any], prefix: str) -> str:
    for line in str(page.get("body") or "").splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def _verbalizes(page: Mapping[str, Any], fallback: str) -> str:
    body = str(page.get("body") or "")
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if len(lines) == 1 and not lines[0].startswith("Relationship "):
        return lines[0]
    for line in lines[1:]:
        if line.startswith(("Roles:", "Multiplicity:", "Derived by:", "Join:", "Join-Keys:")):
            continue
        return line
    return fallback
