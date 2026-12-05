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

"""Fixture-based round-trip tests.

- Omni -> Ossie -> Omni must be lossless (the stash carries everything).
- Ossie -> Omni -> Ossie must be identical up to the documented normalizations
  (see _util.strip_normalized).
- Every Ossie document the importer emits must validate against the core-spec
  JSON schema (skipped when jsonschema is not installed).
"""

import warnings

import pytest

from ossie_omni import convert_omni_to_ossie, convert_ossie_to_omni
from _util import (
    REPO_ROOT,
    load_fixture,
    load_fixture_dir,
    parse,
    parse_files,
    strip_normalized,
)


def _quiet(fn, *args, **kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return fn(*args, **kwargs)


@pytest.mark.parametrize("fixture", ["fixtureA_omni", "fixtureB_omni", "tpcds_omni"])
def test_omni_roundtrip_is_lossless(fixture):
    files = load_fixture_dir(fixture)
    ossie = _quiet(convert_omni_to_ossie, files)
    files2 = _quiet(convert_ossie_to_omni, ossie)
    assert parse_files(files2) == parse_files(files)


@pytest.mark.parametrize("path,dataset_metric_projection", [
    ("fixtureA_ossie.yaml", []),
    (str(REPO_ROOT / "examples" / "tpcds_semantic_model.yaml"), [
        ("store_sales", "total_quantity", "SUM(ss_quantity)", "SUM(store_sales.ss_quantity)"),
    ]),
])
def test_ossie_roundtrip_up_to_documented_normalizations(path, dataset_metric_projection):
    if "/" in path:
        with open(path) as fh:
            ossie_yaml = fh.read()
    else:
        ossie_yaml = load_fixture(path)
    files = _quiet(convert_ossie_to_omni, ossie_yaml)
    ossie2 = _quiet(convert_omni_to_ossie, files)
    original_model = parse(ossie_yaml)
    # Import retains model-root metric placement. Pin the fixture's equivalent
    # qualified expression explicitly instead of dropping dataset metrics.
    for owner, name, local_sql, qualified_sql in dataset_metric_projection:
        ds = next(ds for ds in original_model["datasets"] if ds["name"] == owner)
        metric = next(m for m in ds["metrics"] if m["name"] == name)
        assert metric["expression"] == {"sql": local_sql}
        ds["metrics"].remove(metric)
        if not ds["metrics"]:
            ds.pop("metrics")
        # Import reads the portable `sql` form; export re-emits it as an explicit
        # ANSI_SQL dialect entry with the dataset qualifier added.
        metric["expression"] = {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": qualified_sql}]}
        original_model.setdefault("metrics", []).append(metric)
    original = strip_normalized(original_model)
    # Foreign-vendor extensions are dropped on export (documented); Ossie-side
    # normalization strips all nonportable_extensions from both sides.
    assert strip_normalized(parse(ossie2)) == original


@pytest.mark.parametrize("fixture", ["fixtureA_omni", "fixtureB_omni", "tpcds_omni"])
def test_imported_ossie_validates_against_core_spec_schema(fixture):
    jsonschema = pytest.importorskip("jsonschema")
    import json

    with open(REPO_ROOT / "core-spec" / "ossie-schema.json") as fh:
        schema = json.load(fh)
    ossie = _quiet(convert_omni_to_ossie, load_fixture_dir(fixture))
    jsonschema.validate(parse(ossie), schema)
