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

"""Shared test helpers for Ossie converter tests."""

from ossie import (
    OssieNonportableExtension,
    OssieDataset,
    OssieDataType,
    OssieDialect,
    OssieDialectExpression,
    OssieDimension,
    OssieExpression,
    OssieField,
    OssieMetric,
    OssieRelationship,
    OssieSemanticModel,
)
from metricflow_semantic_interfaces.implementations.element_config import (
    PydanticSemanticLayerElementConfig,
)
from metricflow_semantic_interfaces.implementations.elements.dimension import (
    PydanticDimension,
    PydanticDimensionTypeParams,
)
from metricflow_semantic_interfaces.implementations.elements.entity import PydanticEntity
from metricflow_semantic_interfaces.implementations.elements.measure import PydanticMeasure
from metricflow_semantic_interfaces.implementations.filters.where_filter import (
    PydanticWhereFilter,
    PydanticWhereFilterIntersection,
)
from metricflow_semantic_interfaces.implementations.metric import (
    PydanticMetric,
    PydanticMetricInputMeasure,
    PydanticMetricTypeParams,
)
from metricflow_semantic_interfaces.implementations.project_configuration import (
    PydanticProjectConfiguration,
)
from metricflow_semantic_interfaces.implementations.semantic_manifest import (
    PydanticSemanticManifest,
)
from metricflow_semantic_interfaces.test_utils import default_meta
from metricflow_semantic_interfaces.type_enums import (
    AggregationType,
    DimensionType,
    EntityType,
    MetricType,
    TimeGranularity,
)

# ---------------------------------------------------------------------------
# MSI builders
# ---------------------------------------------------------------------------


def _manifest(
    semantic_models: list | None = None,
    metrics: list[PydanticMetric] | None = None,
) -> PydanticSemanticManifest:
    return PydanticSemanticManifest(
        semantic_models=semantic_models or [],
        metrics=metrics or [],
        project_configuration=PydanticProjectConfiguration(),
    )


def _simple_metric(
    name: str,
    measure_name: str,
    description: str | None = None,
    label: str | None = None,
    config: PydanticSemanticLayerElementConfig | None = None,
) -> PydanticMetric:
    return PydanticMetric(
        name=name,
        description=description,
        label=label,
        type=MetricType.SIMPLE,
        type_params=PydanticMetricTypeParams(
            measure=PydanticMetricInputMeasure(name=measure_name),
        ),
        filter=None,
        metadata=default_meta(),
        config=config,
    )


def _dimension(
    name: str,
    dim_type: DimensionType = DimensionType.CATEGORICAL,
    expr: str | None = None,
    description: str | None = None,
    label: str | None = None,
    granularity: TimeGranularity | None = None,
    config: PydanticSemanticLayerElementConfig | None = None,
) -> PydanticDimension:
    type_params = PydanticDimensionTypeParams(time_granularity=granularity) if granularity else None
    return PydanticDimension(
        name=name,
        type=dim_type,
        expr=expr,
        description=description,
        label=label,
        type_params=type_params,
        metadata=default_meta(),
        config=config,
    )


def _measure(
    name: str,
    agg: AggregationType = AggregationType.SUM,
    expr: str | None = None,
    description: str | None = None,
    label: str | None = None,
    config: PydanticSemanticLayerElementConfig | None = None,
) -> PydanticMeasure:
    return PydanticMeasure(
        name=name,
        agg=agg,
        expr=expr,
        description=description,
        label=label,
        create_metric=None,
        agg_params=None,
        metadata=default_meta(),
        config=config,
    )


def _entity(
    name: str,
    entity_type: EntityType = EntityType.PRIMARY,
    expr: str | None = None,
    config: PydanticSemanticLayerElementConfig | None = None,
) -> PydanticEntity:
    return PydanticEntity(
        name=name,
        type=entity_type,
        expr=expr,
        description=None,
        role=None,
        config=config,
    )


