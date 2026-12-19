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
                let rendered_key = key_text(key);
                if is_block(child) {
                    lines.push_str(&format!("{pad}{rendered_key}:\n{rendered}"));
                } else {
                    lines.push_str(&format!("{pad}{rendered_key}: {rendered}"));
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

fn key_text(key: &str) -> String {
    quote(key)
}

fn quote(text: &str) -> String {
    if needs_quotes(text) {
        quote_scalar(text)
    } else {
        text.to_string()
    }
}

fn is_null_word(text: &str) -> bool {
    matches!(text, "~" | "null" | "Null" | "NULL")
}

fn is_bool_word(text: &str) -> bool {
    matches!(
        text,
        "true"
            | "True"
            | "TRUE"
            | "false"
            | "False"
            | "FALSE"
            | "yes"
            | "Yes"
            | "YES"
            | "no"
            | "No"
            | "NO"
            | "on"
            | "On"
            | "ON"
            | "off"
            | "Off"
            | "OFF"
            | "y"
            | "Y"
            | "n"
            | "N"
    )
}

fn digits_with(text: &str, extra: impl Fn(char) -> bool) -> bool {
    !text.is_empty() && text.chars().all(|ch| ch.is_ascii_digit() || extra(ch))
}

/// Mirrors the Python pattern
/// [-+]?(\.[0-9]+|[0-9][0-9_,]*(\.[0-9_,]*)?)([eE][-+]?[0-9]+)?
/// | [-+]?0[xX][0-9a-fA-F_]+ | [-+]?0[oO][0-7_]+ | 0b[01_]+
/// | [-+]?\.([iI][nN][fF]|[nN][aA][nN])
fn is_number(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    let unsigned = lower.strip_prefix(['-', '+']).unwrap_or(&lower);
    if let Some(rest) = unsigned.strip_prefix("0x") {
        return digits_with(rest, |ch| ch.is_ascii_hexdigit() || ch == '_');
    }
    if let Some(rest) = unsigned.strip_prefix("0o") {
        return digits_with(rest, |ch| ('0'..='7').contains(&ch) || ch == '_');
    }
    if let Some(rest) = lower.strip_prefix("0b") {
        return digits_with(rest, |ch| ch == '0' || ch == '1' || ch == '_');
    }
    if let Some(rest) = unsigned.strip_prefix('.') {
        if matches!(rest, "inf" | "nan") {
            return true;
        }
    }
    let (mantissa, exponent) = match lower.split_once('e') {
        Some((mantissa, exponent)) => (mantissa, Some(exponent)),
        None => (lower.as_str(), None),
    };
    if let Some(exponent) = exponent {
        let exponent = exponent.strip_prefix(['-', '+']).unwrap_or(exponent);
        if !digits_with(exponent, |_| false) {
            return false;
        }
    }
    let mantissa = mantissa.strip_prefix(['-', '+']).unwrap_or(mantissa);
    if let Some(rest) = mantissa.strip_prefix('.') {
        return digits_with(rest, |_| false);
    }
    let mut chars = mantissa.chars();
    match chars.next() {
        Some(ch) if ch.is_ascii_digit() => {}
        _ => return false,
    }
    let rest: String = chars.collect();
    match rest.split_once('.') {
        Some((int_part, frac_part)) => {
            int_part
                .chars()
                .all(|ch| ch.is_ascii_digit() || ch == '_' || ch == ',')
                && frac_part
                    .chars()
                    .all(|ch| ch.is_ascii_digit() || ch == '_' || ch == ',')
        }
        None => rest
            .chars()
            .all(|ch| ch.is_ascii_digit() || ch == '_' || ch == ','),
    }
}

fn is_timestamp(text: &str) -> bool {
    let bytes = text.as_bytes();
    let digits = |slice: &str| !slice.is_empty() && slice.chars().all(|ch| ch.is_ascii_digit());
    let Some((year, rest)) = text.split_once('-') else {
        return false;
    };
    if year.len() != 4 || !digits(year) {
        return false;
    }
    let Some((month, rest)) = rest.split_once('-') else {
        return false;
    };
    if !(1..=2).contains(&month.len()) || !digits(month) {
        return false;
    }
    let day_len = rest.bytes().take_while(u8::is_ascii_digit).count();
    if !(1..=2).contains(&day_len) {
        return false;
    }
    let rest = &rest[day_len..];
    if rest.is_empty() {
        return true;
    }
    let Some(separator) = rest.chars().next() else {
        return true;
    };
    if !matches!(separator, 'T' | 't' | ' ') {
        return false;
    }
    let time = &rest[separator.len_utf8()..];
    let _ = bytes;
    let Some((hour, rest)) = time.split_once(':') else {
        return false;
    };
    if !(1..=2).contains(&hour.len()) || !digits(hour) {
        return false;
    }
    let minute_len = rest.bytes().take_while(u8::is_ascii_digit).count();
    if minute_len != 2 {
        return false;
    }
    let mut rest = &rest[minute_len..];
    if let Some(after) = rest.strip_prefix(':') {
        let second_len = after.bytes().take_while(u8::is_ascii_digit).count();
        if second_len != 2 {
            return false;
        }
        rest = &after[second_len..];
        if let Some(after) = rest.strip_prefix('.') {
            let frac_len = after.bytes().take_while(u8::is_ascii_digit).count();
            rest = &after[frac_len..];
        }
    }
    let rest = rest.trim_start_matches([' ', '\t']);
    if rest.is_empty() || rest == "Z" {
        return true;
    }
    let Some(offset) = rest.strip_prefix(['-', '+']) else {
        return false;
    };
    match offset.split_once(':') {
        Some((hours, minutes)) => {
            (1..=2).contains(&hours.len()) && digits(hours) && minutes.len() == 2 && digits(minutes)
        }
        None => ((1..=2).contains(&offset.len()) || offset.len() == 4) && digits(offset),
    }
}

fn looks_typed(text: &str) -> bool {
    is_null_word(text) || is_bool_word(text) || is_number(text) || is_timestamp(text)
}

fn control(ch: char) -> bool {
    matches!(
        ch,
        '\u{0}'..='\u{1f}' | '\u{7f}' | '\u{85}' | '\u{2028}' | '\u{2029}'
    )
}

pub fn needs_quotes(text: &str) -> bool {
    if text.is_empty() || text != text.trim() {
        return true;
    }
    let first = text.chars().next().unwrap_or(' ');
    if "-?:,[]{}#&*!|>'\"%@".contains(first) || first == BACKTICK {
        return true;
    }
    let chars: Vec<char> = text.chars().collect();
    for (index, ch) in chars.iter().enumerate() {
        if control(*ch) {
            return true;
        }
        if *ch == ':' && (index + 1 == chars.len() || chars[index + 1].is_whitespace()) {
            return true;
        }
        if (*ch == ' ' || *ch == '\t') && chars.get(index + 1) == Some(&'#') {
            return true;
        }
    }
    looks_typed(text)
}

const BACKTICK: char = '\u{60}';

pub fn quote_scalar(text: &str) -> String {
    let mut out = String::from("\"");
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            ch if control(ch) => out.push_str(&format!("\\x{:02x}", ch as u32)),
            ch => out.push(ch),
        }
    }
    out.push('"');
    out
}
