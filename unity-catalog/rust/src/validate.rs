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

//! In-house OpenAPI checks for the payloads this converter emits.
//!
//! The Unity Catalog OSS `v0.8.0` document is compiled into the crate from the
//! shared fixture copy. Validation covers `CreateCatalog`, `CreateSchema`, and
//! `CreateTable` with the same `$ref` / `allOf` resolution the previous Python
//! checker used.

use std::sync::OnceLock;

use serde_json::{Map, Value};

use crate::error::ConversionError;

// The shared fixture copy is the documented spec. The crate also carries the
// same document so a Python sdist can compile without the fixtures tree.
const OPENAPI_SPEC: &str = include_str!("../openapi/all.yaml");
const SCHEMA_REF_PREFIX: &str = "#/components/schemas/";

pub fn load_openapi() -> Result<Value, ConversionError> {
    static SPEC: OnceLock<Result<Value, String>> = OnceLock::new();
    match SPEC.get_or_init(|| parse_openapi(OPENAPI_SPEC)) {
        Ok(spec) => Ok(spec.clone()),
        Err(error) => Err(ConversionError(error.clone())),
    }
}

pub fn load_openapi_text(text: &str) -> Result<Value, ConversionError> {
    parse_openapi(text).map_err(ConversionError)
}

fn parse_openapi(text: &str) -> Result<Value, String> {
    let data: Value =
        serde_yaml_ng::from_str(text).map_err(|error| format!("invalid OpenAPI spec: {error}"))?;
    if !data.is_object() {
        return Err("OpenAPI spec is not a mapping".into());
    }
    Ok(data)
}

pub fn schema_for(spec: &Value, name: &str) -> Result<Value, ConversionError> {
    let schemas = spec
        .pointer("/components/schemas")
        .and_then(Value::as_object)
        .ok_or_else(|| ConversionError("OpenAPI spec is missing components.schemas".into()))?;
    let schema = schemas
        .get(name)
        .ok_or_else(|| ConversionError(format!("OpenAPI schema {name} is missing")))?;
    resolve(schema, schemas)
}

pub fn validate_bundle(bundle: &Value) -> Result<(), ConversionError> {
    validate_bundle_with_spec(bundle, &load_openapi()?)
}

pub fn validate_bundle_with_spec(bundle: &Value, spec: &Value) -> Result<(), ConversionError> {
    if let Some(catalog) = bundle.get("catalog").filter(|value| !value.is_null()) {
        validate_instance(catalog, &schema_for(spec, "CreateCatalog")?, "catalog")?;
    }
    if let Some(schema) = bundle.get("schema").filter(|value| !value.is_null()) {
        validate_instance(schema, &schema_for(spec, "CreateSchema")?, "schema")?;
    }
    if let Some(tables) = bundle.get("tables").and_then(Value::as_array) {
        for table in tables {
            let name = table.get("name").and_then(Value::as_str).unwrap_or("");
            validate_instance(
                table,
                &schema_for(spec, "CreateTable")?,
                &format!("tables[{name}]"),
            )?;
        }
    }
    Ok(())
}

pub fn validate_instance(
    instance: &Value,
    schema: &Value,
    path: &str,
) -> Result<(), ConversionError> {
    let mut errors = Vec::new();
    collect_errors(instance, schema, "", &mut errors);
    if let Some((location, message)) = errors
        .into_iter()
        .min_by(|left, right| left.0.cmp(&right.0))
    {
        return Err(ConversionError(format!("{path}: {message} ({location})")));
    }
    Ok(())
}

fn resolve(node: &Value, schemas: &Map<String, Value>) -> Result<Value, ConversionError> {
    match node {
        Value::Array(items) => {
            let mut resolved = Vec::with_capacity(items.len());
            for item in items {
                resolved.push(resolve(item, schemas)?);
            }
            Ok(Value::Array(resolved))
        }
        Value::Object(map) => {
            if let Some(reference) = map.get("$ref").and_then(Value::as_str) {
                if !reference.starts_with(SCHEMA_REF_PREFIX) {
                    return Err(ConversionError(format!(
                        "unsupported OpenAPI ref {reference}"
                    )));
                }
                let name = &reference[SCHEMA_REF_PREFIX.len()..];
                let target = schemas
                    .get(name)
                    .ok_or_else(|| ConversionError(format!("OpenAPI schema {name} is missing")))?;
                let resolved = resolve(target, schemas)?;
                let extra: Map<String, Value> = map
                    .iter()
                    .filter(|(key, _)| key.as_str() != "$ref")
                    .map(|(key, value)| Ok((key.clone(), resolve(value, schemas)?)))
                    .collect::<Result<_, ConversionError>>()?;
                if extra.is_empty() {
                    return Ok(resolved);
                }
                let mut merged = match resolved {
                    Value::Object(object) => object,
                    other => {
                        return Ok(other);
                    }
                };
                merged.extend(extra);
                return Ok(Value::Object(merged));
            }
            let mut resolved = Map::new();
            for (key, value) in map {
                resolved.insert(key.clone(), resolve(value, schemas)?);
            }
            if let Some(Value::Array(parts)) = resolved.get("allOf").cloned() {
                let mut merged = Map::new();
                for part in parts {
                    if let Value::Object(object) = part {
                        merged.extend(object);
                    }
                }
                for (key, value) in resolved {
                    if key != "allOf" {
                        merged.insert(key, value);
                    }
                }
                return Ok(Value::Object(merged));
            }
            Ok(Value::Object(resolved))
        }
        other => Ok(other.clone()),
    }
}

