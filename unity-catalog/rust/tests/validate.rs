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

use std::path::PathBuf;

use ossie_unity_catalog::convert::{
    convert_ossie_to_unity_catalog, convert_ossie_to_unity_catalog_text,
    convert_ossie_to_unity_catalog_value,
};
use ossie_unity_catalog::options::ConvertOptions;
use ossie_unity_catalog::validate::validate_bundle;
use serde_json::json;

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs")
}

#[test]
fn crate_openapi_matches_the_shared_fixture() {
    let fixture =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/vendor/unitycatalog/all.yaml");
    if fixture.is_file() {
        let packaged = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("openapi/all.yaml");
        assert_eq!(
            std::fs::read_to_string(fixture).unwrap(),
            std::fs::read_to_string(packaged).unwrap()
        );
    }
}

#[test]
fn retail_bundle_matches_openapi() {
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &fixtures().join("retail_model.ossie.yaml"),
        &ConvertOptions {
            storage_location: Some("file:///tmp/ossie".into()),
            ..ConvertOptions::default()
        },
    )
    .unwrap();
    validate_bundle(&bundle).unwrap();
}

#[test]
fn yaml_text_and_json_value_share_the_export_path() {
    let text = std::fs::read_to_string(fixtures().join("retail_model.ossie.yaml")).unwrap();
    let options = ConvertOptions {
        storage_location: Some("file:///tmp/ossie".into()),
        ..ConvertOptions::default()
    };
    let (from_text, _) = convert_ossie_to_unity_catalog_text(&text, &options).unwrap();
    let value: serde_json::Value = serde_yaml_ng::from_str(&text).unwrap();
    let (from_value, _) = convert_ossie_to_unity_catalog_value(&value, &options).unwrap();
    assert_eq!(from_text["tables"], from_value["tables"]);
    assert_eq!(from_text["metric_views"], from_value["metric_views"]);
}

#[test]
fn invalid_create_table_payload_is_rejected() {
    let bundle = json!({
        "catalog": {"name": "ossie"},
        "schema": {"name": "shop", "catalog_name": "ossie"},
        "tables": [{"name": "orders"}],
    });
    let error = validate_bundle(&bundle).unwrap_err();
    assert!(error.0.contains("tables[orders]"), "{}", error.0);
}
