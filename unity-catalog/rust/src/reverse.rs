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

use serde_json::{json, Map, Value};

use crate::error::{ConversionError, Warnings};
use crate::names::looks_like_sql;

pub const DEFAULT_SOURCE_MODE: &str = "governed";
pub const BYPASS_SOURCE_MODE: &str = "bypass-metric-view-governance";
pub const SOURCE_MODES: [&str; 2] = ["governed", "bypass-metric-view-governance"];
const MEASURE_DIALECT: &str = "SPARK";

const SQL_WORDS: &[&str] = &[
    "ALL",
    "AND",
    "AS",
    "ASC",
    "AVG",
    "BETWEEN",
    "BY",
    "CASE",
    "CAST",
    "COALESCE",
    "COUNT",
    "CURRENT_DATE",
    "CURRENT_TIMESTAMP",
    "DATE",
    "DAY",
    "DESC",
    "DISTINCT",
    "ELSE",
    "END",
    "ESCAPE",
    "EXISTS",
    "EXTRACT",
    "FALSE",
    "FILTER",
    "FIRST",
    "FROM",
    "GROUP",
    "HAVING",
    "HOUR",
    "IF",
    "IN",
    "INTERVAL",
    "IS",
    "LAST",
    "LIKE",
    "MAX",
    "MIN",
    "MINUTE",
    "MONTH",
    "NOT",
    "NULL",
    "NULLIF",
    "NULLS",
    "ON",
    "OR",
    "ORDER",
    "OVER",
    "PARTITION",
    "SECOND",
    "SELECT",
    "SUM",
    "THEN",
    "TIMESTAMP",
    "TRUE",
    "WHEN",
    "WHERE",
    "WITH",
    "YEAR",
];

pub fn parse_source_mode(source_mode: &str) -> Result<&'static str, ConversionError> {
    match source_mode.trim().to_ascii_lowercase().as_str() {
        "governed" => Ok("governed"),
        "bypass-metric-view-governance" => Ok(BYPASS_SOURCE_MODE),
        other => Err(ConversionError(format!(
            "source_mode must be one of governed, bypass-metric-view-governance; got {other:?}"
        ))),
    }
}

pub fn bundle_to_ossie(
    bundle: &Value,
    warnings: &mut Warnings,
    source_mode: &str,
) -> Result<Value, ConversionError> {
    let mut normalized = bundle.clone();
    normalize_metric_views(&mut normalized);
    Ok(semantic_from_bundle(
        &normalized,
        warnings,
        parse_source_mode(source_mode)?,
    ))
}

fn normalize_metric_views(bundle: &mut Value) {
    let mut views = bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut seen: BTreeSet<String> = views
        .iter()
        .filter_map(|view| {
            view.get("name")
                .and_then(Value::as_str)
                .or_else(|| view.pointer("/table/name").and_then(Value::as_str))
                .map(str::to_string)
        })
        .collect();
    for table in bundle
        .get("tables")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if table.get("table_type").and_then(Value::as_str) != Some("METRIC_VIEW") {
            continue;
        }
        let name = table
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if name.is_empty() || !seen.insert(name.clone()) {
            continue;
        }
        let yaml = table
            .get("view_definition")
            .and_then(Value::as_str)
            .and_then(|text| serde_yaml_ng::from_str::<Value>(text).ok())
            .unwrap_or(Value::Null);
        views.push(json!({
            "name": name,
            "full_name": format!(
                "{}.{}.{}",
                table.get("catalog_name").and_then(Value::as_str).unwrap_or(""),
                table.get("schema_name").and_then(Value::as_str).unwrap_or(""),
                name
            ),
            "yaml": yaml,
            "table": table,
        }));
    }
    bundle["metric_views"] = json!(views);
}

fn dataset_tables(bundle: &Value) -> Vec<Value> {
    bundle
        .get("tables")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter(|table| {
            table.pointer("/properties/ossie.dataset").is_some()
                && table.get("table_type").and_then(Value::as_str) != Some("METRIC_VIEW")
        })
        .collect()
}

