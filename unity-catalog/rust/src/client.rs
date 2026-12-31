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

use crate::error::ConversionError;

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
    ) -> Result<(u16, Vec<u8>), ConversionError>;
}

pub struct UreqTransport;

impl Transport for UreqTransport {
    fn request(
        &self,
        method: &str,
        url: &str,
        headers: &[(String, String)],
        body: Option<&[u8]>,
    ) -> Result<(u16, Vec<u8>), ConversionError> {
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
                    .map_err(|error| ConversionError(error.to_string()))?;
                Ok((status, bytes))
            }
            Err(ureq::Error::Status(status, response)) => {
                let mut bytes = Vec::new();
                let _ = response.into_reader().read_to_end(&mut bytes);
                Ok((status, bytes))
            }
            Err(error) => Err(ConversionError(error.to_string())),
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
    ) -> Result<Value, ConversionError> {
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
            return Err(ConversionError(format!("{status} request failed")));
        }
        if raw.is_empty() {
            return Ok(Value::Null);
        }
        serde_json::from_slice(&raw).map_err(|error| ConversionError(error.to_string()))
    }
}

pub fn deploy_bundle<T: Transport>(
    client: &UnityCatalogClient<T>,
    bundle: &Value,
) -> Result<(), ConversionError> {
    let mut catalog_created = false;
    let mut schema_created = false;
    let created = (|| {
        if let Some(catalog) = bundle.get("catalog") {
            client.request("POST", "/catalogs", &[], Some(catalog), "application/json")?;
            catalog_created = true;
        }
        if let Some(schema) = bundle.get("schema") {
            client.request("POST", "/schemas", &[], Some(schema), "application/json")?;
            schema_created = true;
        }
        for table in bundle
            .get("tables")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            client.request("POST", "/tables", &[], Some(&table), "application/json")?;
        }
        Ok::<(), ConversionError>(())
    })();
    if let Err(error) = created {
        rollback_catalog(client, bundle, catalog_created, schema_created)?;
        return Err(error);
    }
    Ok(())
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

fn rollback_catalog<T: Transport>(
    client: &UnityCatalogClient<T>,
    bundle: &Value,
    catalog_created: bool,
    schema_created: bool,
) -> Result<(), ConversionError> {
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
            client.request(
                "DELETE",
                &format!("/schemas/{catalog}.{schema}"),
                &[],
                None,
                "application/json",
            )?;
        }
    }
    if catalog_created {
        let catalog = bundle
            .pointer("/catalog/name")
            .and_then(Value::as_str)
            .unwrap_or("");
        if !catalog.is_empty() {
            client.request(
                "DELETE",
                &format!("/catalogs/{catalog}"),
                &[],
                None,
                "application/json",
            )?;
        }
    }
    Ok(())
}
