// Licensed to the Apache Software Foundation (ASF) under one
// or more contributor license agreements.  See the NOTICE file
// distributed with this work for additional information
// regarding copyright ownership.  The ASF licenses this file
// to you under the Apache License, Version 2.0 (the
// "License"); you may not use this file except in compliance
// with the License.  You may obtain a copy of the License at
//
//   http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing,
// software distributed under the License is distributed on an
// "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
// KIND, either express or implied.  See the License for the
// specific language governing permissions and limitations
// under the License.

use std::collections::{BTreeMap, BTreeSet};

use oxrdf::{Literal, Term};
use serde_json::{json, Value};

use crate::error::ConversionError;
use crate::names::{stable_uuid, DEFAULT_METASTORE_ID};

const PREFIXES: &[(&str, &str)] = &[
    ("uc", "https://unitycatalog.io/ns/knowledge#"),
    ("rdf", "http://www.w3.org/1999/02/22-rdf-syntax-ns#"),
    ("rdfs", "http://www.w3.org/2000/01/rdf-schema#"),
    ("owl", "http://www.w3.org/2002/07/owl#"),
    ("skos", "http://www.w3.org/2004/02/skos/core#"),
    ("dcterms", "http://purl.org/dc/terms/"),
    ("dcat", "http://www.w3.org/ns/dcat#"),
    ("xsd", "http://www.w3.org/2001/XMLSchema#"),
];

