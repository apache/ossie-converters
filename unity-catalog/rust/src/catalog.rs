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

use std::collections::{BTreeMap, BTreeSet, VecDeque};

use serde_json::{json, Map, Value};

use crate::error::{ConversionError, Warnings};
use crate::names::{
    column_type, is_three_part_name, qualified_table_name, qualify_source, source_text,
    spark_expression, synonyms_of, type_json, uc_ident,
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
    let mut dataset_sources = BTreeMap::new();
    let mut dataset_dependencies = BTreeMap::new();
    for dataset in model["datasets"].as_array().cloned().unwrap_or_default() {
        reject_column_collisions(&dataset)?;
        let (table, view, mapped, dependency) =
            dataset_objects(&dataset, &catalog_name, &schema_name, options, warnings)?;
        let dataset_name = dataset["name"].as_str().unwrap_or("").to_string();
        dataset_tables.insert(dataset_name.clone(), json!(mapped.clone()));
        dataset_sources.insert(dataset_name.clone(), mapped);
        dataset_dependencies.insert(dataset_name, dependency);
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
            let view = model_metric_view(
                model,
                metrics,
                &catalog_name,
                &schema_name,
                &dataset_sources,
                &dataset_dependencies,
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
    let mut catalog_properties = serde_json::Map::new();
    catalog_properties.insert("ossie.model".into(), model["name"].clone());
    catalog_properties.insert(
        "ossie.version".into(),
        json!(model.get("version").and_then(Value::as_str).unwrap_or("")),
    );
    if let Some(relationships) = model.get("relationships").and_then(Value::as_array) {
        if !relationships.is_empty() {
            catalog_properties.insert(
                "ossie.relationships".into(),
                json!(compact_sorted(&Value::Array(relationships.clone()))),
            );
        }
    }
    Ok(json!({
        "catalog": {
            "name": catalog_name,
            "comment": description,
            "properties": catalog_properties,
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
) -> Result<(Option<Value>, Option<Value>, String, String), ConversionError> {
    let dataset_name = dataset["name"].as_str().unwrap_or("");
    let source = source_text(&dataset["source"])?;
    let (src_catalog, src_schema, src_table, is_sql) =
        qualify_source(&source, catalog_name, schema_name)?;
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
    let mut properties = dataset_properties(dataset, &source);
    let mut table = json!({
        "name": table_name,
        "catalog_name": catalog_name,
        "schema_name": schema_name,
        "columns": columns,
        "comment": dataset.get("description").and_then(Value::as_str).unwrap_or(dataset_name),
        "properties": properties,
    });
    let mut mapped = source.clone();
    let stub_name = format!("{catalog_name}.{schema_name}.{table_name}");
    let emit_table = if is_sql {
        table["table_type"] = json!("VIEW");
        table["view_definition"] = json!(source.clone());
        mapped = stub_name.clone();
        warnings.warn(
            "VIEW_SOURCE",
            "dataset source is a SQL query; emitted as a VIEW payload",
            &format!("datasets[{dataset_name}]"),
        );
        true
    } else if options.include_dataset_tables {
        table["table_type"] = json!("EXTERNAL");
        table["data_source_format"] = json!("PARQUET");
        mapped = stub_name.clone();
        let Some(location) = options
            .storage_location
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty())
        else {
            return Err(ConversionError(format!(
                "dataset {dataset_name:?}: Unity Catalog OSS EXTERNAL tables require --storage-location"
            )));
        };
        table["storage_location"] =
            json!(format!("{}/{}", location.trim_end_matches('/'), table_name));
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
    // When this converter emits the dataset table (SQL VIEW or EXTERNAL stub),
    // metric views must read and depend on that table. Qualifying the original
    // Ossie source would point at a different schema than the stub.
    let dependency = if is_sql || options.include_dataset_tables {
        stub_name
    } else {
        qualified_table_name(&source, catalog_name, schema_name)?
    };
    if !is_three_part_name(&dependency) {
        return Err(ConversionError(format!(
            "dataset {dataset_name:?} source {source:?} cannot be resolved to a catalog.schema.table dependency"
        )));
    }
    let view_source = if options.include_dataset_tables && !is_sql {
        mapped.clone()
    } else {
        source.clone()
    };
    let view = if fields || metrics {
        Some(dataset_metric_view(
            dataset,
            &table_name,
            catalog_name,
            schema_name,
            &view_source,
            &dependency,
            warnings,
        )?)
    } else {
        None
    };
    Ok((emit_table.then_some(table), view, mapped, dependency))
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

fn dataset_properties(dataset: &Value, source: &str) -> Map<String, Value> {
    let mut properties = Map::new();
    properties.insert(
        "ossie.dataset".into(),
        json!(dataset["name"].as_str().unwrap_or("")),
    );
    properties.insert("ossie.source".into(), json!(source));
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
    view_source: &str,
    dependency: &str,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let dataset_name = dataset["name"].as_str().unwrap_or("");
    let source = source_text(&dataset["source"])?;
    let mut dimensions = Vec::new();
    let mut comments = BTreeMap::new();
    let mut datatypes = BTreeMap::new();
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
            comments.insert(name.clone(), description.to_string());
        }
        datatypes.insert(
            name,
            field
                .get("datatype")
                .and_then(Value::as_str)
                .map(str::to_string),
        );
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
            comments.insert(name.clone(), description.to_string());
        }
        datatypes.insert(
            name,
            metric
                .get("datatype")
                .and_then(Value::as_str)
                .map(str::to_string),
        );
    }
    let yaml_body = json!({
        "version": "0.1",
        "source": view_source,
        "dimensions": dimensions,
        "measures": measures,
    });
    let mut properties = dataset_properties(dataset, &source);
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
        &datatypes,
        &[dependency.to_string()],
        warnings,
    )
}

fn model_metric_view(
    model: &Value,
    metrics: &[Value],
    catalog_name: &str,
    schema_name: &str,
    dataset_sources: &BTreeMap<String, String>,
    dataset_dependencies: &BTreeMap<String, String>,
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    let datasets = model
        .get("datasets")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut referenced = Vec::new();
    let mut measures = Vec::new();
    let mut comments = BTreeMap::new();
    let mut datatypes = BTreeMap::new();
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
            comments.insert(name.clone(), description.to_string());
        }
        datatypes.insert(
            name,
            metric
                .get("datatype")
                .and_then(Value::as_str)
                .map(str::to_string),
        );
        for dataset_name in dataset_sources.keys() {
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
    let source_dataset = referenced.first().cloned().unwrap_or_default();
    let source = dataset_sources
        .get(&source_dataset)
        .cloned()
        .unwrap_or_default();
    let relationships = parse_relationships(model)?;
    let joins = model_metric_joins(
        &source_dataset,
        &referenced,
        &relationships,
        dataset_sources,
    )?;
    let mut needed = referenced.clone();
    collect_join_datasets(&joins, &mut needed);
    let mut deps = Vec::new();
    for name in &needed {
        let Some(dependency) = dataset_dependencies.get(name) else {
            return Err(ConversionError(format!(
                "model metric view cannot resolve dataset {name:?} to a catalog.schema.table dependency"
            )));
        };
        if !is_three_part_name(dependency) {
            return Err(ConversionError(format!(
                "model metric view dependency {dependency:?} must be a three-part catalog.schema.table name"
            )));
        }
        if !deps.contains(dependency) {
            deps.push(dependency.clone());
        }
    }
    if deps.is_empty() {
        return Err(ConversionError(
            "model metric view needs at least one catalog.schema.table dependency".into(),
        ));
    }
    if !source_dataset.is_empty() {
        for measure in &mut measures {
            if let Some(expr) = measure.get("expr").and_then(Value::as_str) {
                measure["expr"] = json!(rewrite_source_alias(expr, &source_dataset));
            }
        }
    }
    let model_name = model["name"].as_str().unwrap_or("model");
    let mut yaml_body = json!({
        "version": if joins.is_empty() { "0.1" } else { "1.1" },
        "source": source,
        "dimensions": [],
        "measures": measures,
    });
    if !joins.is_empty() {
        yaml_body["joins"] = json!(joins);
    }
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
        &datatypes,
        &deps,
        warnings,
    )
}

#[derive(Clone)]
struct Relationship {
    from: String,
    to: String,
    from_columns: Vec<String>,
    to_columns: Vec<String>,
    cardinality: String,
}

fn parse_relationships(model: &Value) -> Result<Vec<Relationship>, ConversionError> {
    let mut relationships = Vec::new();
    for item in model
        .get("relationships")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let from = item
            .get("from")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let to = item
            .get("to")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if from.is_empty() || to.is_empty() {
            return Err(ConversionError(
                "relationship needs non-empty from and to dataset names".into(),
            ));
        }
        let from_columns = string_list(item.get("from_columns"));
        let to_columns = string_list(item.get("to_columns"));
        if from_columns.is_empty() || from_columns.len() != to_columns.len() {
            return Err(ConversionError(format!(
                "relationship {} needs aligned from_columns and to_columns",
                item.get("name").and_then(Value::as_str).unwrap_or("")
            )));
        }
        relationships.push(Relationship {
            from,
            to,
            from_columns,
            to_columns,
            cardinality: item
                .get("cardinality")
                .and_then(Value::as_str)
                .unwrap_or("ManyToOne")
                .to_string(),
        });
    }
    Ok(relationships)
}

fn string_list(value: Option<&Value>) -> Vec<String> {
    value
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(|item| item.as_str().map(str::to_string))
        .filter(|item| !item.is_empty())
        .collect()
}

fn model_metric_joins(
    source_dataset: &str,
    referenced: &[String],
    relationships: &[Relationship],
    dataset_sources: &BTreeMap<String, String>,
) -> Result<Vec<Value>, ConversionError> {
    if source_dataset.is_empty() {
        return Ok(Vec::new());
    }
    let needed: BTreeSet<String> = referenced.iter().cloned().collect();
    if needed.iter().all(|name| name == source_dataset) {
        return Ok(Vec::new());
    }
    let parents = join_parents(source_dataset, relationships);
    for name in &needed {
        if name != source_dataset && !parents.contains_key(name) {
            return Err(ConversionError(format!(
                "model metric view cannot join dataset {name:?} from source {source_dataset:?}"
            )));
        }
    }
    let mut children: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for name in &needed {
        if name == source_dataset {
            continue;
        }
        let mut current = name.clone();
        while current != source_dataset {
            let Some((parent, _)) = parents.get(&current) else {
                return Err(ConversionError(format!(
                    "model metric view cannot join dataset {name:?} from source {source_dataset:?}"
                )));
            };
            let siblings = children.entry(parent.clone()).or_default();
            if !siblings.contains(&current) {
                siblings.push(current.clone());
            }
            current = parent.clone();
        }
    }
    build_join_nodes(
        source_dataset,
        source_dataset,
        &children,
        &parents,
        dataset_sources,
    )
}

fn join_parents(
    source_dataset: &str,
    relationships: &[Relationship],
) -> BTreeMap<String, (String, Relationship)> {
    let mut adjacency: BTreeMap<String, Vec<(String, Relationship)>> = BTreeMap::new();
    for relationship in relationships {
        adjacency
            .entry(relationship.from.clone())
            .or_default()
            .push((relationship.to.clone(), relationship.clone()));
        adjacency
            .entry(relationship.to.clone())
            .or_default()
            .push((relationship.from.clone(), relationship.clone()));
    }
    let mut parents = BTreeMap::new();
    let mut queue = VecDeque::new();
    let mut seen = BTreeSet::new();
    seen.insert(source_dataset.to_string());
    queue.push_back(source_dataset.to_string());
    while let Some(current) = queue.pop_front() {
        for (neighbor, relationship) in adjacency.get(&current).cloned().unwrap_or_default() {
            if !seen.insert(neighbor.clone()) {
                continue;
            }
            parents.insert(neighbor.clone(), (current.clone(), relationship));
            queue.push_back(neighbor);
        }
    }
    parents
}

fn build_join_nodes(
    parent_dataset: &str,
    source_dataset: &str,
    children: &BTreeMap<String, Vec<String>>,
    parents: &BTreeMap<String, (String, Relationship)>,
    dataset_sources: &BTreeMap<String, String>,
) -> Result<Vec<Value>, ConversionError> {
    let mut joins = Vec::new();
    for child in children.get(parent_dataset).cloned().unwrap_or_default() {
        let Some((_, relationship)) = parents.get(&child) else {
            return Err(ConversionError(format!(
                "model metric view is missing a relationship for join {child:?}"
            )));
        };
        let Some(join_source) = dataset_sources.get(&child) else {
            return Err(ConversionError(format!(
                "model metric view cannot resolve join source for dataset {child:?}"
            )));
        };
        let parent_alias = if parent_dataset == source_dataset {
            "source"
        } else {
            parent_dataset
        };
        let mut join = json!({
            "name": child,
            "source": join_source,
            "on": join_predicate(parent_dataset, parent_alias, &child, relationship),
        });
        if join_cardinality(parent_dataset, &child, relationship) == "one_to_many" {
            join["cardinality"] = json!("one_to_many");
        }
        let nested = build_join_nodes(&child, source_dataset, children, parents, dataset_sources)?;
        if !nested.is_empty() {
            join["joins"] = json!(nested);
        }
        joins.push(join);
    }
    Ok(joins)
}

fn join_predicate(
    parent_dataset: &str,
    parent_alias: &str,
    child_dataset: &str,
    relationship: &Relationship,
) -> String {
    let (parent_columns, child_columns) =
        if relationship.from == parent_dataset && relationship.to == child_dataset {
            (&relationship.from_columns, &relationship.to_columns)
        } else {
            (&relationship.to_columns, &relationship.from_columns)
        };
    parent_columns
        .iter()
        .zip(child_columns.iter())
        .map(|(parent_column, child_column)| {
            format!("{parent_alias}.{parent_column} = {child_dataset}.{child_column}")
        })
        .collect::<Vec<_>>()
        .join(" AND ")
}

fn join_cardinality(
    parent_dataset: &str,
    child_dataset: &str,
    relationship: &Relationship,
) -> &'static str {
    let from_parent = relationship.from == parent_dataset && relationship.to == child_dataset;
    match relationship.cardinality.as_str() {
        "OneToMany" => {
            if from_parent {
                "one_to_many"
            } else {
                "many_to_one"
            }
        }
        "OneToOne" => "many_to_one",
        "ManyToMany" => "one_to_many",
        _ => {
            // Default Ossie ManyToOne: from many, to one.
            if from_parent {
                "many_to_one"
            } else {
                "one_to_many"
            }
        }
    }
}

