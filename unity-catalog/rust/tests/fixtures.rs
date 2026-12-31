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

use std::collections::BTreeMap;
use std::fs;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, Mutex};
use std::thread;

use ossie_unity_catalog::validate::validate_bundle;
use serde_json::Value;

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures")
}

#[test]
fn shared_cases_convert_reverse_and_deploy() {
    let rust = rust_binary();
    let cases = load_cases();
    let server = MockServer::start();
    let root = std::env::temp_dir().join(format!("ossie-uc-fixtures-{}", std::process::id()));
    let _ = fs::remove_dir_all(&root);
    fs::create_dir_all(&root).unwrap();
    let mut outputs: BTreeMap<String, PathBuf> = BTreeMap::new();

    for case in &cases {
        let work = root.join(case.id.as_str());
        fs::create_dir_all(&work).unwrap();
        let (code, output) = run_case(&rust, case, &work, &outputs, &server);
        let expected = case.exit_code.unwrap_or(0);
        assert_eq!(code, expected, "{} exited {code}", case.id);
        if expected == 0 {
            if let Some(output) = output.clone() {
                if case.command == "to-unity-catalog" {
                    let bundle: Value = serde_json::from_str(
                        &fs::read_to_string(output.join("bundle.json")).unwrap(),
                    )
                    .unwrap();
                    validate_bundle(&bundle).unwrap();
                    assert!(output.join("catalog.json").is_file(), "{}", case.id);
                    assert!(output.join("schema.json").is_file(), "{}", case.id);
                }
                if case.command == "from-unity-catalog" {
                    let text = fs::read_to_string(&output).unwrap();
                    assert!(!text.trim().is_empty(), "{}", case.id);
                    let document: Value = serde_yaml_ng::from_str(&text).unwrap();
                    assert!(document.get("datasets").is_some(), "{}", case.id);
                }
                outputs.insert(case.id.clone(), output);
            }
            if case.command == "deploy" {
                let log = server.log();
                assert!(
                    log.iter()
                        .any(|entry| entry["path"].as_str().unwrap_or("").ends_with("/catalogs")),
                    "{}",
                    case.id
                );
                assert!(
                    log.iter()
                        .any(|entry| entry["path"].as_str().unwrap_or("").ends_with("/tables")),
                    "{}",
                    case.id
                );
                server.clear_log();
            }
        }
    }
    let _ = fs::remove_dir_all(&root);
}

struct Case {
    id: String,
    command: String,
    input: Option<String>,
    input_from: Option<String>,
    input_file: Option<String>,
    output_kind: Option<String>,
    storage_location: Option<String>,
    source_mode: Option<String>,
    exit_code: Option<i32>,
}

fn load_cases() -> Vec<Case> {
    let text = fs::read_to_string(fixtures().join("cases.yaml")).unwrap();
    let document: Value = serde_yaml_ng::from_str(&text).unwrap();
    document["cases"]
        .as_array()
        .unwrap()
        .iter()
        .map(|item| Case {
            id: item["id"].as_str().unwrap().to_string(),
            command: item["command"].as_str().unwrap().to_string(),
            input: item
                .get("input")
                .and_then(Value::as_str)
                .map(str::to_string),
            input_from: item
                .get("input_from")
                .and_then(Value::as_str)
                .map(str::to_string),
            input_file: item
                .get("input_file")
                .and_then(Value::as_str)
                .map(str::to_string),
            output_kind: item
                .get("output_kind")
                .and_then(Value::as_str)
                .map(str::to_string),
            storage_location: item
                .get("storage_location")
                .and_then(Value::as_str)
                .map(str::to_string),
            source_mode: item
                .get("source_mode")
                .and_then(Value::as_str)
                .map(str::to_string),
            exit_code: item
                .get("exit_code")
                .and_then(Value::as_i64)
                .map(|value| value as i32),
        })
        .collect()
}

fn run_case(
    binary: &Path,
    case: &Case,
    work: &Path,
    previous: &BTreeMap<String, PathBuf>,
    server: &MockServer,
) -> (i32, Option<PathBuf>) {
    let mut command = Command::new(binary);
    command.arg(&case.command);
    let output = match case.output_kind.as_deref() {
        Some("directory") => Some(work.join("out")),
        Some("file") => Some(work.join("out.txt")),
        _ => None,
    };
    if let Some(source) = input_path(case, previous) {
        command.arg("-i").arg(source);
    }
    if let Some(output) = &output {
        command.arg("-o").arg(output);
    }
    if let Some(location) = &case.storage_location {
        command.arg("--storage-location").arg(location);
    }
    if let Some(source_mode) = &case.source_mode {
        command.arg("--source-mode").arg(source_mode);
    }
    if case.command == "deploy" {
        command.arg("--uri").arg(server.uri());
    }
    let status = command.status().unwrap();
    (status.code().unwrap_or(1), output)
}

fn input_path(case: &Case, previous: &BTreeMap<String, PathBuf>) -> Option<PathBuf> {
    if let Some(input) = &case.input {
        return Some(fixtures().join(input));
    }
    if let Some(previous_id) = &case.input_from {
        let source = previous.get(previous_id).unwrap().clone();
        if let Some(file) = &case.input_file {
            return Some(source.join(file));
        }
        return Some(source);
    }
    None
}