pub fn export_turtle(bundle: &Value, metastore_id: Option<&str>) -> String {
    let metastore = metastore_id
        .or_else(|| bundle.get("metastore_id").and_then(Value::as_str))
        .unwrap_or(DEFAULT_METASTORE_ID);
    let base = format!("urn:unitycatalog:{metastore}:");
    let mut triples: Vec<(String, String, String)> = Vec::new();
    let domain = &bundle["domain"];
    let domain_id = domain["domain_id"].as_str().unwrap_or("");
    let domain_iri = format!("<{base}domains/{domain_id}>");
    let create = &domain["create"];
    triples.push((domain_iri.clone(), "a".into(), "skos:ConceptScheme".into()));
    triples.push((domain_iri.clone(), "a".into(), "uc:Domain".into()));
    triples.push((
        domain_iri.clone(),
        "skos:prefLabel".into(),
        literal(domain_id),
    ));
    triples.push((
        domain_iri.clone(),
        "uc:tagKey".into(),
        literal(create["tag_key"].as_str().unwrap_or(domain_id)),
    ));
    triples.push((
        domain_iri.clone(),
        "uc:draft".into(),
        if create
            .get("draft")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            "true".into()
        } else {
            "false".into()
        },
    ));
    if let Some(subtitle) = create.get("subtitle").and_then(Value::as_str) {
        triples.push((domain_iri.clone(), "uc:subtitle".into(), literal(subtitle)));
    }
    if let Some(description) = create.get("description").and_then(Value::as_str) {
        triples.push((
            domain_iri.clone(),
            "rdfs:comment".into(),
            literal(description),
        ));
    }

    let mut tables: BTreeMap<String, String> = BTreeMap::new();
    let pages = bundle
        .get("pages")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    for page in &pages {
        let iri = page_iri(&base, page["name"].as_str().unwrap_or(""));
        triples.push((iri.clone(), "a".into(), "skos:Concept".into()));
        triples.push((iri.clone(), "a".into(), "uc:Page".into()));
        triples.push((iri.clone(), "skos:inScheme".into(), domain_iri.clone()));
        let display = page["display_name"].as_str().unwrap_or("");
        triples.push((iri.clone(), "skos:prefLabel".into(), literal(display)));
        triples.push((iri.clone(), "rdfs:label".into(), literal(display)));
        let page_type = page
            .get("page_type")
            .and_then(Value::as_str)
            .unwrap_or("DEFAULT");
        triples.push((iri.clone(), "uc:pageType".into(), page_type_term(page_type)));
        let state = page.get("state").and_then(Value::as_str).unwrap_or("DRAFT");
        triples.push((
            iri.clone(),
            "uc:state".into(),
            if state == "PUBLISHED" {
                "uc:Published".into()
            } else {
                "uc:DraftState".into()
            },
        ));
        if let Some(description) = page.get("description").and_then(Value::as_str) {
            triples.push((iri.clone(), "skos:definition".into(), literal(description)));
            triples.push((iri.clone(), "rdfs:comment".into(), literal(description)));
        }
        if let Some(body) = page.get("body").and_then(Value::as_str) {
            triples.push((iri.clone(), "skos:scopeNote".into(), literal(body)));
        }
        for synonym in page
            .get("synonyms")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            if let Some(synonym) = synonym.as_str() {
                triples.push((iri.clone(), "skos:altLabel".into(), literal(synonym)));
            }
        }
        match page_type {
            "CLASS" => triples.push((iri.clone(), "a".into(), "owl:Class".into())),
            "PROPERTY" => {
                triples.push((iri.clone(), "a".into(), "owl:DatatypeProperty".into()));
                if let Some(applies) = page.get("applies_to").and_then(Value::as_str) {
                    triples.push((iri.clone(), "rdfs:domain".into(), page_iri(&base, applies)));
                }
                triples.push((
                    iri.clone(),
                    "rdfs:range".into(),
                    xsd_range(
                        page.get("datatype")
                            .and_then(Value::as_str)
                            .unwrap_or("STRING"),
                    ),
                ));
                if let Some(asset) = page
                    .pointer("/data_mapping/asset_id")
                    .and_then(Value::as_str)
                {
                    let table = table_iri(&base, asset, &mut tables, &mut triples);
                    triples.push((iri.clone(), "uc:mapsTo".into(), table.clone()));
                    if let Some(column) = page.get("column").and_then(Value::as_str) {
                        let inner = table.trim_matches(|ch| ch == '<' || ch == '>');
                        triples.push((
                            iri.clone(),
                            "uc:mapsToColumn".into(),
                            format!("<{inner}/columns/{column}>"),
                        ));
                    }
                }
            }
            "RELATIONSHIP" => {
                triples.push((iri.clone(), "a".into(), "owl:ObjectProperty".into()));
                match page.get("cardinality").and_then(Value::as_str) {
                    Some("MANY_TO_ONE") => {
                        triples.push((iri.clone(), "a".into(), "owl:FunctionalProperty".into()))
                    }
                    Some("ONE_TO_MANY") => triples.push((
                        iri.clone(),
                        "a".into(),
                        "owl:InverseFunctionalProperty".into(),
                    )),
                    Some("ONE_TO_ONE") => {
                        triples.push((iri.clone(), "a".into(), "owl:FunctionalProperty".into()));
                        triples.push((
                            iri.clone(),
                            "a".into(),
                            "owl:InverseFunctionalProperty".into(),
                        ));
                    }
                    _ => {}
                }
                if let Some(cardinality) = page.get("cardinality").and_then(Value::as_str) {
                    triples.push((
                        iri.clone(),
                        "uc:cardinality".into(),
                        cardinality_term(cardinality),
                    ));
                }
                if let Some(origin) = page.get("origin").and_then(Value::as_str) {
                    triples.push((iri.clone(), "rdfs:domain".into(), page_iri(&base, origin)));
                }
                if let Some(destination) = page.get("destination").and_then(Value::as_str) {
                    triples.push((
                        iri.clone(),
                        "rdfs:range".into(),
                        page_iri(&base, destination),
                    ));
                }
                if let Some(axioms) = page.get("axioms").and_then(Value::as_str) {
                    triples.push((iri.clone(), "uc:axioms".into(), literal(axioms)));
                }
            }
            _ => {}
        }
    }

    let page_names: BTreeSet<String> = pages
        .iter()
        .filter_map(|page| page.get("name").and_then(Value::as_str).map(str::to_string))
        .collect();
    for link in bundle
        .get("page_links")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let page = link["page"].as_str().unwrap_or("");
        if !page_names.contains(page) {
            continue;
        }
        let iri = page_iri(&base, page);
        let category = link["category"].as_str().unwrap_or("");
        let asset_type = link["asset_type"].as_str().unwrap_or("");
        let asset_id = link["asset_id"].as_str().unwrap_or("");
        let asset = match asset_type {
            "ASSET_TYPE_UC_TABLE" => table_iri(&base, asset_id, &mut tables, &mut triples),
            "ASSET_TYPE_ACCOUNT_PAGE" => page_iri(&base, asset_id),
            _ => format!("<{asset_id}>"),
        };
        let node = format!(
            "_:b{}",
            stable_uuid(&["link", page, category, asset_type, asset_id]).replace('-', "")
        );
        triples.push((iri.clone(), "uc:assetLink".into(), node.clone()));
        triples.push((node.clone(), "uc:asset".into(), asset.clone()));
        triples.push((node.clone(), "uc:category".into(), category_term(category)));
        triples.push((
            node.clone(),
            "uc:assetType".into(),
            asset_type_term(asset_type),
        ));
        triples.push((node, "uc:assetScopeId".into(), literal(metastore)));
        match category {
            "DATA_MAPPING" if asset_type == "ASSET_TYPE_UC_TABLE" => {
                triples.push((iri, "uc:mapsTo".into(), asset));
            }
            "CHILD_OF" => triples.push((iri, "rdfs:subClassOf".into(), asset)),
            "EQUIVALENT_TO" => triples.push((iri, "owl:equivalentClass".into(), asset)),
            "REPLACES" => triples.push((iri, "dcterms:replaces".into(), asset)),
            "CHILD_RELATIONSHIP_OF" => triples.push((iri, "rdfs:subPropertyOf".into(), asset)),
            "EQUIVALENT_RELATIONSHIP" => {
                triples.push((iri, "owl:equivalentProperty".into(), asset))
            }
            _ => {}
        }
    }
    serialize(&triples)
}

