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

from typing import Any

from ossie import OssieMetric

from ..hex import (
    HexDataType,
    HexEntityId,
    HexMeasure,
    HexSql,
    HexVisibility,
    hex_ref,
)
from ..ossie import OssieDialectName
from ..ossie.namespace import AmbiguousReference
from ..util.parse_sql import exp
from .context import ExportContext, ModelMetricAnalysis, ModelMetricAssignment
from .convert_ossie_datatype import convert_ossie_datatype
from .convert_ossie_dialect_expression import (
    convert_parsed_ossie_dialect_expression,
)
from .load_ossie_dialect_expression import (
    is_agg_call,
    parse_ossie_dialect_expression,
    validate_model_metric_agg_calls,
)
from .pick_ossie_dialect_expression import (
    dialect_expressions_of,
    pick_ossie_dialect_expression,
)


def analyze_ossie_model_metric(
    ossie_model_metric: OssieMetric,
    *,
    ctx: ExportContext,
) -> ModelMetricAnalysis | None:
    """Return expression data needed to assign and convert a model-scoped metric."""

    with ctx.problem_scope(ossie_model_metric.name):
        with ctx.problem_scope("expression"):
            ossie_dialect_expression = pick_ossie_dialect_expression(
                dialect_expressions_of(ossie_model_metric.expression),
                ctx=ctx,
            )
            if ossie_dialect_expression is None:
                return
            parsed = parse_ossie_dialect_expression(
                ossie_dialect_expression,
                ctx=ctx,
            )
            if parsed is None:
                ctx.error("Unable to parse expression")
                return
            if not _resolve_references(
                parsed.expr, dialect=ossie_dialect_expression.dialect, ctx=ctx
            ):
                return

            dataset_names = _find_dataset_names(parsed.expr)
            if len(dataset_names) == 0:
                ctx.error("Referencing no datasets is not supported.")
            elif len(dataset_names) > 2:
                ctx.error(
                    "Referencing more than two datasets is not supported."
                    + f" Found {len(dataset_names)}: {', '.join(dataset_names)}."
                )

        return ModelMetricAnalysis(
            name=ossie_model_metric.name,
            expr=parsed.expr,
            dialect=parsed.dialect,
            dataset_names=dataset_names,
        )


def convert_ossie_model_metric(
    ossie_model_metric: OssieMetric,
    *,
    ctx: ExportContext,
) -> tuple[HexMeasure, HexEntityId] | None:
    """Convert and assign an analyzed Ossie model-scoped metric when possible."""

    with ctx.problem_scope(ossie_model_metric.name):
        spec: dict[str, Any] = {}
        source_model_id: HexEntityId | None = None

        spec["id"] = ctx.hex_ids.for_model_metric(ossie_model_metric.name)

        if ossie_model_metric.display_name:
            spec["name"] = ossie_model_metric.display_name

        if ossie_model_metric.description:
            spec["description"] = ossie_model_metric.description

        with ctx.problem_scope("datatype"):
            spec["type"] = convert_ossie_datatype(
                ossie_model_metric.datatype,
                HexDataType.NUMBER,
            )

        analysis = _get_model_metric_analysis(ossie_model_metric, ctx=ctx)
        assignment = ctx.assignment.for_model_metric(ossie_model_metric.name)
        if analysis is not None and assignment is not None:
            source_dataset_name = assignment.source
            source_model_id = ctx.hex_ids.for_dataset(source_dataset_name)
            if source_model_id is None:
                ctx.error(f"Source model not available: {source_dataset_name}")
                return None

        with ctx.problem_scope("expression"):
            spec["func_sql"] = _convert_model_metric_expression(
                analysis,
                assignment,
                ctx=ctx,
            )

        with ctx.problem_scope("extended_metadata"):
            if (
                ossie_model_metric.extended_metadata
                and ossie_model_metric.extended_metadata.hidden
            ):
                spec["visibility"] = HexVisibility.INTERNAL

        with ctx.problem_scope("ai_context"):
            if ossie_model_metric.ai_context is not None:
                ctx.warn("Not supported", code="ai-context")

        with ctx.problem_scope("nonportable_extensions"):
            if ossie_model_metric.nonportable_extensions is not None:
                ctx.warn("Not supported", code="custom-extensions")

        if spec["id"] is None or spec["func_sql"] is None or source_model_id is None:
            return None

        # not set:
        # - func_calc: Ossie does not express Hex calculation language

        return HexMeasure(**spec), source_model_id


