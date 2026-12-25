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
from ossie import OssieDialectExpression

from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.load_ossie_dialect_expression import (
    is_agg_call,
    parse_ossie_dialect_expression,
    validate_ossie_field_dialect_expression,
    validate_ossie_model_metric_dialect_expression,
)
from ossie_hex.util.parse_sql import SQLGlotDialect
from tests.ossie_to_hex.utils import Quick
from tests.utils import problems_snapshot


@pytest.fixture
def ctx() -> ExportContext:
    return ExportContext()


def test_valid_field_expression(ctx: ExportContext) -> None:
    expression = Quick.dialect_expression("OSSIE_SQL_2026", "id")
    result = validate_ossie_field_dialect_expression(expression, ctx=ctx)
    assert result is True
    assert not ctx.problems


def test_invalid_field_expression(ctx: ExportContext) -> None:
    expression = Quick.dialect_expression("OSSIE_SQL_2026", "SELECT FROM")
    result = validate_ossie_field_dialect_expression(expression, ctx=ctx)
    assert result is False
    assert problems_snapshot(ctx.problems) == snapshot(
        """\
[ERROR] Unable to parse: Expected table name but got None. Line 1, Col: 11.
  SELECT \x1b[4mFROM\x1b[0m\
"""
    )


def test_parses_valid_expression(ctx: ExportContext) -> None:
    expression = Quick.dialect_expression("OSSIE_SQL_2026", "id")
    result = parse_ossie_dialect_expression(expression, ctx=ctx)
    assert result is not None
    assert not ctx.problems


def test_valid_model_metric_expression(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("foo", "bar")
    expression = Quick.dialect_expression("OSSIE_SQL_2026", "SUM(foo.bar)")
    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)
    assert result is True
    assert not ctx.problems


def test_warns_about_unknown_field_reference(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("other", "bar")
    expression = Quick.dialect_expression("OSSIE_SQL_2026", "foo.bar")
    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)
    assert result is False
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Field expression references field not in semantic model: foo.bar"
    )


def test_invalid_model_metric_expression(ctx: ExportContext) -> None:
    expression = Quick.dialect_expression("OSSIE_SQL_2026", "SELECT FROM")
    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)
    assert result is False
    assert problems_snapshot(ctx.problems) == snapshot(
        """\
[ERROR] Unable to parse: Expected table name but got None. Line 1, Col: 11.
  SELECT \x1b[4mFROM\x1b[0m\
"""
    )


def test_uses_tsql_reader_for_mssql(ctx: ExportContext) -> None:
    expression = OssieDialectExpression.model_construct(
        dialect="MSSQL", expression="[amount]"
    )

    result = parse_ossie_dialect_expression(expression, ctx=ctx)

    assert result is not None
    assert result.dialect == SQLGlotDialect.TSQL
    assert result.expr.sql(dialect=result.dialect) == "[amount]"
    assert not ctx.problems


def test_uses_duckdb_reader_for_motherduck(ctx: ExportContext) -> None:
    expression = OssieDialectExpression.model_construct(
        dialect="MOTHERDUCK", expression="amount::INTEGER"
    )

    result = parse_ossie_dialect_expression(expression, ctx=ctx)

    assert result is not None
    assert result.dialect == SQLGlotDialect.DUCKDB
    assert not ctx.problems


def test_uses_generic_reader_for_unmapped_dialect(ctx: ExportContext) -> None:
    expression = OssieDialectExpression.model_construct(
        dialect="CUSTOM_DIALECT", expression="amount + 1"
    )

    result = parse_ossie_dialect_expression(expression, ctx=ctx)

    assert result is not None
    assert result.dialect is None
    assert expression.dialect == "CUSTOM_DIALECT"
    assert not ctx.problems


def test_preserves_quotes_in_unresolved_reference(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("foo", "bar")
    expression = Quick.dialect_expression("OSSIE_SQL_2026", 'SUM(foo."bar")')

    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)

    assert result is False
    assert problems_snapshot(ctx.problems) == snapshot(
        '[ERROR] Field expression references field not in semantic model: foo."bar"'
    )


def test_nonportable_dialect_uses_case_insensitive_matching(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("foo", "bar")
    expression = Quick.dialect_expression("SNOWFLAKE", 'SUM(FOO."bar")')

    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)

    assert result is True
    assert not ctx.problems


