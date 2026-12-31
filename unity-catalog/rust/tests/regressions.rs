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

//! Regression tests for review findings on the Unity Catalog converter.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use ossie_unity_catalog::client::{deploy_bundle, pull_turtle, Transport, UnityCatalogClient};
use ossie_unity_catalog::convert::{
    convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie,
};
use ossie_unity_catalog::names::uc_ident;
use ossie_unity_catalog::options::ConvertOptions;
use ossie_unity_catalog::turtle::import_turtle;
use serde_json::{json, Value};

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs")
}

fn storage() -> ConvertOptions {
    ConvertOptions {
        storage_location: Some("file:///tmp/ossie".into()),
        ..ConvertOptions::default()
    }
}

fn temp(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("ossie-uc-regression-{name}"));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn write(dir: &Path, name: &str, text: &str) -> PathBuf {
    let path = dir.join(name);
    std::fs::write(&path, text).unwrap();
    path
}

const CALC_MODEL: &str = r#"
version: 0.3.0.dev0
name: calc
datasets:
  - name: orders
    source: sales.public.orders
    fields:
      - name: amount
        datatype: Decimal
        expression:
          sql: amount
      - name: gross
        datatype: Decimal
        expression:
          sql: amount * 1.2
      - name: "true"
        datatype: String
        expression:
          sql: flag
      - name: "null"
        datatype: String
        expression:
          sql: missing
"#;

#[test]
fn calculated_field_sql_survives_reverse() {
    let dir = temp("calc");
    let input = write(&dir, "calc.yaml", CALC_MODEL);
    let (bundle, _) = convert_ossie_to_unity_catalog(&input, &storage(), None, None, None).unwrap();
    let out = dir.join("bundle");
    ossie_unity_catalog::bundle::write_bundle(&bundle, &out).unwrap();
    let (restored, _) = convert_unity_catalog_to_ossie(&out).unwrap();
    let fields: BTreeMap<String, String> = restored["datasets"][0]["fields"]
        .as_array()
        .unwrap()
        .iter()
        .map(|field| {
            (
                field["name"].as_str().unwrap().to_string(),
                field["expression"]["sql"].as_str().unwrap().to_string(),
            )
        })
        .collect();
    assert_eq!(fields["gross"], "amount * 1.2");
    assert_eq!(fields["true"], "flag");
    assert_eq!(fields.len(), 4);
    let view = bundle["metric_views"]
        .as_array()
        .unwrap()
        .iter()
        .find(|view| view["name"] == "orders_metrics")
        .unwrap();
    let text = ossie_unity_catalog::yaml_emit::dump_yaml(&view["yaml"]);
    assert!(text.contains("version: \"0.1\""));
    assert!(text.contains("name: \"true\""));
    assert!(text.contains("name: \"null\""));
}

#[test]
fn yaml_strings_that_look_typed_are_quoted() {
    for value in [
        "0.1",
        "true",
        "null",
        "123",
        "yes",
        "2026-12-19",
        " x",
        "",
        "a: b",
    ] {
        let text = ossie_unity_catalog::yaml_emit::dump_yaml(&json!({"k": value}));
        let loaded: Value = serde_yaml_ng::from_str(&text).unwrap();
        assert_eq!(loaded["k"].as_str(), Some(value), "{value:?} -> {text:?}");
    }
}

