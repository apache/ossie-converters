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

from ossie_hologres import hologres_to_ossie, ossie_to_hologres, render_ddl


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
    rel.update(
        {
            "cardinality": "OneToMany",
            "from": "c",
            "to": "o",
            "from_columns": ["tenant", "customer_id"],
            "to_columns": ["company", "customer_id"],
        }
    )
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
    doc["datasets"][0]["metrics"].append(
        {"name": "list_total", "expression": {"sql": "SUM(amount)"}}
    )
    metrics = ossie_to_hologres(doc)["tables"][0]["metrics"]
    assert metrics[0]["expr"] == "SUM(o.amount)"
    assert metrics[-1]["expr"] == "SUM(o.list_price)"


def test_field_named_source_does_not_hide_physical_columns(sales, tmp_path):
    sales["tables"][0]["dimensions"][0]["name"] = "source"
    model = hologres_to_ossie(sales)
    orders = model["datasets"][0]
    assert "source." not in orders["metrics"][0]["expression"]["sql"]
    assert [f["name"] for f in orders["fields"] if "dimension" in f] == ["source"]
    path = tmp_path / "source.yaml"
    path.write_text(yaml.safe_dump(model), encoding="utf-8")
    _, messages = Validator(Path(__file__).resolve().parents[2]).validate(path)
    assert not messages["errors"]
    view = ossie_to_hologres(model)
    assert view["tables"][0]["metrics"][0]["expr"] == 'SUM(o."amount")'


def test_reserved_key_column(sales):
    sales["tables"][0]["primary_key"]["columns"] = ["current_user"]
    model = hologres_to_ossie(sales)
    table = ossie_to_hologres(model)["tables"][0]
    assert table["primary_key"]["columns"] == ["current_user"]


@pytest.mark.parametrize("column", ["current_date", "current_user", "session_user", "select"])
def test_unqualifying_keyword_preserves_column(sales, column):
    sales["tables"][0]["dimensions"][0]["expr"] = f"o.{column}"
    view = ossie_to_hologres(hologres_to_ossie(sales))
    assert view["tables"][0]["dimensions"][0]["expr"] == f'o."{column}"'


def test_source_key_does_not_hide_metric_column(sales):
    sales["tables"][0]["primary_key"]["columns"] = ["source"]
    doc = hologres_to_ossie(sales)
    assert doc["datasets"][0]["primary_key"] != ["source"]
    assert ossie_to_hologres(doc)["tables"][0]["primary_key"]["columns"] == ["source"]


def test_reserved_table_alias():
    view = {
        "name": "v",
        "tables": [
            {
                "name": "select",
                "base_table": {"table": "orders"},
                "dimensions": [{"name": "d", "expr": '"select".x'}],
            }
        ],
    }
    ddl = render_ddl(ossie_to_hologres(hologres_to_ossie(view)))
    assert '"select"."d" AS "select"."x"' in ddl
