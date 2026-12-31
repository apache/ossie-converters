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

use serde_json::Value;
use uuid::Uuid;

use crate::error::ConversionError;

pub const DEFAULT_METASTORE_ID: &str = "00000000-0000-4000-8000-000000000001";
const UUID_NS: Uuid = Uuid::from_bytes([
    0x6b, 0xa7, 0xb8, 0x11, 0x9d, 0xad, 0x11, 0xd1, 0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30, 0xc8,
]);

pub fn stable_uuid(parts: &[&str]) -> String {
    Uuid::new_v5(&UUID_NS, parts.join("/").as_bytes()).to_string()
}

pub fn slug_domain_id(name: &str) -> Result<String, ConversionError> {
    let mut slug: String = name
        .to_lowercase()
        .chars()
        .map(|ch| if ch.is_ascii_alphanumeric() { ch } else { '-' })
        .collect();
    while slug.contains("--") {
        slug = slug.replace("--", "-");
    }
    let slug = slug.trim_matches('-').to_string();
    if slug.is_empty() {
        return Err(ConversionError(format!(
            "cannot derive a domain ID from {name:?}"
        )));
    }
    let mut slug = if slug
        .chars()
        .next()
        .is_some_and(|ch| ch.is_ascii_alphabetic())
    {
        slug
    } else {
        format!("d-{slug}")
    };
    if slug.len() > 63 {
        slug.truncate(63);
        slug = slug.trim_end_matches('-').to_string();
    }
    let valid = slug
        .chars()
        .next()
        .is_some_and(|ch| ch.is_ascii_lowercase())
        && slug
            .chars()
            .all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '-')
        && !slug.ends_with('-');
    if !valid {
        return Err(ConversionError(format!(
            "domain ID {slug:?} derived from {name:?} is invalid"
        )));
    }
    Ok(slug)
}

pub fn uc_ident(name: &str) -> Result<String, ConversionError> {
    // Match Python's re.sub(r"[^A-Za-z0-9_]+", "_", name): a run of invalid
    // characters becomes one underscore, and original underscores are kept.
    let mut ident = String::new();
    let mut in_invalid_run = false;
    for ch in name.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' {
            ident.push(ch);
            in_invalid_run = false;
        } else if !in_invalid_run {
            ident.push('_');
            in_invalid_run = true;
        }
    }
    ident = ident.trim_matches('_').to_string();
    if ident.is_empty() {
        return Err(ConversionError(format!(
            "cannot derive a Unity Catalog identifier from {name:?}"
        )));
    }
    if ident.chars().next().is_some_and(|ch| ch.is_ascii_digit()) {
        ident = format!("n_{ident}");
    }
    Ok(ident)
}

fn split_source_parts(source: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut current = String::new();
    let mut quote = None;
    for ch in source.chars() {
        if let Some(mark) = quote {
            if ch == mark {
                quote = None;
            } else {
                current.push(ch);
            }
            continue;
        }
        if ch == '`' || ch == '"' {
            quote = Some(ch);
            continue;
        }
        if ch == '.' {
            parts.push(current.trim().to_string());
            current.clear();
            continue;
        }
        current.push(ch);
    }
    parts.push(current.trim().to_string());
    parts
}

pub fn looks_like_sql(source: &str) -> bool {
    let trimmed = source.trim();
    let head = trimmed
        .split_whitespace()
        .next()
        .unwrap_or("")
        .to_uppercase();
    matches!(head.as_str(), "SELECT" | "WITH" | "VALUES") || trimmed.contains(' ')
}

pub fn qualify_source(
    source: &str,
    catalog: &str,
    schema: &str,
) -> Result<(String, String, String, bool), ConversionError> {
    let text = source.trim();
    if text.is_empty() {
        return Err(ConversionError("dataset source is empty".into()));
    }
    if looks_like_sql(text) {
        return Ok((catalog.into(), schema.into(), String::new(), true));
    }
    let parts = split_source_parts(text);
    match parts.len() {
        1 => Ok((catalog.into(), schema.into(), uc_ident(&parts[0])?, false)),
        2 => Ok((
            catalog.into(),
            uc_ident(&parts[0])?,
            uc_ident(&parts[1])?,
            false,
        )),
        3 => Ok((
            uc_ident(&parts[0])?,
            uc_ident(&parts[1])?,
            uc_ident(&parts[2])?,
            false,
        )),
        _ => Err(ConversionError(format!(
            "source {source:?} is not a 1- to 3-part name or a SQL query"
        ))),
    }
}

