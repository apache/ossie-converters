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

"""The DDL and the warnings that README.md and CONVERSION.md quote are the converter's output.

Their examples are the model `tests/fixtures/shop.yaml`, small variants of it that each
change the model in one place, and `tests/fixtures/keys.yaml`, converted with the default
options (a helper view needs a view database: `ossie_src`). Every `sql` block of the two files
that is not a query (a query starts with `grain:` and an unquoted name), every line of a `text`
block (a warning), and every inline code span with ` AS ` or `REFERENCES` must appear in the
output of one of them.
"""

import copy
import re
from pathlib import Path

import pytest
import yaml

from ossie_phoenixai import convert_ossie_to_phoenixai

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
# The two documents that quote the converter's output.
DOCUMENTS = "\n".join(
    (ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "CONVERSION.md")
)
SHOP = yaml.safe_load((FIXTURES / "shop.yaml").read_text(encoding="utf-8"))


def _field(name, sql=None):
    return {"name": name, "expression": {"sql": sql or name}}


def _metric(name, sql, **extra):
    return {"name": name, "expression": {"sql": sql}, **extra}


def _dataset(document, name):
    return next(d for d in document["datasets"] if d["name"] == name)


def _placement(d):
    d["metrics"] += [
        _metric("avg_order", "AGG(orders.revenue) / COUNT(orders.order_id)"),
        _metric("orders_per_customer", "COUNT(orders.order_id) / COUNT(customers.customer_id)"),
    ]


def _window(d):
    _dataset(d, "orders")["metrics"].append(
        _metric("revenue_rank", "RANK() OVER (ORDER BY SUM(source.amount) DESC)")
    )
    d["metrics"].append(
        _metric("rank_share", "AGG(orders.revenue_rank) / AGG(customers.customer_count)")
    )


def _window_partition(d):
    _dataset(d, "orders")["metrics"].append(
        _metric(
            "customer_order_rank",
            "RANK() OVER (PARTITION BY customer_id ORDER BY SUM(source.amount) DESC)",
        )
    )


def _author_name(d):
    _dataset(d, "customers")["fields"].append(_field("orders__customer_id", "legacy_id"))


def _model_metric_in_main_view(d):
    d["metrics"].append(_metric("customer_count", "COUNT(DISTINCT orders.customer_id)"))


def _model_metric_in_base_view(d):
    d["metrics"].append(_metric("revenue", "COUNT(orders.order_id)"))


def _case_twins(d):
    _dataset(d, "customers")["fields"] += [
        _field("my col", '"my col"'),
        _field("My Col", '"My Col"'),
    ]


def _expressions(d):
    orders = _dataset(d, "orders")
    orders["fields"] += [
        _field("net_amount", "amount - COALESCE(discount, 0)"),
        _field("label", "order_id || '-' || customer_id"),
    ]
    orders["metrics"].append(_metric("net_revenue", "SUM(net_amount)"))
    d["metrics"].append(
        _metric("net_per_customer", "SUM(orders.net_amount) / AGG(customers.customer_count)")
    )


def _descriptions(d):
    d["description"] = "Orders and customers"
    _dataset(d, "orders")["metrics"][0].update(
        description="Total order amount", display_name="Revenue", ai_context={"synonyms": ["sales"]}
    )


def _layer3_rejected(d):
    d["metrics"] += [
        _metric("eu_orders", "COUNT(orders.order_id) FILTER (WHERE customers.region = 'EU')"),
        _metric("running_revenue", "SUM(AGG(orders.revenue)) OVER (ORDER BY orders.order_id)"),
        _metric("order_rows", "COUNT(*)"),
        _metric(
            "eu_order_count", "COUNT(CASE WHEN customers.region = 'EU' THEN orders.order_id END)"
        ),
        _metric("eu_only", "CASE WHEN customers.region = 'EU' THEN COUNT(orders.order_id) END"),
    ]


def _dataset_scoped_instead(d):
    _dataset(d, "customers")["metrics"].append(
        _metric("eu_customers", "COUNT(*) FILTER (WHERE region = 'EU')")
    )
    d["metrics"].append(
        _metric("revenue_per_eu_customer", "AGG(orders.revenue) / AGG(customers.eu_customers)")
    )


def _cast_in_grain(d):
    _dataset(d, "customers")["fields"].append(_field("profile", "CAST(profile AS VARCHAR)"))


def _query_source(d):
    _dataset(d, "orders")["source"] = (
        "SELECT order_id, customer_id, amount FROM sales.orders WHERE amount > 0"
    )


def _keyless(d):
    del _dataset(d, "orders")["primary_key"]


def _shop(edit=None):
    document = copy.deepcopy(SHOP)
    if edit:
        edit(document)
    return yaml.safe_dump(document, sort_keys=False)


CASES = {
    "shop": (_shop(), {}),
    "placement": (_shop(_placement), {}),
    "window": (_shop(_window), {}),
    "window with a partition": (_shop(_window_partition), {}),
    "a name the author wrote": (_shop(_author_name), {}),
    "a model metric in the main view": (_shop(_model_metric_in_main_view), {}),
    "a model metric in a base view": (_shop(_model_metric_in_base_view), {}),
    "case twins": (_shop(_case_twins), {}),
    "expressions": (_shop(_expressions), {}),
    "descriptions": (_shop(_descriptions), {}),
    "metrics Layer 3 rejects": (_shop(_layer3_rejected), {}),
    "dataset-scoped instead": (_shop(_dataset_scoped_instead), {}),
    "a cast in the grain": (_shop(_cast_in_grain), {}),
    "a query source": (_shop(_query_source), {}),
    "a query source with a view database": (_shop(_query_source), {"view_database": "ossie_src"}),
    "no key": (_shop(_keyless), {}),
    "keys": ((FIXTURES / "keys.yaml").read_text(encoding="utf-8"), {}),
}


def _outputs():
    sql, warnings = [], set()
    for text, options in CASES.values():
        result = convert_ossie_to_phoenixai(text, **options)
        sql.append(result.sql)
        warnings.update(str(warning) for warning in result.warnings)
    return sql, warnings


SQL, WARNINGS = _outputs()
BLOCKS = re.findall(r"^```(sql|text)\n(.*?)^```$", DOCUMENTS, flags=re.M | re.S)
DDL = [body for kind, body in BLOCKS if kind == "sql" and not re.match(r"grain: \[?\w", body)]
WARNING_LINES = [line for kind, body in BLOCKS if kind == "text" for line in body.splitlines()]
SPANS = [
    span
    for span in re.findall(r"`` (.+?) ``", DOCUMENTS)
    if " AS `" in span or "REFERENCES" in span
]


@pytest.mark.shape("conv.ddl-layout", "conv.public-names", "conv.helper-names")
def test_the_documents_quote_ddl():
    assert DDL and WARNING_LINES and SPANS


@pytest.mark.parametrize("block", DDL, ids=lambda block: block.splitlines()[0].strip()[:60])
@pytest.mark.shape("conv.ddl-layout", "conv.public-names", "conv.helper-names")
def test_each_ddl_block_is_converter_output(block):
    assert any(block in sql for sql in SQL), block


@pytest.mark.parametrize("line", WARNING_LINES, ids=lambda line: line[:60])
@pytest.mark.shape("conv.warning-format")
def test_each_quoted_warning_is_converter_output(line):
    assert line in WARNINGS, line


@pytest.mark.parametrize("span", SPANS, ids=lambda span: span[:60])
@pytest.mark.shape("conv.ddl-layout", "conv.public-names", "conv.helper-names")
def test_each_inline_ddl_span_is_converter_output(span):
    assert any(span in sql for sql in SQL), span
