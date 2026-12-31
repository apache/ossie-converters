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

use std::path::Path;

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyAny, PyBytes, PyDict, PyList, PyTuple};
use serde_json::{json, Value};

use crate::bundle::{read_bundle, write_bundle};
use crate::client::{deploy_bundle, Transport, UnityCatalogClient, UreqTransport};
use crate::convert::{
    convert_ossie_to_unity_catalog, convert_ossie_to_unity_catalog_text,
    convert_ossie_to_unity_catalog_value, convert_unity_catalog_to_ossie,
    convert_unity_catalog_to_ossie_text, convert_unity_catalog_to_ossie_value,
};
use crate::document::load_document_text;
use crate::error::{ConversionError, UnityCatalogApiError, Warnings};
use crate::options::ConvertOptions;
use crate::validate::{validate_bundle, validate_bundle_with_spec};
use crate::yaml_emit::dump_yaml;

pyo3::create_exception!(
    _ossie_unity_catalog,
    NativeConversionError,
    PyValueError,
    "The input cannot be converted."
);
pyo3::create_exception!(
    _ossie_unity_catalog,
    NativeUnityCatalogApiError,
    PyRuntimeError,
    "A Unity Catalog REST call failed."
);

#[pymodule]
fn _ossie_unity_catalog(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add(
        "ConversionError",
        m.py().get_type::<NativeConversionError>(),
    )?;
    m.add(
        "UnityCatalogApiError",
        m.py().get_type::<NativeUnityCatalogApiError>(),
    )?;
    m.add_function(wrap_pyfunction!(to_unity_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(from_unity_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(validate_bundle_json, m)?)?;
    m.add_function(wrap_pyfunction!(deploy_bundle_json, m)?)?;
    m.add_function(wrap_pyfunction!(write_bundle_dir, m)?)?;
    m.add_function(wrap_pyfunction!(read_bundle_json, m)?)?;
    m.add_function(wrap_pyfunction!(dump_yaml_json, m)?)?;
    m.add_class::<PyUnityCatalogClient>()?;
    Ok(())
}

#[pyfunction]
#[pyo3(signature = (source, *, catalog="ossie".to_string(), schema=None, storage_location=None, include_dataset_tables=false, source_kind="auto"))]
fn to_unity_catalog(
    source: &Bound<'_, PyAny>,
    catalog: String,
    schema: Option<String>,
    storage_location: Option<String>,
    include_dataset_tables: bool,
    source_kind: &str,
) -> PyResult<String> {
    let options = ConvertOptions {
        catalog,
        schema,
        storage_location,
        include_dataset_tables,
    };
    let (bundle, warnings) =
        convert_source(source, source_kind, &options).map_err(conversion_error)?;
    result_json(bundle, &warnings)
}

#[pyfunction]
#[pyo3(signature = (source, *, source_mode="governed", source_kind="auto"))]
fn from_unity_catalog(
    source: &Bound<'_, PyAny>,
    source_mode: &str,
    source_kind: &str,
) -> PyResult<String> {
    let (document, warnings) =
        reverse_source(source, source_kind, source_mode).map_err(conversion_error)?;
    result_json(document, &warnings)
}

#[pyfunction]
#[pyo3(signature = (bundle_json, spec_json=None))]
fn validate_bundle_json(bundle_json: &str, spec_json: Option<&str>) -> PyResult<()> {
    let bundle: Value = serde_json::from_str(bundle_json).map_err(json_error)?;
    match spec_json {
        Some(spec_json) => {
            let spec: Value = serde_json::from_str(spec_json).map_err(json_error)?;
            validate_bundle_with_spec(&bundle, &spec).map_err(conversion_error)
        }
        None => validate_bundle(&bundle).map_err(conversion_error),
    }
}

#[pyfunction]
#[pyo3(signature = (uri, bundle_json, token=None, transport=None))]
fn deploy_bundle_json(
    uri: &str,
    bundle_json: &str,
    token: Option<String>,
    transport: Option<Py<PyAny>>,
) -> PyResult<String> {
    let bundle: Value = serde_json::from_str(bundle_json).map_err(json_error)?;
    let created = match transport {
        Some(callback) => {
            let client = UnityCatalogClient::with_transport(uri, token, PyTransport { callback });
            deploy_bundle(&client, &bundle)
        }
        None => {
            let client = UnityCatalogClient::<UreqTransport>::new(uri, token);
            deploy_bundle(&client, &bundle)
        }
    }
    .map_err(api_error)?;
    serde_json::to_string(&created).map_err(json_error)
}

#[pyfunction]
fn write_bundle_dir(bundle_json: &str, output: &str) -> PyResult<()> {
    let bundle: Value = serde_json::from_str(bundle_json).map_err(json_error)?;
    write_bundle(&bundle, Path::new(output)).map_err(conversion_error)
}

#[pyfunction]
fn read_bundle_json(path: &str) -> PyResult<String> {
    let bundle = read_bundle(Path::new(path)).map_err(conversion_error)?;
    serde_json::to_string(&bundle).map_err(json_error)
}

#[pyfunction]
fn dump_yaml_json(value_json: &str) -> PyResult<String> {
    let value: Value = serde_json::from_str(value_json).map_err(json_error)?;
    Ok(dump_yaml(&value))
}

#[pyclass(name = "UnityCatalogClient")]
struct PyUnityCatalogClient {
    uri: String,
    token: Option<String>,
    transport: Option<Py<PyAny>>,
}

#[pymethods]
impl PyUnityCatalogClient {
    #[new]
    #[pyo3(signature = (uri, token=None, transport=None))]
    fn new(uri: String, token: Option<String>, transport: Option<Py<PyAny>>) -> Self {
        Self {
            uri,
            token,
            transport,
        }
    }

    #[pyo3(signature = (method, path, params=None, body=None))]
    fn request(
        &self,
        method: &str,
        path: &str,
        params: Option<&Bound<'_, PyDict>>,
        body: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<String> {
        let params_owned = dict_params(params)?;
        let params_ref: Vec<(&str, &str)> = params_owned
            .iter()
            .map(|(key, value)| (key.as_str(), value.as_str()))
            .collect();
        let body_value = match body {
            Some(value) if !value.is_none() => Some(py_to_json(value)?),
            _ => None,
        };
        let result = self.with_client(|client| {
            client.request(
                method,
                path,
                &params_ref,
                body_value.as_ref(),
                "application/json",
            )
        })?;
        serde_json::to_string(&result).map_err(json_error)
    }

    fn metastore_id(&self) -> PyResult<String> {
        self.with_client(|client| client.metastore_id())
    }

    fn deploy_bundle(&self, bundle_json: &str) -> PyResult<String> {
        let bundle: Value = serde_json::from_str(bundle_json).map_err(json_error)?;
        let created = self.with_client(|client| client.deploy(&bundle))?;
        serde_json::to_string(&created).map_err(json_error)
    }
}

impl PyUnityCatalogClient {
    fn with_client<T>(
        &self,
        op: impl FnOnce(&dyn ClientOps) -> Result<T, UnityCatalogApiError>,
    ) -> PyResult<T> {
        match &self.transport {
            Some(callback) => {
                let client = UnityCatalogClient::with_transport(
                    &self.uri,
                    self.token.clone(),
                    PyTransport {
                        callback: Python::attach(|py| callback.clone_ref(py)),
                    },
                );
                op(&ClientAdapter { client: &client }).map_err(api_error)
            }
            None => {
                let client =
                    UnityCatalogClient::<UreqTransport>::new(&self.uri, self.token.clone());
                op(&ClientAdapter { client: &client }).map_err(api_error)
            }
        }
    }
}

trait ClientOps {
    fn request(
        &self,
        method: &str,
        path: &str,
        params: &[(&str, &str)],
        body: Option<&Value>,
        accept: &str,
    ) -> Result<Value, UnityCatalogApiError>;
    fn metastore_id(&self) -> Result<String, UnityCatalogApiError>;
    fn deploy(&self, bundle: &Value) -> Result<Value, UnityCatalogApiError>;
}

struct ClientAdapter<'a, T: Transport> {
    client: &'a UnityCatalogClient<T>,
}

impl<T: Transport> ClientOps for ClientAdapter<'_, T> {
    fn request(
        &self,
        method: &str,
        path: &str,
        params: &[(&str, &str)],
        body: Option<&Value>,
        accept: &str,
    ) -> Result<Value, UnityCatalogApiError> {
        self.client.request(method, path, params, body, accept)
    }

    fn metastore_id(&self) -> Result<String, UnityCatalogApiError> {
        self.client.metastore_id()
    }

    fn deploy(&self, bundle: &Value) -> Result<Value, UnityCatalogApiError> {
        deploy_bundle(self.client, bundle)
    }
}

struct PyTransport {
    callback: Py<PyAny>,
}

impl Transport for PyTransport {
    fn request(
        &self,
        method: &str,
        url: &str,
        headers: &[(String, String)],
        body: Option<&[u8]>,
    ) -> Result<(u16, Vec<u8>), UnityCatalogApiError> {
        Python::attach(|py| {
            let header_dict = PyDict::new(py);
            for (key, value) in headers {
                header_dict.set_item(key, value).map_err(callback_error)?;
            }
            let body_obj = match body {
                Some(bytes) => PyBytes::new(py, bytes).into_any(),
                None => py.None().into_bound(py),
            };
            let result = self
                .callback
                .bind(py)
                .call1((method, url, header_dict, body_obj))
                .map_err(callback_error)?;
            parse_transport_result(&result).map_err(callback_error)
        })
    }
}

fn convert_source(
    source: &Bound<'_, PyAny>,
    source_kind: &str,
    options: &ConvertOptions,
) -> Result<(Value, Warnings), ConversionError> {
    match source_kind {
        "path" => convert_ossie_to_unity_catalog(Path::new(&extract_string(source)?), options),
        "text" => convert_ossie_to_unity_catalog_text(&extract_string(source)?, options),
        "json" => convert_ossie_to_unity_catalog_value(&parse_json_source(source)?, options),
        _ => {
            if source.is_instance_of::<pyo3::types::PyDict>() {
                convert_ossie_to_unity_catalog_value(&py_to_json(source).map_err(py_conv)?, options)
            } else {
                let text = extract_string(source)?;
                let path = Path::new(&text);
                if path.exists() {
                    convert_ossie_to_unity_catalog(path, options)
                } else {
                    convert_ossie_to_unity_catalog_text(&text, options)
                }
            }
        }
    }
}

fn reverse_source(
    source: &Bound<'_, PyAny>,
    source_kind: &str,
    source_mode: &str,
) -> Result<(Value, Warnings), ConversionError> {
    match source_kind {
        "path" => convert_unity_catalog_to_ossie(Path::new(&extract_string(source)?), source_mode),
        "text" => convert_unity_catalog_to_ossie_text(&extract_string(source)?, source_mode),
        "json" => convert_unity_catalog_to_ossie_value(&parse_json_source(source)?, source_mode),
        _ => {
            if source.is_instance_of::<pyo3::types::PyDict>() {
                convert_unity_catalog_to_ossie_value(
                    &py_to_json(source).map_err(py_conv)?,
                    source_mode,
                )
            } else {
                let text = extract_string(source)?;
                let path = Path::new(&text);
                if path.is_dir() || path.is_file() {
                    convert_unity_catalog_to_ossie(path, source_mode)
                } else {
                    convert_unity_catalog_to_ossie_text(&text, source_mode)
                }
            }
        }
    }
}

fn parse_json_source(source: &Bound<'_, PyAny>) -> Result<Value, ConversionError> {
    if source.is_instance_of::<pyo3::types::PyDict>() {
        py_to_json(source).map_err(py_conv)
    } else {
        load_document_text(&extract_string(source)?)
    }
}

fn extract_string(source: &Bound<'_, PyAny>) -> Result<String, ConversionError> {
    source
        .extract::<String>()
        .or_else(|_| {
            source
                .str()
                .and_then(|value| value.extract::<String>())
                .map_err(|error| ConversionError(error.to_string()))
        })
        .map_err(|error| ConversionError(error.to_string()))
}

fn result_json(value: Value, warnings: &Warnings) -> PyResult<String> {
    let payload = json!({
        "value": value,
        "warnings": warnings.0.iter().map(|warning| json!({
            "code": warning.code,
            "message": warning.message,
            "path": warning.path,
        })).collect::<Vec<_>>(),
    });
    serde_json::to_string(&payload).map_err(json_error)
}

fn dict_params(params: Option<&Bound<'_, PyDict>>) -> PyResult<Vec<(String, String)>> {
    let Some(params) = params else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
    for (key, value) in params.iter() {
        out.push((key.extract::<String>()?, value.str()?.extract::<String>()?));
    }
    Ok(out)
}

fn py_to_json(value: &Bound<'_, PyAny>) -> PyResult<Value> {
    if value.is_none() {
        return Ok(Value::Null);
    }
    if let Ok(flag) = value.extract::<bool>() {
        if value.is_instance_of::<pyo3::types::PyBool>() {
            return Ok(Value::Bool(flag));
        }
    }
    if let Ok(number) = value.extract::<i64>() {
        if value.is_instance_of::<pyo3::types::PyInt>() {
            return Ok(json!(number));
        }
    }
    if let Ok(number) = value.extract::<f64>() {
        if value.is_instance_of::<pyo3::types::PyFloat>() {
            return Ok(json!(number));
        }
    }
    if let Ok(text) = value.extract::<String>() {
        if value.is_instance_of::<pyo3::types::PyString>() {
            return Ok(Value::String(text));
        }
    }
    if let Ok(dict) = value.cast::<PyDict>() {
        let mut map = serde_json::Map::new();
        for (key, child) in dict.iter() {
            map.insert(key.extract::<String>()?, py_to_json(&child)?);
        }
        return Ok(Value::Object(map));
    }
    if let Ok(list) = value.cast::<PyList>() {
        let mut items = Vec::new();
        for child in list.iter() {
            items.push(py_to_json(&child)?);
        }
        return Ok(Value::Array(items));
    }
    if let Ok(tuple) = value.cast::<PyTuple>() {
        let mut items = Vec::new();
        for child in tuple.iter() {
            items.push(py_to_json(&child)?);
        }
        return Ok(Value::Array(items));
    }
    Err(PyValueError::new_err(format!(
        "unsupported Python value {}",
        value.get_type()
    )))
}

fn parse_transport_result(result: &Bound<'_, PyAny>) -> PyResult<(u16, Vec<u8>)> {
    let tuple = result.cast::<PyTuple>()?;
    if tuple.len() < 2 {
        return Err(PyValueError::new_err(
            "transport must return (status, headers, body)",
        ));
    }
    let status = tuple.get_item(0)?.extract::<u16>()?;
    let body_index = if tuple.len() >= 3 { 2 } else { 1 };
    let body = tuple.get_item(body_index)?;
    let bytes = if body.is_none() {
        Vec::new()
    } else if let Ok(bytes) = body.extract::<Vec<u8>>() {
        bytes
    } else {
        body.extract::<String>()?.into_bytes()
    };
    Ok((status, bytes))
}

fn conversion_error(error: ConversionError) -> PyErr {
    NativeConversionError::new_err(error.0)
}

fn api_error(error: UnityCatalogApiError) -> PyErr {
    Python::attach(|py| {
        let err = NativeUnityCatalogApiError::new_err(error.to_string());
        let value = err.value(py);
        let _ = value.setattr("status", error.status);
        let _ = value.setattr("error_code", error.error_code);
        let _ = value.setattr("message", error.message);
        err
    })
}

fn callback_error(error: PyErr) -> UnityCatalogApiError {
    UnityCatalogApiError::new(0, "UNAVAILABLE", error.to_string())
}

fn json_error(error: serde_json::Error) -> PyErr {
    NativeConversionError::new_err(error.to_string())
}

fn py_conv(error: PyErr) -> ConversionError {
    ConversionError(error.to_string())
}
