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
    convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie,
};
use ossie_unity_catalog::options::ConvertOptions;

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs")
}

#[test]
fn retail_model_emits_tables_metric_views_and_pages() {
    let options = ConvertOptions {
        storage_location: Some("file:///tmp/ossie".into()),
        ..ConvertOptions::default()
    };
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &fixtures().join("retail_model.ossie.yaml"),
        &options,
        None,
        None,
        None,
    )
    .unwrap();
    assert_eq!(bundle["catalog"]["name"], "ossie");
    assert_eq!(bundle["schema"]["name"], "retail_model");
    assert!(bundle["metric_views"]
        .as_array()
        .unwrap()
        .iter()
        .any(|view| view["name"] == "orders_metrics"));
    assert!(bundle["pages"]
        .as_array()
        .unwrap()
        .iter()
        .any(|page| page["page_type"] == "CLASS"));
    assert!(bundle["turtle"].as_str().unwrap().contains("uc:Domain"));
}

#[test]
fn flights_ontology_emits_typed_pages() {
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &fixtures().join("flights.ontology.yaml"),
        &ConvertOptions::default(),
        None,
        None,
        None,
    )
    .unwrap();
    assert_eq!(bundle["source_kind"], "ontology");
    let classes: Vec<_> = bundle["pages"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|page| page["page_type"] == "CLASS")
        .map(|page| page["display_name"].as_str().unwrap().to_string())
        .collect();
    assert!(classes.iter().any(|name| name == "Airport"));
    assert!(classes.iter().any(|name| name == "Flight"));
}

#[test]
fn retail_bundle_round_trips_dataset_names() {
    let options = ConvertOptions {
        storage_location: Some("file:///tmp/ossie".into()),
        ..ConvertOptions::default()
    };
    let input = fixtures().join("retail_model.ossie.yaml");
    let (bundle, _) = convert_ossie_to_unity_catalog(&input, &options, None, None, None).unwrap();
    let dir = std::env::temp_dir().join("ossie-uc-rust-round-trip");
    let _ = std::fs::remove_dir_all(&dir);
    ossie_unity_catalog::bundle::write_bundle(&bundle, &dir).unwrap();
    let (restored, _) = convert_unity_catalog_to_ossie(&dir).unwrap();
    assert_eq!(restored["name"], "retail_model");
    assert!(restored["datasets"].as_array().unwrap().len() >= 3);
    let _ = std::fs::remove_dir_all(&dir);
}
