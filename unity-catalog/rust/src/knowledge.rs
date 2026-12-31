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

use std::collections::BTreeMap;

use serde_json::{json, Value};

use crate::error::{ConversionError, Warnings};
use crate::names::{
    cardinality_to_uc, clip, expression_sql, page_display_name, property_datatype, slug_domain_id,
    stable_uuid, synonyms_of,
};
use crate::options::ConvertOptions;

pub fn build_knowledge(
    model: Option<&Value>,
    ontology: Option<&Value>,
    mapping: Option<&Value>,
    catalog_payload: Option<&Value>,
    options: &ConvertOptions,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let owner = ontology.or(model);
    let name = owner
        .and_then(|item| item.get("name"))
        .and_then(Value::as_str)
        .unwrap_or("ossie");
    let domain_id = match &options.domain_id {
        Some(id) => id.clone(),
        None => slug_domain_id(name)?,
    };
    let description = clip(
        owner
            .and_then(|item| item.get("description"))
            .and_then(Value::as_str)
            .or(Some(&format!("Ossie knowledge for {name}"))),
        4096,
    );
    let state = if options.publish {
        "PUBLISHED"
    } else {
        "DRAFT"
    };
    let domain_name = format!("domains/{domain_id}");
    let mut pages = Vec::new();
    let mut links = Vec::new();
    let mut snippets = Vec::new();
    let mut index = BTreeMap::new();
    if let Some(model) = model {
        semantic_pages(
            model,
            catalog_payload,
            &domain_name,
            state,
            &mut pages,
            &mut links,
            &mut snippets,
            &mut index,
            warnings,
        )?;
    }
    if let Some(ontology) = ontology {
        ontology_pages(
            ontology,
            mapping,
            catalog_payload,
            &domain_name,
            state,
            &mut pages,
            &mut links,
            &mut snippets,
            &mut index,
            warnings,
        )?;
    }
    Ok(json!({
        "domain": {
            "domain_id": domain_id,
            "create": {
                "tag_key": domain_id,
                "draft": false,
                "subtitle": clip(Some(name), 280),
                "description": description,
            }
        },
        "pages": pages,
        "page_links": links,
        "source": {
            "display_name": clip(Some(&format!("Ossie {name}")), 200),
            "description": description,
        },
        "snippets": snippets,
    }))
}

fn page_id(domain: &str, page_type: &str, scope: &str, display: &str) -> String {
    stable_uuid(&[domain, page_type, scope, display])
}

fn add_page(pages: &mut Vec<Value>, index: &mut BTreeMap<String, String>, key: &str, page: Value) {
    if let Some(name) = page.get("name").and_then(Value::as_str) {
        index.insert(key.to_string(), name.to_string());
    }
    pages.push(page);
}

fn class_page(
    domain: &str,
    state: &str,
    name: &str,
    description: &str,
    synonyms: Vec<String>,
    body: &str,
) -> Result<Value, ConversionError> {
    let display = page_display_name(name)?;
    let id = page_id(domain, "CLASS", "", &display);
    Ok(json!({
        "name": format!("pages/{id}"),
        "domain": domain,
        "display_name": display,
        "description": clip(Some(description), 4096).unwrap_or(display.clone()),
        "body": body,
        "synonyms": synonyms,
        "page_type": "CLASS",
        "state": state,
    }))
}

