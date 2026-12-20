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

use serde_json::{json, Map, Value};

use crate::error::{ConversionError, Warnings};
use crate::names::{
    column_type, qualify_source, spark_expression, synonyms_of, type_json, uc_ident,
};
use crate::options::ConvertOptions;
use crate::yaml_emit::dump_yaml;

pub fn build_catalog(
    model: &Value,
    options: &ConvertOptions,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let catalog_name = uc_ident(&options.catalog)?;
    let schema_name = uc_ident(
        options
            .schema
            .as_deref()
            .unwrap_or_else(|| model["name"].as_str().unwrap_or("model")),
    )?;
    let mut tables = Vec::new();
    let mut metric_views = Vec::new();
    let mut dataset_tables = Map::new();
    for dataset in model["datasets"].as_array().cloned().unwrap_or_default() {
        reject_column_collisions(&dataset)?;
        let (table, view, mapped) =
            dataset_objects(&dataset, &catalog_name, &schema_name, options, warnings)?;
        let dataset_name = dataset["name"].as_str().unwrap_or("").to_string();
        dataset_tables.insert(dataset_name, json!(mapped));
        if let Some(table) = table {
            tables.push(table);
        }
        if let Some(view) = view {
            tables.push(view["table"].clone());
            metric_views.push(view);
        }
    }
    if let Some(metrics) = model.get("metrics").and_then(Value::as_array) {
        if !metrics.is_empty() {
            let view = model_metric_view(model, metrics, &catalog_name, &schema_name, warnings)?;
            tables.push(view["table"].clone());
            metric_views.push(view);
        }
    }
    let description = model
        .get("description")
        .and_then(Value::as_str)
        .map(str::to_string)
        .unwrap_or_else(|| format!("Ossie model {}", model["name"].as_str().unwrap_or("")));
    Ok(json!({
        "catalog": {
            "name": catalog_name,
            "comment": description,
            "properties": {
                "ossie.model": model["name"],
                "ossie.version": model.get("version").and_then(Value::as_str).unwrap_or(""),
            }
        },
        "schema": {
            "name": schema_name,
            "catalog_name": catalog_name,
            "comment": description,
            "properties": {"ossie.model": model["name"]},
        },
        "tables": tables,
        "metric_views": metric_views,
        "dataset_tables": dataset_tables,
    }))
}

fn dataset_objects(
    dataset: &Value,
    catalog_name: &str,
    schema_name: &str,
    options: &ConvertOptions,
    warnings: &mut Warnings,
) -> Result<(Option<Value>, Option<Value>, String), ConversionError> {
    let dataset_name = dataset["name"].as_str().unwrap_or("");
    let source = dataset["source"].as_str().unwrap_or("");
    let (src_catalog, src_schema, src_table, is_sql) =
        qualify_source(source, catalog_name, schema_name)?;
    let table_name = uc_ident(dataset_name)?;
    let mut columns = Vec::new();
    for (index, field) in dataset
        .get("fields")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
        .iter()
        .enumerate()
    {
        columns.push(column(field, index, dataset_name, warnings)?);
    }
    let mut properties = dataset_properties(dataset);
    let mut table = json!({
        "name": table_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "columns": columns,
        "comment": dataset.get("description").and_then(Value::as_str).unwrap_or(dataset_name),
        "properties": properties,
    });
    let mut mapped = source.to_string();
    let emit_table = if is_sql {
        table["table_type"] = json!("VIEW");
        table["view_definition"] = json!(source);
        mapped = format!("{catalog_name}.{schema_name}.{table_name}");
        warnings.warn(
            "VIEW_SOURCE",
            "dataset source is a SQL query; emitted as a VIEW payload",
            &format!("datasets[{dataset_name}]"),
        );
        true
    } else if options.include_dataset_tables {
        table["table_type"] = json!("EXTERNAL");
        table["data_source_format"] = json!("PARQUET");
        mapped = format!("{catalog_name}.{schema_name}.{table_name}");
        if let Some(location) = &options.storage_location {
            table["storage_location"] =
                json!(format!("{}/{}", location.trim_end_matches('/'), table_name));
        } else {
            warnings.warn(
                "STORAGE_LOCATION",
                "EXTERNAL table payload has no storage_location; set one before creating the table",
                &format!("datasets[{dataset_name}]"),
            );
        }
        if (
            src_catalog.as_str(),
            src_schema.as_str(),
            src_table.as_str(),
        ) != (catalog_name, schema_name, table_name.as_str())
        {
            properties.insert(
                "ossie.source_table".into(),
                json!(format!("{src_catalog}.{src_schema}.{src_table}")),
            );
            table["properties"] = Value::Object(properties);
        }
        true
    } else {
        false
    };
    let fields = dataset
        .get("fields")
        .and_then(Value::as_array)
        .map(|v| !v.is_empty())
        .unwrap_or(false);
    let metrics = dataset
        .get("metrics")
        .and_then(Value::as_array)
        .map(|v| !v.is_empty())
        .unwrap_or(false);
    let view = if fields || metrics {
        Some(dataset_metric_view(
            dataset,
            &table_name,
            catalog_name,
            schema_name,
            warnings,
        )?)
    } else {
        None
    };
    Ok((emit_table.then_some(table), view, mapped))
}