fn semantic_from_bundle(bundle: &Value, warnings: &mut Warnings, source_mode: &str) -> Value {
    let catalog = bundle.get("catalog").cloned().unwrap_or(json!({}));
    let model_name = catalog
        .pointer("/properties/ossie.model")
        .and_then(Value::as_str)
        .unwrap_or("unity_catalog_model");
    if source_mode == BYPASS_SOURCE_MODE {
        warnings.warn(
            "BYPASS_METRIC_VIEW_GOVERNANCE",
            "bypass-metric-view-governance queries underlying sources directly and can expose columns the metric view omitted",
            "",
        );
    }
    let datasets = if source_mode == "governed" {
        governed_datasets(bundle, warnings)
    } else {
        bypass_datasets(bundle, warnings)
    };
    if datasets.is_empty() {
        warnings.warn("NO_TABLES", "bundle has no Ossie dataset tables", "");
    }
    let dataset_names: BTreeSet<String> = datasets
        .iter()
        .filter_map(|dataset| {
            dataset
                .get("name")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .collect();
    let relationships: Vec<Value> = relationships_from_catalog(&catalog)
        .into_iter()
        .filter(|rel| {
            let origin = rel.get("from").and_then(Value::as_str).unwrap_or("");
            let destination = rel.get("to").and_then(Value::as_str).unwrap_or("");
            dataset_names.contains(origin) && dataset_names.contains(destination)
        })
        .collect();
    if source_mode == BYPASS_SOURCE_MODE {
        warn_model_metric_view_filters(bundle, warnings);
    }
    // Bypass mode round-trips the original Ossie document from ossie.*
    // properties. Governed mode imports the current metric-view definition,
    // including model-scoped views, so filters stay on the governed source.
    let model_metrics = if source_mode == "governed" {
        Vec::new()
    } else {
        model_metrics(bundle)
    };
    let mut document = json!({
        "version": "0.3.0.dev0",
        "name": model_name,
        "datasets": if datasets.is_empty() {
            json!([{"name": "placeholder", "source": "placeholder", "fields": [{"name": "id", "expression": {"sql": "id"}}]}])
        } else {
            json!(datasets)
        },
    });
    if let Some(description) = catalog.get("comment").and_then(Value::as_str) {
        document["description"] = json!(description);
    }
    if !relationships.is_empty() {
        document["relationships"] = json!(relationships);
    }
    if !model_metrics.is_empty() {
        document["metrics"] = json!(model_metrics);
    }
    document["nonportable_extensions"] = json!([{
        "vendor_name": "UNITY_CATALOG",
        "data": {
            "catalog": catalog.get("name"),
        }
    }]);
    document
}

fn bypass_datasets(bundle: &Value, warnings: &mut Warnings) -> Vec<Value> {
    let mut datasets = Vec::new();
    for table in dataset_sources(bundle) {
        let dataset_name = dataset_name_of(&table);
        let records = json_list(table.pointer("/properties/ossie.fields"));
        let mut fields = Vec::new();
        if !records.is_empty() {
            for record in records {
                fields.push(field_from_record(&record, false));
            }
        } else if table.get("table_type").and_then(Value::as_str) == Some("METRIC_VIEW") {
            fields.extend(fields_from_metric_view(bundle, dataset_name));
        } else {
            fields.extend(fields_from_columns(bundle, &table, dataset_name));
        }
        let source = bypass_source(bundle, &table, dataset_name);
        let mut dataset = json!({
            "name": dataset_name,
            "source": source,
            "fields": fields,
        });
        let predicate = dataset_metric_view_filter(bundle, dataset_name);
        if !predicate.is_empty() {
            dataset["source"] = json!(source_with_filter(&source, &predicate));
            warnings.warn(
                "METRIC_VIEW_FILTER",
                &format!(
                    "metric view filter \"{predicate}\" was applied via a SELECT * ... WHERE source wrapper"
                ),
                &format!("datasets[{dataset_name}]"),
            );
        }
        copy_dataset_metadata(&mut dataset, &table, dataset_name);
        let metrics = dataset_metrics(bundle, dataset_name);
        if !metrics.is_empty() {
            dataset["metrics"] = json!(metrics);
        }
        datasets.push(dataset);
    }
    datasets
}

fn bypass_source(bundle: &Value, table: &Value, dataset_name: &str) -> String {
    if let Some(source) = table
        .pointer("/properties/ossie.source")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
    {
        return source.to_string();
    }
    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if metric_view_kind(&view) == Some("model") {
            continue;
        }
        if metric_view_dataset_name(&view) != dataset_name {
            continue;
        }
        if let Some(source) = metric_view_yaml(&view)
            .get("source")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
        {
            return source.to_string();
        }
    }
    format!(
        "{}.{}.{}",
        table["catalog_name"].as_str().unwrap_or(""),
        table["schema_name"].as_str().unwrap_or(""),
        table["name"].as_str().unwrap_or("")
    )
}

fn fields_from_metric_view(bundle: &Value, dataset_name: &str) -> Vec<Value> {
    let mut fields = Vec::new();
    for (name, expr) in dataset_dimensions(bundle, dataset_name).into_values() {
        fields.push(json!({"name": name, "expression": {"sql": expr}}));
    }
    fields
}

fn dataset_name_of(table: &Value) -> &str {
    table
        .pointer("/properties/ossie.dataset")
        .and_then(Value::as_str)
        .or_else(|| table.get("name").and_then(Value::as_str))
        .unwrap_or("")
}

fn governed_datasets(bundle: &Value, warnings: &mut Warnings) -> Vec<Value> {
    let mut datasets = Vec::new();
    let mut seen = BTreeSet::new();
    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        // Dataset views, model views, and plain Spark metric views without
        // ossie.* properties all become governed datasets sourced from the
        // metric view itself.
        let dataset_name = view
            .pointer("/table/properties/ossie.dataset")
            .and_then(Value::as_str)
            .or_else(|| view.pointer("/table/name").and_then(Value::as_str))
            .or_else(|| view.get("name").and_then(Value::as_str))
            .unwrap_or("")
            .to_string();
        if dataset_name.is_empty() || !seen.insert(dataset_name.clone()) {
            continue;
        }
        datasets.push(governed_dataset(bundle, &view, &dataset_name, warnings));
    }
    for table in dataset_tables(bundle) {
        let dataset_name = table
            .pointer("/properties/ossie.dataset")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if dataset_name.is_empty() || !seen.insert(dataset_name.clone()) {
            continue;
        }
        datasets.push(unpacked_table_dataset(bundle, &table, &dataset_name));
    }
    datasets
}

