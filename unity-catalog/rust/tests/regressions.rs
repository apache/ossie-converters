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

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use ossie_unity_catalog::convert::{
    convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie,
};
use ossie_unity_catalog::names::uc_ident;
use ossie_unity_catalog::options::ConvertOptions;
use serde_json::{json, Value};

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

fn storage() -> ConvertOptions {
    ConvertOptions {
        storage_location: Some("file:///tmp/ossie".into()),
        ..ConvertOptions::default()
    }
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
    let (bundle, _) = convert_ossie_to_unity_catalog(&input, &storage()).unwrap();
    let out = dir.join("bundle");
    ossie_unity_catalog::bundle::write_bundle(&bundle, &out).unwrap();
    let (restored, _) = convert_unity_catalog_to_ossie(&out, "unpacked").unwrap();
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
    let options = ConvertOptions {
        storage_location: Some("file:///tmp/ossie".into()),
        include_dataset_tables: true,
        ..ConvertOptions::default()
    };
    let (bundle, _) = convert_ossie_to_unity_catalog(&input, &options).unwrap();
    let orders = bundle["tables"]
        .as_array()
        .unwrap()
        .iter()
        .find(|table| table["name"] == "orders")
        .unwrap();
    let synonyms = orders["properties"]["ossie.synonyms"].as_str().unwrap();
    assert_eq!(synonyms.chars().count(), 200);
}