#[test]
fn flights_mapping_grounds_properties_to_real_columns() {
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &fixtures().join("flights.mapping.yaml"),
        &storage(),
        Some(&fixtures().join("flights.semantic_model.yaml")),
        Some(&fixtures().join("flights.ontology.yaml")),
        None,
    )
    .unwrap();
    let mut columns: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    for table in bundle["tables"].as_array().unwrap() {
        if table["table_type"] == "METRIC_VIEW" {
            continue;
        }
        let full = format!(
            "{}.{}.{}",
            table["catalog_name"].as_str().unwrap(),
            table["schema_name"].as_str().unwrap(),
            table["name"].as_str().unwrap()
        );
        columns.insert(
            full,
            table["columns"]
                .as_array()
                .unwrap()
                .iter()
                .map(|column| column["name"].as_str().unwrap().to_string())
                .collect(),
        );
    }
    for view in bundle["metric_views"].as_array().unwrap() {
        let properties = &view["table"]["properties"];
        let Some(source) = properties["ossie.source"].as_str() else {
            continue;
        };
        let fields: Value =
            serde_json::from_str(properties["ossie.fields"].as_str().unwrap_or("[]")).unwrap();
        let mut names = BTreeSet::new();
        for field in fields.as_array().unwrap() {
            names.insert(
                ossie_unity_catalog::names::uc_ident(field["name"].as_str().unwrap()).unwrap(),
            );
            if let Some(sql) = field.pointer("/expression/sql").and_then(Value::as_str) {
                if sql
                    .chars()
                    .all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
                {
                    names.insert(sql.to_string());
                }
            }
        }
        columns.insert(source.to_string(), names);
    }
    let mut grounded: BTreeMap<String, BTreeSet<Option<String>>> = BTreeMap::new();
    for page in bundle["pages"].as_array().unwrap() {
        if page["page_type"] != "PROPERTY" {
            continue;
        }
        let column = page
            .get("column")
            .and_then(Value::as_str)
            .map(str::to_string);
        if let Some(column) = &column {
            let table = page["data_mapping"]["asset_id"].as_str().unwrap();
            assert!(columns[table].contains(column), "{}", page["display_name"]);
        }
        grounded
            .entry(page["display_name"].as_str().unwrap().to_string())
            .or_default()
            .insert(column);
    }
    assert_eq!(
        grounded["serial_number"],
        BTreeSet::from([Some("serial_nr".to_string())])
    );
    assert_eq!(
        grounded["tailnum"],
        BTreeSet::from([Some("tail_nr".to_string())])
    );
    assert_eq!(grounded["average_departure_delay"], BTreeSet::from([None]));
}

#[test]
fn repeated_constraints_get_distinct_ids() {
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &fixtures().join("flights.ontology.yaml"),
        &ConvertOptions::default(),
        None,
        None,
        None,
    )
    .unwrap();
    let defaults: Vec<&Value> = bundle["pages"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|page| page["page_type"] == "DEFAULT")
        .collect();
    let names: BTreeSet<&str> = defaults
        .iter()
        .map(|page| page["name"].as_str().unwrap())
        .collect();
    assert_eq!(names.len(), defaults.len());
    let displays: BTreeSet<&str> = defaults
        .iter()
        .map(|page| page["display_name"].as_str().unwrap())
        .collect();
    assert!(displays.contains("Flights constraint"));
    assert!(displays.contains("Flights constraint 2"));
    let external: BTreeSet<&str> = bundle["snippets"]
        .as_array()
        .unwrap()
        .iter()
        .map(|item| item["external_id"].as_str().unwrap())
        .collect();
    assert_eq!(external.len(), bundle["snippets"].as_array().unwrap().len());
}

#[test]
fn snippet_bodies_are_clipped_on_utf8_byte_boundary() {
    let dir = temp("snippet");
    let description = "\u{e9}".repeat(20000);
    let model = format!(
        "version: 0.3.0.dev0\nname: big\ndescription: \"{description}\"\ndatasets:\n  - name: orders\n    source: sales.public.orders\n    fields:\n      - name: id\n        expression:\n          sql: id\n"
    );
    let input = write(&dir, "big.yaml", &model);
    let (bundle, _) = convert_ossie_to_unity_catalog(&input, &storage(), None, None, None).unwrap();
    for item in bundle["snippets"].as_array().unwrap() {
        let body = item["snippet"]["body"].as_str().unwrap();
        assert!(body.len() <= 32768);
    }
    let model_snippet = bundle["snippets"]
        .as_array()
        .unwrap()
        .iter()
        .find(|item| item["external_id"] == "model:big")
        .unwrap();
    let body = model_snippet["snippet"]["body"].as_str().unwrap();
    assert_eq!(body.len(), 32768);
    assert!(body.ends_with('\u{e9}'));
}