fn governed_dataset(
    bundle: &Value,
    view: &Value,
    dataset_name: &str,
    warnings: &mut Warnings,
) -> Value {
    let table = view.get("table").cloned().unwrap_or(Value::Null);
    let catalog_name = table
        .get("catalog_name")
        .and_then(Value::as_str)
        .or_else(|| bundle.pointer("/catalog/name").and_then(Value::as_str))
        .unwrap_or("");
    let schema_name = table
        .get("schema_name")
        .and_then(Value::as_str)
        .or_else(|| bundle.pointer("/schema/name").and_then(Value::as_str))
        .unwrap_or("");
    let view_name = table
        .get("name")
        .and_then(Value::as_str)
        .or_else(|| view.get("name").and_then(Value::as_str))
        .unwrap_or("");
    let source = format!("{catalog_name}.{schema_name}.{view_name}");
    let dimensions = view_dimensions(view);
    let field_records = json_list(table.pointer("/properties/ossie.fields"));
    let records: BTreeMap<String, Value> = field_records
        .iter()
        .filter_map(|record| {
            let name = record.get("name").and_then(Value::as_str)?.to_string();
            Some((name, record.clone()))
        })
        .collect();
    let mut fields = Vec::new();
    let mut seen_fields = BTreeSet::new();
    for dimension in &dimensions {
        let name = dimension.0.as_str();
        seen_fields.insert(name.to_string());
        fields.push(governed_field(
            name,
            records.get(name).unwrap_or(&Value::Null),
        ));
    }
    // Fields omitted from the metric view, such as vendor-only dialects, keep
    // their names so relationships remain valid. Do not invent portable sql for
    // a column the metric view does not expose.
    for record in &field_records {
        let Some(name) = record.get("name").and_then(Value::as_str) else {
            continue;
        };
        if seen_fields.insert(name.to_string()) {
            if let Some(field) = unexposed_governed_field(name, record) {
                warnings.warn(
                    "FIELD_UNEXPOSED",
                    "field is not exposed on the metric view; dialect expressions were kept without portable sql",
                    &format!("datasets[{dataset_name}].fields[{name}]"),
                );
                fields.push(field);
            } else {
                warnings.warn(
                    "FIELD_UNEXPOSED",
                    "field is not exposed on the metric view and has no dialect expression; omitted",
                    &format!("datasets[{dataset_name}].fields[{name}]"),
                );
            }
        }
    }
    let mut dataset = json!({
        "name": dataset_name,
        "source": source,
        "fields": fields,
    });
    copy_dataset_metadata(&mut dataset, &table, dataset_name);
    let metrics = governed_metrics(view, dataset_name, &dimensions, warnings);
    if !metrics.is_empty() {
        dataset["metrics"] = json!(metrics);
    }
    dataset
}

fn governed_field(name: &str, record: &Value) -> Value {
    let mut field = json!({
        "name": name,
        "expression": {"sql": ossie_ident(name)},
    });
    copy_field_metadata(&mut field, record);
    field
}

fn unexposed_governed_field(name: &str, record: &Value) -> Option<Value> {
    let dialects: Vec<Value> = record
        .pointer("/expression/nonportable_dialects")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter(|entry| {
            entry.get("dialect").and_then(Value::as_str).is_some()
                && entry.get("expression").and_then(Value::as_str).is_some()
        })
        .collect();
    if dialects.is_empty() {
        return None;
    }
    let mut field = json!({
        "name": name,
        "expression": {"nonportable_dialects": dialects},
    });
    copy_field_metadata(&mut field, record);
    Some(field)
}

fn copy_field_metadata(field: &mut Value, record: &Value) {
    if let Some(datatype) = record.get("datatype") {
        field["datatype"] = datatype.clone();
    }
    if let Some(description) = record.get("description").and_then(Value::as_str) {
        field["description"] = json!(description);
    }
    if let Some(display_name) = record.get("display_name") {
        if !display_name.is_null() {
            field["display_name"] = display_name.clone();
        }
    }
    if let Some(extended_metadata) = record.get("extended_metadata") {
        if extended_metadata.is_object() {
            field["extended_metadata"] = extended_metadata.clone();
        }
    }
}

fn unpacked_table_dataset(bundle: &Value, table: &Value, dataset_name: &str) -> Value {
    let records = json_list(table.pointer("/properties/ossie.fields"));
    let mut fields = Vec::new();
    if !records.is_empty() {
        for record in records {
            fields.push(field_from_record(&record, false));
        }
    } else {
        fields.extend(fields_from_columns(bundle, table, dataset_name));
    }
    let source = table
        .pointer("/properties/ossie.source")
        .and_then(Value::as_str)
        .map(str::to_string)
        .unwrap_or_else(|| {
            format!(
                "{}.{}.{}",
                table["catalog_name"].as_str().unwrap_or(""),
                table["schema_name"].as_str().unwrap_or(""),
                table["name"].as_str().unwrap_or("")
            )
        });
    let mut dataset = json!({
        "name": dataset_name,
        "source": source,
        "fields": fields,
    });
    copy_dataset_metadata(&mut dataset, table, dataset_name);
    dataset
}