fn collect_errors(
    instance: &Value,
    schema: &Value,
    location: &str,
    errors: &mut Vec<(String, String)>,
) {
    let Some(schema) = schema.as_object() else {
        return;
    };
    if let Some(expected) = schema.get("type") {
        if !type_matches(instance, expected) {
            errors.push((
                location.to_string(),
                format!(
                    "{} is not of type {}",
                    json_type_name(instance),
                    type_label(expected)
                ),
            ));
            return;
        }
    }
    if let Some(Value::Array(values)) = schema.get("enum") {
        if !values.iter().any(|value| value == instance) {
            errors.push((
                location.to_string(),
                format!("{instance} is not one of {values:?}"),
            ));
        }
    }
    if let Some(properties) = instance.as_object().filter(|_| {
        schema
            .get("type")
            .and_then(Value::as_str)
            .is_none_or(|kind| kind == "object")
            || schema.get("properties").is_some()
            || schema.get("required").is_some()
    }) {
        if let Some(Value::Array(required)) = schema.get("required") {
            for field in required {
                if let Some(name) = field.as_str() {
                    if !properties.contains_key(name) {
                        errors.push((
                            location.to_string(),
                            format!("'{name}' is a required property"),
                        ));
                    }
                }
            }
        }
        if let Some(Value::Object(schema_properties)) = schema.get("properties") {
            for (name, child_schema) in schema_properties {
                if let Some(child) = properties.get(name) {
                    collect_errors(child, child_schema, &join_path(location, name), errors);
                }
            }
        }
        match schema.get("additionalProperties") {
            Some(Value::Bool(false)) => {
                if let Some(Value::Object(schema_properties)) = schema.get("properties") {
                    for name in properties.keys() {
                        if !schema_properties.contains_key(name) {
                            errors.push((
                                join_path(location, name),
                                "additional property is not allowed".into(),
                            ));
                        }
                    }
                }
            }
            Some(additional) if additional.is_object() => {
                let declared = schema
                    .get("properties")
                    .and_then(Value::as_object)
                    .cloned()
                    .unwrap_or_default();
                for (name, child) in properties {
                    if !declared.contains_key(name) {
                        collect_errors(child, additional, &join_path(location, name), errors);
                    }
                }
            }
            _ => {}
        }
    }
    if let Some(items) = instance.as_array() {
        if let Some(item_schema) = schema.get("items") {
            for (index, item) in items.iter().enumerate() {
                collect_errors(
                    item,
                    item_schema,
                    &join_path(location, &index.to_string()),
                    errors,
                );
            }
        }
    }
}

fn type_matches(instance: &Value, expected: &Value) -> bool {
    match expected {
        Value::String(kind) => value_is_type(instance, kind),
        Value::Array(kinds) => kinds
            .iter()
            .filter_map(Value::as_str)
            .any(|kind| value_is_type(instance, kind)),
        _ => true,
    }
}

fn value_is_type(instance: &Value, kind: &str) -> bool {
    match kind {
        "object" => instance.is_object(),
        "array" => instance.is_array(),
        "string" => instance.is_string(),
        "boolean" => instance.is_boolean(),
        "null" => instance.is_null(),
        "integer" => instance.as_i64().is_some() || instance.as_u64().is_some(),
        "number" => instance.is_number(),
        _ => true,
    }
}

fn json_type_name(instance: &Value) -> &'static str {
    match instance {
        Value::Null => "null",
        Value::Bool(_) => "boolean",
        Value::Number(number) if number.is_i64() || number.is_u64() => "integer",
        Value::Number(_) => "number",
        Value::String(_) => "string",
        Value::Array(_) => "array",
        Value::Object(_) => "object",
    }
}

fn type_label(expected: &Value) -> String {
    match expected {
        Value::String(kind) => format!("'{kind}'"),
        other => other.to_string(),
    }
}

fn join_path(location: &str, part: &str) -> String {
    if location.is_empty() {
        part.to_string()
    } else {
        format!("{location}/{part}")
    }
}
