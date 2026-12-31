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

fn write_model(name: &str, body: &str) -> PathBuf {
    let dir = temp(name);
    write(&dir, "model.yaml", body)
}

#[test]
fn external_tables_require_storage_location() {
    let input = write_model(
        "external-storage",
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source: sales.public.orders\n    fields:\n      - name: order_id\n        datatype: Integer\n        expression:\n          sql: order_id\n",
    );
    let offline = convert_ossie_to_unity_catalog(&input, &ConvertOptions::default()).unwrap();
    assert!(offline.0["tables"]
        .as_array()
        .unwrap()
        .iter()
        .all(|table| table["table_type"] != "EXTERNAL"));
    let error = convert_ossie_to_unity_catalog(
        &input,
        &ConvertOptions {
            include_dataset_tables: true,
            ..ConvertOptions::default()
        },
    )
    .unwrap_err();
    assert!(
        error
            .0
            .contains("Unity Catalog OSS EXTERNAL tables require --storage-location"),
        "{}",
        error.0
    );
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &input,
        &ConvertOptions {
            include_dataset_tables: true,
            storage_location: Some("file:///tmp/ossie".into()),
            ..ConvertOptions::default()
        },
    )
    .unwrap();
    let orders = bundle["tables"]
        .as_array()
        .unwrap()
        .iter()
        .find(|table| table["name"] == "orders")
        .unwrap();
    assert_eq!(orders["table_type"], "EXTERNAL");
    assert_eq!(orders["storage_location"], "file:///tmp/ossie/orders");
}

#[test]
fn metric_view_columns_keep_known_datatypes() {
    let input = write_model(
        "metric-types",
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source: sales.public.orders\n    fields:\n      - name: amount\n        datatype: Decimal\n        expression:\n          sql: amount\n      - name: ordered_at\n        datatype: DateTimeTz\n        expression:\n          sql: ordered_at\n      - name: note\n        expression:\n          sql: note\n    metrics:\n      - name: total_amount\n        datatype: Decimal\n        expression:\n          sql: SUM(amount)\n      - name: order_count\n        datatype: Integer\n        expression:\n          sql: COUNT(*)\nmetrics:\n  - name: revenue_per_order\n    datatype: Float\n    expression:\n      sql: SUM(orders.amount) / COUNT(orders.order_id)\n",
    );
    let (bundle, warnings) =
        convert_ossie_to_unity_catalog(&input, &ConvertOptions::default()).unwrap();
    let view = bundle["tables"]
        .as_array()
        .unwrap()
        .iter()
        .find(|table| table["name"] == "orders_metrics")
        .unwrap();
    let column = |name: &str| {
        view["columns"]
            .as_array()
            .unwrap()
            .iter()
            .find(|column| column["name"] == name)
            .unwrap()
            .clone()
    };
    assert_eq!(column("amount")["type_name"], "DECIMAL");
    assert_eq!(column("amount")["type_text"], "decimal(38,18)");
    assert_eq!(column("ordered_at")["type_name"], "TIMESTAMP");
    assert_eq!(column("note")["type_name"], "STRING");
    assert_eq!(column("total_amount")["type_name"], "DECIMAL");
    assert_eq!(column("order_count")["type_name"], "LONG");
    let model_view = bundle["tables"]
        .as_array()
        .unwrap()
        .iter()
        .find(|table| table["name"] == "shop_metrics")
        .unwrap();
    assert_eq!(model_view["columns"][0]["name"], "revenue_per_order");
    assert_eq!(model_view["columns"][0]["type_name"], "DOUBLE");
    assert!(warnings
        .0
        .iter()
        .any(|warning| warning.to_string().contains("UNKNOWN_TYPE")
            && warning.to_string().contains("note")));
}