#[allow(clippy::too_many_arguments)]
fn semantic_pages(
    model: &Value,
    catalog_payload: Option<&Value>,
    domain: &str,
    state: &str,
    pages: &mut Vec<Value>,
    links: &mut Vec<Value>,
    snippets: &mut Vec<Value>,
    index: &mut BTreeMap<String, String>,
    warnings: &mut Warnings,
) -> Result<(), ConversionError> {
    let dataset_tables = catalog_payload
        .and_then(|item| item.get("dataset_tables"))
        .cloned()
        .unwrap_or(json!({}));
    let model_name = model["name"].as_str().unwrap_or("");
    let model_page = class_page(
        domain,
        state,
        model_name,
        model
            .get("description")
            .and_then(Value::as_str)
            .unwrap_or(&format!("Ossie semantic model {model_name}")),
        synonyms_of(model),
        &body(model, "Semantic model"),
    )?;
    let model_page_name = model_page["name"].as_str().unwrap_or("").to_string();
    add_page(
        pages,
        index,
        &format!("class:model:{model_name}"),
        model_page,
    );
    snippets.push(snippet(
        &format!("model:{model_name}"),
        model_name,
        &body(model, "Semantic model"),
        synonyms_of(model),
        &[],
    )?);

    let mut class_names = BTreeMap::new();
    for dataset in model["datasets"].as_array().cloned().unwrap_or_default() {
        let dataset_name = dataset["name"].as_str().unwrap_or("").to_string();
        let table = dataset_tables
            .get(&dataset_name)
            .and_then(Value::as_str)
            .map(str::to_string);
        let description = dataset
            .get("description")
            .and_then(Value::as_str)
            .map(str::to_string)
            .unwrap_or_else(|| format!("Ossie dataset {dataset_name}"));
        let page = class_page(
            domain,
            state,
            &dataset_name,
            &description,
            synonyms_of(&dataset),
            &body(&dataset, &format!("Dataset {dataset_name}")),
        )?;
        let page_name = page["name"].as_str().unwrap_or("").to_string();
        add_page(pages, index, &format!("class:dataset:{dataset_name}"), page);
        class_names.insert(dataset_name.clone(), page_name.clone());
        if let Some(table) = &table {
            links.push(link(
                &page_name,
                "DATA_MAPPING",
                "ASSET_TYPE_UC_TABLE",
                table,
            ));
            links.push(link(
                &page_name,
                "RELATED_ASSETS",
                "ASSET_TYPE_UC_TABLE",
                table,
            ));
        }
        let tables = table.clone().into_iter().collect::<Vec<_>>();
        snippets.push(snippet(
            &format!("dataset:{dataset_name}"),
            &dataset_name,
            &body(&dataset, &format!("Dataset {dataset_name}")),
            synonyms_of(&dataset),
            &tables,
        )?);
        for field in dataset
            .get("fields")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            property_page(
                domain,
                state,
                pages,
                index,
                links,
                snippets,
                &page_name,
                &format!("dataset:{dataset_name}"),
                field["name"].as_str().unwrap_or(""),
                property_datatype(field.get("datatype").and_then(Value::as_str)),
                field.get("description").and_then(Value::as_str),
                &body(
                    &field,
                    &format!(
                        "Field {dataset_name}.{}",
                        field["name"].as_str().unwrap_or("")
                    ),
                ),
                synonyms_of(&field),
                table.as_deref(),
                Some(field["name"].as_str().unwrap_or("")),
            )?;
        }
        for metric in dataset
            .get("metrics")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            property_page(
                domain,
                state,
                pages,
                index,
                links,
                snippets,
                &page_name,
                &format!("dataset-metric:{dataset_name}"),
                metric["name"].as_str().unwrap_or(""),
                property_datatype(metric.get("datatype").and_then(Value::as_str)),
                metric.get("description").and_then(Value::as_str),
                &body(
                    &metric,
                    &format!(
                        "Metric {dataset_name}.{}",
                        metric["name"].as_str().unwrap_or("")
                    ),
                ),
                synonyms_of(&metric),
                table.as_deref(),
                None,
            )?;
        }
    }
    for metric in model
        .get("metrics")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        property_page(
            domain,
            state,
            pages,
            index,
            links,
            snippets,
            &model_page_name,
            &format!("model-metric:{model_name}"),
            metric["name"].as_str().unwrap_or(""),
            property_datatype(metric.get("datatype").and_then(Value::as_str)),
            metric.get("description").and_then(Value::as_str),
            &body(
                &metric,
                &format!("Model metric {}", metric["name"].as_str().unwrap_or("")),
            ),
            synonyms_of(&metric),
            None,
            None,
        )?;
    }
    for relationship in model
        .get("relationships")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let origin = class_names.get(
            relationship
                .get("from")
                .and_then(Value::as_str)
                .unwrap_or(""),
        );
        let destination =
            class_names.get(relationship.get("to").and_then(Value::as_str).unwrap_or(""));
        let (Some(origin), Some(destination)) = (origin, destination) else {
            warnings.warn(
                "RELATIONSHIP_CLASS",
                "relationship refers to a dataset that has no class page",
                &format!(
                    "relationships[{}]",
                    relationship
                        .get("name")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                ),
            );
            continue;
        };
        let display = page_display_name(relationship["name"].as_str().unwrap_or(""))?;
        let id = page_id(
            domain,
            "RELATIONSHIP",
            &format!("{origin}:{destination}"),
            &display,
        );
        let rel_body = relationship_body(&relationship);
        let page = json!({
            "name": format!("pages/{id}"),
            "domain": domain,
            "display_name": display,
            "description": clip(relationship.get("description").and_then(Value::as_str).or(Some(&rel_body)), 4096),
            "body": rel_body,
            "synonyms": synonyms_of(&relationship),
            "page_type": "RELATIONSHIP",
            "origin": origin,
            "destination": destination,
            "cardinality": cardinality_to_uc(relationship.get("cardinality").and_then(Value::as_str).unwrap_or("ManyToOne")),
            "state": state,
        });
        let page_name = page["name"].as_str().unwrap_or("").to_string();
        add_page(
            pages,
            index,
            &format!(
                "rel:dataset:{}",
                relationship["name"].as_str().unwrap_or("")
            ),
            page,
        );
        let mut linked = Vec::new();
        for side in ["from", "to"] {
            if let Some(table) = dataset_tables
                .get(relationship.get(side).and_then(Value::as_str).unwrap_or(""))
                .and_then(Value::as_str)
            {
                links.push(link(
                    &page_name,
                    "RELATED_ASSETS",
                    "ASSET_TYPE_UC_TABLE",
                    table,
                ));
                linked.push(table.to_string());
            }
        }
        snippets.push(snippet(
            &format!(
                "relationship:{}",
                relationship["name"].as_str().unwrap_or("")
            ),
            &display,
            &rel_body,
            synonyms_of(&relationship),
            &linked,
        )?);
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn ontology_pages(
    ontology: &Value,
    mapping: Option<&Value>,
    catalog_payload: Option<&Value>,
    domain: &str,
    state: &str,
    pages: &mut Vec<Value>,
    links: &mut Vec<Value>,
    snippets: &mut Vec<Value>,
    index: &mut BTreeMap<String, String>,
    warnings: &mut Warnings,
) -> Result<(), ConversionError> {
    let concept_list = ontology
        .get("concepts")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut concepts = BTreeMap::new();
    for concept in &concept_list {
        if let Some(name) = concept.get("name").and_then(Value::as_str) {
            concepts.insert(name.to_string(), concept.clone());
        }
    }
    let mapping_tables = mapping_tables(mapping, catalog_payload);
    for concept in &concept_list {
        let name = concept.get("name").and_then(Value::as_str).unwrap_or("");
        if name.is_empty() {
            continue;
        }
        let name = name.to_string();
        if concept.get("type").and_then(Value::as_str) != Some("EntityType") {
            if concept.get("type").and_then(Value::as_str) == Some("ValueType") {
                snippets.push(snippet(
                    &format!("valuetype:{name}"),
                    &name,
                    &body(concept, &format!("Value type {name}")),
                    Vec::new(),
                    &[],
                )?);
            }
            continue;
        }
        let description = concept
            .get("description")
            .and_then(Value::as_str)
            .map(str::to_string)
            .unwrap_or_else(|| format!("Ossie entity type {name}"));
        let page = class_page(
            domain,
            state,
            &name,
            &description,
            Vec::new(),
            &ontology_class_body(concept),
        )?;
        let key = format!("class:concept:{name}");
        let dataset_key = format!("class:dataset:{name}");
        if !index.contains_key(&key) && !index.contains_key(&dataset_key) {
            add_page(pages, index, &key, page);
        } else {
            let existing = index
                .get(&dataset_key)
                .cloned()
                .or_else(|| index.get(&key).cloned())
                .unwrap_or_default();
            index.insert(key, existing);
        }
        let class_name = index
            .get(&format!("class:concept:{name}"))
            .cloned()
            .unwrap_or_default();
        let table = mapping_tables.get(&name).cloned();
        if let Some(table) = &table {
            links.push(link(
                &class_name,
                "DATA_MAPPING",
                "ASSET_TYPE_UC_TABLE",
                table,
            ));
        }
        let tables = table.into_iter().collect::<Vec<_>>();
        snippets.push(snippet(
            &format!("concept:{name}"),
            &name,
            &ontology_class_body(concept),
            Vec::new(),
            &tables,
        )?);
    }
    for concept in &concept_list {
        if concept.get("type").and_then(Value::as_str) != Some("EntityType") {
            continue;
        }
        let name = concept
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let concept = concept.clone();
        let class_name = index
            .get(&format!("class:concept:{name}"))
            .cloned()
            .or_else(|| index.get(&format!("class:dataset:{name}")).cloned());
        let Some(class_name) = class_name else {
            continue;
        };
        for parent in concept
            .get("extends")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            let parent = parent.as_str().unwrap_or("");
            if parent == "Any" {
                continue;
            }
            let parent_page = index
                .get(&format!("class:concept:{parent}"))
                .cloned()
                .or_else(|| index.get(&format!("class:dataset:{parent}")).cloned());
            if let Some(parent_page) = parent_page {
                links.push(link(
                    &class_name,
                    "CHILD_OF",
                    "ASSET_TYPE_ACCOUNT_PAGE",
                    &parent_page,
                ));
            } else {
                warnings.warn(
                    "EXTENDS",
                    &format!("supertype {parent:?} has no class page"),
                    &format!("concepts[{name}]"),
                );
            }
        }
        for relationship in concept
            .get("relationships")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            ontology_relationship(
                &relationship,
                &name,
                &class_name,
                &concepts,
                domain,
                state,
                pages,
                links,
                snippets,
                index,
                &mapping_tables,
                warnings,
            )?;
        }
        for constraint in concept
            .get("requires")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            let text = constraint.to_string();
            rule_page(
                domain,
                state,
                pages,
                index,
                snippets,
                &format!("{name} constraint"),
                text.trim_matches('"'),
            )?;
        }
    }
    for constraint in ontology
        .get("requires")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let text = constraint
            .as_str()
            .map(str::to_string)
            .unwrap_or_else(|| constraint.to_string());
        rule_page(
            domain,
            state,
            pages,
            index,
            snippets,
            &format!("{} constraint", ontology["name"].as_str().unwrap_or("")),
            &text,
        )?;
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn ontology_relationship(
    relationship: &Value,
    owner: &str,
    class_name: &str,
    concepts: &BTreeMap<String, Value>,
    domain: &str,
    state: &str,
    pages: &mut Vec<Value>,
    links: &mut Vec<Value>,
    snippets: &mut Vec<Value>,
    index: &mut BTreeMap<String, String>,
    mapping_tables: &BTreeMap<String, String>,
    warnings: &mut Warnings,
) -> Result<(), ConversionError> {
    let roles = relationship
        .get("roles")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let rel_name = relationship["name"].as_str().unwrap_or("");
    let path = format!("concepts[{owner}].relationships[{rel_name}]");
    if roles.is_empty() {
        let text = verbalize(relationship)
            .unwrap_or_else(|| format!("Unary relationship {owner}.{rel_name}"));
        rule_page(
            domain,
            state,
            pages,
            index,
            snippets,
            &format!("{owner}.{rel_name}"),
            &text,
        )?;
        return Ok(());
    }
    if roles.len() > 1 {
        warnings.warn(
            "NARY_RELATIONSHIP",
            "relationship has more than two roles; extra roles are recorded in the page body",
            &path,
        );
    }
    let target = roles
        .last()
        .and_then(|role| role.get("concept"))
        .and_then(Value::as_str)
        .unwrap_or("");
    if is_value_type(target, concepts) {
        let table = mapping_tables.get(owner).map(String::as_str);
        let column = if mapping_tables.contains_key(&format!("column:{owner}")) {
            Some(rel_name)
        } else {
            None
        };
        property_page(
            domain,
            state,
            pages,
            index,
            links,
            snippets,
            class_name,
            &format!("concept:{owner}"),
            rel_name,
            value_datatype(target, concepts),
            relationship
                .get("description")
                .and_then(Value::as_str)
                .or(verbalize(relationship).as_deref()),
            &ontology_rel_body(owner, relationship),
            Vec::new(),
            table,
            column,
        )?;
        return Ok(());
    }
    if !concepts.contains_key(target) && target != "Any" {
        warnings.warn(
            "UNKNOWN_ROLE",
            &format!("role concept {target:?} is not declared"),
            &path,
        );
        return Ok(());
    }
    let destination = index
        .get(&format!("class:concept:{target}"))
        .cloned()
        .or_else(|| index.get(&format!("class:dataset:{target}")).cloned());
    let Some(destination) = destination else {
        warnings.warn(
            "RELATIONSHIP_CLASS",
            &format!("no class page for {target:?}"),
            &path,
        );
        return Ok(());
    };
    let display = page_display_name(rel_name)?;
    let id = page_id(
        domain,
        "RELATIONSHIP",
        &format!("{class_name}:{destination}"),
        &display,
    );
    let rel_body = ontology_rel_body(owner, relationship);
    let mut page = json!({
        "name": format!("pages/{id}"),
        "domain": domain,
        "display_name": display,
        "description": clip(relationship.get("description").and_then(Value::as_str).or(Some(&rel_body)), 4096),
        "body": rel_body,
        "page_type": "RELATIONSHIP",
        "origin": class_name,
        "destination": destination,
        "state": state,
    });
    if let Some(multiplicity) = relationship.get("multiplicity").and_then(Value::as_str) {
        page["cardinality"] = json!(cardinality_to_uc(multiplicity));
    }
    add_page(
        pages,
        index,
        &format!("rel:concept:{owner}.{rel_name}"),
        page,
    );
    snippets.push(snippet(
        &format!("concept-rel:{owner}.{rel_name}"),
        &display,
        &rel_body,
        Vec::new(),
        &[],
    )?);
    let _ = links;
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn property_page(
    domain: &str,
    state: &str,
    pages: &mut Vec<Value>,
    index: &mut BTreeMap<String, String>,
    links: &mut Vec<Value>,
    snippets: &mut Vec<Value>,
    applies_to: &str,
    scope: &str,
    name: &str,
    datatype: &str,
    description: Option<&str>,
    body: &str,
    synonyms: Vec<String>,
    table: Option<&str>,
    column: Option<&str>,
) -> Result<(), ConversionError> {
    let display = page_display_name(name)?;
    let id = page_id(domain, "PROPERTY", applies_to, &display);
    let mut page = json!({
        "name": format!("pages/{id}"),
        "domain": domain,
        "display_name": display,
        "description": clip(description.or(Some(body)), 4096),
        "body": body,
        "synonyms": synonyms,
        "page_type": "PROPERTY",
        "datatype": datatype,
        "applies_to": applies_to,
        "state": state,
    });
    if let (Some(table), Some(column)) = (table, column) {
        page["data_mapping"] = json!({"asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": table});
        page["column"] = json!(column);
    }
    let page_name = page["name"].as_str().unwrap_or("").to_string();
    add_page(pages, index, &format!("prop:{scope}:{name}"), page);
    if let Some(table) = table {
        links.push(link(
            &page_name,
            "RELATED_ASSETS",
            "ASSET_TYPE_UC_TABLE",
            table,
        ));
    }
    let tables = table.into_iter().map(str::to_string).collect::<Vec<_>>();
    snippets.push(snippet(
        &format!("prop:{scope}:{name}"),
        &display,
        body,
        synonyms,
        &tables,
    )?);
    Ok(())
}

fn rule_page(
    domain: &str,
    state: &str,
    pages: &mut Vec<Value>,
    index: &mut BTreeMap<String, String>,
    snippets: &mut Vec<Value>,
    title: &str,
    text: &str,
) -> Result<(), ConversionError> {
    let display = page_display_name(title)?;
    let id = page_id(domain, "DEFAULT", "", &display);
    let page = json!({
        "name": format!("pages/{id}"),
        "domain": domain,
        "display_name": display,
        "description": clip(Some(text), 4096),
        "body": text,
        "page_type": "DEFAULT",
        "state": state,
    });
    add_page(pages, index, &format!("rule:{title}"), page);
    snippets.push(snippet(
        &format!("rule:{title}"),
        &display,
        text,
        Vec::new(),
        &[],
    )?);
    Ok(())
}

fn link(page: &str, category: &str, asset_type: &str, asset_id: &str) -> Value {
    json!({"page": page, "category": category, "asset_type": asset_type, "asset_id": asset_id})
}

fn snippet(
    external_id: &str,
    title: &str,
    body: &str,
    synonyms: Vec<String>,
    tables: &[String],
) -> Result<Value, ConversionError> {
    let links: Vec<Value> = tables.iter().take(50).map(|table| json!({"category": "RELATED_ASSETS", "asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": table})).collect();
    let mut snippet = json!({"display_name": page_display_name(title)?, "body": body.chars().take(32768).collect::<String>()});
    if !synonyms.is_empty() {
        snippet["synonyms"] = json!(synonyms);
    }
    if !links.is_empty() {
        snippet["asset_links"] = json!(links);
    }
    Ok(
        json!({"external_id": external_id.chars().take(512).collect::<String>(), "snippet": snippet}),
    )
}

fn body(owner: &Value, heading: &str) -> String {
    let mut parts = vec![heading.to_string()];
    if let Some(description) = owner.get("description").and_then(Value::as_str) {
        parts.push(description.to_string());
    }
    if let Some(sql) = expression_sql(owner) {
        parts.push(format!("Expression: `{sql}`"));
    }
    match owner.get("ai_context") {
        Some(Value::String(text)) if !text.trim().is_empty() => parts.push(text.trim().to_string()),
        Some(Value::Object(map)) => {
            if let Some(instructions) = map.get("instructions").and_then(Value::as_str) {
                parts.push(instructions.to_string());
            }
        }
        _ => {}
    }
    parts.join("\n\n")
}

fn relationship_body(relationship: &Value) -> String {
    let from = relationship
        .get("from_columns")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let to = relationship
        .get("to_columns")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let cols = from
        .iter()
        .zip(to.iter())
        .map(|(left, right)| {
            format!(
                "{} = {}",
                left.as_str().unwrap_or(""),
                right.as_str().unwrap_or("")
            )
        })
        .collect::<Vec<_>>()
        .join(", ");
    let mut parts = vec![format!(
        "Relationship {}: {} -> {}",
        relationship["name"].as_str().unwrap_or(""),
        relationship["from"].as_str().unwrap_or(""),
        relationship["to"].as_str().unwrap_or("")
    )];
    if !cols.is_empty() {
        parts.push(format!("Join: {cols}"));
    }
    if let Some(cardinality) = relationship.get("cardinality").and_then(Value::as_str) {
        parts.push(format!("Cardinality: {cardinality}"));
    }
    if let Some(description) = relationship.get("description").and_then(Value::as_str) {
        parts.push(description.to_string());
    }
    parts.join("\n\n")
}

fn ontology_class_body(concept: &Value) -> String {
    let mut parts = vec![format!(
        "Entity type {}",
        concept["name"].as_str().unwrap_or("")
    )];
    if let Some(description) = concept.get("description").and_then(Value::as_str) {
        parts.push(description.to_string());
    }
    if let Some(extends) = concept.get("extends").and_then(Value::as_array) {
        parts.push(format!(
            "Extends: {}",
            extends
                .iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(", ")
        ));
    }
    if let Some(keys) = concept.get("identify_by").and_then(Value::as_array) {
        parts.push(format!(
            "Identified by: {}",
            keys.iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(", ")
        ));
    }
    if let Some(iri) = concept.get("iri").and_then(Value::as_str) {
        parts.push(format!("IRI: {iri}"));
    }
    parts.join("\n\n")
}

fn ontology_rel_body(owner: &str, relationship: &Value) -> String {
    let mut parts = vec![format!(
        "Relationship {owner}.{}",
        relationship["name"].as_str().unwrap_or("")
    )];
    if let Some(verbal) = verbalize(relationship) {
        parts.push(verbal);
    }
    if let Some(roles) = relationship.get("roles").and_then(Value::as_array) {
        let text = roles
            .iter()
            .map(|role| {
                role.get("name")
                    .and_then(Value::as_str)
                    .or_else(|| role.get("concept").and_then(Value::as_str))
                    .unwrap_or("")
            })
            .collect::<Vec<_>>()
            .join(", ");
        parts.push(format!("Roles: {text}"));
    }
    if let Some(multiplicity) = relationship.get("multiplicity").and_then(Value::as_str) {
        parts.push(format!("Multiplicity: {multiplicity}"));
    }
    parts.join("\n\n")
}

fn verbalize(relationship: &Value) -> Option<String> {
    relationship
        .get("verbalizes")
        .and_then(Value::as_array)
        .and_then(|items| items.first())
        .and_then(Value::as_str)
        .map(str::to_string)
}

fn is_value_type(name: &str, concepts: &BTreeMap<String, Value>) -> bool {
    matches!(
        name,
        "String" | "Integer" | "Decimal" | "Float" | "Boolean" | "Date" | "DateTime"
    ) || concepts
        .get(name)
        .and_then(|c| c.get("type"))
        .and_then(Value::as_str)
        == Some("ValueType")
}

fn value_datatype(name: &str, concepts: &BTreeMap<String, Value>) -> &'static str {
    match name {
        "Integer" => "INT",
        "Decimal" => "DECIMAL",
        "Float" => "FLOAT",
        "Boolean" => "BOOLEAN",
        "Date" => "DATE",
        "DateTime" => "DATETIME",
        "String" => "STRING",
        _ => {
            if let Some(concept) = concepts.get(name) {
                for parent in concept
                    .get("extends")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default()
                {
                    if let Some(parent) = parent.as_str() {
                        return value_datatype(parent, concepts);
                    }
                }
            }
            "STRING"
        }
    }
}

