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

use serde_json::Value;

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../fixtures")
}

fn repo() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..")
}

#[test]
fn python_and_rust_match_every_shared_case() {
    let python = python_binary();
    let rust = rust_binary();
    let cases = load_cases();
    let server = MockServer::start();
    let root = std::env::temp_dir().join(format!("ossie-uc-parity-{}", std::process::id()));
    let _ = fs::remove_dir_all(&root);
    fs::create_dir_all(&root).unwrap();
    let mut outputs: BTreeMap<String, BTreeMap<String, PathBuf>> = BTreeMap::new();
    outputs.insert("python".into(), BTreeMap::new());
    outputs.insert("rust".into(), BTreeMap::new());

    for case in &cases {
        for (language, binary) in [("python", &python), ("rust", &rust)] {
            let work = root.join(language).join(case.id.as_str());
            fs::create_dir_all(&work).unwrap();
            server.set_language(language);
            server.reset_pages();
            let (code, output) = run_case(binary, case, &work, &outputs[language], &server);
            let expected = case.exit_code.unwrap_or(0);
            assert_eq!(code, expected, "{language} {} exited {code}", case.id);
            if let Some(output) = output {
                outputs
                    .get_mut(language)
                    .unwrap()
                    .insert(case.id.clone(), output);
            }
        }
        assert_same(
            case,
            outputs["python"].get(&case.id),
            outputs["rust"].get(&case.id),
        );
        if case.command == "deploy" || case.command == "pull" {
            assert_eq!(server.python_log(), server.rust_log(), "{}", case.id);
            server.clear_logs();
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
    model: Option<String>,
    ontology: Option<String>,
    mapping: Option<String>,
    output_kind: Option<String>,
    storage_location: Option<String>,
    publish: bool,
    domain: Option<String>,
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
            model: item
                .get("model")
                .and_then(Value::as_str)
                .map(str::to_string),
            ontology: item
                .get("ontology")
                .and_then(Value::as_str)
                .map(str::to_string),
            mapping: item
                .get("mapping")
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
            publish: item
                .get("publish")
                .and_then(Value::as_bool)
                .unwrap_or(false),
            domain: item
                .get("domain")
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
    for (flag, value) in [
        ("--model", &case.model),
        ("--ontology", &case.ontology),
        ("--mapping", &case.mapping),
    ] {
        if let Some(value) = value {
            command.arg(flag).arg(fixtures().join(value));
        }
    }
    if let Some(location) = &case.storage_location {
        command.arg("--storage-location").arg(location);
    }
    if case.publish {
        command.arg("--publish");
    }
    if case.command == "deploy" || case.command == "pull" {
        command.arg("--uri").arg(server.uri());
    }
    if let Some(domain) = &case.domain {
        command.arg("--domain").arg(domain);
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

fn assert_same(case: &Case, python_out: Option<&PathBuf>, rust_out: Option<&PathBuf>) {
    if case.exit_code.unwrap_or(0) != 0 || case.command == "deploy" {
        return;
    }
    let python_out = python_out.unwrap();
    let rust_out = rust_out.unwrap();
    if case.output_kind.as_deref() == Some("directory") {
        let python_files = tree(python_out);
        let rust_files = tree(rust_out);
        assert_eq!(python_files, rust_files, "{}", case.id);
        for relative in python_files {
            let left = fs::read(python_out.join(&relative)).unwrap();
            let right = fs::read(rust_out.join(&relative)).unwrap();
            assert_eq!(left, right, "{} differs at {relative}", case.id);
        }
    } else {
        assert_eq!(
            fs::read(python_out).unwrap(),
            fs::read(rust_out).unwrap(),
            "{}",
            case.id
        );
    }
}

fn tree(root: &Path) -> Vec<String> {
    let mut files = Vec::new();
    collect(root, root, &mut files);
    files.sort();
    files
}

fn collect(root: &Path, current: &Path, files: &mut Vec<String>) {
    for entry in fs::read_dir(current).unwrap() {
        let path = entry.unwrap().path();
        if path.is_dir() {
            collect(root, &path, files);
        } else {
            files.push(
                path.strip_prefix(root)
                    .unwrap()
                    .to_string_lossy()
                    .into_owned(),
            );
        }
    }
}

fn python_binary() -> PathBuf {
    if let Ok(configured) = std::env::var("OSSIE_UNITY_CATALOG_PY") {
        return PathBuf::from(configured);
    }
    let local = repo().join("unity-catalog/python/.venv/bin/ossie-unity-catalog");
    if local.is_file() {
        return local;
    }
    if let Ok(path) = which("ossie-unity-catalog") {
        return path;
    }
    panic!("ossie-unity-catalog is not installed");
}

fn rust_binary() -> PathBuf {
    if let Ok(configured) = std::env::var("OSSIE_UNITY_CATALOG_RS") {
        let path = PathBuf::from(configured);
        if path.is_file() {
            return path;
        }
    }
    let debug =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("target/debug/ossie-unity-catalog-rs");
    if debug.is_file() {
        return debug;
    }
    PathBuf::from(env!("CARGO_BIN_EXE_ossie-unity-catalog-rs"))
}

fn which(name: &str) -> Result<PathBuf, ()> {
    let path = std::env::var_os("PATH").ok_or(())?;
    for dir in std::env::split_paths(&path) {
        let candidate = dir.join(name);
        if candidate.is_file() {
            return Ok(candidate);
        }
    }
    Err(())
}

struct MockServer {
    uri: String,
    language: Arc<Mutex<String>>,
    python_log: Arc<Mutex<Vec<Value>>>,
    rust_log: Arc<Mutex<Vec<Value>>>,
    pages: Arc<Mutex<u32>>,
}

impl MockServer {
    fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let uri = format!("http://{}", listener.local_addr().unwrap());
        let language = Arc::new(Mutex::new("python".to_string()));
        let python_log = Arc::new(Mutex::new(Vec::new()));
        let rust_log = Arc::new(Mutex::new(Vec::new()));
        let pages = Arc::new(Mutex::new(0_u32));
        let language_thread = language.clone();
        let python_thread = python_log.clone();
        let rust_thread = rust_log.clone();
        let pages_thread = pages.clone();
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
                let record = serde_json::json!({
                    "method": method,
                    "path": path,
                    "query": query,
                    "body": parsed_body,
                });
                if language_thread.lock().unwrap().as_str() == "rust" {
                    rust_thread.lock().unwrap().push(record);
                } else {
                    python_thread.lock().unwrap().push(record);
                }
                let (status, payload, content_type) =
                    respond(&method, path, &parsed_body, &pages_thread);
                let response = format!(
                    "HTTP/1.1 {status} OK\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    payload.len()
                );
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.write_all(&payload);
            }
        });
        Self {
            uri,
            language,
            python_log,
            rust_log,
            pages,
        }
    }

    fn reset_pages(&self) {
        *self.pages.lock().unwrap() = 0;
    }

    fn uri(&self) -> &str {
        &self.uri
    }

    fn set_language(&self, language: &str) {
        *self.language.lock().unwrap() = language.to_string();
    }

    fn python_log(&self) -> Vec<Value> {
        self.python_log.lock().unwrap().clone()
    }

    fn rust_log(&self) -> Vec<Value> {
        self.rust_log.lock().unwrap().clone()
    }

    fn clear_logs(&self) {
        self.python_log.lock().unwrap().clear();
        self.rust_log.lock().unwrap().clear();
    }
}

