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

"""Shared fixtures for the Unity Catalog converter tests."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OSSIE = ROOT / "ossie"
VENDOR = Path(__file__).parent / "vendor" / "unitycatalog"


@pytest.fixture(scope="session")
def ossie_root() -> Path:
    if not (OSSIE / "core-spec" / "ossie-schema.json").is_file():
        pytest.skip("ossie submodule is not initialized")
    return OSSIE


@pytest.fixture(scope="session")
def retail_model(ossie_root: Path) -> Path:
    return ossie_root / "compliance" / "wide_table" / "retail" / "retail_model.ossie.yaml"


@pytest.fixture(scope="session")
def flights_ontology(ossie_root: Path) -> Path:
    return ossie_root / "examples" / "flights.ontology.yaml"


@pytest.fixture(scope="session")
def flights_model(ossie_root: Path) -> Path:
    return ossie_root / "examples" / "flights.semantic_model.yaml"


@pytest.fixture(scope="session")
def flights_mapping(ossie_root: Path) -> Path:
    return ossie_root / "examples" / "flights.mapping.yaml"


@pytest.fixture(scope="session")
def openapi_path() -> Path:
    return VENDOR / "all.yaml"


@pytest.fixture(scope="session")
def vocabulary_path() -> Path:
    return VENDOR / "knowledge-vocabulary.ttl"