fn table_iri(
    base: &str,
    full_name: &str,
    tables: &mut BTreeMap<String, String>,
    triples: &mut Vec<(String, String, String)>,
) -> String {
    if let Some(iri) = tables.get(full_name) {
        return iri.clone();
    }
    let iri = format!("<{base}tables/{}>", stable_uuid(&["table", full_name]));
    tables.insert(full_name.to_string(), iri.clone());
    triples.push((iri.clone(), "a".into(), "uc:Table".into()));
    triples.push((iri.clone(), "a".into(), "dcat:Dataset".into()));
    triples.push((iri.clone(), "rdfs:label".into(), literal(full_name)));
    triples.push((iri.clone(), "uc:fullName".into(), literal(full_name)));
    iri
}

fn page_iri(base: &str, name: &str) -> String {
    let id = name.rsplit('/').next().unwrap_or(name);
    format!("<{base}pages/{id}>")
}

fn literal(text: &str) -> String {
    let escaped = text
        .replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('\n', "\\n")
        .replace('\r', "\\r");
    format!("\"{escaped}\"")
}

fn serialize(triples: &[(String, String, String)]) -> String {
    let mut lines: Vec<String> = PREFIXES
        .iter()
        .map(|(prefix, iri)| format!("@prefix {prefix}: <{iri}> ."))
        .collect();
    lines.push(String::new());
    let mut grouped: BTreeMap<String, BTreeSet<(String, String)>> = BTreeMap::new();
    for (subject, predicate, object) in triples {
        grouped
            .entry(subject.clone())
            .or_default()
            .insert((predicate.clone(), object.clone()));
    }
    for (subject, pairs) in grouped {
        lines.push(subject);
        let pairs: Vec<_> = pairs.into_iter().collect();
        for (index, (predicate, object)) in pairs.iter().enumerate() {
            let ending = if index + 1 == pairs.len() { " ." } else { " ;" };
            lines.push(format!("  {predicate} {object}{ending}"));
        }
        lines.push(String::new());
    }
    lines.push("[] a uc:ExportPage .".into());
    lines.push(String::new());
    lines.join("\n")
}

fn page_type_term(page_type: &str) -> String {
    match page_type {
        "CLASS" => "uc:ClassPage".into(),
        "PROPERTY" => "uc:PropertyPage".into(),
        "RELATIONSHIP" => "uc:RelationshipPage".into(),
        _ => "uc:DefaultPage".into(),
    }
}

fn cardinality_term(value: &str) -> String {
    match value {
        "ONE_TO_MANY" => "uc:OneToMany".into(),
        "ONE_TO_ONE" => "uc:OneToOne".into(),
        "MANY_TO_MANY" => "uc:ManyToMany".into(),
        _ => "uc:ManyToOne".into(),
    }
}

fn category_term(value: &str) -> String {
    match value {
        "SOURCE" => "uc:SourceLink".into(),
        "DATA_MAPPING" => "uc:DataMapping".into(),
        "CHILD_OF" => "uc:ChildOf".into(),
        "EQUIVALENT_TO" => "uc:EquivalentTo".into(),
        "REPLACES" => "uc:Replaces".into(),
        "CHILD_RELATIONSHIP_OF" => "uc:ChildRelationshipOf".into(),
        "EQUIVALENT_RELATIONSHIP" => "uc:EquivalentRelationship".into(),
        _ => "uc:RelatedAssets".into(),
    }
}