#[test]
fn runs_of_invalid_identifier_characters_collapse() {
    assert_eq!(uc_ident("Sales  Model").unwrap(), "Sales_Model");
    assert_eq!(uc_ident("a__b").unwrap(), "a__b");
    assert_eq!(uc_ident("a - b").unwrap(), "a_b");
}

#[test]
fn long_unicode_synonym_is_clipped_by_characters() {
    let dir = temp("synonym");
    let synonym = format!("{}\u{e9}", "a".repeat(199));
    let model = format!(
        "version: 0.3.0.dev0\nname: syn\ndatasets:\n  - name: orders\n    source: sales.public.orders\n    ai_context:\n      synonyms: ['{synonym}']\n    fields:\n      - name: id\n        expression:\n          sql: id\n"
    );
    let input = write(&dir, "syn.yaml", &model);
    let (bundle, _) = convert_ossie_to_unity_catalog(&input, &storage(), None, None, None).unwrap();
    let orders = bundle["pages"]
        .as_array()
        .unwrap()
        .iter()
        .find(|page| page["display_name"] == "orders" && page["page_type"] == "CLASS")
        .unwrap();
    let synonyms = orders["synonyms"].as_array().unwrap();
    assert_eq!(synonyms[0].as_str().unwrap().chars().count(), 200);
}

#[test]
fn quoted_constraints_keep_their_text() {
    let dir = temp("quoted");
    let ontology = "version: 0.3.0.dev0\nname: Quoted\nconcepts:\n  - name: Route\n    type: EntityType\n    requires:\n      - 'say \"hi\" to \\\\ backslash'\n      - \"line one\\nline two\"\n      - Route.legs > 0\n";
    let input = write(&dir, "quoted.ontology.yaml", ontology);
    let (bundle, _) =
        convert_ossie_to_unity_catalog(&input, &ConvertOptions::default(), None, None, None)
            .unwrap();
    let mut bodies: Vec<String> = bundle["pages"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|page| page["page_type"] == "DEFAULT")
        .map(|page| page["body"].as_str().unwrap().to_string())
        .collect();
    bodies.sort();
    let mut expected = vec![
        "say \"hi\" to \\\\ backslash".to_string(),
        "line one\nline two".to_string(),
        "Route.legs > 0".to_string(),
    ];
    expected.sort();
    assert_eq!(bodies, expected);
}

#[test]
fn published_pages_and_escaped_text_survive_turtle_import() {
    let options = ConvertOptions {
        publish: true,
        ..storage()
    };
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &fixtures().join("retail_model.ossie.yaml"),
        &options,
        None,
        None,
        None,
    )
    .unwrap();
    let turtle = bundle["turtle"].as_str().unwrap().replacen(
        "skos:scopeNote \"",
        "skos:scopeNote \"back\\\\slash\\r\\nliteral \\\\n ",
        1,
    );
    let imported = import_turtle(&turtle).unwrap();
    let pages = imported["pages"].as_array().unwrap();
    assert!(!pages.is_empty());
    assert!(pages.iter().all(|page| page["state"] == "PUBLISHED"));
    assert!(pages.iter().any(|page| page["body"]
        .as_str()
        .is_some_and(|body| body.contains("back\\slash\r\nliteral \\n "))));
}

#[derive(Default)]
struct Options {
    max_merge_items: Option<u64>,
    outcomes: Vec<Vec<String>>,
    export_pages: Vec<String>,
}

struct Recorder {
    calls: Mutex<Vec<(String, String, String, Value)>>,
    pages: Mutex<u32>,
    merges: Mutex<usize>,
    options: Options,
}

impl Recorder {
    fn new(options: Options) -> Self {
        Self {
            calls: Mutex::new(Vec::new()),
            pages: Mutex::new(0),
            merges: Mutex::new(0),
            options,
        }
    }

