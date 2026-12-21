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
from ossie import (
    OssieAIContextObject,
    OssieMetricExtendedMetadata,
    OssieNonportableExtension,
)

from ossie_hex.hex import HexDataType, HexVisibility
from ossie_hex.ossie_to_hex.context import (
    ExportContext,
    ModelMetricAnalysis,
    ModelMetricAssignment,
)
from ossie_hex.ossie_to_hex.convert_ossie_model_metric import (
    analyze_ossie_model_metric,
    convert_ossie_model_metric,
)
from ossie_hex.util.parse_sql import SQLGlotDialect, parse_one
from tests.ossie_to_hex.utils import Quick
from tests.utils import problems_snapshot


@pytest.fixture
def ctx() -> ExportContext:
    ctx = ExportContext()
    ctx._set_dialects(None, "duckdb")
    ctx.ossie_namespace.add_field("bar", "baz")
    ctx.hex_ids.set_for_dataset("bar", "bar")
    ctx.hex_ids.set_for_field("bar", "baz", "baz")
    ctx.hex_ids.set_for_model_metric("foo", "foo")
    analysis = ModelMetricAnalysis("foo", parse_one("bar.baz"), None, ("bar",))
    ctx.analysis.set_for_model_metric(analysis.name, analysis)
    assignment = ModelMetricAssignment("foo", "bar", None)
    ctx.assignment.set_for_model_metric(assignment)
    return ctx


def test_preserve_name(ctx: ExportContext) -> None:
    name = "foo"
    foo = Quick.metric(name, "Integer", "bar.baz")

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    hex_measure, _ = result
    assert hex_measure.id == name
    assert not ctx.problems


def test_preserve_description(ctx: ExportContext) -> None:
    description = "Foo bar baz"
    foo = Quick.metric("foo", "Integer", "bar.baz", description=description)

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    hex_measure, _ = result
    assert hex_measure.description == description
    assert not ctx.problems


def test_preserve_display_name(ctx: ExportContext) -> None:
    foo = Quick.metric("foo", "Integer", "bar.baz", display_name="Foobar")

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    hex_measure, _ = result
    assert hex_measure.name == "Foobar"
    assert not ctx.problems


def test_hidden_model_metric_is_internal(ctx: ExportContext) -> None:
    extended_metadata = OssieMetricExtendedMetadata(hidden=True)
    foo = Quick.metric("foo", "Integer", "bar.baz", extended_metadata=extended_metadata)

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    hex_measure, _ = result
    assert hex_measure.visibility == HexVisibility.INTERNAL
    assert not ctx.problems


def test_not_hidden_model_metric_is_public(ctx: ExportContext) -> None:
    extended_metadata = OssieMetricExtendedMetadata(hidden=False)
    foo = Quick.metric("foo", "Integer", "bar.baz", extended_metadata=extended_metadata)

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    hex_measure, _ = result
    assert hex_measure.visibility == HexVisibility.PUBLIC
    assert not ctx.problems


def test_defaults_to_number_datatype(ctx: ExportContext) -> None:
    datatype = None
    foo = Quick.metric("foo", datatype, "bar.baz")

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    hex_measure, _ = result
    assert hex_measure.type == HexDataType.NUMBER
    assert not ctx.problems


def test_warns_about_ai_context(ctx: ExportContext) -> None:
    ai_context = OssieAIContextObject(synonyms=("bar", "baz"))
    foo = Quick.metric("foo", "Integer", "bar.baz", ai_context=ai_context)

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_warns_about_custom_extensions(ctx: ExportContext) -> None:
    custom_extension = OssieNonportableExtension(vendor_name="foo", data={"foo": "bar"})
    foo = Quick.metric(
        "foo",
        "Integer",
        "bar.baz",
        nonportable_extensions=[custom_extension],
    )

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_analyzes_expression_with_no_references(ctx: ExportContext) -> None:
    foo = Quick.metric("foo", "Integer", "COUNT(1)")

    analysis = analyze_ossie_model_metric(foo, ctx=ctx)

    assert analysis is not None
    assert analysis.expr.sql() == snapshot("COUNT(1)")
    assert analysis.dialect == SQLGlotDialect.SNOWFLAKE
    assert analysis.dataset_names == ()
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Referencing no datasets is not supported."
    )


def test_analyzes_expression_with_one_reference(ctx: ExportContext) -> None:
    foo = Quick.metric("foo", "Integer", "bar.baz")

    analysis = analyze_ossie_model_metric(foo, ctx=ctx)

    assert analysis is not None
    assert analysis.expr.sql() == snapshot("bar.baz")
    assert analysis.dialect == SQLGlotDialect.SNOWFLAKE
    assert analysis.dataset_names == ("bar",)
    assert not ctx.problems


