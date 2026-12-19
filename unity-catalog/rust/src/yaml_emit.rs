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

use serde_json::Value;

pub fn dump_yaml(value: &Value) -> String {
    let mut out = emit(value, 0);
    while out.ends_with('\n') {
        out.pop();
    }
    out.push('\n');
    out
}

fn emit(value: &Value, indent: usize) -> String {
    let pad = " ".repeat(indent);
    match value {
        Value::Object(map) => {
            if map.is_empty() {
                return "{}\n".into();
            }
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut lines = String::new();
            for key in keys {
                let child = &map[key];
                let rendered = emit(child, indent + 2);
                if is_block(child) {
                    lines.push_str(&format!("{pad}{key}:\n{rendered}"));
                } else {
                    lines.push_str(&format!("{pad}{key}: {rendered}"));
                }
            }
            lines
        }
        Value::Array(items) => {
            if items.is_empty() {
                return "[]\n".into();
            }
            let mut lines = String::new();
            for item in items {
                let rendered = emit(item, indent + 2);
                if is_block(item) {
                    let mut parts = rendered.splitn(2, '\n');
                    let first = parts.next().unwrap_or("").trim_start();
                    lines.push_str(&format!("{pad}- {first}\n"));
                    if let Some(rest) = parts.next() {
                        if !rest.is_empty() {
                            lines.push_str(rest);
                            if !rest.ends_with('\n') {
                                lines.push('\n');
                            }
                        }
                    }
                } else {
                    lines.push_str(&format!("{pad}- {rendered}"));
                }
            }
            lines
        }
        _ => format!("{}\n", scalar(value)),
    }
}

fn is_block(value: &Value) -> bool {
    matches!(value, Value::Object(map) if !map.is_empty())
        || matches!(value, Value::Array(items) if !items.is_empty())
}

fn scalar(value: &Value) -> String {
    match value {
        Value::Null => "null".into(),
        Value::Bool(flag) => {
            if *flag {
                "true".into()
            } else {
                "false".into()
            }
        }
        Value::Number(number) => number.to_string(),
        Value::String(text) => quote(text),
        other => quote(&other.to_string()),
    }
}

fn quote(text: &str) -> String {
    let special = text.is_empty()
        || text.starts_with('-')
        || text.starts_with('?')
        || text.chars().any(|ch| ":#{}[],&*!|>'\"%@`\n".contains(ch));
    if special {
        let escaped = text
            .replace('\\', "\\\\")
            .replace('"', "\\\"")
            .replace('\n', "\\n");
        format!("\"{escaped}\"")
    } else {
        text.to_string()
    }
}
