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

from ossie_hex.hex import hex_ref
from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.convert_ossie_dialect_expression import (
    convert_ossie_dialect_expression,
    convert_parsed_ossie_dialect_expression,
)
from ossie_hex.ossie_to_hex.load_ossie_dialect_expression import (
    parse_ossie_dialect_expression,
)
from ossie_hex.util.parse_sql import exp
from tests.ossie_to_hex.utils import Quick


def test_converts_without_resolver() -> None:
    dialect_expression = Quick.dialect_expression("OSSIE_SQL_2026", "amount")
    ctx = ExportContext()
    result = convert_ossie_dialect_expression(dialect_expression, resolve=None, ctx=ctx)
    assert result == snapshot("amount")
    assert not ctx.problems


def test_converts_with_no_references() -> None:
    dialect_expression = Quick.dialect_expression("OSSIE_SQL_2026", "SUM(1)")
    ctx = ExportContext()
    references: list[tuple[str, str]] = []

    def resolve(column: exp.Column) -> exp.Expression:
        references.append((column.table, column.name))
        ref = hex_ref(column.name, relation_id=column.table)
        return exp.Var(this=ref)

    result = convert_ossie_dialect_expression(
        dialect_expression,
        resolve=resolve,
        ctx=ctx,
    )

    assert result == snapshot("SUM(1)")
    assert references == []
    assert not ctx.problems


def test_converts_with_one_qualified_reference() -> None:
    dialect_expression = Quick.dialect_expression(
        "OSSIE_SQL_2026", "SUM(orders.amount)"
    )
    ctx = ExportContext()
    references: list[tuple[str, str]] = []

    def resolve(column: exp.Column) -> exp.Expression:
        references.append((column.table, column.name))
        ref = hex_ref(column.name, relation_id=column.table)
        return exp.Var(this=ref)

    result = convert_ossie_dialect_expression(
        dialect_expression,
        resolve=resolve,
        ctx=ctx,
    )

    assert result == snapshot("SUM(${orders.amount})")
    assert references == [("orders", "amount")]
    assert not ctx.problems


def test_converts_with_many_qualified_references() -> None:
    dialect_expression = Quick.dialect_expression(
        "OSSIE_SQL_2026",
        "SUM(orders.amount) + customers.id",
    )
    ctx = ExportContext()
    references: list[tuple[str, str]] = []

    def resolve(column: exp.Column) -> exp.Expression:
        references.append((column.table, column.name))
        ref = hex_ref(column.name, relation_id=column.table)
        return exp.Var(this=ref)

    result = convert_ossie_dialect_expression(
        dialect_expression,
        resolve=resolve,
        ctx=ctx,
    )

    assert result == snapshot("SUM(${orders.amount}) + ${customers.id}")
    assert references == [("orders", "amount"), ("customers", "id")]
    assert not ctx.problems


def test_resolver_receives_quoted_local_identifier() -> None:
    ctx = ExportContext()
    expression = Quick.dialect_expression("OSSIE_SQL_2026", 'SUM("Order Amount")')

    def resolve(column: exp.Column) -> exp.Expression:
        assert column.sql() == '"Order Amount"'
        ref = hex_ref("amount_2")
        return exp.Var(this=ref)

    result = convert_ossie_dialect_expression(expression, resolve=resolve, ctx=ctx)

    assert result == snapshot("SUM(${amount_2})")
    assert not ctx.problems


def test_checks_all_references_before_omitting_invalid_sql() -> None:
    ctx = ExportContext()
    expression = Quick.dialect_expression("OSSIE_SQL_2026", "SUM(amount) + SUM(tax)")
    references: list[str] = []

    def resolve(column: exp.Column) -> exp.Expression | None:
        references.append(column.name)
        return None

    result = convert_ossie_dialect_expression(expression, resolve=resolve, ctx=ctx)

    assert result is None
    assert references == ["amount", "tax"]


def test_agg_replaces_the_whole_call_and_resolves_its_argument_only_once() -> None:
    ctx = ExportContext()
    expression = Quick.dialect_expression(
        "OSSIE_SQL_2026", "AGG(orders.total) + SUM(orders.tax)"
    )
    parsed = parse_ossie_dialect_expression(expression, ctx=ctx)
    assert parsed is not None
    fields: list[str] = []
    metrics: list[str] = []

    def resolve(column: exp.Column) -> exp.Expression:
        fields.append(column.name)
        ref = hex_ref("tax_2")
        return exp.Var(this=ref)

    def resolve_agg(column: exp.Column) -> exp.Expression:
        metrics.append(column.name)
        ref = hex_ref("total_2")
        return exp.Var(this=ref)

    result = convert_parsed_ossie_dialect_expression(
        parsed.expr, parsed.dialect, resolve=resolve, resolve_agg=resolve_agg
    )

    assert result == snapshot("${total_2} + SUM(${tax_2})")
    assert fields == ["tax"]
    assert metrics == ["total"]
    assert parsed.expr.sql() == "AGG(orders.total) + SUM(orders.tax)"


def test_unresolved_agg_argument_is_not_retried_as_a_field() -> None:
    ctx = ExportContext()
    expression = Quick.dialect_expression(
        "OSSIE_SQL_2026", "AGG(orders.missing) + SUM(orders.tax)"
    )
    parsed = parse_ossie_dialect_expression(expression, ctx=ctx)
    assert parsed is not None
    fields: list[str] = []

    def resolve(column: exp.Column) -> exp.Expression:
        fields.append(column.name)
        return column

    result = convert_parsed_ossie_dialect_expression(
        parsed.expr, parsed.dialect, resolve=resolve, resolve_agg=lambda column: None
    )

    assert result is None
    assert fields == ["tax"]
