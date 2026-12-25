# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

from collections.abc import Callable, Mapping
from typing import Any

class ConversionError(ValueError): ...

class UnityCatalogApiError(RuntimeError):
    status: int
    error_code: str
    message: str

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]

def to_unity_catalog(
    source: Any,
    *,
    catalog: str = "ossie",
    schema: str | None = None,
    storage_location: str | None = None,
    include_dataset_tables: bool = False,
    source_kind: str = "auto",
) -> str: ...
def from_unity_catalog(
    source: Any,
    *,
    source_mode: str = "governed",
    source_kind: str = "auto",
) -> str: ...
def validate_bundle_json(bundle_json: str, spec_json: str | None = None) -> None: ...
def deploy_bundle_json(
    uri: str,
    bundle_json: str,
    token: str | None = None,
    transport: Transport | None = None,
) -> str: ...
def write_bundle_dir(bundle_json: str, output: str) -> None: ...
def read_bundle_json(path: str) -> str: ...
def dump_yaml_json(value_json: str) -> str: ...

class UnityCatalogClient:
    def __init__(
        self,
        uri: str,
        token: str | None = None,
        transport: Transport | None = None,
    ) -> None: ...
    def request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
    ) -> str: ...
    def metastore_id(self) -> str: ...
    def deploy_bundle(self, bundle_json: str) -> str: ...
