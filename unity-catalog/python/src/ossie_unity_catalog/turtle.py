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

"""Export and import Unity Ontology Turtle in the knowledge-vocabulary."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rdflib import RDF, RDFS, BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, SKOS, XSD

from ossie_unity_catalog.errors import ConversionError
from ossie_unity_catalog.names import DEFAULT_METASTORE_ID, stable_uuid

UC = Namespace("https://unitycatalog.io/ns/knowledge#")
DCTERMS = Namespace("http://purl.org/dc/terms/")
DCAT = Namespace("http://www.w3.org/ns/dcat#")

PAGE_TYPE_INDIVIDUAL = {
    "DEFAULT": UC.DefaultPage,
    "CLASS": UC.ClassPage,
    "PROPERTY": UC.PropertyPage,
    "RELATIONSHIP": UC.RelationshipPage,
}
STATE_INDIVIDUAL = {"DRAFT": UC.DraftState, "PUBLISHED": UC.Published}
CARDINALITY_INDIVIDUAL = {
    "MANY_TO_ONE": UC.ManyToOne,
    "ONE_TO_MANY": UC.OneToMany,
    "ONE_TO_ONE": UC.OneToOne,
    "MANY_TO_MANY": UC.ManyToMany,
}
LINK_CATEGORY = {
    "SOURCE": UC.SourceLink,
    "RELATED_ASSETS": UC.RelatedAssets,
    "DATA_MAPPING": UC.DataMapping,
    "CHILD_OF": UC.ChildOf,
    "EQUIVALENT_TO": UC.EquivalentTo,
    "REPLACES": UC.Replaces,
    "CHILD_RELATIONSHIP_OF": UC.ChildRelationshipOf,
    "EQUIVALENT_RELATIONSHIP": UC.EquivalentRelationship,
}
ASSET_TYPE = {
    "ASSET_TYPE_UC_TABLE": UC.UcTable,
    "ASSET_TYPE_EXTERNAL_URL": UC.ExternalUrl,
    "ASSET_TYPE_ACCOUNT_PAGE": UC.AccountPage,
}
DATATYPE_XSD = {
    "STRING": XSD.string,
    "INT": XSD.integer,
    "DECIMAL": XSD.decimal,
    "FLOAT": XSD.float,
    "BOOLEAN": XSD.boolean,
    "DATE": XSD.date,
    "DATETIME": XSD.dateTime,
    "URI": XSD.anyURI,
}


def iri_base(metastore_id: str) -> str:
    return f"urn:unitycatalog:{metastore_id}:"


def export_turtle(bundle: Mapping[str, Any], metastore_id: str | None = None) -> str:
    """Serialize domains, pages, and page links as Unity Ontology Turtle."""
    metastore = metastore_id or bundle.get("metastore_id") or DEFAULT_METASTORE_ID
    base = iri_base(metastore)
    graph = Graph()
    graph.bind("uc", UC)
    graph.bind("skos", SKOS)
    graph.bind("dcterms", DCTERMS)
    graph.bind("dcat", DCAT)
    graph.bind("rdfs", RDFS)
    graph.bind("owl", OWL)
    graph.bind("xsd", XSD)

    domain = bundle["domain"]
    domain_id = domain["domain_id"]
    domain_iri = URIRef(f"{base}domains/{domain_id}")
    create = domain["create"]
    graph.add((domain_iri, RDF.type, SKOS.ConceptScheme))
    graph.add((domain_iri, RDF.type, UC.Domain))
    graph.add((domain_iri, SKOS.prefLabel, Literal(domain_id)))
    graph.add((domain_iri, UC.tagKey, Literal(create["tag_key"])))
    graph.add((domain_iri, UC.draft, Literal(bool(create.get("draft", False)))))
    if create.get("subtitle"):
        graph.add((domain_iri, UC.subtitle, Literal(create["subtitle"])))
    if create.get("description"):
        graph.add((domain_iri, RDFS.comment, Literal(create["description"])))

    pages = {page["name"]: page for page in bundle.get("pages") or []}
    tables: dict[str, URIRef] = {}

    def table_iri(full_name: str) -> URIRef:
        if full_name not in tables:
            table_id = stable_uuid("table", full_name)
            iri = URIRef(f"{base}tables/{table_id}")
            tables[full_name] = iri
            graph.add((iri, RDF.type, UC.Table))
            graph.add((iri, RDF.type, DCAT.Dataset))
            graph.add((iri, RDFS.label, Literal(full_name)))
            graph.add((iri, UC.fullName, Literal(full_name)))
        return tables[full_name]

    def page_iri(name: str) -> URIRef:
        page_id = name.split("/", 1)[-1]
        return URIRef(f"{base}pages/{page_id}")

    for page in bundle.get("pages") or []:
        iri = page_iri(page["name"])
        graph.add((iri, RDF.type, SKOS.Concept))
        graph.add((iri, RDF.type, UC.Page))
        graph.add((iri, SKOS.inScheme, domain_iri))
        graph.add((iri, SKOS.prefLabel, Literal(page["display_name"])))
        graph.add((iri, RDFS.label, Literal(page["display_name"])))
        page_type = page.get("page_type") or "DEFAULT"
        graph.add((iri, UC.pageType, PAGE_TYPE_INDIVIDUAL[page_type]))
        graph.add((iri, UC.state, STATE_INDIVIDUAL[page.get("state") or "DRAFT"]))
        if page.get("description"):
            graph.add((iri, SKOS.definition, Literal(page["description"])))
            graph.add((iri, RDFS.comment, Literal(page["description"])))
        if page.get("body"):
            graph.add((iri, SKOS.scopeNote, Literal(page["body"])))
        for synonym in page.get("synonyms") or []:
            graph.add((iri, SKOS.altLabel, Literal(synonym)))
        if page_type == "CLASS":
            graph.add((iri, RDF.type, OWL.Class))
        elif page_type == "PROPERTY":
            graph.add((iri, RDF.type, OWL.DatatypeProperty))
            if page.get("applies_to"):
                graph.add((iri, RDFS.domain, page_iri(page["applies_to"])))
            datatype = page.get("datatype") or "STRING"
            graph.add((iri, RDFS.range, DATATYPE_XSD.get(datatype, XSD.string)))
            mapping = page.get("data_mapping") or {}
            if mapping.get("asset_id"):
                graph.add((iri, UC.mapsTo, table_iri(mapping["asset_id"])))
                if page.get("column"):
                    column_iri = URIRef(
                        f"{table_iri(mapping['asset_id'])}/columns/{page['column']}"
                    )
                    graph.add((iri, UC.mapsToColumn, column_iri))
        elif page_type == "RELATIONSHIP":
            graph.add((iri, RDF.type, OWL.ObjectProperty))
            cardinality = page.get("cardinality")
            if cardinality == "MANY_TO_ONE":
                graph.add((iri, RDF.type, OWL.FunctionalProperty))
            elif cardinality == "ONE_TO_MANY":
                graph.add((iri, RDF.type, OWL.InverseFunctionalProperty))
            elif cardinality == "ONE_TO_ONE":
                graph.add((iri, RDF.type, OWL.FunctionalProperty))
                graph.add((iri, RDF.type, OWL.InverseFunctionalProperty))
            if cardinality in CARDINALITY_INDIVIDUAL:
                graph.add((iri, UC.cardinality, CARDINALITY_INDIVIDUAL[cardinality]))
            if page.get("origin"):
                graph.add((iri, RDFS.domain, page_iri(page["origin"])))
            if page.get("destination"):
                graph.add((iri, RDFS.range, page_iri(page["destination"])))
            if page.get("axioms"):
                graph.add((iri, UC.axioms, Literal(page["axioms"])))

    for link in bundle.get("page_links") or []:
        page = pages.get(link["page"])
        if page is None:
            continue
        iri = page_iri(link["page"])
        category = link["category"]
        asset_type = link["asset_type"]
        asset_id = link["asset_id"]
        if asset_type == "ASSET_TYPE_UC_TABLE":
            asset = table_iri(asset_id)
        elif asset_type == "ASSET_TYPE_ACCOUNT_PAGE":
            asset = page_iri(asset_id)
        else:
            asset = URIRef(asset_id)
        node = BNode(stable_uuid("link", link["page"], category, asset_type, asset_id))
        graph.add((iri, UC.assetLink, node))
        graph.add((node, UC.asset, asset))
        graph.add((node, UC.category, LINK_CATEGORY[category]))
        graph.add((node, UC.assetType, ASSET_TYPE[asset_type]))
        graph.add((node, UC.assetScopeId, Literal(metastore)))
        if category == "DATA_MAPPING" and asset_type == "ASSET_TYPE_UC_TABLE":
            graph.add((iri, UC.mapsTo, asset))
        elif category == "CHILD_OF":
            graph.add((iri, RDFS.subClassOf, asset))
        elif category == "EQUIVALENT_TO":
            graph.add((iri, OWL.equivalentClass, asset))
        elif category == "REPLACES":
            graph.add((iri, DCTERMS.replaces, asset))
        elif category == "CHILD_RELATIONSHIP_OF":
            graph.add((iri, RDFS.subPropertyOf, asset))
        elif category == "EQUIVALENT_RELATIONSHIP":
            graph.add((iri, OWL.equivalentProperty, asset))

    return serialize_graph(graph)


_PREFIXES = (
    ("uc", "https://unitycatalog.io/ns/knowledge#"),
    ("rdf", "http://www.w3.org/1999/02/22-rdf-syntax-ns#"),
    ("rdfs", "http://www.w3.org/2000/01/rdf-schema#"),
    ("owl", "http://www.w3.org/2002/07/owl#"),
    ("skos", "http://www.w3.org/2004/02/skos/core#"),
    ("dcterms", "http://purl.org/dc/terms/"),
    ("dcat", "http://www.w3.org/ns/dcat#"),
    ("xsd", "http://www.w3.org/2001/XMLSchema#"),
)


def serialize_graph(graph: Graph) -> str:
    """Write a deterministic Turtle document both language ports can match."""
    lines = [f"@prefix {prefix}: <{iri}> ." for prefix, iri in _PREFIXES]
    lines.append("")
    grouped: dict[str, list[tuple[str, str]]] = {}
    for subject, predicate, obj in graph:
        grouped.setdefault(_term(subject), []).append((_term(predicate), _term(obj)))
    for subject in sorted(grouped):
        pairs = sorted(set(grouped[subject]))
        lines.append(f"{subject}")
        for index, (predicate, obj) in enumerate(pairs):
            ending = " ." if index == len(pairs) - 1 else " ;"
            lines.append(f"  {predicate} {obj}{ending}")
        lines.append("")
    lines.append("[] a uc:ExportPage .")
    lines.append("")
    return "\n".join(lines)


def _term(node: Any) -> str:
    if isinstance(node, BNode):
        label = "".join(ch for ch in str(node) if ch.isalnum())
        return f"_:b{label}"
    if isinstance(node, URIRef):
        text = str(node)
        if text == str(RDF.type):
            return "a"
        for prefix, iri in _PREFIXES:
            if text.startswith(iri):
                local = text[len(iri) :]
                if local and all(ch.isalnum() or ch in "_-" for ch in local):
                    return f"{prefix}:{local}"
        return f"<{text}>"
    if isinstance(node, Literal):
        if node.datatype == XSD.boolean:
            return "true" if bool(node) else "false"
        escaped = (
            str(node)
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
        return f'"{escaped}"'
    return f'"{node}"'


def import_turtle(text: str) -> dict[str, Any]:
    """Parse Unity Ontology Turtle into a knowledge bundle fragment."""
    graph = Graph()
    try:
        graph.parse(data=text, format="turtle")
    except Exception as error:
        raise ConversionError(f"invalid Turtle: {error}") from error

    domains = []
    for subject in graph.subjects(RDF.type, UC.Domain):
        domain_id = str(subject).rsplit("/", 1)[-1]
        tag = _literal(graph, subject, UC.tagKey) or domain_id
        domains.append(
            {
                "domain_id": domain_id,
                "create": {
                    "tag_key": tag,
                    "draft": _literal(graph, subject, UC.draft) == "true",
                    "subtitle": _literal(graph, subject, UC.subtitle),
                    "description": _literal(graph, subject, RDFS.comment),
                },
            }
        )
    if not domains:
        raise ConversionError("Turtle export contains no uc:Domain")

    tables = {
        str(subject): _literal(graph, subject, UC.fullName) or _literal(graph, subject, RDFS.label)
        for subject in graph.subjects(RDF.type, UC.Table)
    }

    pages = []
    page_links = []
    for subject in graph.subjects(RDF.type, UC.Page):
        page_id = str(subject).rsplit("/", 1)[-1]
        page_type = _page_type(graph, subject)
        domain_iri = next(graph.objects(subject, SKOS.inScheme), None)
        domain = (
            f"domains/{str(domain_iri).rsplit('/', 1)[-1]}"
            if domain_iri is not None
            else f"domains/{domains[0]['domain_id']}"
        )
        page: dict[str, Any] = {
            "name": f"pages/{page_id}",
            "domain": domain,
            "display_name": _literal(graph, subject, SKOS.prefLabel)
            or _literal(graph, subject, RDFS.label)
            or page_id,
            "page_type": page_type,
            "state": _state(graph, subject),
        }
        description = _literal(graph, subject, SKOS.definition) or _literal(
            graph, subject, RDFS.comment
        )
        if description:
            page["description"] = description
        body = _literal(graph, subject, SKOS.scopeNote)
        if body:
            page["body"] = body
        synonyms = sorted(
            str(value) for value in graph.objects(subject, SKOS.altLabel) if str(value)
        )
        if synonyms:
            page["synonyms"] = synonyms
        if page_type == "CLASS" and not page.get("description"):
            page["description"] = page["display_name"]
        if page_type == "PROPERTY":
            page["datatype"] = _datatype(graph, subject)
            domain_page = next(graph.objects(subject, RDFS.domain), None)
            if domain_page is not None:
                page["applies_to"] = f"pages/{str(domain_page).rsplit('/', 1)[-1]}"
            maps_to = next(graph.objects(subject, UC.mapsTo), None)
            if maps_to is not None and tables.get(str(maps_to)):
                page["data_mapping"] = {
                    "asset_type": "ASSET_TYPE_UC_TABLE",
                    "asset_id": tables[str(maps_to)],
                }
            column_iri = next(graph.objects(subject, UC.mapsToColumn), None)
            if column_iri is not None:
                page["column"] = str(column_iri).rsplit("/", 1)[-1]
        if page_type == "RELATIONSHIP":
            origin = next(graph.objects(subject, RDFS.domain), None)
            destination = next(graph.objects(subject, RDFS.range), None)
            if origin is not None:
                page["origin"] = f"pages/{str(origin).rsplit('/', 1)[-1]}"
            if destination is not None:
                page["destination"] = f"pages/{str(destination).rsplit('/', 1)[-1]}"
            cardinality = next(graph.objects(subject, UC.cardinality), None)
            if cardinality is not None:
                page["cardinality"] = _cardinality(cardinality)
            axioms = _literal(graph, subject, UC.axioms)
            if axioms:
                page["axioms"] = axioms
        pages.append(page)

        for node in graph.objects(subject, UC.assetLink):
            asset = next(graph.objects(node, UC.asset), None)
            category = next(graph.objects(node, UC.category), None)
            asset_type = next(graph.objects(node, UC.assetType), None)
            if asset is None or category is None or asset_type is None:
                continue
            page_links.append(
                {
                    "page": page["name"],
                    "category": _link_category(category),
                    "asset_type": _asset_type(asset_type),
                    "asset_id": _asset_id(asset, tables),
                }
            )

    pages.sort(key=lambda item: (item["page_type"], item["display_name"], item["name"]))
    return {
        "domain": domains[0],
        "pages": pages,
        "page_links": page_links,
        "tables": [{"full_name": name} for name in sorted(filter(None, tables.values()))],
    }


def _literal(graph: Graph, subject: Any, predicate: Any) -> str | None:
    value = next(graph.objects(subject, predicate), None)
    if value is None:
        return None
    return str(value)


def _page_type(graph: Graph, subject: Any) -> str:
    individual = next(graph.objects(subject, UC.pageType), None)
    mapping = {
        UC.ClassPage: "CLASS",
        UC.PropertyPage: "PROPERTY",
        UC.RelationshipPage: "RELATIONSHIP",
        UC.DefaultPage: "DEFAULT",
    }
    if individual in mapping:
        return mapping[individual]
    types = set(graph.objects(subject, RDF.type))
    if OWL.Class in types:
        return "CLASS"
    if OWL.DatatypeProperty in types:
        return "PROPERTY"
    if OWL.ObjectProperty in types:
        return "RELATIONSHIP"
    return "DEFAULT"


def _state(graph: Graph, subject: Any) -> str:
    individual = next(graph.objects(subject, UC.state), None)
    if individual == UC.Published:
        return "PUBLISHED"
    return "DRAFT"


def _datatype(graph: Graph, subject: Any) -> str:
    range_iri = next(graph.objects(subject, RDFS.range), None)
    reverse = {value: key for key, value in DATATYPE_XSD.items()}
    if range_iri in reverse:
        return reverse[range_iri]
    if range_iri == XSD.integer:
        return "INT"
    return "STRING"


def _cardinality(individual: Any) -> str:
    mapping = {value: key for key, value in CARDINALITY_INDIVIDUAL.items()}
    return mapping.get(individual, "MANY_TO_ONE")


def _link_category(individual: Any) -> str:
    mapping = {value: key for key, value in LINK_CATEGORY.items()}
    return mapping.get(individual, "RELATED_ASSETS")


def _asset_type(individual: Any) -> str:
    mapping = {value: key for key, value in ASSET_TYPE.items()}
    return mapping.get(individual, "ASSET_TYPE_UC_TABLE")


def _asset_id(asset: Any, tables: Mapping[str, str | None]) -> str:
    text = str(asset)
    if text in tables and tables[text]:
        return str(tables[text])
    if "/pages/" in text:
        return f"pages/{text.rsplit('/', 1)[-1]}"
    return text
