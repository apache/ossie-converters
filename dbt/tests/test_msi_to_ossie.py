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

import contextlib
import json
import sqlite3
from datetime import date
from typing import List, Optional

import jinja2
import pytest
from syrupy.assertion import SnapshotAssertion

from ossie_dbt.converter_issues import ConverterIssue, ConverterIssueType
from ossie_dbt.expression_utils import is_portable_sql
from ossie_dbt.filter_utils import _render_filter_template
from ossie import OssieCardinality, OssieDataType, OssieDialect, OssieExpression, OssieSemanticModel
from ossie_dbt.msi_to_ossie import MSIToOssieConverter, _EntityEntry
from metricflow_semantics.model.dbt_manifest_parser import parse_manifest_from_dbt_generated_manifest
from metricflow_semantic_interfaces.implementations.element_config import PydanticSemanticLayerElementConfig
from metricflow_semantic_interfaces.implementations.elements.dimension import PydanticDimensionValidityParams
from metricflow_semantic_interfaces.implementations.elements.measure import (
    PydanticMeasure,
    PydanticNonAdditiveDimensionParameters,
)
from metricflow_semantic_interfaces.implementations.metric import (
    PydanticConversionTypeParams,
    PydanticCumulativeTypeParams,
    PydanticMetric,
    PydanticMetricAggregationParams,
    PydanticMetricInput,
    PydanticMetricInputMeasure,
    PydanticMetricTimeWindow,
    PydanticMetricTypeParams,
)
from metricflow_semantic_interfaces.implementations.semantic_model import (
    PydanticNodeRelation,
    PydanticSemanticModel,
    PydanticSemanticModelDefaults,
)
from metricflow_semantic_interfaces.implementations.semantic_manifest import PydanticSemanticManifest
from metricflow_semantic_interfaces.test_utils import default_meta, semantic_model_with_guaranteed_meta
from metricflow_semantic_interfaces.type_enums import (
    AggregationType,
    DataType,
    DimensionType,
    EntityType,
    MetricType,
    TimeGranularity,
)
from metricflow_semantic_interfaces.validations.semantic_manifest_validator import SemanticManifestValidator
from tests.helpers import (
    _dimension,
    _entity,
    _filter,
    _manifest,
    _measure,
    _simple_metric,
)

# ---------------------------------------------------------------------------
# Result navigation helpers
# ---------------------------------------------------------------------------


def _fields(result: OssieSemanticModel, dataset_idx: int = 0) -> list:
    """Return fields for a dataset, asserting they exist."""
    fields = result.datasets[dataset_idx].fields
    assert fields is not None
    return fields


def _expression_text(expression: OssieExpression) -> str:
    if expression.sql is not None:
        return expression.sql
    assert expression.nonportable_dialects
    return expression.nonportable_dialects[0].expression


def _field_expr(result: OssieSemanticModel, field_idx: int = 0) -> str:
    """Return the SQL expression for a field by index."""
    return _expression_text(_fields(result)[field_idx].expression)


def _ossie_metrics(result: OssieSemanticModel) -> list:
    """Return the document's Ossie metrics, asserting they exist."""
    metrics = result.metrics
    assert metrics is not None
    return metrics


def _metric_with_agg(
    name: str,
    agg: AggregationType,
    expr: str,
    semantic_model: str,
    filter_sql: Optional[str] = None,
    is_private: bool = False,
) -> PydanticMetric:
    """A SIMPLE metric that carries its aggregation in metric_aggregation_params."""
    return PydanticMetric(
        name=name,
        description=None,
        type=MetricType.SIMPLE,
        type_params=PydanticMetricTypeParams(
            expr=expr,
            is_private=is_private,
            metric_aggregation_params=PydanticMetricAggregationParams(
                semantic_model=semantic_model,
                agg=agg,
                agg_params=None,
                agg_time_dimension=None,
                non_additive_dimension=None,
            ),
        ),
        filter=_filter(filter_sql) if filter_sql else None,
        metadata=default_meta(),
        config=None,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestBasicConversion:
    def test_empty_manifest_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="no semantic models"):
            MSIToOssieConverter().convert(_manifest(), ossie_model_name="test")

    def test_semantic_model_becomes_dataset(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            description="Order data",
            node_relation=PydanticNodeRelation(schema_name="analytics", alias="orders_table"),
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        dataset = result.datasets[0]
        assert dataset.name == "orders"
        assert dataset.source == "analytics.orders_table"
        assert dataset.description == "Order data"

    def test_source_includes_database_when_present(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            node_relation=PydanticNodeRelation(schema_name="analytics", alias="orders_table", database="prod"),
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert result.datasets[0].source == "prod.analytics.orders_table"

    def test_multiple_semantic_models_become_multiple_datasets(self) -> None:
        sm_a = semantic_model_with_guaranteed_meta(name="orders")
        sm_b = semantic_model_with_guaranteed_meta(name="users")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm_a, sm_b])).output

        names = [ds.name for ds in result.datasets]
        assert names == ["orders", "users"]


class TestDimensionConversion:
    def test_categorical_dimension_has_is_time_false(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("status", dim_type=DimensionType.CATEGORICAL)],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        field = _fields(result)[0]
        assert field.name == "status"
        assert field.dimension is not None
        assert field.dimension.is_time is False

    def test_time_dimension_has_is_time_true(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("ds", dim_type=DimensionType.TIME, granularity=TimeGranularity.DAY)],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        field = _fields(result)[0]
        assert field.dimension is not None
        assert field.dimension.is_time is True

    def test_dimension_with_expr_uses_expr(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("order_date", expr="DATE(created_at)")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert _field_expr(result) == "DATE(created_at)"

    def test_dimension_without_expr_falls_back_to_name(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("status")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert _field_expr(result) == "status"

    def test_dimension_description_and_label_carried_over(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("status", description="Order status", label="Status")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        field = _fields(result)[0]
        assert field.description == "Order status"
        assert field.display_name == "Status"
        assert field.label is None


class TestMeasureConversion:
    def test_measure_becomes_field_without_dimension_metadata(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        field = _fields(result)[0]
        assert field.name == "revenue"
        assert _expression_text(field.expression) == "amount"
        assert field.dimension is None

    def test_measure_without_expr_falls_back_to_name(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("num_orders", agg=AggregationType.SUM)],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert _field_expr(result) == "num_orders"

    def test_measure_description_and_label_carried_over(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", description="Total revenue", label="Revenue")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        field = _fields(result)[0]
        assert field.description == "Total revenue"
        assert field.display_name == "Revenue"
        assert field.label is None


class TestEntityConversion:
    def test_entity_becomes_field(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("order_id", entity_type=EntityType.PRIMARY)],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        field = _fields(result)[0]
        assert field.name == "order_id"
        assert _expression_text(field.expression) == "order_id"
        assert field.dimension is None

    def test_entity_with_expr_uses_expr(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("order_id", entity_type=EntityType.PRIMARY, expr="id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        field = _fields(result)[0]
        assert field.name == "order_id"
        assert _expression_text(field.expression) == "id"

    def test_foreign_entity_also_becomes_field(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("user_id", entity_type=EntityType.FOREIGN)],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert _fields(result)[0].name == "user_id"


class TestConfigMetaCustomExtensions:
    """config.meta is otherwise silently dropped at the MSI -> Ossie boundary (#42)."""

    def test_dimension_config_meta_becomes_custom_extension(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[
                _dimension(
                    "status",
                    config=PydanticSemanticLayerElementConfig(meta={"looker_group_label": "Order Info"}),
                )
            ],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        extensions = _fields(result)[0].nonportable_extensions
        assert extensions is not None
        assert len(extensions) == 1
        assert extensions[0].vendor_name == "DBT"
        assert extensions[0].data == {"meta": {"looker_group_label": "Order Info"}}

    def test_entity_config_meta_becomes_custom_extension(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[
                _entity(
                    "order_id",
                    entity_type=EntityType.PRIMARY,
                    config=PydanticSemanticLayerElementConfig(meta={"owner": "finance", "hidden": True}),
                )
            ],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        field = _fields(result)[0]
        assert field.extended_metadata is not None
        assert field.extended_metadata.hidden is True
        extensions = field.nonportable_extensions
        assert extensions is not None
        assert extensions[0].data == {"meta": {"owner": "finance"}}

    def test_measure_config_meta_becomes_custom_extension(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure(
                    "revenue",
                    config=PydanticSemanticLayerElementConfig(meta={"value_format": "$#,##0.00"}),
                )
            ],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        extensions = _fields(result)[0].nonportable_extensions
        assert extensions is not None
        assert extensions[0].data == {"meta": {"value_format": "$#,##0.00"}}

    def test_metric_config_meta_becomes_custom_extension(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue = _simple_metric(
            "revenue",
            "revenue",
            config=PydanticSemanticLayerElementConfig(meta={"group_label": "Revenue", "team": "finance"}),
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue])).output

        metric_out = _ossie_metrics(result)[0]
        assert metric_out.extended_metadata is not None
        assert metric_out.extended_metadata.group_labels == ["Revenue"]
        extensions = metric_out.nonportable_extensions
        assert extensions is not None
        assert extensions[0].data == {"meta": {"team": "finance"}}

    def test_semantic_model_config_meta_becomes_dataset_custom_extension(self) -> None:
        sm = PydanticSemanticModel(
            name="orders",
            defaults=None,
            description=None,
            node_relation=PydanticNodeRelation(schema_name="analytics", alias="orders_table"),
            primary_entity=None,
            metadata=default_meta(),
            config=PydanticSemanticLayerElementConfig(meta={"view_label": "Orders"}),
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        extensions = result.datasets[0].nonportable_extensions
        assert extensions is not None
        assert extensions[0].data == {"meta": {"view_label": "Orders"}}

    def test_no_config_meta_omits_custom_extensions(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("status")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert _fields(result)[0].nonportable_extensions is None

    def test_empty_config_meta_omits_custom_extensions(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("status", config=PydanticSemanticLayerElementConfig(meta={}))],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert _fields(result)[0].nonportable_extensions is None

    def test_non_json_meta_value_is_stringified(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[
                _dimension(
                    "status",
                    config=PydanticSemanticLayerElementConfig(meta={"launched": date(2024, 1, 1)}),
                )
            ],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        extensions = _fields(result)[0].nonportable_extensions
        assert extensions is not None
        assert extensions[0].data == {"meta": {"launched": "2024-01-01"}}


class TestEntityKeyExtraction:
    @pytest.mark.parametrize(
        "entity_type, name, expr, expected_pk, expected_uk",
        [
            (EntityType.PRIMARY, "order_id", None, ["order_id"], None),
            (EntityType.PRIMARY, "order_id", "id", ["order_id"], None),
            (EntityType.UNIQUE, "email", None, None, [["email"]]),
            (EntityType.UNIQUE, "email", "LOWER(email_address)", None, [["email"]]),
            (EntityType.FOREIGN, "user_id", None, None, None),
        ],
    )
    def test_key_extraction(
        self,
        entity_type: EntityType,
        name: str,
        expr: Optional[str],
        expected_pk: Optional[List[str]],
        expected_uk: Optional[List[List[str]]],
    ) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity(name, entity_type=entity_type, expr=expr)],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        dataset = result.datasets[0]
        assert dataset.primary_key == expected_pk
        assert dataset.unique_keys == expected_uk
        assert _field_expr(result) == (expr or name)


class TestFieldOrdering:
    def test_entities_then_dimensions_then_measures(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("order_id", entity_type=EntityType.PRIMARY)],
            dimensions=[_dimension("status")],
            measures=[_measure("revenue", expr="amount")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        fields = _fields(result)
        assert fields[0].name == "order_id"
        assert fields[1].name == "status"
        assert fields[2].name == "revenue"


class TestDialectConfiguration:
    def test_default_uses_portable_sql(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("status")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert "nonportable_dialects" not in json.loads(result.to_ossie_json())
        assert _fields(result)[0].expression == OssieExpression(sql="status")

    @pytest.mark.parametrize(
        "sql,metric_sql",
        [
            ("DATEDIFF(day, started_at, ended_at)", "SUM(DATEDIFF(day, orders.started_at, orders.ended_at))"),
            ("COALESCE(amount, 0)", "SUM(COALESCE(orders.amount, 0))"),
            ("TRY_TO_NUMBER(amount)", None),
            ("NVL(amount, 0)", None),
            ("amount::INT", None),
            ("5 / 2", None),
            ("ROUND(2.5, 0)", None),
        ],
    )
    def test_portable_output_checks_the_whole_expression(self, sql: str, metric_sql: Optional[str]) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension("value", expr=sql)]
        )
        metric = _metric_with_agg("total", AggregationType.SUM, sql, "orders")
        output = MSIToOssieConverter().convert(_manifest(semantic_models=[orders], metrics=[metric])).output
        field = _fields(output)[0].expression
        aggregate = _ossie_metrics(output)[0].expression
        portable = metric_sql is not None
        assert (field.sql, aggregate.sql) == ((sql, metric_sql) if portable else (None, None))
        if not portable:
            assert field.nonportable_dialects[0].dialect == OssieDialect.ANSI_SQL

    def test_portable_count_distinct_requires_one_expression(self) -> None:
        assert is_portable_sql("COUNT(DISTINCT orders.amount)")
        assert not is_portable_sql("COUNT(DISTINCT orders.amount, orders.quantity)")

    @pytest.mark.parametrize(
        "sql",
        [
            "customer_id || '-' || channel",
            "UPPER(email)",
            "LOWER(email)",
            "LENGTH(email)",
            "TRIM(email)",
            "LTRIM(email)",
            "RTRIM(email)",
            "LEFT(email, 3)",
            "RIGHT(email, 3)",
            "SUBSTRING(email, 1, 3)",
            "REPLACE(email, '@', ' at ')",
            "SPLIT_PART(email, '@', 2)",
            "CHARINDEX('@', email)",
            "CONTAINS(email, '@')",
            "STARTSWITH(email, 'info')",
            "ENDSWITH(email, '.de')",
            "CURRENT_DATE",
            "YEAR(ordered_on)",
            "QUARTER(ordered_on)",
            "MONTH(ordered_on)",
            "DAY(ordered_on)",
            "DAYOFYEAR(ordered_on)",
            "HOUR(ordered_at)",
            "MINUTE(ordered_at)",
            "SECOND(ordered_at)",
            "ABS(amount)",
            "CEIL(amount)",
            "FLOOR(amount)",
            "SIGN(amount)",
            "POWER(amount, 2)",
            "SQRT(amount)",
            "EXP(amount)",
            "LN(amount)",
            "NVL2(email, 1, 0)",
        ],
    )
    def test_required_scalar_functions_are_portable(self, sql: str) -> None:
        assert is_portable_sql(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            # A warehouse's own function gives a different result.
            "CONCAT(customer_id, '-', channel)",  # PostgreSQL ignores NULL arguments
            "GREATEST(amount, tax)",  # PostgreSQL ignores NULLs
            "LEAST(amount, tax)",
            "ROUND(amount, 2)",  # PostgreSQL usually breaks ties to even on doubles
            "LOG(10, amount)",  # BigQuery takes the base second
            # Forms the language does not define.
            "TRIM(email, 'x')",
            "LTRIM(email, 'x')",
            "CHARINDEX('@', email, 3)",
            "SUBSTRING(email, 2)",
            "CEIL(amount, 2)",
            "FLOOR(amount, 2)",
            "NVL2(email, 1)",
            # Arguments on which warehouses disagree: a count or position that is not a positive
            # integer, or an empty delimiter.
            "LEFT(email, -1)",
            "RIGHT(email, 0)",
            "LEFT(email, n)",
            "SUBSTRING(email, 0, 3)",
            "SUBSTRING(email, 1, -1)",
            "SPLIT_PART(email, '@', 0)",
            "SPLIT_PART(email, '@', -1)",
            "SPLIT_PART(email, '', 1)",
            # Node types the list does not admit.
            "EXTRACT(YEAR FROM ordered_on)",
            "DATE_TRUNC('MONTH', ordered_on)",
            # Spellings the reader rewrites.
            "CEILING(amount)",
            "MOD(amount, 2)",
            "POSITION('@' IN email)",
        ],
    )
    def test_scalar_functions_left_in_a_dialect_entry(self, sql: str) -> None:
        assert not is_portable_sql(sql)

    def test_required_string_functions_export_as_portable_fields(self) -> None:
        consents = semantic_model_with_guaranteed_meta(
            name="consents",
            dimensions=[
                _dimension("consent_choice", expr="customer_id || '-' || channel"),
                _dimension("channel_label", expr="UPPER(channel)"),
            ],
        )
        output = MSIToOssieConverter().convert(_manifest(semantic_models=[consents])).output

        assert [field.expression for field in _fields(output)] == [
            OssieExpression(sql="customer_id || '-' || channel"),
            OssieExpression(sql="UPPER(channel)"),
        ]

    @pytest.mark.parametrize("sql", ["orders.id IS NOT NULL", "orders.status != 'cancelled'"])
    def test_portable_predicate_keeps_original_spelling(self, sql: str) -> None:
        orders = semantic_model_with_guaranteed_meta(name="orders", dimensions=[_dimension("amount")])
        metric = _metric_with_agg("filtered", AggregationType.SUM, "amount", "orders", filter_sql=sql)

        output = MSIToOssieConverter().convert(_manifest([orders], [metric])).output

        assert _ossie_metrics(output)[0].expression.sql == f"SUM(CASE WHEN {sql} THEN orders.amount END)"

    def test_generated_ratio_with_count_input_uses_portable_sql(self) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension("amount"), _dimension("order_id")]
        )
        amount = _metric_with_agg("amount_total", AggregationType.SUM, "amount", "orders")
        count = _metric_with_agg("order_count", AggregationType.COUNT, "order_id", "orders")
        ratio = PydanticMetric(
            name="average_order",
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name="amount_total"),
                denominator=PydanticMetricInput(name="order_count"),
            ),
            metadata=default_meta(),
        )

        output = MSIToOssieConverter().convert(_manifest([orders], [amount, count, ratio])).output

        assert _ossie_metrics(output)[-1].expression.sql == (
            "(SUM(orders.amount)) / "
            "NULLIF(SUM(CASE WHEN orders.order_id IS NOT NULL THEN 1 ELSE 0 END), 0)"
        )

    def test_generated_ratio_uses_portable_true_division(self) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension("amount"), _dimension("quantity")]
        )
        total_amount = _metric_with_agg("total_amount", AggregationType.SUM, "amount", "orders")
        total_quantity = _metric_with_agg("total_quantity", AggregationType.SUM, "quantity", "orders")
        ratio = PydanticMetric(
            name="price_per_unit",
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name="total_amount"),
                denominator=PydanticMetricInput(name="total_quantity"),
            ),
            metadata=default_meta(),
        )

        output = MSIToOssieConverter().convert(_manifest([orders], [total_amount, total_quantity, ratio])).output

        assert _ossie_metrics(output)[-1].expression.sql == "(SUM(orders.amount)) / NULLIF(SUM(orders.quantity), 0)"

    def test_configurable_dialect(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("status")],
        )
        result = MSIToOssieConverter(dialect=OssieDialect.SNOWFLAKE).convert(_manifest(semantic_models=[sm])).output

        assert "nonportable_dialects" not in json.loads(result.to_ossie_json())
        assert _fields(result)[0].expression.nonportable_dialects[0].dialect == OssieDialect.SNOWFLAKE