fn mapping_tables(
    mapping: Option<&Value>,
    catalog_payload: Option<&Value>,
) -> BTreeMap<String, String> {
    let mut tables = BTreeMap::new();
    if let Some(map) = catalog_payload
        .and_then(|item| item.get("dataset_tables"))
        .and_then(Value::as_object)
    {
        for (key, value) in map {
            if let Some(value) = value.as_str() {
                tables.insert(key.clone(), value.to_string());
            }
        }
    }
    let Some(mapping) = mapping else {
        return tables;
    };
    for concept_mapping in mapping
        .get("concept_mappings")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let Some(concept) = concept_mapping.get("concept").and_then(Value::as_str) else {
            continue;
        };
        if let Some(dataset) = mapping_dataset(&concept_mapping) {
            if let Some(table) = tables.get(&dataset).cloned() {
                tables.insert(concept.to_string(), table);
                tables.insert(format!("column:{concept}"), dataset);
            }
        }
    }
    tables
}

fn mapping_dataset(value: &Value) -> Option<String> {
    match value {
        Value::Object(map) => {
            if let Some(expression) = map.get("expression").and_then(Value::as_str) {
                if let Some((dataset, _)) = expression.split_once('.') {
                    return Some(dataset.to_string());
                }
            }
            for child in map.values() {
                if let Some(found) = mapping_dataset(child) {
                    return Some(found);
                }
            }
            None
        }
        Value::Array(items) => items.iter().find_map(mapping_dataset),
        _ => None,
    }
}
