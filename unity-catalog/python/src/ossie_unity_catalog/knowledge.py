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

"""Map Ossie semantic models and ontologies onto Unity Ontology domains, pages, and snippets."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ossie_unity_catalog.errors import ConversionError, Result
from ossie_unity_catalog.names import (
    BUILTIN_VALUE_TYPES,
    CARDINALITY_TO_UC,
    clip,
    expression_sql,
    page_display_name,
    property_datatype,
    slug_domain_id,
    stable_uuid,
    synonyms_of,
    uc_ident,
)
from ossie_unity_catalog.options import ConvertOptions

BUILTIN_ENTITIES = {"Any"}
BUILTIN_VALUES = set(BUILTIN_VALUE_TYPES)


def build_knowledge(
    *,
    model: Mapping[str, Any] | None,
    ontology: Mapping[str, Any] | None,
    mapping: Mapping[str, Any] | None,
    catalog_payload: Mapping[str, Any] | None,
    options: ConvertOptions,
    result: Result[Any],
) -> dict[str, Any]:
    """Domains, pages, page links, source, and snippet sync items."""
    name = str((ontology or model or {}).get("name") or "ossie")
    domain_id = options.domain_id or slug_domain_id(name)
    tag_key = domain_id
    description = clip(
        (ontology or model or {}).get("description") or f"Ossie knowledge for {name}",
        4096,
    )
    domain = {
        "domain_id": domain_id,
        "create": {
            "tag_key": tag_key,
            "draft": False,
            "subtitle": clip(name, 280),
            "description": description,
        },
    }
    pages: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    snippets: list[dict[str, Any]] = []
    index: dict[str, str] = {}

    state = "PUBLISHED" if options.publish else "DRAFT"
    domain_name = f"domains/{domain_id}"

    if model is not None:
        _semantic_pages(
            model,
            catalog_payload or {},
            domain_name,
            state,
            pages,
            links,
            snippets,
            index,
            result,
        )
    if ontology is not None:
        _ontology_pages(
            ontology,
            mapping,
            catalog_payload or {},
            domain_name,
            state,
            pages,
            links,
            snippets,
            index,
            result,
        )

    source_name = f"Ossie {name}"
    return {
        "domain": domain,
        "pages": pages,
        "page_links": links,
        "source": {
            "display_name": clip(source_name, 200),
            "description": description,
        },
        "snippets": snippets,
        "page_index": index,
    }


def _page_id(domain: str, page_type: str, scope: str, display: str) -> str:
    return stable_uuid(domain, page_type, scope, display)


def _add_page(
    pages: list[dict[str, Any]],
    index: dict[str, str],
    key: str,
    page: dict[str, Any],
) -> str:
    page_id = page["name"].split("/", 1)[1]
    pages.append(page)
    index[key] = page["name"]
    return page_id


def _semantic_pages(
    model: Mapping[str, Any],
    catalog_payload: Mapping[str, Any],
    domain: str,
    state: str,
    pages: list[dict[str, Any]],
    links: list[dict[str, Any]],
    snippets: list[dict[str, Any]],
    index: dict[str, str],
    result: Result[Any],
) -> None:
    dataset_tables = catalog_payload.get("dataset_tables") or {}
    model_class_key = f"class:model:{model['name']}"
    model_page = _class_page(
        domain,
        state,
        str(model["name"]),
        model.get("description") or f"Ossie semantic model {model['name']}",
        synonyms_of(model),
        _body(model, "Semantic model"),
    )
    _add_page(pages, index, model_class_key, model_page)
    _snippet(
        snippets,
        f"model:{model['name']}",
        str(model["name"]),
        _body(model, "Semantic model"),
        synonyms_of(model),
        [],
    )

    class_names: dict[str, str] = {}
    for dataset in model["datasets"]:
        dataset_name = str(dataset["name"])
        table = dataset_tables.get(dataset_name)
        description = dataset.get("description") or f"Ossie dataset {dataset_name}"
        page = _class_page(
            domain,
            state,
            dataset_name,
            description,
            synonyms_of(dataset),
            _body(dataset, f"Dataset {dataset_name}"),
        )
        _add_page(pages, index, f"class:dataset:{dataset_name}", page)
        class_names[dataset_name] = page["name"]
        if table:
            links.append(_link(page["name"], "DATA_MAPPING", "ASSET_TYPE_UC_TABLE", table))
            links.append(_link(page["name"], "RELATED_ASSETS", "ASSET_TYPE_UC_TABLE", table))
        _snippet(
            snippets,
            f"dataset:{dataset_name}",
            dataset_name,
            _body(dataset, f"Dataset {dataset_name}"),
            synonyms_of(dataset),
            [table] if table else [],
        )
        for field in dataset.get("fields") or []:
            _property_page(
                domain,
                state,
                pages,
                index,
                links,
                snippets,
                applies_to=page["name"],
                scope=f"dataset:{dataset_name}",
                name=str(field["name"]),
                datatype=property_datatype(field.get("datatype")),
                description=field.get("description"),
                body=_body(field, f"Field {dataset_name}.{field['name']}"),
                synonyms=synonyms_of(field),
                table=table,
                column=uc_ident(str(field["name"])),
            )
        for metric in dataset.get("metrics") or []:
            _property_page(
                domain,
                state,
                pages,
                index,
                links,
                snippets,
                applies_to=page["name"],
                scope=f"dataset-metric:{dataset_name}",
                name=str(metric["name"]),
                datatype=property_datatype(metric.get("datatype")),
                description=metric.get("description"),
                body=_body(metric, f"Metric {dataset_name}.{metric['name']}"),
                synonyms=synonyms_of(metric),
                table=table,
                column=None,
            )

    for metric in model.get("metrics") or []:
        _property_page(
            domain,
            state,
            pages,
            index,
            links,
            snippets,
            applies_to=model_page["name"],
            scope=f"model-metric:{model['name']}",
            name=str(metric["name"]),
            datatype=property_datatype(metric.get("datatype")),
            description=metric.get("description"),
            body=_body(metric, f"Model metric {metric['name']}"),
            synonyms=synonyms_of(metric),
            table=None,
            column=None,
        )

    for relationship in model.get("relationships") or []:
        origin = class_names.get(str(relationship.get("from")))
        destination = class_names.get(str(relationship.get("to")))
        if not origin or not destination:
            result.warn(
                "RELATIONSHIP_CLASS",
                "relationship refers to a dataset that has no class page",
                f"relationships[{relationship.get('name')}]",
            )
            continue
        cardinality = CARDINALITY_TO_UC.get(
            str(relationship.get("cardinality") or "ManyToOne"), "MANY_TO_ONE"
        )
        display = page_display_name(str(relationship["name"]))
        page_id = _page_id(domain, "RELATIONSHIP", f"{origin}:{destination}", display)
        body = _relationship_body(relationship)
        page = {
            "name": f"pages/{page_id}",
            "domain": domain,
            "display_name": display,
            "description": clip(relationship.get("description") or body, 4096),
            "body": body,
            "synonyms": synonyms_of(relationship),
            "page_type": "RELATIONSHIP",
            "origin": origin,
            "destination": destination,
            "cardinality": cardinality,
            "state": state,
        }
        _add_page(pages, index, f"rel:dataset:{relationship['name']}", page)
        from_table = dataset_tables.get(str(relationship.get("from")))
        to_table = dataset_tables.get(str(relationship.get("to")))
        for table in (from_table, to_table):
            if table:
                links.append(_link(page["name"], "RELATED_ASSETS", "ASSET_TYPE_UC_TABLE", table))
        _snippet(
            snippets,
            f"relationship:{relationship['name']}",
            display,
            body,
            synonyms_of(relationship),
            [table for table in (from_table, to_table) if table],
        )


def _ontology_pages(
    ontology: Mapping[str, Any],
    mapping: Mapping[str, Any] | None,
    catalog_payload: Mapping[str, Any],
    domain: str,
    state: str,
    pages: list[dict[str, Any]],
    links: list[dict[str, Any]],
    snippets: list[dict[str, Any]],
    index: dict[str, str],
    result: Result[Any],
) -> None:
    concepts = {
        str(concept["name"]): concept
        for concept in ontology.get("concepts") or []
        if isinstance(concept, Mapping) and concept.get("name")
    }
    value_types = {
        name for name, concept in concepts.items() if concept.get("type") == "ValueType"
    } | BUILTIN_VALUES
    entity_types = {
        name for name, concept in concepts.items() if concept.get("type") == "EntityType"
    } | BUILTIN_ENTITIES

    mapping_tables = _mapping_tables(mapping, catalog_payload)
    mapping_columns = _mapping_columns(mapping, catalog_payload)
    rule_counts: dict[str, int] = {}

    for name, concept in concepts.items():
        if concept.get("type") != "EntityType":
            if concept.get("type") == "ValueType":
                _snippet(
                    snippets,
                    f"valuetype:{name}",
                    name,
                    _body(concept, f"Value type {name}"),
                    [],
                    [],
                )
            continue
        description = concept.get("description") or f"Ossie entity type {name}"
        page = _class_page(
            domain,
            state,
            name,
            description,
            [],
            _ontology_class_body(concept),
        )
        key = f"class:concept:{name}"
        if key not in index and f"class:dataset:{name}" not in index:
            _add_page(pages, index, key, page)
        else:
            # A dataset of the same name already produced the class page.
            index[key] = index.get(f"class:dataset:{name}") or index[key]
            page = next(item for item in pages if item["name"] == index[key])
        table = mapping_tables.get(name)
        if table:
            links.append(_link(page["name"], "DATA_MAPPING", "ASSET_TYPE_UC_TABLE", table))
        _snippet(
            snippets,
            f"concept:{name}",
            name,
            _ontology_class_body(concept),
            [],
            [table] if table else [],
        )

    for name, concept in concepts.items():
        if concept.get("type") != "EntityType":
            continue
        class_name = index.get(f"class:concept:{name}") or index.get(f"class:dataset:{name}")
        if not class_name:
            continue
        for parent in concept.get("extends") or []:
            if parent in BUILTIN_ENTITIES:
                continue
            parent_page = index.get(f"class:concept:{parent}") or index.get(
                f"class:dataset:{parent}"
            )
            if parent_page:
                links.append(
                    _link(
                        class_name,
                        "CHILD_OF",
                        "ASSET_TYPE_ACCOUNT_PAGE",
                        parent_page,
                    )
                )
            else:
                result.warn(
                    "EXTENDS",
                    f"supertype {parent!r} has no class page",
                    f"concepts[{name}]",
                )
        for relationship in concept.get("relationships") or []:
            _ontology_relationship(
                relationship,
                owner=name,
                class_name=class_name,
                concepts=concepts,
                value_types=value_types,
                entity_types=entity_types,
                domain=domain,
                state=state,
                pages=pages,
                links=links,
                snippets=snippets,
                index=index,
                mapping_tables=mapping_tables,
                mapping_columns=mapping_columns,
                rule_counts=rule_counts,
                result=result,
            )
        for constraint in concept.get("requires") or []:
            _rule_page(
                domain,
                state,
                pages,
                index,
                snippets,
                f"{name} constraint",
                str(constraint),
                rule_counts,
            )

    for constraint in ontology.get("requires") or []:
        _rule_page(
            domain,
            state,
            pages,
            index,
            snippets,
            f"{ontology['name']} constraint",
            str(constraint),
            rule_counts,
        )


def _ontology_relationship(
    relationship: Mapping[str, Any],
    *,
    owner: str,
    class_name: str,
    concepts: Mapping[str, Mapping[str, Any]],
    value_types: set[str],
    entity_types: set[str],
    domain: str,
    state: str,
    pages: list[dict[str, Any]],
    links: list[dict[str, Any]],
    snippets: list[dict[str, Any]],
    index: dict[str, str],
    mapping_tables: Mapping[str, str],
    mapping_columns: Mapping[tuple[str, str], str | None],
    rule_counts: dict[str, int],
    result: Result[Any],
) -> None:
    roles = list(relationship.get("roles") or [])
    rel_name = str(relationship["name"])
    path = f"concepts[{owner}].relationships[{rel_name}]"
    if not roles:
        _rule_page(
            domain,
            state,
            pages,
            index,
            snippets,
            f"{owner}.{rel_name}",
            _verbalize(relationship) or f"Unary relationship {owner}.{rel_name}",
            rule_counts,
        )
        return
    target = str(roles[-1].get("concept"))
    extra = roles[:-1]
    if extra:
        result.warn(
            "NARY_RELATIONSHIP",
            "relationship has more than two roles; extra roles are recorded in the page body",
            path,
        )
    if target in value_types or _is_value_type(target, concepts):
        datatype = _value_datatype(target, concepts)
        table = mapping_tables.get(owner)
        column = _mapping_column(mapping_tables, mapping_columns, owner, rel_name)
        _property_page(
            domain,
            state,
            pages,
            index,
            links,
            snippets,
            applies_to=class_name,
            scope=f"concept:{owner}",
            name=rel_name,
            datatype=datatype,
            description=relationship.get("description") or _verbalize(relationship),
            body=_ontology_rel_body(owner, relationship),
            synonyms=[],
            table=table,
            column=column,
        )
        return
    if target not in entity_types and target not in concepts:
        result.warn("UNKNOWN_ROLE", f"role concept {target!r} is not declared", path)
        return
    destination = index.get(f"class:concept:{target}") or index.get(f"class:dataset:{target}")
    if not destination:
        result.warn("RELATIONSHIP_CLASS", f"no class page for {target!r}", path)
        return
    display = page_display_name(rel_name)
    page_id = _page_id(domain, "RELATIONSHIP", f"{class_name}:{destination}", display)
    body = _ontology_rel_body(owner, relationship)
    page = {
        "name": f"pages/{page_id}",
        "domain": domain,
        "display_name": display,
        "description": clip(relationship.get("description") or body, 4096),
        "body": body,
        "page_type": "RELATIONSHIP",
        "origin": class_name,
        "destination": destination,
        "state": state,
    }
    multiplicity = relationship.get("multiplicity")
    if multiplicity in CARDINALITY_TO_UC:
        page["cardinality"] = CARDINALITY_TO_UC[str(multiplicity)]
    _add_page(pages, index, f"rel:concept:{owner}.{rel_name}", page)
    _snippet(snippets, f"concept-rel:{owner}.{rel_name}", display, body, [], [])


def _class_page(
    domain: str,
    state: str,
    name: str,
    description: str,
    synonyms: list[str],
    body: str,
) -> dict[str, Any]:
    display = page_display_name(name)
    page_id = _page_id(domain, "CLASS", "", display)
    return {
        "name": f"pages/{page_id}",
        "domain": domain,
        "display_name": display,
        "description": clip(description, 4096) or display,
        "body": body,
        "synonyms": synonyms,
        "page_type": "CLASS",
        "state": state,
    }


def _property_page(
    domain: str,
    state: str,
    pages: list[dict[str, Any]],
    index: dict[str, str],
    links: list[dict[str, Any]],
    snippets: list[dict[str, Any]],
    *,
    applies_to: str,
    scope: str,
    name: str,
    datatype: str,
    description: str | None,
    body: str,
    synonyms: list[str],
    table: str | None,
    column: str | None,
) -> None:
    display = page_display_name(name)
    page_id = _page_id(domain, "PROPERTY", applies_to, display)
    page: dict[str, Any] = {
        "name": f"pages/{page_id}",
        "domain": domain,
        "display_name": display,
        "description": clip(description or body, 4096),
        "body": body,
        "synonyms": synonyms,
        "page_type": "PROPERTY",
        "datatype": datatype,
        "applies_to": applies_to,
        "state": state,
    }
    if table and column:
        page["data_mapping"] = {
            "asset_type": "ASSET_TYPE_UC_TABLE",
            "asset_id": table,
        }
        page["column"] = column
    _add_page(pages, index, f"prop:{scope}:{name}", page)
    if table:
        links.append(_link(page["name"], "RELATED_ASSETS", "ASSET_TYPE_UC_TABLE", table))
    _snippet(snippets, f"prop:{scope}:{name}", display, body, synonyms, [table] if table else [])


def _rule_page(
    domain: str,
    state: str,
    pages: list[dict[str, Any]],
    index: dict[str, str],
    snippets: list[dict[str, Any]],
    title: str,
    text: str,
    rule_counts: dict[str, int],
) -> None:
    # Several rules can share an owner, so number repeats to keep page and
    # snippet IDs distinct. The first rule keeps the plain title.
    occurrence = rule_counts.get(title, 0) + 1
    rule_counts[title] = occurrence
    key = title if occurrence == 1 else f"{title} {occurrence}"
    display = page_display_name(key)
    page_id = _page_id(domain, "DEFAULT", "", display)
    page = {
        "name": f"pages/{page_id}",
        "domain": domain,
        "display_name": display,
        "description": clip(text, 4096),
        "body": text,
        "page_type": "DEFAULT",
        "state": state,
    }
    _add_page(pages, index, f"rule:{key}", page)
    _snippet(snippets, f"rule:{key}", display, text, [], [])


def _link(page: str, category: str, asset_type: str, asset_id: str) -> dict[str, Any]:
    return {
        "page": page,
        "category": category,
        "asset_type": asset_type,
        "asset_id": asset_id,
    }


def _snippet(
    snippets: list[dict[str, Any]],
    external_id: str,
    title: str,
    body: str,
    synonyms: list[str],
    tables: list[str],
) -> None:
    links = [
        {
            "category": "RELATED_ASSETS",
            "asset_type": "ASSET_TYPE_UC_TABLE",
            "asset_id": table,
        }
        for table in tables[:50]
    ]
    item: dict[str, Any] = {
        "external_id": external_id[:512],
        "snippet": {
            "display_name": page_display_name(title),
            "body": clip_utf8_bytes(body, SNIPPET_BODY_BYTES),
        },
    }
    if synonyms:
        item["snippet"]["synonyms"] = synonyms
    if links:
        item["snippet"]["asset_links"] = links
    snippets.append(item)


SNIPPET_BODY_BYTES = 32768


def clip_utf8_bytes(text: str, limit: int) -> str:
    """Clip text to at most limit UTF-8 bytes without splitting a character."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def _body(owner: Mapping[str, Any], heading: str) -> str:
    parts = [heading]
    if owner.get("description"):
        parts.append(str(owner["description"]))
    sql = expression_sql(owner)
    if sql:
        parts.append(f"Expression: `{sql}`")
    context = owner.get("ai_context")
    if isinstance(context, str) and context.strip():
        parts.append(context.strip())
    elif isinstance(context, Mapping) and context.get("instructions"):
        parts.append(str(context["instructions"]))
    return "\n\n".join(parts)


