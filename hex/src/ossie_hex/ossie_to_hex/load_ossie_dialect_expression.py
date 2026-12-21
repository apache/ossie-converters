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

from collections.abc import Mapping

from ossie import OssieDialectExpression

from ossie_hex.ossie import PORTABLE_OSSIE_DIALECT, OssieDialectName

from ..ossie.namespace import AmbiguousReference
from ..util.parse_sql import ParsedExpr, SQLGlotDialect, exp, parse_one
from .context import ExportContext
from .pick_ossie_dialect_expression import is_top_level_sql


def validate_ossie_field_dialect_expression(
    ossie_dialect_expression: OssieDialectExpression,
    *,
    ctx: ExportContext,
) -> bool:
    """Validate an Ossie dialect expression of an Ossie field.

    An expression is valid if it can be parsed according to its dialect.

    Returns whether the expression is valid.
    """
    parsed = parse_ossie_dialect_expression(ossie_dialect_expression, ctx=ctx)
    return parsed is not None


def validate_ossie_model_metric_dialect_expression(
    ossie_dialect_expression: OssieDialectExpression,
    *,
    ctx: ExportContext,
) -> bool:
    """Validate a dialect expression for a model-scoped metric.

    An expression is valid if
        - it can be parsed according to its dialect.
        - all referenced fields and dataset-scoped metrics are in the semantic model.

    Returns whether the expression is valid.
    """
    parsed = parse_ossie_dialect_expression(ossie_dialect_expression, ctx=ctx)
    if parsed is None:
        return False

    dialect = ossie_dialect_expression.dialect
    if not validate_model_metric_agg_calls(parsed.expr, ctx=ctx):
        return False

    valid = True
    for column in parsed.expr.find_all(exp.Column):
        metric_ref = is_agg_call(column.parent)
        try:
            if metric_ref:
                pair = ctx.ossie_namespace.resolve_dataset_metric_ref(
                    column, dialect=dialect
                )
            else:
                pair = ctx.ossie_namespace.resolve_column(column, dialect=dialect)
        except AmbiguousReference as e:
            ctx.error(str(e))
            valid = False
            continue
        if pair is None:
            reference = column.sql(dialect=parsed.dialect)
            if metric_ref:
                ctx.error(
                    f"AGG requires a reference to a dataset-scoped metric: {reference}"
                )
            else:
                ctx.error(
                    f"Field expression references field not in semantic model: {reference}"
                )
            valid = False
    return valid


def parse_ossie_dialect_expression(
    ossie_dialect_expression: OssieDialectExpression,
    *,
    ctx: ExportContext,
) -> ParsedExpr | None:
    """Parse an Ossie dialect expression.

    Returns the parsed expression, or None if the expression cannot be parsed.
    """
    dialect = _to_sqlglot_dialect(ossie_dialect_expression.dialect)
    # The text of a dialect entry is under its `expression` key, while the
    # top-level sql is the text itself.
    portable = is_top_level_sql(ossie_dialect_expression)
    scope = () if portable else ("expression",)
    with ctx.problem_scope(*scope):
        try:
            expr = parse_one(ossie_dialect_expression.expression, read=dialect)
        except Exception as e:  # noqa: BLE001
            ctx.error(f"Unable to parse: {e}")
            return None
    if portable:
        # The Snowflake reader parses both Ossie and vendor AGG as ordinary
        # functions. Only Ossie defines AGG as a measure evaluation.
        expr = expr.transform(_parse_ossie_agg, copy=False)
    return ParsedExpr(expr=expr, dialect=dialect)


def _to_sqlglot_dialect(ossie_dialect: OssieDialectName) -> SQLGlotDialect | None:
    """Return a specialized reader, or None to use SQLGlot's base parser."""
    return _SQLGLOT_DIALECT_MAP.get(ossie_dialect.upper())


_SQLGLOT_DIALECT_MAP: Mapping[OssieDialectName, SQLGlotDialect] = {
    # Approximate portable Ossie SQL with Snowflake (e.g. DATEADD/DATEDIFF).
    PORTABLE_OSSIE_DIALECT: SQLGlotDialect.SNOWFLAKE,
    "ALLOYDB": SQLGlotDialect.POSTGRES,
    "ATHENA": SQLGlotDialect.ATHENA,
    "BIGQUERY": SQLGlotDialect.BIGQUERY,
    "CLICKHOUSE": SQLGlotDialect.CLICKHOUSE,
    "DATABRICKS": SQLGlotDialect.DATABRICKS,
    "DUCKDB": SQLGlotDialect.DUCKDB,
    "MOTHERDUCK": SQLGlotDialect.DUCKDB,
    "MSSQL": SQLGlotDialect.TSQL,
    "MYSQL": SQLGlotDialect.MYSQL,
    "POSTGRES": SQLGlotDialect.POSTGRES,
    "PRESTODB": SQLGlotDialect.PRESTO,
    "REDSHIFT": SQLGlotDialect.REDSHIFT,
    "SNOWFLAKE": SQLGlotDialect.SNOWFLAKE,
    "SPARK": SQLGlotDialect.SPARK,
    "STARBURST": SQLGlotDialect.TRINO,
    "TABLEAU": SQLGlotDialect.TABLEAU,
    "TRINO": SQLGlotDialect.TRINO,
    "TSQL": SQLGlotDialect.TSQL,
}
"""Reader mappings for recognized identifiers; other identifiers use the base parser."""


