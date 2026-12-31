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
use std::process::Command;

use ossie_unity_catalog::convert::{
    convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie,
};
use ossie_unity_catalog::options::ConvertOptions;
use serde_json::{json, Value};

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs")
}

fn convert(path: &Path) -> Value {
    convert_ossie_to_unity_catalog(path, &ConvertOptions::default())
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
            let dependencies = table["view_dependencies"]["dependencies"]
                .as_array()
                .unwrap();
            assert!(!dependencies.is_empty());
            for dependency in dependencies {
                let full_name = dependency["table"]["table_full_name"].as_str().unwrap();
                assert_eq!(
                    full_name.split('.').count(),
                    3,
                    "{full_name} is not a catalog.schema.table name"
                );
            }
        }
    }
}

#[test]
fn table_source_object_becomes_a_dotted_name() {
    let dir = std::env::temp_dir().join("ossie-uc-table-source");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("sources.yaml");
    std::fs::write(
        &path,
        "version: 0.3.0.dev0\nname: Dataset sources\ndatasets:\n  - name: customers\n    source: crm.public.customers\n    fields:\n      - name: customer_id\n        expression:\n          sql: customer_id\n  - name: eu_customers\n    source:\n      kind: table\n      identifier: [prod, sales, eu.customers]\n    fields:\n      - name: customer_id\n        expression:\n          sql: customer_id\n  - name: refunds\n    source:\n      kind: table\n      identifier: [refunds]\n    fields:\n      - name: customer_id\n        expression:\n          sql: customer_id\n",
    )
    .unwrap();
    let bundle = convert(&path);
    let views = bundle["metric_views"].as_array().unwrap();
    let source_of = |name: &str| {
        views.iter().find(|view| view["name"] == name).unwrap()["yaml"]["source"]
            .as_str()
            .unwrap()
            .to_string()
    };
    assert_eq!(source_of("customers_metrics"), "crm.public.customers");
    assert_eq!(
        source_of("eu_customers_metrics"),
        "prod.sales.\"eu.customers\""
    );
    assert_eq!(source_of("refunds_metrics"), "refunds");
    let restored = restore_bundle_mode(&bundle, &dir, "bypass-metric-view-governance");
    let datasets = restored["datasets"].as_array().unwrap();
    let restored_source = |name: &str| {
        datasets
            .iter()
            .find(|dataset| dataset["name"] == name)
            .unwrap()["source"]
            .as_str()
            .unwrap()
            .to_string()
    };
    assert_eq!(
        restored_source("eu_customers"),
        "prod.sales.\"eu.customers\""
    );
    assert_eq!(restored_source("refunds"), "refunds");
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn unknown_source_kind_is_rejected() {
    let dir = std::env::temp_dir().join("ossie-uc-unknown-source");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("shop.yaml");
    std::fs::write(
        &path,
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source:\n      kind: query\n      sql: SELECT 1\n    fields:\n      - name: order_id\n        expression:\n          sql: order_id\n",
    )
    .unwrap();
    let error = convert_ossie_to_unity_catalog(&path, &ConvertOptions::default()).unwrap_err();
    assert!(
        error.0.contains("kind \"query\" is not supported"),
        "{}",
        error.0
    );
    let _ = std::fs::remove_dir_all(&dir);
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
            storage_location: Some("file:///tmp/ossie".into()),
            ..ConvertOptions::default()
        },
    )
    .unwrap()
    .0;
    assert!(stubbed["tables"]
        .as_array()
        .unwrap()
        .iter()
        .any(|table| table["table_type"] == "EXTERNAL"));
    assert_eq!(
        stubbed["metric_views"][0]["yaml"]["source"],
        "ossie.shop.orders"
    );
    assert_eq!(
        stubbed["tables"]
            .as_array()
            .unwrap()
            .iter()
            .find(|table| table["name"] == "orders_metrics")
            .unwrap()["view_dependencies"]["dependencies"][0]["table"]["table_full_name"],
        "ossie.shop.orders"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn metric_view_members_fit_version_0_1() {
    let bundle = convert(&fixtures().join("retail_model.ossie.yaml"));
    for view in bundle["metric_views"].as_array().unwrap() {
        let joins = view["yaml"]
            .get("joins")
            .and_then(Value::as_array)
            .map(Vec::len)
            .unwrap_or(0);
        assert_eq!(joins, 0, "{}", view["name"]);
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
    let restored = convert_unity_catalog_to_ossie(&out, "bypass-metric-view-governance")
        .unwrap()
        .0;
    let expression = &restored["datasets"][0]["fields"][0]["expression"];
    assert_ne!(expression["sql"], "SUM('Sales'[Amount])");
    assert_eq!(expression["nonportable_dialects"][0]["dialect"], "DAX");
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
    let restored = convert_unity_catalog_to_ossie(&out, "governed").unwrap().0;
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
    let error = convert_ossie_to_unity_catalog(&path, &ConvertOptions::default()).unwrap_err();
    let message = error.to_string();
    assert!(message.contains("item id"));
    assert!(message.contains("item_id"));
    let _ = std::fs::remove_dir_all(&dir);
}

fn buyer_field(model: &Value) -> &Value {
    model["datasets"]
        .as_array()
        .unwrap()
        .iter()
        .find(|dataset| dataset["name"] == "buyers")
        .unwrap()["fields"]
        .as_array()
        .unwrap()
        .iter()
        .find(|field| field["name"] == "buyer")
        .unwrap()
}

fn validate_ossie(path: &Path) {
    let validator =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../ossie/validation/validate.py");
    if !validator.is_file() {
        return;
    }
    let output = Command::new("uv")
        .args(["run", validator.to_str().unwrap(), path.to_str().unwrap()])
        .output()
        .or_else(|_| Command::new("python3").arg(&validator).arg(path).output())
        .expect("run ossie validator");
    assert!(
        output.status.success(),
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
}

fn write_model(dir: &Path, name: &str, body: &str) -> PathBuf {
    std::fs::create_dir_all(dir).unwrap();
    let path = dir.join(name);
    std::fs::write(&path, body).unwrap();
    path
}

fn restore_bundle(bundle: &Value, dir: &Path) -> Value {
    restore_bundle_mode(bundle, dir, "governed")
}

fn restore_bundle_mode(bundle: &Value, dir: &Path, source_mode: &str) -> Value {
    let out = dir.join("bundle");
    ossie_unity_catalog::bundle::write_bundle(bundle, &out).unwrap();
    convert_unity_catalog_to_ossie(&out, source_mode).unwrap().0
}

#[test]
fn field_display_name_round_trips() {
    let dir = std::env::temp_dir().join("ossie-uc-field-display-name");
    let _ = std::fs::remove_dir_all(&dir);
    let path = write_model(
        &dir,
        "display.yaml",
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: buyers\n    source: sales.public.buyers\n    fields:\n      - name: buyer\n        datatype: String\n        description: Buyer identifier\n        display_name: Buyer label\n        expression:\n          sql: buyer\n",
    );
    validate_ossie(&path);
    let bundle = convert(&path);
    let records: Value = serde_json::from_str(
        bundle["metric_views"][0]["table"]["properties"]["ossie.fields"]
            .as_str()
            .unwrap(),
    )
    .unwrap();
    let buyer_record = records
        .as_array()
        .unwrap()
        .iter()
        .find(|record| record["name"] == "buyer")
        .unwrap();
    assert_eq!(buyer_record["display_name"], "Buyer label");
    assert!(buyer_record.get("extended_metadata").is_none());
    for member in bundle["metric_views"][0]["yaml"]["dimensions"]
        .as_array()
        .unwrap()
    {
        let keys: Vec<&str> = member
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(keys, vec!["name", "expr"]);
    }
    let restored = restore_bundle(&bundle, &dir);
    let buyer = buyer_field(&restored);
    assert_eq!(buyer["display_name"], "Buyer label");
    assert_eq!(buyer["description"], "Buyer identifier");
    assert!(buyer.get("extended_metadata").is_none());
    let output = dir.join("display-restored.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&restored),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn field_extended_metadata_round_trips() {
    let dir = std::env::temp_dir().join("ossie-uc-field-extended-metadata");
    let _ = std::fs::remove_dir_all(&dir);
    let path = write_model(
        &dir,
        "extended.yaml",
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: buyers\n    source: sales.public.buyers\n    fields:\n      - name: buyer\n        datatype: String\n        description: Buyer identifier\n        expression:\n          sql: buyer\n        extended_metadata:\n          hidden: true\n          group_labels: [Buyer, CRM]\n          default_aggregation: none\n      - name: region\n        datatype: String\n        expression:\n          sql: region\n",
    );
    validate_ossie(&path);
    let bundle = convert(&path);
    let records: Value = serde_json::from_str(
        bundle["metric_views"][0]["table"]["properties"]["ossie.fields"]
            .as_str()
            .unwrap(),
    )
    .unwrap();
    let buyer_record = records
        .as_array()
        .unwrap()
        .iter()
        .find(|record| record["name"] == "buyer")
        .unwrap();
    let region_record = records
        .as_array()
        .unwrap()
        .iter()
        .find(|record| record["name"] == "region")
        .unwrap();
    assert_eq!(
        buyer_record["extended_metadata"],
        json!({
            "hidden": true,
            "group_labels": ["Buyer", "CRM"],
            "default_aggregation": "none"
        })
    );
    assert!(buyer_record.get("display_name").is_none());
    assert!(region_record.get("display_name").is_none());
    assert!(region_record.get("extended_metadata").is_none());
    let restored = restore_bundle(&bundle, &dir);
    let buyer = buyer_field(&restored);
    let region = restored["datasets"][0]["fields"]
        .as_array()
        .unwrap()
        .iter()
        .find(|field| field["name"] == "region")
        .unwrap();
    assert_eq!(
        buyer["extended_metadata"],
        json!({
            "hidden": true,
            "group_labels": ["Buyer", "CRM"],
            "default_aggregation": "none"
        })
    );
    assert!(buyer.get("display_name").is_none());
    assert!(region.get("display_name").is_none());
    assert!(region.get("extended_metadata").is_none());
    let output = dir.join("extended-restored.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&restored),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn field_display_name_and_extended_metadata_round_trip_together() {
    let dir = std::env::temp_dir().join("ossie-uc-field-metadata-together");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let path = fixtures().join("field_metadata.ossie.yaml");
    validate_ossie(&path);
    let original: Value =
        serde_yaml_ng::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
    let bundle = convert(&path);
    let restored = restore_bundle(&bundle, &dir);
    let original_buyer = buyer_field(&original);
    let restored_buyer = buyer_field(&restored);
    assert_eq!(
        restored_buyer["display_name"],
        original_buyer["display_name"]
    );
    assert_eq!(
        restored_buyer["extended_metadata"],
        original_buyer["extended_metadata"]
    );
    let region = restored["datasets"][0]["fields"]
        .as_array()
        .unwrap()
        .iter()
        .find(|field| field["name"] == "region")
        .unwrap();
    assert!(region.get("display_name").is_none());
    assert!(region.get("extended_metadata").is_none());
    let output = dir.join("together-restored.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&restored),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

fn add_filter(bundle: &mut Value, predicate: &str) {
    let view = bundle["metric_views"]
        .as_array_mut()
        .unwrap()
        .iter_mut()
        .find(|view| view["name"] == "orders_metrics")
        .unwrap();
    view["yaml"]["filter"] = json!(predicate);
    let definition = ossie_unity_catalog::yaml_emit::dump_yaml(&view["yaml"]);
    view["table"]["view_definition"] = json!(definition.clone());
    for table in bundle["tables"].as_array_mut().unwrap() {
        if table["name"] == "orders_metrics" {
            table["view_definition"] = json!(definition.clone());
        }
    }
}

#[test]
fn metric_view_filter_is_wrapped_into_dataset_source() {
    let dir = std::env::temp_dir().join("ossie-uc-metric-view-filter");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let bundle = convert(&fixtures().join("filtered_orders.ossie.yaml"));
    let plain_dir = dir.join("plain");
    ossie_unity_catalog::bundle::write_bundle(&bundle, &plain_dir).unwrap();
    let (plain, plain_warnings) =
        convert_unity_catalog_to_ossie(&plain_dir, "bypass-metric-view-governance").unwrap();
    let mut filtered_bundle = bundle.clone();
    add_filter(&mut filtered_bundle, "amount > 100");
    let filtered_dir = dir.join("filtered");
    ossie_unity_catalog::bundle::write_bundle(&filtered_bundle, &filtered_dir).unwrap();
    let (filtered, warnings) =
        convert_unity_catalog_to_ossie(&filtered_dir, "bypass-metric-view-governance").unwrap();
    assert_eq!(plain["datasets"][0]["source"], "retail.orders");
    assert_eq!(
        filtered["datasets"][0]["source"],
        "SELECT * FROM retail.orders WHERE amount > 100"
    );
    assert_ne!(filtered, plain);
    assert_eq!(plain_warnings.0.len(), 1);
    assert_eq!(plain_warnings.0[0].code, "BYPASS_METRIC_VIEW_GOVERNANCE");
    assert_eq!(warnings.0.len(), 2);
    assert_eq!(warnings.0[0].code, "BYPASS_METRIC_VIEW_GOVERNANCE");
    assert_eq!(
        warnings.0[1].to_string(),
        "METRIC_VIEW_FILTER: datasets[orders]: metric view filter \"amount > 100\" was applied via a SELECT * ... WHERE source wrapper"
    );
    let output = dir.join("filtered.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&filtered),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn metric_view_filter_wraps_an_existing_sql_source() {
    let dir = std::env::temp_dir().join("ossie-uc-metric-view-filter-sql");
    let _ = std::fs::remove_dir_all(&dir);
    let path = write_model(
        &dir,
        "sql.yaml",
        "version: 0.3.0.dev0\nname: filtered_orders\ndatasets:\n  - name: orders\n    source: SELECT amount FROM retail.orders\n    fields:\n      - name: amount\n        datatype: Integer\n        expression:\n          sql: amount\n",
    );
    let mut bundle = convert(&path);
    add_filter(&mut bundle, "amount > 100");
    let restored = restore_bundle_mode(&bundle, &dir, "bypass-metric-view-governance");
    assert_eq!(
        restored["datasets"][0]["source"],
        "SELECT * FROM (SELECT amount FROM retail.orders) AS _mv WHERE amount > 100"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn shared_filtered_metric_view_fixture_restores_the_filter() {
    let dir = std::env::temp_dir().join("ossie-uc-filtered-fixture");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let fixture =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs/filtered_metric_view");
    let (restored, warnings) =
        convert_unity_catalog_to_ossie(&fixture, "bypass-metric-view-governance").unwrap();
    assert_eq!(
        restored["datasets"][0]["source"],
        "SELECT * FROM retail.orders WHERE amount > 100"
    );
    assert_eq!(warnings.0[0].code, "BYPASS_METRIC_VIEW_GOVERNANCE");
    assert_eq!(
        warnings.0[1].to_string(),
        "METRIC_VIEW_FILTER: datasets[orders]: metric view filter \"amount > 100\" was applied via a SELECT * ... WHERE source wrapper"
    );
    let output = dir.join("fixture.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&restored),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn missing_field_descriptions_stay_unset() {
    let dir = std::env::temp_dir().join("ossie-uc-missing-descriptions");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let bundle = convert(&fixtures().join("composite_keys.ossie.yaml"));
    let out = dir.join("bundle");
    ossie_unity_catalog::bundle::write_bundle(&bundle, &out).unwrap();
    for mode in ["governed", "bypass-metric-view-governance"] {
        let restored = convert_unity_catalog_to_ossie(&out, mode).unwrap().0;
        let fields = restored["datasets"][0]["fields"].as_array().unwrap();
        for field in fields {
            let name = field["name"].as_str().unwrap();
            if name == "site" {
                assert_eq!(field["description"], "Site code");
            } else {
                assert!(field.get("description").is_none(), "{mode} {name}");
            }
        }
        let output = dir.join(format!("composite-{mode}.yaml"));
        std::fs::write(
            &output,
            ossie_unity_catalog::yaml_emit::dump_yaml(&restored),
        )
        .unwrap();
        validate_ossie(&output);
    }
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn governed_mode_reads_the_metric_view() {
    let dir = std::env::temp_dir().join("ossie-uc-governed-filter");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let fixture =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs/filtered_metric_view");
    let (restored, warnings) = convert_unity_catalog_to_ossie(&fixture, "governed").unwrap();
    assert_eq!(
        restored["datasets"][0]["source"],
        "ossie.filtered_orders.orders_metrics"
    );
    assert_eq!(
        restored["datasets"][0]["fields"][0]["expression"]["sql"],
        "amount"
    );
    assert_eq!(
        restored["datasets"][0]["metrics"][0]["expression"]["sql"],
        "SUM(amount)"
    );
    assert_eq!(
        restored["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"][0]
            ["expression"],
        "MEASURE(source.total_revenue)"
    );
    assert_eq!(
        restored["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"][0]["dialect"],
        "SPARK"
    );
    assert!(warnings.0.is_empty());
    let output = dir.join("governed.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&restored),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn governed_mode_keeps_dialect_only_fields_without_fake_sql() {
    let dir = std::env::temp_dir().join("ossie-uc-dialect-only-field");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let fixture =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs/dialect_only_field");
    let (restored, warnings) = convert_unity_catalog_to_ossie(&fixture, "governed").unwrap();
    let fields = restored["datasets"][0]["fields"].as_array().unwrap();
    let amount = fields
        .iter()
        .find(|field| field["name"] == "amount")
        .unwrap();
    let week = fields
        .iter()
        .find(|field| field["name"] == "order_week")
        .unwrap();
    assert_eq!(amount["expression"]["sql"], "amount");
    assert!(week["expression"].get("sql").is_none());
    assert_eq!(
        week["expression"]["nonportable_dialects"][0]["dialect"],
        "SNOWFLAKE"
    );
    assert_eq!(
        week["expression"]["nonportable_dialects"][0]["expression"],
        "DATE_TRUNC('WEEK', order_date)"
    );
    let dumped = ossie_unity_catalog::yaml_emit::dump_yaml(&restored);
    assert!(!dumped.contains("sql: order_week"));
    assert!(warnings
        .0
        .iter()
        .any(|warning| warning.to_string().contains("FIELD_UNEXPOSED")));
    let output = dir.join("dialect-only.yaml");
    std::fs::write(&output, dumped).unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn governed_mode_emits_portable_sql_for_qualified_measure() {
    let dir = std::env::temp_dir().join("ossie-uc-qualified-measure");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let fixture =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs/qualified_measure");
    let (restored, warnings) = convert_unity_catalog_to_ossie(&fixture, "governed").unwrap();
    let metric = &restored["datasets"][0]["metrics"][0];
    assert_eq!(metric["expression"]["sql"], "SUM(amount)");
    assert_eq!(
        metric["expression"]["nonportable_dialects"][0]["expression"],
        "MEASURE(source.total_amount)"
    );
    assert!(warnings.0.is_empty());
    let output = dir.join("qualified.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&restored),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn governed_mode_keeps_window_and_count_if_nonportable() {
    let dir = std::env::temp_dir().join("ossie-uc-nonportable-measures");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let fixture =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs/nonportable_measures");
    let (restored, warnings) = convert_unity_catalog_to_ossie(&fixture, "governed").unwrap();
    let metrics = restored["datasets"][0]["metrics"].as_array().unwrap();
    for name in ["big_orders", "trailing_amount"] {
        let metric = metrics
            .iter()
            .find(|metric| metric["name"] == name)
            .unwrap();
        assert!(metric["expression"].get("sql").is_none());
        assert_eq!(
            metric["expression"]["nonportable_dialects"][0]["expression"],
            format!("MEASURE(source.{name})")
        );
    }
    let rendered: Vec<String> = warnings.0.iter().map(ToString::to_string).collect();
    assert!(rendered
        .iter()
        .any(|warning| warning.contains("METRIC_NOT_PORTABLE") && warning.contains("COUNT_IF")));
    assert!(rendered
        .iter()
        .any(|warning| warning.contains("METRIC_NOT_PORTABLE") && warning.contains("window")));
    assert!(!rendered
        .iter()
        .any(|warning| warning.contains("METRIC_UNEXPOSED_INPUTS")));
    let output = dir.join("nonportable.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&restored),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn governed_mode_hides_unexposed_metric_inputs() {
    let dir = std::env::temp_dir().join("ossie-uc-unexposed-metric");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let fixture =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs/unexposed_metric_view");
    let (restored, warnings) = convert_unity_catalog_to_ossie(&fixture, "governed").unwrap();
    assert_eq!(
        restored["datasets"][0]["source"],
        "ossie.governed_orders.orders_metrics"
    );
    assert_eq!(restored["datasets"][0]["fields"][0]["name"], "region");
    let metrics = restored["datasets"][0]["metrics"].as_array().unwrap();
    let secret = metrics
        .iter()
        .find(|metric| metric["name"] == "secret_total")
        .unwrap();
    assert!(secret["expression"].get("sql").is_none());
    assert_eq!(
        secret["expression"]["nonportable_dialects"][0]["expression"],
        "MEASURE(source.secret_total)"
    );
    let dumped = ossie_unity_catalog::yaml_emit::dump_yaml(&restored);
    assert!(!dumped.contains("secret_amount"));
    assert_eq!(
        warnings.0[0].to_string(),
        "METRIC_UNEXPOSED_INPUTS: datasets[orders].metrics[secret_total]: metric uses unexposed inputs; only the Spark SQL MEASURE() expression was emitted"
    );
    let output = dir.join("unexposed.yaml");
    std::fs::write(&output, dumped).unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn databricks_only_expressions_are_not_treated_as_spark() {
    let dir = std::env::temp_dir().join("ossie-uc-databricks-dialect");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("shop.yaml");
    std::fs::write(
        &path,
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source: sales.public.orders\n    fields:\n      - name: amount\n        expression:\n          nonportable_dialects:\n            - dialect: DATABRICKS\n              expression: amount\n",
    )
    .unwrap();
    let (bundle, warnings) =
        convert_ossie_to_unity_catalog(&path, &ConvertOptions::default()).unwrap();
    let dimensions = bundle["metric_views"][0]["yaml"]["dimensions"]
        .as_array()
        .unwrap();
    assert!(dimensions.is_empty());
    assert!(warnings
        .0
        .iter()
        .any(|warning| warning.code == "NONPORTABLE_EXPRESSION"));
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn spark_tutorial_metric_view_imports_without_ossie_properties() {
    let dir = std::env::temp_dir().join("ossie-uc-spark-tutorial");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let fixture = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../fixtures/inputs/spark_tutorial_metric_view");
    let (governed, governed_warnings) =
        convert_unity_catalog_to_ossie(&fixture, "governed").unwrap();
    assert_eq!(
        governed["datasets"][0]["source"],
        "unity.shop.orders_metrics"
    );
    assert_eq!(governed["datasets"][0]["name"], "orders_metrics");
    let fields = governed["datasets"][0]["fields"].as_array().unwrap();
    assert_eq!(fields[0]["name"], "Order Month");
    assert_eq!(fields[0]["expression"]["sql"], "\"Order Month\"");
    let revenue = governed["datasets"][0]["metrics"]
        .as_array()
        .unwrap()
        .iter()
        .find(|metric| metric["name"] == "Total Revenue")
        .unwrap();
    assert_eq!(
        revenue["expression"]["nonportable_dialects"][0]["dialect"],
        "SPARK"
    );
    assert_eq!(
        revenue["expression"]["nonportable_dialects"][0]["expression"],
        "MEASURE(source.`Total Revenue`)"
    );
    assert!(governed_warnings
        .0
        .iter()
        .all(|warning| warning.code == "METRIC_UNEXPOSED_INPUTS"));
    let governed_out = dir.join("governed.yaml");
    std::fs::write(
        &governed_out,
        ossie_unity_catalog::yaml_emit::dump_yaml(&governed),
    )
    .unwrap();
    validate_ossie(&governed_out);

    let (bypass, bypass_warnings) =
        convert_unity_catalog_to_ossie(&fixture, "bypass-metric-view-governance").unwrap();
    assert_eq!(bypass["datasets"][0]["source"], "unity.shop.orders");
    assert_eq!(
        bypass["datasets"][0]["fields"][0]["expression"]["sql"],
        "DATE_TRUNC('MONTH', order_date)"
    );
    assert_eq!(
        bypass["datasets"][0]["metrics"][1]["expression"]["sql"],
        "SUM(source.amount)"
    );
    assert_eq!(bypass_warnings.0[0].code, "BYPASS_METRIC_VIEW_GOVERNANCE");
    let bypass_out = dir.join("bypass.yaml");
    std::fs::write(
        &bypass_out,
        ossie_unity_catalog::yaml_emit::dump_yaml(&bypass),
    )
    .unwrap();
    validate_ossie(&bypass_out);

    let mut tables_only: Value =
        serde_json::from_str(&std::fs::read_to_string(fixture.join("bundle.json")).unwrap())
            .unwrap();
    tables_only.as_object_mut().unwrap().remove("metric_views");
    let tables_path = dir.join("tables-only.json");
    std::fs::write(&tables_path, serde_json::to_string(&tables_only).unwrap()).unwrap();
    let (from_tables, _) = convert_unity_catalog_to_ossie(&tables_path, "governed").unwrap();
    assert_eq!(
        from_tables["datasets"][0]["source"],
        "unity.shop.orders_metrics"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn governed_mode_references_the_model_metric_view_and_its_filter() {
    let dir = std::env::temp_dir().join("ossie-uc-governed-model-view");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let mut bundle = convert(&fixtures().join("retail_model.ossie.yaml"));
    let mut definition = String::new();
    for view in bundle["metric_views"].as_array_mut().unwrap() {
        if view["name"] == "retail_model_metrics" {
            view["yaml"]["filter"] = json!("source.amount > 0");
            definition = ossie_unity_catalog::yaml_emit::dump_yaml(&view["yaml"]);
            view["table"]["view_definition"] = json!(definition.clone());
        }
    }
    for table in bundle["tables"].as_array_mut().unwrap() {
        if table["name"] == "retail_model_metrics" {
            table["view_definition"] = json!(definition.clone());
        }
    }
    let out = dir.join("bundle");
    ossie_unity_catalog::bundle::write_bundle(&bundle, &out).unwrap();
    let (governed, _) = convert_unity_catalog_to_ossie(&out, "governed").unwrap();
    assert!(governed.get("metrics").is_none());
    let model_view = governed["datasets"]
        .as_array()
        .unwrap()
        .iter()
        .find(|dataset| dataset["name"] == "retail_model_metrics")
        .unwrap();
    assert_eq!(
        model_view["source"],
        "ossie.retail_model.retail_model_metrics"
    );
    assert!(model_view["metrics"]
        .as_array()
        .unwrap()
        .iter()
        .any(
            |metric| metric["expression"]["nonportable_dialects"][0]["expression"]
                .as_str()
                .unwrap()
                .starts_with("MEASURE(source.")
        ));
    let (bypass, warnings) =
        convert_unity_catalog_to_ossie(&out, "bypass-metric-view-governance").unwrap();
    assert!(bypass["metrics"]
        .as_array()
        .unwrap()
        .iter()
        .any(|metric| metric["name"] == "revenue_per_customer"));
    assert!(warnings
        .0
        .iter()
        .any(|warning| warning.code == "BYPASS_METRIC_VIEW_GOVERNANCE"));
    assert!(warnings
        .0
        .iter()
        .any(|warning| warning.code == "METRIC_VIEW_FILTER"));
    let output = dir.join("governed.yaml");
    std::fs::write(
        &output,
        ossie_unity_catalog::yaml_emit::dump_yaml(&governed),
    )
    .unwrap();
    validate_ossie(&output);
    let _ = std::fs::remove_dir_all(&dir);
}
