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

from __future__ import annotations

import re
import shutil
import subprocess

import pytest
import yaml

from ossie_metabase.metabase_to_ossie import metabase_to_ossie
from ossie_metabase.ossie_to_metabase import ossie_to_metabase, write_metabase_tree

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def test_round_trip_import_export_bundle(shop_rf, assert_valid_ossie):
    ossie_text, _ = metabase_to_ossie(shop_rf, model_name="shop")
    assert_valid_ossie(ossie_text)

    files, issues = ossie_to_metabase(ossie_text, as_bundle=True, database="Shop DB")
    assert "bundle.yaml" in files
    bundle = yaml.safe_load(files["bundle.yaml"])
    assert bundle["ossie_metabase_bundle"] == 1
    assert bundle["database"] == "Shop DB"
    table_names = {t["name"] for t in bundle["tables"]}
    assert {"ORDERS", "CUSTOMERS"} <= table_names
    assert any(m["name"] == "Order Count" for m in bundle.get("measures") or [])
    assert issues is not None


def test_export_tree_paths(shop_rf, assert_valid_ossie):
    ossie_text, _ = metabase_to_ossie(shop_rf, model_name="shop")
    assert_valid_ossie(ossie_text)
    files, _ = ossie_to_metabase(ossie_text, database="Shop DB")
    # Table + fields + measures + root metric card
    assert any(p.endswith("/orders/orders.yaml") for p in files)
    assert any("/fields/id.yaml" in p for p in files)
    assert any("/measures/order_count.yaml" in p for p in files)
    assert any(p.startswith("collections/main/queries/") for p in files)


def test_export_measure_and_card_required_fields(shop_rf, assert_valid_ossie):
    ossie_text, _ = metabase_to_ossie(shop_rf, model_name="shop")
    assert_valid_ossie(ossie_text)
    files, _ = ossie_to_metabase(ossie_text, database="Shop DB")

    measures = [
        yaml.safe_load(content)
        for path, content in files.items()
        if "/measures/" in path
    ]
    assert measures
    for measure in measures:
        assert measure["name"]
        assert len(measure["entity_id"]) == 21
        assert _EMAIL_RE.match(measure["creator_id"]), measure["creator_id"]
        assert measure["definition"]["lib/type"] == "mbql/query"
        assert measure["serdes/meta"] == [{"model": "Measure"}]
        stage = measure["definition"]["stages"][0]
        assert stage["lib/type"] == "mbql.stage/mbql"
        assert "source-table" in stage
        assert len(stage["aggregation"]) == 1
        assert "filters" not in stage

    cards = [
        yaml.safe_load(content)
        for path, content in files.items()
        if path.startswith("collections/")
    ]
    assert cards
    for card in cards:
        assert card["type"] == "metric"
        assert card["display"] == "scalar"
        assert _EMAIL_RE.match(card["creator_id"]), card["creator_id"]
        assert card["visualization_settings"] == {}
        assert card["serdes/meta"] == [{"model": "Card"}]
        assert "dataset_query" in card


def test_export_preserves_creator_id(shop_rf, assert_valid_ossie):
    ossie_text, _ = metabase_to_ossie(shop_rf, model_name="shop")
    assert_valid_ossie(ossie_text)
    files, _ = ossie_to_metabase(ossie_text, database="Shop DB")
    measure = yaml.safe_load(
        next(c for p, c in files.items() if p.endswith("/measures/order_count.yaml"))
    )
    assert measure["creator_id"] == "converter@example.com"
    card = yaml.safe_load(
        next(c for p, c in files.items() if p.startswith("collections/"))
    )
    assert card["creator_id"] == "converter@example.com"
    assert card["collection_id"] == "cOlLeCtIoN00000000001"


def test_export_omits_null_schema_on_schemaless(tmp_path, assert_valid_ossie):
    ossie = """
version: 0.3.0.dev0
name: bare
datasets:
  - name: events
    source: Warehouse.events
    fields:
      - name: id
        datatype: Integer
        expression:
          nonportable_dialects:
            - dialect: ANSI_SQL
              expression: id
    primary_key: [id]
"""
    assert_valid_ossie(ossie)
    files, _ = ossie_to_metabase(ossie, database="Warehouse")
    table_path = next(p for p in files if p.endswith("/events/events.yaml"))
    assert "/schemas/" not in table_path
    table = yaml.safe_load(files[table_path])
    assert "schema" not in table


@pytest.mark.skipif(shutil.which("npx") is None, reason="npx not available")
def test_export_tree_passes_metabase_rf_validator(shop_rf, assert_valid_ossie, tmp_path):
    ossie_text, _ = metabase_to_ossie(shop_rf, model_name="shop")
    assert_valid_ossie(ossie_text)
    files, _ = ossie_to_metabase(ossie_text, database="Shop DB")
    out = tmp_path / "export"
    write_metabase_tree(files, out)
    result = subprocess.run(
        ["npx", "--yes", "@metabase/representations@latest", "validate-schema", "--folder", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "failed" not in result.stdout.lower() or "0 failed" in result.stdout
