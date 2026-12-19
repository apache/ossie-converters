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

use std::collections::BTreeSet;
use std::path::Path;

use serde_json::{json, Value};

use crate::catalog::{build_catalog, domain_tags};
use crate::document::{load_document, parse_ossie};
use crate::error::{ConversionError, Warnings};
use crate::knowledge::build_knowledge;
use crate::options::ConvertOptions;
use crate::reverse::bundle_to_ossie;
use crate::turtle::{export_turtle, import_turtle};

pub fn convert_ossie_to_unity_catalog(
    source: &Path,
    options: &ConvertOptions,
    semantic_model: Option<&Path>,
    ontology: Option<&Path>,
    mapping: Option<&Path>,
) -> Result<(Value, Warnings), ConversionError> {
    let document = parse_ossie(source, semantic_model, ontology, mapping)?;
    if document.kind == "bundle" {
        return Err(ConversionError(
            "input is already a Unity Catalog bundle".into(),
        ));
    }
    let mut warnings = Warnings::default();
    let catalog_payload = if let Some(model) = &document.semantic_model {
        Some(build_catalog(model, options, &mut warnings)?)
    } else {
        None
    };
    let knowledge = build_knowledge(
        document.semantic_model.as_ref(),
        document.ontology.as_ref(),
        document.mapping.as_ref(),
        catalog_payload.as_ref(),
        options,
        &mut warnings,
    )?;
    let tags = if let Some(catalog) = &catalog_payload {
        domain_tags(
            catalog,
            knowledge
                .pointer("/domain/create/tag_key")
                .and_then(Value::as_str)
                .unwrap_or(""),
            document
                .semantic_model
                .as_ref()
                .and_then(|model| model.get("name"))
                .and_then(Value::as_str)
                .unwrap_or(""),
        )
    } else {
        Vec::new()
    };
    let mut bundle = json!({
        "format": "ossie-unity-catalog",
        "format_version": "1",
        "source_kind": document.kind,
        "metastore_id": options.metastore_id,
        "domain": knowledge["domain"],
        "pages": knowledge["pages"],
        "page_links": dedupe_links(knowledge["page_links"].as_array().cloned().unwrap_or_default()),
        "source": knowledge["source"],
        "snippets": knowledge["snippets"],
        "tags": tags,
        "warnings": [],
        "tables": catalog_payload.as_ref().map(|item| item["tables"].clone()).unwrap_or(json!([])),
        "metric_views": catalog_payload.as_ref().map(|item| item["metric_views"].clone()).unwrap_or(json!([])),
    });
    if let Some(catalog) = &catalog_payload {
        bundle["catalog"] = catalog["catalog"].clone();
        bundle["schema"] = catalog["schema"].clone();
    }
    bundle["turtle"] = json!(export_turtle(&bundle, Some(&options.metastore_id)));
    bundle["warnings"] = json!(warnings
        .0
        .iter()
        .map(ToString::to_string)
        .collect::<Vec<_>>());
    Ok((bundle, warnings))
}

pub fn convert_unity_catalog_to_ossie(source: &Path) -> Result<(Value, Warnings), ConversionError> {
    let mut warnings = Warnings::default();
    if source.is_dir() {
        let bundle_path = source.join("bundle.json");
        if !bundle_path.is_file() {
            return Err(ConversionError(format!(
                "{} has no bundle.json",
                source.display()
            )));
        }
        let bundle = load_document(&bundle_path)?;
        return Ok((bundle_to_ossie(&bundle, &mut warnings)?, warnings));
    }
    let text = std::fs::read_to_string(source)?;
    let stripped = text.trim_start();
    if stripped.starts_with('{') || stripped.starts_with("format:") {
        let data = load_document(source)?;
        if data.get("pages").is_some() {
            return Ok((bundle_to_ossie(&data, &mut warnings)?, warnings));
        }
    }
    let knowledge = import_turtle(&text)?;
    let bundle = json!({
        "source_kind": "ontology",
        "domain": knowledge["domain"],
        "pages": knowledge["pages"],
        "page_links": knowledge["page_links"],
        "tables": [],
        "metric_views": [],
    });
    Ok((bundle_to_ossie(&bundle, &mut warnings)?, warnings))
}

fn dedupe_links(links: Vec<Value>) -> Vec<Value> {
    let mut seen = BTreeSet::new();
    let mut result = Vec::new();
    for link in links {
        let key = (
            link["page"].as_str().unwrap_or("").to_string(),
            link["category"].as_str().unwrap_or("").to_string(),
            link["asset_type"].as_str().unwrap_or("").to_string(),
            link["asset_id"].as_str().unwrap_or("").to_string(),
        );
        if seen.insert(key) {
            result.push(link);
        }
    }
    result.sort_by(|left, right| {
        (
            left["page"].as_str().unwrap_or(""),
            left["category"].as_str().unwrap_or(""),
            left["asset_id"].as_str().unwrap_or(""),
        )
            .cmp(&(
                right["page"].as_str().unwrap_or(""),
                right["category"].as_str().unwrap_or(""),
                right["asset_id"].as_str().unwrap_or(""),
            ))
    });
    result
}
