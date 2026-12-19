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

"""Convert the Ossie compliance and example fixtures without error."""

from pathlib import Path

import pytest

from ossie_unity_catalog import ConvertOptions, convert_ossie_to_unity_catalog
from ossie_unity_catalog.validate import validate_bundle


def test_retail_compliance_fixture(retail_model):
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    ).value
    validate_bundle(bundle)
    assert bundle["metric_views"]


def test_portability_ladder_models_convert(ossie_root: Path):
    models = sorted((ossie_root / "compliance" / "portability").glob("m*/*.ossie.yaml"))
    assert models
    for path in models:
        bundle = convert_ossie_to_unity_catalog(
            path, options=ConvertOptions(storage_location="file:///tmp/ossie")
        ).value
        validate_bundle(bundle)
        assert bundle["tables"]


@pytest.mark.parametrize(
    "relative",
    [
        "examples/flights.ontology.yaml",
        "examples/people.ontology.yaml",
        "examples/minimal.yaml",
    ],
)
def test_example_fixtures_convert(ossie_root: Path, relative: str):
    bundle = convert_ossie_to_unity_catalog(
        ossie_root / relative,
        options=ConvertOptions(storage_location="file:///tmp/ossie"),
    ).value
    validate_bundle(bundle)
    assert bundle["pages"]
