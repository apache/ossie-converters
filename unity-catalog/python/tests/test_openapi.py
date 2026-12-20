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

"""Payloads match Unity Catalog OSS v0.8.0 OpenAPI schemas."""

from ossie_unity_catalog import ConvertOptions, convert_ossie_to_unity_catalog
from ossie_unity_catalog.validate import load_openapi, validate_bundle


def test_retail_bundle_matches_openapi(retail_model, openapi_path):
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    ).value
    validate_bundle(bundle, load_openapi(openapi_path))