class TestRelationshipConversion:
    def test_shared_entity_name_produces_relationship(self) -> None:
        listings = semantic_model_with_guaranteed_meta(
            name="listings",
            entities=[_entity("listing", entity_type=EntityType.PRIMARY, expr="listing_id")],
        )
        bookings = semantic_model_with_guaranteed_meta(
            name="bookings",
            entities=[_entity("listing", entity_type=EntityType.FOREIGN, expr="listing_id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[listings, bookings])).output

        rels = result.relationships
        assert rels is not None
        assert len(rels) == 1
        rel = rels[0]
        assert rel.from_dataset == "bookings"
        assert rel.to == "listings"
        assert rel.from_columns == ["listing"]
        assert rel.to_columns == ["listing"]
        assert rel.cardinality is None

    @pytest.mark.parametrize("left_type", [EntityType.PRIMARY, EntityType.UNIQUE])
    @pytest.mark.parametrize("right_type", [EntityType.PRIMARY, EntityType.UNIQUE])
    def test_one_side_entities_produce_one_to_one_relationship(
        self, left_type: EntityType, right_type: EntityType
    ) -> None:
        users_a = semantic_model_with_guaranteed_meta(
            name="users_a",
            entities=[_entity("user", entity_type=left_type, expr="user_id")],
        )
        users_b = semantic_model_with_guaranteed_meta(
            name="users_b",
            entities=[_entity("user", entity_type=right_type, expr="uid")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[users_a, users_b])).output

        rels = result.relationships
        assert rels is not None
        assert len(rels) == 1
        assert rels[0].from_columns == ["user"]
        assert rels[0].to_columns == ["user"]
        assert rels[0].cardinality is OssieCardinality.ONE_TO_ONE

    def test_single_dataset_with_entity_produces_no_relationship(self) -> None:
        bookings = semantic_model_with_guaranteed_meta(
            name="bookings",
            entities=[_entity("listing", entity_type=EntityType.FOREIGN, expr="listing_id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[bookings])).output

        assert result.relationships is None

    def test_same_dataset_entities_excluded(self) -> None:
        # A semantic model cannot declare one entity name twice (MetricFlow's
        # UniqueAndValidNameRule, and Ossie's unique field names), so feed the
        # pairing step an index that lists one dataset twice.
        index = {
            "order": [
                _EntityEntry(dataset="orders", entity_type=EntityType.PRIMARY),
                _EntityEntry(dataset="orders", entity_type=EntityType.FOREIGN),
            ]
        }

        assert MSIToOssieConverter._build_relationships(index) == []

    def test_three_datasets_produce_all_pairs(self, snapshot: SnapshotAssertion) -> None:
        users_a = semantic_model_with_guaranteed_meta(
            name="users_a",
            entities=[_entity("user", entity_type=EntityType.PRIMARY, expr="user_id")],
        )
        users_b = semantic_model_with_guaranteed_meta(
            name="users_b",
            entities=[_entity("user", entity_type=EntityType.UNIQUE, expr="user_id")],
        )
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("user", entity_type=EntityType.FOREIGN, expr="user_id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[users_a, users_b, orders])).output

        rels = result.relationships
        assert rels is not None
        assert len(rels) == 3
        pairs = {(r.from_dataset, r.to) for r in rels}
        assert pairs == {("users_a", "users_b"), ("orders", "users_a"), ("orders", "users_b")}
        assert result.to_ossie_yaml() == snapshot

    def test_endpoints_use_field_names_when_source_expressions_differ(self) -> None:
        listings = semantic_model_with_guaranteed_meta(
            name="listings",
            entities=[_entity("listing", entity_type=EntityType.PRIMARY, expr="lid")],
        )
        bookings = semantic_model_with_guaranteed_meta(
            name="bookings",
            entities=[_entity("listing", entity_type=EntityType.FOREIGN, expr="fk_lid")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[listings, bookings])).output

        rels = result.relationships
        assert rels is not None
        rel = rels[0]
        assert rel.from_columns == ["listing"]
        assert rel.to_columns == ["listing"]
        assert _expression_text(_fields(result, dataset_idx=0)[0].expression) == "lid"
        assert _expression_text(_fields(result, dataset_idx=1)[0].expression) == "fk_lid"

    def test_columns_fall_back_to_name_without_expr(self) -> None:
        listings = semantic_model_with_guaranteed_meta(
            name="listings",
            entities=[_entity("listing", entity_type=EntityType.PRIMARY)],
        )
        bookings = semantic_model_with_guaranteed_meta(
            name="bookings",
            entities=[_entity("listing", entity_type=EntityType.FOREIGN)],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[listings, bookings])).output

        rels = result.relationships
        assert rels is not None
        assert rels[0].from_columns == ["listing"]
        assert rels[0].to_columns == ["listing"]

    def test_primary_entity_shorthand_does_not_produce_relationship(self) -> None:
        bookings = PydanticSemanticModel(
            name="bookings",
            description=None,
            node_relation=PydanticNodeRelation(schema_name="schema", alias="table"),
            primary_entity="booking",
            entities=[],
            metadata=default_meta(),
        )
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("booking", entity_type=EntityType.FOREIGN, expr="booking_id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[bookings, orders])).output

        assert result.relationships is None

    def test_relationship_name_format(self) -> None:
        listings = semantic_model_with_guaranteed_meta(
            name="listings",
            entities=[_entity("listing", entity_type=EntityType.PRIMARY, expr="listing_id")],
        )
        bookings = semantic_model_with_guaranteed_meta(
            name="bookings",
            entities=[_entity("listing", entity_type=EntityType.FOREIGN, expr="listing_id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[listings, bookings])).output

        rels = result.relationships
        assert rels is not None
        assert rels[0].name == "bookings__listings__listing"

    def test_natural_entity_excluded(self) -> None:
        users = semantic_model_with_guaranteed_meta(
            name="users",
            entities=[_entity("user", entity_type=EntityType.NATURAL, expr="user_id")],
        )
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("user", entity_type=EntityType.FOREIGN, expr="user_id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[users, orders])).output

        assert result.relationships is None

    def test_direction_based_on_entity_type_not_manifest_order(self) -> None:
        beta = semantic_model_with_guaranteed_meta(
            name="beta",
            entities=[_entity("shared", entity_type=EntityType.PRIMARY, expr="col_b")],
        )
        alpha = semantic_model_with_guaranteed_meta(
            name="alpha",
            entities=[_entity("shared", entity_type=EntityType.FOREIGN, expr="col_a")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[beta, alpha])).output

        rels = result.relationships
        assert rels is not None
        assert rels[0].from_dataset == "alpha"
        assert rels[0].to == "beta"

    def test_foreign_foreign_pair_produces_no_relationship(self) -> None:
        """Neither side of a FOREIGN<->FOREIGN pair is a key of the other; to_columns would be invalid (ossie#301)."""
        customers = semantic_model_with_guaranteed_meta(
            name="customers",
            entities=[_entity("customer", entity_type=EntityType.PRIMARY, expr="customer_id")],
        )
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[
                _entity("order", entity_type=EntityType.PRIMARY, expr="order_id"),
                _entity("customer", entity_type=EntityType.FOREIGN, expr="customer_id"),
            ],
        )
        reviews = semantic_model_with_guaranteed_meta(
            name="reviews",
            entities=[
                _entity("review", entity_type=EntityType.PRIMARY, expr="review_id"),
                _entity("customer", entity_type=EntityType.FOREIGN, expr="customer_id"),
            ],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[customers, orders, reviews])).output

        rels = result.relationships
        assert rels is not None
        pairs = {(r.from_dataset, r.to) for r in rels}
        # orders and reviews each join to customers; orders-reviews (both FOREIGN on `customer`) is excluded.
        assert pairs == {("orders", "customers"), ("reviews", "customers")}
        assert len(rels) == 2

    def test_foreign_foreign_pair_excluded_even_when_only_pair(self) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("customer", entity_type=EntityType.FOREIGN, expr="customer_id")],
        )
        reviews = semantic_model_with_guaranteed_meta(
            name="reviews",
            entities=[_entity("customer", entity_type=EntityType.FOREIGN, expr="customer_id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[orders, reviews])).output

        assert result.relationships is None


class TestMetricConversion:
    # --- SIMPLE ---

    def test_simple_metric_resolves_through_measure(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        metric = _simple_metric("revenue", measure_name="revenue")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output

        metrics = _ossie_metrics(result)
        assert len(metrics) == 1
        assert metrics[0].name == "revenue"
        assert _expression_text(metrics[0].expression) == "SUM(orders.revenue)"

    def test_legacy_measure_field_is_used_when_dimension_has_same_source_column(self) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("customer_name", expr="customer_full_name")],
            measures=[_measure("distinct_names", AggregationType.COUNT_DISTINCT, expr="customer_full_name")],
        )
        metric = _simple_metric("unique_customer_names", "distinct_names")
        output = MSIToOssieConverter().convert(_manifest([orders], [metric])).output

        assert _expression_text(_ossie_metrics(output)[0].expression) == "COUNT(DISTINCT orders.distinct_names)"

    def test_simple_metric_description_carried_over(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        metric = _simple_metric("revenue", measure_name="revenue", description="Total revenue")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output

        assert _ossie_metrics(result)[0].description == "Total revenue"

    def test_simple_metric_with_metric_aggregation_params(self) -> None:
        sm = semantic_model_with_guaranteed_meta(name="orders")
        metric = PydanticMetric(
            name="avg_price",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(
                expr="price",
                metric_aggregation_params=PydanticMetricAggregationParams(
                    semantic_model="orders",
                    agg=AggregationType.AVERAGE,
                    agg_params=None,
                    agg_time_dimension=None,
                    non_additive_dimension=None,
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output

        assert _expression_text(_ossie_metrics(result)[0].expression) == "AVG(orders.price)"
        assert [field.name for field in _fields(result)] == ["price"]
        assert _field_expr(result) == "price"

    def test_metric_input_with_an_existing_alias_does_not_add_a_field(self) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension("sale_amount", expr="amount")]
        )
        metric = _metric_with_agg("gross_sales", AggregationType.SUM, "amount", "orders")
        output = MSIToOssieConverter().convert(_manifest([orders], [metric])).output

        assert [field.name for field in _fields(output)] == ["sale_amount"]

    @pytest.mark.parametrize(
        ("agg", "expected"),
        [
            (AggregationType.SUM, "SUM(orders.amount)"),
            (AggregationType.COUNT, "SUM(CASE WHEN orders.amount IS NOT NULL THEN 1 ELSE 0 END)"),
        ],
    )
    def test_metric_input_matches_a_field_whose_expr_ends_in_a_newline(
        self, agg: AggregationType, expected: str
    ) -> None:
        # A dimension expr written as a YAML block scalar (expr: |) ends in a newline.
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension("amount", expr="amount\n")]
        )
        metric = _metric_with_agg("total", agg, "amount", "orders")
        output = MSIToOssieConverter().convert(_manifest([orders], [metric])).output

        assert [field.name for field in _fields(output)] == ["amount"]
        assert _expression_text(_ossie_metrics(output)[0].expression) == expected

    def test_missing_metric_field_is_reused_without_overwriting_existing_fields(self) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("amount", expr="net_amount"), _dimension("amount_input", expr="tax")],
        )
        metrics = [
            _metric_with_agg("gross_sales", AggregationType.SUM, "amount", "orders"),
            _metric_with_agg("average_sale", AggregationType.AVERAGE, "amount", "orders"),
        ]
        output = MSIToOssieConverter().convert(_manifest([orders], metrics)).output

        assert {field.name: _expression_text(field.expression) for field in _fields(output)} == {
            "amount": "net_amount",
            "amount_input": "tax",
            "amount_input_2": "amount",
        }
        assert [_expression_text(m.expression) for m in _ossie_metrics(output)] == [
            "SUM(orders.amount_input_2)", "AVG(orders.amount_input_2)"
        ]

    @pytest.mark.parametrize(
        ("sql", "fields", "qualified"),
        [
            ("COALESCE(amount, 0)", [("amount", "amount")], "COALESCE(orders.amount, 0)"),
            (
                "COALESCE(DATEDIFF(day, started_at, ended_at), 0)",
                [("started_at", "started_at"), ("ended_at", "ended_at")],
                "COALESCE(DATEDIFF(day, orders.started_at, orders.ended_at), 0)",
            ),
            ('COALESCE("amount paid", 0)', [("amount paid", '"amount paid"')], 'COALESCE(orders."amount paid", 0)'),
            ("NVL(amount, 0)", [("amount", "amount")], "NVL(orders.amount, 0)"),
        ],
    )
    def test_compound_metric_input_qualifies_declared_fields(
        self, sql: str, fields: list[tuple[str, str]], qualified: str
    ) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension(name, expr=expr) for name, expr in fields]
        )
        metric = _metric_with_agg("total", AggregationType.SUM, sql, "orders")
        output = MSIToOssieConverter().convert(_manifest([orders], [metric])).output

        assert [field.name for field in _fields(output)] == [name for name, _ in fields]
        expression = _ossie_metrics(output)[0].expression
        assert (expression.sql or expression.nonportable_dialects[0].expression) == f"SUM({qualified})"

    @pytest.mark.parametrize(
        ("sql", "fields", "field_names", "qualified"),
        [
            # A column no dimension declares gets a field, as a bare input does.
            ("COALESCE(amount, tax)", [("amount", "amount")], ["amount", "tax"], "COALESCE(orders.amount, orders.tax)"),
            (
                "case when granted then 1 else 0 end",
                [("channel", "channel")],
                ["channel", "granted"],
                "case when orders.granted then 1 else 0 end",
            ),
            # Already qualified with its own dataset: the column still needs a field to name.
            (
                "COALESCE(orders.amount, 0)",
                [("channel", "channel")],
                ["channel", "amount"],
                "COALESCE(orders.amount, 0)",
            ),
            # Added fields follow the order of the input.
            (
                "CASE WHEN ts > d THEN amount ELSE 0 END",
                [("channel", "channel")],
                ["channel", "ts", "d", "amount"],
                "CASE WHEN orders.ts > orders.d THEN orders.amount ELSE 0 END",
            ),
            # Also where the parsed tree holds them in another order.
            (
                "DATEDIFF(day, started_at, ended_at)",
                [("channel", "channel")],
                ["channel", "started_at", "ended_at"],
                "DATEDIFF(day, orders.started_at, orders.ended_at)",
            ),
            # A field under another name that reads the column.
            ("COALESCE(amount, 0)", [("sale_amount", "amount")], ["sale_amount"], "COALESCE(orders.sale_amount, 0)"),
            (
                'COALESCE("amount paid", 0)',
                [("amount_paid", '"amount paid"')],
                ["amount_paid"],
                "COALESCE(orders.amount_paid, 0)",
            ),
            # A dimension expr from a YAML block scalar ends in a newline.
            ("COALESCE(amount, 0)", [("amount", "amount\n")], ["amount"], "COALESCE(orders.amount, 0)"),
            # The field named like the column reads another column, so the column gets a field of its own.
            (
                "COALESCE(amount, 0)",
                [("amount", "net_amount")],
                ["amount", "amount_input"],
                "COALESCE(orders.amount_input, 0)",
            ),
            # A column read twice gets one field.
            (
                "CASE WHEN amount > 0 THEN amount ELSE 0 END",
                [("channel", "channel")],
                ["channel", "amount"],
                "CASE WHEN orders.amount > 0 THEN orders.amount ELSE 0 END",
            ),
        ],
    )
    def test_compound_metric_input_resolves_each_column_as_a_bare_input(
        self, sql: str, fields: list[tuple[str, str]], field_names: list[str], qualified: str
    ) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension(name, expr=expr) for name, expr in fields]
        )
        metric = _metric_with_agg("total", AggregationType.SUM, sql, "orders")
        output = MSIToOssieConverter().convert(_manifest([orders], [metric])).output

        assert [field.name for field in _fields(output)] == field_names
        assert _expression_text(_ossie_metrics(output)[0].expression) == f"SUM({qualified})"

    @pytest.mark.parametrize(
        ("sql", "fields"),
        [
            ("COALESCE(other.amount, 0)", [("amount", "amount")]),
            # A column of another relation is neither renamed after a field nor given one.
            ("COALESCE(other.amount, 0)", [("sale_amount", "amount")]),
            ("COALESCE(other.tax, 0)", [("amount", "amount")]),
            # Columns no field reads that are not plain identifiers: a new field needs a plain name,
            # as for a bare input.
            ('COALESCE("amount paid", amount)', [("amount", "amount")]),
            ("COALESCE(amount$1, amount)", [("amount", "amount")]),
            # Not portable Ossie SQL and no dialect given: the parse cannot be trusted to find the columns.
            # Read unit-first, BigQuery's DATE_TRUNC(ts, MONTH) would add a field for MONTH.
            ("CASE WHEN DATE_TRUNC(ts, MONTH) = d THEN 1 ELSE 0 END", [("status", "status")]),
            ("NVL(granted, 0)", [("amount", "amount")]),
        ],
    )
    def test_compound_metric_input_stays_as_written(self, sql: str, fields: list[tuple[str, str]]) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension(name, expr=expr) for name, expr in fields]
        )
        metric = _metric_with_agg("total", AggregationType.SUM, sql, "orders")
        output = MSIToOssieConverter().convert(_manifest([orders], [metric])).output

        assert [field.name for field in _fields(output)] == [name for name, _ in fields]
        assert _expression_text(_ossie_metrics(output)[0].expression) == f"SUM({sql})"

    @pytest.mark.parametrize(
        "dialect", [OssieDialect.POSTGRES, OssieDialect.BIGQUERY, OssieDialect.TRINO, OssieDialect.DUCKDB]
    )
    @pytest.mark.parametrize(
        ("sql", "field_names", "qualified"),
        [
            ("DATEDIFF(DAY, a, b)", ["status", "a", "b"], "DATEDIFF(DAY, orders.a, orders.b)"),
            ("DATEADD(MONTH, 1, a)", ["status", "a"], "DATEADD(MONTH, 1, orders.a)"),
        ],
    )
    def test_portable_compound_input_is_read_as_portable_sql_under_a_given_dialect(
        self, dialect: OssieDialect, sql: str, field_names: list[str], qualified: str
    ) -> None:
        # OssieToMSIConverter writes portable DATEDIFF/DATEADD unit-first under any dialect. Read with
        # that dialect's parser, the unit would become a field.
        orders = semantic_model_with_guaranteed_meta(name="orders", dimensions=[_dimension("status")])
        metric = _metric_with_agg("total", AggregationType.SUM, sql, "orders")
        output = MSIToOssieConverter(dialect=dialect).convert(_manifest([orders], [metric])).output

        assert [field.name for field in _fields(output)] == field_names
        assert _expression_text(_ossie_metrics(output)[0].expression) == f"SUM({qualified})"

    def test_compound_metric_input_adds_fields_under_a_given_dialect(self) -> None:
        orders = semantic_model_with_guaranteed_meta(name="orders", dimensions=[_dimension("status")])
        metric = _metric_with_agg(
            "total", AggregationType.SUM, "CASE WHEN DATE_TRUNC(ts, MONTH) = d THEN 1 ELSE 0 END", "orders"
        )
        output = MSIToOssieConverter(dialect=OssieDialect.BIGQUERY).convert(_manifest([orders], [metric])).output

        assert [field.name for field in _fields(output)] == ["status", "ts", "d"]
        assert (
            _expression_text(_ossie_metrics(output)[0].expression)
            == "SUM(CASE WHEN DATE_TRUNC(orders.ts, MONTH) = orders.d THEN 1 ELSE 0 END)"
        )

    @pytest.mark.parametrize("agg", [AggregationType.COUNT, AggregationType.SUM])
    def test_a_row_count_always_comes_back_as_portable_sum_1(self, agg: AggregationType) -> None:
        """A COUNT/expr=1 metric comes back as SUM(1), like a SUM/expr=1 one.

        MetricFlow's own transform has already turned the count into a sum by the time this converter
        sees it. SUM(1) matches COUNT(*) on any non-empty input; over zero rows it is NULL, not 0.

        Emitting ``COUNT(<dataset>.*)`` to keep the dataset through a round trip was tried and reverted:
        it is not in the Ossie expression spec, several engines reject or misinterpret it, and the
        sibling converters do not recognize it as a row count either. ``SUM(1)`` is what every engine
        and converter agrees on, even though the dataset cannot be recovered on this leg of a round trip.
        """
        customers = semantic_model_with_guaranteed_meta(name="customers")
        orders = semantic_model_with_guaranteed_meta(name="orders")
        metric = _metric_with_agg("order_count", agg, "1", "orders")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[customers, orders], metrics=[metric])).output

        assert _expression_text(_ossie_metrics(result)[0].expression) == "SUM(1)"

    def test_constant_metric_records_the_lost_semantic_model_on_the_cli_path(self) -> None:
        """Routed through the real dbt loader, as the CLI does: the count is already SUM(1) by then."""
        customers = semantic_model_with_guaranteed_meta(name="customers")
        orders = semantic_model_with_guaranteed_meta(name="orders")
        metric = _metric_with_agg("order_count", AggregationType.COUNT, "1", "orders")
        manifest_json = _manifest(semantic_models=[customers, orders], metrics=[metric]).json(
            by_alias=True, exclude_none=True
        )
        result = MSIToOssieConverter().convert(parse_manifest_from_dbt_generated_manifest(manifest_json))

        assert _expression_text(_ossie_metrics(result.output)[0].expression) == "SUM(1)"
        assert result.issues == [
            ConverterIssue(ConverterIssueType.CONSTANT_METRIC_SEMANTIC_MODEL_LOSS, "order_count")
        ]

    def test_constant_metric_with_a_single_semantic_model_loses_nothing(self) -> None:
        orders = semantic_model_with_guaranteed_meta(name="orders")
        metric = _metric_with_agg("order_count", AggregationType.COUNT, "1", "orders")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[orders], metrics=[metric]))

        assert result.issues == []

    @pytest.mark.parametrize("agg", [AggregationType.MAX, AggregationType.AVERAGE])
    def test_non_sum_constant_metric_is_not_flagged(self, agg: AggregationType) -> None:
        """Only SUM of a constant is refused on the way back, so only SUM gets the loss warning."""
        customers = semantic_model_with_guaranteed_meta(name="customers")
        orders = semantic_model_with_guaranteed_meta(name="orders")
        metric = _metric_with_agg("m", agg, "1", "orders")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[customers, orders], metrics=[metric]))

        assert result.issues == []

    def test_unparseable_expr_does_not_abort_the_conversion(self) -> None:
        """An unterminated quote is a sqlglot TokenError, not a ParseError; it must not crash the run."""
        customers = semantic_model_with_guaranteed_meta(name="customers")
        orders = semantic_model_with_guaranteed_meta(name="orders")
        metric = _metric_with_agg("m", AggregationType.SUM, "CASE WHEN status = 'paid THEN amount END", "orders")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[customers, orders], metrics=[metric]))

        assert [m.name for m in _ossie_metrics(result.output)] == ["m"]
        assert result.issues == []

    def test_column_metric_with_several_semantic_models_loses_nothing(self) -> None:
        customers = semantic_model_with_guaranteed_meta(name="customers")
        orders = semantic_model_with_guaranteed_meta(name="orders")
        metric = _metric_with_agg("revenue", AggregationType.SUM, "amount", "orders")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[customers, orders], metrics=[metric]))

        assert result.issues == []

    def test_legacy_measure_based_count_also_converts(self) -> None:
        """A SIMPLE metric over a legacy Measure(agg=count, expr=1) is a row count too, not just the

        newer metric_aggregation_params shape. It converts correctly with no special-casing, because
        MetricFlow's own transform normalizes both shapes to the same agg=SUM, expr='1' before this
        converter ever sees the metric.
        """
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("order_count_measure", agg=AggregationType.COUNT, expr="1")],
        )
        metric = _simple_metric("order_count", measure_name="order_count_measure")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[orders], metrics=[metric])).output

        assert _expression_text(_ossie_metrics(result)[0].expression) == "SUM(1)"

    def test_filtered_count_of_all_rows_keeps_the_filter(self) -> None:
        orders = semantic_model_with_guaranteed_meta(name="orders")
        metric = _metric_with_agg("paid_orders", AggregationType.COUNT, "1", "orders", filter_sql="status = 'paid'")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[orders], metrics=[metric])).output

        assert (
            _expression_text(_ossie_metrics(result)[0].expression) == "SUM(CASE WHEN status = 'paid' THEN 1 END)"
        )

    # --- RATIO ---

    def test_ratio_metric_inlines_sub_expressions(self, snapshot: SnapshotAssertion) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("order_count", agg=AggregationType.COUNT, expr="order_id"),
            ],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        order_count_m = _simple_metric("order_count", "order_count")
        arpu = PydanticMetric(
            name="arpu",
            description=None,
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name="revenue"),
                denominator=PydanticMetricInput(name="order_count"),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter()
            .convert(_manifest(semantic_models=[sm], metrics=[revenue_m, order_count_m, arpu]))
            .output
        )

        arpu_ossie = next(m for m in _ossie_metrics(result) if m.name == "arpu")
        assert _expression_text(arpu_ossie.expression) == (
            "(SUM(orders.revenue)) / NULLIF(SUM(CASE WHEN orders.order_id IS NOT NULL THEN 1 ELSE 0 END), 0)"
        )
        assert result.to_ossie_yaml() == snapshot

    # --- DERIVED ---

    def test_derived_metric_inlines_sub_expressions(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("cost", agg=AggregationType.SUM, expr="cost_amount"),
            ],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        cost_m = _simple_metric("cost", "cost")
        profit = PydanticMetric(
            name="profit",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue - cost",
                metrics=[
                    PydanticMetricInput(name="revenue"),
                    PydanticMetricInput(name="cost"),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue_m, cost_m, profit])).output
        )

        profit_ossie = next(m for m in _ossie_metrics(result) if m.name == "profit")
        assert _expression_text(profit_ossie.expression) == "SUM(orders.revenue) - SUM(orders.cost)"

    def test_derived_metric_uses_alias_for_substitution(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("cost", agg=AggregationType.SUM, expr="cost_amount"),
            ],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        cost_m = _simple_metric("cost", "cost")
        profit = PydanticMetric(
            name="profit",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="r - c",
                metrics=[
                    PydanticMetricInput(name="revenue", alias="r"),
                    PydanticMetricInput(name="cost", alias="c"),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue_m, cost_m, profit])).output
        )

        profit_ossie = next(m for m in _ossie_metrics(result) if m.name == "profit")
        assert _expression_text(profit_ossie.expression) == "SUM(orders.revenue) - SUM(orders.cost)"

    def test_derived_metric_does_not_re_expand_an_inlined_reference(self) -> None:
        """A reference is substituted once, even when its name appears in already-inlined text.

        `gross` inlines to `SUM(orders.net)`, which contains the name of the second
        input metric. Substituting references one at a time would expand `net` inside
        that text as well.
        """
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("gross", agg=AggregationType.SUM, expr="net"),
                _measure("net", agg=AggregationType.SUM, expr="net_amount"),
            ],
        )
        gross_m = _simple_metric("gross", "gross")
        net_m = _simple_metric("net", "net")
        margin = PydanticMetric(
            name="margin",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="gross - net",
                metrics=[
                    PydanticMetricInput(name="gross"),
                    PydanticMetricInput(name="net"),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[gross_m, net_m, margin])).output
        )

        margin_ossie = next(m for m in _ossie_metrics(result) if m.name == "margin")
        assert _expression_text(margin_ossie.expression) == "SUM(orders.gross) - SUM(orders.net)"

    def test_derived_metric_preserves_backslashes_from_a_filter(self) -> None:
        """Backslashes in an inlined expression survive substitution verbatim.

        A resolved expression is inserted as a literal, not as a `re.sub` replacement
        template, so an escape sequence such as `\\b` in a filter's SQL is not
        reinterpreted (`\\b` would otherwise become a backspace character).
        """
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        revenue_m.filter = _filter(r"{{ Dimension('order__path') }} LIKE 'a\b'")
        scaled = PydanticMetric(
            name="scaled",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue * 2",
                metrics=[PydanticMetricInput(name="revenue")],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue_m, scaled])).output

        revenue_ossie = next(m for m in _ossie_metrics(result) if m.name == "revenue")
        scaled_ossie = next(m for m in _ossie_metrics(result) if m.name == "scaled")
        assert _expression_text(revenue_ossie.expression) == (
            r"SUM(CASE WHEN order__path LIKE 'a\b' THEN orders.revenue END)"
        )
        assert _expression_text(scaled_ossie.expression) == (
            r"SUM(CASE WHEN order__path LIKE 'a\b' THEN orders.revenue END) * 2"
        )

    def test_derived_metric_drops_a_used_reference_listed_twice_with_differing_filters(self) -> None:
        """An input metric listed twice under one used reference, resolving differently, is ambiguous.

        MetricFlow accepts this shape — `DerivedMetricRule._validate_alias_collision`
        only compares entries that set an alias — so the converter has to handle it. It
        drops the metric and records an issue, as it does for every other unsupported
        shape, rather than failing the whole conversion.
        """
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        both = PydanticMetric(
            name="both",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue",
                metrics=[
                    PydanticMetricInput(name="revenue", filter=_filter("{{ Dimension('order__region') }} = 'EU'")),
                    PydanticMetricInput(name="revenue", filter=_filter("{{ Dimension('order__region') }} = 'US'")),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue_m, both]))

        assert [m.name for m in _ossie_metrics(result.output)] == ["revenue"]
        assert len(result.issues) == 1
        assert result.issues[0].issue_type == ConverterIssueType.AMBIGUOUS_REFERENCE_METRIC_DROPPED
        assert result.issues[0].element_name == "both"

    def test_derived_metric_accepts_a_duplicate_reference_the_expression_never_uses(self) -> None:
        """A reference that is never substituted cannot be ambiguous, however it resolves."""
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        constant = PydanticMetric(
            name="constant",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="1 + 1",
                metrics=[
                    PydanticMetricInput(name="revenue", filter=_filter("{{ Dimension('order__region') }} = 'EU'")),
                    PydanticMetricInput(name="revenue", filter=_filter("{{ Dimension('order__region') }} = 'US'")),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue_m, constant]))

        exported = next(m for m in _ossie_metrics(result.output) if m.name == "constant")
        assert _expression_text(exported.expression) == "1 + 1"
        assert result.issues == []

    def test_derived_metric_accepts_a_duplicate_that_restates_the_enclosing_filter(self) -> None:
        """Restating a filter the enclosing metric already applies is redundant, not ambiguous.

        AND is idempotent, so the bare occurrence and the one repeating the parent's own
        filter describe the same set of rows and must not be treated as two resolutions.
        """
        region_eu = "{{ Dimension('order__region') }} = 'EU'"
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        scaled = PydanticMetric(
            name="scaled",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue * 2",
                metrics=[
                    PydanticMetricInput(name="revenue"),
                    PydanticMetricInput(name="revenue", filter=_filter(region_eu)),
                ],
            ),
            filter=_filter(region_eu),
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue_m, scaled]))

        scaled_ossie = next(m for m in _ossie_metrics(result.output) if m.name == "scaled")
        assert _expression_text(scaled_ossie.expression) == (
            "SUM(CASE WHEN order__region = 'EU' THEN orders.revenue END) * 2"
        )
        assert result.issues == [
            ConverterIssue(issue_type=ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS, element_name="scaled")
        ]

    def test_derived_metric_accepts_a_reference_listed_twice_resolving_identically(self) -> None:
        """A redundant duplicate is not ambiguous: both occurrences resolve to the same SQL."""
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        doubled = PydanticMetric(
            name="doubled",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue + revenue",
                metrics=[
                    PydanticMetricInput(name="revenue"),
                    PydanticMetricInput(name="revenue"),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue_m, doubled])).output
        )

        doubled_ossie = next(m for m in _ossie_metrics(result) if m.name == "doubled")
        assert _expression_text(doubled_ossie.expression) == "SUM(orders.revenue) + SUM(orders.revenue)"

    def test_every_issue_type_has_a_cli_reason(self) -> None:
        """The CLI looks each issue type up by key, so an unmapped one would crash the run."""
        from ossie_dbt.cli import _ISSUE_REASON

        assert set(_ISSUE_REASON) == set(ConverterIssueType)

    def test_derived_metric_nested(self, snapshot: SnapshotAssertion) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("cost", agg=AggregationType.SUM, expr="cost_amount"),
                _measure("expenses", agg=AggregationType.SUM, expr="expense_amount"),
            ],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        cost_m = _simple_metric("cost", "cost")
        expenses_m = _simple_metric("expenses", "expenses")
        gross_profit = PydanticMetric(
            name="gross_profit",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue - cost",
                metrics=[
                    PydanticMetricInput(name="revenue"),
                    PydanticMetricInput(name="cost"),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        net_profit = PydanticMetric(
            name="net_profit",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="gross_profit - expenses",
                metrics=[
                    PydanticMetricInput(name="gross_profit"),
                    PydanticMetricInput(name="expenses"),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter()
            .convert(
                _manifest(
                    semantic_models=[sm],
                    metrics=[revenue_m, cost_m, expenses_m, gross_profit, net_profit],
                )
            )
            .output
        )

        net_ossie = next(m for m in _ossie_metrics(result) if m.name == "net_profit")
        assert (
            _expression_text(net_ossie.expression)
            == "(SUM(orders.revenue) - SUM(orders.cost)) - SUM(orders.expenses)"
        )
        assert result.to_ossie_yaml() == snapshot

    def test_derived_metric_ref_not_corrupted_by_prefix_match(self) -> None:
        """Substituting 'revenue' must not corrupt 'revenue_adjusted' when it appears in the same expr."""
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("revenue_adjusted", agg=AggregationType.SUM, expr="adjusted_amount"),
            ],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        revenue_adjusted_m = _simple_metric("revenue_adjusted", "revenue_adjusted")
        derived = PydanticMetric(
            name="revenue_delta",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue - revenue_adjusted",
                metrics=[
                    PydanticMetricInput(name="revenue"),
                    PydanticMetricInput(name="revenue_adjusted"),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter()
            .convert(_manifest(semantic_models=[sm], metrics=[revenue_m, revenue_adjusted_m, derived]))
            .output
        )

        derived_ossie = next(m for m in _ossie_metrics(result) if m.name == "revenue_delta")
        assert _expression_text(derived_ossie.expression) == "SUM(orders.revenue) - SUM(orders.revenue_adjusted)"

    # --- CUMULATIVE ---

    def test_cumulative_metric_uses_base_aggregation(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        cumulative = PydanticMetric(
            name="cumulative_revenue",
            description=None,
            type=MetricType.CUMULATIVE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue"),
                cumulative_type_params=PydanticCumulativeTypeParams(
                    window=PydanticMetricTimeWindow(count=7, granularity="day"),
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[cumulative])).output

        metrics = _ossie_metrics(result)
        assert len(metrics) == 1
        assert metrics[0].name == "cumulative_revenue"
        assert _expression_text(metrics[0].expression) == "SUM(orders.revenue)"

    def test_cumulative_metric_via_sub_metric_reference(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        base = PydanticMetric(
            name="total_revenue",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(measure=PydanticMetricInputMeasure(name="revenue")),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        cumulative = PydanticMetric(
            name="cumulative_revenue",
            description=None,
            type=MetricType.CUMULATIVE,
            type_params=PydanticMetricTypeParams(
                cumulative_type_params=PydanticCumulativeTypeParams(
                    metric=PydanticMetricInput(name="total_revenue"),
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[base, cumulative])).output

        cumulative_ossie = next(m for m in _ossie_metrics(result) if m.name == "cumulative_revenue")
        assert _expression_text(cumulative_ossie.expression) == "SUM(orders.revenue)"

    # --- Edge cases ---

    def test_no_metrics_produces_no_ossie_metrics(self) -> None:
        sm = semantic_model_with_guaranteed_meta(name="orders")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert result.metrics is None

    def test_multiple_metrics_all_converted(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("order_count", agg=AggregationType.COUNT, expr="order_id"),
            ],
        )
        result = (
            MSIToOssieConverter()
            .convert(
                _manifest(
                    semantic_models=[sm],
                    metrics=[
                        _simple_metric("revenue", "revenue"),
                        _simple_metric("order_count", "order_count"),
                    ],
                )
            )
            .output
        )

        metrics = _ossie_metrics(result)
        assert len(metrics) == 2
        assert {m.name for m in metrics} == {"revenue", "order_count"}

    def test_conversion_metric_skipped(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("visits", agg=AggregationType.COUNT, expr="visit_id"),
                _measure("purchases", agg=AggregationType.COUNT, expr="purchase_id"),
            ],
        )
        conversion = PydanticMetric(
            name="purchase_rate",
            description=None,
            type=MetricType.CONVERSION,
            type_params=PydanticMetricTypeParams(
                conversion_type_params=PydanticConversionTypeParams(
                    base_measure=PydanticMetricInputMeasure(name="visits"),
                    conversion_measure=PydanticMetricInputMeasure(name="purchases"),
                    entity="user",
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[conversion])).output

        assert result.metrics is None


class TestConverterIssues:
    def test_conversion_metric_emits_issue(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("visits", agg=AggregationType.COUNT, expr="visit_id"),
                _measure("purchases", agg=AggregationType.COUNT, expr="purchase_id"),
            ],
        )
        conversion = PydanticMetric(
            name="purchase_rate",
            description=None,
            type=MetricType.CONVERSION,
            type_params=PydanticMetricTypeParams(
                conversion_type_params=PydanticConversionTypeParams(
                    base_measure=PydanticMetricInputMeasure(name="visits"),
                    conversion_measure=PydanticMetricInputMeasure(name="purchases"),
                    entity="user",
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[conversion]))

        dropped = [i for i in result.issues if i.issue_type == ConverterIssueType.CONVERSION_METRIC_DROPPED]
        assert len(dropped) == 1
        assert dropped[0].element_name == "purchase_rate"

    def test_private_metric_emits_issue(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        private_metric = PydanticMetric(
            name="revenue_internal",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue"),
                is_private=True,
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[private_metric]))

        assert len(result.issues) == 1
        assert result.issues[0].issue_type == ConverterIssueType.PRIVATE_METRIC_DROPPED
        assert result.issues[0].element_name == "revenue_internal"

    def test_private_metric_inlined_only_into_ratio_still_reports_visibility_loss(self) -> None:
        sm = semantic_model_with_guaranteed_meta(name="orders")
        numerator = _metric_with_agg(
            "revenue_internal", AggregationType.SUM, "amount", "orders", is_private=True
        )
        denominator = _metric_with_agg(
            "count_internal", AggregationType.COUNT, "order_id", "orders", is_private=True
        )
        ratio = PydanticMetric(
            name="average_revenue",
            description=None,
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name="revenue_internal"),
                denominator=PydanticMetricInput(name="count_internal"),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(
            _manifest(semantic_models=[sm], metrics=[numerator, denominator, ratio])
        )

        assert result.issues == [
            ConverterIssue(ConverterIssueType.PRIVATE_METRIC_DROPPED, "revenue_internal"),
            ConverterIssue(ConverterIssueType.PRIVATE_METRIC_DROPPED, "count_internal"),
        ]
        assert [m.name for m in _ossie_metrics(result.output)] == ["average_revenue"]
        assert "SUM(orders.amount)" in _expression_text(_ossie_metrics(result.output)[0].expression)

    def test_private_ratio_input_also_used_by_derived_metric_keeps_loss_warning(self) -> None:
        sm = semantic_model_with_guaranteed_meta(name="orders")
        internal = _metric_with_agg("internal", AggregationType.SUM, "amount", "orders", is_private=True)
        denominator = _metric_with_agg("total", AggregationType.COUNT, "order_id", "orders")
        ratio = PydanticMetric(
            name="average_revenue",
            description=None,
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name="internal"),
                denominator=PydanticMetricInput(name="total"),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        derived = PydanticMetric(
            name="double_revenue",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="internal * 2",
                metrics=[PydanticMetricInput(name="internal")],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(
            _manifest(semantic_models=[sm], metrics=[internal, denominator, ratio, derived])
        )

        assert {m.name for m in _ossie_metrics(result.output)} == {"total", "average_revenue", "double_revenue"}
        assert result.issues == [ConverterIssue(ConverterIssueType.PRIVATE_METRIC_DROPPED, "internal")]

    def test_private_input_of_dropped_ratio_still_reports_loss(self) -> None:
        sm = semantic_model_with_guaranteed_meta(name="orders")
        internal = _metric_with_agg("internal", AggregationType.SUM, "amount", "orders", is_private=True)
        ratio = PydanticMetric(
            name="nonportable_ratio",
            description=None,
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(
                    name="internal",
                    offset_window=PydanticMetricTimeWindow(count=1, granularity="month"),
                ),
                denominator=PydanticMetricInput(name="internal"),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[internal, ratio]))

        assert result.output.metrics is None
        assert result.issues == [
            ConverterIssue(ConverterIssueType.PRIVATE_METRIC_DROPPED, "internal"),
            ConverterIssue(ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS, "nonportable_ratio"),
        ]

    def test_natural_entity_emits_issue(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="users",
            entities=[_entity("user", entity_type=EntityType.NATURAL, expr="user_id")],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm]))

        assert len(result.issues) == 1
        assert result.issues[0].issue_type == ConverterIssueType.NATURAL_ENTITY_DROPPED
        assert result.issues[0].element_name == "user"

    @pytest.mark.parametrize(
        "kwargs",
        [{"fill_nulls_with": 0}, {"join_to_timespine": True}],
        ids=["fill_nulls_with", "join_to_timespine"],
    )
    def test_timespine_null_filling_is_preserved_with_an_issue(self, kwargs) -> None:
        """Null filling is unrepresentable, but it does not change the aggregation.

        Dropping these metrics loses a convertible SUM over a real column; the
        CUMULATIVE path already sets the precedent of keeping the base
        aggregation and reporting the loss.
        """
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        metric = PydanticMetric(
            name="revenue",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue"), **kwargs
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric]))

        assert {m.name for m in _ossie_metrics(result.output)} == {"revenue"}
        assert [i.element_name for i in result.issues] == ["revenue"]
        assert result.issues[0].issue_type is ConverterIssueType.TIMESPINE_SEMANTICS_LOSS

    def test_derived_metric_over_a_null_filled_input_is_preserved(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        filled = PydanticMetric(
            name="revenue",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue"), fill_nulls_with=0
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        doubled = PydanticMetric(
            name="double_revenue",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue * 2", metrics=[PydanticMetricInput(name="revenue")]
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[filled, doubled]))

        assert {m.name for m in _ossie_metrics(result.output)} == {"revenue", "double_revenue"}
        assert {i.issue_type for i in result.issues} == {ConverterIssueType.TIMESPINE_SEMANTICS_LOSS}

    def test_cumulative_metric_emits_issue(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        base = _simple_metric("revenue", "revenue")
        cumulative = PydanticMetric(
            name="cumulative_revenue",
            description=None,
            type=MetricType.CUMULATIVE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue"),
                cumulative_type_params=PydanticCumulativeTypeParams(
                    window=PydanticMetricTimeWindow(count=7, granularity="day"),
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[base, cumulative]))

        cumulative_issues = [i for i in result.issues if i.issue_type == ConverterIssueType.CUMULATIVE_SEMANTICS_LOSS]
        assert len(cumulative_issues) == 1
        assert cumulative_issues[0].element_name == "cumulative_revenue"

    def test_derived_metric_depending_on_cumulative_is_dropped(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        base = _simple_metric("revenue", "revenue")
        cumulative = PydanticMetric(
            name="rolling_revenue",
            description=None,
            type=MetricType.CUMULATIVE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue"),
                cumulative_type_params=PydanticCumulativeTypeParams(
                    window=PydanticMetricTimeWindow(count=7, granularity="day"),
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        derived = PydanticMetric(
            name="rolling_margin",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="rolling_revenue / revenue",
                metrics=[PydanticMetricInput(name="rolling_revenue"), PydanticMetricInput(name="revenue")],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[base, cumulative, derived]))

        derived_issues = [
            i for i in result.issues if i.issue_type == ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS
        ]
        assert [i.element_name for i in derived_issues] == ["rolling_margin"]
        assert {m.name for m in _ossie_metrics(result.output)} == {"revenue", "rolling_revenue"}

    def test_derived_metric_with_offset_input_is_dropped(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue = _simple_metric("revenue", "revenue")
        change = PydanticMetric(
            name="month_over_month_growth",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="(cur - pre) / pre",
                metrics=[
                    PydanticMetricInput(name="revenue", alias="cur"),
                    PydanticMetricInput(
                        name="revenue",
                        alias="pre",
                        offset_window=PydanticMetricTimeWindow(count=1, granularity="month"),
                    ),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue, change]))

        derived_issues = [
            i for i in result.issues if i.issue_type == ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS
        ]
        assert [i.element_name for i in derived_issues] == ["month_over_month_growth"]
        assert {m.name for m in _ossie_metrics(result.output)} == {"revenue"}

    def test_non_additive_metric_is_dropped(self) -> None:
        # Stock on hand: the last count per store, summed. A plain SUM over all rows would be wrong.
        non_additive = PydanticNonAdditiveDimensionParameters(
            name="counted_on", window_choice=AggregationType.MAX, window_groupings=["store"]
        )
        on_measure = semantic_model_with_guaranteed_meta(
            name="inventory",
            measures=[
                PydanticMeasure(
                    name="stock", agg=AggregationType.SUM, expr="stock", non_additive_dimension=non_additive
                )
            ],
        )
        on_metric = _metric_with_agg("stock_on_hand", AggregationType.SUM, "stock", "inventory")
        assert on_metric.type_params.metric_aggregation_params is not None
        on_metric.type_params.metric_aggregation_params.non_additive_dimension = non_additive
        derived = PydanticMetric(
            name="double_stock",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="stock_on_hand * 2",
                metrics=[PydanticMetricInput(name="stock_on_hand")],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        for manifest in (
            _manifest(semantic_models=[on_measure], metrics=[_simple_metric("stock_on_hand", "stock"), derived]),
            _manifest(
                semantic_models=[semantic_model_with_guaranteed_meta(name="inventory")],
                metrics=[on_metric, derived],
            ),
        ):
            result = MSIToOssieConverter().convert(manifest)

            assert result.output.metrics is None
            assert result.issues == [
                ConverterIssue(ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS, "stock_on_hand"),
                ConverterIssue(ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS, "double_stock"),
            ]

    def test_derived_metric_with_offset_to_grain_input_is_dropped(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue = _simple_metric("revenue", "revenue")
        ytd = PydanticMetric(
            name="ytd_growth",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="(cur - soy) / soy",
                metrics=[
                    PydanticMetricInput(name="revenue", alias="cur"),
                    PydanticMetricInput(
                        name="revenue",
                        alias="soy",
                        offset_to_grain="year",
                    ),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue, ytd]))

        assert any(
            i.issue_type == ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS and i.element_name == "ytd_growth"
            for i in result.issues
        )
        assert {m.name for m in _ossie_metrics(result.output)} == {"revenue"}

    def test_nested_derived_metric_with_offset_dependency_is_dropped(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue = _simple_metric("revenue", "revenue")
        prior_revenue = PydanticMetric(
            name="prior_revenue",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="pre",
                metrics=[
                    PydanticMetricInput(
                        name="revenue",
                        alias="pre",
                        offset_window=PydanticMetricTimeWindow(count=1, granularity="month"),
                    )
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        growth = PydanticMetric(
            name="nested_growth",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue / prior_revenue - 1",
                metrics=[PydanticMetricInput(name="revenue"), PydanticMetricInput(name="prior_revenue")],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(
            _manifest(semantic_models=[sm], metrics=[revenue, prior_revenue, growth])
        )

        issue_names = {
            issue.element_name
            for issue in result.issues
            if issue.issue_type == ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS
        }
        assert issue_names == {"prior_revenue", "nested_growth"}
        assert {m.name for m in _ossie_metrics(result.output)} == {"revenue"}

    def test_ratio_metric_with_offset_input_is_dropped(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        revenue = _simple_metric("revenue", "revenue")
        ratio = PydanticMetric(
            name="month_over_month_ratio",
            description=None,
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(
                    name="revenue",
                    offset_window=PydanticMetricTimeWindow(count=1, granularity="month"),
                ),
                denominator=PydanticMetricInput(name="revenue"),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue, ratio]))

        ratio_issues = [
            issue
            for issue in result.issues
            if issue.issue_type == ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS
        ]
        assert [issue.element_name for issue in ratio_issues] == ["month_over_month_ratio"]
        assert {m.name for m in _ossie_metrics(result.output)} == {"revenue"}

    def test_derived_metric_depending_on_conversion_is_dropped(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("visits", agg=AggregationType.COUNT, expr="visit_id"),
                _measure("purchases", agg=AggregationType.COUNT, expr="purchase_id"),
            ],
        )
        conversion = PydanticMetric(
            name="purchase_rate",
            description=None,
            type=MetricType.CONVERSION,
            type_params=PydanticMetricTypeParams(
                conversion_type_params=PydanticConversionTypeParams(
                    base_measure=PydanticMetricInputMeasure(name="visits"),
                    conversion_measure=PydanticMetricInputMeasure(name="purchases"),
                    entity="user",
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        derived = PydanticMetric(
            name="scaled_purchase_rate",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="purchase_rate * 100",
                metrics=[PydanticMetricInput(name="purchase_rate")],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[conversion, derived]))

        assert any(
            i.issue_type == ConverterIssueType.CONVERSION_METRIC_DROPPED and i.element_name == "purchase_rate"
            for i in result.issues
        )
        assert any(
            i.issue_type == ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS
            and i.element_name == "scaled_purchase_rate"
            for i in result.issues
        )
        assert result.output.metrics is None

    def test_ordinary_derived_metric_is_not_flagged(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("cost", agg=AggregationType.SUM, expr="cost"),
            ],
        )
        revenue = _simple_metric("revenue", "revenue")
        cost = _simple_metric("cost", "cost")
        margin = PydanticMetric(
            name="margin",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue - cost",
                metrics=[PydanticMetricInput(name="revenue"), PydanticMetricInput(name="cost")],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue, cost, margin]))

        assert not any(i.issue_type == ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS for i in result.issues)
        assert {m.name for m in _ossie_metrics(result.output)} == {"revenue", "cost", "margin"}


class TestFilterRendering:
    """Unit tests for the Jinja → SQL rendering of where-filter templates."""

    def test_plain_sql_passthrough(self) -> None:
        assert _render_filter_template("status = 'paid'") == "status = 'paid'"

    def test_dimension_reference(self) -> None:
        assert _render_filter_template("{{ Dimension('order__status') }} = 'paid'") == "order__status = 'paid'"

    def test_dimension_with_grain(self) -> None:
        result = _render_filter_template("{{ Dimension('order__ds').grain('day') }} >= '2023-01-01'")
        assert result == "order__ds__day >= '2023-01-01'"

    def test_time_dimension_with_grain_arg(self) -> None:
        result = _render_filter_template("{{ TimeDimension('order__ds', 'week') }} >= '2023-01-01'")
        assert result == "order__ds__week >= '2023-01-01'"

    def test_time_dimension_without_grain(self) -> None:
        assert _render_filter_template("{{ TimeDimension('metric_time') }} IS NOT NULL") == "metric_time IS NOT NULL"

    def test_entity_reference(self) -> None:
        assert _render_filter_template("{{ Entity('user') }} != 'bot'") == "user != 'bot'"

    def test_metric_reference(self) -> None:
        assert _render_filter_template("{{ Metric('revenue') }} > 0") == "revenue > 0"
        
    def test_ssti_gadget_payload_is_blocked(self) -> None:  # noqa: D102
        with pytest.raises(jinja2.exceptions.SecurityError):
            _render_filter_template("{{ cycler.__init__.__globals__.os.popen('id').read() }}")


class TestMetricFilterFlattening:
    def test_metric_level_filter_inlines_case_when(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        metric = PydanticMetric(
            name="paid_revenue",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(measure=PydanticMetricInputMeasure(name="revenue")),
            filter=_filter("status = 'paid'"),
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output

        assert (
            _expression_text(_ossie_metrics(result)[0].expression)
            == "SUM(CASE WHEN status = 'paid' THEN orders.revenue END)"
        )

    def test_measure_level_filter_inlines_case_when(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        metric = PydanticMetric(
            name="paid_revenue",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue", filter=_filter("status = 'paid'")),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output

        assert (
            _expression_text(_ossie_metrics(result)[0].expression)
            == "SUM(CASE WHEN status = 'paid' THEN orders.revenue END)"
        )

    def test_metric_and_measure_filters_combined_with_and(self, snapshot: SnapshotAssertion) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        metric = PydanticMetric(
            name="paid_intl_revenue",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue", filter=_filter("status = 'paid'")),
            ),
            filter=_filter("region = 'intl'"),
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output

        assert _expression_text(_ossie_metrics(result)[0].expression) == (
            "SUM(CASE WHEN (status = 'paid') AND (region = 'intl') THEN orders.revenue END)"
        )
        assert result.to_ossie_yaml() == snapshot

    @pytest.mark.parametrize(
        ("reference", "field"),
        [
            ("Dimension('order_id__country')", "orders.country"),
            ("Dimension('country')", "orders.country"),
            ("TimeDimension('ordered_at')", "orders.ordered_at"),
            ("Entity('customer_id')", "orders.customer_id"),
            ("Dimension('customer_id__country')", "customer_id__country"),
            ("TimeDimension('ordered_at', 'week')", "ordered_at__week"),
        ],
    )
    def test_jinja_filter_resolution_stays_within_the_input_dataset(self, reference: str, field: str) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("order_id"), _entity("customer_id", EntityType.FOREIGN)],
            dimensions=[
                _dimension("country", expr="country_code"),
                _dimension("ordered_at", DimensionType.TIME, granularity=TimeGranularity.DAY),
                _dimension("amount"),
            ],
        )
        metric = _metric_with_agg(
            "filtered_revenue",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql=f"{{{{ {reference} }}}} IS NOT NULL",
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output

        assert (
            _expression_text(_ossie_metrics(result)[0].expression)
            == f"SUM(CASE WHEN {field} IS NOT NULL THEN orders.amount END)"
        )

    def test_inherited_jinja_filter_uses_each_input_metrics_dataset(self) -> None:
        models = [
            semantic_model_with_guaranteed_meta(name=name, dimensions=[_dimension("status"), _dimension("amount")])
            for name in ("orders", "returns")
        ]
        revenue = _metric_with_agg("revenue", AggregationType.SUM, "amount", "orders")
        refunds = _metric_with_agg("refunds", AggregationType.SUM, "amount", "returns")
        ratio = PydanticMetric(
            name="completed_refund_ratio",
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name="refunds"),
                denominator=PydanticMetricInput(name="revenue"),
            ),
            filter=_filter("{{ Dimension('status') }} = 'completed'"),
            metadata=default_meta(),
        )
        result = (
            MSIToOssieConverter().convert(_manifest(semantic_models=models, metrics=[revenue, refunds, ratio])).output
        )

        exported = next(metric for metric in _ossie_metrics(result) if metric.name == ratio.name)
        assert _expression_text(exported.expression) == (
            "(SUM(CASE WHEN returns.status = 'completed' THEN returns.amount END))"
            " / NULLIF(SUM(CASE WHEN orders.status = 'completed' THEN orders.amount END), 0)"
        )

    def test_ratio_metric_filter_propagated_to_both_sides(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("order_count", agg=AggregationType.COUNT, expr="order_id"),
            ],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        order_count_m = _simple_metric("order_count", "order_count")
        arpu = PydanticMetric(
            name="paid_arpu",
            description=None,
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name="revenue"),
                denominator=PydanticMetricInput(name="order_count"),
            ),
            filter=_filter("status = 'paid'"),
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter()
            .convert(_manifest(semantic_models=[sm], metrics=[revenue_m, order_count_m, arpu]))
            .output
        )

        paid_arpu = next(m for m in _ossie_metrics(result) if m.name == "paid_arpu")
        assert _expression_text(paid_arpu.expression) == (
            "(SUM(CASE WHEN status = 'paid' THEN orders.revenue END))"
            " / "
            "NULLIF(SUM(CASE WHEN status = 'paid' THEN CASE WHEN orders.order_id IS NOT NULL THEN 1 ELSE 0 END END), 0)"
        )

    def test_derived_metric_filter_propagated_to_sub_expressions(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("cost", agg=AggregationType.SUM, expr="cost_amount"),
            ],
        )
        revenue_m = _simple_metric("revenue", "revenue")
        cost_m = _simple_metric("cost", "cost")
        profit = PydanticMetric(
            name="paid_profit",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="revenue - cost",
                metrics=[PydanticMetricInput(name="revenue"), PydanticMetricInput(name="cost")],
            ),
            filter=_filter("status = 'paid'"),
            metadata=default_meta(),
            config=None,
        )
        result = (
            MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[revenue_m, cost_m, profit])).output
        )

        paid_profit = next(m for m in _ossie_metrics(result) if m.name == "paid_profit")
        assert _expression_text(paid_profit.expression) == (
            "SUM(CASE WHEN status = 'paid' THEN orders.revenue END)"
            " - "
            "SUM(CASE WHEN status = 'paid' THEN orders.cost END)"
        )

    def test_no_filter_produces_plain_expression(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        result = (
            MSIToOssieConverter()
            .convert(_manifest(semantic_models=[sm], metrics=[_simple_metric("revenue", "revenue")]))
            .output
        )

        assert _expression_text(_ossie_metrics(result)[0].expression) == "SUM(orders.revenue)"


class TestOssieJsonSerialization:
    def test_to_ossie_json_produces_valid_json(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            description="Order data",
            dimensions=[_dimension("ds", dim_type=DimensionType.TIME, granularity=TimeGranularity.DAY)],
            measures=[_measure("revenue", expr="amount")],
            entities=[_entity("order_id", entity_type=EntityType.PRIMARY)],
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm]), ossie_model_name="my_project").output
        parsed = json.loads(result.to_ossie_json())

        assert parsed["version"] == "0.3.0.dev0"
        assert next(iter(parsed)) == "version"
        assert "semantic_model" not in parsed
        assert parsed["name"] == "my_project"

    def test_to_ossie_json_excludes_none_fields(self) -> None:
        sm = semantic_model_with_guaranteed_meta(name="orders")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output
        parsed = json.loads(result.to_ossie_json())

        dataset = parsed["datasets"][0]
        assert "primary_key" not in dataset
        assert "unique_keys" not in dataset
        assert "fields" not in dataset


class TestDatatypeMetadata:
    @staticmethod
    def _convert(
        config: Optional[dict], legacy_measure: bool = False, native_datatype: Optional[DataType] = None
    ) -> OssieSemanticModel:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[_dimension("status")],
            measures=[_measure("revenue", expr="amount")] if legacy_measure else [],
        )
        metric = (
            _simple_metric("revenue", "revenue")
            if legacy_measure
            else _metric_with_agg("revenue", AggregationType.SUM, "amount", "orders")
        )
        raw_manifest = json.loads(_manifest(semantic_models=[sm], metrics=[metric]).json())
        raw_manifest["semantic_models"][0]["dimensions"][0]["config"] = config
        raw_manifest["metrics"][0]["config"] = config
        if native_datatype is not None:
            raw_manifest["semantic_models"][0]["dimensions"][0]["datatype"] = native_datatype.value
            raw_manifest["metrics"][0]["datatype"] = native_datatype.value
        manifest = parse_manifest_from_dbt_generated_manifest(json.dumps(raw_manifest))
        return MSIToOssieConverter().convert(manifest).output

    @pytest.mark.parametrize("datatype", list(OssieDataType))
    @pytest.mark.parametrize("legacy_measure", [False, True])
    def test_datatype_survives_manifest_parsing(self, datatype: OssieDataType, legacy_measure: bool) -> None:
        result = self._convert({"meta": {"ossie": {"datatype": datatype.value}}}, legacy_measure)

        assert _fields(result)[0].datatype is datatype
        assert _ossie_metrics(result)[0].datatype is datatype
        serialized = json.loads(result.to_ossie_json())
        assert serialized["datasets"][0]["fields"][0]["datatype"] == datatype.value
        assert serialized["metrics"][0]["datatype"] == datatype.value

    @pytest.mark.parametrize(
        "config",
        [
            None,
            {},
            {"meta": {}},
            {"meta": {"other": {"datatype": "String"}}},
            {"meta": {"ossie": None}},
            {"meta": {"ossie": {}}},
            {"meta": {"ossie": {"datatype": None}}},
        ],
    )
    def test_missing_datatype_remains_unset(self, config: Optional[dict]) -> None:
        result = self._convert(config)

        assert _fields(result)[0].datatype is None
        assert _ossie_metrics(result)[0].datatype is None
        serialized = json.loads(result.to_ossie_json())
        assert "datatype" not in serialized["datasets"][0]["fields"][0]
        assert "datatype" not in serialized["metrics"][0]

    @pytest.mark.parametrize("datatype", ["VARCHAR", "string", "", 123, {}, [], True])
    def test_invalid_datatype_is_ignored(self, datatype: object) -> None:
        result = self._convert({"meta": {"ossie": {"datatype": datatype}}})

        assert _fields(result)[0].datatype is None
        assert _ossie_metrics(result)[0].datatype is None

    @pytest.mark.parametrize("ossie_meta", ["String", [], 123, True])
    def test_invalid_ossie_metadata_is_ignored(self, ossie_meta: object) -> None:
        result = self._convert({"meta": {"ossie": ossie_meta}})

        assert _fields(result)[0].datatype is None
        assert _ossie_metrics(result)[0].datatype is None

    def test_native_datatype_takes_precedence(self) -> None:
        result = self._convert(
            {"meta": {"ossie": {"datatype": "Boolean"}}}, native_datatype=DataType.DATETIME_TZ
        )

        assert _fields(result)[0].datatype is OssieDataType.DATE_TIME_TZ
        assert _ossie_metrics(result)[0].datatype is OssieDataType.DATE_TIME_TZ
        serialized = json.loads(result.to_ossie_json())
        assert serialized["datasets"][0]["fields"][0]["datatype"] == "DateTimeTz"
        assert serialized["metrics"][0]["datatype"] == "DateTimeTz"

    def test_entity_datatype(self) -> None:
        entity = _entity("customer_id")
        entity.config = PydanticSemanticLayerElementConfig(meta={"ossie": {"datatype": "Integer"}})
        sm = semantic_model_with_guaranteed_meta(name="orders", entities=[entity])

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert _fields(result)[0].datatype is OssieDataType.INTEGER

    def test_measure_datatype(self) -> None:
        measure = _measure("amount", agg=AggregationType.AVERAGE)
        measure.config = PydanticSemanticLayerElementConfig(meta={"ossie": {"datatype": "Float"}})
        sm = semantic_model_with_guaranteed_meta(name="orders", measures=[measure])

        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output

        assert _fields(result)[0].datatype is OssieDataType.FLOAT

    @staticmethod
    def _manifest_with_generated_metric() -> PydanticSemanticManifest:
        measure = _measure("customer_count", agg=AggregationType.COUNT_DISTINCT, expr="customer_name")
        measure.create_metric = True
        measure.config = PydanticSemanticLayerElementConfig(meta={"ossie": {"datatype": "Integer"}})
        sm = semantic_model_with_guaranteed_meta(name="orders", measures=[measure])
        return _manifest(semantic_models=[sm])

    @pytest.mark.parametrize("input_form", ["raw", "parsed", "reserialized"])
    def test_generated_metric_preserves_measure_result_datatype(self, input_form: str) -> None:
        manifest = self._manifest_with_generated_metric()
        if input_form != "raw":
            manifest = parse_manifest_from_dbt_generated_manifest(manifest.json())
        if input_form == "reserialized":
            manifest = PydanticSemanticManifest.parse_raw(manifest.json())

        result = MSIToOssieConverter().convert(manifest).output

        assert _fields(result)[0].datatype is OssieDataType.INTEGER
        metric = _ossie_metrics(result)[0]
        assert _expression_text(metric.expression) == "COUNT(DISTINCT orders.customer_count)"
        assert metric.datatype is OssieDataType.INTEGER
        assert manifest.semantic_models[0].measures[0].config.meta["ossie"]["datatype"] == "Integer"

    def test_generated_metric_keeps_native_datatype(self) -> None:
        manifest = parse_manifest_from_dbt_generated_manifest(self._manifest_with_generated_metric().json())
        manifest.metrics[0].datatype = DataType.INTEGER

        result = MSIToOssieConverter().convert(manifest).output

        assert _fields(result)[0].datatype is OssieDataType.INTEGER
        assert _ossie_metrics(result)[0].datatype is OssieDataType.INTEGER

    def test_explicit_metric_keeps_its_own_annotation(self) -> None:
        manifest = self._manifest_with_generated_metric()
        metric = _simple_metric("customer_count", "customer_count")
        metric.config = PydanticSemanticLayerElementConfig(meta={"ossie": {"datatype": "Integer"}})
        manifest.metrics.append(metric)
        manifest = parse_manifest_from_dbt_generated_manifest(manifest.json())

        result = MSIToOssieConverter().convert(manifest).output

        assert _fields(result)[0].datatype is OssieDataType.INTEGER
        assert _ossie_metrics(result)[0].datatype is OssieDataType.INTEGER


class TestJoinedFilterReferences:
    """Filter references that reach another semantic model through an entity, and metric_time."""

    @staticmethod
    def _models(*, second_customer_model: bool = False) -> list:
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("customer_id", EntityType.FOREIGN)],
            dimensions=[
                _dimension("ordered_at", DimensionType.TIME, granularity=TimeGranularity.DAY),
                _dimension("channel"),
                _dimension("amount"),
            ],
        )
        orders = orders.copy(
            update={
                "primary_entity": "order",
                "defaults": PydanticSemanticModelDefaults(agg_time_dimension="ordered_at"),
            }
        )
        customers = semantic_model_with_guaranteed_meta(
            name="customers",
            entities=[_entity("customer_id")],
            dimensions=[
                _dimension("region", expr="region_code"),
                _dimension("first_order_on", DimensionType.TIME, granularity=TimeGranularity.DAY),
            ],
        )
        models = [orders, customers]
        if second_customer_model:
            models.append(customers.copy(update={"name": "customers_snapshot"}))
        return models

    @pytest.mark.parametrize(
        ("reference", "field"),
        [
            ("Dimension('customer_id__region')", "customers.region"),
            ("TimeDimension('customer_id__first_order_on', 'day')", "customers.first_order_on"),
            ("TimeDimension('metric_time', 'day')", "orders.ordered_at"),
            ("Dimension('order__channel')", "orders.channel"),
            # A coarser grain has no field to stand for it: the reference stays as MetricFlow wrote it.
            ("TimeDimension('customer_id__first_order_on', 'month')", "customer_id__first_order_on__month"),
            ("TimeDimension('metric_time', 'week')", "metric_time__week"),
            # A date part is not a granularity: day of month stays unresolved, as MetricFlow wrote it.
            ("TimeDimension('order__ordered_at').date_part('day')", "order__ordered_at__day"),
            ("TimeDimension('customer_id__first_order_on').date_part('day')", "customer_id__first_order_on__day"),
        ],
    )
    def test_reference_through_an_entity_resolves_to_the_related_dataset(self, reference: str, field: str) -> None:
        metric = _metric_with_agg(
            "filtered_revenue", AggregationType.SUM, "amount", "orders", filter_sql=f"{{{{ {reference} }}}} IS NOT NULL"
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=self._models(), metrics=[metric])).output

        assert (
            _expression_text(_ossie_metrics(result)[0].expression)
            == f"SUM(CASE WHEN {field} IS NOT NULL THEN orders.amount END)"
        )

    @pytest.mark.parametrize(
        ("names", "expected"),
        [
            (["Region"], "customers.Region"),
            (["Region", "REGION"], "customer_id__region"),
            (["REGION", "Region"], "customer_id__region"),
            (["region", "Region"], "customers.region"),
        ],
    )
    def test_lowercase_alias_requires_a_unique_dimension(self, names: list[str], expected: str) -> None:
        orders, customers = self._models()
        customers = customers.copy(update={"dimensions": [_dimension(name) for name in names]})
        models = {model.name: model for model in (orders, customers)}

        rendered = _render_filter_template("{{ Dimension('customer_id__region') }}", orders, models)

        assert rendered == expected

    def test_reference_stays_unresolved_when_a_second_model_keyed_on_the_entity_declares_it(self) -> None:
        # customers_snapshot is a copy of customers, so both declare region.
        metric = _metric_with_agg(
            "filtered_revenue",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql="{{ Dimension('customer_id__region') }} = 'EMEA'",
        )
        manifest = _manifest(semantic_models=self._models(second_customer_model=True), metrics=[metric])
        result = MSIToOssieConverter().convert(manifest).output

        assert _expression_text(_ossie_metrics(result)[0].expression) == (
            "SUM(CASE WHEN customer_id__region = 'EMEA' THEN orders.amount END)"
        )

    @staticmethod
    def _with_segments(*names: str) -> dict:
        # A second model keyed on customer_id, as dbt projects often spread a customer's attributes.
        segments = semantic_model_with_guaranteed_meta(
            name="customer_segments",
            entities=[_entity("customer_id")],
            dimensions=[_dimension(name) for name in names],
        )
        return {model.name: model for model in (*TestJoinedFilterReferences._models(), segments)}

    @pytest.mark.parametrize(
        ("reference", "expected"),
        [
            # Each name belongs to one of the models keyed on customer_id, which MetricFlow joins for it.
            ("customer_id__region", "customers.region"),
            ("customer_id__segment", "customer_segments.segment"),
            # No model keyed on customer_id declares it: the reference stays as MetricFlow wrote it.
            ("customer_id__tier", "customer_id__tier"),
        ],
    )
    def test_reference_resolves_to_the_one_model_keyed_on_the_entity_that_declares_it(
        self, reference: str, expected: str
    ) -> None:
        models = self._with_segments("segment")

        rendered = _render_filter_template(f"{{{{ Dimension('{reference}') }}}} = 'x'", models["orders"], models)

        assert rendered == f"{expected} = 'x'"

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("name", ["region", "Region"])
    @pytest.mark.parametrize("key", [EntityType.PRIMARY, EntityType.UNIQUE, EntityType.NATURAL, EntityType.FOREIGN])
    def test_home_dimension_competes_only_through_a_key(self, reverse: bool, name: str, key: EntityType) -> None:
        home = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("customer_id", key)],
            dimensions=[_dimension("region")],
        )
        target = semantic_model_with_guaranteed_meta(
            name="customers", entities=[_entity("customer_id")], dimensions=[_dimension(name), _dimension("city")]
        )
        models = {m.name: m for m in ([target, home] if reverse else [home, target])}
        rendered = _render_filter_template(
            "{{ Dimension('customer_id__region') }} = {{ Dimension('region') }} "
            "AND {{ Dimension('customer_id__city') }} = 'Paris'",
            home,
            models,
        )
        expected = f"customers.{name}" if key is EntityType.FOREIGN else "customer_id__region"
        assert rendered == f"{expected} = orders.region AND customers.city = 'Paris'"

    def test_primary_entity_name_alone_does_not_make_a_competing_join(self) -> None:
        _, home = self._models()
        other = semantic_model_with_guaranteed_meta(
            name="segments", entities=[], dimensions=[_dimension("region")]
        )
        other = other.copy(update={"primary_entity": "customer_id"})
        models = {m.name: m for m in (home, other)}

        assert _render_filter_template("{{ Dimension('customer_id__region') }}", home, models) == "customers.region"

    @pytest.mark.parametrize(
        ("target_key", "home_validity", "target_validity", "expected"),
        [
            (EntityType.NATURAL, False, False, "customers.region"),
            (EntityType.NATURAL, False, True, "customer_id__region"),
            (EntityType.UNIQUE, True, True, "customers.region"),
            (EntityType.UNIQUE, True, False, "customer_id__region"),
        ],
    )
    def test_local_dimension_only_competes_with_a_joinable_target(
        self, target_key: EntityType, home_validity: bool, target_validity: bool, expected: str
    ) -> None:
        def dimensions(validity: bool) -> list:
            fields = [_dimension("region")]
            if validity:
                for name, start in (("valid_from", True), ("valid_to", False)):
                    field = _dimension(name, DimensionType.TIME, granularity=TimeGranularity.DAY)
                    field.type_params.validity_params = PydanticDimensionValidityParams(is_start=start, is_end=not start)
                    fields.append(field)
            return fields

        home = semantic_model_with_guaranteed_meta(
            name="customers", entities=[_entity("customer_id")], dimensions=dimensions(home_validity)
        )
        other = semantic_model_with_guaranteed_meta(
            name="segments", entities=[_entity("customer_id", target_key)], dimensions=dimensions(target_validity)
        )
        models = {m.name: m for m in (home, other)}

        assert _render_filter_template("{{ Dimension('customer_id__region') }}", home, models) == expected

    def test_home_dimension_stays_unresolved_with_two_other_key_holders(self) -> None:
        models = self._with_segments("region")
        models["snapshot"] = models["customers"].copy(update={"name": "snapshot"})
        metric = _metric_with_agg(
            "filtered_customers",
            AggregationType.COUNT,
            "customer_id",
            "customers",
            filter_sql="{{ Dimension('customer_id__region') }} = 'EMEA'",
        )
        manifest = _manifest(semantic_models=list(models.values()), metrics=[metric])
        result = MSIToOssieConverter().convert(manifest).output

        assert "customer_id__region = 'EMEA'" in _expression_text(_ossie_metrics(result)[0].expression)

    @pytest.mark.parametrize(
        ("reference", "expected"),
        [
            ("TimeDimension('customer_id__ordered_at')", "customer_id__ordered_at"),
            ("TimeDimension('customer_id__ordered_at', 'day')", "customer_id__ordered_at__day"),
        ],
    )
    def test_ambiguous_home_time_dimension_keeps_metric_time_and_other_paths(self, reference: str, expected: str) -> None:
        home = semantic_model_with_guaranteed_meta(
            name="buyers",
            entities=[_entity("customer_id"), _entity("buyer_id", EntityType.UNIQUE)],
            dimensions=[_dimension("ordered_at", DimensionType.TIME, granularity=TimeGranularity.DAY)],
        )
        other = home.copy(update={"name": "customers", "entities": [_entity("customer_id")]})
        rendered = _render_filter_template(
            f"{{{{ {reference} }}}} = {{{{ TimeDimension('metric_time', 'day') }}}} "
            "AND {{ TimeDimension('buyer_id__ordered_at', 'day') }} IS NOT NULL",
            home,
            {m.name: m for m in (home, other)},
            agg_time_dimension="ordered_at",
        )
        assert rendered == f"{expected} = buyers.ordered_at AND buyers.ordered_at IS NOT NULL"

    @pytest.mark.parametrize("name", ["region", "Region"])
    def test_reference_stays_unresolved_when_two_models_keyed_on_the_entity_declare_it(self, name: str) -> None:
        # MetricFlow cannot plan customer_id__region when two of the joinable models declare it.
        models = self._with_segments(name, "segment")

        rendered = _render_filter_template(
            "{{ Dimension('customer_id__region') }} = 'x' AND {{ Dimension('customer_id__segment') }} = 'y'",
            models["orders"],
            models,
        )

        assert rendered == "customer_id__region = 'x' AND customer_segments.segment = 'y'"

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("with_key", [False, True])
    def test_primary_entity_name_alone_does_not_make_a_join_target(self, reverse: bool, with_key: bool) -> None:
        orders, customers = self._models()
        segments = customers.copy(update={"name": "segments", "entities": [], "primary_entity": "customer_id"})
        models = [orders, segments]
        if with_key:
            # Keep the shared dimensions valid under distinct primary entities.
            models.append(
                customers.copy(
                    update={
                        "entities": [_entity("customer_id", EntityType.UNIQUE)],
                        "primary_entity": "profile",
                    }
                )
            )
        if reverse:
            models.reverse()
        metric = _metric_with_agg(
            "filtered_revenue",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql=(
                "{{ Dimension('customer_id__region') }} = 'EMEA' AND "
                "{{ TimeDimension('customer_id__first_order_on', 'day') }} IS NOT NULL"
            ),
        )
        manifest = _manifest(semantic_models=models, metrics=[metric])
        errors = SemanticManifestValidator().validate_semantic_manifest(manifest).errors
        assert not errors, errors
        result = MSIToOssieConverter().convert(manifest).output

        region = "customers.region" if with_key else "customer_id__region"
        first = "customers.first_order_on" if with_key else "customer_id__first_order_on__day"
        assert _expression_text(_ossie_metrics(result)[0].expression) == (
            f"SUM(CASE WHEN {region} = 'EMEA' AND {first} IS NOT NULL THEN orders.amount END)"
        )

    @pytest.mark.parametrize("entity", ["page", "previous_page"])
    def test_reference_stays_unresolved_when_two_entities_reach_the_same_model(self, entity: str) -> None:
        # pages.is_homepage would not say which of the two joins a filter on page or previous_page went through.
        page_views = semantic_model_with_guaranteed_meta(
            name="page_views",
            entities=[
                _entity("page_view", expr="event_key"),
                _entity("page", EntityType.FOREIGN, expr="page_location"),
                _entity("previous_page", EntityType.FOREIGN, expr="previous_page_location"),
            ],
            dimensions=[_dimension("viewed_at", DimensionType.TIME, granularity=TimeGranularity.DAY)],
        )
        page_views = page_views.copy(update={"defaults": PydanticSemanticModelDefaults(agg_time_dimension="viewed_at")})
        pages = semantic_model_with_guaranteed_meta(
            name="pages",
            entities=[_entity("page", expr="location"), _entity("previous_page", EntityType.UNIQUE, expr="location")],
            dimensions=[_dimension("is_homepage")],
        )
        metric = _metric_with_agg(
            "views",
            AggregationType.SUM,
            "event_key",
            "page_views",
            filter_sql=f"{{{{ Dimension('{entity}__is_homepage') }}}} IS TRUE",
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[page_views, pages], metrics=[metric])).output

        assert f"{entity}__is_homepage IS TRUE" in _expression_text(_ossie_metrics(result)[0].expression)
        assert "pages.is_homepage" not in _expression_text(_ossie_metrics(result)[0].expression)

    @pytest.mark.parametrize("entity", ["customer", "buyer"])
    def test_reference_stays_unresolved_when_a_shared_entity_also_reaches_the_model(self, entity: str) -> None:
        # customers is reached through buyer and through customer, which customer_segments keys on too:
        # customers.region would not say which of the two joins the filter went through.
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("customer", EntityType.FOREIGN), _entity("buyer", EntityType.FOREIGN)],
            dimensions=[_dimension("channel")],
        )
        customers = semantic_model_with_guaranteed_meta(
            name="customers",
            entities=[_entity("customer"), _entity("buyer", EntityType.UNIQUE)],
            dimensions=[_dimension("region")],
        )
        segments = semantic_model_with_guaranteed_meta(
            name="customer_segments", entities=[_entity("customer")], dimensions=[_dimension("spend_band")]
        )
        models = {model.name: model for model in (orders, customers, segments)}

        rendered = _render_filter_template(
            f"{{{{ Dimension('{entity}__region') }}}} = 'x' AND {{{{ Dimension('customer__spend_band') }}}} = 'y'",
            orders,
            models,
        )

        assert rendered == f"{entity}__region = 'x' AND customer_segments.spend_band = 'y'"

    def test_reference_stays_unresolved_when_the_aggregated_value_is_a_constant(self) -> None:
        # SUM(CASE WHEN customers.region = 'EMEA' THEN 1 END) names only customers, so it would count customers.
        metric = _metric_with_agg(
            "emea_orders",
            AggregationType.SUM,
            "1",
            "orders",
            filter_sql="{{ Dimension('customer_id__region') }} = 'EMEA'",
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=self._models(), metrics=[metric])).output

        assert _expression_text(_ossie_metrics(result)[0].expression) == (
            "SUM(CASE WHEN customer_id__region = 'EMEA' THEN 1 END)"
        )

    def test_primary_entity_without_a_key_column_travels_as_a_dbt_extension(self) -> None:
        result = MSIToOssieConverter().convert(_manifest(semantic_models=self._models())).output
        orders = next(dataset for dataset in result.datasets if dataset.name == "orders")

        assert any(
            extension.vendor_name == "DBT" and extension.data.get("primary_entity") == "order"
            for extension in orders.nonportable_extensions or []
        )


