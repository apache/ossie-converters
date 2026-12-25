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

from ossie import OssieMetric

from ..hex import HexDataType, HexMeasure, HexSql, HexVisibility, hex_dimension_ref
from ..util.parse_sql import exp
from .context import ExportContext
from .convert_ossie_datatype import convert_ossie_datatype
from .convert_ossie_dialect_expression import (
    convert_ossie_dialect_expression,
)
from .load_ossie_dialect_expression import resolve_dataset_metric_column
from .pick_ossie_dialect_expression import (
    dialect_expressions_of,
    pick_ossie_dialect_expression,
)


def convert_ossie_dataset_metric(
    ossie_dataset_metric: OssieMetric, *, dataset_name: str, ctx: ExportContext
) -> HexMeasure | None:
    """Convert a dataset-scoped metric to a measure on its owning Hex model."""
    with ctx.problem_scope(ossie_dataset_metric.name):
        hex_id = ctx.hex_ids.for_dataset_metric(dataset_name, ossie_dataset_metric.name)

        with ctx.problem_scope("display_name"):
            hex_name = None
            if ossie_dataset_metric.display_name:
                hex_name = ossie_dataset_metric.display_name

        with ctx.problem_scope("description"):
            hex_description = None
            if ossie_dataset_metric.description:
                hex_description = ossie_dataset_metric.description

        with ctx.problem_scope("datatype"):
            hex_type = convert_ossie_datatype(
                ossie_dataset_metric.datatype,
                HexDataType.NUMBER,
            )

        with ctx.problem_scope("expression"):
            hex_func_sql = _convert_dataset_metric_expression(
                ossie_dataset_metric, dataset_name=dataset_name, ctx=ctx
            )

        with ctx.problem_scope("extended_metadata"):
            hex_visibility = None
            if (
                ossie_dataset_metric.extended_metadata
                and ossie_dataset_metric.extended_metadata.hidden
            ):
                hex_visibility = HexVisibility.INTERNAL

        with ctx.problem_scope("ai_context"):
            if ossie_dataset_metric.ai_context is not None:
                ctx.warn("Not supported", code="ai-context")

        with ctx.problem_scope("nonportable_extensions"):
            if ossie_dataset_metric.nonportable_extensions is not None:
                ctx.warn("Not supported", code="custom-extensions")

        if hex_id is None or hex_func_sql is None:
            return None

        return HexMeasure(
            id=hex_id,
            type=hex_type,
            func_sql=hex_func_sql,
            **({"name": hex_name} if hex_name is not None else {}),
            **({"description": hex_description} if hex_description is not None else {}),
            **({"visibility": hex_visibility} if hex_visibility is not None else {}),
        )


def _convert_dataset_metric_expression(
    metric: OssieMetric, *, dataset_name: str, ctx: ExportContext
) -> HexSql | None:
    """Convert a dataset-scoped metric expression to Hex SQL using final dimension IDs."""
    choice = pick_ossie_dialect_expression(
        dialect_expressions_of(metric.expression), ctx=ctx
    )
    if choice is None:
        return None

    def resolve(column: exp.Column) -> exp.Expression | None:
        name = resolve_dataset_metric_column(
            column, dataset_name=dataset_name, dialect=choice.dialect, ctx=ctx
        )
        if name is None:
            return None
        if column.table:
            # Only source columns can be qualified. Preserve the original quoting.
            return exp.Column(this=column.this.copy())
        dimension_id = ctx.hex_ids.for_field(dataset_name, name)
        if dimension_id is None:
            ctx.error(f"Unable to resolve field {dataset_name}.{column} to a Hex ID")
            return None
        ref = hex_dimension_ref(dimension_id)
        return exp.Var(this=ref)

    return convert_ossie_dialect_expression(choice, resolve=resolve, ctx=ctx)