fn respond(
    method: &str,
    path: &str,
    body: &Value,
    pages: &Mutex<u32>,
) -> (u16, Vec<u8>, &'static str) {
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
    if method == "DELETE" && (path.contains("/schemas/") || path.contains("/catalogs/")) {
        return json_response(serde_json::json!({"ok": true}));
    }
    if path.ends_with("/knowledge/export") {
        let turtle =
            "@prefix uc: <https://unitycatalog.io/ns/knowledge#> .\n[] a uc:ExportPage .\n";
        return (200, turtle.as_bytes().to_vec(), "text/turtle");
    }
    if path.ends_with("/knowledge/pages") && method == "POST" {
        let mut count = pages.lock().unwrap();
        *count += 1;
        let mut response = body.clone();
        if let Some(object) = response.as_object_mut() {
            object.insert(
                "name".into(),
                Value::String(format!("pages/server-{count}")),
            );
        }
        return json_response(response);
    }
    if path.ends_with("/knowledge/sources") && method == "POST" {
        return json_response(serde_json::json!({"name": "sources/src-1"}));
    }
    if path.ends_with("/runs") && method == "POST" {
        return json_response(serde_json::json!({"run_id": "1"}));
    }
    if path.ends_with("/finish") {
        return json_response(serde_json::json!({"run_id": "1", "state": "FINISHED"}));
    }
    if path.ends_with("/merge") {
        return json_response(
            serde_json::json!({"results": body.get("items").and_then(Value::as_array).map(|items| items.iter().map(|_| serde_json::json!({"outcome": "CREATED"})).collect::<Vec<_>>()).unwrap_or_default()}),
        );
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
    }
    None
}