def _relationship_body(relationship: Mapping[str, Any]) -> str:
    cols = ", ".join(
        f"{left} = {right}"
        for left, right in zip(
            relationship.get("from_columns") or [],
            relationship.get("to_columns") or [],
            strict=False,
        )
    )
    parts = [
        f"Relationship {relationship.get('name')}: "
        f"{relationship.get('from')} -> {relationship.get('to')}"
    ]
    if cols:
        parts.append(f"Join: {cols}")
        import json

        parts.append(
            "Join-Keys: "
            + json.dumps(
                {
                    "from": list(relationship.get("from_columns") or []),
                    "to": list(relationship.get("to_columns") or []),
                },
                separators=(",", ":"),
            )
        )
    if relationship.get("cardinality"):
        parts.append(f"Cardinality: {relationship['cardinality']}")
    if relationship.get("description"):
        parts.append(str(relationship["description"]))
    return "\n\n".join(parts)


def _ontology_class_body(concept: Mapping[str, Any]) -> str:
    parts = [f"Entity type {concept['name']}"]
    if concept.get("description"):
        parts.append(str(concept["description"]))
    if concept.get("extends"):
        parts.append("Extends: " + ", ".join(concept["extends"]))
    if concept.get("identify_by"):
        parts.append("Identified by: " + ", ".join(concept["identify_by"]))
    if concept.get("iri"):
        parts.append(f"IRI: {concept['iri']}")
    return "\n\n".join(parts)


