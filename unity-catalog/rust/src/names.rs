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

use crate::error::ConversionError;

const AGGREGATE_FUNCTIONS: &[&str] = &[
    "AGG",
    "ANY_VALUE",
    "APPROX_COUNT_DISTINCT",
    "AVG",
    "BIT_AND",
    "BIT_OR",
    "BIT_XOR",
    "BOOL_AND",
    "BOOL_OR",
    "COLLECT_LIST",
    "COLLECT_SET",
    "COUNT",
    "COUNT_IF",
    "FIRST",
    "LAST",
    "MAX",
    "MEDIAN",
    "MIN",
    "PERCENTILE",
    "STDDEV",
    "STDDEV_POP",
    "STDDEV_SAMP",
    "SUM",
    "VAR_POP",
    "VAR_SAMP",
    "VARIANCE",
];

const SQL_KEYWORDS: &[&str] = &[
    "ALL",
    "AND",
    "AS",
    "ASC",
    "BETWEEN",
    "BIGINT",
    "BOOLEAN",
    "BY",
    "CASE",
    "CAST",
    "DATE",
    "DAY",
    "DECIMAL",
    "DESC",
    "DISTINCT",
    "DOUBLE",
    "ELSE",
    "END",
    "ESCAPE",
    "EXISTS",
    "FALSE",
    "FILTER",
    "FIRST",
    "FLOAT",
    "FOR",
    "FROM",
    "HOUR",
    "IGNORE",
    "IN",
    "INT",
    "INTEGER",
    "INTERVAL",
    "IS",
    "LAST",
    "LIKE",
    "MINUTE",
    "MONTH",
    "NOT",
    "NULL",
    "NULLS",
    "OR",
    "ORDER",
    "OVER",
    "PARTITION",
    "RANGE",
    "RESPECT",
    "ROWS",
    "SECOND",
    "STRING",
    "THEN",
    "TIMESTAMP",
    "TRUE",
    "WHEN",
    "WHERE",
    "YEAR",
];

pub fn uc_ident(name: &str) -> Result<String, ConversionError> {
    // Match Python's re.sub(r"[^A-Za-z0-9_]+", "_", name): a run of invalid
    // characters becomes one underscore, and original underscores are kept.
    let mut ident = String::new();
    let mut in_invalid_run = false;
    for ch in name.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' {
            ident.push(ch);
            in_invalid_run = false;
        } else if !in_invalid_run {
            ident.push('_');
            in_invalid_run = true;
        }
    }
    ident = ident.trim_matches('_').to_string();
    if ident.is_empty() {
        return Err(ConversionError(format!(
            "cannot derive a Unity Catalog identifier from {name:?}"
        )));
    }
    if ident.chars().next().is_some_and(|ch| ch.is_ascii_digit()) {
        ident = format!("n_{ident}");
    }
    Ok(ident)
}

pub fn source_text(source: &Value) -> Result<String, ConversionError> {
    if let Some(text) = source.as_str() {
        if text.trim().is_empty() {
            return Err(ConversionError("dataset source is empty".into()));
        }
        return Ok(text.to_string());
    }
    let Some(object) = source.as_object() else {
        return Err(ConversionError(
            "dataset source must be a string or a table source object".into(),
        ));
    };
    let kind = object.get("kind").and_then(Value::as_str).unwrap_or("");
    if kind != "table" {
        return Err(ConversionError(format!(
            "dataset source kind {kind:?} is not supported; write the source as a string or a table source"
        )));
    }
    let Some(identifier) = object.get("identifier").and_then(Value::as_array) else {
        return Err(ConversionError(
            "table source needs a non-empty identifier list".into(),
        ));
    };
    if identifier.is_empty() {
        return Err(ConversionError(
            "table source needs a non-empty identifier list".into(),
        ));
    }
    let mut parts = Vec::new();
    for part in identifier {
        let Some(text) = part.as_str().filter(|value| !value.is_empty()) else {
            return Err(ConversionError(
                "table source identifier parts must be non-empty strings".into(),
            ));
        };
        parts.push(quote_source_part(text)?);
    }
    Ok(parts.join("."))
}

