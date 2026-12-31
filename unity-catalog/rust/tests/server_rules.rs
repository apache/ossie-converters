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

use std::path::{Path, PathBuf};

use ossie_unity_catalog::convert::{
    convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie,
};
use ossie_unity_catalog::options::ConvertOptions;
use serde_json::{json, Value};

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs")
}

fn convert(path: &Path) -> Value {
    convert_ossie_to_unity_catalog(path, &ConvertOptions::default(), None, None, None)
        .unwrap()
        .0
}

#[test]
fn table_payloads_meet_the_server_create_rules() {
    let bundle = convert(&fixtures().join("retail_model.ossie.yaml"));
    for table in bundle["tables"].as_array().unwrap() {
        for column in table["columns"].as_array().unwrap() {
            let field: Value = serde_json::from_str(column["type_json"].as_str().unwrap()).unwrap();
            assert_eq!(field["name"], column["name"]);
            assert_eq!(field["nullable"], column["nullable"]);
            assert_eq!(field["metadata"], json!({}));
        }
        if table["table_type"] == "METRIC_VIEW" {
            assert!(!table["view_dependencies"]["dependencies"]
                .as_array()
                .unwrap()
                .is_empty());
        }
    }
}

#[test]
fn metric_view_reads_the_dataset_source() {
    let dir = std::env::temp_dir().join("ossie-uc-metric-source");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("shop.yaml");
    std::fs::write(
        &path,
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source: sales.public.orders\n    fields:\n      - name: order_id\n        datatype: Integer\n        expression:\n          sql: o_id\n",
    )
    .unwrap();
    let bundle = convert(&path);
    assert_eq!(
        bundle["metric_views"][0]["yaml"]["source"],
        "sales.public.orders"
    );
    assert!(bundle["tables"]
        .as_array()
        .unwrap()
        .iter()
        .all(|table| table["table_type"] != "EXTERNAL"));
    let stubbed = convert_ossie_to_unity_catalog(
        &path,
        &ConvertOptions {
            include_dataset_tables: true,
            ..ConvertOptions::default()
        },
        None,
        None,
        None,
    )
    .unwrap()
    .0;
    assert!(stubbed["tables"]
        .as_array()
        .unwrap()
        .iter()
        .any(|table| table["table_type"] == "EXTERNAL"));
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn metric_view_members_fit_version_0_1() {
    let bundle = convert(&fixtures().join("retail_model.ossie.yaml"));
    for view in bundle["metric_views"].as_array().unwrap() {
        assert_eq!(view["yaml"]["version"], "0.1");
        for member in view["yaml"]["dimensions"]
            .as_array()
            .unwrap()
            .iter()
            .chain(view["yaml"]["measures"].as_array().unwrap())
        {
            let keys: std::collections::BTreeSet<_> =
                member.as_object().unwrap().keys().cloned().collect();
            assert_eq!(
                keys,
                ["expr".to_string(), "name".to_string()]
                    .into_iter()
                    .collect()
            );
        }
    }
}

#[test]
fn vendor_expression_is_not_made_portable() {
    let dir = std::env::temp_dir().join("ossie-uc-dax");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("shop.yaml");
    std::fs::write(
        &path,
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source: sales.public.orders\n    fields:\n      - name: amount\n        expression:\n          nonportable_dialects:\n            - dialect: DAX\n              expression: SUM('Sales'[Amount])\n",
    )
    .unwrap();
    let bundle = convert(&path);
    let dimensions = bundle["metric_views"][0]["yaml"]["dimensions"]
        .as_array()
        .unwrap();
    assert!(dimensions
        .iter()
        .all(|item| item["expr"] != "SUM('Sales'[Amount])"));
    let out = dir.join("bundle");
    ossie_unity_catalog::bundle::write_bundle(&bundle, &out).unwrap();
    let restored = convert_unity_catalog_to_ossie(&out).unwrap().0;
    let expression = &restored["datasets"][0]["fields"][0]["expression"];
    assert_ne!(expression["sql"], "SUM('Sales'[Amount])");
    assert_eq!(expression["nonportable_dialects"][0]["dialect"], "DAX");
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn reversed_relationships_keep_verbalizes() {
    let bundle = convert(&fixtures().join("flights.ontology.yaml"));
    let dir = std::env::temp_dir().join("ossie-uc-verbalizes");
    let _ = std::fs::remove_dir_all(&dir);
    ossie_unity_catalog::bundle::write_bundle(&bundle, &dir).unwrap();
    let restored = convert_unity_catalog_to_ossie(&dir).unwrap().0;
    for concept in restored["concepts"].as_array().unwrap() {
        for relationship in concept
            .get("relationships")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            assert!(relationship["verbalizes"].as_array().unwrap().len() == 1);
        }
    }
    let requires = restored
        .get("requires")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    assert!(!requires.iter().any(|item| item == "{Flight} was canceled"));
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn delimited_keys_round_trip() {
    let dir = std::env::temp_dir().join("ossie-uc-delimited-keys");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("shop.yaml");
    std::fs::write(
        &path,
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: buyers\n    source: sales.public.buyers\n    primary_key: ['acct,id', site]\n    fields:\n      - name: buyer=key\n        expression:\n          sql: buyer_key\n      - name: site\n        expression:\n          sql: site\n      - name: 'acct,id'\n        expression:\n          sql: acct_id\n  - name: orders\n    source: sales.public.orders\n    fields:\n      - name: id\n        expression:\n          sql: id\n      - name: store\n        expression:\n          sql: store\nrelationships:\n  - name: buyer\n    from: orders\n    to: buyers\n    from_columns: [id, store]\n    to_columns: ['buyer=key', site]\n",
    )
    .unwrap();
    let bundle = convert(&path);
    let out = dir.join("bundle");
    ossie_unity_catalog::bundle::write_bundle(&bundle, &out).unwrap();
    let restored = convert_unity_catalog_to_ossie(&out).unwrap().0;
    let buyers = restored["datasets"]
        .as_array()
        .unwrap()
        .iter()
        .find(|dataset| dataset["name"] == "buyers")
        .unwrap();
    assert_eq!(buyers["primary_key"], json!(["acct,id", "site"]));
    assert_eq!(
        restored["relationships"][0]["from_columns"],
        json!(["id", "store"])
    );
    assert_eq!(
        restored["relationships"][0]["to_columns"],
        json!(["buyer=key", "site"])
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn colliding_field_names_are_rejected() {
    let dir = std::env::temp_dir().join("ossie-uc-collision");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("shop.yaml");
    std::fs::write(
        &path,
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: items\n    source: sales.public.items\n    fields:\n      - name: item id\n        expression:\n          sql: a1\n      - name: item_id\n        expression:\n          sql: a2\n",
    )
    .unwrap();
    let error = convert_ossie_to_unity_catalog(&path, &ConvertOptions::default(), None, None, None)
        .unwrap_err();
    let message = error.to_string();
    assert!(message.contains("item id"));
    assert!(message.contains("item_id"));
    let _ = std::fs::remove_dir_all(&dir);
}
