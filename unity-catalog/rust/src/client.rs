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

use std::io::Read;

use percent_encoding::{utf8_percent_encode, AsciiSet, NON_ALPHANUMERIC};
use serde_json::Value;

use crate::error::UnityCatalogApiError;
use crate::names::is_three_part_name;

const PATH_SEGMENT: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'_')
    .remove(b'.')
    .remove(b'-')
    .remove(b'~');

const BASE_PATH: &str = "/api/2.1/unity-catalog";

pub trait Transport {
    fn request(
        &self,
        method: &str,
        url: &str,
        headers: &[(String, String)],
        body: Option<&[u8]>,
    ) -> Result<(u16, Vec<u8>), UnityCatalogApiError>;
}

pub struct UreqTransport;

impl Transport for UreqTransport {
    fn request(
        &self,
        method: &str,
        url: &str,
        headers: &[(String, String)],
        body: Option<&[u8]>,
    ) -> Result<(u16, Vec<u8>), UnityCatalogApiError> {
        let mut request = ureq::request(method, url);
        for (key, value) in headers {
            request = request.set(key, value);
        }
        let response = match body {
            Some(body) => request.send_bytes(body),
            None => request.call(),
        };
        match response {
            Ok(response) => {
                let status = response.status();
                let mut bytes = Vec::new();
                response
                    .into_reader()
                    .read_to_end(&mut bytes)
                    .map_err(|error| {
                        UnityCatalogApiError::new(0, "UNAVAILABLE", error.to_string())
                    })?;
                Ok((status, bytes))
            }
            Err(ureq::Error::Status(status, response)) => {
                let mut bytes = Vec::new();
                let _ = response.into_reader().read_to_end(&mut bytes);
                Ok((status, bytes))
            }
            Err(error) => Err(UnityCatalogApiError::new(
                0,
                "UNAVAILABLE",
                error.to_string(),
            )),
        }
    }
}

pub struct UnityCatalogClient<T: Transport> {
    uri: String,
    token: Option<String>,
    transport: T,
}

impl UnityCatalogClient<UreqTransport> {
    pub fn new(uri: &str, token: Option<String>) -> Self {
        Self {
            uri: uri.trim_end_matches('/').to_string(),
            token,
            transport: UreqTransport,
        }
    }
}

impl<T: Transport> UnityCatalogClient<T> {
    pub fn with_transport(uri: &str, token: Option<String>, transport: T) -> Self {
        Self {
            uri: uri.trim_end_matches('/').to_string(),
            token,
            transport,
        }
    }

    pub fn request(
        &self,
        method: &str,
        path: &str,
        params: &[(&str, &str)],
        body: Option<&Value>,
        accept: &str,
    ) -> Result<Value, UnityCatalogApiError> {
        let query = if params.is_empty() {
            String::new()
        } else {
            format!(
                "?{}",
                params
                    .iter()
                    .map(|(key, value)| format!("{}={}", quote_plus(key), quote_plus(value)))
                    .collect::<Vec<_>>()
                    .join("&")
            )
        };
        let url = format!("{}{BASE_PATH}{}{query}", self.uri, encode_path(path));
        let mut headers = vec![("Accept".into(), accept.into())];
        let payload = body.map(|value| serde_json::to_vec(value).unwrap_or_default());
        if payload.is_some() {
            headers.push(("Content-Type".into(), "application/json".into()));
        }
        if let Some(token) = &self.token {
            headers.push(("Authorization".into(), format!("Bearer {token}")));
        }
        let (status, raw) = self
            .transport
            .request(method, &url, &headers, payload.as_deref())?;
        if status >= 400 {
            return Err(UnityCatalogApiError::from_response(status, &raw));
        }
        if raw.is_empty() {
            return Ok(Value::Null);
        }
        serde_json::from_slice(&raw)
            .map_err(|error| UnityCatalogApiError::new(status, "UNKNOWN", error.to_string()))
    }