def test_ambiguous_dataset_qualifier(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("foo", "bar")
    ctx.ossie_namespace.add_field("Foo", "baz")
    expression = Quick.dialect_expression("OSSIE_SQL_2026", "SUM(FOO.bar)")

    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)

    assert result is False
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Ambiguous field reference: FOO.bar"
    )


def test_model_metric_can_reference_dataset_metrics_and_fields(
    ctx: ExportContext,
) -> None:
    ctx.ossie_namespace.add_dataset_metric("orders", "total")
    ctx.ossie_namespace.add_field("customers", "id")
    expression = Quick.dialect_expression(
        "OSSIE_SQL_2026", 'agg(ORDERS."TOTAL") / COUNT(DISTINCT customers.id)'
    )

    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)

    assert result is True
    assert not ctx.problems


def test_agg_requires_a_dataset_metric(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("orders", "amount")
    ctx.ossie_namespace.add_dataset_metric("orders", "total")
    expression = Quick.dialect_expression(
        "OSSIE_SQL_2026", 'AGG(orders.amount) + AGG(orders."total") + orders.total'
    )

    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)

    assert result is False
    assert problems_snapshot(ctx.problems) == snapshot("""\
[ERROR] Field expression references field not in semantic model: orders.total

[ERROR] AGG requires a reference to a dataset-scoped metric: orders.amount

[ERROR] AGG requires a reference to a dataset-scoped metric: orders."total"\
""")


def test_agg_takes_a_single_qualified_reference(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_dataset_metric("orders", "total")
    expression = Quick.dialect_expression(
        "OSSIE_SQL_2026",
        "AGG() + AGG(total) + AGG(db.orders.total) + AGG(orders.total + 1) + AGG(orders.total, orders.total)",
    )

    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)

    assert result is False
    assert problems_snapshot(ctx.problems) == snapshot("""\
[ERROR] Expected AGG(dataset.metric), got AGG()

[ERROR] Expected AGG(dataset.metric), got AGG(total)

[ERROR] Expected AGG(dataset.metric), got AGG(db.orders.total)

[ERROR] Expected AGG(dataset.metric), got AGG(orders.total + 1)

[ERROR] Expected AGG(dataset.metric), got AGG(orders.total, orders.total)\
""")


def test_agg_does_not_take_a_filter(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_dataset_metric("orders", "total")
    expression = Quick.dialect_expression(
        "OSSIE_SQL_2026", "AGG(orders.total) FILTER (WHERE TRUE)"
    )

    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)

    assert result is False
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] AGG does not support modifiers: AGG(orders.total) FILTER(WHERE TRUE)"
    )


def test_vendor_agg_is_not_an_ossie_metric_reference(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("orders", "amount")
    expression = Quick.dialect_expression("SNOWFLAKE", "AGG(orders.amount)")

    result = validate_ossie_model_metric_dialect_expression(expression, ctx=ctx)

    assert result is True
    assert not ctx.problems


def test_agg_can_appear_in_a_scalar_expression_but_not_another_aggregate(
    ctx: ExportContext,
) -> None:
    ctx.ossie_namespace.add_dataset_metric("orders", "total")
    scalar = Quick.dialect_expression(
        "OSSIE_SQL_2026", "COALESCE(AGG(orders.total), 0)"
    )
    nested = Quick.dialect_expression("OSSIE_SQL_2026", "SUM(AGG(orders.total))")

    result1 = validate_ossie_model_metric_dialect_expression(scalar, ctx=ctx)
    result2 = validate_ossie_model_metric_dialect_expression(nested, ctx=ctx)

    assert result1 is True
    assert result2 is False
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] AGG cannot appear inside another aggregate: AGG(orders.total)"
    )


def test_only_portable_sql_treats_agg_as_measure_evaluation(ctx: ExportContext) -> None:
    sql = "AGG(orders.total)"
    portable = Quick.dialect_expression("OSSIE_SQL_2026", sql)
    vendor = Quick.dialect_expression("SNOWFLAKE", sql)

    result1 = parse_ossie_dialect_expression(portable, ctx=ctx)
    result2 = parse_ossie_dialect_expression(vendor, ctx=ctx)

    assert result1 is not None
    assert result2 is not None
    assert result1.dialect == result2.dialect == SQLGlotDialect.SNOWFLAKE
    assert is_agg_call(result1.expr)
    assert not is_agg_call(result2.expr)
    assert not ctx.problems
