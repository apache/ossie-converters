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

from pathlib import Path

import pytest
import yaml
from interop.checks import Validator

from ossie_hologres import hologres_to_ossie


def test_sales_import(sales, tmp_path):
    doc = hologres_to_ossie(sales)
    assert doc["description"] == "销售分析"
    orders, customers = doc["datasets"]
    assert (orders["name"], customers["name"]) == ("o", "c")
    assert orders["source"] == "demo.retail.orders"
    assert orders["primary_key"] == ["order_id"]
    assert customers["fields"][0]["description"] == "客户城市"
    total, count = orders["metrics"]
    assert total["description"] == "订单金额"
    assert total["expression"]["sql"] == "SUM(source.amount)"
    assert count["expression"]["sql"] == "COUNT(*)"
    assert customers["metrics"][0]["expression"]["sql"] == "SUM(source.credit_limit)"
    assert doc["relationships"] == [
        {
            "name": "order_customer",
            "from": "o",
            "to": "c",
            "from_columns": ["customer_id"],
            "to_columns": ["customer_id"],
            "cardinality": "ManyToOne",
        }
    ]
    path = tmp_path / "sales.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    _, messages = Validator(Path(__file__).resolve().parents[2]).validate(path)
    assert not messages["errors"]


def test_hidden_keys_are_not_dimensions(sales):
    orders, customers = hologres_to_ossie(sales)["datasets"]
    assert [f["name"] for f in orders["fields"] if "dimension" in f] == ["status_dim"]
    assert [f["name"] for f in customers["fields"] if "dimension" in f] == ["city_dim"]
    assert {f["name"] for f in orders["fields"]} == {"order_id", "customer_id", "status_dim"}


def test_unnamed_relationship_and_column_alias(sales):
    del sales["relationships"][0]["name"]
    sales["tables"][1]["dimensions"].append({"name": "id", "expr": "c.customer_id"})
    doc = hologres_to_ossie(sales)
    assert doc["relationships"][0]["name"]
    assert doc["relationships"][0]["to_columns"] == ["id"]
    assert doc["datasets"][1]["primary_key"] == ["id"]


@pytest.mark.parametrize(
    "change",
    [
        {"right_table": "missing"},
        {"relationship_type": "many_to_many"},
        {"relationship_columns": [{"left_column": "x", "right_column": "wrong"}]},
        {"relationship_columns": []},
    ],
)
def test_invalid_references(sales, change):
    sales["relationships"][0].update(change)
    with pytest.raises(ValueError, match="order_customer|relationship"):
        hologres_to_ossie(sales)


def test_foreign_alias_is_rejected(sales):
    sales["tables"][0]["metrics"][0]["expr"] = "SUM(c.credit_limit)"
    with pytest.raises(ValueError, match="total"):
        hologres_to_ossie(sales)


def test_postgres_only_expression(sales):
    sales["tables"][0]["metrics"][0]["expr"] = "sum((o.amount * (2)::numeric))"
    expression = hologres_to_ossie(sales)["datasets"][0]["metrics"][0]["expression"]
    assert "sql" not in expression
    (variant,) = expression["nonportable_dialects"]
    assert variant["dialect"] == "POSTGRES"
    assert "source.amount" in variant["expression"]
