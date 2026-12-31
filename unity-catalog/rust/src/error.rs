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

use std::fmt;

use serde_json::Value;

#[derive(Debug)]
pub struct ConversionError(pub String);

impl fmt::Display for ConversionError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ConversionError {}

impl From<std::io::Error> for ConversionError {
    fn from(value: std::io::Error) -> Self {
        Self(value.to_string())
    }
}

impl From<UnityCatalogApiError> for ConversionError {
    fn from(value: UnityCatalogApiError) -> Self {
        Self(value.to_string())
    }
}

#[derive(Debug, Clone)]
pub struct UnityCatalogApiError {
    pub status: u16,
    pub error_code: String,
    pub message: String,
}

impl UnityCatalogApiError {
    pub fn new(status: u16, error_code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            status,
            error_code: error_code.into(),
            message: message.into(),
        }
    }

    pub fn from_response(status: u16, raw: &[u8]) -> Self {
        let parsed = serde_json::from_slice::<Value>(raw).ok();
        let error_code = parsed
            .as_ref()
            .and_then(|body| body.get("error_code"))
            .and_then(Value::as_str)
            .unwrap_or("UNKNOWN")
            .to_string();
        let message = parsed
            .as_ref()
            .and_then(|body| body.get("message"))
            .and_then(Value::as_str)
            .map(str::to_string)
            .unwrap_or_else(|| String::from_utf8_lossy(raw).into_owned());
        Self {
            status,
            error_code,
            message,
        }
    }
}

impl fmt::Display for UnityCatalogApiError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} {}: {}", self.status, self.error_code, self.message)
    }
}

impl std::error::Error for UnityCatalogApiError {}

#[derive(Debug, Clone)]
pub struct Warning {
    pub code: String,
    pub message: String,
    pub path: String,
}

impl fmt::Display for Warning {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.path.is_empty() {
            write!(f, "{}: {}", self.code, self.message)
        } else {
            write!(f, "{}: {}: {}", self.code, self.path, self.message)
        }
    }
}

#[derive(Debug, Default)]
pub struct Warnings(pub Vec<Warning>);

impl Warnings {
    pub fn warn(&mut self, code: &str, message: &str, path: &str) {
        self.0.push(Warning {
            code: code.to_string(),
            message: message.to_string(),
            path: path.to_string(),
        });
    }
}
