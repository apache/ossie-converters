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

use serde_json::{json, Value};

use crate::error::{ConversionError, Warnings};
use crate::names::looks_like_sql;

pub fn bundle_to_ossie(bundle: &Value, warnings: &mut Warnings) -> Result<Value, ConversionError> {
    Ok(semantic_from_bundle(bundle, warnings))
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

fn semantic_from_bundle(bundle: &Value, warnings: &mut Warnings) -> Value {
    let catalog = bundle.get("catalog").cloned().unwrap_or(json!({}));
    let model_name = catalog
        .pointer("/properties/ossie.model")
        .and_then(Value::as_str)
        .unwrap_or("unity_catalog_model");
    let mut datasets = Vec::new();
    for table in dataset_sources(bundle) {
        let dataset_name = table
            .pointer("/properties/ossie.dataset")
            .and_then(Value::as_str)
            .unwrap_or("");
        let records = json_list(table.pointer("/properties/ossie.fields"));
        let mut fields = Vec::new();
        if !records.is_empty() {
            for record in records {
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
                fields.push(field);
            }
        } else {
            let dimensions = dataset_dimensions(bundle, dataset_name);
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
        let metrics = dataset_metrics(bundle, dataset_name);
        if !metrics.is_empty() {
            dataset["metrics"] = json!(metrics);
        }
        datasets.push(dataset);
    }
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
    warn_model_metric_view_filters(bundle, warnings);
    let model_metrics = model_metrics(bundle);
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
        if view
            .pointer("/table/properties/ossie.dataset")
            .and_then(Value::as_str)
            != Some(dataset_name)
            || view
                .pointer("/table/properties/ossie.metric_view")
                .and_then(Value::as_str)
                != Some("dataset")
        {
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
        let properties = view
            .pointer("/table/properties")
            .cloned()
            .unwrap_or(Value::Null);
        if properties.get("ossie.dataset").and_then(Value::as_str) != Some(dataset_name)
            || properties.get("ossie.metric_view").and_then(Value::as_str) != Some("dataset")
        {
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
        .filter_map(|table| {
            table
                .pointer("/properties/ossie.dataset")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .collect();
    let mut views = tables;

    for view in bundle
        .get("metric_views")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let table = view.get("table").cloned().unwrap_or(Value::Null);
        let name = table
            .pointer("/properties/ossie.dataset")
            .and_then(Value::as_str)
            .unwrap_or("");
        if table
            .pointer("/properties/ossie.metric_view")
            .and_then(Value::as_str)
            == Some("dataset")
            && !name.is_empty()
            && seen.insert(name.to_string())
        {
            views.push(table);
        }
    }
    views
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
        if view
            .pointer("/table/properties/ossie.dataset")
            .and_then(Value::as_str)
            != Some(dataset_name)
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
        for measure in view
            .pointer("/yaml/measures")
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
        for measure in view
            .pointer("/yaml/measures")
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
