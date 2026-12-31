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

use crate::document::dump_json;
use crate::error::ConversionError;
use crate::yaml_emit::dump_yaml;

pub fn write_bundle(bundle: &Value, output: &Path) -> Result<(), ConversionError> {
    std::fs::create_dir_all(output)?;
    std::fs::write(output.join("bundle.json"), dump_json(bundle))?;
    if let Some(catalog) = bundle.get("catalog") {
        std::fs::write(output.join("catalog.json"), dump_json(catalog))?;
    }
    if let Some(schema) = bundle.get("schema") {
        std::fs::write(output.join("schema.json"), dump_json(schema))?;
    }
    let tables_dir = output.join("tables");
    std::fs::create_dir_all(&tables_dir)?;
    for table in bundle
        .get("tables")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let name = table.get("name").and_then(Value::as_str).unwrap_or("table");
        std::fs::write(tables_dir.join(format!("{name}.json")), dump_json(&table))?;
    }
    let views_dir = output.join("metric_views");
    std::fs::create_dir_all(&views_dir)?;
    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let name = view.get("name").and_then(Value::as_str).unwrap_or("view");
        std::fs::write(
            views_dir.join(format!("{name}.yaml")),
            dump_yaml(&view["yaml"]),
        )?;
    }
    std::fs::write(output.join("domain.json"), dump_json(&bundle["domain"]))?;
    std::fs::write(
        output.join("pages.json"),
        dump_json(bundle.get("pages").unwrap_or(&json_empty_array())),
    )?;
    std::fs::write(
        output.join("page_links.json"),
        dump_json(bundle.get("page_links").unwrap_or(&json_empty_array())),
    )?;
    std::fs::write(
        output.join("tags.json"),
        dump_json(bundle.get("tags").unwrap_or(&json_empty_array())),
    )?;
    std::fs::write(
        output.join("source.json"),
        dump_json(bundle.get("source").unwrap_or(&json_empty_object())),
    )?;
    std::fs::write(
        output.join("snippets.json"),
        dump_json(bundle.get("snippets").unwrap_or(&json_empty_array())),
    )?;
    std::fs::write(
        output.join("ontology.ttl"),
        bundle.get("turtle").and_then(Value::as_str).unwrap_or(""),
    )?;
    std::fs::write(
        output.join("warnings.json"),
        dump_json(bundle.get("warnings").unwrap_or(&json_empty_array())),
    )?;
    Ok(())
}

fn json_empty_array() -> Value {
    Value::Array(Vec::new())
}

fn json_empty_object() -> Value {
    Value::Object(serde_json::Map::new())
}

pub fn read_bundle(path: &Path) -> Result<Value, ConversionError> {
    let bundle_path = if path.is_dir() {
        path.join("bundle.json")
    } else {
        path.to_path_buf()
    };
    let text = std::fs::read_to_string(bundle_path)?;
    serde_json::from_str(&text).map_err(|error| ConversionError(error.to_string()))
}
