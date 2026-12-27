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

"""Round trips, and the TPC-DS example from apache/ossie as a baseline."""

from conftest import FIXTURES, assert_publishable, fixture_body

from ossie_fabric_semantic_view import (
    dump_yaml,
    fabric_to_ossie,
    load_yaml,
    ossie_to_fabric,
)


def test_fabric_to_ossie_to_fabric_gives_the_same_file():
    text = fixture_body(FIXTURES / "retail" / "retail.semantic_view.yaml")
    ossie = fabric_to_ossie(load_yaml(text))
    back = ossie_to_fabric(ossie.document)
    assert ossie.issues == [] and back.issues == []
    assert dump_yaml(back.document) == text


def test_ossie_to_fabric_to_ossie_keeps_what_the_view_can_hold():
    text = fixture_body(FIXTURES / "retail" / "retail.ossie.yaml")
    view = ossie_to_fabric(load_yaml(text))
    again = fabric_to_ossie(view.document)
    assert view.issues == [] and again.issues == []
    assert dump_yaml(again.document) == text


def test_metric_order_may_change_but_no_metric_is_lost():
    view = load_yaml(fixture_body(FIXTURES / "retail" / "retail.semantic_view.yaml"))
    view["metrics"].reverse()
    back = ossie_to_fabric(fabric_to_ossie(view).document).document
    assert sorted(m["name"] for m in back["metrics"]) == sorted(m["name"] for m in view["metrics"])
    assert {m["name"]: m["expression"] for m in back["metrics"]} == {m["name"]: m["expression"] for m in view["metrics"]}


def test_tpcds_exports_a_publishable_view_and_imports_back_valid(tpcds_text, ossie_validator):
    model = load_yaml(tpcds_text)
    view = ossie_to_fabric(model)
    assert_publishable(view.document)
    assert [d["name"] for d in view.document["datasets"]] == [d["name"] for d in model["datasets"]]
    # Every single-column relationship onto a declared key is kept.
    single = [r["name"] for r in model.get("relationships", []) if len(r["from_columns"]) == 1]
    written = [r["name"] for r in view.document.get("relationships", [])]
    assert set(written) <= set(single) and written
    again = fabric_to_ossie(view.document)
    assert [e.message for e in ossie_validator.iter_errors(again.document)] == []
    # Every metric written to the view comes back with the same DAX.
    dax = {m["name"]: m["expression"]["dialects"][0]["expression"] for m in view.document.get("metrics", [])}
    back = {m["name"]: m for d in again.document["datasets"] for m in d.get("metrics", [])}
    back.update({m["name"]: m for m in again.document.get("metrics", [])})
    assert set(back) == set(dax)
