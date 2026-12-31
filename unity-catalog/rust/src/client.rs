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
use serde_json::{json, Value};

use crate::error::ConversionError;

const PATH_SEGMENT: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'_')
    .remove(b'.')
    .remove(b'-')
    .remove(b'~');

const BASE_PATH: &str = "/api/2.1/unity-catalog";
const MCP_PATH: &str = "/api/2.1/unity-catalog/mcp/ontology";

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
        if accept == "text/turtle" {
            return Ok(Value::String(String::from_utf8_lossy(&raw).into_owned()));
        }
        serde_json::from_slice(&raw).map_err(|error| ConversionError(error.to_string()))
    }

    pub fn metastore_id(&self) -> Result<String, ConversionError> {
        let summary = self.request("GET", "/metastore_summary", &[], None, "application/json")?;
        Ok(summary["metastore_id"].as_str().unwrap_or("").to_string())
    }

    pub fn mcp(&self, method: &str, params: &Value) -> Result<Value, ConversionError> {
        let url = format!("{}{MCP_PATH}", self.uri);
        let envelope = json!({"jsonrpc": "2.0", "id": 1, "method": method, "params": params});
        let mut headers = vec![
            ("Accept".into(), "application/json".into()),
            ("Content-Type".into(), "application/json".into()),
        ];
        if let Some(token) = &self.token {
            headers.push(("Authorization".into(), format!("Bearer {token}")));
        }
        let payload = serde_json::to_vec(&envelope).unwrap_or_default();
        let (status, raw) = self
            .transport
            .request("POST", &url, &headers, Some(&payload))?;
        if status >= 400 {
            return Err(ConversionError(format!("{status} mcp request failed")));
        }
        serde_json::from_slice(&raw).map_err(|error| ConversionError(error.to_string()))
    }
}

pub fn deploy_bundle<T: Transport>(
    client: &UnityCatalogClient<T>,
    bundle: &Value,
    publish: bool,
) -> Result<(), ConversionError> {
    let metastore_id = client.metastore_id()?;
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
    for tag in bundle
        .get("tags")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let securable = tag["securable_type"].as_str().unwrap_or("table");
        let collection = match securable {
            "catalog" => "catalogs",
            "schema" => "schemas",
            "function" => "functions",
            _ => "tables",
        };
        let body = match tag.get("tag_value").and_then(Value::as_str) {
            Some(value) => json!({"tag_value": value}),
            None => json!({}),
        };
        let path = format!(
            "/{collection}/{}/tags/{}",
            tag["full_name"].as_str().unwrap_or(""),
            tag["tag_key"].as_str().unwrap_or("")
        );
        client.request("PUT", &path, &[], Some(&body), "application/json")?;
    }
    let domain_id = bundle
        .pointer("/domain/domain_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    client.request(
        "POST",
        "/domains",
        &[("domain_id", domain_id)],
        bundle.pointer("/domain/create"),
        "application/json",
    )?;
    let mut pages = bundle
        .get("pages")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    pages.sort_by_key(|page| {
        let order = match page
            .get("page_type")
            .and_then(Value::as_str)
            .unwrap_or("DEFAULT")
        {
            "CLASS" => 0,
            "DEFAULT" => 1,
            "PROPERTY" => 2,
            "RELATIONSHIP" => 3,
            _ => 9,
        };
        (
            order,
            page["display_name"].as_str().unwrap_or("").to_string(),
        )
    });
    let mut id_map = std::collections::BTreeMap::new();
    let class_pages: std::collections::BTreeSet<String> = pages
        .iter()
        .filter(|page| page.get("page_type").and_then(Value::as_str) == Some("CLASS"))
        .map(|page| page["name"].as_str().unwrap_or("").to_string())
        .collect();
    let links = bundle
        .get("page_links")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    // A PROPERTY page's data_mapping must be one of the DATA_MAPPING links of its
    // class, so CLASS pages and their table mappings are created first.
    let is_early = |link: &Value| {
        link.get("category").and_then(Value::as_str) == Some("DATA_MAPPING")
            && class_pages.contains(link["page"].as_str().unwrap_or(""))
    };

    for page in pages
        .iter()
        .filter(|page| page.get("page_type").and_then(Value::as_str) == Some("CLASS"))
    {
        create_page(client, page, publish, &mut id_map)?;
    }
    for link in links.iter().filter(|link| is_early(link)) {
        create_link(client, link, &id_map, &metastore_id)?;
    }
    for page in pages
        .iter()
        .filter(|page| page.get("page_type").and_then(Value::as_str) != Some("CLASS"))
    {
        create_page(client, page, publish, &mut id_map)?;
    }
    for link in links.iter().filter(|link| !is_early(link)) {
        create_link(client, link, &id_map, &metastore_id)?;
    }
    let source = client.request(
        "POST",
        "/knowledge/sources",
        &[],
        bundle.get("source"),
        "application/json",
    )?;
    let limit = merge_limit(&source);
    let source_id = source["name"]
        .as_str()
        .unwrap_or("")
        .rsplit('/')
        .next()
        .unwrap_or("");
    let run = client.request(
        "POST",
        &format!("/knowledge/sources/{source_id}/runs"),
        &[],
        None,
        "application/json",
    )?;
    let run_id = run["run_id"]
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| run["run_id"].to_string());
    let items = bundle
        .get("snippets")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    merge_snippets(client, source_id, &run_id, items, limit)?;
    client.request(
        "POST",
        &format!("/knowledge/sources/{source_id}/runs/{run_id}/finish"),
        &[],
        None,
        "application/json",
    )?;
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