fn reject_column_collisions(dataset: &Value) -> Result<(), ConversionError> {
    let dataset_name = dataset["name"].as_str().unwrap_or("");
    let mut seen = BTreeMap::new();
    for field in dataset
        .get("fields")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let original = field["name"].as_str().unwrap_or("").to_string();
        let column = uc_ident(&original)?;
        if let Some(previous) = seen.get(&column) {
            if previous != &original {
                return Err(ConversionError(format!(
                    "dataset {dataset_name:?} fields {previous:?} and {original:?} normalize to the same Unity Catalog column {column:?}"
                )));
            }
        }
        seen.insert(column, original);
    }
    Ok(())
}

fn dataset_properties(dataset: &Value) -> Map<String, Value> {
    let mut properties = Map::new();
    properties.insert(
        "ossie.dataset".into(),
        json!(dataset["name"].as_str().unwrap_or("")),
    );
    properties.insert(
        "ossie.source".into(),
        json!(dataset["source"].as_str().unwrap_or("")),
    );
    properties.insert(
        "ossie.fields".into(),
        json!(compact_sorted(&Value::Array(field_records(dataset)))),
    );
    if let Some(description) = dataset.get("description").and_then(Value::as_str) {
        properties.insert("ossie.description".into(), json!(description));
    }
    if let Some(keys) = dataset.get("primary_key").and_then(Value::as_array) {
        properties.insert(
            "ossie.primary_key".into(),
            json!(serde_json::to_string(keys).unwrap_or_else(|_| "[]".into())),
        );
    }
    let synonyms = synonyms_of(dataset);
    if !synonyms.is_empty() {
        properties.insert("ossie.synonyms".into(), json!(synonyms.join(",")));
    }
    properties
}

fn field_records(dataset: &Value) -> Vec<Value> {
    let mut records = Vec::new();
    for field in dataset
        .get("fields")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let mut record = Map::new();
        record.insert("name".into(), json!(field["name"].as_str().unwrap_or("")));
        if let Some(datatype) = field.get("datatype") {
            if !datatype.is_null() {
                record.insert("datatype".into(), datatype.clone());
            }
        }
        if let Some(description) = field.get("description").and_then(Value::as_str) {
            record.insert("description".into(), json!(description));
        }
        if let Some(expression) = field.get("expression") {
            if expression.is_object() {
                record.insert("expression".into(), expression.clone());
            }
        }
        if let Some(display_name) = field.get("display_name") {
            if !display_name.is_null() {
                record.insert("display_name".into(), display_name.clone());
            }
        }
        if let Some(extended_metadata) = field.get("extended_metadata") {
            if extended_metadata.is_object() {
                record.insert("extended_metadata".into(), extended_metadata.clone());
            }
        }
        records.push(Value::Object(record));
    }
    records
}

fn metric_records(metrics: &[Value]) -> Vec<Value> {
    let mut records = Vec::new();
    for metric in metrics {
        let mut record = Map::new();
        record.insert("name".into(), json!(metric["name"].as_str().unwrap_or("")));
        if let Some(description) = metric.get("description").and_then(Value::as_str) {
            record.insert("description".into(), json!(description));
        }
        if let Some(expression) = metric.get("expression") {
            if expression.is_object() {
                record.insert("expression".into(), expression.clone());
            }
        }
        records.push(Value::Object(record));
    }
    records
}

fn compact_sorted(value: &Value) -> String {
    serde_json::to_string(&sort_value(value)).unwrap_or_else(|_| "null".into())
}

fn sort_value(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut out = Map::new();
            for key in keys {
                out.insert(key.clone(), sort_value(&map[key]));
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.iter().map(sort_value).collect()),
        other => other.clone(),
    }
}

