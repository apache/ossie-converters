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
from ossie import (
    OssieAIContextObject,
    OssieMetricExtendedMetadata,
    OssieNonportableExtension,
)

from ossie_hex.hex import HexDataType, HexVisibility
from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.convert_ossie_dataset_metric import (
    convert_ossie_dataset_metric,
)
from tests.ossie_to_hex.utils import Quick
from tests.utils import problems_snapshot


def test_count_without_field_references() -> None:
    ctx = ExportContext()
    ctx._set_dialects(None, "snowflake")
    ctx.hex_ids.set_for_dataset_metric("orders", "count", "count_2")
    count = Quick.metric(
        "count",
        None,
        "COUNT(*) + SUM(2)",
        description="Adjusted count",
        display_name="Order count",
        extended_metadata=OssieMetricExtendedMetadata(hidden=True),
    )

    measure = convert_ossie_dataset_metric(count, dataset_name="orders", ctx=ctx)

    assert measure is not None
    assert measure.id == "count_2"
    assert measure.name == "Order count"
    assert measure.description == "Adjusted count"
    assert measure.visibility == HexVisibility.INTERNAL
    assert measure.type == HexDataType.NUMBER
    assert measure.func_sql == snapshot("COUNT(*) + SUM(2)")
    assert not ctx.problems


def test_dataset_metric_reports_unsupported_metadata() -> None:
    ctx = ExportContext()
    ctx._set_dialects(None, "snowflake")
    ctx.hex_ids.set_for_dataset_metric("orders", "count", "count")
    count = Quick.metric(
        "count",
        "Integer",
        "COUNT(*)",
        ai_context=OssieAIContextObject(synonyms=("order count",)),
        nonportable_extensions=[
            OssieNonportableExtension(vendor_name="foo", data={"foo": "bar"})
        ],
    )

    measure = convert_ossie_dataset_metric(count, dataset_name="orders", ctx=ctx)

    assert measure is not None
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[WARNING] Not supported
Cause: ['count', 'ai_context']

[WARNING] Not supported
Cause: ['count', 'nonportable_extensions']""")


def test_converts_local_fields_with_their_final_ids() -> None:
    ctx = ExportContext()
    ctx._set_dialects(None, "snowflake")
    ctx.ossie_namespace.add_field("orders", "amount")
    ctx.ossie_namespace.add_field("orders", "tax")
    ctx.hex_ids.set_for_field("orders", "amount", "amount_2")
    ctx.hex_ids.set_for_field("orders", "tax", "tax")
    ctx.hex_ids.set_for_dataset_metric("orders", "total", "total")
    total = Quick.metric("total", "Integer", 'SUM(AMOUNT) + SUM("TAX")')

    measure = convert_ossie_dataset_metric(total, dataset_name="orders", ctx=ctx)

    assert measure is not None
    assert measure.func_sql == snapshot("SUM(${amount_2}) + SUM(${tax})")
    assert not ctx.problems


def test_preserves_dataset_metric_dialect() -> None:
    ctx = ExportContext()
    ctx._set_dialects("BIGQUERY", "bigquery")
    ctx.ossie_namespace.add_field("orders", "paid")
    ctx.hex_ids.set_for_field("orders", "paid", "paid")
    ctx.hex_ids.set_for_dataset_metric("orders", "count", "count")
    count = Quick.metric("count", "Integer", [("BIGQUERY", "COUNTIF(PAID)")])

    measure = convert_ossie_dataset_metric(count, dataset_name="orders", ctx=ctx)

    assert measure is not None
    assert measure.func_sql == snapshot("COUNTIF(${paid})")
    assert not ctx.problems


def test_reports_each_unresolved_field_and_omits_the_measure() -> None:
    ctx = ExportContext()
    ctx._set_dialects(None, "snowflake")
    ctx.ossie_namespace.add_field("orders", "amount")
    ctx.hex_ids.set_for_dataset_metric("orders", "total", "total")
    total = Quick.metric("total", "Integer", 'SUM(AMOUNT) + SUM("amount") + SUM(tax)')

    measure = convert_ossie_dataset_metric(total, dataset_name="orders", ctx=ctx)

    assert measure is None
    assert problems_snapshot(ctx.problems) == snapshot("""\
[ERROR] Unable to resolve field orders.AMOUNT to a Hex ID

[ERROR] Field '"amount"' not declared in dataset 'orders'

[ERROR] Field 'tax' not declared in dataset 'orders'""")


def test_source_column_and_field_can_share_a_name() -> None:
    ctx = ExportContext()
    ctx._set_dialects(None, "snowflake")
    ctx.ossie_namespace.add_field("orders", "amount")
    ctx.hex_ids.set_for_field("orders", "amount", "amount_2")
    ctx.hex_ids.set_for_dataset_metric("orders", "total", "total")
    total = Quick.metric(
        "total", "Integer", 'SUM(amount) - SUM(SOURCE.amount) + SUM("Source"."Tax")'
    )

    measure = convert_ossie_dataset_metric(total, dataset_name="orders", ctx=ctx)

    assert measure is not None
    assert measure.func_sql == snapshot('SUM(${amount_2}) - SUM(amount) + SUM("Tax")')
    assert not ctx.problems


def test_field_named_source_shadows_the_qualifier() -> None:
    ctx = ExportContext()
    ctx._set_dialects(None, "snowflake")
    ctx.ossie_namespace.add_field("orders", "Source")
    ctx.hex_ids.set_for_field("orders", "Source", "source")
    ctx.hex_ids.set_for_dataset_metric("orders", "total", "total")
    total = Quick.metric("total", "Integer", "SUM(source.amount) + COUNT(source)")

    measure = convert_ossie_dataset_metric(total, dataset_name="orders", ctx=ctx)

    assert measure is None
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Source column 'amount' cannot be referenced because the dataset declares a field named 'source'"
    )


def test_rejects_dataset_qualifiers_and_multipart_references() -> None:
    ctx = ExportContext()
    ctx._set_dialects(None, "snowflake")
    ctx.ossie_namespace.add_field("orders", "amount")
    ctx.hex_ids.set_for_dataset_metric("orders", "total", "total")
    total = Quick.metric(
        "total",
        "Integer",
        "SUM(orders.amount) + COUNT(customers.id) + SUM(db.source.tax)",
    )

    measure = convert_ossie_dataset_metric(total, dataset_name="orders", ctx=ctx)

    assert measure is None
    assert problems_snapshot(ctx.problems) == snapshot("""\
[ERROR] Reference 'orders.amount' must be a field name or 'source.column'

[ERROR] Reference 'customers.id' must be a field name or 'source.column'

[ERROR] Reference 'db.source.tax' has too many parts""")
