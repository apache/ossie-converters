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

from inline_snapshot import snapshot

from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.load_ossie_namespace import load_ossie_namespace
from tests.ossie_to_hex.utils import Quick
from tests.utils import problems_snapshot


def test_membership_uses_exact_declared_names() -> None:
    ctx = ExportContext()
    orders = Quick.dataset("orders", "public.orders", [("amount", "Integer", "amount")])
    customers = Quick.dataset("customers", "public.customers", [])
    sales = Quick.semantic_model("sales", [orders, customers], [], [])

    load_ossie_namespace(sales, ctx=ctx)

    assert ctx.ossie_namespace.has_dataset("customers")
    assert not ctx.ossie_namespace.has_dataset("CUSTOMERS")
    assert ctx.ossie_namespace.has_field("orders", "amount")
    assert not ctx.ossie_namespace.has_field("orders", "AMOUNT")


def test_registers_dataset_metrics_in_their_declaring_dataset() -> None:
    ctx = ExportContext()
    total = Quick.metric("total", "Integer", "COUNT(*)")
    orders = Quick.dataset("orders", "public.orders", [], metrics=[total])
    customers = Quick.dataset(
        "customers", "public.customers", [("total", "Integer", "total")]
    )
    sales = Quick.semantic_model("sales", [orders, customers], [], [])

    load_ossie_namespace(sales, ctx=ctx)

    assert ctx.ossie_namespace.has_dataset_metric("orders", "total")
    assert not ctx.ossie_namespace.has_dataset_metric("orders", "TOTAL")
    assert not ctx.ossie_namespace.has_dataset_metric("customers", "total")
    assert not ctx.ossie_namespace.has_field("orders", "total")
    assert not ctx.problems


def test_reports_dataset_metrics_that_share_a_name_with_a_field() -> None:
    ctx = ExportContext()
    orders = Quick.dataset(
        "orders",
        "public.orders",
        [("amount", "Integer", "amount"), ("tax", "Integer", "tax")],
        metrics=[
            Quick.metric("amount", "Integer", "COUNT(*)"),
            Quick.metric("Tax", "Integer", "COUNT(*)"),
        ],
    )
    sales = Quick.semantic_model("sales", [orders], [], [])

    load_ossie_namespace(sales, ctx=ctx)

    assert ctx.ossie_namespace.has_field("orders", "amount")
    assert ctx.ossie_namespace.has_dataset_metric("orders", "amount")
    assert [problem.code for problem in ctx.problems] == [
        "duplicate-name",
        "duplicate-name",
    ]
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[ERROR] Dataset metric 'amount' shares its name with a field in dataset 'orders'.
Cause: ['datasets', 'orders', 'metrics', 'amount']

[ERROR] Dataset metric 'Tax' shares its name with a field in dataset 'orders'.
Cause: ['datasets', 'orders', 'metrics', 'Tax']""")


def test_spaces_and_underscores_are_distinct_in_ossie_names() -> None:
    ctx = ExportContext()
    count = Quick.metric("Order Count", "Integer", "COUNT(*)")
    orders = Quick.dataset(
        "orders",
        "public.orders",
        [("order_count", "Integer", "order_count")],
        metrics=[count],
    )
    sales = Quick.semantic_model("sales", [orders], [], [])

    load_ossie_namespace(sales, ctx=ctx)

    assert ctx.ossie_namespace.has_field("orders", "order_count")
    assert ctx.ossie_namespace.has_dataset_metric("orders", "Order Count")
    assert not ctx.problems
