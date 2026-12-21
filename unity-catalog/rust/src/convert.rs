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

use serde_json::{json, Value};

use crate::catalog::build_catalog;
use crate::document::{load_document, load_document_text, parse_ossie_value, OssieDocument};
use crate::error::{ConversionError, Warnings};
use crate::options::ConvertOptions;
use crate::reverse::bundle_to_ossie;
use crate::validate::validate_bundle;

pub fn convert_ossie_to_unity_catalog(
    source: &Path,
    options: &ConvertOptions,
) -> Result<(Value, Warnings), ConversionError> {
    convert_ossie_document(parse_ossie_value(load_document(source)?)?, options)
}

pub fn convert_ossie_to_unity_catalog_text(
    text: &str,
    options: &ConvertOptions,
) -> Result<(Value, Warnings), ConversionError> {
    convert_ossie_document(parse_ossie_value(load_document_text(text)?)?, options)
}

pub fn convert_ossie_to_unity_catalog_value(
    document: &Value,
    options: &ConvertOptions,
) -> Result<(Value, Warnings), ConversionError> {
    convert_ossie_document(parse_ossie_value(document.clone())?, options)
}

fn convert_ossie_document(
    document: OssieDocument,
    options: &ConvertOptions,
) -> Result<(Value, Warnings), ConversionError> {
    if document.kind == "bundle" {
        return Err(ConversionError(
            "input is already a Unity Catalog bundle".into(),
        ));
    }
    let mut warnings = Warnings::default();
    let model = document.semantic_model.as_ref().ok_or_else(|| {
        ConversionError("Unity Catalog conversion needs an Ossie semantic model".into())
    })?;
    let catalog_payload = build_catalog(model, options, &mut warnings)?;
    let mut bundle = json!({
        "format": "ossie-unity-catalog",
        "format_version": "1",
        "source_kind": document.kind,
        "catalog": catalog_payload["catalog"],
        "schema": catalog_payload["schema"],
        "tables": catalog_payload["tables"],
        "metric_views": catalog_payload["metric_views"],
        "warnings": [],
    });
    bundle["warnings"] = json!(warnings
        .0
        .iter()
        .map(ToString::to_string)
        .collect::<Vec<_>>());
    validate_bundle(&bundle)?;
    Ok((bundle, warnings))
}

pub fn convert_unity_catalog_to_ossie(
    source: &Path,
    source_mode: &str,
) -> Result<(Value, Warnings), ConversionError> {
    if source.is_dir() {
        let bundle_path = source.join("bundle.json");
        if !bundle_path.is_file() {
            return Err(ConversionError(format!(
                "{} has no bundle.json",
                source.display()
            )));
        }
        return convert_unity_catalog_to_ossie_value(&load_document(&bundle_path)?, source_mode);
    }
    convert_unity_catalog_to_ossie_value(&load_document(source)?, source_mode)
}

pub fn convert_unity_catalog_to_ossie_text(
    text: &str,
    source_mode: &str,
) -> Result<(Value, Warnings), ConversionError> {
    convert_unity_catalog_to_ossie_value(&load_document_text(text)?, source_mode)
}

pub fn convert_unity_catalog_to_ossie_value(
    data: &Value,
    source_mode: &str,
) -> Result<(Value, Warnings), ConversionError> {
    let mut warnings = Warnings::default();
    if is_bundle(data) {
        return Ok((bundle_to_ossie(data, &mut warnings, source_mode)?, warnings));
    }
    Err(ConversionError(
        "input is not a Unity Catalog bundle".into(),
    ))
}

fn is_bundle(data: &Value) -> bool {
    data.get("format").and_then(Value::as_str) == Some("ossie-unity-catalog")
        || (data.get("tables").is_some()
            && (data.get("catalog").is_some() || data.get("metric_views").is_some()))
}
