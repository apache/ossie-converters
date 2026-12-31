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

"""Governed and unpacked reverse modes, plus missing field descriptions."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ossie_unity_catalog import convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie
from ossie_unity_catalog.yaml_emit import dump_yaml

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "inputs"
REPO = Path(__file__).resolve().parents[3]


def _validate_ossie(path: Path) -> None:
    validator = REPO / "ossie" / "validation" / "validate.py"
    if not validator.is_file():
        pytest.skip("ossie submodule is not initialized")
    uv = shutil.which("uv")
    command = (
        [uv, "run", "--with", "jsonschema", "--with", "pyyaml", "--with", "sqlglot", str(validator)]
        if uv
        else [sys.executable, str(validator)]
    )
    completed = subprocess.run([*command, str(path)], check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_missing_field_descriptions_stay_unset(tmp_path: Path):
    source = FIXTURES / "composite_keys.ossie.yaml"
    bundle = convert_ossie_to_unity_catalog(source).value
    for mode in ("governed", "unpacked"):
        restored = convert_unity_catalog_to_ossie(bundle, source_mode=mode).value
        fields = {field["name"]: field for field in restored["datasets"][0]["fields"]}
        assert "description" not in fields["buyer=key"]
        assert "description" not in fields["acct,id"]
        assert fields["site"]["description"] == "Site code"
        output = tmp_path / f"composite-{mode}.yaml"
        output.write_text(dump_yaml(restored), encoding="utf-8")
        _validate_ossie(output)


def test_governed_mode_reads_the_metric_view(tmp_path: Path):
    fixture = FIXTURES / "filtered_metric_view"
    restored = convert_unity_catalog_to_ossie(fixture)
    dataset = restored.value["datasets"][0]
    assert dataset["source"] == "ossie.filtered_orders.orders_metrics"
    assert dataset["fields"][0]["expression"]["sql"] == "amount"
    metric = dataset["metrics"][0]
    assert metric["expression"]["sql"] == "SUM(amount)"
    assert metric["expression"]["nonportable_dialects"] == [
        {"dialect": "DATABRICKS", "expression": "MEASURE(source.total_revenue)"}
    ]
    assert restored.warnings == []
    output = tmp_path / "governed.yaml"
    output.write_text(dump_yaml(restored.value), encoding="utf-8")
    _validate_ossie(output)


def test_governed_mode_hides_unexposed_metric_inputs(tmp_path: Path):
    fixture = FIXTURES / "unexposed_metric_view"
    restored = convert_unity_catalog_to_ossie(fixture)
    dataset = restored.value["datasets"][0]
    assert dataset["source"] == "ossie.governed_orders.orders_metrics"
    assert [field["name"] for field in dataset["fields"]] == ["region"]
    metrics = {metric["name"]: metric for metric in dataset["metrics"]}
    assert metrics["order_count"]["expression"]["sql"] == "COUNT(*)"
    secret = metrics["secret_total"]["expression"]
    assert "sql" not in secret
    assert secret["nonportable_dialects"] == [
        {"dialect": "DATABRICKS", "expression": "MEASURE(source.secret_total)"}
    ]
    dumped = dump_yaml(restored.value)
    assert "secret_amount" not in dumped
    assert [str(warning) for warning in restored.warnings] == [
        "METRIC_UNEXPOSED_INPUTS: datasets[orders].metrics[secret_total]: "
        "metric uses unexposed inputs; only the Spark SQL MEASURE() expression was emitted"
    ]
    output = tmp_path / "unexposed.yaml"
    output.write_text(dumped, encoding="utf-8")
    _validate_ossie(output)


def test_governed_mode_keeps_dialect_only_fields_without_fake_sql(tmp_path: Path):
    fixture = FIXTURES / "dialect_only_field"
    restored = convert_unity_catalog_to_ossie(fixture)
    dataset = restored.value["datasets"][0]
    fields = {field["name"]: field for field in dataset["fields"]}
    assert fields["amount"]["expression"]["sql"] == "amount"
    week = fields["order_week"]["expression"]
    assert "sql" not in week
    assert week["nonportable_dialects"] == [
        {"dialect": "SNOWFLAKE", "expression": "DATE_TRUNC('WEEK', order_date)"}
    ]
    dumped = dump_yaml(restored.value)
    assert "sql: order_week" not in dumped
    assert any("FIELD_UNEXPOSED" in str(warning) for warning in restored.warnings)
    output = tmp_path / "dialect-only.yaml"
    output.write_text(dumped, encoding="utf-8")
    _validate_ossie(output)


def test_governed_mode_emits_portable_sql_for_qualified_measure(tmp_path: Path):
    fixture = FIXTURES / "qualified_measure"
    restored = convert_unity_catalog_to_ossie(fixture)
    metric = restored.value["datasets"][0]["metrics"][0]
    assert metric["expression"]["sql"] == "SUM(amount)"
    assert metric["expression"]["nonportable_dialects"] == [
        {"dialect": "DATABRICKS", "expression": "MEASURE(source.total_amount)"}
    ]
    assert restored.warnings == []
    output = tmp_path / "qualified.yaml"
    output.write_text(dump_yaml(restored.value), encoding="utf-8")
    _validate_ossie(output)


def test_governed_mode_keeps_window_and_count_if_nonportable(tmp_path: Path):
    fixture = FIXTURES / "nonportable_measures"
    restored = convert_unity_catalog_to_ossie(fixture)
    metrics = {metric["name"]: metric for metric in restored.value["datasets"][0]["metrics"]}
    for name in ("big_orders", "trailing_amount"):
        expression = metrics[name]["expression"]
        assert "sql" not in expression
        assert expression["nonportable_dialects"] == [
            {"dialect": "DATABRICKS", "expression": f"MEASURE(source.{name})"}
        ]
    warnings = [str(warning) for warning in restored.warnings]
    assert any("METRIC_NOT_PORTABLE" in warning and "COUNT_IF" in warning for warning in warnings)
    assert any("METRIC_NOT_PORTABLE" in warning and "window" in warning for warning in warnings)
    assert not any("METRIC_UNEXPOSED_INPUTS" in warning for warning in warnings)
    output = tmp_path / "nonportable.yaml"
    output.write_text(dump_yaml(restored.value), encoding="utf-8")
    _validate_ossie(output)


def test_unpacked_mode_restores_underlying_source_and_filter(tmp_path: Path):
    fixture = FIXTURES / "filtered_metric_view"
    restored = convert_unity_catalog_to_ossie(fixture, source_mode="unpacked")
    assert restored.value["datasets"][0]["source"] == (
        "SELECT * FROM retail.orders WHERE amount > 100"
    )
    assert [str(warning) for warning in restored.warnings] == [
        "METRIC_VIEW_FILTER: datasets[orders]: metric view filter "
        '"amount > 100" was applied via a SELECT * ... WHERE source wrapper'
    ]
    output = tmp_path / "unpacked.yaml"
    output.write_text(dump_yaml(restored.value), encoding="utf-8")
    _validate_ossie(output)


def test_cli_source_mode_defaults_to_governed(tmp_path: Path, retail_model):
    from ossie_unity_catalog.cli import main

    bundle_dir = tmp_path / "bundle"
    restored = tmp_path / "restored.yaml"
    assert main(["to-unity-catalog", "-i", str(retail_model), "-o", str(bundle_dir)]) == 0
    assert main(["from-unity-catalog", "-i", str(bundle_dir), "-o", str(restored)]) == 0
    document = yaml.safe_load(restored.read_text(encoding="utf-8"))
    orders = next(dataset for dataset in document["datasets"] if dataset["name"] == "orders")
    assert orders["source"] == "ossie.retail_model.orders_metrics"