    fn calls(&self) -> Vec<(String, String, String, Value)> {
        self.calls.lock().unwrap().clone()
    }
}

impl Transport for &Recorder {
    fn request(
        &self,
        method: &str,
        url: &str,
        _headers: &[(String, String)],
        body: Option<&[u8]>,
    ) -> Result<(u16, Vec<u8>), ossie_unity_catalog::error::ConversionError> {
        let without_base = url.split_once("/api/2.1/unity-catalog").unwrap().1;
        let (path, query) = without_base
            .split_once('?')
            .map(|(path, query)| (path.to_string(), query.to_string()))
            .unwrap_or((without_base.to_string(), String::new()));
        let payload: Value = body
            .map(|bytes| serde_json::from_slice(bytes).unwrap())
            .unwrap_or(Value::Null);
        self.calls.lock().unwrap().push((
            method.to_string(),
            path.clone(),
            query.clone(),
            payload.clone(),
        ));
        let respond = |value: Value| Ok((200, serde_json::to_vec(&value).unwrap()));
        if path.ends_with("/metastore_summary") {
            return respond(json!({"metastore_id": "meta-1"}));
        }
        if path.ends_with("/knowledge/export") {
            let token = query
                .split('&')
                .find_map(|pair| pair.strip_prefix("page_token="))
                .and_then(|value| value.parse::<usize>().ok())
                .unwrap_or(0);
            let page = self
                .options
                .export_pages
                .get(token)
                .cloned()
                .unwrap_or_default();
            return Ok((200, page.into_bytes()));
        }
        if path.ends_with("/knowledge/pages") && method == "POST" {
            let mut count = self.pages.lock().unwrap();
            *count += 1;
            let mut response = payload.clone();
            response["name"] = json!(format!("pages/server-{count}"));
            return respond(response);
        }
        if path.ends_with("/knowledge/sources") && method == "POST" {
            let mut response = json!({"name": "sources/src-1"});
            if let Some(limit) = self.options.max_merge_items {
                response["max_merge_items"] = json!(limit);
            }
            return respond(response);
        }
        if path.ends_with("/runs") && method == "POST" {
            return respond(json!({"run_id": "1"}));
        }
        if path.ends_with("/merge") {
            let mut merges = self.merges.lock().unwrap();
            *merges += 1;
            let results: Vec<Value> = payload["items"]
                .as_array()
                .unwrap()
                .iter()
                .enumerate()
                .map(|(index, _)| {
                    let outcome = self
                        .options
                        .outcomes
                        .get(*merges - 1)
                        .and_then(|batch| batch.get(index))
                        .cloned()
                        .unwrap_or_else(|| "CREATED".to_string());
                    json!({"outcome": outcome})
                })
                .collect();
            return respond(json!({"results": results}));
        }
        respond(json!({"run_id": "1", "state": "FINISHED"}))
    }
}

fn retail_bundle() -> Value {
    convert_ossie_to_unity_catalog(
        &fixtures().join("retail_model.ossie.yaml"),
        &storage(),
        None,
        None,
        None,
    )
    .unwrap()
    .0
}

#[test]
fn deploy_links_class_tables_before_creating_properties() {
    let bundle = retail_bundle();
    let recorder = Recorder::new(Options::default());
    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, &recorder);
    deploy_bundle(&client, &bundle, false).unwrap();
    let mut events = Vec::new();
    for (method, path, _, body) in recorder.calls() {
        if method == "POST" && path.ends_with("/knowledge/pages") {
            events.push(format!("page:{}", body["page_type"].as_str().unwrap()));
        } else if let Some((_, category)) = path.split_once("/asset-link-categories/") {
            events.push(format!("link:{}", category.split('/').next().unwrap()));
        }
    }
    let first_property = events
        .iter()
        .position(|event| event == "page:PROPERTY")
        .unwrap();
    let last_class = events
        .iter()
        .rposition(|event| event == "page:CLASS")
        .unwrap();
    let mappings: Vec<usize> = events
        .iter()
        .enumerate()
        .filter(|(_, event)| *event == "link:DATA_MAPPING")
        .map(|(index, _)| index)
        .collect();
    assert!(!mappings.is_empty());
    assert!(last_class < *mappings.iter().min().unwrap());
    assert!(mappings.iter().max().unwrap() < &first_property);
}

