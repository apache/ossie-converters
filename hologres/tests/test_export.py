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

from ossie_hologres import hologres_to_ossie, ossie_to_hologres


@pytest.fixture
def doc(sales):
    return hologres_to_ossie(sales)


def test_metric_owner(doc):
    doc["metrics"] = [{"name": "cities", "expression": {"sql": "COUNT(DISTINCT C.city_dim)"}}]
    customers = ossie_to_hologres(doc)["tables"][1]
    assert customers["metrics"][-1] == {"name": "cities", "expr": "COUNT(DISTINCT c.city)"}


@pytest.mark.parametrize("func", ["SUM", "AVG", "MIN", "MAX", "COUNT"])
def test_computed_field(doc, func):
    orders = doc["datasets"][0]
    orders["fields"].append({"name": "net", "expression": {"sql": "price - tax"}})
    orders["metrics"][0]["expression"] = {"sql": f"{func}(net * source.qty)"}
    got = ossie_to_hologres(doc)["tables"][0]["metrics"][0]["expr"]
    assert got == f"{func}((o.price - o.tax) * o.qty)"


def test_string_literal_and_postgres_variant(doc):
    expression = doc["datasets"][0]["fields"][0]["expression"]
    expression["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": "other"},
        {"dialect": "POSTGRES", "expression": "CASE WHEN status = 'o.status' THEN id::text END"},
    ]
    dimension = ossie_to_hologres(doc)["tables"][0]["dimensions"][0]
    assert dimension["expr"] == "CASE WHEN o.status = 'o.status' THEN CAST(o.id AS TEXT) END"
    del expression["nonportable_dialects"][1]
    assert ossie_to_hologres(doc)["tables"][0]["dimensions"][0]["expr"] == "o.status"
    del expression["sql"]
    assert ossie_to_hologres(doc)["tables"][0]["dimensions"][0]["expr"] == "o.other"


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(o.order_id * c.customer_id)",
        "SUM(o.order_id) / COUNT(*)",
        "COUNT(*)",
        "AVG(o.order_id) OVER ()",
        "SUM(o.order_id) FILTER (WHERE true)",
        "SUM((SELECT 1))",
        "COUNT(o.unknown)",
        "COUNT(x.id)",
        "SUM(SUM(o.order_id))",
        "COUNT(DISTINCT o.order_id, o.status_dim)",
        "COUNT(o.order_id, o.status_dim)",
        "COUNT(*) ; DELETE FROM orders",
        "COUNT(random())",
        "COUNT($1)",
        "SUM(DISTINCT o.order_id)",
    ],
)
def test_unsupported_expression(doc, sql):
    doc["metrics"] = [{"name": "bad_metric", "expression": {"sql": sql}}]
    with pytest.raises(ValueError, match="bad_metric"):
        ossie_to_hologres(doc)


def test_source_qualifier_shadowed_by_field(doc):
    doc["datasets"][0]["fields"][0]["name"] = "Source"
    with pytest.raises(ValueError, match="source"):
        ossie_to_hologres(doc)


def test_true_division_only_for_portable_sql(doc):
    orders = doc["datasets"][0]
    orders["fields"][0]["expression"] = {"sql": "qty / 2"}
    orders["metrics"][0]["expression"] = {"sql": "SUM(source.qty / 2)"}
    table = ossie_to_hologres(doc)["tables"][0]
    assert table["dimensions"][0]["expr"] == "CAST(o.qty AS DECIMAL) / 2"
    assert table["metrics"][0]["expr"] == "SUM(CAST(o.qty AS DECIMAL) / 2)"
    orders["metrics"][0]["expression"]["nonportable_dialects"] = [
        {"dialect": "POSTGRES", "expression": "SUM(source.qty / 2)"}
    ]
    assert ossie_to_hologres(doc)["tables"][0]["metrics"][0]["expr"] == "SUM(o.qty / 2)"


@pytest.mark.parametrize("function", ["GREATEST", "LEAST"])
def test_portable_comparisons_propagate_null(doc, function):
    doc["datasets"][0]["fields"][0]["expression"] = {"sql": f"{function}(a, b)"}
    dimension = ossie_to_hologres(doc)["tables"][0]["dimensions"][0]
    assert dimension["expr"] == (
        f"CASE WHEN o.a IS NULL OR o.b IS NULL THEN NULL ELSE {function}(o.a, o.b) END"
    )


@pytest.mark.parametrize("value", [True, False])
def test_time_role_warning(doc, value):
    doc["datasets"][0]["fields"][0]["dimension"] = {"is_time": value}
    with pytest.warns(UserWarning, match="is_time"):
        ossie_to_hologres(doc)


def test_unusable_dialect(doc):
    doc["datasets"][0]["fields"][0]["expression"] = {
        "nonportable_dialects": [{"dialect": "SNOWFLAKE", "expression": "status"}]
    }
    with pytest.raises(ValueError, match="status_dim"):
        ossie_to_hologres(doc)


def test_computed_key_is_not_a_physical_column(doc):
    doc["datasets"][0]["primary_key"] = ["status_dim"]
    doc["datasets"][0]["fields"][0]["expression"] = {"sql": "UPPER(status)"}
    with pytest.raises(ValueError, match="status_dim"):
        ossie_to_hologres(doc)


@pytest.mark.parametrize("source", ["SELECT * FROM orders", "orders; DROP TABLE orders", "a.b.c.d"])
def test_reject_non_table_source(doc, source):
    doc["datasets"][0]["source"] = source
    with pytest.raises(ValueError, match="source"):
        ossie_to_hologres(doc)


def test_single_dataset_count_and_structured_source():
    doc = {
        "version": "0.3.0.dev0",
        "name": "v",
        "datasets": [{"name": "a", "source": {"kind": "table", "identifier": ["s", "t.x"]}}],
        "metrics": [{"name": "rows", "expression": {"sql": "COUNT(*)"}}],
    }
    (table,) = ossie_to_hologres(doc)["tables"]
    assert table["base_table"] == {"schema": "s", "table": "t.x"}
    assert table["metrics"] == [{"name": "rows", "expr": "COUNT(*)"}]


def test_tpcds():
    path = Path(__file__).resolve().parents[2] / "ossie/examples/tpcds_semantic_model.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="customer_lifetime_value"):
        ossie_to_hologres(doc)
    doc["metrics"] = doc["metrics"][:2]
    with pytest.warns(UserWarning) as warnings:
        view = ossie_to_hologres(doc)
    assert any("ai_context" in str(w.message) for w in warnings)
    assert len(view["tables"]) == 5
    assert len(view["relationships"]) == 4
    assert [m["expr"] for m in view["tables"][0]["metrics"]] == [
        "SUM(store_sales.ss_quantity)",
        "SUM(store_sales.ss_ext_sales_price)",
        "SUM(store_sales.ss_net_profit)",
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "COUNT()",
        "SUM(unnest(source.items))",
        "SUM(nextval('seq'))",
        "SUM(ROW_NUMBER())",
    ],
)
def test_invalid_aggregate_arguments(doc, sql):
    doc["datasets"][0]["metrics"][0]["expression"] = {"sql": sql}
    with pytest.raises(ValueError, match="total"):
        ossie_to_hologres(doc)


def test_one_to_one_rejected(doc):
    doc["relationships"][0]["cardinality"] = "OneToOne"
    with pytest.raises(ValueError, match="order_customer"):
        ossie_to_hologres(doc)


def test_duplicate_view_member(doc):
    doc["datasets"][1]["metrics"][0]["name"] = "total"
    with pytest.raises(ValueError, match="duplicate"):
        ossie_to_hologres(doc)
