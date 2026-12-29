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
import yaml
from conftest import assert_golden, fixture, warnings_of

from ossie_databricks import ConversionError, wrap_metric_view_in_ossie_model


@pytest.mark.parametrize("name", ["orders", "joins", "parameters"])
def test_wrap(name):
    result = wrap_metric_view_in_ossie_model(
        f"main.sales.{name}", fixture(f"{name}.metric_view.yaml")
    )
    model = yaml.safe_load(result.value)
    assert_golden(f"wrap_{name}", {"model": model, "warnings": warnings_of(result)})


def test_dataset_name():
    view = fixture("parameters.metric_view.yaml")
    result = wrap_metric_view_in_ossie_model("main.sales.orders", view, dataset_name="sales")
    dataset = yaml.safe_load(result.value)["datasets"][0]
    assert dataset["name"] == "sales"
    assert dataset["source"] == "main.sales.orders"


@pytest.mark.parametrize("key", ["dimensions", "fields"])
def test_wrap_rejects_nameless_dimension(key):
    view = {
        "version": "1.1",
        "source": "main.sales.orders",
        key: [{"name": "status", "expr": "source.status"}, {"expr": "source.* EXCEPT (status)"}],
    }
    with pytest.raises(ConversionError, match=rf"metric_views\[orders\]\.{key}\[1\].*named"):
        wrap_metric_view_in_ossie_model("main.sales.orders", view)


@pytest.mark.parametrize("key", ["dimensions", "fields"])
def test_wrap_preserves_display_names_without_setting_labels(key):
    view = yaml.safe_load(fixture("orders.metric_view.yaml"))
    view[key] = view.pop("dimensions")
    view["measures"][0]["display_name"] = "Total sales"
    result = wrap_metric_view_in_ossie_model("main.sales.orders", view)
    dataset = yaml.safe_load(result.value)["datasets"][0]
    field, metric = dataset["fields"][0], dataset["metrics"][0]
    assert field["display_name"] == "Order date"
    assert metric["display_name"] == "Total sales"
    assert "label" not in field and "label" not in metric
    assert field["expression"]["sql"] == "order_date"
    assert metric["expression"]["sql"] == "SUM(amount)"
