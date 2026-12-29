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

from ossie import OssieDialect, OssieDialectExpression, OssieExpression

from ossie_hex.ossie import OssieDialectName

from .context import ExportContext
from .load_ossie_dialect_expression import (
    validate_ossie_dataset_metric_dialect_expression,
    validate_ossie_field_dialect_expression,
    validate_ossie_model_metric_dialect_expression,
)
from .pick_ossie_dialect_expression import (
    OPAQUE_ONLY_MESSAGE,
    dialect_expressions_of,
    has_only_opaque_entries,
    is_top_level_sql,
    pick_ossie_dialect_expression,
)


def load_ossie_field_expression(
    ossie_expression: OssieExpression,
    *,
    ctx: ExportContext,
) -> OssieExpression | None:
    """Load an Ossie expression declared on an Ossie field.

    Attempts to find the preferred dialect and validates the expression.

    Returns the original expression regardless of validation problems, or None if
    it has no dialect expressions.
    """
    # ASSUMPTION: Ossie field expressions are only allowed to reference underlying
    # physical columns (on database table/view/query) and do not contain logical
    # field references (Ossie FieldExpr of any shape). So we do nothing to validate
    # the parsed output of the dialect expression(s).
    choice = _pick(ossie_expression, ctx=ctx)
    if choice is None:
        return None
    with ctx.problem_scope(*_scope_of(choice)):
        validate_ossie_field_dialect_expression(choice, ctx=ctx)
    return ossie_expression


def load_ossie_model_metric_expression(
    expression: OssieExpression,
    *,
    ctx: ExportContext,
) -> OssieExpression:
    """Load the expression of a model-scoped metric.

    Attempts to find the preferred dialect and validates the expression.

    Returns the original expression regardless of validation problems.
    """
    choice = _pick(expression, ctx=ctx)
    if choice is not None:
        with ctx.problem_scope(*_scope_of(choice)):
            validate_ossie_model_metric_dialect_expression(choice, ctx=ctx)
    return expression


def _pick(
    expression: OssieExpression, *, ctx: ExportContext
) -> OssieDialectExpression | None:
    """Pick the expression to validate, reporting why there is none."""
    with ctx.problem_scope("nonportable_dialects"):
        if has_only_opaque_entries(expression):
            ctx.error(OPAQUE_ONLY_MESSAGE)
            return None
        return pick_ossie_dialect_expression(
            dialect_expressions_of(expression), ctx=ctx
        )


def _scope_of(choice: OssieDialectExpression) -> tuple[str, ...]:
    """Where problems in the chosen expression are reported."""
    if is_top_level_sql(choice):
        return ("sql",)
    # The pinned SDK returns enums; newer SDKs preserve string tokens.
    dialect_name: OssieDialectName = (
        choice.dialect.value
        if isinstance(choice.dialect, OssieDialect)
        else choice.dialect
    )
    return ("nonportable_dialects", dialect_name)


def load_ossie_dataset_metric_expression(
    expression: OssieExpression, *, dataset_name: str, ctx: ExportContext
) -> OssieExpression | None:
    """Load the expression of a dataset-scoped metric.

    Select and validate the preferred dialect expression. Return the original
    expression if it is valid, or None so the metric is omitted before Hex IDs
    are allocated.
    """
    choice = _pick(expression, ctx=ctx)
    if choice is None:
        return None
    with ctx.problem_scope(*_scope_of(choice)):
        if not validate_ossie_dataset_metric_dialect_expression(
            choice, dataset_name=dataset_name, ctx=ctx
        ):
            return None
    return expression