fn field_from_record(record: &Value, _governed: bool) -> Value {
    let name = record.get("name").and_then(Value::as_str).unwrap_or("");
    let mut field = json!({"name": name});
    if let Some(expression) = record.get("expression") {
        field["expression"] = expression.clone();
    } else {
        field["expression"] = json!({"sql": name});
    }
    if let Some(datatype) = record.get("datatype") {
        field["datatype"] = datatype.clone();
    }
    if let Some(description) = record.get("description").and_then(Value::as_str) {
        field["description"] = json!(description);
    }
    if let Some(display_name) = record.get("display_name") {
        if !display_name.is_null() {
            field["display_name"] = display_name.clone();
        }
    }
    if let Some(extended_metadata) = record.get("extended_metadata") {
        if extended_metadata.is_object() {
            field["extended_metadata"] = extended_metadata.clone();
        }
    }
    field
}

fn fields_from_columns(bundle: &Value, table: &Value, dataset_name: &str) -> Vec<Value> {
    let dimensions = dataset_dimensions(bundle, dataset_name);
    let mut fields = Vec::new();
    for column in table
        .get("columns")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let column_name = column["name"].as_str().unwrap_or("");
        let dimension = dimensions.get(column_name);
        let name = dimension
            .map(|(name, _)| name.as_str())
            .unwrap_or(column_name);
        let expression = dimension
            .map(|(_, expr)| expr.as_str())
            .unwrap_or(column_name);
        let mut field = json!({"name": name, "expression": {"sql": expression}});
        if let Some(datatype) = column_to_ossie(
            column
                .get("type_name")
                .and_then(Value::as_str)
                .unwrap_or(""),
        ) {
            field["datatype"] = json!(datatype);
        }
        if let Some(comment) = column.get("comment").and_then(Value::as_str) {
            if comment != name && comment != column_name {
                field["description"] =
                    json!(comment.split(" Expression: ").next().unwrap_or(comment));
            }
        }
        fields.push(field);
    }
    fields
}

fn copy_dataset_metadata(dataset: &mut Value, table: &Value, dataset_name: &str) {
    if let Some(description) = table
        .pointer("/properties/ossie.description")
        .and_then(Value::as_str)
    {
        dataset["description"] = json!(description);
    } else if let Some(comment) = table.get("comment").and_then(Value::as_str) {
        if comment != dataset_name {
            dataset["description"] = json!(comment);
        }
    }
    if let Some(primary) = table.pointer("/properties/ossie.primary_key") {
        dataset["primary_key"] = json!(primary_key(primary));
    }
}

fn view_dimensions(view: &Value) -> Vec<(String, String)> {
    let mut dimensions = Vec::new();
    for dimension in metric_view_yaml(view)
        .get("dimensions")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let Some(name) = dimension.get("name").and_then(Value::as_str) else {
            continue;
        };
        let expr = dimension
            .get("expr")
            .and_then(Value::as_str)
            .filter(|expr| !expr.is_empty())
            .unwrap_or(name);
        dimensions.push((name.to_string(), expr.to_string()));
    }
    dimensions
}

fn governed_metrics(
    view: &Value,
    dataset_name: &str,
    dimensions: &[(String, String)],
    warnings: &mut Warnings,
) -> Vec<Value> {
    let table = view.get("table").cloned().unwrap_or(Value::Null);
    let records: BTreeMap<String, Value> = json_list(table.pointer("/properties/ossie.metrics"))
        .into_iter()
        .filter_map(|record| {
            let name = record.get("name").and_then(Value::as_str)?.to_string();
            Some((name, record))
        })
        .collect();
    let comments: BTreeMap<String, String> = table
        .get("columns")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter_map(|column| {
            Some((
                column.get("name")?.as_str()?.to_string(),
                column.get("comment")?.as_str()?.to_string(),
            ))
        })
        .collect();
    let mut metrics = Vec::new();
    for measure in metric_view_yaml(view)
        .get("measures")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let Some(name) = measure.get("name").and_then(Value::as_str) else {
            continue;
        };
        let measure_expr = measure
            .get("expr")
            .and_then(Value::as_str)
            .filter(|expr| !expr.is_empty())
            .unwrap_or(name);
        let mut expression = Map::new();
        let reason = nonportable_measure_reason(&measure, measure_expr);
        let portable = if reason.is_some() {
            None
        } else {
            portable_sql(measure_expr, dimensions)
        };
        if let Some(portable) = portable {
            expression.insert("sql".into(), json!(portable));
        } else if let Some(reason) = reason {
            warnings.warn(
                "METRIC_NOT_PORTABLE",
                reason,
                &format!("datasets[{dataset_name}].metrics[{name}]"),
            );
        } else {
            warnings.warn(
                "METRIC_UNEXPOSED_INPUTS",
                "metric uses unexposed inputs; only the Spark SQL MEASURE() expression was emitted",
                &format!("datasets[{dataset_name}].metrics[{name}]"),
            );
        }
        expression.insert(
            "nonportable_dialects".into(),
            json!([{
                "dialect": MEASURE_DIALECT,
                "expression": format!("MEASURE(source.{})", spark_ident(name)),
            }]),
        );
        let mut metric = json!({
            "name": name,
            "expression": expression,
        });
        let record = records.get(name);
        let description = record
            .and_then(|item| item.get("description").and_then(Value::as_str))
            .or_else(|| measure.get("comment").and_then(Value::as_str))
            .or_else(|| comments.get(name).map(String::as_str));
        if let Some(description) = description {
            if description != name {
                metric["description"] = json!(description);
            }
        }
        metrics.push(metric);
    }
    metrics
}