def _ontology_rel_body(owner: str, relationship: Mapping[str, Any]) -> str:
    parts = [f"Relationship {owner}.{relationship['name']}"]
    verbal = _verbalize(relationship)
    if verbal:
        parts.append(verbal)
    roles = relationship.get("roles") or []
    if roles:
        parts.append(
            "Roles: " + ", ".join(str(role.get("name") or role.get("concept")) for role in roles)
        )
    if relationship.get("multiplicity"):
        parts.append(f"Multiplicity: {relationship['multiplicity']}")
    derived = relationship.get("derived_by") or []
    if derived:
        parts.append(f"Derived by: {derived[0]}")
    return "\n\n".join(parts)


def _verbalize(relationship: Mapping[str, Any]) -> str:
    verbal = relationship.get("verbalizes") or []
    if verbal:
        return str(verbal[0])
    return ""


def _is_value_type(name: str, concepts: Mapping[str, Mapping[str, Any]]) -> bool:
    concept = concepts.get(name)
    return bool(concept and concept.get("type") == "ValueType")


def _value_datatype(name: str, concepts: Mapping[str, Mapping[str, Any]]) -> str:
    if name in BUILTIN_VALUE_TYPES:
        return BUILTIN_VALUE_TYPES[name]
    concept = concepts.get(name)
    if not concept:
        return "STRING"
    for parent in concept.get("extends") or []:
        if parent in BUILTIN_VALUE_TYPES:
            return BUILTIN_VALUE_TYPES[parent]
        if parent in concepts:
            return _value_datatype(parent, concepts)
    return "STRING"


