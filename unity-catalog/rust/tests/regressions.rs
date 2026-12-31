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
    let (restored, _) =
        convert_unity_catalog_to_ossie(&out, "bypass-metric-view-governance").unwrap();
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

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures/inputs")
}

fn stub_options(schema: Option<&str>) -> ConvertOptions {
    ConvertOptions {
        schema: schema.map(str::to_string),
        storage_location: Some("file:///tmp/ossie".into()),
        include_dataset_tables: true,
        ..ConvertOptions::default()
    }
}

fn table_full_name(table: &Value) -> String {
    format!(
        "{}.{}.{}",
        table["catalog_name"].as_str().unwrap_or(""),
        table["schema_name"].as_str().unwrap_or(""),
        table["name"].as_str().unwrap_or("")
    )
}

fn stub_names(bundle: &Value) -> BTreeMap<String, String> {
    bundle["tables"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|table| table["table_type"] == "EXTERNAL" || table["table_type"] == "VIEW")
        .map(|table| {
            (
                table["properties"]["ossie.dataset"]
                    .as_str()
                    .unwrap_or("")
                    .to_string(),
                table_full_name(table),
            )
        })
        .collect()
}

fn assert_stub_dependencies_match(bundle: &Value) {
    let stubs = stub_names(bundle);
    assert!(!stubs.is_empty(), "expected stub dataset tables");
    for view in bundle["metric_views"].as_array().unwrap() {
        let source = view["yaml"]["source"].as_str().unwrap();
        if view["table"]["properties"]["ossie.metric_view"] == "dataset" {
            let dataset = view["table"]["properties"]["ossie.dataset"]
                .as_str()
                .unwrap();
            assert_eq!(source, stubs[dataset], "{}", view["name"]);
        }
        for dependency in view["table"]["view_dependencies"]["dependencies"]
            .as_array()
            .unwrap()
        {
            let full_name = dependency["table"]["table_full_name"].as_str().unwrap();
            assert!(
                stubs.values().any(|name| name == full_name),
                "{} depends on {full_name}, which is not a stub table",
                view["name"]
            );
        }
        assert!(
            view["yaml"].get("joins").is_none(),
            "{} emitted joins, which Spark 4.2 rejects",
            view["name"]
        );
        assert_eq!(view["yaml"]["version"], "0.1");
    }
}

#[derive(Clone)]
struct ResolvingTransport {
    tables: std::sync::Arc<std::sync::Mutex<BTreeMap<String, Value>>>,
    calls: std::sync::Arc<std::sync::Mutex<Vec<(String, String)>>>,
    fail_table: Option<String>,
}

impl ossie_unity_catalog::client::Transport for ResolvingTransport {
    fn request(
        &self,
        method: &str,
        url: &str,
        _headers: &[(String, String)],
        body: Option<&[u8]>,
    ) -> Result<(u16, Vec<u8>), ossie_unity_catalog::error::UnityCatalogApiError> {
        let path = url
            .split("/api/2.1/unity-catalog")
            .nth(1)
            .unwrap_or(url)
            .to_string();
        self.calls
            .lock()
            .unwrap()
            .push((method.to_string(), path.clone()));
        if method == "POST" && path.ends_with("/tables") {
            let payload: Value = serde_json::from_slice(body.unwrap_or(b"{}")).unwrap();
            let name = payload["name"].as_str().unwrap_or("");
            if self.fail_table.as_deref() == Some(name) {
                return Ok((
                    400,
                    serde_json::to_vec(&json!({
                        "error_code": "INVALID_PARAMETER_VALUE",
                        "message": format!("cannot create table {name}"),
                    }))
                    .unwrap(),
                ));
            }
            if payload["table_type"] == "METRIC_VIEW" {
                for dependency in payload["view_dependencies"]["dependencies"]
                    .as_array()
                    .cloned()
                    .unwrap_or_default()
                {
                    let full_name = dependency["table"]["table_full_name"]
                        .as_str()
                        .unwrap_or("");
                    if !self.tables.lock().unwrap().contains_key(full_name) {
                        return Ok((
                            400,
                            serde_json::to_vec(&json!({
                                "error_code": "INVALID_PARAMETER_VALUE",
                                "message": format!(
                                    "dependency {full_name} of {} does not resolve",
                                    table_full_name(&payload)
                                ),
                            }))
                            .unwrap(),
                        ));
                    }
                }
            }
            self.tables
                .lock()
                .unwrap()
                .insert(table_full_name(&payload), payload.clone());
            return Ok((200, serde_json::to_vec(&payload).unwrap()));
        }
        if method == "DELETE" {
            if let Some(full_name) = path.strip_prefix("/tables/") {
                self.tables.lock().unwrap().remove(full_name);
            }
            return Ok((200, b"{}".to_vec()));
        }
        if body.is_none() {
            return Ok((200, b"{}".to_vec()));
        }
        Ok((200, body.unwrap_or(b"{}").to_vec()))
    }
}