fn nonportable_measure_reason(measure: &Value, expression: &str) -> Option<&'static str> {
    if measure_has_window(measure) {
        return Some("measure has a window; only the Spark SQL MEASURE() expression was emitted");
    }
    if has_count_if(expression) {
        return Some("measure uses COUNT_IF; only the Spark SQL MEASURE() expression was emitted");
    }
    None
}

fn measure_has_window(measure: &Value) -> bool {
    match measure.get("window") {
        None | Some(Value::Null) => false,
        Some(Value::Bool(flag)) => *flag,
        Some(Value::Array(items)) => !items.is_empty(),
        Some(Value::Object(map)) => !map.is_empty(),
        Some(Value::String(text)) => !text.is_empty(),
        Some(_) => true,
    }
}

fn has_count_if(expression: &str) -> bool {
    let upper = expression.to_ascii_uppercase();
    let bytes = upper.as_bytes();
    let mut index = 0;
    while let Some(found) = upper[index..].find("COUNT_IF") {
        let start = index + found;
        let before_ok = start == 0 || !is_ident_byte(bytes[start - 1]);
        let mut look = start + "COUNT_IF".len();
        while look < bytes.len() && (bytes[look] as char).is_ascii_whitespace() {
            look += 1;
        }
        if before_ok && look < bytes.len() && bytes[look] == b'(' {
            return true;
        }
        index = start + 1;
    }
    false
}

fn is_ident_byte(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || byte == b'_'
}

fn portable_sql(expression: &str, dimensions: &[(String, String)]) -> Option<String> {
    let mut mapping = BTreeMap::new();
    for (name, expr) in dimensions {
        mapping.insert(name.to_ascii_lowercase(), name.clone());
        if is_simple_ident(expr) {
            mapping
                .entry(expr.to_ascii_lowercase())
                .or_insert_with(|| name.clone());
        }
    }
    let refs = column_refs(expression)?;
    for (qualifier, name) in refs {
        if !qualifier.is_empty() && !qualifier.eq_ignore_ascii_case("source") {
            return None;
        }
        if !mapping.contains_key(&name.to_ascii_lowercase()) {
            return None;
        }
    }
    Some(drop_source_qualifiers(&rewrite_idents(
        expression, &mapping,
    )))
}

fn column_refs(expression: &str) -> Option<Vec<(String, String)>> {
    let chars: Vec<char> = expression.chars().collect();
    let length = chars.len();
    let mut refs = Vec::new();
    let mut index = 0;
    while index < length {
        let ch = chars[index];
        if ch == '\'' {
            index += 1;
            let mut closed = false;
            while index < length {
                if chars[index] == '\'' {
                    if index + 1 < length && chars[index + 1] == '\'' {
                        index += 2;
                        continue;
                    }
                    index += 1;
                    closed = true;
                    break;
                }
                index += 1;
            }
            if !closed {
                return None;
            }
            continue;
        }
        if ch == '"' || ch == '`' {
            let quote = ch;
            index += 1;
            let start = index;
            while index < length && chars[index] != quote {
                index += 1;
            }
            if index >= length {
                return None;
            }
            let ident: String = chars[start..index].iter().collect();
            index += 1;
            let mut look = index;
            while look < length && chars[look].is_whitespace() {
                look += 1;
            }
            if look < length && chars[look] == '(' {
                continue;
            }
            refs.push((String::new(), ident));
            continue;
        }
        if ch.is_ascii_alphabetic() || ch == '_' {
            let start = index;
            index += 1;
            while index < length && (chars[index].is_ascii_alphanumeric() || chars[index] == '_') {
                index += 1;
            }
            let ident: String = chars[start..index].iter().collect();
            let mut look = index;
            while look < length && chars[look].is_whitespace() {
                look += 1;
            }
            if look < length && chars[look] == '(' {
                continue;
            }
            if SQL_WORDS
                .iter()
                .any(|word| ident.eq_ignore_ascii_case(word))
            {
                continue;
            }
            let mut qualifier = String::new();
            if start > 0 {
                let mut prev = start - 1;
                while prev > 0 && chars[prev].is_whitespace() {
                    prev -= 1;
                }
                if chars[prev] == '.' {
                    if prev > 0 {
                        prev -= 1;
                        while prev > 0 && chars[prev].is_whitespace() {
                            prev -= 1;
                        }
                        let end = prev + 1;
                        while prev > 0
                            && (chars[prev].is_ascii_alphanumeric() || chars[prev] == '_')
                        {
                            prev -= 1;
                        }
                        let begin = if chars[prev].is_ascii_alphanumeric() || chars[prev] == '_' {
                            prev
                        } else {
                            prev + 1
                        };
                        qualifier = chars[begin..end].iter().collect();
                    }
                } else if chars[prev].is_whitespace() && start > 0 {
                    // already handled by skipping whitespace above when prev starts at start-1
                }
            }
            if look < length && chars[look] == '.' {
                continue;
            }
            refs.push((qualifier, ident));
            continue;
        }
        index += 1;
    }
    Some(refs)
}

