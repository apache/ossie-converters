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

import hashlib
from pathlib import Path

from ossie_unity_catalog import ConvertOptions, convert_ossie_to_unity_catalog, validate_bundle

ROOT = Path(__file__).resolve().parents[2]
OPENAPI = ROOT / "rust" / "openapi" / "all.yaml"
PROVENANCE = ROOT / "rust" / "openapi" / "PROVENANCE"
DUPLICATE = ROOT / "fixtures" / "vendor" / "unitycatalog" / "all.yaml"


def test_retail_bundle_matches_openapi(retail_model):
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    ).value
    validate_bundle(bundle)


def test_openapi_matches_recorded_provenance():
    recorded = PROVENANCE.read_text(encoding="utf-8")
    assert "tag: v0.8.0" in recorded
    assert "commit: 9b024ca1ec65aaedbc49d3d6df4db7e57d1c00d7" in recorded
    assert "upstream: unitycatalog/unitycatalog" in recorded
    expected = next(
        line.split(": ", 1)[1] for line in recorded.splitlines() if line.startswith("sha256: ")
    )
    digest = hashlib.sha256(OPENAPI.read_bytes()).hexdigest()
    assert digest == expected
    assert not DUPLICATE.exists()