    pub fn metastore_id(&self) -> Result<String, UnityCatalogApiError> {
        let summary = self.request("GET", "/metastore_summary", &[], None, "application/json")?;
        Ok(summary
            .get("metastore_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string())
    }

    pub fn create_catalog(&self, payload: &Value) -> Result<Value, UnityCatalogApiError> {
        self.request("POST", "/catalogs", &[], Some(payload), "application/json")
    }

    pub fn create_schema(&self, payload: &Value) -> Result<Value, UnityCatalogApiError> {
        self.request("POST", "/schemas", &[], Some(payload), "application/json")
    }

    pub fn create_table(&self, payload: &Value) -> Result<Value, UnityCatalogApiError> {
        self.request("POST", "/tables", &[], Some(payload), "application/json")
    }

    pub fn delete_table(&self, full_name: &str) -> Result<Value, UnityCatalogApiError> {
        self.request(
            "DELETE",
            &format!("/tables/{full_name}"),
            &[],
            None,
            "application/json",
        )
    }

    pub fn delete_schema(
        &self,
        catalog: &str,
        schema: &str,
    ) -> Result<Value, UnityCatalogApiError> {
        self.request(
            "DELETE",
            &format!("/schemas/{catalog}.{schema}"),
            &[],
            None,
            "application/json",
        )
    }

    pub fn delete_catalog(&self, catalog: &str) -> Result<Value, UnityCatalogApiError> {
        self.request(
            "DELETE",
            &format!("/catalogs/{catalog}"),
            &[],
            None,
            "application/json",
        )
    }
}

pub fn deploy_bundle<T: Transport>(
    client: &UnityCatalogClient<T>,
    bundle: &Value,
) -> Result<Value, UnityCatalogApiError> {
    validate_deploy_bundle(bundle)?;
    let mut created = serde_json::Map::new();
    let mut catalog_created = false;
    let mut schema_created = false;
    let mut created_tables = Vec::new();
    let outcome = (|| {
        if let Some(catalog) = bundle.get("catalog").filter(|value| !value.is_null()) {
            created.insert("catalog".into(), client.create_catalog(catalog)?);
            catalog_created = true;
        }
        if let Some(schema) = bundle.get("schema").filter(|value| !value.is_null()) {
            created.insert("schema".into(), client.create_schema(schema)?);
            schema_created = true;
        }
        let mut tables = Vec::new();
        for table in bundle
            .get("tables")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            let full_name = table_full_name(&table);
            tables.push(client.create_table(&table)?);
            created_tables.push(full_name);
        }
        created.insert("tables".into(), Value::Array(tables));
        Ok::<(), UnityCatalogApiError>(())
    })();
    if let Err(error) = outcome {
        return Err(rollback_created(
            client,
            bundle,
            catalog_created,
            schema_created,
            &created_tables,
            error,
        ));
    }
    Ok(Value::Object(created))
}

fn validate_deploy_bundle(bundle: &Value) -> Result<(), UnityCatalogApiError> {
    for table in bundle
        .get("tables")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let name = table.get("name").and_then(Value::as_str).unwrap_or("");
        if table.get("table_type").and_then(Value::as_str) == Some("EXTERNAL")
            && table
                .get("storage_location")
                .and_then(Value::as_str)
                .unwrap_or("")
                .is_empty()
        {
            return Err(UnityCatalogApiError::new(
                0,
                "INVALID_PARAMETER_VALUE",
                format!(
                    "EXTERNAL table {name:?} has no storage_location; Unity Catalog OSS EXTERNAL tables require --storage-location"
                ),
            ));
        }
        if table.get("table_type").and_then(Value::as_str) == Some("METRIC_VIEW") {
            let dependencies = table
                .pointer("/view_dependencies/dependencies")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            if dependencies.is_empty() {
                return Err(UnityCatalogApiError::new(
                    0,
                    "INVALID_PARAMETER_VALUE",
                    format!(
                        "METRIC_VIEW {name:?} needs at least one view_dependencies entry with a catalog.schema.table name"
                    ),
                ));
            }
            for dependency in dependencies {
                let full_name = dependency
                    .pointer("/table/table_full_name")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                if !is_three_part_name(full_name) {
                    return Err(UnityCatalogApiError::new(
                        0,
                        "INVALID_PARAMETER_VALUE",
                        format!(
                            "METRIC_VIEW {name:?} dependency {full_name:?} must be a three-part catalog.schema.table name"
                        ),
                    ));
                }
            }
        }
    }
    Ok(())
}

fn table_full_name(table: &Value) -> String {
    format!(
        "{}.{}.{}",
        table
            .get("catalog_name")
            .and_then(Value::as_str)
            .unwrap_or(""),
        table
            .get("schema_name")
            .and_then(Value::as_str)
            .unwrap_or(""),
        table.get("name").and_then(Value::as_str).unwrap_or("")
    )
}

fn segment(value: &str) -> String {
    utf8_percent_encode(value, PATH_SEGMENT).to_string()
}

fn encode_path(path: &str) -> String {
    path.split('/')
        .map(|part| {
            if part.is_empty() {
                String::new()
            } else {
                segment(part)
            }
        })
        .collect::<Vec<_>>()
        .join("/")
}

fn quote_plus(value: &str) -> String {
    utf8_percent_encode(value, PATH_SEGMENT)
        .to_string()
        .replace("%20", "+")
}

fn rollback_created<T: Transport>(
    client: &UnityCatalogClient<T>,
    bundle: &Value,
    catalog_created: bool,
    schema_created: bool,
    created_tables: &[String],
    original: UnityCatalogApiError,
) -> UnityCatalogApiError {
    let mut rollback_errors = Vec::new();
    for full_name in created_tables.iter().rev() {
        if full_name.is_empty() {
            continue;
        }
        if let Err(error) = client.delete_table(full_name) {
            rollback_errors.push(format!("delete table {full_name}: {}", error.message));
        }
    }
    if schema_created {
        let catalog = bundle
            .pointer("/schema/catalog_name")
            .and_then(Value::as_str)
            .unwrap_or("");
        let schema = bundle
            .pointer("/schema/name")
            .and_then(Value::as_str)
            .unwrap_or("");
        if !catalog.is_empty() && !schema.is_empty() {
            if let Err(error) = client.delete_schema(catalog, schema) {
                rollback_errors.push(format!(
                    "delete schema {catalog}.{schema}: {}",
                    error.message
                ));
            }
        }
    }
    if catalog_created {
        let catalog = bundle
            .pointer("/catalog/name")
            .and_then(Value::as_str)
            .unwrap_or("");
        if !catalog.is_empty() {
            if let Err(error) = client.delete_catalog(catalog) {
                rollback_errors.push(format!("delete catalog {catalog}: {}", error.message));
            }
        }
    }
    if rollback_errors.is_empty() {
        original
    } else {
        UnityCatalogApiError::new(
            original.status,
            original.error_code,
            format!(
                "{}; rollback also failed: {}",
                original.message,
                rollback_errors.join("; ")
            ),
        )
    }
}
