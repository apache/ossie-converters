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

import pytest

from ossie_hologres import hologres_to_ossie, ossie_to_hologres


def test_sales_roundtrip(sales):
    original = hologres_to_ossie(sales)
    native = ossie_to_hologres(original)
    orders, customers = native["tables"]
    assert orders["base_table"] == sales["tables"][0]["base_table"]
    assert orders["primary_key"] == {"columns": ["order_id"]}
    assert orders["dimensions"] == [{"name": "status_dim", "expr": "o.status"}]
    assert customers["dimensions"] == sales["tables"][1]["dimensions"]
    assert [m["expr"] for m in orders["metrics"]] == ["SUM(o.amount)", "COUNT(*)"]
    assert native["relationships"][0]["relationship_columns"] == [
        {"left_column": "customer_id", "right_column": "customer_id"}
    ]
    assert hologres_to_ossie(native) == original


def test_composite_key_reversal(sales):
    sales["tables"][1]["primary_key"]["columns"] = ["tenant", "customer_id"]
    sales["relationships"][0]["relationship_columns"].insert(0, {"left_column": "company"})
    doc = hologres_to_ossie(sales)
    rel = doc["relationships"][0]
    rel.update({
        "cardinality": "OneToMany", "from": "c", "to": "o",
        "from_columns": ["tenant", "customer_id"], "to_columns": ["company", "customer_id"],
    })
    native = ossie_to_hologres(doc)
    link = native["relationships"][0]
    assert (link["left_table"], link["right_table"]) == ("o", "c")
    assert link["relationship_columns"] == [
        {"left_column": "company", "right_column": "tenant"},
        {"left_column": "customer_id", "right_column": "customer_id"},
    ]
    rel["from_columns"].reverse()
    with pytest.raises(ValueError, match="primary key"):
        ossie_to_hologres(doc)


def test_physical_column_shadowing(sales):
    sales["tables"][0]["dimensions"].append({"name": "amount", "expr": "o.list_price"})
    doc = hologres_to_ossie(sales)
    doc["datasets"][0]["metrics"].append({"name": "list_total", "expression": {"sql": "SUM(amount)"}})
    metrics = ossie_to_hologres(doc)["tables"][0]["metrics"]
    assert metrics[0]["expr"] == "SUM(o.amount)"
    assert metrics[-1]["expr"] == "SUM(o.list_price)"