fn rust_binary() -> PathBuf {
    if let Ok(configured) = std::env::var("OSSIE_UNITY_CATALOG_RS") {
        let path = PathBuf::from(configured);
        if path.is_file() {
            return path;
        }
    }
    PathBuf::from(env!("CARGO_BIN_EXE_ossie-unity-catalog-rs"))
}

struct MockServer {
    uri: String,
    log: Arc<Mutex<Vec<Value>>>,
}

impl MockServer {
    fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let uri = format!("http://{}", listener.local_addr().unwrap());
        let log = Arc::new(Mutex::new(Vec::new()));
        let log_thread = log.clone();
        thread::spawn(move || {
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut buffer = Vec::new();
                let mut chunk = [0_u8; 1024];
                loop {
                    let read = stream.read(&mut chunk).unwrap_or(0);
                    if read == 0 {
                        break;
                    }
                    buffer.extend_from_slice(&chunk[..read]);
                    if buffer.windows(4).any(|window| window == b"\r\n\r\n") {
                        break;
                    }
                }
                let text = String::from_utf8_lossy(&buffer);
                let header_end = text.find("\r\n\r\n").unwrap_or(text.len());
                let headers = &text[..header_end];
                let mut lines = headers.split("\r\n");
                let request_line = lines.next().unwrap_or("");
                let mut parts = request_line.split_whitespace();
                let method = parts.next().unwrap_or("GET").to_string();
                let target = parts.next().unwrap_or("/").to_string();
                let content_length = headers
                    .lines()
                    .find_map(|line| {
                        line.to_ascii_lowercase()
                            .strip_prefix("content-length:")
                            .map(|value| value.trim().parse::<usize>().unwrap_or(0))
                    })
                    .unwrap_or(0);
                let mut body = buffer[header_end + 4..].to_vec();
                while body.len() < content_length {
                    let read = stream.read(&mut chunk).unwrap_or(0);
                    if read == 0 {
                        break;
                    }
                    body.extend_from_slice(&chunk[..read]);
                }
                body.truncate(content_length);
                let parsed_body = if body.is_empty() {
                    Value::Null
                } else {
                    serde_json::from_slice(&body).unwrap_or(Value::Null)
                };
                let (path, query) = target.split_once('?').unwrap_or((target.as_str(), ""));
                log_thread.lock().unwrap().push(serde_json::json!({
                    "method": method,
                    "path": path,
                    "query": query,
                    "body": parsed_body,
                }));
                let (status, payload, content_type) = respond(&method, path, &parsed_body);
                let response = format!(
                    "HTTP/1.1 {status} OK\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    payload.len()
                );
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.write_all(&payload);
            }
        });
        Self { uri, log }
    }

    fn uri(&self) -> &str {
        &self.uri
    }

    fn log(&self) -> Vec<Value> {
        self.log.lock().unwrap().clone()
    }

    fn clear_log(&self) {
        self.log.lock().unwrap().clear();
    }
}

fn respond(method: &str, path: &str, body: &Value) -> (u16, Vec<u8>, &'static str) {
    if path.ends_with("/metastore_summary") {
        return json_response(serde_json::json!({"metastore_id": "meta-1"}));
    }
    if path.ends_with("/tables") && method == "POST" {
        if let Some(problem) = table_problem(body) {
            return json_response(serde_json::json!({
                "error_code": "INVALID_PARAMETER_VALUE",
                "message": problem,
            }));
        }
    }
    if method == "DELETE"
        && (path.contains("/schemas/") || path.contains("/catalogs/") || path.contains("/tables/"))
    {
        return json_response(serde_json::json!({"ok": true}));
    }
    if body.is_null() {
        json_response(serde_json::json!({"ok": true}))
    } else {
        json_response(body.clone())
    }
}

fn json_response(value: Value) -> (u16, Vec<u8>, &'static str) {
    (200, serde_json::to_vec(&value).unwrap(), "application/json")
}

fn table_problem(payload: &Value) -> Option<String> {
    for column in payload
        .get("columns")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let parsed: Value =
            serde_json::from_str(column["type_json"].as_str().unwrap_or("")).unwrap_or(Value::Null);
        if parsed.get("name") != column.get("name")
            || parsed.get("nullable") != column.get("nullable")
            || parsed.get("metadata") != Some(&serde_json::json!({}))
            || parsed.get("type").is_none()
        {
            return Some(format!(
                "invalid type_json for {}",
                column["name"].as_str().unwrap_or("")
            ));
        }
    }
    if payload.get("table_type").and_then(Value::as_str) == Some("METRIC_VIEW") {
        let dependencies = payload
            .pointer("/view_dependencies/dependencies")
            .and_then(Value::as_array)
            .map(Vec::len)
            .unwrap_or(0);
        if dependencies == 0 {
            return Some("metric view is missing view_dependencies".into());
        }
        for dependency in payload
            .pointer("/view_dependencies/dependencies")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            let full_name = dependency
                .pointer("/table/table_full_name")
                .and_then(Value::as_str)
                .unwrap_or("");
            if full_name.split('.').count() != 3 {
                return Some(format!(
                    "metric view dependency {full_name:?} is not a catalog.schema.table name"
                ));
            }
        }
    }
    if payload.get("table_type").and_then(Value::as_str) == Some("EXTERNAL")
        && payload
            .get("storage_location")
            .and_then(Value::as_str)
            .unwrap_or("")
            .is_empty()
    {
        return Some("EXTERNAL table is missing storage_location".into());
    }
    None
}