def _mapping_tables(
    mapping: Mapping[str, Any] | None, catalog_payload: Mapping[str, Any]
) -> dict[str, str]:
    tables = dict(catalog_payload.get("dataset_tables") or {})
    if not mapping:
        return tables
    for concept_mapping in mapping.get("concept_mappings") or []:
        concept = concept_mapping.get("concept")
        if not concept:
            continue
        dataset = _mapping_dataset(concept_mapping)
        if dataset and dataset in tables:
            tables[str(concept)] = tables[dataset]
            tables[f"column:{concept}"] = dataset
    return tables


def _mapping_dataset(concept_mapping: Mapping[str, Any]) -> str | None:
    for object_mapping in concept_mapping.get("object_mappings") or []:
        found = _expression_dataset(object_mapping)
        if found:
            return found
    for link in concept_mapping.get("link_mappings") or []:
        found = _expression_dataset(link.get("object_mapping") or {})
        if found:
            return found
    return None


def _expression_dataset(node: Any) -> str | None:
    if isinstance(node, Mapping):
        expression = node.get("expression")
        if isinstance(expression, str) and "." in expression:
            return expression.split(".", 1)[0]
        for value in node.values():
            found = _expression_dataset(value)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _expression_dataset(item)
            if found:
                return found
    return None