def test_analyzes_expression_with_two_references(ctx: ExportContext) -> None:
    foo = Quick.metric("foo", "Integer", "bar.baz + baz.qux")

    ctx.ossie_namespace.add_field("baz", "qux")
    ctx.hex_ids.set_for_dataset("baz", "baz")
    ctx.hex_ids.set_for_field("baz", "qux", "qux")

    analysis = analyze_ossie_model_metric(foo, ctx=ctx)

    assert analysis is not None
    assert analysis.expr.sql() == snapshot("bar.baz + baz.qux")
    assert analysis.dialect == SQLGlotDialect.SNOWFLAKE
    assert analysis.dataset_names == ("bar", "baz")
    assert not ctx.problems


def test_analyzes_expression_with_many_references(ctx: ExportContext) -> None:
    foo = Quick.metric("foo", "Integer", "bar.baz + baz.qux + qux.corge")

    ctx.ossie_namespace.add_field("baz", "qux")
    ctx.hex_ids.set_for_dataset("baz", "baz")
    ctx.hex_ids.set_for_field("baz", "qux", "qux")
    ctx.ossie_namespace.add_field("qux", "corge")
    ctx.hex_ids.set_for_dataset("qux", "qux")
    ctx.hex_ids.set_for_field("qux", "corge", "corge")

    analysis = analyze_ossie_model_metric(foo, ctx=ctx)

    assert analysis is not None
    assert analysis.expr.sql() == snapshot("bar.baz + baz.qux + qux.corge")
    assert analysis.dialect == SQLGlotDialect.SNOWFLAKE
    assert analysis.dataset_names == ("bar", "baz", "qux")
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Referencing more than two datasets is not supported. Found 3: bar, baz, qux."
    )


def test_compiles_local_field_reference(ctx: ExportContext) -> None:
    foo = Quick.metric(
        "foo",
        "Integer",
        "bar.baz",
    )

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    hex_measure, hex_model_id = result
    assert hex_model_id == "bar"
    assert hex_measure.func_sql == snapshot("${baz}")
    assert not ctx.problems


def test_preserves_expression_dialect(ctx: ExportContext) -> None:
    ctx._set_dialects("BIGQUERY", "bigquery")
    foo = Quick.metric(
        "foo",
        "Integer",
        [("BIGQUERY", "COUNTIF(bar.baz)")],
    )

    analysis = ModelMetricAnalysis(
        "foo", parse_one("COUNTIF(bar.baz)"), SQLGlotDialect.BIGQUERY, ("bar",)
    )
    ctx.analysis.set_for_model_metric(analysis.name, analysis)

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    hex_measure, hex_model_id = result
    assert hex_model_id == "bar"
    assert hex_measure.func_sql == snapshot("COUNTIF(${baz})")
    assert not ctx.problems


def test_reports_missing_source_model() -> None:
    foo = Quick.metric("foo", "Integer", "bar.baz")

    ctx = ExportContext()
    ctx._set_dialects(None, "duckdb")
    ctx.hex_ids.set_for_model_metric("foo", "foo")
    analysis = ModelMetricAnalysis("foo", parse_one("bar.baz"), None, ("bar",))
    ctx.analysis.set_for_model_metric(analysis.name, analysis)
    assignment = ModelMetricAssignment("foo", "bar", None)
    ctx.assignment.set_for_model_metric(assignment)

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is None
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Source model not available: bar"
    )


def test_analysis_failure_reports_problem(ctx: ExportContext) -> None:
    metric = Quick.metric("invalid", "Integer", "SUM(bar.missing)")

    analysis = analyze_ossie_model_metric(metric, ctx=ctx)

    assert analysis is None
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[ERROR] Unable to resolve field bar.missing to a Hex ID
Cause: ['invalid', 'expression']""")


def test_analysis_failure_does_not_add_duplicate_problem(ctx: ExportContext) -> None:
    metric = Quick.metric("invalid", "Integer", "SUM(bar.missing)")

    analysis = analyze_ossie_model_metric(metric, ctx=ctx)
    initial_problems = ctx.problems
    ctx.analysis.set_for_model_metric(metric.name, analysis)

    result = convert_ossie_model_metric(metric, ctx=ctx)

    assert result is None
    assert ctx.problems == initial_problems


def test_quoted_lowercase_references(ctx: ExportContext) -> None:
    metrics = [
        Quick.metric("quoted_dataset", "Integer", 'SUM("bar".baz)'),
        Quick.metric("quoted_field", "Integer", 'SUM(bar."baz")'),
    ]

    analyses = [analyze_ossie_model_metric(metric, ctx=ctx) for metric in metrics]

    assert all(analysis is None for analysis in analyses)
    assert problems_snapshot(ctx.problems) == snapshot("""\