fn quote_source_part(part: &str) -> Result<String, ConversionError> {
    if !part.contains(['.', '"', '`', ' ']) {
        return Ok(part.to_string());
    }
    if !part.contains('"') {
        return Ok(format!("\"{part}\""));
    }
    if !part.contains('`') {
        return Ok(format!("`{part}`"));
    }
    Err(ConversionError(format!(
        "table source identifier part {part:?} cannot be quoted"
    )))
}

fn split_source_parts(source: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut current = String::new();
    let mut quote = None;
    for ch in source.chars() {
        if let Some(mark) = quote {
            if ch == mark {
                quote = None;
            } else {
                current.push(ch);
            }
            continue;
        }
        if ch == '`' || ch == '"' {
            quote = Some(ch);
            continue;
        }
        if ch == '.' {
            parts.push(current.trim().to_string());
            current.clear();
            continue;
        }
        current.push(ch);
    }
    parts.push(current.trim().to_string());
    parts
}

pub fn looks_like_sql(source: &str) -> bool {
    let trimmed = source.trim();
    let head = trimmed
        .split_whitespace()
        .next()
        .unwrap_or("")
        .to_uppercase();
    matches!(head.as_str(), "SELECT" | "WITH" | "VALUES") || trimmed.contains(' ')
}

pub fn qualify_source(
    source: &str,
    catalog: &str,
    schema: &str,
) -> Result<(String, String, String, bool), ConversionError> {
    let text = source.trim();
    if text.is_empty() {
        return Err(ConversionError("dataset source is empty".into()));
    }
    if looks_like_sql(text) {
        return Ok((catalog.into(), schema.into(), String::new(), true));
    }
    let parts = split_source_parts(text);
    match parts.len() {
        1 => Ok((catalog.into(), schema.into(), uc_ident(&parts[0])?, false)),
        2 => Ok((
            catalog.into(),
            uc_ident(&parts[0])?,
            uc_ident(&parts[1])?,
            false,
        )),
        3 => Ok((
            uc_ident(&parts[0])?,
            uc_ident(&parts[1])?,
            uc_ident(&parts[2])?,
            false,
        )),
        _ => Err(ConversionError(format!(
            "source {source:?} is not a 1- to 3-part name or a SQL query"
        ))),
    }
}

pub fn qualified_table_name(
    source: &str,
    catalog: &str,
    schema: &str,
) -> Result<String, ConversionError> {
    let (src_catalog, src_schema, src_table, is_sql) = qualify_source(source, catalog, schema)?;
    if is_sql || src_table.is_empty() {
        return Err(ConversionError(format!(
            "source {source:?} cannot be resolved to a catalog.schema.table name"
        )));
    }
    Ok(format!("{src_catalog}.{src_schema}.{src_table}"))
}

pub fn is_three_part_name(name: &str) -> bool {
    let parts: Vec<&str> = name.split('.').collect();
    parts.len() == 3 && parts.iter().all(|part| !part.is_empty())
}

pub fn synonyms_of(owner: &Value) -> Vec<String> {
    let Some(context) = owner.get("ai_context").and_then(Value::as_object) else {
        return Vec::new();
    };
    let mut seen = std::collections::BTreeSet::new();
    let mut result = Vec::new();
    if let Some(items) = context.get("synonyms").and_then(Value::as_array) {
        for item in items {
            let mut text = item
                .as_str()
                .unwrap_or(&item.to_string())
                .trim()
                .to_string();
            if text.is_empty() || !seen.insert(text.clone()) {
                continue;
            }
            if text.chars().count() > 200 {
                text = text.chars().take(200).collect();
            }
            result.push(text);
        }
    }
    result.sort();
    result.truncate(50);
    result
}

/// Why a SQL expression cannot be a Spark 4.2 metric-view measure.
///
/// Metric-view `expr` values must be aggregate expressions. Window functions
/// belong on the separate `window:` key, which this converter does not emit
/// for Ossie SQL, and a bare column outside every aggregate fails when the
/// view is queried with `GROUP BY`.
pub fn metric_view_measure_problem(expr: &str) -> Option<&'static str> {
    let tokens = sql_tokens(expr);
    if tokens.is_empty() {
        return Some("measure expression is empty");
    }
    if has_window_over(&tokens) {
        return Some("window functions are not valid Spark 4.2 metric view measures");
    }
    if has_unaggregated_column(&tokens) {
        return Some("measure references a column outside every aggregate");
    }
    if !has_aggregate_call(&tokens) {
        return Some("measure is not an aggregate expression");
    }
    None
}