fn rewrite_idents(expression: &str, mapping: &BTreeMap<String, String>) -> String {
    let chars: Vec<char> = expression.chars().collect();
    let length = chars.len();
    let mut out = String::new();
    let mut index = 0;
    while index < length {
        let ch = chars[index];
        if ch.is_ascii_alphabetic() || ch == '_' {
            let start = index;
            index += 1;
            while index < length && (chars[index].is_ascii_alphanumeric() || chars[index] == '_') {
                index += 1;
            }
            let ident: String = chars[start..index].iter().collect();
            let mut look = index;
            while look < length && chars[look].is_whitespace() {
                look += 1;
            }
            if look < length && chars[look] == '(' {
                out.push_str(&ident);
                continue;
            }
            let mut prev = start;
            if prev > 0 {
                prev -= 1;
                while prev > 0 && chars[prev].is_whitespace() {
                    prev -= 1;
                }
            }
            if start > 0 && chars[prev] == '.' {
                if let Some(mapped) = mapping.get(&ident.to_ascii_lowercase()) {
                    out.push_str(&ossie_ident(mapped));
                } else {
                    out.push_str(&ident);
                }
                continue;
            }
            if look < length && chars[look] == '.' {
                out.push_str(&ident);
                continue;
            }
            if let Some(mapped) = mapping.get(&ident.to_ascii_lowercase()) {
                out.push_str(&ossie_ident(mapped));
            } else {
                out.push_str(&ident);
            }
            continue;
        }
        out.push(ch);
        index += 1;
    }
    out
}

fn drop_source_qualifiers(expression: &str) -> String {
    let chars: Vec<char> = expression.chars().collect();
    let length = chars.len();
    let mut out = String::new();
    let mut index = 0;
    while index < length {
        let ch = chars[index];
        if ch == '\'' {
            let start = index;
            index += 1;
            while index < length {
                if chars[index] == '\'' {
                    if index + 1 < length && chars[index + 1] == '\'' {
                        index += 2;
                        continue;
                    }
                    index += 1;
                    break;
                }
                index += 1;
            }
            out.extend(chars[start..index].iter());
            continue;
        }
        if ch.is_ascii_alphabetic() || ch == '_' {
            let start = index;
            index += 1;
            while index < length && (chars[index].is_ascii_alphanumeric() || chars[index] == '_') {
                index += 1;
            }
            let ident: String = chars[start..index].iter().collect();
            let mut look = index;
            while look < length && chars[look].is_whitespace() {
                look += 1;
            }
            if ident.eq_ignore_ascii_case("source") && look < length && chars[look] == '.' {
                index = look + 1;
                while index < length && chars[index].is_whitespace() {
                    index += 1;
                }
                continue;
            }
            out.push_str(&ident);
            continue;
        }
        out.push(ch);
        index += 1;
    }
    out
}

fn qualify_undeclared_source_columns(expression: &str, fields: &BTreeSet<String>) -> String {
    let chars: Vec<char> = expression.chars().collect();
    let length = chars.len();
    let mut out = String::new();
    let mut index = 0;
    while index < length {
        let ch = chars[index];
        if ch == '\'' {
            let start = index;
            index += 1;
            while index < length {
                if chars[index] == '\'' {
                    if index + 1 < length && chars[index + 1] == '\'' {
                        index += 2;
                        continue;
                    }
                    index += 1;
                    break;
                }
                index += 1;
            }
            out.extend(chars[start..index].iter());
            continue;
        }
        if ch.is_ascii_alphabetic() || ch == '_' {
            let start = index;
            index += 1;
            while index < length && (chars[index].is_ascii_alphanumeric() || chars[index] == '_') {
                index += 1;
            }
            let ident: String = chars[start..index].iter().collect();
            let mut look = index;
            while look < length && chars[look].is_whitespace() {
                look += 1;
            }
            if look < length && chars[look] == '(' {
                out.push_str(&ident);
                continue;
            }
            if SQL_WORDS
                .iter()
                .any(|word| ident.eq_ignore_ascii_case(word))
            {
                out.push_str(&ident);
                continue;
            }
            let mut prev = start;
            if prev > 0 {
                prev -= 1;
                while prev > 0 && chars[prev].is_whitespace() {
                    prev -= 1;
                }
            }
            if start > 0 && chars[prev] == '.' {
                out.push_str(&ident);
                continue;
            }
            if look < length && chars[look] == '.' {
                out.push_str(&ident);
                continue;
            }
            if fields.iter().any(|name| name.eq_ignore_ascii_case(&ident)) {
                out.push_str(&ident);
            } else {
                out.push_str("source.");
                out.push_str(&ident);
            }
            continue;
        }
        out.push(ch);
        index += 1;
    }
    out
}