pub fn pull_turtle<T: Transport>(
    client: &UnityCatalogClient<T>,
    domain: Option<&str>,
) -> Result<String, ConversionError> {
    let filter = domain.map(|id| format!("domain = \"domains/{id}\""));
    let mut pages: Vec<String> = Vec::new();
    let mut token: Option<String> = None;
    let mut seen = std::collections::BTreeSet::new();
    loop {
        let mut params = vec![("format", "TURTLE")];
        if let Some(filter) = filter.as_deref() {
            params.push(("filter", filter));
        }
        if let Some(token) = token.as_deref() {
            params.push(("page_token", token));
        }
        let value = client.request("GET", "/knowledge/export", &params, None, "text/turtle")?;
        let page = value.as_str().unwrap_or("").to_string();
        token = next_page_token(&page)?;
        pages.push(page);
        let Some(next) = token.as_deref() else {
            break;
        };
        if !seen.insert(next.to_string()) {
            return Err(ConversionError(
                "export repeated a next page token".to_string(),
            ));
        }
    }
    if pages.len() == 1 {
        return Ok(pages.remove(0));
    }
    merge_turtle_pages(&pages)
}

fn create_page<T: Transport>(
    client: &UnityCatalogClient<T>,
    page: &Value,
    publish: bool,
    id_map: &mut std::collections::BTreeMap<String, String>,
) -> Result<(), ConversionError> {
    let mut payload = page.clone();
    for field in ["applies_to", "origin", "destination"] {
        if let Some(current) = payload.get(field).and_then(Value::as_str) {
            if let Some(mapped) = id_map.get(current) {
                payload[field] = json!(mapped);
            }
        }
    }
    if let Some(object) = payload.as_object_mut() {
        object.remove("name");
    }
    let response = client.request(
        "POST",
        "/knowledge/pages",
        &[],
        Some(&payload),
        "application/json",
    )?;
    let server_name = response
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or_else(|| page["name"].as_str().unwrap_or(""))
        .to_string();
    id_map.insert(
        page["name"].as_str().unwrap_or("").to_string(),
        server_name.clone(),
    );
    if publish && page.get("state").and_then(Value::as_str) != Some("PUBLISHED") {
        let page_id = server_name.rsplit('/').next().unwrap_or("");
        client.request(
            "PATCH",
            &format!("/knowledge/pages/{page_id}"),
            &[("update_mask", "state")],
            Some(&json!({"state": "PUBLISHED"})),
            "application/json",
        )?;
    }
    Ok(())
}