pub fn spark_expression(owner: &Value) -> Option<(String, Option<String>)> {
    let expression = owner.get("expression")?;
    if let Some(sql) = expression.get("sql").and_then(Value::as_str) {
        if !sql.trim().is_empty() {
            return Some((sql.trim().to_string(), None));
        }
    }
    let entries = expression
        .get("nonportable_dialects")
        .and_then(Value::as_array)?;
    // Apache Spark 4.2 executes SPARK and ANSI_SQL. Do not treat DATABRICKS
    // expressions as Spark-runnable; Databricks SQL is a different dialect.
    for dialect in ["SPARK", "ANSI_SQL"] {
        for entry in entries {
            if entry.get("dialect").and_then(Value::as_str) != Some(dialect) {
                continue;
            }
            if let Some(text) = entry.get("expression").and_then(Value::as_str) {
                if !text.trim().is_empty() {
                    return Some((text.trim().to_string(), Some(dialect.to_string())));
                }
            }
        }
    }
    None
}

pub fn type_json(name: &str, type_name: &str, type_text: &str) -> String {
    let spark_type = if type_name == "LONG" {
        "long"
    } else {
        type_text
    };
    format!(
        "{{\"metadata\":{{}},\"name\":{},\"nullable\":true,\"type\":{}}}",
        serde_json::to_string(name).unwrap_or_else(|_| "\"\"".into()),
        serde_json::to_string(spark_type).unwrap_or_else(|_| "\"string\"".into())
    )
}

