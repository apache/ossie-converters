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
from ossie import OssieDialect, OssieDialectExpression, OssieExpression

from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.load_ossie_expression import (
    load_ossie_field_expression,
    load_ossie_model_metric_expression,
)
from tests.ossie_to_hex.utils import Quick
from tests.utils import problems_snapshot


@pytest.fixture
def ctx() -> ExportContext:
    ctx = ExportContext()
    return ctx


@pytest.mark.parametrize(
    "dialect", ["OSSIE_SQL_2026", "ossie_sql_2026", "Ossie_Sql_2026"]
)
def test_opaque_entry_is_never_a_sql_candidate(
    ctx: ExportContext, dialect: str
) -> None:
    ctx.set_ossie_dialect(None)
    opaque = OssieDialectExpression(dialect=dialect, expression="SELECT FROM")
    with ctx.phase_scope("load"):
        for expression in (
            OssieExpression(sql="id", nonportable_dialects=[opaque]),
            OssieExpression(
                nonportable_dialects=[
                    opaque,
                    OssieDialectExpression(dialect="SNOWFLAKE", expression="id"),
                ]
            ),
        ):
            assert load_ossie_field_expression(expression, ctx=ctx) is expression
            assert not ctx.problems

        only_opaque = OssieExpression(nonportable_dialects=[opaque])
        assert load_ossie_field_expression(only_opaque, ctx=ctx) is None
        assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[ERROR] No usable expression: an OSSIE_SQL_2026 entry in nonportable_dialects is opaque, so the portable form must be the top-level sql
Cause: ['nonportable_dialects']\
""")


def test_reports_problems_in_top_level_sql_at_sql(ctx: ExportContext) -> None:
    """The candidate built from `sql` is not a `nonportable_dialects` entry."""
    ctx.set_ossie_dialect(None)
    opaque = OssieDialectExpression(dialect="OSSIE_SQL_2026", expression="id")
    field = OssieExpression(sql="SELECT FROM", nonportable_dialects=[opaque])
    metric = OssieExpression(sql="SUM(foo.missing)")

    with ctx.phase_scope("load"):
        assert load_ossie_field_expression(field, ctx=ctx) is field
        assert (
            load_ossie_model_metric_expression(
                metric, field_names=[("foo", "bar")], ctx=ctx
            )
            is metric
        )

    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[ERROR] Unable to parse: Expected table name but got None. Line 1, Col: 11.
  SELECT \x1b[4mFROM\x1b[0m
Cause: ['sql']

[ERROR] Field expression references field not in semantic model: foo.missing
Cause: ['sql']\
""")


def test_only_validates_preferred_field_variant(ctx: ExportContext) -> None:
    ctx.set_ossie_dialect(OssieDialect.ANSI_SQL)
    expression = Quick.expression(
        [
            ("DAX", "SELECT FROM"),  # Invalid, unused.
            ("ANSI_SQL", "id"),  # Valid, preferred.
        ]
    )

    result = load_ossie_field_expression(expression, ctx=ctx)

    assert result is expression
    assert not ctx.problems


def test_reports_invalid_preferred_variant(ctx: ExportContext) -> None:
    ctx.set_ossie_dialect(OssieDialect.ANSI_SQL)
    expression = Quick.expression(
        [
            ("DAX", "SELECT FROM"),  # Invalid, unused.
            ("ANSI_SQL", "SELECT FROM"),  # Invalid, preferred.
            ("SNOWFLAKE", "id"),  # Valid, unused.
        ]
    )

    result = load_ossie_field_expression(expression, ctx=ctx)

    assert result is expression
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[ERROR] Unable to parse: Expected table name but got None. Line 1, Col: 11.
  SELECT \x1b[4mFROM\x1b[0m
Cause: ['nonportable_dialects', 'ANSI_SQL', 'expression']\
""")


def test_only_validates_preferred_dialect(ctx: ExportContext) -> None:
    ctx.set_ossie_dialect(OssieDialect.ANSI_SQL)
    field_names = [("foo", "bar")]
    expression = Quick.expression(
        [
            ("DAX", "SUM(foo[missing])"),  # Invalid reference, unused.
            ("ANSI_SQL", "SUM(foo.bar)"),  # Valid, preferred.
        ]
    )

    result = load_ossie_model_metric_expression(
        expression, field_names=field_names, ctx=ctx
    )

    assert result is expression
    assert not ctx.problems


def test_reports_model_metric_expression_with_invalid_reference(
    ctx: ExportContext,
) -> None:
    ctx.set_ossie_dialect(OssieDialect.ANSI_SQL)
    field_names = [("foo", "bar")]
    expression = Quick.expression(
        [
            ("DAX", "SELECT FROM"),  # Invalid syntax, unused.
            ("ANSI_SQL", "SUM(foo.missing)"),  # Invalid reference, preferred.
            ("SNOWFLAKE", "SUM(foo.bar)"),  # Valid, unused.
        ]
    )

    result = load_ossie_model_metric_expression(
        expression, field_names=field_names, ctx=ctx
    )

    assert result is expression
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[ERROR] Field expression references field not in semantic model: foo.missing
Cause: ['nonportable_dialects', 'ANSI_SQL']\
""")


def test_preserves_freeform_field_dialect(ctx: ExportContext) -> None:
    ctx.set_ossie_dialect("UNKNOWN_DIALECT")
    # Simulate the newer SDK's string field while retaining the current pin.
    variant = OssieDialectExpression.model_construct(
        dialect="UNKNOWN_DIALECT", expression="id"
    )
    expression = OssieExpression(nonportable_dialects=[variant])

    with ctx.phase_scope("load"):
        result = load_ossie_field_expression(expression, ctx=ctx)

    assert result is expression
    assert result.nonportable_dialects is not None
    assert result.nonportable_dialects[0].dialect == "UNKNOWN_DIALECT"
    assert ctx.ossie_dialect == "UNKNOWN_DIALECT"
    assert not ctx.problems


def test_preserves_freeform_model_metric_dialect(ctx: ExportContext) -> None:
    ctx.set_ossie_dialect("UNKNOWN_DIALECT")
    variant = OssieDialectExpression.model_construct(
        dialect="UNKNOWN_DIALECT", expression="SUM(foo.bar)"
    )
    expression = OssieExpression(nonportable_dialects=[variant])

    with ctx.phase_scope("load"):
        result = load_ossie_model_metric_expression(
            expression, field_names=[("foo", "bar")], ctx=ctx
        )

    assert result is expression
    assert result.nonportable_dialects is not None
    assert result.nonportable_dialects[0].dialect == "UNKNOWN_DIALECT"
    assert not ctx.problems
