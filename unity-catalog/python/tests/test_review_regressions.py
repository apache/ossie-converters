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


"""Regression tests for review findings on the Unity Catalog converter."""

from __future__ import annotations

import json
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
from ossie_unity_catalog.names import uc_ident
from ossie_unity_catalog.reverse import bundle_to_ossie
from ossie_unity_catalog.yaml_emit import dump_yaml

PYTHON_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = PYTHON_ROOT.parent / "fixtures" / "inputs"
STORAGE = ConvertOptions(storage_location="file:///tmp/ossie")


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


CALC_MODEL = """
version: 0.3.0.dev0
name: calc
datasets:
  - name: orders
    source: sales.public.orders
    fields:
      - name: amount
        datatype: Decimal
        expression:
          sql: amount
      - name: gross
        datatype: Decimal
        expression:
          sql: amount * 1.2
      - name: "true"
        datatype: String
        expression:
          sql: flag
      - name: "null"
        datatype: String
        expression:
          sql: missing
"""

SPACED_MODEL = """
version: 0.3.0.dev0
name: Sales  Model
datasets:
  - name: Order  Lines
    source: sales.public.lines
    fields:
      - name: id
        datatype: String
        expression:
          sql: id
"""

SYNONYM = "a" * 199 + "\u00e9"


def test_calculated_field_sql_survives_reverse(tmp_path: Path):
    model = _write(tmp_path / "calc.yaml", CALC_MODEL)
    bundle = convert_ossie_to_unity_catalog(model, options=STORAGE).value
    restored = bundle_to_ossie(bundle, source_mode="unpacked").value
    fields = {field["name"]: field for field in restored["datasets"][0]["fields"]}
    assert fields["gross"]["expression"]["sql"] == "amount * 1.2"
    assert fields["amount"]["expression"]["sql"] == "amount"
    assert fields["true"]["expression"]["sql"] == "flag"
    assert set(fields) == {"amount", "gross", "true", "null"}


def test_yaml_strings_that_look_typed_are_quoted(tmp_path: Path):
    model = _write(tmp_path / "calc.yaml", CALC_MODEL)
    bundle = convert_ossie_to_unity_catalog(model, options=STORAGE).value
    view = next(view for view in bundle["metric_views"] if view["name"] == "orders_metrics")
    text = dump_yaml(view["yaml"])
    assert 'version: "0.1"' in text
    assert 'name: "true"' in text
    assert 'name: "null"' in text
    loaded = yaml.safe_load(text)
    assert loaded["version"] == "0.1"
    assert [item["name"] for item in loaded["dimensions"]] == ["amount", "gross", "true", "null"]
    for value in ["0.1", "true", "null", "123", "yes", "2026-12-19", " x", ""]:
        assert yaml.safe_load(dump_yaml({"k": value}))["k"] == value


def test_runs_of_invalid_identifier_characters_collapse(tmp_path: Path):
    model = _write(tmp_path / "spaced.yaml", SPACED_MODEL)
    bundle = convert_ossie_to_unity_catalog(
        model,
        options=ConvertOptions(storage_location="file:///tmp/ossie", include_dataset_tables=True),
    ).value
    assert bundle["schema"]["name"] == "Sales_Model"
    assert [
        table["name"] for table in bundle["tables"] if table["table_type"] != "METRIC_VIEW"
    ] == ["Order_Lines"]
    assert uc_ident("Sales  Model") == "Sales_Model"


def test_long_unicode_synonym_is_clipped_by_characters(tmp_path: Path):
    model = _write(
        tmp_path / "syn.yaml",
        "version: 0.3.0.dev0\nname: syn\ndatasets:\n  - name: orders\n"
        "    source: sales.public.orders\n    ai_context:\n      synonyms: ['"
        + SYNONYM
        + "']\n    fields:\n      - name: id\n        expression:\n          sql: id\n",
    )
    bundle = convert_ossie_to_unity_catalog(
        model,
        options=ConvertOptions(storage_location="file:///tmp/ossie", include_dataset_tables=True),
    ).value
    orders = next(table for table in bundle["tables"] if table["name"] == "orders")
    synonyms = (orders.get("properties") or {}).get("ossie.synonyms", "").split(",")
    assert synonyms == [SYNONYM[:200]]


