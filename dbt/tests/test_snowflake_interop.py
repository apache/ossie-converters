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

"""The dbt v2 artifact -> Ossie -> Snowflake native YAML publishing path."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import sqlglot
from sqlglot import exp
import yaml

from ossie import OssieSemanticModel
from metricflow_semantics.model.dbt_manifest_parser import (
    parse_manifest_from_dbt_generated_manifest,
)
from metricflow_semantic_interfaces.transformations.semantic_manifest_transformer import (
    PydanticSemanticManifestTransformer,
)
from metricflow_semantic_interfaces.validations.semantic_manifest_validator import (
    SemanticManifestValidator,
)


FIXTURE = Path(__file__).parent / "fixtures" / "dbt_v2" / "semantic_manifest.json"
SNOWFLAKE_SOURCE = Path(__file__).resolve().parents[2] / "snowflake" / "src"
METRICS = {
    "users_count",
    "events_count",
    "total_revenue",
    "paid_revenue",
    "revenue_per_event",
}


def _run_cli(module, direction, source, target):
    # Exercise the sibling converter without adding it as a dbt dependency.
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(SNOWFLAKE_SOURCE), env.get("PYTHONPATH")])
    )
    result = subprocess.run(
        [sys.executable, "-m", module, direction, "-i", str(source), "-o", str(target)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_fixture_is_a_valid_dbt_v2_manifest():
    raw = json.loads(FIXTURE.read_text())
    assert raw["semantic_models"][0]["measures"] == []
    simple_metrics = [metric for metric in raw["metrics"] if metric["type"] == "simple"]
    assert len(simple_metrics) == 4
    assert all(metric["type_params"]["measure"] is None for metric in simple_metrics)
    assert all(
        metric["type_params"]["metric_aggregation_params"] for metric in simple_metrics
    )

    manifest = parse_manifest_from_dbt_generated_manifest(FIXTURE.read_text())
    manifest = PydanticSemanticManifestTransformer.transform(manifest)
    validation = SemanticManifestValidator().validate_semantic_manifest(manifest)
    assert not validation.has_blocking_issues, validation


@pytest.mark.parametrize("entity_name", ["event", "event_id", "event_key"])
def test_dbt_v2_to_snowflake_native_yaml_preserves_metric_bindings(
    tmp_path, entity_name
):
    raw = json.loads(FIXTURE.read_text())
    raw["semantic_models"][0]["entities"][0]["name"] = entity_name
    manifest = tmp_path / "semantic_manifest.json"
    manifest.write_text(json.dumps(raw))
    ossie = tmp_path / "model.ossie.yaml"
    native = tmp_path / "model.snowflake.yaml"
    reimported = tmp_path / "roundtrip.ossie.yaml"

    _run_cli("ossie_dbt.cli", "msi-to-ossie", manifest, ossie)
    document = yaml.safe_load(ossie.read_text())
    OssieSemanticModel.model_validate(document, by_alias=True, by_name=False)
    assert document["version"] == "0.3.0.dev0"
    dataset = document["datasets"][0]
    fields = {field["name"]: field for field in dataset["fields"]}
    assert dataset["primary_key"] == [entity_name]
    assert fields[entity_name]["expression"]["sql"] == "event_id"
    # These columns are used only by metrics in the source dbt model.
    assert {"amount", "user_id"} <= fields.keys()
    assert {metric["name"] for metric in document["metrics"]} == METRICS

    _run_cli("ossie_snowflake.cli", "ossie-to-snowflake", ossie, native)
    converted = yaml.safe_load(native.read_text())
    assert "version" not in converted and "datasets" not in converted
    table = converted["tables"][0]
    assert table["primary_key"]["columns"] == [entity_name]
    assert {metric["name"] for metric in converted["metrics"]} == METRICS
    declared = {
        field["name"]
        for kind in ("facts", "dimensions", "time_dimensions")
        for field in table.get(kind, [])
    }
    for metric in converted["metrics"]:
        expression = sqlglot.parse_one(metric["expr"], read="snowflake")
        for column in expression.find_all(exp.Column):
            assert column.table == "events"
            assert column.name in declared

    _run_cli("ossie_snowflake.cli", "snowflake-to-ossie", native, reimported)
    result = yaml.safe_load(reimported.read_text())
    OssieSemanticModel.model_validate(result, by_alias=True, by_name=False)
    assert result["datasets"][0]["primary_key"] == [entity_name]
    assert {metric["name"] for metric in result["metrics"]} == METRICS