class TestFilterCaseSemanticsLoss:
    """Moving a MetricFlow filter inside the aggregation keeps empty groups (#466)."""

    def _model(self) -> PydanticSemanticModel:
        return semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[_entity("order_id")],
            dimensions=[_dimension("region")],
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("is_big", agg=AggregationType.SUM_BOOLEAN, expr="amount > 100"),
            ],
        )

    def test_filtered_simple_metric_reports_loss(self) -> None:
        sm = self._model()
        filtered = _metric_with_agg(
            "emea_rev",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql="{{ Dimension('order_id__region') }} = 'EMEA'",
        )
        filtered_bool = _metric_with_agg(
            "emea_big",
            AggregationType.SUM_BOOLEAN,
            "amount > 100",
            "orders",
            filter_sql="{{ Dimension('order_id__region') }} = 'EMEA'",
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[filtered, filtered_bool]))

        assert "CASE WHEN" in _expression_text(_ossie_metrics(result.output)[0].expression)
        assert "CASE WHEN" in _expression_text(_ossie_metrics(result.output)[1].expression)
        assert [i for i in result.issues if i.issue_type is ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS] == [
            ConverterIssue(issue_type=ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS, element_name="emea_rev"),
            ConverterIssue(issue_type=ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS, element_name="emea_big"),
        ]

    def test_unfiltered_simple_metric_does_not_report_loss(self) -> None:
        sm = self._model()
        unfiltered = _metric_with_agg("total_rev", AggregationType.SUM, "amount", "orders")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[unfiltered]))

        assert result.issues == []

    def test_ratio_with_filtered_legs_reports_once(self) -> None:
        sm = self._model()
        num = _metric_with_agg(
            "emea_rev",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql="{{ Dimension('order_id__region') }} = 'EMEA'",
        )
        den = _metric_with_agg(
            "apac_rev",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql="{{ Dimension('order_id__region') }} = 'APAC'",
        )
        ratio = PydanticMetric(
            name="emea_to_apac",
            description=None,
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name="emea_rev"),
                denominator=PydanticMetricInput(name="apac_rev"),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[num, den, ratio]))

        ratio_issues = [
            i
            for i in result.issues
            if i.issue_type is ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS and i.element_name == "emea_to_apac"
        ]
        assert ratio_issues == [
            ConverterIssue(issue_type=ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS, element_name="emea_to_apac")
        ]

    @pytest.mark.parametrize("filtered_leg", ["numerator", "denominator"])
    def test_ratio_with_one_filtered_leg_reports_loss(self, filtered_leg: str) -> None:
        emea = _metric_with_agg(
            "emea_rev",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql="{{ Dimension('order_id__region') }} = 'EMEA'",
        )
        total = _metric_with_agg("total_rev", AggregationType.SUM, "amount", "orders")
        legs = {"numerator": "total_rev", "denominator": "total_rev", filtered_leg: "emea_rev"}
        ratio = PydanticMetric(
            name="ratio",
            description=None,
            type=MetricType.RATIO,
            type_params=PydanticMetricTypeParams(
                numerator=PydanticMetricInput(name=legs["numerator"]),
                denominator=PydanticMetricInput(name=legs["denominator"]),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[self._model()], metrics=[emea, total, ratio]))

        assert [i.element_name for i in result.issues] == ["emea_rev", "ratio"]

    @pytest.mark.parametrize(
        ("agg", "values", "matching", "only_null", "empty_group"),
        [
            (AggregationType.SUM, (5, 3), 8, None, None),
            (AggregationType.COUNT, (5, 3), 2, 0, None),
            (AggregationType.SUM_BOOLEAN, (True, False), 1, 0, None),
            (AggregationType.AVERAGE, (5, 3), 4, None, None),
            (AggregationType.MIN, (5, 3), 3, None, None),
            (AggregationType.MAX, (5, 3), 5, None, None),
            (AggregationType.COUNT_DISTINCT, (5, 3), 2, 0, 0),
        ],
    )
    def test_group_with_no_matching_rows_is_kept_with_the_documented_value(
        self,
        agg: AggregationType,
        values: tuple[int, int],
        matching: int,
        only_null: int | None,
        empty_group: int | None,
    ) -> None:
        metric = _metric_with_agg("m", agg, "amount", "orders", filter_sql="{{ Dimension('order_id__region') }} = 'EMEA'")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[self._model()], metrics=[metric]))
        sql = _expression_text(_ossie_metrics(result.output)[0].expression)

        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE orders (day TEXT, region TEXT, revenue INTEGER)")
            db.executemany(
                "INSERT INTO orders VALUES (?, ?, ?)",
                [
                    ("mon", "EMEA", values[0]),
                    ("mon", "EMEA", values[1]),
                    ("tue", "EMEA", None),
                    ("wed", "APAC", values[0]),
                ],
            )
            rows = dict(db.execute(f"SELECT day, {sql} FROM orders GROUP BY day").fetchall())
        assert rows == {"mon": matching, "tue": only_null, "wed": empty_group}

    def test_derived_reports_only_when_substituting_filtered_input(self) -> None:
        sm = self._model()
        filtered = _metric_with_agg(
            "emea_rev",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql="{{ Dimension('order_id__region') }} = 'EMEA'",
        )
        unfiltered = _metric_with_agg("total_rev", AggregationType.SUM, "amount", "orders")
        uses_filtered = PydanticMetric(
            name="double_emea",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="emea_rev * 2",
                metrics=[PydanticMetricInput(name="emea_rev")],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        unused_filtered = PydanticMetric(
            name="double_total",
            description=None,
            type=MetricType.DERIVED,
            type_params=PydanticMetricTypeParams(
                expr="total_rev * 2",
                metrics=[
                    PydanticMetricInput(name="total_rev"),
                    PydanticMetricInput(name="emea_rev"),
                ],
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(
            _manifest(semantic_models=[sm], metrics=[filtered, unfiltered, uses_filtered, unused_filtered])
        )

        flagged = {
            i.element_name for i in result.issues if i.issue_type is ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS
        }
        assert flagged == {"emea_rev", "double_emea"}

    def test_cumulative_with_filter_reports_both_issues(self) -> None:
        sm = self._model()
        base = _metric_with_agg(
            "emea_rev",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql="{{ Dimension('order_id__region') }} = 'EMEA'",
        )
        cumulative = PydanticMetric(
            name="cum_emea_rev",
            description=None,
            type=MetricType.CUMULATIVE,
            type_params=PydanticMetricTypeParams(
                measure=PydanticMetricInputMeasure(name="revenue"),
                cumulative_type_params=PydanticCumulativeTypeParams(
                    metric=PydanticMetricInput(name="emea_rev"),
                    window=PydanticMetricTimeWindow(count=7, granularity="day"),
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[base, cumulative]))

        cum_types = {i.issue_type for i in result.issues if i.element_name == "cum_emea_rev"}
        assert cum_types == {
            ConverterIssueType.CUMULATIVE_SEMANTICS_LOSS,
            ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS,
        }

    def test_dropped_private_filtered_metric_does_not_report_filter_case_loss(self) -> None:
        sm = self._model()
        priv = _metric_with_agg(
            "secret_rev",
            AggregationType.SUM,
            "amount",
            "orders",
            filter_sql="{{ Dimension('order_id__region') }} = 'EMEA'",
            is_private=True,
        )
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[priv]))

        assert result.issues == [
            ConverterIssue(issue_type=ConverterIssueType.PRIVATE_METRIC_DROPPED, element_name="secret_rev")
        ]
