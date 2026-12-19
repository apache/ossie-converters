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

use std::path::{Path, PathBuf};

use serde_json::Value;

use crate::error::ConversionError;

#[derive(Debug, Clone)]
pub struct OssieDocument {
    pub kind: String,
    pub semantic_model: Option<Value>,
    pub ontology: Option<Value>,
    pub mapping: Option<Value>,
}

pub fn load_document(path: &Path) -> Result<Value, ConversionError> {
    let text = std::fs::read_to_string(path)?;
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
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
    if data.get("concepts").is_some() {
        Ok("ontology")
    } else if data.get("concept_mappings").is_some() {
        Ok("mapping")
    } else if data.get("datasets").is_some() {
        Ok("semantic_model")
    } else if data.get("tables").is_some() && data.get("pages").is_some() {
        Ok("bundle")
    } else {
        Err(ConversionError(
            "document is not an Ossie semantic model, ontology, mapping, or Unity Catalog bundle"
                .into(),
        ))
    }
}

pub fn parse_ossie(
    source: &Path,
    semantic_model: Option<&Path>,
    ontology: Option<&Path>,
    mapping: Option<&Path>,
) -> Result<OssieDocument, ConversionError> {
    let data = load_document(source)?;
    let kind = classify(&data)?.to_string();
    let mut model = semantic_model.map(load_document).transpose()?;
    let mut onto = ontology.map(load_document).transpose()?;
    let mut mapped = mapping.map(load_document).transpose()?;
    match kind.as_str() {
        "semantic_model" => {
            require_semantic_model(&data)?;
            model = Some(data);
        }
        "ontology" => {
            require_ontology(&data)?;
            if model.is_none() {
                if let Some(embedded) = data.get("semantic_model") {
                    require_semantic_model(embedded)?;
                    model = Some(embedded.clone());
                }
            }
            onto = Some(data);
        }
        "mapping" => {
            mapped = Some(data.clone());
            if model.is_none() || onto.is_none() {
                let (loaded_model, loaded_onto) = load_mapping_refs(&data, source, model, onto)?;
                model = loaded_model;
                onto = loaded_onto;
            }
        }
        "bundle" => {
            return Ok(OssieDocument {
                kind,
                semantic_model: None,
                ontology: None,
                mapping: None,
            });
        }
        _ => {}
    }
    if let Some(model) = &model {
        require_semantic_model(model)?;
    }
    if let Some(onto) = &onto {
        require_ontology(onto)?;
    }
    Ok(OssieDocument {
        kind,
        semantic_model: model,
        ontology: onto,
        mapping: mapped,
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
        if dataset
            .get("source")
            .and_then(Value::as_str)
            .unwrap_or("")
            .is_empty()
        {
            return Err(ConversionError(format!(
                "dataset {name:?} is missing source"
            )));
        }
    }
    Ok(())
}

fn require_ontology(data: &Value) -> Result<(), ConversionError> {
    if data
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .is_empty()
    {
        return Err(ConversionError("ontology is missing name".into()));
    }
    if !data.get("concepts").map(Value::is_array).unwrap_or(false) {
        return Err(ConversionError("ontology needs a concepts array".into()));
    }
    Ok(())
}

fn load_mapping_refs(
    mapping: &Value,
    source: &Path,
    mut model: Option<Value>,
    mut onto: Option<Value>,
) -> Result<(Option<Value>, Option<Value>), ConversionError> {
    let base = source.parent().map(Path::to_path_buf);
    if model.is_none() {
        model = load_ref(mapping.get("semantic_model_ref"), base.as_deref())?;
    }
    if onto.is_none() {
        onto = load_ref(mapping.get("ontology_ref"), base.as_deref())?;
    }
    if model.is_none() || onto.is_none() {
        return Err(ConversionError(
            "a mapping document needs --model and --ontology, or resolvable ontology_ref and semantic_model_ref"
                .into(),
        ));
    }
    Ok((model, onto))
}

fn load_ref(
    reference: Option<&Value>,
    base: Option<&Path>,
) -> Result<Option<Value>, ConversionError> {
    let Some(iri) = reference
        .and_then(|item| item.get("iri"))
        .and_then(Value::as_str)
    else {
        return Ok(None);
    };
    let mut path = PathBuf::from(iri);
    if path.is_relative() {
        if let Some(base) = base {
            path = base.join(path);
        }
    }
    if path.is_file() {
        Ok(Some(load_document(&path)?))
    } else {
        Ok(None)
    }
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