def test_installed_wheel_cli_converts_outside_the_checkout(tmp_path: Path, retail_model):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    dist = tmp_path / "dist"
    subprocess.run(
        [uv, "build", "--out-dir", str(dist)], cwd=PYTHON_ROOT, check=True, capture_output=True
    )
    wheel = next(dist.glob("*.whl"))
    venv = tmp_path / "venv"
    subprocess.run([uv, "venv", str(venv)], check=True, capture_output=True)
    python = venv / "bin" / "python"
    subprocess.run(
        [uv, "pip", "install", "--python", str(python), str(wheel)], check=True, capture_output=True
    )
    completed = subprocess.run(
        [
            str(venv / "bin" / "ossie-unity-catalog"),
            "to-unity-catalog",
            "-i",
            str(retail_model),
            "-o",
            str(tmp_path / "out"),
            "--storage-location",
            "file:///tmp/ossie",
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / "out" / "bundle.json").is_file()


def _buyer_field(model: dict) -> dict:
    buyers = next(dataset for dataset in model["datasets"] if dataset["name"] == "buyers")
    return next(field for field in buyers["fields"] if field["name"] == "buyer")


def _validate_ossie(path: Path) -> None:
    validator = Path(__file__).resolve().parents[3] / "ossie" / "validation" / "validate.py"
    if not validator.is_file():
        pytest.skip("ossie submodule is not initialized")
    uv = shutil.which("uv")
    if uv:
        command = [uv, "run", str(validator), str(path)]
    else:
        command = [sys.executable, str(validator), str(path)]
    completed = subprocess.run(command, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_field_display_name_round_trips(tmp_path: Path):
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "buyers",
                "source": "sales.public.buyers",
                "fields": [
                    {
                        "name": "buyer",
                        "datatype": "String",
                        "description": "Buyer identifier",
                        "display_name": "Buyer label",
                        "expression": {"sql": "buyer"},
                    }
                ],
            }
        ],
    }
    source = tmp_path / "display.yaml"
    source.write_text(yaml.safe_dump(model), encoding="utf-8")
    _validate_ossie(source)
    bundle = convert_ossie_to_unity_catalog(model).value
    records = json.loads(bundle["metric_views"][0]["table"]["properties"]["ossie.fields"])
    buyer_record = next(record for record in records if record["name"] == "buyer")
    assert buyer_record["display_name"] == "Buyer label"
    assert "extended_metadata" not in buyer_record
    for member in bundle["metric_views"][0]["yaml"]["dimensions"]:
        assert set(member) == {"name", "expr"}
    restored = convert_unity_catalog_to_ossie(bundle).value
    buyer = _buyer_field(restored)
    assert buyer["display_name"] == "Buyer label"
    assert buyer["description"] == "Buyer identifier"
    assert "extended_metadata" not in buyer
    output = tmp_path / "display-restored.yaml"
    output.write_text(dump_yaml(restored), encoding="utf-8")
    _validate_ossie(output)


def test_field_extended_metadata_round_trips(tmp_path: Path):
    metadata = {
        "hidden": True,
        "group_labels": ["Buyer", "CRM"],
        "default_aggregation": "none",
    }
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "buyers",
                "source": "sales.public.buyers",
                "fields": [
                    {
                        "name": "buyer",
                        "datatype": "String",
                        "description": "Buyer identifier",
                        "expression": {"sql": "buyer"},
                        "extended_metadata": metadata,
                    },
                    {
                        "name": "region",
                        "datatype": "String",
                        "expression": {"sql": "region"},
                    },
                ],
            }
        ],
    }
    source = tmp_path / "extended.yaml"
    source.write_text(yaml.safe_dump(model), encoding="utf-8")
    _validate_ossie(source)
    bundle = convert_ossie_to_unity_catalog(model).value
    records = json.loads(bundle["metric_views"][0]["table"]["properties"]["ossie.fields"])
    buyer_record = next(record for record in records if record["name"] == "buyer")
    region_record = next(record for record in records if record["name"] == "region")
    assert buyer_record["extended_metadata"] == metadata
    assert "display_name" not in buyer_record
    assert "display_name" not in region_record
    assert "extended_metadata" not in region_record
    restored = convert_unity_catalog_to_ossie(bundle).value
    buyer = _buyer_field(restored)
    region = next(field for field in restored["datasets"][0]["fields"] if field["name"] == "region")
    assert buyer["extended_metadata"] == metadata
    assert "display_name" not in buyer
    assert "display_name" not in region
    assert "extended_metadata" not in region
    output = tmp_path / "extended-restored.yaml"
    output.write_text(dump_yaml(restored), encoding="utf-8")
    _validate_ossie(output)


def test_field_display_name_and_extended_metadata_round_trip_together(tmp_path: Path):
    source = FIXTURES / "field_metadata.ossie.yaml"
    original = yaml.safe_load(source.read_text(encoding="utf-8"))
    _validate_ossie(source)
    bundle = convert_ossie_to_unity_catalog(source).value
    restored = convert_unity_catalog_to_ossie(bundle).value
    original_buyer = _buyer_field(original)
    restored_buyer = _buyer_field(restored)
    assert restored_buyer["display_name"] == original_buyer["display_name"]
    assert restored_buyer["extended_metadata"] == original_buyer["extended_metadata"]
    region = next(field for field in restored["datasets"][0]["fields"] if field["name"] == "region")
    assert "display_name" not in region
    assert "extended_metadata" not in region
    output = tmp_path / "together-restored.yaml"
    output.write_text(dump_yaml(restored), encoding="utf-8")
    _validate_ossie(output)