pub fn synonyms_of(owner: &Value) -> Vec<String> {
    let Some(context) = owner.get("ai_context").and_then(Value::as_object) else {
        return Vec::new();
    };
    let mut seen = std::collections::BTreeSet::new();
    let mut result = Vec::new();
    if let Some(items) = context.get("synonyms").and_then(Value::as_array) {
        for item in items {
            let mut text = item
                .as_str()
                .unwrap_or(&item.to_string())
                .trim()
                .to_string();
            if text.is_empty() || !seen.insert(text.clone()) {
                continue;
            }
            if text.chars().count() > 200 {
                text = text.chars().take(200).collect();
            }
            result.push(text);
        }
    }
    result.sort();
    result.truncate(50);
    result
}

pub fn expression_sql(owner: &Value) -> Option<String> {
    let expression = owner.get("expression")?;
    if let Some(sql) = expression.get("sql").and_then(Value::as_str) {
        if !sql.trim().is_empty() {
            return Some(sql.trim().to_string());
        }
    }
    if let Some(entries) = expression
        .get("nonportable_dialects")
        .and_then(Value::as_array)
    {
        for entry in entries {
            if let Some(text) = entry.get("expression").and_then(Value::as_str) {
                if !text.trim().is_empty() {
                    return Some(text.trim().to_string());
                }
            }
        }
    }
    None
}

pub fn spark_expression(owner: &Value) -> Option<(String, Option<String>)> {
    let expression = owner.get("expression")?;
    if let Some(sql) = expression.get("sql").and_then(Value::as_str) {
        if !sql.trim().is_empty() {
            return Some((sql.trim().to_string(), None));
        }
    }
    let entries = expression
        .get("nonportable_dialects")
        .and_then(Value::as_array)?;
    for dialect in ["DATABRICKS", "ANSI_SQL"] {
        for entry in entries {
            if entry.get("dialect").and_then(Value::as_str) != Some(dialect) {
                continue;
            }
            if let Some(text) = entry.get("expression").and_then(Value::as_str) {
                if !text.trim().is_empty() {
                    return Some((text.trim().to_string(), Some(dialect.to_string())));
                }
            }
        }
    }
    None
}

pub fn type_json(name: &str, type_name: &str, type_text: &str) -> String {
    let spark_type = if type_name == "LONG" {
        "long"
    } else {
        type_text
    };
    format!(
        "{{\"metadata\":{{}},\"name\":{},\"nullable\":true,\"type\":{}}}",
        serde_json::to_string(name).unwrap_or_else(|_| "\"\"".into()),
        serde_json::to_string(spark_type).unwrap_or_else(|_| "\"string\"".into())
    )
}

pub fn column_type(
    datatype: Option<&str>,
) -> (&'static str, &'static str, Option<i64>, Option<i64>) {
    match datatype.unwrap_or("") {
        "Integer" => ("LONG", "bigint", None, None),
        "Decimal" => ("DECIMAL", "decimal(38,18)", Some(38), Some(18)),
        "Float" => ("DOUBLE", "double", None, None),
        "Boolean" => ("BOOLEAN", "boolean", None, None),
        "Date" => ("DATE", "date", None, None),
        "DateTime" => ("TIMESTAMP_NTZ", "timestamp_ntz", None, None),
        "DateTimeTz" => ("TIMESTAMP", "timestamp", None, None),
        _ => ("STRING", "string", None, None),
    }
}

pub fn property_datatype(datatype: Option<&str>) -> &'static str {
    match datatype.unwrap_or("") {
        "Integer" => "INT",
        "Decimal" => "DECIMAL",
        "Float" => "FLOAT",
        "Boolean" => "BOOLEAN",
        "Date" => "DATE",
        "DateTime" | "DateTimeTz" => "DATETIME",
        _ => "STRING",
    }
}

pub fn clip(text: Option<&str>, limit: usize) -> Option<String> {
    let value = text?.trim();
    if value.is_empty() {
        None
    } else {
        Some(value.chars().take(limit).collect())
    }
}

pub fn page_display_name(name: &str) -> Result<String, ConversionError> {
    let text = name.trim();
    if text.is_empty() {
        return Err(ConversionError("page display name is empty".into()));
    }
    Ok(text.chars().take(200).collect())
}

pub fn cardinality_to_uc(value: &str) -> &'static str {
    match value {
        "OneToMany" => "ONE_TO_MANY",
        "OneToOne" => "ONE_TO_ONE",
        "ManyToMany" => "MANY_TO_MANY",
        _ => "MANY_TO_ONE",
    }
}

pub fn cardinality_from_uc(value: &str) -> Option<&'static str> {
    match value {
        "MANY_TO_ONE" => Some("ManyToOne"),
        "ONE_TO_MANY" => Some("OneToMany"),
        "ONE_TO_ONE" => Some("OneToOne"),
        "MANY_TO_MANY" => Some("ManyToMany"),
        _ => None,
    }
}