fn collect_join_datasets(joins: &[Value], needed: &mut Vec<String>) {
    for join in joins {
        if let Some(name) = join.get("name").and_then(Value::as_str) {
            if !needed.iter().any(|item| item == name) {
                needed.push(name.to_string());
            }
        }
        if let Some(nested) = join.get("joins").and_then(Value::as_array) {
            collect_join_datasets(nested, needed);
        }
    }
}

fn rewrite_source_alias(expr: &str, source_dataset: &str) -> String {
    expr.replace(&format!("{source_dataset}."), "source.")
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
    datatypes: &BTreeMap<String, Option<String>>,
    dependencies: &[String],
    warnings: &mut Warnings,
) -> Result<Value, ConversionError> {
    if dependencies.is_empty() {
        return Err(ConversionError(format!(
            "metric view {view_name:?} needs at least one catalog.schema.table dependency"
        )));
    }
    for dependency in dependencies {
        if !is_three_part_name(dependency) {
            return Err(ConversionError(format!(
                "metric view {view_name:?} dependency {dependency:?} must be a three-part catalog.schema.table name"
            )));
        }
    }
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
        let datatype = datatypes.get(name).and_then(|value| value.as_deref());
        let (type_name, type_text, precision, scale) = column_type(datatype);
        if datatype.is_none() {
            warnings.warn(
                "UNKNOWN_TYPE",
                "metric view member has no datatype; column emitted as STRING",
                &format!("metric_views[{view_name}].columns[{name}]"),
            );
        } else if datatype == Some("Time") {
            warnings.warn(
                "TIME_AS_STRING",
                "Ossie Time has no Unity Catalog column type; emitted as STRING",
                &format!("metric_views[{view_name}].columns[{name}]"),
            );
        }
        let mut column = json!({
            "name": column_name,
            "type_name": type_name,
            "type_text": type_text,
            "type_json": type_json(&column_name, type_name, type_text),
            "position": index,
            "nullable": true,
            "comment": comments.get(name).map(String::as_str).unwrap_or(name),
        });
        if let (Some(precision), Some(scale)) = (precision, scale) {
            column["type_precision"] = json!(precision);
            column["type_scale"] = json!(scale);
        }
        columns.push(column);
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
