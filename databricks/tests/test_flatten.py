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

"""Flatten a root dataset into one metric view with many-to-one joins."""

import copy

import pytest
import yaml
from conftest import FIXTURES, fixture

from ossie_databricks import ConversionError, WarningCode, flatten_ossie_dataset_to_metric_view
from ossie_databricks.cli import main


def _flatten(model, root="orders"):
    return flatten_ossie_dataset_to_metric_view(model, root=root)


def test_retail_orders_star_has_join_dimensions_and_measures():
    result = _flatten(fixture("retail.ossie.yaml"))
    view = yaml.safe_load(result.value)
    assert view["version"] == "1.1"
    assert view["source"] == "main.raw.orders"
    assert view["joins"] == [
        {
            "name": "customers",
            "source": "main.raw.customers",
            "on": "source.o_custkey = customers.c_custkey",
        }
    ]
    dimensions = {d["name"]: d["expr"] for d in view["dimensions"]}
    assert dimensions["order_id"] == "o_orderkey"
    assert dimensions["segment"] == "customers.c_mktsegment"
    assert dimensions["customer_id"] == "o_custkey"
    assert dimensions["customers_customer_id"] == "customers.c_custkey"
    measures = {m["name"]: m["expr"] for m in view["measures"]}
    assert measures["revenue"] == "SUM(amount)"
    assert measures["average_amount"] == "AVG(amount)"
    assert "MEASURE(revenue)" in measures["revenue_per_customer"]
    assert "customers_customer_id" in measures["revenue_per_customer"]
    assert not any(w.code == WarningCode.RELATIONSHIP_OMITTED for w in result.warnings)


def test_flatten_cli(tmp_path):
    out = tmp_path / "orders.yaml"
    argv = ["flatten", str(FIXTURES / "retail.ossie.yaml"), "--root", "orders", "-o", str(out)]
    assert main(argv) == 0
    view = yaml.safe_load(out.read_text())
    assert view["joins"][0]["name"] == "customers"
    assert view["joins"][0]["on"] == "source.o_custkey = customers.c_custkey"


def test_unknown_root_is_an_error():
    with pytest.raises(ConversionError, match="dataset 'missing'"):
        _flatten(fixture("retail.ossie.yaml"), root="missing")


def test_one_to_many_relationship_is_omitted_with_warning():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["relationships"] = [
        {
            "name": "customers_to_orders",
            "from": "customers",
            "to": "orders",
            "from_columns": ["customer_id"],
            "to_columns": ["customer_id"],
            "cardinality": "OneToMany",
        }
    ]
    result = _flatten(model, root="customers")
    view = yaml.safe_load(result.value)
    assert "joins" not in view
    assert any(
        w.code == WarningCode.RELATIONSHIP_OMITTED and "OneToMany" in w.message
        for w in result.warnings
    )


def test_fan_out_without_unique_key_is_omitted():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][1].pop("primary_key")
    result = _flatten(model)
    view = yaml.safe_load(result.value)
    assert "joins" not in view
    assert any(
        w.code == WarningCode.RELATIONSHIP_OMITTED and "fan out" in w.message
        for w in result.warnings
    )


def test_nested_snowflake_joins():
    model = {
        "version": "0.3.0.dev0",
        "name": "sales",
        "datasets": [
            {
                "name": "orders",
                "source": "main.raw.orders",
                "primary_key": ["order_id"],
                "fields": [
                    {"name": "order_id", "expression": {"sql": "o_orderkey"}},
                    {"name": "customer_id", "expression": {"sql": "o_custkey"}},
                ],
                "metrics": [{"name": "n", "expression": {"sql": "COUNT(*)"}}],
            },
            {
                "name": "customers",
                "source": "main.raw.customers",
                "primary_key": ["customer_id"],
                "fields": [
                    {"name": "customer_id", "expression": {"sql": "c_custkey"}},
                    {"name": "nation_id", "expression": {"sql": "c_nationkey"}},
                    {"name": "name", "expression": {"sql": "c_name"}},
                ],
            },
            {
                "name": "nations",
                "source": "main.raw.nations",
                "primary_key": ["nation_id"],
                "fields": [
                    {"name": "nation_id", "expression": {"sql": "n_nationkey"}},
                    {"name": "nation", "expression": {"sql": "n_name"}},
                ],
            },
        ],
        "relationships": [
            {
                "name": "orders_to_customers",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
            },
            {
                "name": "customers_to_nations",
                "from": "customers",
                "to": "nations",
                "from_columns": ["nation_id"],
                "to_columns": ["nation_id"],
            },
        ],
    }
    result = _flatten(model)
    view = yaml.safe_load(result.value)
    assert view["joins"] == [
        {
            "name": "customers",
            "source": "main.raw.customers",
            "on": "source.o_custkey = customers.c_custkey",
            "joins": [
                {
                    "name": "nations",
                    "source": "main.raw.nations",
                    "on": "customers.c_nationkey = nations.n_nationkey",
                }
            ],
        }
    ]
    dimensions = {d["name"]: d["expr"] for d in view["dimensions"]}
    assert dimensions["nation"] == "nations.n_name"
    assert dimensions["name"] == "customers.c_name"


def test_model_metric_outside_star_is_omitted():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"].append(
        {
            "name": "returns",
            "source": "main.raw.returns",
            "primary_key": ["return_id"],
            "fields": [
                {"name": "return_id", "expression": {"sql": "r_id"}},
                {"name": "amount", "expression": {"sql": "r_amount"}},
            ],
        }
    )
    model["metrics"].append({"name": "return_total", "expression": {"sql": "SUM(returns.amount)"}})
    original = copy.deepcopy(model)
    result = _flatten(model)
    assert model == original
    assert any(
        w.code == WarningCode.METRIC_OMITTED and w.path == "metrics[return_total]"
        for w in result.warnings
    )
    measures = {m["name"] for m in yaml.safe_load(result.value)["measures"]}
    assert "return_total" not in measures


def test_computed_join_key_is_an_error():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][0]["fields"][1]["expression"] = {"sql": "CAST(o_custkey AS STRING)"}
    with pytest.raises(ConversionError, match="plain source column"):
        _flatten(model)


def test_deploy_is_unchanged_without_joins():
    from ossie_databricks import deploy_ossie_model_to_databricks

    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][0]["metrics"] = [
        m for m in model["datasets"][0]["metrics"] if m["name"] != "discount"
    ]
    result = deploy_ossie_model_to_databricks(model, catalog="main", schema="sales")
    view = yaml.safe_load(result.value["metric_views/orders.yaml"])
    assert "joins" not in view
