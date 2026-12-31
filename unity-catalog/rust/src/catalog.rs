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

use serde_json::{json, Map, Value};

use crate::error::{ConversionError, Warnings};
use crate::names::{column_type, expression_sql, qualify_source, synonyms_of, uc_ident};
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
        let (table, view) =
            dataset_objects(&dataset, &catalog_name, &schema_name, options, warnings)?;
        let dataset_name = dataset["name"].as_str().unwrap_or("").to_string();
        let table_name = table["name"].as_str().unwrap_or("").to_string();
        dataset_tables.insert(
            dataset_name,
            json!(format!("{catalog_name}.{schema_name}.{table_name}")),
        );
        tables.push(table);
        if let Some(view) = view {
            tables.push(view["table"].clone());
            metric_views.push(view);
        }
    }
    if let Some(metrics) = model.get("metrics").and_then(Value::as_array) {
        if !metrics.is_empty() {
            let view = model_metric_view(
                model,
                metrics,
                &catalog_name,
                &schema_name,
                &dataset_tables,
                warnings,
            )?;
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
) -> Result<(Value, Option<Value>), ConversionError> {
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
    let mut properties = Map::new();
    properties.insert("ossie.dataset".into(), json!(dataset_name));
    properties.insert("ossie.source".into(), json!(source));
    if let Some(keys) = dataset.get("primary_key").and_then(Value::as_array) {
        let joined = keys
            .iter()
            .filter_map(Value::as_str)
            .collect::<Vec<_>>()
            .join(",");
        properties.insert("ossie.primary_key".into(), json!(joined));
    }
    let synonyms = synonyms_of(dataset);
    if !synonyms.is_empty() {
        properties.insert("ossie.synonyms".into(), json!(synonyms.join(",")));
    }
    let mut table = json!({
        "name": table_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "columns": columns,
        "comment": dataset.get("description").and_then(Value::as_str).unwrap_or(dataset_name),
        "properties": properties,
    });
    if is_sql {
        table["table_type"] = json!("VIEW");
        table["view_definition"] = json!(source);
        warnings.warn(
            "VIEW_SOURCE",
            "dataset source is a SQL query; emitted as a VIEW payload",
            &format!("datasets[{dataset_name}]"),
        );
    } else {
        table["table_type"] = json!("EXTERNAL");
        table["data_source_format"] = json!("PARQUET");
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
            table["properties"]["ossie.source_table"] =
                json!(format!("{src_catalog}.{src_schema}.{src_table}"));
        }
    }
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
            &table,
            catalog_name,
            schema_name,
            warnings,
        )?)
    } else {
        None
    };
    Ok((table, view))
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
    if let Some(sql) = expression_sql(field) {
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
        "type_json": format!("{{\"name\":\"{}\",\"type\":\"{type_text}\"}}", type_name.to_lowercase()),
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
    table: &Value,
    catalog_name: &str,
    schema_name: &str,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let dataset_name = dataset["name"].as_str().unwrap_or("");
    let table_name = table["name"].as_str().unwrap_or("");
    let source = format!("{catalog_name}.{schema_name}.{table_name}");
    let mut dimensions = Vec::new();
    for field in dataset
        .get("fields")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let mut item = json!({
            "name": field["name"],
            "expr": expression_sql(&field).unwrap_or_else(|| field["name"].as_str().unwrap_or("").to_string()),
        });
        if let Some(description) = field.get("description").and_then(Value::as_str) {
            item["comment"] = json!(description);
        }
        let synonyms = synonyms_of(&field);
        if !synonyms.is_empty() {
            item["synonyms"] = json!(synonyms);
        }
        dimensions.push(item);
    }
    let mut measures = Vec::new();
    for metric in dataset
        .get("metrics")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let Some(expr) = expression_sql(&metric) else {
            warnings.warn(
                "METRIC_EXPRESSION",
                "metric has no expression; omitted from the metric view",
                &format!(
                    "datasets[{dataset_name}].metrics[{}]",
                    metric.get("name").and_then(Value::as_str).unwrap_or("")
                ),
            );
            continue;
        };
        let mut item = json!({"name": metric["name"], "expr": expr});
        if let Some(description) = metric.get("description").and_then(Value::as_str) {
            item["comment"] = json!(description);
        }
        let synonyms = synonyms_of(&metric);
        if !synonyms.is_empty() {
            item["synonyms"] = json!(synonyms);
        }
        measures.push(item);
    }
    let yaml_body = json!({
        "version": "0.1",
        "source": source,
        "dimensions": dimensions,
        "measures": measures,
    });
    metric_view_payload(
        &format!("{table_name}_metrics"),
        catalog_name,
        schema_name,
        &format!("Metric view for Ossie dataset {dataset_name}"),
        yaml_body,
        json!({"ossie.dataset": dataset_name, "ossie.metric_view": "dataset"}),
    )
}

fn model_metric_view(
    model: &Value,
    metrics: &[Value],
    catalog_name: &str,
    schema_name: &str,
    dataset_tables: &Map<String, Value>,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let first_table = dataset_tables
        .values()
        .next()
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    warnings.warn(
        "MODEL_METRIC_SOURCE",
        "model-scoped metrics use a metric view sourced from the first dataset table; cross-dataset expressions stay as Ossie SQL in the measure comment",
        "metrics",
    );
    let mut measures = Vec::new();
    for metric in metrics {
        let name = metric["name"].as_str().unwrap_or("");
        let expr = expression_sql(metric).unwrap_or_else(|| name.to_string());
        let comment = metric
            .get("description")
            .and_then(Value::as_str)
            .map(str::to_string)
            .unwrap_or_else(|| format!("Ossie model metric {name}: {expr}"));
        let mut item = json!({"name": name, "expr": expr, "comment": comment});
        let synonyms = synonyms_of(metric);
        if !synonyms.is_empty() {
            item["synonyms"] = json!(synonyms);
        }
        measures.push(item);
    }
    let model_name = model["name"].as_str().unwrap_or("model");
    let yaml_body = json!({
        "version": "0.1",
        "source": first_table,
        "dimensions": [],
        "measures": measures,
    });
    metric_view_payload(
        &format!("{}_metrics", uc_ident(model_name)?),
        catalog_name,
        schema_name,
        &format!("Model-scoped metrics for Ossie model {model_name}"),
        yaml_body,
        json!({"ossie.metric_view": "model"}),
    )
}

fn metric_view_payload(
    view_name: &str,
    catalog_name: &str,
    schema_name: &str,
    comment: &str,
    yaml_body: Value,
    properties: Value,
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
        columns.push(json!({
            "name": uc_ident(name)?,
            "type_name": "STRING",
            "type_text": "string",
            "position": index,
            "nullable": true,
            "comment": item.get("comment").and_then(Value::as_str).unwrap_or(name),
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
