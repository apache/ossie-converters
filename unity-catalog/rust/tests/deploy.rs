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

use std::sync::{Arc, Mutex};

use ossie_unity_catalog::client::{deploy_bundle, Transport, UnityCatalogClient};
use ossie_unity_catalog::error::UnityCatalogApiError;
use serde_json::{json, Value};

#[derive(Clone)]
struct ScriptedTransport {
    calls: Arc<Mutex<Vec<(String, String)>>>,
    fail_table: Option<String>,
    fail_deletes: bool,
}

impl Transport for ScriptedTransport {
    fn request(
        &self,
        method: &str,
        url: &str,
        _headers: &[(String, String)],
        body: Option<&[u8]>,
    ) -> Result<(u16, Vec<u8>), UnityCatalogApiError> {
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
            return Ok((200, serde_json::to_vec(&payload).unwrap()));
        }
        if method == "DELETE" && self.fail_deletes {
            return Ok((
                500,
                serde_json::to_vec(&json!({
                    "error_code": "INTERNAL",
                    "message": format!("cannot delete {path}"),
                }))
                .unwrap(),
            ));
        }
        if body.is_none() {
            return Ok((200, b"{}".to_vec()));
        }
        Ok((200, body.unwrap_or(b"{}").to_vec()))
    }
}

fn sample_bundle() -> Value {
    json!({
        "catalog": {"name": "ossie"},
        "schema": {"name": "shop", "catalog_name": "ossie"},
        "tables": [
            {
                "name": "orders",
                "catalog_name": "ossie",
                "schema_name": "shop",
                "table_type": "EXTERNAL",
                "storage_location": "file:///tmp/ossie/orders",
                "columns": []
            },
            {
                "name": "customers",
                "catalog_name": "ossie",
                "schema_name": "shop",
                "table_type": "EXTERNAL",
                "storage_location": "file:///tmp/ossie/customers",
                "columns": []
            },
            {
                "name": "orders_metrics",
                "catalog_name": "ossie",
                "schema_name": "shop",
                "table_type": "METRIC_VIEW",
                "columns": [],
                "view_dependencies": {
                    "dependencies": [{"table": {"table_full_name": "ossie.shop.orders"}}]
                }
            }
        ]
    })
}

fn delete_paths(calls: &[(String, String)]) -> Vec<String> {
    calls
        .iter()
        .filter(|(method, _)| method == "DELETE")
        .map(|(_, path)| path.clone())
        .collect()
}

#[test]
fn rollback_deletes_created_tables_in_reverse_before_schema_and_catalog() {
    let transport = ScriptedTransport {
        calls: Arc::new(Mutex::new(Vec::new())),
        fail_table: Some("orders_metrics".into()),
        fail_deletes: false,
    };
    let calls = transport.calls.clone();
    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, transport);
    let error = deploy_bundle(&client, &sample_bundle()).unwrap_err();
    assert!(
        error.message.contains("cannot create table orders_metrics"),
        "{}",
        error.message
    );
    assert_eq!(
        delete_paths(&calls.lock().unwrap()),
        vec![
            "/tables/ossie.shop.customers".to_string(),
            "/tables/ossie.shop.orders".to_string(),
            "/schemas/ossie.shop".to_string(),
            "/catalogs/ossie".to_string(),
        ]
    );
}

#[test]
fn rollback_keeps_the_original_create_error_when_cleanup_fails() {
    let transport = ScriptedTransport {
        calls: Arc::new(Mutex::new(Vec::new())),
        fail_table: Some("customers".into()),
        fail_deletes: true,
    };
    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, transport);
    let error = deploy_bundle(&client, &sample_bundle()).unwrap_err();
    assert!(
        error.message.contains("cannot create table customers"),
        "{}",
        error.message
    );
    assert!(
        error.message.contains("rollback also failed"),
        "{}",
        error.message
    );
    assert!(
        error.message.contains("delete table ossie.shop.orders"),
        "{}",
        error.message
    );
}

#[test]
fn deploy_rejects_external_tables_without_storage_location() {
    let transport = ScriptedTransport {
        calls: Arc::new(Mutex::new(Vec::new())),
        fail_table: None,
        fail_deletes: false,
    };
    let calls = transport.calls.clone();
    let client = UnityCatalogClient::with_transport("http://localhost:8080", None, transport);
    let bundle = json!({
        "catalog": {"name": "ossie"},
        "schema": {"name": "shop", "catalog_name": "ossie"},
        "tables": [{
            "name": "orders",
            "catalog_name": "ossie",
            "schema_name": "shop",
            "table_type": "EXTERNAL",
            "columns": []
        }]
    });
    let error = deploy_bundle(&client, &bundle).unwrap_err();
    assert!(
        error
            .message
            .contains("Unity Catalog OSS EXTERNAL tables require --storage-location"),
        "{}",
        error.message
    );
    assert!(calls.lock().unwrap().is_empty());
}