fn create_link<T: Transport>(
    client: &UnityCatalogClient<T>,
    link: &Value,
    id_map: &std::collections::BTreeMap<String, String>,
    metastore_id: &str,
) -> Result<(), ConversionError> {
    let page_name = id_map
        .get(link["page"].as_str().unwrap_or(""))
        .cloned()
        .unwrap_or_else(|| link["page"].as_str().unwrap_or("").to_string());
    let page_id = page_name.rsplit('/').next().unwrap_or("");
    let mut asset_id = link["asset_id"].as_str().unwrap_or("").to_string();
    if link["asset_type"].as_str() == Some("ASSET_TYPE_ACCOUNT_PAGE") {
        if let Some(mapped) = id_map.get(&asset_id) {
            asset_id = mapped.clone();
        }
    }
    let body = json!({
        "asset_type": link["asset_type"],
        "asset_scope_id": metastore_id,
        "asset_id": asset_id,
    });
    let path = format!(
        "/knowledge/pages/{page_id}/asset-link-categories/{}/asset-links",
        link["category"].as_str().unwrap_or("")
    );
    client.request("POST", &path, &[], Some(&body), "application/json")?;
    Ok(())
}

const MAX_MERGE_ITEMS: usize = 1000;
const MAX_MERGE_ATTEMPTS: usize = 5;

fn merge_limit(source: &Value) -> usize {
    match source.get("max_merge_items").and_then(Value::as_u64) {
        Some(limit) if limit >= 1 => (limit as usize).min(MAX_MERGE_ITEMS),
        _ => MAX_MERGE_ITEMS,
    }
}

/// Merge snippets in batches within max_merge_items and check item outcomes.
fn merge_snippets<T: Transport>(
    client: &UnityCatalogClient<T>,
    source_id: &str,
    run_id: &str,
    items: Vec<Value>,
    limit: usize,
) -> Result<(), ConversionError> {
    let mut pending = items;
    let mut attempts = 0;
    while !pending.is_empty() {
        attempts += 1;
        let mut retry = Vec::new();
        for batch in pending.chunks(limit) {
            let response = client.request(
                "POST",
                &format!("/knowledge/sources/{source_id}/merge"),
                &[],
                Some(&json!({"run_id": run_id, "items": batch})),
                "application/json",
            )?;
            retry.extend(failed_items(batch, &response)?);
        }
        if retry.is_empty() {
            return Ok(());
        }
        if attempts >= MAX_MERGE_ATTEMPTS {
            return Err(ConversionError(format!(
                "{} snippet(s) were not merged after {attempts} attempts",
                retry.len()
            )));
        }
        pending = retry;
    }
    Ok(())
}

fn failed_items(batch: &[Value], response: &Value) -> Result<Vec<Value>, ConversionError> {
    let Some(results) = response.get("results").and_then(Value::as_array) else {
        // Servers that do not report per-item results are trusted on HTTP success.
        return Ok(Vec::new());
    };
    if results.len() != batch.len() {
        return Err(ConversionError(format!(
            "merge returned {} result(s) for {} snippet(s)",
            results.len(),
            batch.len()
        )));
    }
    let mut retry = Vec::new();
    let mut failures = Vec::new();
    for (item, result) in batch.iter().zip(results) {
        let Some(outcome) = result.get("outcome").and_then(Value::as_str) else {
            continue;
        };
        if matches!(outcome, "CREATED" | "REPLACED" | "UNCHANGED" | "STALE") {
            continue;
        }
        if outcome == "NOT_ATTEMPTED" {
            retry.push(item.clone());
            continue;
        }
        failures.push(
            format!(
                "{}: {} {} {}",
                item["external_id"].as_str().unwrap_or(""),
                outcome,
                result
                    .get("error_code")
                    .and_then(Value::as_str)
                    .unwrap_or(""),
                result.get("message").and_then(Value::as_str).unwrap_or("")
            )
            .trim()
            .to_string(),
        );
    }
    if !failures.is_empty() {
        return Err(ConversionError(format!(
            "snippet merge failed: {}",
            failures.join("; ")
        )));
    }
    Ok(retry)
}