fn resolving_client(
    fail_table: Option<String>,
) -> (
    ossie_unity_catalog::client::UnityCatalogClient<ResolvingTransport>,
    ResolvingTransport,
) {
    let transport = ResolvingTransport {
        tables: std::sync::Arc::new(std::sync::Mutex::new(BTreeMap::new())),
        calls: std::sync::Arc::new(std::sync::Mutex::new(Vec::new())),
        fail_table,
    };
    let client = ossie_unity_catalog::client::UnityCatalogClient::with_transport(
        "http://localhost:8080",
        None,
        transport.clone(),
    );
    (client, transport)
}

#[test]
fn include_dataset_tables_align_stub_names_with_metric_view_dependencies() {
    for (fixture, schema) in [
        ("retail_model.ossie.yaml", None),
        ("flights.semantic_model.yaml", None),
        ("retail_model.ossie.yaml", Some("sandbox")),
        ("flights.semantic_model.yaml", Some("sandbox")),
    ] {
        let (bundle, _) =
            convert_ossie_to_unity_catalog(&fixtures().join(fixture), &stub_options(schema))
                .unwrap();
        assert_stub_dependencies_match(&bundle);
        let (client, _) = resolving_client(None);
        ossie_unity_catalog::client::deploy_bundle(&client, &bundle).unwrap();
    }
}

#[test]
fn stub_deploy_rolls_back_created_tables_in_reverse_when_a_metric_view_fails() {
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &fixtures().join("retail_model.ossie.yaml"),
        &stub_options(None),
    )
    .unwrap();
    let (client, transport) = resolving_client(Some("customers_metrics".into()));
    let error = ossie_unity_catalog::client::deploy_bundle(&client, &bundle).unwrap_err();
    assert!(
        error
            .message
            .contains("cannot create table customers_metrics"),
        "{}",
        error.message
    );
    let deletes: Vec<String> = transport
        .calls
        .lock()
        .unwrap()
        .iter()
        .filter(|(method, _)| method == "DELETE")
        .map(|(_, path)| path.clone())
        .collect();
    assert_eq!(
        deletes,
        vec![
            "/tables/ossie.retail_model.customers".to_string(),
            "/schemas/ossie.retail_model".to_string(),
            "/catalogs/ossie".to_string(),
        ]
    );
}