def _mapping_columns(
    mapping: Mapping[str, Any] | None, catalog_payload: Mapping[str, Any]
) -> dict[tuple[str, str], str | None]:
    """Map (concept, relationship) to the Unity Catalog column it is grounded to.

    A value of None marks a relationship whose mapping is not a single column of
    the mapped table, so the property is left without column grounding.
    """
    columns: dict[tuple[str, str], str | None] = {}
    if not mapping:
        return columns
    dataset_tables = catalog_payload.get("dataset_tables") or {}
    table_columns = _table_columns(catalog_payload)

    def record(concept: str, relationship: Any, expression: Any) -> None:
        if not relationship:
            return
        key = (concept, str(relationship))
        resolved = _resolve_column(expression, dataset_tables, table_columns)
        if key in columns and columns[key] != resolved:
            # Conflicting mappings cannot be grounded to one column.
            columns[key] = None
        else:
            columns[key] = resolved

    def walk_object(concept: str, node: Any) -> None:
        if not isinstance(node, Mapping):
            return
        for referent in node.get("referent_mappings") or []:
            if not isinstance(referent, Mapping):
                continue
            if "expression" in referent:
                record(concept, referent.get("relationship"), referent.get("expression"))
            elif referent.get("referent_mappings") is not None:
                walk_object(concept, referent)

    def walk_children(concept: str, node: Any) -> None:
        if not isinstance(node, Mapping):
            return
        for link in node.get("link_mappings") or []:
            if not isinstance(link, Mapping):
                continue
            walk_children(concept, link.get("object_mapping"))
            for child in link.get("children") or []:
                if not isinstance(child, Mapping):
                    continue
                target = child.get("object_mapping") or {}
                if not isinstance(target, Mapping):
                    continue
                if "expression" in target:
                    record(concept, child.get("relationship"), target.get("expression"))
                walk_children(concept, target)

    for concept_mapping in mapping.get("concept_mappings") or []:
        if not isinstance(concept_mapping, Mapping) or not concept_mapping.get("concept"):
            continue
        concept = str(concept_mapping["concept"])
        for node in concept_mapping.get("object_mappings") or []:
            walk_object(concept, node)
        walk_object(concept, concept_mapping)
        walk_children(concept, concept_mapping)
    return columns