fn column(
    field: &Value,
    index: usize,
    dataset_name: &str,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let field_name = field["name"].as_str().unwrap_or("");
    let name = uc_ident(field_name)?;
    let datatype = field.get("datatype").and_then(Value::as_str);
    let (type_name, type_text, precision, scale) = column_type(datatype);
    if datatype.is_none() {
        warnings.warn(
            "UNKNOWN_TYPE",
            "field has no datatype; column emitted as STRING",
            &format!("datasets[{dataset_name}].fields[{field_name}]"),
        );
    } else if datatype == Some("Time") {
        warnings.warn(
            "TIME_AS_STRING",
            "Ossie Time has no Unity Catalog column type; emitted as STRING",
            &format!("datasets[{dataset_name}].fields[{field_name}]"),
        );
    }
    let mut comment = field
        .get("description")
        .and_then(Value::as_str)
        .unwrap_or(field_name)
        .to_string();
    if let Some((sql, _)) = spark_expression(field) {
        if sql != field_name && sql != name {
            comment = if comment.is_empty() {
                format!("Expression: {sql}")
            } else {
                format!("{comment} Expression: {sql}")
            };
        }
    }
    let mut column = json!({
        "name": name,
        "type_name": type_name,
        "type_text": type_text,
        "type_json": type_json(&name, type_name, type_text),
        "position": index,
        "nullable": true,
        "comment": comment,
    });
    if let (Some(precision), Some(scale)) = (precision, scale) {
        column["type_precision"] = json!(precision);
        column["type_scale"] = json!(scale);
    }
    Ok(column)
}

fn dataset_metric_view(
    dataset: &Value,
    table_name: &str,
    catalog_name: &str,
    schema_name: &str,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let dataset_name = dataset["name"].as_str().unwrap_or("");
    let source = dataset["source"].as_str().unwrap_or("");
    let mut dimensions = Vec::new();
    let mut comments = BTreeMap::new();
    for field in dataset
        .get("fields")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let Some((expr, _)) = spark_expression(&field) else {
            warnings.warn(
                "NONPORTABLE_EXPRESSION",
                "field has no SQL or Spark-runnable dialect; omitted from the metric view",
                &format!(
                    "datasets[{dataset_name}].fields[{}]",
                    field.get("name").and_then(Value::as_str).unwrap_or("")
                ),
            );
            continue;
        };
        let name = field["name"].as_str().unwrap_or("").to_string();
        dimensions.push(json!({"name": name, "expr": expr}));
        if let Some(description) = field.get("description").and_then(Value::as_str) {
            comments.insert(name, description.to_string());
        }
    }
    let mut measures = Vec::new();
    for metric in dataset
        .get("metrics")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let Some((expr, _)) = spark_expression(&metric) else {
            warnings.warn(
                "METRIC_EXPRESSION",
                "metric has no SQL or Spark-runnable dialect; omitted from the metric view",
                &format!(
                    "datasets[{dataset_name}].metrics[{}]",
                    metric.get("name").and_then(Value::as_str).unwrap_or("")
                ),
            );
            continue;
        };
        let name = metric["name"].as_str().unwrap_or("").to_string();
        measures.push(json!({"name": name, "expr": expr}));
        if let Some(description) = metric.get("description").and_then(Value::as_str) {
            comments.insert(name, description.to_string());
        }
    }
    let yaml_body = json!({
        "version": "0.1",
        "source": source,
        "dimensions": dimensions,
        "measures": measures,
    });
    let mut properties = dataset_properties(dataset);
    properties.insert("ossie.metric_view".into(), json!("dataset"));
    properties.insert(
        "ossie.metrics".into(),
        json!(compact_sorted(&Value::Array(metric_records(
            dataset
                .get("metrics")
                .and_then(Value::as_array)
                .map(Vec::as_slice)
                .unwrap_or(&[])
        )))),
    );
    metric_view_payload(
        &format!("{table_name}_metrics"),
        catalog_name,
        schema_name,
        &format!("Metric view for Ossie dataset {dataset_name}"),
        yaml_body,
        Value::Object(properties),
        &comments,
        &[source.to_string()],
    )
}