#[test]
fn deploy_batches_snippets_within_max_merge_items() {
    let bundle = retail_bundle();
    let recorder = Recorder::new(Options {
        max_merge_items: Some(4),
        ..Options::default()
    });
    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, &recorder);
    deploy_bundle(&client, &bundle, false).unwrap();
    let merges: Vec<usize> = recorder
        .calls()
        .iter()
        .filter(|(_, path, _, _)| path.ends_with("/merge"))
        .map(|(_, _, _, body)| body["items"].as_array().unwrap().len())
        .collect();
    let total = bundle["snippets"].as_array().unwrap().len();
    assert!(total > 4);
    assert_eq!(merges.iter().sum::<usize>(), total);
    assert!(merges.iter().all(|count| *count <= 4));
}

#[test]
fn deploy_fails_when_a_snippet_merge_item_fails() {
    let bundle = retail_bundle();
    let total = bundle["snippets"].as_array().unwrap().len();
    let mut outcomes = vec!["CREATED".to_string(); total - 1];
    outcomes.push("FAILED".to_string());
    let recorder = Recorder::new(Options {
        outcomes: vec![outcomes],
        ..Options::default()
    });
    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, &recorder);
    let error = deploy_bundle(&client, &bundle, false).unwrap_err();
    assert!(error.0.contains("FAILED"), "{}", error.0);
    assert!(!recorder.calls().last().unwrap().1.ends_with("/finish"));
}

#[test]
fn deploy_retries_not_attempted_snippet_items() {
    let bundle = retail_bundle();
    let total = bundle["snippets"].as_array().unwrap().len();
    let recorder = Recorder::new(Options {
        outcomes: vec![vec!["NOT_ATTEMPTED".to_string(); total]],
        ..Options::default()
    });
    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, &recorder);
    deploy_bundle(&client, &bundle, false).unwrap();
    let merges = recorder
        .calls()
        .iter()
        .filter(|(_, path, _, _)| path.ends_with("/merge"))
        .count();
    assert_eq!(merges, 2);
}

#[test]
fn pull_follows_export_page_tokens_without_merging_blank_nodes() {
    let recorder = Recorder::new(Options {
        export_pages: vec![
            "@prefix uc: <https://unitycatalog.io/ns/knowledge#> .\n[] a uc:ExportPage ; uc:nextPageToken \"1\" .\n_:link a uc:DataMapping .\n".into(),
            "@prefix uc: <https://unitycatalog.io/ns/knowledge#> .\n[] a uc:ExportPage .\n_:link a uc:RelatedAssets .\n".into(),
        ],
        ..Options::default()
    });
    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, &recorder);
    let turtle = pull_turtle(&client, Some("retail_model")).unwrap();
    let exports: Vec<String> = recorder
        .calls()
        .iter()
        .filter(|(_, path, _, _)| path.ends_with("/knowledge/export"))
        .map(|(_, _, query, _)| query.clone())
        .collect();
    assert_eq!(exports.len(), 2);
    assert!(exports[1].contains("page_token=1"));
    assert!(exports.iter().all(|query| query.contains("filter=")));
    let mapping = turtle.matches("knowledge#DataMapping").count();
    let related = turtle.matches("knowledge#RelatedAssets").count();
    assert_eq!((mapping, related), (1, 1));
    let labels: BTreeSet<&str> = turtle
        .split_whitespace()
        .filter(|token| token.starts_with("_:"))
        .collect();
    assert_eq!(labels.len(), 4, "{turtle}");
}
