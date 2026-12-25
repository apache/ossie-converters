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

use std::path::Path;

use serde_json::Value;

use crate::error::ConversionError;
use crate::names::source_text;

#[derive(Debug, Clone)]
pub struct OssieDocument {
    pub kind: String,
    pub semantic_model: Option<Value>,
}

pub fn load_document(path: &Path) -> Result<Value, ConversionError> {
    let text = std::fs::read_to_string(path)?;
    load_document_text(&text)
}

pub fn load_document_text(text: &str) -> Result<Value, ConversionError> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let value: Value = if text.trim_start().starts_with('{') {
        serde_json::from_str(text)
            .map_err(|error| ConversionError(format!("invalid document: {error}")))?
    } else {
        serde_yaml_ng::from_str(text)
            .map_err(|error| ConversionError(format!("invalid document: {error}")))?
    };
    if !value.is_object() {
        return Err(ConversionError("the document is not a mapping".into()));
    }
    Ok(value)
}

pub fn classify(data: &Value) -> Result<&'static str, ConversionError> {
    if data.get("datasets").is_some() {
        Ok("semantic_model")
    } else if data.get("format").and_then(Value::as_str) == Some("ossie-unity-catalog")
        || (data.get("tables").is_some()
            && (data.get("catalog").is_some() || data.get("metric_views").is_some()))
    {
        Ok("bundle")
    } else if data.get("concepts").is_some() || data.get("concept_mappings").is_some() {
        Err(ConversionError(
            "ontology and mapping documents need the Unity Catalog /knowledge APIs, which are not in Unity Catalog OSS v0.8.0"
                .into(),
        ))
    } else {
        Err(ConversionError(
            "document is not an Ossie semantic model or Unity Catalog bundle".into(),
        ))
    }
}

pub fn parse_ossie(source: &Path) -> Result<OssieDocument, ConversionError> {
    parse_ossie_value(load_document(source)?)
}

pub fn parse_ossie_text(text: &str) -> Result<OssieDocument, ConversionError> {
    parse_ossie_value(load_document_text(text)?)
}

pub fn parse_ossie_value(data: Value) -> Result<OssieDocument, ConversionError> {
    let kind = classify(&data)?.to_string();
    if kind == "bundle" {
        return Ok(OssieDocument {
            kind,
            semantic_model: None,
        });
    }
    require_semantic_model(&data)?;
    Ok(OssieDocument {
        kind,
        semantic_model: Some(data),
    })
}

fn require_semantic_model(data: &Value) -> Result<(), ConversionError> {
    if data
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .is_empty()
    {
        return Err(ConversionError("semantic model is missing name".into()));
    }
    let datasets = data.get("datasets").and_then(Value::as_array);
    let Some(datasets) = datasets.filter(|items| !items.is_empty()) else {
        return Err(ConversionError(
            "semantic model needs a non-empty datasets array".into(),
        ));
    };
    for dataset in datasets {
        let name = dataset.get("name").and_then(Value::as_str).unwrap_or("");
        if name.is_empty() {
            return Err(ConversionError("each dataset needs a name".into()));
        }
        let Some(source) = dataset.get("source") else {
            return Err(ConversionError(format!(
                "dataset {name:?} is missing source"
            )));
        };
        if source.as_str().is_some_and(|text| text.trim().is_empty()) || source.is_null() {
            return Err(ConversionError(format!(
                "dataset {name:?} is missing source"
            )));
        }
        source_text(source)?;
    }
    Ok(())
}

pub fn dump_json(value: &Value) -> String {
    let mut text = serde_json::to_string_pretty(&sort_value(value)).unwrap_or_else(|_| "{}".into());
    text.push('\n');
    text
}

fn sort_value(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut out = serde_json::Map::new();
            for key in keys {
                out.insert(key.clone(), sort_value(&map[key]));
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.iter().map(sort_value).collect()),
        other => other.clone(),
    }
}
