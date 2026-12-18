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

import yaml

from ossie_metabase.issues import IssueType
from ossie_metabase.metabase_to_ossie import metabase_to_ossie


def _by_name(items):
    return {item["name"]: item for item in items or []}


def test_import_rf_tree_validates(shop_rf, assert_valid_ossie):
    text, issues = metabase_to_ossie(shop_rf, model_name="shop")
    assert_valid_ossie(text)
    doc = yaml.safe_load(text)
    assert doc["name"] == "shop"
    datasets = _by_name(doc["datasets"])
    assert "orders" in datasets
    assert "customers" in datasets

    orders = datasets["orders"]
    assert orders["primary_key"] == ["ID"]
    fields = _by_name(orders["fields"])
    assert fields["CREATED_AT"]["dimension"]["is_time"] is True
    assert fields["TOTAL"]["datatype"] == "Float"

    # FK relationship
    rels = doc.get("relationships") or []
    assert any(r["from"] == "orders" and r["to"] == "customers" for r in rels)

    metrics = _by_name(orders.get("metrics") or [])
    assert "order_count" in metrics
    assert metrics["order_count"]["expression"]["sql"] == "COUNT(*)"
    assert "total_revenue" in metrics
    assert metrics["total_revenue"]["expression"]["sql"] == "SUM(TOTAL)"

    root_metrics = _by_name(doc.get("metrics") or [])
    assert "gross_revenue" in root_metrics
    assert root_metrics["gross_revenue"]["expression"]["sql"] == "SUM(orders.TOTAL)"

    # Question card skipped
    skipped = [i for i in issues if i.issue_type is IssueType.ENTITY_SKIPPED]
    assert any("question" in i.detail.lower() for i in skipped)


def test_import_compact_bundle(shop_bundle, assert_valid_ossie):
    text, issues = metabase_to_ossie(shop_bundle)
    assert_valid_ossie(text)
    doc = yaml.safe_load(text)
    datasets = _by_name(doc["datasets"])
    assert set(datasets) >= {"orders", "customers"}
    assert datasets["orders"]["primary_key"] == ["ID"]
    assert any(r["from"] == "orders" for r in doc.get("relationships") or [])
    # Bundle has one measure
    assert "order_count" in _by_name(datasets["orders"].get("metrics") or [])
    assert issues is not None