def _table_columns(catalog_payload: Mapping[str, Any]) -> dict[str, set[str]]:
    columns: dict[str, set[str]] = {}
    for table in catalog_payload.get("tables") or []:
        if not isinstance(table, Mapping) or table.get("table_type") == "METRIC_VIEW":
            continue
        full = f"{table.get('catalog_name')}.{table.get('schema_name')}.{table.get('name')}"
        columns[full] = {
            str(column["name"]) for column in table.get("columns") or [] if "name" in column
        }
    return columns


_IDENT = r'(?:`[^`]+`|"[^"]+"|[\w$]+)'
_SIMPLE_COLUMN = re.compile(
    r"^\s*(?P<dataset>" + _IDENT + r")\s*\.\s*(?P<column>" + _IDENT + r")\s*(?:WHERE\b.*)?$",
    re.IGNORECASE | re.DOTALL,
)


def _resolve_column(
    expression: Any,
    dataset_tables: Mapping[str, str],
    table_columns: Mapping[str, set[str]],
) -> str | None:
    if not isinstance(expression, str):
        return None
    match = _SIMPLE_COLUMN.match(expression)
    if not match:
        return None
    dataset = match.group("dataset").strip('`"')
    column = match.group("column").strip('`"')
    table = dataset_tables.get(dataset)
    if table is None:
        return None
    try:
        normalized = uc_ident(column)
    except ConversionError:
        return None
    known = table_columns.get(table)
    if known is not None and normalized not in known:
        return None
    return normalized


def _mapping_column(
    mapping_tables: Mapping[str, str],
    mapping_columns: Mapping[tuple[str, str], str | None],
    concept: str,
    relationship: str,
) -> str | None:
    if not mapping_tables.get(f"column:{concept}"):
        return None
    return mapping_columns.get((concept, relationship))
