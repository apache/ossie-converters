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
from inline_snapshot import snapshot
from ossie import OssieDataset, OssieDataType

from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.load_ossie_dataset import load_ossie_dataset
from tests.ossie_to_hex.utils import Quick
from tests.utils import problems_snapshot


@pytest.fixture
def ctx() -> ExportContext:
    ctx = ExportContext()
    ctx.set_ossie_dialect(None)
    return ctx


@pytest.fixture
def foo() -> OssieDataset:
    return Quick.dataset(
        name="foo",
        source="public.foo",
        fields=[("id", "String", "id")],
    )


def test_keeps_valid_fields(ctx: ExportContext) -> None:
    foo = Quick.dataset(
        name="foo",
        source="public.foo",
        fields=[("id", "String", "id")],
    )
    result = load_ossie_dataset(foo, ctx=ctx)
    assert result.name == foo.name
    assert result.fields is not None
    assert len(result.fields) == 1
    assert result.fields[0].name == "id"
    assert not ctx.problems


def test_preserves_fields_with_invalid_expressions(ctx: ExportContext) -> None:

    foo = Quick.dataset(
        name="foo",
        source="public.foo",
        fields=[
            ("good", "String", "id"),
            ("bad", "String", "SELECT FROM"),
        ],
    )
    result = load_ossie_dataset(foo, ctx=ctx)
    assert result.fields is not None
    assert result.fields == foo.fields
    assert ctx.problems


def test_loads_dataset_metric_with_default_datatype(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("orders", "amount")
    total = Quick.metric("total", None, "SUM(AMOUNT)")
    orders = Quick.dataset(
        "orders", "public.orders", [("amount", "Integer", "amount")], metrics=[total]
    )

    result = load_ossie_dataset(orders, ctx=ctx)

    assert result.metrics == [
        total.model_copy(update={"datatype": OssieDataType.DECIMAL})
    ]
    assert total.datatype is None
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[WARNING] Missing. Hex requires a datatype. Using default 'Decimal'.
Cause: ['orders', 'metrics', 'total', 'datatype']""")


def test_skips_only_dataset_metrics_without_usable_sql(ctx: ExportContext) -> None:
    opaque = Quick.metric("opaque", "Integer", [("OSSIE_SQL_2026", "COUNT(*)")])
    count = Quick.metric("order_count", "Integer", "COUNT(*)")
    orders = Quick.dataset("orders", "public.orders", [], metrics=[opaque, count])

    result = load_ossie_dataset(orders, ctx=ctx)

    assert result.metrics == [count]
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[ERROR] No usable expression: an OSSIE_SQL_2026 entry in nonportable_dialects is opaque, so the portable form must be the top-level sql
Cause: ['orders', 'metrics', 'opaque', 'expression', 'nonportable_dialects']""")


def test_reports_each_missing_field_before_dropping_the_metric(
    ctx: ExportContext,
) -> None:
    total = Quick.metric("total", "Integer", "SUM(amount) + SUM(tax)")
    orders = Quick.dataset("orders", "public.orders", [], metrics=[total])

    result = load_ossie_dataset(orders, ctx=ctx)

    assert result.metrics == []
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[ERROR] Field 'amount' not declared in dataset 'orders'
Cause: ['orders', 'metrics', 'total', 'expression', 'sql']

[ERROR] Field 'tax' not declared in dataset 'orders'
Cause: ['orders', 'metrics', 'total', 'expression', 'sql']""")