pub fn column_type(
    datatype: Option<&str>,
) -> (&'static str, &'static str, Option<i64>, Option<i64>) {
    match datatype.unwrap_or("") {
        "Integer" => ("LONG", "bigint", None, None),
        "Decimal" => ("DECIMAL", "decimal(38,18)", Some(38), Some(18)),
        "Float" => ("DOUBLE", "double", None, None),
        "Boolean" => ("BOOLEAN", "boolean", None, None),
        "Date" => ("DATE", "date", None, None),
        "DateTime" => ("TIMESTAMP_NTZ", "timestamp_ntz", None, None),
        "DateTimeTz" => ("TIMESTAMP", "timestamp", None, None),
        _ => ("STRING", "string", None, None),
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum SqlToken {
    Ident(String),
    Number,
    LParen,
    RParen,
    Other,
}

fn sql_tokens(expr: &str) -> Vec<SqlToken> {
    let chars: Vec<char> = expr.chars().collect();
    let mut tokens = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        if ch.is_whitespace() {
            i += 1;
            continue;
        }
        if ch == '-' && chars.get(i + 1) == Some(&'-') {
            i += 2;
            while i < chars.len() && chars[i] != '\n' {
                i += 1;
            }
            continue;
        }
        if ch == '/' && chars.get(i + 1) == Some(&'*') {
            i += 2;
            while i + 1 < chars.len() && !(chars[i] == '*' && chars[i + 1] == '/') {
                i += 1;
            }
            i = (i + 2).min(chars.len());
            continue;
        }
        if ch == '\'' || ch == '"' || ch == '`' {
            i = skip_quoted(&chars, i, ch);
            if ch != '\'' {
                tokens.push(SqlToken::Ident(String::new()));
            }
            continue;
        }
        if ch == '(' {
            tokens.push(SqlToken::LParen);
            i += 1;
            continue;
        }
        if ch == ')' {
            tokens.push(SqlToken::RParen);
            i += 1;
            continue;
        }
        if ch.is_ascii_digit()
            || (ch == '.' && chars.get(i + 1).is_some_and(|next| next.is_ascii_digit()))
        {
            i += 1;
            while i < chars.len() && (chars[i].is_ascii_digit() || chars[i] == '.') {
                i += 1;
            }
            tokens.push(SqlToken::Number);
            continue;
        }
        if ch.is_ascii_alphabetic() || ch == '_' {
            let start = i;
            i += 1;
            while i < chars.len() && (chars[i].is_ascii_alphanumeric() || chars[i] == '_') {
                i += 1;
            }
            tokens.push(SqlToken::Ident(chars[start..i].iter().collect()));
            continue;
        }
        tokens.push(SqlToken::Other);
        i += 1;
    }
    tokens
}

fn skip_quoted(chars: &[char], start: usize, quote: char) -> usize {
    let mut i = start + 1;
    while i < chars.len() {
        if chars[i] == quote {
            if chars.get(i + 1) == Some(&quote) {
                i += 2;
                continue;
            }
            return i + 1;
        }
        i += 1;
    }
    chars.len()
}

fn has_window_over(tokens: &[SqlToken]) -> bool {
    tokens.windows(2).any(|pair| {
        matches!(&pair[0], SqlToken::Ident(name) if name.eq_ignore_ascii_case("OVER"))
            && pair[1] == SqlToken::LParen
    })
}

fn has_aggregate_call(tokens: &[SqlToken]) -> bool {
    tokens.windows(2).any(|pair| {
        matches!(&pair[0], SqlToken::Ident(name) if is_aggregate(name))
            && pair[1] == SqlToken::LParen
    })
}

fn has_unaggregated_column(tokens: &[SqlToken]) -> bool {
    let mut aggregate_depth = 0usize;
    let mut i = 0;
    while i < tokens.len() {
        match &tokens[i] {
            SqlToken::Ident(name)
                if is_aggregate(name) && tokens.get(i + 1) == Some(&SqlToken::LParen) =>
            {
                aggregate_depth += 1;
                i += 2;
                let mut depth = 1usize;
                while i < tokens.len() && depth > 0 {
                    match tokens[i] {
                        SqlToken::LParen => depth += 1,
                        SqlToken::RParen => depth -= 1,
                        _ => {}
                    }
                    i += 1;
                }
                if tokens.get(i).is_some_and(|token| matches!(token, SqlToken::Ident(word) if word.eq_ignore_ascii_case("FILTER")))
                    && tokens.get(i + 1) == Some(&SqlToken::LParen)
                {
                    i += 2;
                    let mut filter_depth = 1usize;
                    while i < tokens.len() && filter_depth > 0 {
                        match tokens[i] {
                            SqlToken::LParen => filter_depth += 1,
                            SqlToken::RParen => filter_depth -= 1,
                            _ => {}
                        }
                        i += 1;
                    }
                }
                aggregate_depth = aggregate_depth.saturating_sub(1);
            }
            SqlToken::Ident(name)
                if aggregate_depth == 0
                    && !is_keyword(name)
                    && tokens.get(i + 1) != Some(&SqlToken::LParen) =>
            {
                return true;
            }
            _ => i += 1,
        }
    }
    false
}

fn is_aggregate(name: &str) -> bool {
    AGGREGATE_FUNCTIONS
        .iter()
        .any(|candidate| name.eq_ignore_ascii_case(candidate))
}

fn is_keyword(name: &str) -> bool {
    SQL_KEYWORDS
        .iter()
        .any(|candidate| name.eq_ignore_ascii_case(candidate))
}

#[cfg(test)]
mod tests {
    use super::metric_view_measure_problem;

    #[test]
    fn accepts_aggregate_measures() {
        for expr in [
            "SUM(amount)",
            "COUNT(*)",
            "COUNT(1)",
            "COUNT(DISTINCT customer_id)",
            "SUM(source.amount)",
            "CAST(SUM(orders.amount) AS DOUBLE) / COUNT(DISTINCT customers.customer_id)",
            "ROUND(SUM(amount) / COUNT(DISTINCT customer), 2)",
            "SUM(amount) FILTER (WHERE amount > 0)",
            "AGG(sales.total_amount) / NULLIF(AGG(sales.order_count), 0)",
        ] {
            assert_eq!(metric_view_measure_problem(expr), None, "{expr}");
        }
    }

    #[test]
    fn rejects_invalid_metric_view_measures() {
        assert_eq!(
            metric_view_measure_problem("SUM(orders.amount) - orders.amount"),
            Some("measure references a column outside every aggregate")
        );
        assert_eq!(
            metric_view_measure_problem("SUM(SUM(orders.amount)) OVER ()"),
            Some("window functions are not valid Spark 4.2 metric view measures")
        );
        assert_eq!(
            metric_view_measure_problem("amount * 1.2"),
            Some("measure references a column outside every aggregate")
        );
        assert_eq!(
            metric_view_measure_problem("1 + 2"),
            Some("measure is not an aggregate expression")
        );
    }
}