fn is_simple_ident(name: &str) -> bool {
    let mut chars = name.chars();
    match chars.next() {
        Some(first) if first.is_ascii_alphabetic() || first == '_' => {
            chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
        }
        _ => false,
    }
}

fn ossie_ident(name: &str) -> String {
    if is_simple_ident(name) {
        name.to_string()
    } else {
        format!("\"{}\"", name.replace('"', "\"\""))
    }
}

fn spark_ident(name: &str) -> String {
    if is_simple_ident(name) {
        name.to_string()
    } else {
        format!("`{}`", name.replace('`', "``"))
    }
}

fn metric_view_yaml(view: &Value) -> Value {
    match view.get("yaml") {
        Some(Value::String(text)) => serde_yaml_ng::from_str::<Value>(text).unwrap_or(Value::Null),
        Some(value) if value.is_object() => value.clone(),
        _ => {
            let definition = view
                .pointer("/table/view_definition")
                .and_then(Value::as_str)
                .unwrap_or("");
            if definition.trim().is_empty() {
                Value::Null
            } else {
                serde_yaml_ng::from_str::<Value>(definition).unwrap_or(Value::Null)
            }
        }
    }
}

fn metric_view_filter(view: &Value) -> String {
    metric_view_yaml(view)
        .get("filter")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("")
        .to_string()
}

fn dataset_metric_view_filter(bundle: &Value, dataset_name: &str) -> String {
    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if metric_view_kind(&view) == Some("model") {
            continue;
        }
        if metric_view_dataset_name(&view) != dataset_name {
            continue;
        }
        let predicate = metric_view_filter(&view);
        if !predicate.is_empty() {
            return predicate;
        }
        if let Some(definition) = view
            .pointer("/table/view_definition")
            .and_then(Value::as_str)
        {
            if let Ok(loaded) = serde_yaml_ng::from_str::<Value>(definition) {
                if let Some(filter) = loaded.get("filter").and_then(Value::as_str) {
                    let trimmed = filter.trim();
                    if !trimmed.is_empty() {
                        return trimmed.to_string();
                    }
                }
            }
        }
    }
    String::new()
}

fn source_with_filter(source: &str, predicate: &str) -> String {
    let text = source.trim();
    if looks_like_sql(text) {
        format!("SELECT * FROM ({text}) AS _mv WHERE {predicate}")
    } else {
        format!("SELECT * FROM {text} WHERE {predicate}")
    }
}

fn warn_model_metric_view_filters(bundle: &Value, warnings: &mut Warnings) {
    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if view
            .pointer("/table/properties/ossie.metric_view")
            .and_then(Value::as_str)
            != Some("model")
        {
            continue;
        }
        let mut predicate = metric_view_filter(&view);
        if predicate.is_empty() {
            if let Some(definition) = view
                .pointer("/table/view_definition")
                .and_then(Value::as_str)
            {
                if let Ok(loaded) = serde_yaml_ng::from_str::<Value>(definition) {
                    if let Some(filter) = loaded.get("filter").and_then(Value::as_str) {
                        predicate = filter.trim().to_string();
                    }
                }
            }
        }
        if !predicate.is_empty() {
            warnings.warn(
                "METRIC_VIEW_FILTER",
                &format!(
                    "model metric view filter \"{predicate}\" has no Ossie dataset source to wrap"
                ),
                &format!(
                    "metric_views[{}]",
                    view.get("name").and_then(Value::as_str).unwrap_or("")
                ),
            );
        }
    }
}

/// Field name and expression per metric-view dimension, keyed by column name.
///
/// Calculated fields keep their SQL in the dataset metric view; the table
/// column only carries the field name.
fn dataset_dimensions(bundle: &Value, dataset_name: &str) -> BTreeMap<String, (String, String)> {
    let mut dimensions = BTreeMap::new();
    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if metric_view_kind(&view) == Some("model") {
            continue;
        }
        if metric_view_dataset_name(&view) != dataset_name {
            continue;
        }
        let yaml_body = match view.get("yaml") {
            Some(Value::String(text)) => {
                serde_yaml_ng::from_str::<Value>(text).unwrap_or(Value::Null)
            }
            Some(value) => value.clone(),
            None => Value::Null,
        };
        for dimension in yaml_body
            .get("dimensions")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            let Some(name) = dimension.get("name").and_then(Value::as_str) else {
                continue;
            };
            let expr = dimension
                .get("expr")
                .and_then(Value::as_str)
                .filter(|expr| !expr.is_empty())
                .unwrap_or(name);
            let column = crate::names::uc_ident(name).unwrap_or_else(|_| name.to_string());
            dimensions.insert(column, (name.to_string(), expr.to_string()));
        }
    }
    dimensions
}