#[test]
fn cross_dataset_model_metrics_are_reported_unsupported() {
    let (bundle, warnings) = convert_ossie_to_unity_catalog(
        &fixtures().join("retail_model.ossie.yaml"),
        &ConvertOptions::default(),
    )
    .unwrap();
    let view = bundle["metric_views"]
        .as_array()
        .unwrap()
        .iter()
        .find(|view| view["name"] == "retail_model_metrics")
        .unwrap();
    assert_eq!(view["yaml"]["version"], "0.1");
    assert!(view["yaml"].get("joins").is_none());
    let measures = view["yaml"]["measures"].as_array().unwrap();
    for rejected in [
        "revenue_per_customer",
        "order_less_return",
        "amount_less_order",
        "running_revenue",
        "row_count",
    ] {
        assert!(
            measures.iter().all(|measure| measure["name"] != rejected),
            "{rejected} should be omitted from the model metric view"
        );
    }
    assert!(warnings.0.iter().any(|warning| {
        warning.code == "CROSS_DATASET_METRIC" && warning.path.contains("revenue_per_customer")
    }));
    assert!(warnings.0.iter().any(|warning| {
        warning.code == "UNSUPPORTED_MEASURE" && warning.path.contains("amount_less_order")
    }));
    assert!(warnings.0.iter().any(|warning| {
        warning.code == "UNSUPPORTED_MEASURE" && warning.path.contains("running_revenue")
    }));
    assert!(warnings.0.iter().any(|warning| {
        warning.code == "UNSUPPORTED_MEASURE" && warning.path.contains("row_count")
    }));
    let restored = convert_unity_catalog_to_ossie(
        &{
            let dir = temp("model-metrics");
            ossie_unity_catalog::bundle::write_bundle(&bundle, &dir).unwrap();
            dir
        },
        "bypass-metric-view-governance",
    )
    .unwrap()
    .0;
    let metrics = restored["metrics"].as_array().unwrap();
    assert!(metrics
        .iter()
        .any(|metric| metric["name"] == "revenue_per_customer"
            && metric["expression"]["sql"]
                .as_str()
                .unwrap()
                .contains("orders.amount")));
    let governed = convert_unity_catalog_to_ossie(
        &{
            let dir = temp("model-metrics-governed");
            ossie_unity_catalog::bundle::write_bundle(&bundle, &dir).unwrap();
            dir
        },
        "governed",
    )
    .unwrap()
    .0;
    assert!(governed.get("metrics").is_none());
    let model_view = governed["datasets"]
        .as_array()
        .unwrap()
        .iter()
        .find(|dataset| dataset["name"] == "retail_model_metrics")
        .expect("governed model metric view dataset");
    assert_eq!(
        model_view["source"],
        "ossie.retail_model.retail_model_metrics"
    );
}

#[test]
fn valid_single_dataset_model_metric_is_emitted() {
    let dir = temp("valid-model-metric");
    let input = write(
        &dir,
        "model.yaml",
        "version: 0.3.0.dev0\nname: shop\ndatasets:\n  - name: orders\n    source: retail.orders\n    fields:\n      - name: amount\n        datatype: Integer\n        expression:\n          sql: amount\nmetrics:\n  - name: total_revenue\n    datatype: Integer\n    expression:\n      sql: SUM(orders.amount)\n  - name: amount_less_order\n    datatype: Integer\n    expression:\n      sql: SUM(orders.amount) - orders.amount\n",
    );
    let (bundle, warnings) =
        convert_ossie_to_unity_catalog(&input, &ConvertOptions::default()).unwrap();
    let view = bundle["metric_views"]
        .as_array()
        .unwrap()
        .iter()
        .find(|view| view["name"] == "shop_metrics")
        .unwrap();
    assert_eq!(view["yaml"]["source"], "retail.orders");
    let measures = view["yaml"]["measures"].as_array().unwrap();
    assert_eq!(measures.len(), 1);
    assert_eq!(measures[0]["name"], "total_revenue");
    assert_eq!(measures[0]["expr"], "SUM(source.amount)");
    assert!(warnings.0.iter().any(|warning| {
        warning.code == "UNSUPPORTED_MEASURE" && warning.path.contains("amount_less_order")
    }));
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn flights_fixture_has_no_model_metric_view() {
    let (bundle, _) = convert_ossie_to_unity_catalog(
        &fixtures().join("flights.semantic_model.yaml"),
        &ConvertOptions::default(),
    )
    .unwrap();
    assert!(bundle["metric_views"]
        .as_array()
        .unwrap()
        .iter()
        .all(|view| view["table"]["properties"]["ossie.metric_view"] != "model"));
}
