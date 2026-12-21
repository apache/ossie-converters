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

"""Server create rules, metric-view sources, and round-trip fidelity."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ossie_unity_catalog import (
    ConvertOptions,
    convert_ossie_to_unity_catalog,
    convert_unity_catalog_to_ossie,
)
from ossie_unity_catalog.errors import ConversionError
from ossie_unity_catalog.yaml_emit import dump_yaml

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "inputs"
REPO = Path(__file__).resolve().parents[3]


def test_table_payloads_meet_the_server_create_rules(retail_model):
    bundle = convert_ossie_to_unity_catalog(retail_model).value
    for table in bundle["tables"]:
        for column in table["columns"]:
            field = json.loads(column["type_json"])
            assert field["name"] == column["name"]
            assert field["nullable"] == column["nullable"]
            assert field["metadata"] == {}
        if table["table_type"] == "METRIC_VIEW":
            assert table["view_dependencies"]["dependencies"]


def test_table_source_object_becomes_a_dotted_name():
    field = {"name": "customer_id", "expression": {"sql": "customer_id"}}
    model = {
        "version": "0.3.0.dev0",
        "name": "Dataset sources",
        "datasets": [
            {"name": "customers", "source": "crm.public.customers", "fields": [field]},
            {
                "name": "eu_customers",
                "source": {"kind": "table", "identifier": ["prod", "sales", "eu.customers"]},
                "fields": [field],
            },
            {
                "name": "refunds",
                "source": {"kind": "table", "identifier": ["refunds"]},
                "fields": [field],
            },
        ],
    }
    bundle = convert_ossie_to_unity_catalog(model).value
    sources = {view["name"]: view["yaml"]["source"] for view in bundle["metric_views"]}
    assert sources["customers_metrics"] == "crm.public.customers"
    assert sources["eu_customers_metrics"] == 'prod.sales."eu.customers"'
    assert sources["refunds_metrics"] == "refunds"
    restored = convert_unity_catalog_to_ossie(bundle, source_mode="unpacked").value
    restored_sources = {dataset["name"]: dataset["source"] for dataset in restored["datasets"]}
    assert restored_sources["eu_customers"] == 'prod.sales."eu.customers"'
    assert restored_sources["refunds"] == "refunds"


def test_unknown_source_kind_is_rejected():
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": {"kind": "query", "sql": "SELECT 1"},
                "fields": [{"name": "order_id", "expression": {"sql": "order_id"}}],
            }
        ],
    }
    with pytest.raises(ConversionError, match="kind 'query' is not supported"):
        convert_ossie_to_unity_catalog(model)


def test_metric_view_reads_the_dataset_source():
    field = {"name": "order_id", "expression": {"sql": "o_id"}, "datatype": "Integer"}
    dataset = {"name": "orders", "source": "sales.public.orders", "fields": [field]}
    model = {"version": "0.3.0.dev0", "name": "shop", "datasets": [dataset]}
    bundle = convert_ossie_to_unity_catalog(model).value
    view = bundle["metric_views"][0]
    assert view["yaml"]["source"] == "sales.public.orders"
    assert not any(table["table_type"] == "EXTERNAL" for table in bundle["tables"])
    stubbed = convert_ossie_to_unity_catalog(
        model, options=ConvertOptions(include_dataset_tables=True)
    ).value
    assert any(table["table_type"] == "EXTERNAL" for table in stubbed["tables"])
    assert stubbed["metric_views"][0]["yaml"]["source"] == "sales.public.orders"


def test_metric_view_members_fit_version_0_1(retail_model):
    bundle = convert_ossie_to_unity_catalog(retail_model).value
    for view in bundle["metric_views"]:
        assert view["yaml"]["version"] == "0.1"
        for member in view["yaml"]["dimensions"] + view["yaml"]["measures"]:
            assert set(member) == {"name", "expr"}
    restored = convert_unity_catalog_to_ossie(bundle).value
    orders = next(dataset for dataset in restored["datasets"] if dataset["name"] == "orders")
    revenue = next(metric for metric in orders["metrics"] if metric["name"] == "total_revenue")
    assert revenue.get("description")


def test_vendor_expression_is_not_made_portable():
    dax = {"dialect": "DAX", "expression": "SUM('Sales'[Amount])"}
    field = {"name": "amount", "expression": {"nonportable_dialects": [dax]}}
    dataset = {"name": "orders", "source": "sales.public.orders", "fields": [field]}
    model = {"version": "0.3.0.dev0", "name": "shop", "datasets": [dataset]}
    bundle = convert_ossie_to_unity_catalog(model).value
    dimensions = bundle["metric_views"][0]["yaml"]["dimensions"]
    assert dax["expression"] not in [item["expr"] for item in dimensions]
    restored = convert_unity_catalog_to_ossie(bundle, source_mode="unpacked").value
    for item in restored["datasets"][0]["fields"]:
        assert item["expression"].get("sql") != dax["expression"]
        assert item["expression"]["nonportable_dialects"] == [dax]


def test_colliding_field_names_are_rejected():
    dataset = {
        "name": "items",
        "source": "sales.public.items",
        "fields": [
            {"name": "item id", "expression": {"sql": "a1"}},
            {"name": "item_id", "expression": {"sql": "a2"}},
        ],
    }
    model = {"version": "0.3.0.dev0", "name": "shop", "datasets": [dataset]}
    with pytest.raises(ConversionError, match="item id.*item_id"):
        convert_ossie_to_unity_catalog(model)


def test_delimited_keys_round_trip():
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "buyers",
                "source": "sales.public.buyers",
                "primary_key": ["acct,id", "site"],
                "fields": [
                    {"name": "buyer=key", "expression": {"sql": "buyer_key"}},
                    {"name": "site", "expression": {"sql": "site"}},
                    {"name": "acct,id", "expression": {"sql": "acct_id"}},
                ],
            },
            {
                "name": "orders",
                "source": "sales.public.orders",
                "fields": [
                    {"name": "id", "expression": {"sql": "id"}},
                    {"name": "store", "expression": {"sql": "store"}},
                ],
            },
        ],
        "relationships": [
            {
                "name": "buyer",
                "from": "orders",
                "to": "buyers",
                "from_columns": ["id", "store"],
                "to_columns": ["buyer=key", "site"],
            }
        ],
    }
    bundle = convert_ossie_to_unity_catalog(model).value
    restored = convert_unity_catalog_to_ossie(bundle).value
    buyers = next(dataset for dataset in restored["datasets"] if dataset["name"] == "buyers")
    assert buyers["primary_key"] == ["acct,id", "site"]
    relationship = restored["relationships"][0]
    assert relationship["from_columns"] == ["id", "store"]
    assert relationship["to_columns"] == ["buyer=key", "site"]


def _validate_ossie(path: Path) -> None:
    validator = REPO / "ossie" / "validation" / "validate.py"
    if not validator.is_file():
        pytest.skip("ossie submodule is not initialized")
    uv = shutil.which("uv")
    if uv:
        command = [uv, "run", str(validator), str(path)]
    else:
        command = [sys.executable, str(validator), str(path)]
    completed = subprocess.run(command, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _add_filter(bundle: dict, predicate: str = "amount > 100") -> dict:
    view = next(item for item in bundle["metric_views"] if item["name"] == "orders_metrics")
    view["yaml"]["filter"] = predicate
    definition = dump_yaml(view["yaml"])
    view["table"]["view_definition"] = definition
    for table in bundle["tables"]:
        if table["name"] == "orders_metrics":
            table["view_definition"] = definition
    return bundle


def test_metric_view_filter_is_wrapped_into_dataset_source(tmp_path: Path):
    model_path = FIXTURES / "filtered_orders.ossie.yaml"
    bundle = convert_ossie_to_unity_catalog(model_path).value
    plain = convert_unity_catalog_to_ossie(bundle, source_mode="unpacked")
    filtered = convert_unity_catalog_to_ossie(_add_filter(bundle), source_mode="unpacked")
    assert plain.value["datasets"][0]["source"] == "retail.orders"
    assert filtered.value["datasets"][0]["source"] == (
        "SELECT * FROM retail.orders WHERE amount > 100"
    )
    assert filtered.value != plain.value
    assert [str(warning) for warning in filtered.warnings] == [
        "METRIC_VIEW_FILTER: datasets[orders]: metric view filter "
        '"amount > 100" was applied via a SELECT * ... WHERE source wrapper'
    ]
    output = tmp_path / "filtered.yaml"
    output.write_text(dump_yaml(filtered.value), encoding="utf-8")
    _validate_ossie(output)


def test_metric_view_filter_wraps_an_existing_sql_source():
    model = {
        "version": "0.3.0.dev0",
        "name": "filtered_orders",
        "datasets": [
            {
                "name": "orders",
                "source": "SELECT amount FROM retail.orders",
                "fields": [
                    {
                        "name": "amount",
                        "datatype": "Integer",
                        "expression": {"sql": "amount"},
                    }
                ],
            }
        ],
    }
    bundle = convert_ossie_to_unity_catalog(model).value
    restored = convert_unity_catalog_to_ossie(_add_filter(bundle), source_mode="unpacked").value
    assert restored["datasets"][0]["source"] == (
        "SELECT * FROM (SELECT amount FROM retail.orders) AS _mv WHERE amount > 100"
    )


def test_shared_filtered_metric_view_fixture_matches_python_and_rust(tmp_path: Path):
    fixture = FIXTURES / "filtered_metric_view"
    python_out = tmp_path / "python.yaml"
    rust_out = tmp_path / "rust.yaml"
    python = shutil.which("ossie-unity-catalog") or str(
        Path(__file__).resolve().parents[1] / ".venv" / "bin" / "ossie-unity-catalog"
    )
    rust = _rust_binary()
    python_run = subprocess.run(
        [
            python,
            "from-unity-catalog",
            "-i",
            str(fixture),
            "-o",
            str(python_out),
            "--source-mode",
            "unpacked",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    rust_run = subprocess.run(
        [
            str(rust),
            "from-unity-catalog",
            "-i",
            str(fixture),
            "-o",
            str(rust_out),
            "--source-mode",
            "unpacked",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert python_run.returncode == 0, python_run.stderr
    assert rust_run.returncode == 0, rust_run.stderr
    assert python_out.read_bytes() == rust_out.read_bytes()
    assert python_run.stderr == rust_run.stderr
    restored = yaml.safe_load(python_out.read_text(encoding="utf-8"))
    assert restored["datasets"][0]["source"] == "SELECT * FROM retail.orders WHERE amount > 100"
    assert "amount > 100" in python_run.stderr
    _validate_ossie(python_out)
    _validate_ossie(rust_out)


def _rust_binary() -> Path:
    configured = os.environ.get("OSSIE_UNITY_CATALOG_RS")
    candidates = [
        Path(configured) if configured else None,
        REPO / "unity-catalog" / "rust" / "target" / "debug" / "ossie-unity-catalog-rs",
        REPO / "unity-catalog" / "rust" / "target" / "release" / "ossie-unity-catalog-rs",
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return candidate
    which = shutil.which("ossie-unity-catalog-rs")
    if which:
        return Path(which)
    pytest.skip("build the Rust converter to compare filtered metric-view reverse output")