def assign_ossie_model_metric(
    ossie_model_metric: OssieMetric,
    conversion: tuple[HexMeasure, HexEntityId] | None,
    *,
    ctx: ExportContext,
) -> None:
    if conversion is None:
        return
    with ctx.problem_scope(ossie_model_metric.name):
        hex_measure, hex_model_id = conversion
        hex_model = ctx.hex_model_by_id(hex_model_id)
        if hex_model is None:
            ctx.error(f"Unable to find model to attach measure. Model: {hex_model_id}")
            return
        hex_model.measures.append(hex_measure)


def _convert_model_metric_expression(
    analysis: ModelMetricAnalysis | None,
    assignment: ModelMetricAssignment | None,
    *,
    ctx: ExportContext,
) -> HexSql | None:
    if analysis is None or assignment is None:
        return None

    # A model-scoped metric can reference dimensions and measures locally
    # or through the relationship chosen during assignment.
    def resolve(column: exp.Column) -> exp.Expression:
        if not column.table:
            return column
        dataset_name, field_name = column.table, column.name
        dimension_id = ctx.hex_ids.for_field(dataset_name, field_name)
        if dimension_id is None:
            raise ResolveError(
                f"Unable to resolve field {dataset_name}.{field_name} to a Hex ID"
            )
        relation_id = _relation_id(dataset_name, assignment, ctx=ctx)
        ref = hex_ref(dimension_id, relation_id=relation_id)
        return exp.Var(this=ref)

    def resolve_agg(column: exp.Column) -> exp.Expression:
        dataset_name, metric_name = column.table, column.name
        measure_id = ctx.hex_ids.for_dataset_metric(dataset_name, metric_name)
        if measure_id is None:
            raise ResolveError(f"Unable to resolve dataset metric {column} to a Hex ID")
        relation_id = _relation_id(dataset_name, assignment, ctx=ctx)
        ref = hex_ref(measure_id, relation_id=relation_id)
        return exp.Var(this=ref)

    try:
        return convert_parsed_ossie_dialect_expression(
            analysis.expr,
            analysis.dialect,
            resolve=resolve,
            resolve_agg=resolve_agg,
        )
    except ResolveError as e:
        ctx.error(f"Unable to convert expression: {e}")
        return None


class ResolveError(ValueError):
    """Unable to resolve a model metric reference to a Hex ID."""


def _find_dataset_names(expr: exp.Expression) -> tuple[str, ...]:
    """Return unique, referenced dataset names in order."""

    return tuple(
        dict.fromkeys(
            node.table
            for node in expr.walk(bfs=False)
            if isinstance(node, exp.Column) and node.table
        )
    )


def _resolve_references(
    expr: exp.Expression,
    *,
    dialect: OssieDialectName,
    ctx: ExportContext,
) -> bool:
    """Use declared names for assignment and subsequent lookup of final Hex IDs."""
    if not validate_model_metric_agg_calls(expr, ctx=ctx):
        return False
    for column in expr.find_all(exp.Column):
        metric_ref = is_agg_call(column.parent)
        try:
            if metric_ref:
                pair = ctx.hex_ids.resolve_dataset_metric_ref(column, dialect=dialect)
            else:
                pair = ctx.hex_ids.resolve_column(column, dialect=dialect)
        except AmbiguousReference as e:
            ctx.error(str(e))
            return False
        if pair is None:
            kind = "dataset metric" if metric_ref else "field"
            ctx.error(f"Unable to resolve {kind} {column} to a Hex ID")
            return False
        dataset, member = pair
        column.set("table", exp.to_identifier(dataset))
        column.set("this", exp.to_identifier(member))
    return True


def _get_model_metric_analysis(
    ossie_model_metric: OssieMetric,
    *,
    ctx: ExportContext,
) -> ModelMetricAnalysis | None:
    """
    Safely retrieve the analysis for an Ossie model-scoped metric.

    Returns:
        ModelMetricAnalysis | None: The analysis object for the given metric,
        or None if the metric was not successfully analyzed (an error will
        have already been reported).
    """
    try:
        return ctx.analysis.for_model_metric(ossie_model_metric.name)
    except KeyError:
        # indicates a programming error by us; nothing the user can do about it
        ctx.fatal("Unexpected error.", internal_message="Should have been analyzed")
        return None


def _relation_id(
    dataset_name: str, assignment: ModelMetricAssignment, *, ctx: ExportContext
) -> HexEntityId | None:
    """Return the assigned relation's final Hex ID, or None for a local reference."""
    if dataset_name == assignment.source:
        return None
    if assignment.relationship is None:
        raise ResolveError(f"Metric assignment has no relationship to {dataset_name!r}")
    relation_id = ctx.hex_ids.for_relationship(assignment.relationship.name)
    if relation_id is None:
        raise ResolveError(
            f"Relationship {assignment.relationship.name!r} has no Hex ID"
        )
    return relation_id