fn dataset_sources(bundle: &Value) -> Vec<Value> {
    let tables = dataset_tables(bundle);
    let mut seen: BTreeSet<String> = tables
        .iter()
        .map(dataset_name_of)
        .filter(|name| !name.is_empty())
        .map(str::to_string)
        .collect();
    let mut views = tables;

    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if metric_view_kind(&view) == Some("model") {
            continue;
        }
        let table = view.get("table").cloned().unwrap_or(Value::Null);
        let name = metric_view_dataset_name(&view);
        if !name.is_empty() && seen.insert(name) {
            views.push(table);
        }
    }
    views
}

fn metric_view_kind(view: &Value) -> Option<&str> {
    view.pointer("/table/properties/ossie.metric_view")
        .and_then(Value::as_str)
}

fn metric_view_dataset_name(view: &Value) -> String {
    view.pointer("/table/properties/ossie.dataset")
        .and_then(Value::as_str)
        .or_else(|| view.pointer("/table/name").and_then(Value::as_str))
        .or_else(|| view.get("name").and_then(Value::as_str))
        .unwrap_or("")
        .to_string()
}

fn relationships_from_catalog(catalog: &Value) -> Vec<Value> {
    json_list(catalog.pointer("/properties/ossie.relationships"))
}

fn json_list(raw: Option<&Value>) -> Vec<Value> {
    let Some(raw) = raw else {
        return Vec::new();
    };
    if let Some(items) = raw.as_array() {
        return items.clone();
    }
    let Some(text) = raw.as_str() else {
        return Vec::new();
    };
    serde_json::from_str::<Value>(text)
        .ok()
        .and_then(|value| value.as_array().cloned())
        .unwrap_or_default()
}

fn primary_key(raw: &Value) -> Vec<String> {
    if let Some(items) = raw.as_array() {
        return items
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect();
    }
    let text = raw.as_str().unwrap_or("");
    if text.starts_with('[') {
        if let Ok(Value::Array(items)) = serde_json::from_str::<Value>(text) {
            return items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect();
        }
    }
    text.split(',').map(str::to_string).collect()
}

fn dataset_metrics(bundle: &Value, dataset_name: &str) -> Vec<Value> {
    let mut metrics = Vec::new();
    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if metric_view_kind(&view) == Some("model") {
            continue;
        }
        if metric_view_dataset_name(&view) != dataset_name {
            continue;
        }
        let records = json_list(view.pointer("/table/properties/ossie.metrics"));
        if !records.is_empty() {
            for record in records {
                let mut metric = json!({"name": record["name"]});
                if let Some(expression) = record.get("expression") {
                    metric["expression"] = expression.clone();
                }
                if let Some(description) = record.get("description").and_then(Value::as_str) {
                    metric["description"] = json!(description);
                }
                metrics.push(metric);
            }
            return metrics;
        }
        let field_names: BTreeSet<String> = view_dimensions(&view)
            .into_iter()
            .map(|(name, _)| name)
            .collect();
        for measure in metric_view_yaml(&view)
            .get("measures")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            let expr = measure.get("expr").and_then(Value::as_str).unwrap_or("");
            let sql = qualify_undeclared_source_columns(expr, &field_names);
            let mut metric = json!({"name": measure["name"], "expression": {"sql": sql}});
            if let Some(comment) = measure.get("comment").and_then(Value::as_str) {
                metric["description"] = json!(comment);
            }
            metrics.push(metric);
        }
    }
    metrics
}

fn model_metrics(bundle: &Value) -> Vec<Value> {
    let mut metrics = Vec::new();
    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if view
            .pointer("/table/properties/ossie.metric_view")
            .and_then(Value::as_str)
            != Some("model")
        {
            continue;
        }
        let records = json_list(view.pointer("/table/properties/ossie.metrics"));
        if !records.is_empty() {
            for record in records {
                let mut metric = json!({"name": record["name"]});
                if let Some(expression) = record.get("expression") {
                    metric["expression"] = expression.clone();
                }
                if let Some(description) = record.get("description").and_then(Value::as_str) {
                    metric["description"] = json!(description);
                }
                metrics.push(metric);
            }
            return metrics;
        }
        for measure in metric_view_yaml(&view)
            .get("measures")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            let mut metric =
                json!({"name": measure["name"], "expression": {"sql": measure["expr"]}});
            if let Some(comment) = measure.get("comment").and_then(Value::as_str) {
                metric["description"] = json!(comment);
            }
            metrics.push(metric);
        }
    }
    metrics
}
fn column_to_ossie(type_name: &str) -> Option<&'static str> {
    match type_name {
        "STRING" => Some("String"),
        "LONG" | "INT" => Some("Integer"),
        "DECIMAL" => Some("Decimal"),
        "DOUBLE" | "FLOAT" => Some("Float"),
        "BOOLEAN" => Some("Boolean"),
        "DATE" => Some("Date"),
        "TIMESTAMP" => Some("DateTimeTz"),
        "TIMESTAMP_NTZ" => Some("DateTime"),
        _ => None,
    }
}