[ERROR] Unable to resolve field "bar".baz to a Hex ID

[ERROR] Unable to resolve field bar."baz" to a Hex ID\
""")


def test_analysis_groups_references_by_declared_dataset(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("bar", "Order ID")
    ctx.hex_ids.set_for_field("bar", "Order ID", "order_id")
    foo = Quick.metric("foo", "Integer", 'SUM(BAR.baz) / COUNT(bar."Order ID")')

    analysis = analyze_ossie_model_metric(foo, ctx=ctx)

    assert analysis is not None
    assert analysis.dataset_names == ("bar",)
    assert not ctx.problems


def test_ambiguous_metric_references(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("bar", "Baz")
    ctx.hex_ids.set_for_field("bar", "Baz", "baz_2")
    metrics = [
        Quick.metric("lowercase", "Integer", "SUM(bar.baz)"),
        Quick.metric("uppercase", "Integer", "SUM(BAR.BAZ)"),
        Quick.metric("quoted", "Integer", 'SUM("BAR"."BAZ")'),
    ]

    analyses = [analyze_ossie_model_metric(metric, ctx=ctx) for metric in metrics]

    assert all(analysis is None for analysis in analyses)
    assert problems_snapshot(ctx.problems) == snapshot("""\
[ERROR] Ambiguous field reference: bar.baz

[ERROR] Ambiguous field reference: BAR.BAZ

[ERROR] Ambiguous field reference: "BAR"."BAZ"\
""")


def test_declared_field_without_a_hex_id(ctx: ExportContext) -> None:
    ctx.ossie_namespace.add_field("bar", "amount")
    foo = Quick.metric("foo", "Integer", "SUM(bar.AMOUNT)")

    analysis = analyze_ossie_model_metric(foo, ctx=ctx)

    assert analysis is None
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Unable to resolve field bar.AMOUNT to a Hex ID"
    )


def test_agg_and_field_references_share_the_declared_dataset(
    ctx: ExportContext,
) -> None:
    ctx.ossie_namespace.add_dataset_metric("bar", "Total")
    ctx.hex_ids.set_for_dataset_metric("bar", "Total", "total")
    foo = Quick.metric("foo", "Integer", 'agg(BAR."TOTAL") + SUM(bar.baz)')

    analysis = analyze_ossie_model_metric(foo, ctx=ctx)

    assert analysis is not None
    assert analysis.dataset_names == ("bar",)
    assert not ctx.problems


def test_agg_does_not_accept_a_field_or_a_model_metric(ctx: ExportContext) -> None:
    field = Quick.metric("field", "Integer", "AGG(bar.baz)")
    model_metric = Quick.metric("model_metric", "Integer", "AGG(bar.foo)")

    result1 = analyze_ossie_model_metric(field, ctx=ctx)
    result2 = analyze_ossie_model_metric(model_metric, ctx=ctx)

    assert result1 is None
    assert result2 is None
    assert problems_snapshot(ctx.problems) == snapshot("""\
[ERROR] Unable to resolve dataset metric bar.baz to a Hex ID

[ERROR] Unable to resolve dataset metric bar.foo to a Hex ID\
""")


def test_invalid_agg_prevents_assignment(ctx: ExportContext) -> None:
    foo = Quick.metric("foo", "Integer", "AGG(bar.baz + 1)")

    analysis = analyze_ossie_model_metric(foo, ctx=ctx)

    assert analysis is None
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Expected AGG(dataset.metric), got AGG(bar.baz + 1)"
    )


def test_vendor_agg_preserves_the_function_and_converts_the_field(
    ctx: ExportContext,
) -> None:
    foo = Quick.metric("foo", "Integer", [("SNOWFLAKE", "AGG(bar.baz)")])
    analysis = analyze_ossie_model_metric(foo, ctx=ctx)
    ctx.analysis.set_for_model_metric(foo.name, analysis)

    result = convert_ossie_model_metric(foo, ctx=ctx)

    assert result is not None
    measure, _ = result
    assert measure.func_sql == snapshot("AGG(${baz})")
    assert not ctx.problems