def _filter(sql: str) -> PydanticWhereFilterIntersection:
    return PydanticWhereFilterIntersection(where_filters=[PydanticWhereFilter(where_sql_template=sql)])


# ---------------------------------------------------------------------------
# Ossie builders
# ---------------------------------------------------------------------------


def _ossie_expr(expression: str, dialect: OssieDialect = OssieDialect.ANSI_SQL) -> OssieExpression:
    return OssieExpression(nonportable_dialects=[OssieDialectExpression(dialect=dialect, expression=expression)])


def _ossie_field(
    name: str,
    expression: str | None = None,
    is_time: bool | None = None,
    description: str | None = None,
    label: str | None = None,
    display_name: str | None = None,
    extended_metadata: object | None = None,
    nonportable_extensions: list[OssieNonportableExtension] | None = None,
    datatype: OssieDataType | None = None,
) -> OssieField:
    return OssieField(
        name=name,
        expression=_ossie_expr(expression if expression is not None else name),
        dimension=OssieDimension(is_time=is_time) if is_time is not None else None,
        description=description,
        label=label,
        display_name=display_name,
        extended_metadata=extended_metadata,
        nonportable_extensions=nonportable_extensions,
        datatype=datatype,
    )


# A time spine and a default aggregation time dimension, so a converted document is complete for MetricFlow
# and tests of other behaviour see no time-binding warning (#302).
_DBT_TIME_SPINE_EXTENSION = OssieNonportableExtension(
    vendor_name="DBT",
    data={
        "time_spines": [
            {
                "node_relation": {"schema_name": "public", "alias": "calendar"},
                "primary_column": {"name": "date_day", "time_granularity": "day"},
            }
        ]
    },
)
_DBT_DEFAULT_TIME_EXTENSION = OssieNonportableExtension(
    vendor_name="DBT", data={"defaults": {"agg_time_dimension": "ordered_on"}}
)


def _ossie_dataset(
    name: str,
    source: str = "schema.table",
    fields: list[OssieField] | None = None,
    primary_key: list[str] | None = None,
    unique_keys: list[list[str]] | None = None,
    description: str | None = None,
    nonportable_extensions: list[OssieNonportableExtension] | None = None,
) -> OssieDataset:
    return OssieDataset(
        name=name,
        source=source,
        fields=fields,
        primary_key=primary_key,
        unique_keys=unique_keys,
        description=description,
        nonportable_extensions=(
            nonportable_extensions if nonportable_extensions is not None else [_DBT_DEFAULT_TIME_EXTENSION]
        ),
    )


def _ossie_metric(
    name: str,
    expression: str,
    description: str | None = None,
    dialect: OssieDialect = OssieDialect.ANSI_SQL,
    nonportable_extensions: list[OssieNonportableExtension] | None = None,
    datatype: OssieDataType | None = None,
) -> OssieMetric:
    return OssieMetric(
        name=name,
        expression=_ossie_expr(expression, dialect=dialect),
        description=description,
        nonportable_extensions=nonportable_extensions,
        datatype=datatype,
    )


def _ossie_relationship(
    name: str, from_dataset: str, to_dataset: str, from_columns: list[str], to_columns: list[str]
) -> OssieRelationship:
    return OssieRelationship(
        name=name,
        from_dataset=from_dataset,
        to=to_dataset,
        from_columns=from_columns,
        to_columns=to_columns,
    )


def _ossie_doc(
    datasets: list[OssieDataset] | None = None,
    metrics: list[OssieMetric] | None = None,
    relationships: list[OssieRelationship] | None = None,
    model_name: str = "test",
) -> OssieSemanticModel:
    return OssieSemanticModel(
        name=model_name,
        datasets=datasets if datasets is not None else [_ossie_dataset("default")],
        metrics=metrics if metrics else None,
        relationships=relationships if relationships else None,
        nonportable_extensions=[_DBT_TIME_SPINE_EXTENSION],
    )