#[test]
fn metric_view_dependencies_are_three_part_names() {
    let two_part = write_model(
        "deps-two-part",
        "version: 0.3.0.dev0\nname: retail_model\ndatasets:\n  - name: customers\n    source: retail.customers\n    fields:\n      - name: customer_id\n        datatype: String\n        expression:\n          sql: customer_id\n",
    );
    let (bundle, _) =
        convert_ossie_to_unity_catalog(&two_part, &ConvertOptions::default()).unwrap();
    assert_eq!(
        bundle["metric_views"][0]["yaml"]["source"],
        "retail.customers"
    );
    assert_eq!(
        bundle["tables"][0]["view_dependencies"]["dependencies"][0]["table"]["table_full_name"],
        "ossie.retail.customers"
    );

    let three_part = write_model(
        "deps-three-part",
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source: sales.public.orders\n    fields:\n      - name: order_id\n        datatype: Integer\n        expression:\n          sql: order_id\n",
    );
    let (bundle, _) =
        convert_ossie_to_unity_catalog(&three_part, &ConvertOptions::default()).unwrap();
    assert_eq!(
        bundle["tables"][0]["view_dependencies"]["dependencies"][0]["table"]["table_full_name"],
        "sales.public.orders"
    );

    let one_part = write_model(
        "deps-one-part",
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: refunds\n    source: refunds\n    fields:\n      - name: refund_id\n        datatype: String\n        expression:\n          sql: refund_id\n",
    );
    let (bundle, _) =
        convert_ossie_to_unity_catalog(&one_part, &ConvertOptions::default()).unwrap();
    assert_eq!(
        bundle["tables"][0]["view_dependencies"]["dependencies"][0]["table"]["table_full_name"],
        "ossie.shop.refunds"
    );

    let sql = write_model(
        "deps-sql",
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source: SELECT order_id FROM sales.public.orders\n    fields:\n      - name: order_id\n        datatype: Integer\n        expression:\n          sql: order_id\n",
    );
    let (bundle, _) = convert_ossie_to_unity_catalog(&sql, &ConvertOptions::default()).unwrap();
    let metric = bundle["tables"]
        .as_array()
        .unwrap()
        .iter()
        .find(|table| table["name"] == "orders_metrics")
        .unwrap();
    assert_eq!(
        metric["view_dependencies"]["dependencies"][0]["table"]["table_full_name"],
        "ossie.shop.orders"
    );
}

#[test]
fn invalid_metric_view_dependencies_are_rejected_before_deploy() {
    use ossie_unity_catalog::client::{deploy_bundle, Transport, UnityCatalogClient};
    use ossie_unity_catalog::error::UnityCatalogApiError;

    struct RejectTransport;
    impl Transport for RejectTransport {
        fn request(
            &self,
            _method: &str,
            _url: &str,
            _headers: &[(String, String)],
            _body: Option<&[u8]>,
        ) -> Result<(u16, Vec<u8>), UnityCatalogApiError> {
            panic!("deploy should reject the bundle before any REST call");
        }
    }

    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, RejectTransport);
    let missing = json!({
        "catalog": {"name": "ossie"},
        "schema": {"name": "shop", "catalog_name": "ossie"},
        "tables": [{
            "name": "orders_metrics",
            "catalog_name": "ossie",
            "schema_name": "shop",
            "table_type": "METRIC_VIEW",
            "columns": [],
            "view_dependencies": {"dependencies": []}
        }]
    });
    let error = deploy_bundle(&client, &missing).unwrap_err();
    assert!(
        error.message.contains("at least one view_dependencies"),
        "{}",
        error.message
    );

    let two_part = json!({
        "catalog": {"name": "ossie"},
        "schema": {"name": "shop", "catalog_name": "ossie"},
        "tables": [{
            "name": "orders_metrics",
            "catalog_name": "ossie",
            "schema_name": "shop",
            "table_type": "METRIC_VIEW",
            "columns": [],
            "view_dependencies": {
                "dependencies": [{"table": {"table_full_name": "retail.orders"}}]
            }
        }]
    });
    let error = deploy_bundle(&client, &two_part).unwrap_err();
    assert!(
        error.message.contains("three-part catalog.schema.table"),
        "{}",
        error.message
    );
}
