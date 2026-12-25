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


def test_one_to_many_from_root_is_omitted_with_warning():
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
        w.code == WarningCode.RELATIONSHIP_OMITTED and "fan out" in w.message
        for w in result.warnings
    )


def test_one_to_many_reverse_is_joined_from_many_side():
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
    result = _flatten(model, root="orders")
    view = yaml.safe_load(result.value)
    assert view["joins"] == [
        {
            "name": "customers",
            "source": "main.raw.customers",
            "on": "source.o_custkey = customers.c_custkey",
        }
    ]
    assert not any(w.code == WarningCode.RELATIONSHIP_OMITTED for w in result.warnings)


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


def test_unreachable_dataset_metrics_are_omitted_with_warning():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    result = _flatten(model, root="customers")
    view = yaml.safe_load(result.value)
    assert "joins" not in view
    assert any(
        w.code == WarningCode.METRIC_OMITTED
        and w.path == "datasets[orders].metrics[revenue]"
        and "outside the flattened view" in w.message
        for w in result.warnings
    )
    measures = {m["name"] for m in view.get("measures") or []}
    assert "revenue" not in measures


def test_joined_dataset_metrics_are_omitted_with_warning():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][1]["metrics"] = [
        {"name": "customer_count", "expression": {"sql": "COUNT(*)"}}
    ]
    result = _flatten(model, root="orders")
    assert any(
        w.code == WarningCode.METRIC_OMITTED
        and w.path == "datasets[customers].metrics[customer_count]"
        and "joined datasets" in w.message
        for w in result.warnings
    )


def test_dataset_name_with_spaces_is_backtick_quoted_in_on():
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    model["datasets"][1]["name"] = "Customer Accounts"
    model["relationships"][0]["to"] = "Customer Accounts"
    result = _flatten(model, root="orders")
    view = yaml.safe_load(result.value)
    assert view["joins"] == [
        {
            "name": "Customer Accounts",
            "source": "main.raw.customers",
            "on": "source.o_custkey = `Customer Accounts`.c_custkey",
        }
    ]
    dimensions = {d["name"]: d["expr"] for d in view["dimensions"]}
    assert dimensions["segment"] == "`Customer Accounts`.c_mktsegment"


def test_composite_key_order_does_not_matter():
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
                    {"name": "segment", "expression": {"sql": "o_segment"}},
                ],
                "metrics": [{"name": "n", "expression": {"sql": "COUNT(*)"}}],
            },
            {
                "name": "customers",
                "source": "main.raw.customers",
                "primary_key": ["customer_id", "segment"],
                "fields": [
                    {"name": "customer_id", "expression": {"sql": "c_custkey"}},
                    {"name": "segment", "expression": {"sql": "c_mktsegment"}},
                    {"name": "name", "expression": {"sql": "c_name"}},
                ],
            },
        ],
        "relationships": [
            {
                "name": "orders_to_customers",
                "from": "orders",
                "to": "customers",
                "from_columns": ["segment", "customer_id"],
                "to_columns": ["segment", "customer_id"],
            }
        ],
    }
    result = _flatten(model)
    view = yaml.safe_load(result.value)
    assert view["joins"][0]["name"] == "customers"
    assert "source.o_segment = customers.c_mktsegment" in view["joins"][0]["on"]
    assert "source.o_custkey = customers.c_custkey" in view["joins"][0]["on"]
    assert any(d["name"] == "name" and d["expr"] == "customers.c_name" for d in view["dimensions"])
    assert not any(w.code == WarningCode.RELATIONSHIP_OMITTED for w in result.warnings)


def test_second_path_reports_already_joined():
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
                    {"name": "bill_to", "expression": {"sql": "o_bill_to"}},
                    {"name": "ship_to", "expression": {"sql": "o_ship_to"}},
                ],
                "metrics": [{"name": "n", "expression": {"sql": "COUNT(*)"}}],
            },
            {
                "name": "customers",
                "source": "main.raw.customers",
                "primary_key": ["customer_id"],
                "fields": [
                    {"name": "customer_id", "expression": {"sql": "c_custkey"}},
                    {"name": "name", "expression": {"sql": "c_name"}},
                ],
            },
        ],
        "relationships": [
            {
                "name": "orders_bill_to",
                "from": "orders",
                "to": "customers",
                "from_columns": ["bill_to"],
                "to_columns": ["customer_id"],
            },
            {
                "name": "orders_ship_to",
                "from": "orders",
                "to": "customers",
                "from_columns": ["ship_to"],
                "to_columns": ["customer_id"],
            },
        ],
    }
    result = _flatten(model)
    view = yaml.safe_load(result.value)
    assert len(view["joins"]) == 1
    assert any(
        w.code == WarningCode.RELATIONSHIP_OMITTED
        and "already joined through another relationship" in w.message
        for w in result.warnings
    )


@pytest.mark.parametrize("dataset_name", ["source", "SOURCE"])
def test_source_qualifier_stays_a_source_column_when_dataset_is_named_source(dataset_name):
    # Spec rule 2: `source.amount` is the source column even when the dataset declares a field
    # `amount`. Dropping the qualifier made `gross` read the field, so two metrics with
    # different meanings flattened to the same measure.
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": dataset_name,
                "source": "main.raw.orders",
                "fields": [{"name": "amount", "expression": {"sql": "net_amount"}}],
                "metrics": [
                    {"name": "net", "expression": {"sql": "SUM(amount)"}},
                    {"name": "gross", "expression": {"sql": f"SUM({dataset_name}.amount)"}},
                ],
            }
        ],
    }
    result = _flatten(model, root=dataset_name)
    view = yaml.safe_load(result.value)
    measures = {measure["name"]: measure["expr"] for measure in view["measures"]}
    assert measures == {"net": "SUM(amount)", "gross": f"SUM({dataset_name}.amount)"}
