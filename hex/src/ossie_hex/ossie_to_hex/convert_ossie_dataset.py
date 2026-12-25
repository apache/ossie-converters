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

from ossie import OssieDataset

from ..hex import HexEntityId, HexModel
from ..ossie.namespace import AmbiguousReference
from ..util.database_table import is_table_name
from .context import ExportContext
from .convert_ossie_dataset_metric import convert_ossie_dataset_metric
from .convert_ossie_field import convert_ossie_field


def convert_ossie_dataset(
    ossie_dataset: OssieDataset,
    *,
    ctx: ExportContext,
) -> HexModel | None:
    with ctx.problem_scope(ossie_dataset.name):
        spec: dict[str, Any] = {}

        spec["id"] = ctx.hex_ids.for_dataset(ossie_dataset.name)
        spec["type"] = "model"

        if ossie_dataset.description:
            spec["description"] = ossie_dataset.description

        with ctx.problem_scope("source"):
            source = ossie_dataset.source
            if not isinstance(source, str):
                # A structured source (apache/ossie#704) names a table by its
                # parts, each one name as stored. Hex takes the table as text, and
                # writing the parts as text needs the quoting rules of the target
                # warehouse, which this converter does not apply yet.
                ctx.error(
                    "A structured dataset source is not supported; "
                    "write the source as a string",
                    code="structured-source",
                )
                return None
            stripped = source.strip()
            if not stripped:
                ctx.warn("Dataset source is empty")
                spec["base_sql_query"] = source
            elif is_table_name(stripped):
                spec["base_sql_table"] = source
            else:
                spec["base_sql_query"] = source

        # ASSUMPTION: It's not clear whether values of `primary_key` and `unique_keys`
        # are physical or logical columns, or both. For now, I'm assuming they are
        # logical columns (i.e. field names). So we'll collect them here to use when
        # assembling a HexDimension to mark it as `unique: true`.
        unique_dimension_ids = set[HexEntityId]()

        with ctx.problem_scope("primary_key"):
            if ossie_dataset.primary_key:
                if len(ossie_dataset.primary_key) > 1:
                    ctx.warn(
                        f"Composite primary key is not supported: {ossie_dataset.primary_key}",
                        code="composite-primary-key",
                    )
                else:
                    _add_unique_dimension(
                        unique_dimension_ids,
                        ossie_dataset.name,
                        ossie_dataset.primary_key[0],
                        ctx=ctx,
                    )

        with ctx.problem_scope("unique_keys"):
            for key in ossie_dataset.unique_keys or []:
                if len(key) == 0:
                    # load phase should drop this case
                    continue
                elif len(key) == 1:
                    _add_unique_dimension(
                        unique_dimension_ids, ossie_dataset.name, key[0], ctx=ctx
                    )
                else:
                    ctx.warn(
                        f"Composite unique key is not supported: {key}",
                        code="composite-unique-key",
                    )

        with ctx.fields_scope(
            unique_dimension_ids=unique_dimension_ids,
            dataset_name=ossie_dataset.name,
        ):
            if ossie_dataset.fields:
                spec["dimensions"] = []
                for ossie_field in ossie_dataset.fields:
                    if hex_dimension := convert_ossie_field(ossie_field, ctx=ctx):
                        spec["dimensions"].append(hex_dimension)
            else:
                ctx.warn("Dataset fields are empty")

        with ctx.problem_scope("metrics"):
            spec["measures"] = []
            for metric in ossie_dataset.metrics or []:
                measure = convert_ossie_dataset_metric(
                    metric, dataset_name=ossie_dataset.name, ctx=ctx
                )
                if measure is not None:
                    spec["measures"].append(measure)
                else:
                    # Model metrics are converted next and may reference this measure.
                    ctx.hex_ids.discard_dataset_metric(ossie_dataset.name, metric.name)

        with ctx.problem_scope("ai_context"):
            if ossie_dataset.ai_context is not None:
                ctx.warn("Not supported", code="ai-context")

        with ctx.problem_scope("nonportable_extensions"):
            if ossie_dataset.nonportable_extensions is not None:
                ctx.warn("Not supported", code="custom-extensions")

        # Attributes not set:
        # - name: Ossie does not encode a display name
        # - visibility: Ossie does not support this concept

        if spec["id"] is None:
            return None

        spec["relations"] = []

        return HexModel(**spec)


def _add_unique_dimension(
    unique_dimension_ids: set[HexEntityId],
    dataset_name: str,
    field_name: str,
    *,
    ctx: ExportContext,
) -> None:
    try:
        dimension_id = ctx.hex_ids.resolve_field_ref(dataset_name, field_name)
    except AmbiguousReference as e:
        ctx.error(str(e))
        return
    if dimension_id is not None:
        unique_dimension_ids.add(dimension_id)
