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


"""Shared fixtures for the SHACL converter test suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from ossie.ontology.model import OssieOntology
from ossie.ontology.parser import OssieParser

# The flights ontology is not copied here. It is read from the one copy under
# ossie/python/tests/ontology/fixtures/specs/ (this package already depends on apache-ossie),
# like relationalai/'s suite does.
_SPECS_DIR = Path(__file__).resolve().parents[2] / "ossie" / "python" / "tests" / "ontology" / "fixtures" / "specs"


@pytest.fixture(scope="session")
def flights_path() -> Path:
    return _SPECS_DIR / "flights.yaml"


@pytest.fixture(scope="session")
def flights_model(flights_path: Path) -> OssieOntology:
    return OssieParser().parse(flights_path)