fn asset_type_term(value: &str) -> String {
    match value {
        "ASSET_TYPE_EXTERNAL_URL" => "uc:ExternalUrl".into(),
        "ASSET_TYPE_ACCOUNT_PAGE" => "uc:AccountPage".into(),
        _ => "uc:UcTable".into(),
    }
}

fn xsd_range(datatype: &str) -> String {
    match datatype {
        "INT" => "xsd:integer".into(),
        "DECIMAL" => "xsd:decimal".into(),
        "FLOAT" => "xsd:float".into(),
        "BOOLEAN" => "xsd:boolean".into(),
        "DATE" => "xsd:date".into(),
        "DATETIME" => "xsd:dateTime".into(),
        "URI" => "xsd:anyURI".into(),
        _ => "xsd:string".into(),
    }
}

pub fn import_turtle(text: &str) -> Result<Value, ConversionError> {
    let mut domains = Vec::new();
    let mut pages = Vec::new();
    let mut links = Vec::new();
    let mut tables = BTreeMap::new();
    let mut page_props: BTreeMap<String, Vec<(String, Object)>> = BTreeMap::new();
    let parser = oxttl::TurtleParser::new().for_slice(text.as_bytes());
    for triple in parser {
        let triple = triple.map_err(|error| ConversionError(format!("invalid Turtle: {error}")))?;
        let subject = triple.subject.to_string();
        let predicate = triple.predicate.to_string();
        // Keep the parser's decoded literal value instead of its escaped
        // serialization, so backslashes and control characters survive.
        let object = match &triple.object {
            Term::Literal(literal) => Object::Literal(literal_value(literal)),
            other => Object::Term(other.to_string()),
        };
        page_props
            .entry(subject)
            .or_default()
            .push((predicate, object));
    }
    if page_props.is_empty() {
        return Err(ConversionError("invalid Turtle: empty graph".into()));
    }
    for (subject, props) in &page_props {
        if has_type(props, "https://unitycatalog.io/ns/knowledge#Table") {
            let name = literal_of(props, "https://unitycatalog.io/ns/knowledge#fullName")
                .or_else(|| literal_of(props, "http://www.w3.org/2000/01/rdf-schema#label"));
            if let Some(name) = name {
                tables.insert(subject.clone(), name);
            }
        }
    }
    for (subject, props) in &page_props {
        if has_type(props, "https://unitycatalog.io/ns/knowledge#Domain") {
            let domain_id = subject
                .rsplit('/')
                .next()
                .unwrap_or(subject)
                .trim_end_matches('>')
                .to_string();
            domains.push(json!({
                "domain_id": domain_id,
                "create": {
                    "tag_key": literal_of(props, "https://unitycatalog.io/ns/knowledge#tagKey").unwrap_or(domain_id.clone()),
                    "draft": literal_of(props, "https://unitycatalog.io/ns/knowledge#draft").as_deref() == Some("true"),
                    "subtitle": literal_of(props, "https://unitycatalog.io/ns/knowledge#subtitle"),
                    "description": literal_of(props, "http://www.w3.org/2000/01/rdf-schema#comment"),
                }
            }));
        }
    }
    if domains.is_empty() {
        return Err(ConversionError(
            "Turtle export contains no uc:Domain".into(),
        ));
    }
    for (subject, props) in &page_props {
        if !has_type(props, "https://unitycatalog.io/ns/knowledge#Page") {
            continue;
        }
        let page_id = subject
            .rsplit('/')
            .next()
            .unwrap_or(subject)
            .trim_end_matches('>')
            .to_string();
        let page_type = page_type_of(props);
        let domain = iri_of(props, "http://www.w3.org/2004/02/skos/core#inScheme")
            .map(|iri| {
                format!(
                    "domains/{}",
                    iri.rsplit('/').next().unwrap_or("").trim_end_matches('>')
                )
            })
            .unwrap_or_else(|| {
                format!("domains/{}", domains[0]["domain_id"].as_str().unwrap_or(""))
            });
        let display = literal_of(props, "http://www.w3.org/2004/02/skos/core#prefLabel")
            .or_else(|| literal_of(props, "http://www.w3.org/2000/01/rdf-schema#label"))
            .unwrap_or(page_id.clone());
        let mut page = json!({
            "name": format!("pages/{page_id}"),
            "domain": domain,
            "display_name": display,
            "page_type": page_type,
            "state": if iri_of(props, "https://unitycatalog.io/ns/knowledge#state").unwrap_or_default().ends_with("Published>") { "PUBLISHED" } else { "DRAFT" },
        });
        if let Some(description) =
            literal_of(props, "http://www.w3.org/2004/02/skos/core#definition")
                .or_else(|| literal_of(props, "http://www.w3.org/2000/01/rdf-schema#comment"))
        {
            page["description"] = json!(description);
        }
        if let Some(body) = literal_of(props, "http://www.w3.org/2004/02/skos/core#scopeNote") {
            page["body"] = json!(body);
        }
        let mut synonyms: Vec<String> = props
            .iter()
            .filter(|(pred, _)| pred.contains("altLabel"))
            .map(|(_, obj)| strip_literal(obj))
            .collect();
        synonyms.sort();
        if !synonyms.is_empty() {
            page["synonyms"] = json!(synonyms);
        }
        if page_type == "CLASS" && page.get("description").is_none() {
            page["description"] = json!(display);
        }
        if page_type == "PROPERTY" {
            page["datatype"] = json!(datatype_of(props));
            if let Some(domain_page) = iri_of(props, "http://www.w3.org/2000/01/rdf-schema#domain")
            {
                page["applies_to"] = json!(format!(
                    "pages/{}",
                    domain_page
                        .rsplit('/')
                        .next()
                        .unwrap_or("")
                        .trim_end_matches('>')
                ));
            }
            if let Some(maps_to) = iri_of(props, "https://unitycatalog.io/ns/knowledge#mapsTo") {
                if let Some(full) = tables.get(&maps_to) {
                    page["data_mapping"] =
                        json!({"asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": full});
                }
            }
            if let Some(column) = iri_of(props, "https://unitycatalog.io/ns/knowledge#mapsToColumn")
            {
                page["column"] = json!(column
                    .rsplit('/')
                    .next()
                    .unwrap_or("")
                    .trim_end_matches('>'));
            }
        }
        if page_type == "RELATIONSHIP" {
            if let Some(origin) = iri_of(props, "http://www.w3.org/2000/01/rdf-schema#domain") {
                page["origin"] = json!(format!(
                    "pages/{}",
                    origin
                        .rsplit('/')
                        .next()
                        .unwrap_or("")
                        .trim_end_matches('>')
                ));
            }
            if let Some(destination) = iri_of(props, "http://www.w3.org/2000/01/rdf-schema#range") {
                page["destination"] = json!(format!(
                    "pages/{}",
                    destination
                        .rsplit('/')
                        .next()
                        .unwrap_or("")
                        .trim_end_matches('>')
                ));
            }
            if let Some(cardinality) =
                iri_of(props, "https://unitycatalog.io/ns/knowledge#cardinality")
            {
                page["cardinality"] = json!(cardinality_from_term(&cardinality));
            }
        }
        pages.push(page.clone());
        for (_, object) in props.iter().filter(|(pred, _)| pred.contains("assetLink")) {
            if let Some(link_props) = page_props.get(&object.serialized()) {
                let asset = iri_of(link_props, "https://unitycatalog.io/ns/knowledge#asset")
                    .unwrap_or_default();
                let category = iri_of(link_props, "https://unitycatalog.io/ns/knowledge#category")
                    .unwrap_or_default();
                let asset_type =
                    iri_of(link_props, "https://unitycatalog.io/ns/knowledge#assetType")
                        .unwrap_or_default();
                let asset_id = if let Some(full) = tables.get(&asset) {
                    full.clone()
                } else if asset.contains("/pages/") {
                    format!(
                        "pages/{}",
                        asset.rsplit('/').next().unwrap_or("").trim_end_matches('>')
                    )
                } else {
                    asset.trim_matches(|ch| ch == '<' || ch == '>').to_string()
                };
                links.push(json!({
                    "page": format!("pages/{page_id}"),
                    "category": category_from_term(&category),
                    "asset_type": asset_type_from_term(&asset_type),
                    "asset_id": asset_id,
                }));
            }
        }
    }
    pages.sort_by(|left, right| {
        (
            left["page_type"].as_str().unwrap_or(""),
            left["display_name"].as_str().unwrap_or(""),
            left["name"].as_str().unwrap_or(""),
        )
            .cmp(&(
                right["page_type"].as_str().unwrap_or(""),
                right["display_name"].as_str().unwrap_or(""),
                right["name"].as_str().unwrap_or(""),
            ))
    });
    let mut table_names: Vec<String> = tables.values().cloned().collect();
    table_names.sort();
    Ok(json!({
        "domain": domains[0],
        "pages": pages,
        "page_links": links,
        "tables": table_names.into_iter().map(|name| json!({"full_name": name})).collect::<Vec<_>>(),
    }))
}