def validate_ossie_dataset_metric_dialect_expression(
    ossie_dialect_expression: OssieDialectExpression,
    *,
    dataset_name: str,
    ctx: ExportContext,
) -> bool:
    """Validate a dialect expression for a dataset-scoped metric.

    The expression must parse and its references must resolve within the
    dataset that declares the metric.
    """
    parsed = parse_ossie_dialect_expression(ossie_dialect_expression, ctx=ctx)
    if parsed is None:
        return False

    valid = True
    for column in parsed.expr.find_all(exp.Column):
        name = resolve_dataset_metric_column(
            column,
            dataset_name=dataset_name,
            dialect=ossie_dialect_expression.dialect,
            ctx=ctx,
        )
        if name is None:
            valid = False
    return valid


def resolve_dataset_metric_column(
    column: exp.Column,
    *,
    dataset_name: str,
    dialect: OssieDialectName,
    ctx: ExportContext,
) -> str | None:
    """Resolve a column reference in a dataset-scoped metric.

    Return the declared field name for an unqualified reference or the physical
    column name for a source reference. Return None for an invalid reference.
    """
    try:
        if column.table:
            return _resolve_source_column(column, dataset_name=dataset_name, ctx=ctx)
        field_name = ctx.ossie_namespace.resolve_local_field(
            dataset_name, column, dialect=dialect
        )
    except AmbiguousReference as e:
        ctx.error(str(e))
        return None
    if field_name is None:
        ctx.error(f"Field '{column}' not declared in dataset '{dataset_name}'")
    return field_name


def _resolve_source_column(
    column: exp.Column, *, dataset_name: str, ctx: ExportContext
) -> str | None:
    """Resolve a source column reference in a dataset-scoped metric."""
    if column.db or column.catalog:
        ctx.error(f"Reference '{column}' has too many parts")
        return None
    if column.table.casefold() != "source" or not isinstance(
        column.this, exp.Identifier
    ):
        ctx.error(f"Reference '{column}' must be a field name or 'source.column'")
        return None

    # A field named source shadows the qualifier, even if it has no Hex ID.
    if ctx.ossie_namespace.resolve_field_ref(dataset_name, "source") is not None:
        ctx.error(
            f"Source column '{column.name}' cannot be referenced because "
            "the dataset declares a field named 'source'"
        )
        return None
    return column.name


def is_agg_call(node: exp.Expression | None) -> bool:
    """Identify an AGG call in a parsed Ossie SQL expression."""
    return isinstance(node, exp.AnonymousAggFunc) and node.name.upper() == "AGG"


def validate_model_metric_agg_calls(
    expr: exp.Expression, *, ctx: ExportContext
) -> bool:
    """Validate the form of AGG calls before resolving model metric references."""
    valid = True
    for call in expr.find_all(exp.AnonymousAggFunc, bfs=False):
        if not is_agg_call(call):
            continue
        args = call.expressions
        if (
            len(args) != 1
            or not isinstance(args[0], exp.Column)
            or not isinstance(args[0].this, exp.Identifier)
            or not args[0].table
            or args[0].db
            or args[0].catalog
            or isinstance(call.parent, exp.Dot)
        ):
            ctx.error(f"Expected AGG(dataset.metric), got {call}")
            valid = False
            continue

        # Hex cannot evaluate a measure reference inside another aggregate.
        if isinstance(call.find_ancestor(exp.AggFunc, exp.Query), exp.AggFunc):
            ctx.error(f"AGG cannot appear inside another aggregate: {call}")
            valid = False
            continue

        node: exp.Expression = call
        while isinstance(node.parent, exp.Paren):
            node = node.parent
        if isinstance(node.parent, _AGG_MODIFIERS) and node.parent.this is node:
            ctx.error(f"AGG does not support modifiers: {node.parent}")
            valid = False
    return valid


_AGG_MODIFIERS = (
    exp.Filter,
    exp.Window,
    exp.WithinGroup,
    exp.IgnoreNulls,
    exp.RespectNulls,
)
"""SQL clauses that cannot be applied to an Ossie AGG call."""


def _parse_ossie_agg(node: exp.Expression) -> exp.Expression:
    """Represent an Ossie AGG call as an aggregate in the parsed expression."""
    if isinstance(node, exp.Anonymous) and node.name.upper() == "AGG":
        call = exp.AnonymousAggFunc(**node.args)
        call.comments = node.comments
        call.update_positions(node)
        return call
    return node