fn model_metric_view(
    model: &Value,
    metrics: &[Value],
    catalog_name: &str,
    schema_name: &str,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let datasets = model
        .get("datasets")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut sources = BTreeMap::new();
    for dataset in &datasets {
        sources.insert(
            dataset["name"].as_str().unwrap_or("").to_string(),
            dataset["source"].as_str().unwrap_or("").to_string(),
        );
    }
    let mut referenced = Vec::new();
    let mut measures = Vec::new();
    let mut comments = BTreeMap::new();
    for metric in metrics {
        let Some((expr, _)) = spark_expression(metric) else {
            warnings.warn(
                "METRIC_EXPRESSION",
                "metric has no SQL or Spark-runnable dialect; omitted from the metric view",
                &format!(
                    "metrics[{}]",
                    metric.get("name").and_then(Value::as_str).unwrap_or("")
                ),
            );
            continue;
        };
        let name = metric["name"].as_str().unwrap_or("").to_string();
        measures.push(json!({"name": name, "expr": expr}));
        if let Some(description) = metric.get("description").and_then(Value::as_str) {
            comments.insert(name, description.to_string());
        }
        for dataset_name in sources.keys() {
            if !referenced.contains(dataset_name) && expr.contains(&format!("{dataset_name}.")) {
                referenced.push(dataset_name.clone());
            }
        }
    }
    if referenced.is_empty() {
        if let Some(first) = datasets.first() {
            referenced.push(first["name"].as_str().unwrap_or("").to_string());
            warnings.warn(
                "MODEL_METRIC_SOURCE",
                "model metrics name no dataset; the view reads the first dataset source",
                "metrics",
            );
        }
    }
    let dependency_sources: Vec<String> = referenced
        .iter()
        .filter_map(|name| sources.get(name).cloned())
        .collect();
    let source = dependency_sources.first().cloned().unwrap_or_default();
    let model_name = model["name"].as_str().unwrap_or("model");
    let yaml_body = json!({
        "version": "0.1",
        "source": source,
        "dimensions": [],
        "measures": measures,
    });
    let deps = if dependency_sources.is_empty() {
        vec![source.clone()]
    } else {
        dependency_sources
    };
    metric_view_payload(
        &format!("{}_metrics", uc_ident(model_name)?),
        catalog_name,
        schema_name,
        &format!("Model-scoped metrics for Ossie model {model_name}"),
        yaml_body,
        json!({
            "ossie.metric_view": "model",
            "ossie.metrics": compact_sorted(&Value::Array(metric_records(metrics))),
        }),
        &comments,
        &deps,
    )
}

#[allow(clippy::too_many_arguments)]
fn metric_view_payload(
    view_name: &str,
    catalog_name: &str,
    schema_name: &str,
    comment: &str,
    yaml_body: Value,
    properties: Value,
    comments: &BTreeMap<String, String>,
    dependencies: &[String],
) -> Result<Value, ConversionError> {
    let definition = dump_yaml(&yaml_body);
    let mut columns = Vec::new();
    let dimensions = yaml_body["dimensions"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    let measures = yaml_body["measures"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    for (index, item) in dimensions.iter().chain(measures.iter()).enumerate() {
        let name = item["name"].as_str().unwrap_or("");
        let column_name = uc_ident(name)?;
        columns.push(json!({
            "name": column_name,
            "type_name": "STRING",
            "type_text": "string",
            "type_json": type_json(&column_name, "STRING", "string"),
            "position": index,
            "nullable": true,
            "comment": comments.get(name).map(String::as_str).unwrap_or(name),
        }));
    }
    let table = json!({
        "name": view_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "table_type": "METRIC_VIEW",
        "columns": columns,
        "comment": comment,
        "view_definition": definition,
        "view_dependencies": {
            "dependencies": dependencies.iter().map(|item| json!({"table": {"table_full_name": item}})).collect::<Vec<_>>(),
        },
        "properties": properties,
    });
    Ok(json!({
        "name": view_name,
        "full_name": format!("{catalog_name}.{schema_name}.{view_name}"),
        "yaml": yaml_body,
        "table": table,
    }))
}

pub fn domain_tags(catalog_payload: &Value, tag_key: &str, model_name: &str) -> Vec<Value> {
    let schema = &catalog_payload["schema"];
    let schema_full = format!(
        "{}.{}",
        schema["catalog_name"].as_str().unwrap_or(""),
        schema["name"].as_str().unwrap_or("")
    );
    let mut tags = vec![json!({
        "securable_type": "schema",
        "full_name": schema_full,
        "tag_key": tag_key,
        "tag_value": model_name,
    })];
    for table in catalog_payload["tables"]
        .as_array()
        .cloned()
        .unwrap_or_default()
    {
        tags.push(json!({
            "securable_type": "table",
            "full_name": format!(
                "{}.{}.{}",
                table["catalog_name"].as_str().unwrap_or(""),
                table["schema_name"].as_str().unwrap_or(""),
                table["name"].as_str().unwrap_or("")
            ),
            "tag_key": tag_key,
            "tag_value": model_name,
        }));
    }
    tags
}