/// An RDF object: a decoded literal, or the serialized form of any other term.
#[derive(Clone, Debug)]
enum Object {
    Literal(String),
    Term(String),
}

impl Object {
    /// Serialized term text, as the term's Display implementation produces it.
    fn serialized(&self) -> String {
        match self {
            Object::Literal(value) => format!("\"{}\"", value),
            Object::Term(value) => value.clone(),
        }
    }

    fn contains(&self, needle: &str) -> bool {
        match self {
            Object::Literal(value) => value.contains(needle),
            Object::Term(value) => value.contains(needle),
        }
    }
}

type Props = [(String, Object)];

/// Decoded literal text.
fn literal_value(literal: &Literal) -> String {
    literal.value().to_string()
}

fn has_type(props: &Props, iri: &str) -> bool {
    props.iter().any(|(pred, obj)| {
        pred.contains("22-rdf-syntax-ns#type")
            && matches!(obj, Object::Term(_))
            && obj.contains(iri)
    })
}

fn literal_of(props: &Props, iri: &str) -> Option<String> {
    props
        .iter()
        .find(|(pred, _)| pred.contains(iri))
        .map(|(_, obj)| strip_literal(obj))
}

fn iri_of(props: &Props, iri: &str) -> Option<String> {
    props
        .iter()
        .find(|(pred, _)| pred.contains(iri))
        .map(|(_, obj)| obj.serialized())
}