const NEXT_PAGE_TOKEN: &str = "https://unitycatalog.io/ns/knowledge#nextPageToken";

fn next_page_token(turtle: &str) -> Result<Option<String>, ConversionError> {
    for triple in oxttl::TurtleParser::new().for_slice(turtle.as_bytes()) {
        let triple = triple.map_err(|error| ConversionError(format!("invalid Turtle: {error}")))?;
        if triple.predicate.as_str() == NEXT_PAGE_TOKEN {
            if let oxrdf::Term::Literal(literal) = &triple.object {
                return Ok(Some(literal.value().to_string()));
            }
        }
    }
    Ok(None)
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Node {
    Named(String),
    Blank(String),
    Literal {
        value: String,
        datatype: String,
        language: Option<String>,
    },
}

fn node_of(term: &oxrdf::Term, page: usize) -> Node {
    match term {
        oxrdf::Term::NamedNode(node) => Node::Named(node.as_str().to_string()),
        oxrdf::Term::BlankNode(node) => Node::Blank(format!("p{page}_{}", node.as_str())),
        oxrdf::Term::Literal(literal) => Node::Literal {
            value: literal.value().to_string(),
            datatype: literal.datatype().as_str().to_string(),
            language: literal.language().map(str::to_string),
        },
    }
}

fn subject_of(subject: &oxrdf::NamedOrBlankNode, page: usize) -> Node {
    match subject {
        oxrdf::NamedOrBlankNode::NamedNode(node) => Node::Named(node.as_str().to_string()),
        oxrdf::NamedOrBlankNode::BlankNode(node) => {
            Node::Blank(format!("p{page}_{}", node.as_str()))
        }
        #[allow(unreachable_patterns)]
        _ => Node::Blank(format!("p{page}_unknown")),
    }
}

fn write_node(node: &Node) -> String {
    match node {
        Node::Named(iri) => format!("<{iri}>"),
        Node::Blank(label) => format!("_:{label}"),
        Node::Literal {
            value,
            datatype,
            language,
        } => {
            let mut escaped = String::new();
            for ch in value.chars() {
                match ch {
                    '\\' => escaped.push_str("\\\\"),
                    '"' => escaped.push_str("\\\""),
                    '\n' => escaped.push_str("\\n"),
                    '\r' => escaped.push_str("\\r"),
                    ch => escaped.push(ch),
                }
            }
            match language {
                Some(language) => format!("\"{escaped}\"@{language}"),
                None if datatype == "http://www.w3.org/2001/XMLSchema#string" => {
                    format!("\"{escaped}\"")
                }
                None => format!("\"{escaped}\"^^<{datatype}>"),
            }
        }
    }
}

/// Combine export pages, renaming blank nodes so pages do not share them.
fn merge_turtle_pages(pages: &[String]) -> Result<String, ConversionError> {
    let mut triples = std::collections::BTreeSet::new();
    for (index, page) in pages.iter().enumerate() {
        for triple in oxttl::TurtleParser::new().for_slice(page.as_bytes()) {
            let triple =
                triple.map_err(|error| ConversionError(format!("invalid Turtle: {error}")))?;
            triples.insert((
                subject_of(&triple.subject, index),
                triple.predicate.as_str().to_string(),
                node_of(&triple.object, index),
            ));
        }
    }
    let mut out = String::new();
    for (subject, predicate, object) in &triples {
        out.push_str(&format!(
            "{} <{}> {} .\n",
            write_node(subject),
            predicate,
            write_node(object)
        ));
    }
    Ok(out)
}