fn strip_literal(value: &Object) -> String {
    match value {
        Object::Literal(value) => value.clone(),
        Object::Term(value) => value.trim_matches(|ch| ch == '<' || ch == '>').to_string(),
    }
}

fn page_type_of(props: &Props) -> &'static str {
    if let Some(term) = iri_of(props, "https://unitycatalog.io/ns/knowledge#pageType") {
        if term.contains("ClassPage") {
            return "CLASS";
        }
        if term.contains("PropertyPage") {
            return "PROPERTY";
        }
        if term.contains("RelationshipPage") {
            return "RELATIONSHIP";
        }
        return "DEFAULT";
    }
    if has_type(props, "http://www.w3.org/2002/07/owl#Class") {
        "CLASS"
    } else if has_type(props, "http://www.w3.org/2002/07/owl#DatatypeProperty") {
        "PROPERTY"
    } else if has_type(props, "http://www.w3.org/2002/07/owl#ObjectProperty") {
        "RELATIONSHIP"
    } else {
        "DEFAULT"
    }
}

fn datatype_of(props: &Props) -> &'static str {
    let range = iri_of(props, "http://www.w3.org/2000/01/rdf-schema#range").unwrap_or_default();
    if range.contains("integer") {
        "INT"
    } else if range.contains("decimal") {
        "DECIMAL"
    } else if range.contains("float") {
        "FLOAT"
    } else if range.contains("boolean") {
        "BOOLEAN"
    } else if range.contains("dateTime") {
        "DATETIME"
    } else if range.contains("date") {
        "DATE"
    } else if range.contains("anyURI") {
        "URI"
    } else {
        "STRING"
    }
}

fn cardinality_from_term(term: &str) -> &'static str {
    if term.contains("OneToMany") {
        "ONE_TO_MANY"
    } else if term.contains("OneToOne") {
        "ONE_TO_ONE"
    } else if term.contains("ManyToMany") {
        "MANY_TO_MANY"
    } else {
        "MANY_TO_ONE"
    }
}

fn category_from_term(term: &str) -> &'static str {
    if term.contains("SourceLink") {
        "SOURCE"
    } else if term.contains("DataMapping") {
        "DATA_MAPPING"
    } else if term.contains("ChildRelationshipOf") {
        "CHILD_RELATIONSHIP_OF"
    } else if term.contains("ChildOf") {
        "CHILD_OF"
    } else if term.contains("EquivalentRelationship") {
        "EQUIVALENT_RELATIONSHIP"
    } else if term.contains("EquivalentTo") {
        "EQUIVALENT_TO"
    } else if term.contains("Replaces") {
        "REPLACES"
    } else {
        "RELATED_ASSETS"
    }
}

fn asset_type_from_term(term: &str) -> &'static str {
    if term.contains("ExternalUrl") {
        "ASSET_TYPE_EXTERNAL_URL"
    } else if term.contains("AccountPage") {
        "ASSET_TYPE_ACCOUNT_PAGE"
    } else {
        "ASSET_TYPE_UC_TABLE"
    }
}
