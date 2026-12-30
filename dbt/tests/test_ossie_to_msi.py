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

"""Tests for OssieToMSIConverter."""

from typing import Optional

import pytest
import sqlglot
from pydantic import ValidationError
from syrupy.assertion import SnapshotAssertion

from ossie import (
    OssieCardinality,
    OssieNonportableExtension,
    OssieDataType,
    OssieDialect,
    OssieDialectExpression,
    OssieDimension,
    OssieExpression,
    OssieField,
    OssieMetric,
    OssieSemanticModel,
    OssieVendor,
)
from ossie_dbt.converter_issues import ConverterIssue, ConverterIssueType
from ossie_dbt.msi_to_ossie import MSIToOssieConverter
from ossie_dbt.ossie_to_msi import OssieToMSIConverter
from metricflow_semantic_interfaces.implementations.element_config import PydanticSemanticLayerElementConfig
from metricflow_semantic_interfaces.implementations.elements.dimension import PydanticDimension
from metricflow_semantic_interfaces.implementations.elements.measure import (
    PydanticMeasureAggregationParameters,
)
from metricflow_semantic_interfaces.implementations.metric import (
    PydanticMetric,
    PydanticMetricAggregationParams,
    PydanticMetricInput,
    PydanticMetricTypeParams,
)
from metricflow_semantic_interfaces.test_utils import default_meta, semantic_model_with_guaranteed_meta
from metricflow_semantic_interfaces.type_enums import (
    AggregationType,
    DataType,
    DimensionType,
    MetricType,
    TimeGranularity,
)
from metricflow_semantic_interfaces.validations.semantic_manifest_validator import SemanticManifestValidator
from tests.helpers import (
    _dimension,
    _manifest,
    _measure,
    _ossie_dataset,
    _ossie_doc,
    _ossie_field,
    _ossie_metric,
    _ossie_relationship,
    _simple_metric,
)


@pytest.mark.parametrize(
    "cardinality", [None, OssieCardinality.MANY_TO_ONE, OssieCardinality.ONE_TO_MANY, OssieCardinality.ONE_TO_ONE]
)
def test_warn_when_relationship_endpoints_export_as_different_entities(cardinality: OssieCardinality | None) -> None:
    buyer = _ossie_relationship("buyer", "orders", "customers", ["buyer_id"], ["id"])
    if cardinality is OssieCardinality.ONE_TO_MANY:
        buyer = _ossie_relationship("buyer", "customers", "orders", ["id"], ["buyer_id"])
    buyer = buyer.model_copy(update={"cardinality": cardinality})
    doc = _ossie_doc(
        datasets=[
            _ossie_dataset(
                "orders",
                fields=[_ossie_field("buyer_id")],
                primary_key=["buyer_id"] if cardinality is OssieCardinality.ONE_TO_ONE else None,
            ),
            _ossie_dataset("customers", fields=[_ossie_field("id")], primary_key=["id"]),
        ],
        relationships=[buyer],
    )

    result = OssieToMSIConverter().convert(doc)

    assert [issue.issue_type.value for issue in result.issues] == ["RELATIONSHIP_ENTITY_MISMATCH"]
    assert result.issues[0].element_name == "buyer"
    assert [[e.name for e in sm.entities] for sm in result.output.semantic_models] == [["buyer_id"], ["id"]]


@pytest.mark.parametrize("target", ["customer_id", "CUSTOMER_ID"])
def test_relationship_warning_ignores_case_and_physical_names(target: str) -> None:
    doc = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("customer_id", expression="buyer_id")]),
            _ossie_dataset("customers", fields=[_ossie_field(target, expression="id")], primary_key=[target]),
        ],
        relationships=[_ossie_relationship("buyer", "orders", "customers", ["CUSTOMER_ID"], ["customer_id"])],
    )

    result = OssieToMSIConverter().convert(doc)
    returned = MSIToOssieConverter().convert(result.output).output

    assert result.issues == []
    assert returned.relationships and len(returned.relationships) == 1


@pytest.mark.parametrize("key", [None, "primary", "unique"])
@pytest.mark.parametrize("cardinality", [None, "ManyToOne", "OneToMany", "OneToOne"])
def test_warn_only_if_the_round_trip_changes_cardinality(key: str | None, cardinality: str | None) -> None:
    profile = _ossie_dataset(
        "profile",
        fields=[_ossie_field("CUSTOMER_ID", expression="id")],
        primary_key=["CUSTOMER_ID"] if key == "primary" else None,
        unique_keys=[["CUSTOMER_ID"]] if key == "unique" else None,
    )
    account = _ossie_dataset("account", fields=[_ossie_field("customer_id")], primary_key=["customer_id"])
    # A reversed OneToMany represents the same join as profile -> account, ManyToOne.
    left, right = ("account", "profile") if cardinality == "OneToMany" else ("profile", "account")
    link = _ossie_relationship("owner", left, right, ["customer_id"], ["customer_id"])
    if cardinality:
        link = link.model_copy(update={"cardinality": OssieCardinality(cardinality)})
    doc = _ossie_doc(datasets=[profile, account], relationships=[link])

    result = OssieToMSIConverter().convert(doc)
    returned = MSIToOssieConverter().convert(result.output).output

    assert returned.relationships and len(returned.relationships) == 1
    relationship = returned.relationships[0]
    if key:
        assert relationship.cardinality is OssieCardinality.ONE_TO_ONE
    else:
        assert (relationship.from_dataset, relationship.to) == ("profile", "account")
        assert relationship.cardinality in (None, OssieCardinality.MANY_TO_ONE)
    if (cardinality == "OneToOne") != bool(key):
        assert [(issue.issue_type.value, issue.element_name) for issue in result.issues] == [
            ("RELATIONSHIP_CARDINALITY_CHANGED", "owner")
        ]
    else:
        assert result.issues == []


def test_warn_on_the_join_that_adds_a_second_path_to_country() -> None:
    doc = _ossie_doc(
        datasets=[
            _ossie_dataset(
                name, fields=[_ossie_field("customer_id"), _ossie_field("country_id")], primary_key=["customer_id"]
            )
            for name in ("profile", "account")
        ] + [_ossie_dataset("country", fields=[_ossie_field("country_id")], primary_key=["country_id"])],
        relationships=[
            _ossie_relationship("owner", "profile", "account", ["customer_id"], ["customer_id"]),
            _ossie_relationship("home", "profile", "country", ["country_id"], ["country_id"]),
            _ossie_relationship("billing", "account", "country", ["country_id"], ["country_id"]),
        ],
    )

    result = OssieToMSIConverter().convert(doc)
    returned = MSIToOssieConverter().convert(result.output).output

    assert result.issues == [ConverterIssue(ConverterIssueType.RELATIONSHIP_CARDINALITY_CHANGED, "owner")]
    assert {(r.from_dataset, r.to, r.cardinality) for r in returned.relationships or []} == {
        ("account", "profile", OssieCardinality.ONE_TO_ONE),
        ("account", "country", None),
        ("profile", "country", None),
    }


def test_warn_once_for_each_mismatched_relationship() -> None:
    doc = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("buyer_id"), _ossie_field("seller_id")]),
            _ossie_dataset("customers", fields=[_ossie_field("id")], primary_key=["id"]),
            _ossie_dataset("vendors", fields=[_ossie_field("vendor_id")], primary_key=["vendor_id"]),
        ],
        relationships=[
            _ossie_relationship("buyer", "orders", "customers", ["buyer_id"], ["id"]),
            _ossie_relationship("seller", "orders", "vendors", ["seller_id"], ["vendor_id"]),
        ],
    )

    result = OssieToMSIConverter().convert(doc)

    assert [(issue.issue_type.value, issue.element_name) for issue in result.issues] == [
        ("RELATIONSHIP_ENTITY_MISMATCH", "buyer"),
        ("RELATIONSHIP_ENTITY_MISMATCH", "seller"),
    ]


def _datediff_doc(sql, *, day=False):
    fields = [_ossie_field(name, is_time=True, datatype=OssieDataType.DATE) for name in ("a", "b")]
    if day:
        fields.append(_ossie_field("day", is_time=True, datatype=OssieDataType.DATE))
    return _ossie_doc(
        datasets=[_ossie_dataset("orders", fields=fields)],
        metrics=[OssieMetric(name="duration", expression=OssieExpression(sql=f"SUM({sql})"))],
    )


@pytest.mark.parametrize("day", [False, True])
def test_postgres_datediff_round_trip_keeps_end_date(day):
    doc = _datediff_doc("DATEDIFF(DAY, orders.a, orders.b)", day=day)
    export = OssieToMSIConverter(dialect=OssieDialect.POSTGRES)
    first = export.convert(doc)
    restored = MSIToOssieConverter(dialect=OssieDialect.POSTGRES).convert(first.output).output
    second = export.convert(restored)
    for result in (first, second):
        assert [m.name for m in result.output.metrics] == ["duration"]
        assert result.output.metrics[0].type_params.expr == "(CAST(b AS DATE) - CAST(a AS DATE))"
    assert {f.name for f in restored.datasets[0].fields} == {f.name for f in doc.datasets[0].fields}


@pytest.mark.parametrize("unit", ["year", "quarter", "month", "week", "day", "hour", "minute", "second"])
def test_postgres_datediff_counts_boundaries(unit):
    doc = _datediff_doc(f"DATEDIFF({unit}, orders.a, orders.b)")
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    sql = result.output.metrics[0].type_params.expr
    assert {c.name for c in sqlglot.parse_one(sql, read="postgres").find_all(sqlglot.exp.Column)} == {"a", "b"}
    assert "DATEDIFF" not in sql.upper()
    if unit in ("year", "quarter", "month"):
        assert sql.count(f"EXTRACT({unit.upper()} FROM") == 2
    elif unit == "day":
        assert sql == "(CAST(b AS DATE) - CAST(a AS DATE))"
    else:
        assert sql.count(f"DATE_TRUNC('{unit.upper()}',") == 2


def test_postgres_datediff_preserves_field_mapping_and_real_day_column():
    doc = _datediff_doc("DATEDIFF(day, orders.a, orders.b) + orders.day")
    fields = [_ossie_field("a", "started"), _ossie_field("b", "ended"), _ossie_field("day")]
    doc = doc.model_copy(update={"datasets": [_ossie_dataset("orders", fields=fields)]})
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    assert result.output.metrics[0].type_params.expr == "(CAST(ended AS DATE) - CAST(started AS DATE)) + day"


def test_postgres_datediff_only_rewrites_portable_calls():
    sql = "DATEDIFF(day, a, b)"
    assert _export_round({"sql": sql}, OssieDialect.SNOWFLAKE) == sql
    assert _export_round({"sql": sql, "nonportable_dialects": [
        {"dialect": "POSTGRES", "expression": "b - a"},
    ]}) == "b - a"
    for other in ["'DATEDIFF(day, a, b)'", "custom.datediff(day, a, b)", '"datediff"(day, a, b)']:
        assert _export_round({"sql": other}) == other


def test_postgres_dateadd_with_untyped_input_and_datediff():
    assert _export_round({"sql": "DATEADD(day, 2, a)"}) == "((2) * INTERVAL '1 DAY' + (a))"
    sql = "DATEADD(day, 1, d) + DATEDIFF(day, d, d)"
    assert _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES) == (
        "CAST(((1) * INTERVAL '1 DAY' + (d)) AS DATE) + (CAST(d AS DATE) - CAST(d AS DATE))"
    )


def test_postgres_datediff_dimension_and_multiple_calls():
    sql = "DATEDIFF(day, a, COALESCE(b, a)) + DATEDIFF(day, b, c)"
    assert _export_round({"sql": sql}) == (
        "(CAST(COALESCE(b, a) AS DATE) - CAST(a AS DATE)) + (CAST(c AS DATE) - CAST(b AS DATE))"
    )


@pytest.mark.parametrize("unit", ["year", "week", "hour", "minute"])
def test_postgres_datediff_keeps_postgres_syntax_in_expanded_fields(unit):
    doc = _datediff_doc("orders.duration")
    duration = OssieField(name="duration", expression=OssieExpression(sql=f"DATEDIFF({unit}, a, b)"))
    fields = [*doc.datasets[0].fields, duration]
    doc = doc.model_copy(update={"datasets": [_ossie_dataset("orders", fields=fields)]})
    sql = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc).output.metrics[0].type_params.expr
    assert "EXTRACT(" in sql
    assert "DATE_PART(" not in sql


def test_postgres_datediff_nested_in_dateadd():
    sql = "DATEDIFF(day, a, DATEADD(day, DATEDIFF(month, a, b), b))"
    result = _export_round({"sql": sql})
    assert result.count("EXTRACT(MONTH FROM") == 2
    assert "DATEDIFF" not in result.upper()


def test_postgres_datediff_ambiguous_vendor_metric_is_diagnosed():
    # Older manifests can round-trip as a PostgreSQL override. Its first argument
    # might be a physical column. The PostgreSQL parser loses the third operand.
    doc = _datediff_doc("orders.a", day=True)
    metric = _ossie_metric("duration", "SUM(DATEDIFF(day, orders.a, orders.b))", dialect=OssieDialect.POSTGRES)
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc.model_copy(update={"metrics": [metric]}))
    assert not result.output.metrics
    assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "duration")]


def test_postgres_datediff_ambiguous_vendor_field_cannot_change_a_metric():
    doc = _datediff_doc("orders.duration")
    field = OssieField(name="duration", expression=_multi_dialect_expr(("POSTGRES", "DATEDIFF(day, a, b)")))
    dataset = _ossie_dataset("orders", fields=[*doc.datasets[0].fields, field])
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc.model_copy(update={"datasets": [dataset]}))
    assert not result.output.metrics
    assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "duration")]


def _round_document(expression):
    return OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "finance",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "x", "datatype": "Float", "dimension": {}, "expression": {"sql": "x"}},
            {"name": "rounded", "datatype": "Float", "dimension": {}, "expression": expression},
        ]}],
    })


def _export_round(expression, dialect=OssieDialect.POSTGRES):
    doc = _round_document(expression)
    result = OssieToMSIConverter(dialect=dialect).convert(doc).output
    return result.semantic_models[0].dimensions[1].expr


@pytest.mark.parametrize(("sql", "expected"), [
    ("ROUND(x, 1)", "ROUND(CAST(x AS NUMERIC), 1)"),
    ("round(COALESCE(x, 0), -1)", "round(CAST(COALESCE(x, 0) AS NUMERIC), -1)"),
    ("ROUND(ROUND(x, 2), 1)", "ROUND(CAST(ROUND(CAST(x AS NUMERIC), 2) AS NUMERIC), 1)"),
    ("ROUND(x, 1) + ROUND(y, 2)", "ROUND(CAST(x AS NUMERIC), 1) + ROUND(CAST(y AS NUMERIC), 2)"),
    ("ROUND(/* , */ x, 0)", "ROUND(/* , */ CAST(x AS NUMERIC), 0)"),
    ("ROUND(x, digits)", "ROUND(CAST(x AS NUMERIC), CAST(digits AS INTEGER))"),
    ("ROUND(x, CAST(1 AS BIGINT))", "ROUND(CAST(x AS NUMERIC), CAST(CAST(1 AS BIGINT) AS INTEGER))"),
    ("ROUND(x, NULL)", "ROUND(CAST(x AS NUMERIC), CAST(NULL AS INTEGER))"),
    (
        "ROUND(x, /* scale */ COALESCE(digits, -1))",
        "ROUND(CAST(x AS NUMERIC), /* scale */ CAST(COALESCE(digits, -1) AS INTEGER))",
    ),
    ("ROUND(x, +2)", "ROUND(CAST(x AS NUMERIC), +2)"),
    ("ROUND(x, 2147483648)", "ROUND(CAST(x AS NUMERIC), CAST(2147483648 AS INTEGER))"),
    ("custom.round(x, digits)", "custom.round(x, digits)"),
    ("ROUND(x)", "ROUND(x)"),
    ("'ROUND(x, 1)'", "'ROUND(x, 1)'"),
    ('"round"(x, 1)', '"round"(x, 1)'),
    ("custom.round(x, 1)", "custom.round(x, 1)"),
])
def test_postgres_two_argument_round(sql, expected):
    assert _export_round({"sql": sql}) == expected


@pytest.mark.parametrize("sql", ["ROUND(x, 1)", "ROUND(x, digits)"])
def test_postgres_round_respects_dialect_selection(sql):
    assert _export_round({"sql": sql}, OssieDialect.SNOWFLAKE) == sql
    assert _export_round({"sql": sql, "nonportable_dialects": [
        {"dialect": "POSTGRES", "expression": "ROUND(y, digits)"},
    ]}) == "ROUND(y, digits)"
    assert _export_round({"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}) == sql


@pytest.mark.parametrize("operand", ["ROUND(events.x, 1)", "events.rounded"])
def test_postgres_round_preserves_fractional_scale_in_metrics(operand):
    doc = _round_document({"sql": "ROUND(x, 1)"})
    metric = OssieMetric(name="total", expression=OssieExpression(sql=f"SUM({operand})"))
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc.model_copy(update={"metrics": [metric]}))
    expected = "ROUND(CAST(x AS DECIMAL), 1)"
    assert result.output.metrics[0].type_params.expr == (f"({expected})" if operand == "events.rounded" else expected)


def test_postgres_round_expands_a_bigint_scale_in_metrics():
    doc = _round_document({"sql": "ROUND(x, digits)"})
    metric = OssieMetric(name="total", expression=OssieExpression(sql="SUM(events.rounded)"))
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc.model_copy(update={"metrics": [metric]}))
    assert result.output.metrics[0].type_params.expr == "(ROUND(CAST(x AS DECIMAL), CAST(digits AS INT)))"


@pytest.mark.parametrize("function", ["GREATEST", "LEAST"])
def test_postgres_rounded_comparison_expands_like_an_inline_metric(function):
    doc = _round_document({"sql": f"ROUND({function}(x, 0), 1)"})
    metrics = [
        OssieMetric(name="via_field", expression=OssieExpression(sql="SUM(events.rounded)")),
        OssieMetric(name="direct", expression=OssieExpression(sql=f"SUM(ROUND({function}(events.x, 0), 1))")),
    ]
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc.model_copy(update={"metrics": metrics}))
    expanded, direct = result.output.metrics
    assert f"{function}(x, 0)" in direct.type_params.expr
    assert expanded.type_params.expr == f"({direct.type_params.expr})"


class TestOssieToMSIBasicConversion:
    def test_empty_document_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            _ossie_doc(datasets=[])

    def test_single_dataset_becomes_semantic_model(self) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", source="analytics.orders_table")])
        result = OssieToMSIConverter().convert(doc).output

        assert len(result.semantic_models) == 1
        sm = result.semantic_models[0]
        assert sm.name == "orders"
        assert sm.node_relation.schema_name == "analytics"
        assert sm.node_relation.alias == "orders_table"
        assert sm.node_relation.database is None

    def test_description_carried_over(self) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", description="Order data")])
        result = OssieToMSIConverter().convert(doc).output

        assert result.semantic_models[0].description == "Order data"

    def test_source_two_parts(self) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("t", source="myschema.mytable")])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.node_relation.schema_name == "myschema"
        assert sm.node_relation.alias == "mytable"
        assert sm.node_relation.database is None

    def test_source_three_parts(self) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("t", source="mydb.myschema.mytable")])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.node_relation.database == "mydb"
        assert sm.node_relation.schema_name == "myschema"
        assert sm.node_relation.alias == "mytable"

    def test_source_bare_name(self) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("t", source="mytable")])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.node_relation.alias == "mytable"
        assert sm.node_relation.schema_name == ""

    def test_multiple_datasets_become_multiple_models(self) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("orders"), _ossie_dataset("users")])
        result = OssieToMSIConverter().convert(doc).output

        names = [sm.name for sm in result.semantic_models]
        assert names == ["orders", "users"]


class TestOssieToMSIFieldClassification:
    def test_primary_key_field_becomes_primary_entity(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("order_id")],
                    primary_key=["order_id"],
                )
            ]
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert len(sm.entities) == 1
        assert sm.entities[0].name == "order_id"
        assert sm.entities[0].type.value == "primary"

    @pytest.mark.parametrize("is_time", [False, True])
    def test_missing_primary_entity_names_each_affected_dataset_once(self, is_time: bool) -> None:
        key = OssieField(name="id", expression=_multi_dialect_expr(("OSSIE_SQL_2026", "id")))
        datasets = [
            _ossie_dataset(
                name,
                fields=[key, _ossie_field("code"), _ossie_field("detail", is_time=is_time)],
                primary_key=["ID"],
                unique_keys=[["code"]],
            )
            for name in ("customers", "stores")
        ]

        result = OssieToMSIConverter().convert(_ossie_doc(datasets=datasets))

        # A UNIQUE entity cannot serve as the primary entity for a remaining dimension.
        assert [i.element_name for i in result.issues if i.issue_type == ConverterIssueType.MISSING_PRIMARY_ENTITY] == [
            "customers", "stores"
        ]
        for model in result.output.semantic_models:
            assert [(e.name, e.type.value) for e in model.entities] == [("code", "unique")]
            assert [d.name for d in model.dimensions] == ["detail"]
            assert model.primary_entity is None

    @pytest.mark.parametrize("case", ["no_dimensions", "stored_primary", "no_declared_key", "usable_key"])
    def test_missing_primary_entity_warning_is_limited_to_lost_keys_with_dimensions(self, case: str) -> None:
        key = OssieField(name="id", expression=_multi_dialect_expr(("OSSIE_SQL_2026", "id")))
        fields = [key, _ossie_field("code")]
        if case != "no_dimensions":
            fields.append(_ossie_field("region"))
        if case == "usable_key":
            fields[0] = _ossie_field("id")
        extensions = []
        if case == "stored_primary":
            extensions.append(OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": "customer_row"}))
        dataset = _ossie_dataset(
            "customers", fields=fields, primary_key=None if case == "no_declared_key" else ["id"],
            unique_keys=[["code"]], nonportable_extensions=extensions,
        )

        result = OssieToMSIConverter().convert(_ossie_doc(datasets=[dataset]))

        expected = [] if case == "usable_key" else [ConverterIssue(ConverterIssueType.UNSUPPORTED_FIELD_EXPRESSION, "id")]
        assert result.issues == expected

    def test_unique_key_field_becomes_unique_entity(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "users",
                    fields=[_ossie_field("email")],
                    unique_keys=[["email"]],
                )
            ]
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert len(sm.entities) == 1
        assert sm.entities[0].name == "email"
        assert sm.entities[0].type.value == "unique"

    @pytest.mark.parametrize(
        ("primary_key", "unique_keys", "expected_error"),
        [
            (
                ["tenant_id", "order_id"],
                None,
                "Dataset 'orders' has composite primary key ['tenant_id', 'order_id']; "
                "MetricFlow entities cannot represent composite keys losslessly",
            ),
            (
                None,
                [["tenant_id", "external_id"]],
                "Dataset 'orders' has composite unique key ['tenant_id', 'external_id']; "
                "MetricFlow entities cannot represent composite keys losslessly",
            ),
        ],
    )
    def test_composite_key_is_rejected(
        self,
        primary_key: list[str] | None,
        unique_keys: list[list[str]] | None,
        expected_error: str,
    ) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("tenant_id"), _ossie_field("order_id")],
                    primary_key=primary_key,
                    unique_keys=unique_keys,
                )
            ]
        )

        with pytest.raises(ValueError) as exc_info:
            OssieToMSIConverter().convert(doc)

        assert str(exc_info.value) == expected_error

    @pytest.mark.parametrize("target_keys", [[], ["buyer_id"], ["buyer_id", "market"]])
    def test_composite_relationship_loss_is_reported_once(self, target_keys: list[str]) -> None:
        columns = ["buyer_id", "market"]
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("orders", fields=[_ossie_field(col) for col in columns]),
                _ossie_dataset(
                    "buyers",
                    fields=[_ossie_field(col) for col in columns],
                    unique_keys=[[key] for key in target_keys] or None,
                ),
            ],
            relationships=[_ossie_relationship("buyer", "orders", "buyers", columns, columns)],
        )

        result = OssieToMSIConverter().convert(doc)
        returned = MSIToOssieConverter().convert(result.output).output
        assert sorted(rel.from_columns for rel in returned.relationships or []) == [[key] for key in target_keys]
        assert not any(issue.issue_type == ConverterIssueType.IMPLICIT_ENTITY_RELATIONSHIP for issue in result.issues)
        assert [issue for issue in result.issues if issue.element_name == "buyer"] == [
            ConverterIssue(ConverterIssueType.COMPOSITE_RELATIONSHIP_LOSS, "buyer")
        ]

    def test_relationship_from_column_becomes_foreign_entity(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("orders", fields=[_ossie_field("user_id")]),
                _ossie_dataset("users", primary_key=["user_id"]),
            ],
            relationships=[_ossie_relationship("r", "orders", "users", ["user_id"], ["user_id"])],
        )
        result = OssieToMSIConverter().convert(doc)
        assert not any(issue.issue_type == ConverterIssueType.COMPOSITE_RELATIONSHIP_LOSS for issue in result.issues)
        orders_sm = result.output.semantic_models[0]

        assert len(orders_sm.entities) == 1
        assert orders_sm.entities[0].name == "user_id"
        assert orders_sm.entities[0].type.value == "foreign"

    @pytest.mark.parametrize("target", ["buyer_id", "id"])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_missing_relationship_entity_warns_without_inferring_a_key(self, target: str, reverse: bool) -> None:
        if reverse:
            rel = _ossie_relationship("buyer", "customers", "orders", [target], ["buyer_id"])
            rel = rel.model_copy(update={"cardinality": OssieCardinality.ONE_TO_MANY})
        else:
            rel = _ossie_relationship("buyer", "orders", "customers", ["buyer_id"], [target])
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("orders", fields=[_ossie_field("buyer_id")]),
                _ossie_dataset("customers", fields=[_ossie_field(target)]),
            ],
            relationships=[rel],
        )

        result = OssieToMSIConverter().convert(doc)

        orders, customers = result.output.semantic_models
        assert [(e.name, e.type.value) for e in orders.entities] == [("buyer_id", "foreign")]
        assert customers.entities == []
        assert [dimension.name for dimension in customers.dimensions] == [target]
        assert not MSIToOssieConverter().convert(result.output).output.relationships
        assert result.issues == [ConverterIssue(ConverterIssueType.MISSING_RELATIONSHIP_ENTITY, "buyer")]

    @pytest.mark.parametrize(
        "cardinality", [None, OssieCardinality.MANY_TO_ONE, OssieCardinality.ONE_TO_MANY]
    )
    def test_relationship_cardinality_selects_foreign_side(
        self, cardinality: OssieCardinality | None
    ) -> None:
        relationship = _ossie_relationship("customer_orders", "orders", "customers", ["customer"], ["customer"])
        if cardinality is OssieCardinality.ONE_TO_MANY:
            relationship = relationship.model_copy(update={"from_dataset": "customers", "to": "orders"})
        relationship = relationship.model_copy(update={"cardinality": cardinality})
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("orders", fields=[_ossie_field("customer", expression="buyer_id")]),
                _ossie_dataset(
                    "customers", fields=[_ossie_field("customer", expression="customer_id")], primary_key=["customer"]
                ),
            ],
            relationships=[relationship],
        )

        manifest = OssieToMSIConverter().convert(doc).output
        entities = {
            model.name: [(entity.name, entity.type.value, entity.expr) for entity in model.entities]
            for model in manifest.semantic_models
        }
        assert entities == {
            "orders": [("customer", "foreign", "buyer_id")],
            "customers": [("customer", "primary", "customer_id")],
        }

        returned = MSIToOssieConverter().convert(manifest).output
        assert returned.relationships is not None
        assert len(returned.relationships) == 1
        relation = returned.relationships[0]
        assert (relation.from_dataset, relation.to) == ("orders", "customers")
        assert relation.from_columns == relation.to_columns == ["customer"]
        assert relation.cardinality in (None, OssieCardinality.MANY_TO_ONE)

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("unique", [False, True])
    def test_declared_link_between_shared_foreign_entities(self, reverse: bool, unique: bool) -> None:
        links = [
            _ossie_relationship("order_person", "orders", "people", ["buyer_id"], ["buyer_id"]),
            _ossie_relationship("buyer_person", "buyers", "people", ["buyer_id"], ["buyer_id"]),
        ]
        if reverse:
            direct = _ossie_relationship("buyer", "buyers", "orders", ["BUYER_ID"], ["buyer_id"])
            direct = direct.model_copy(update={"cardinality": OssieCardinality.ONE_TO_MANY})
        else:
            direct = _ossie_relationship("buyer", "orders", "buyers", ["buyer_id"], ["buyer_id"])
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("orders", fields=[_ossie_field("buyer_id")]),
                _ossie_dataset(
                    "buyers", fields=[_ossie_field("buyer_id")], unique_keys=[["buyer_id"]] if unique else None
                ),
                _ossie_dataset("people", fields=[_ossie_field("buyer_id")], primary_key=["buyer_id"]),
            ],
            relationships=[*links, direct],
        )

        converter = OssieToMSIConverter()
        result = converter.convert(doc)
        returned = MSIToOssieConverter().convert(result.output).output
        pairs = {(r.from_dataset, r.to) for r in returned.relationships or []}
        expected = {("orders", "people"), ("buyers", "people")}
        if unique:
            assert pairs == expected | {("orders", "buyers")}
            # The direct join survives, but the unique buyer key makes buyer_person one-to-one.
            assert result.issues == [
                ConverterIssue(ConverterIssueType.RELATIONSHIP_CARDINALITY_CHANGED, "buyer_person")
            ]
        else:
            assert pairs == expected
            control = converter.convert(doc.model_copy(update={"relationships": links}))
            assert control.issues == []
            assert control.output == result.output
            assert result.issues == [ConverterIssue(ConverterIssueType.FOREIGN_ENTITY_RELATIONSHIP_LOSS, "buyer")]

    @pytest.mark.parametrize(
        "field_name, is_time, expected_type",
        [
            ("created_at", True, DimensionType.TIME),
            ("status", False, DimensionType.CATEGORICAL),
            ("region", None, DimensionType.CATEGORICAL),
        ],
    )
    def test_field_becomes_dimension_by_is_time(
        self, field_name: str, is_time: bool | None, expected_type: DimensionType
    ) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[_ossie_field(field_name, is_time=is_time)])])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert len(sm.dimensions) == 1
        assert sm.dimensions[0].name == field_name
        assert sm.dimensions[0].type == expected_type

    @pytest.mark.parametrize(
        ("dimension", "datatype", "expected_type"),
        [
            (OssieDimension(), OssieDataType.DATE, DimensionType.TIME),
            (OssieDimension(is_time=False), OssieDataType.DATE_TIME_TZ, DimensionType.CATEGORICAL),
            (None, OssieDataType.DATE, DimensionType.CATEGORICAL),
        ],
    )
    def test_field_becomes_dimension_by_effective_time_role(
        self,
        dimension: OssieDimension | None,
        datatype: OssieDataType,
        expected_type: DimensionType,
    ) -> None:
        field = _ossie_field("occurred_at").model_copy(
            update={"dimension": dimension, "datatype": datatype}
        )
        doc = _ossie_doc(datasets=[_ossie_dataset("events", fields=[field])])

        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.dimensions[0].type == expected_type

    def test_field_referenced_in_metric_stays_as_dimension(self) -> None:
        """Fields referenced in metric expressions are no longer promoted to measures."""
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("revenue", "SUM(amount)")],
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert len(sm.measures) == 0
        assert len(sm.dimensions) == 1
        assert sm.dimensions[0].name == "amount"

    def test_expr_different_from_name_is_preserved(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("order_id", expression="id")],
                    primary_key=["order_id"],
                )
            ]
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.entities[0].expr == "id"

    def test_expr_same_as_name_is_stored_as_none(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("order_id")],
                    primary_key=["order_id"],
                )
            ]
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.entities[0].expr is None

    def test_description_and_label_carried_over_to_dimension(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("status", description="Order status", label="Status")],
                )
            ]
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        dim = sm.dimensions[0]
        assert dim.description == "Order status"
        assert dim.label == "Status"

    def test_display_name_preferred_over_legacy_label(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("status", display_name="Order Status", label="legacy")],
                )
            ]
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.dimensions[0].label == "Order Status"


class TestOssieToMSIMetricConversion:
    def test_sum_expression_produces_simple_metric(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("revenue", "SUM(amount)")],
        )
        result = OssieToMSIConverter().convert(doc).output

        assert len(result.metrics) == 1
        m = result.metrics[0]
        assert m.name == "revenue"
        assert m.type == MetricType.SIMPLE
        assert m.type_params.measure is None
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.agg == AggregationType.SUM
        assert m.type_params.expr == "amount"
        assert m.type_params.metric_aggregation_params.semantic_model == "orders"

    @pytest.mark.parametrize(
        ("expression", "fill"),
        [
            ("COUNT(*)", 0),
            ("COUNT(orders.*)", 0),
            ("COUNT(orders.amount)", 0),
            ("COUNT(CASE WHEN orders.amount > 0 THEN orders.amount END)", 0),
            ("COUNT(DISTINCT orders.amount)", None),
            ("SUM(orders.amount)", None),
            ("AVG(orders.amount)", None),
        ],
    )
    def test_count_on_empty_input(self, expression, fill) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("sales", expression)],
        )
        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics[0].type_params.fill_nulls_with == fill

    def test_only_standalone_counts_request_null_filling(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[
                _ossie_metric("items", "COUNT(orders.amount)"),
                _ossie_metric("share", "COUNT(orders.amount) / NULLIF(COUNT(orders.*), 0)"),
            ],
        )
        result = OssieToMSIConverter().convert(doc).output

        assert {m.name: m.type_params.fill_nulls_with for m in result.metrics} == {
            "items": 0,
            "share_numerator": None,
            "share_denominator": None,
            "share": None,
        }

    def test_count_distinct_expression(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("user_id")])],
            metrics=[_ossie_metric("unique_users", "COUNT(DISTINCT user_id)")],
        )
        result = OssieToMSIConverter().convert(doc).output

        m = result.metrics[0]
        assert m.type_params.measure is None
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.agg == AggregationType.COUNT_DISTINCT
        assert m.type_params.expr == "user_id"
        sm = result.semantic_models[0]
        assert len(sm.measures) == 0

    @pytest.mark.parametrize("expression", ["COUNT(*)", "COUNT(orders.*)", "COUNT(2)", "COUNT(TRUE)", "COUNT(0)"])
    def test_count_of_a_constant_normalizes_to_row_count_expr(self, expression: str) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("order_id")])],
            metrics=[_ossie_metric("order_count", expression)],
        )
        result = OssieToMSIConverter().convert(doc).output

        m = result.metrics[0]
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.agg == AggregationType.COUNT
        assert m.type_params.expr == "1"

    @pytest.mark.parametrize(("expression", "expr"), [("SUM(1)", "1"), ("SUM(2)", "2"), ("SUM(TRUE)", "TRUE")])
    def test_sum_of_a_constant_keeps_its_value(self, expression: str, expr: str) -> None:
        """SUM adds the constant up, so SUM(2) is twice the row count and must not become SUM(1)."""
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("order_id")])],
            metrics=[_ossie_metric("total", expression)],
        )
        result = OssieToMSIConverter().convert(doc).output

        m = result.metrics[0]
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.agg == AggregationType.SUM
        assert m.type_params.metric_aggregation_params.semantic_model == "orders"
        assert m.type_params.expr == expr

    @pytest.mark.parametrize("expression", ["SUM(1)", "SUM(2)", "SUM(0)"])
    def test_sum_of_a_constant_with_multiple_datasets_is_dropped_with_a_warning(self, expression: str) -> None:
        """A constant has no column to place it in a dataset, so with several it is refused, not guessed."""
        doc = _ossie_doc(datasets=self._customers_and_orders(), metrics=[_ossie_metric("total", expression)])
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert [i.element_name for i in result.issues] == ["total"]

    def test_unparseable_expression_is_dropped_with_an_issue(self) -> None:
        expression = "SUM(CASE WHEN status = 'paid THEN amount END)"
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("paid", expression)],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [
            ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "paid")
        ]

    def test_qualified_count_star_uses_dataset_qualifier(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("customers", fields=[_ossie_field("customer_id")]),
                _ossie_dataset("orders", fields=[_ossie_field("order_id")]),
            ],
            metrics=[_ossie_metric("order_count", "COUNT(orders.*)")],
        )
        result = OssieToMSIConverter().convert(doc).output

        m = result.metrics[0]
        assert m.type_params.expr == "1"
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.semantic_model == "orders"

    @staticmethod
    def _customers_and_orders() -> list:
        return [
            _ossie_dataset("customers", fields=[_ossie_field("customer_id")]),
            _ossie_dataset("orders", fields=[_ossie_field("order_id"), _ossie_field("amount")]),
        ]

    @pytest.mark.parametrize("expression", ["COUNT(*)", "COUNT(1)", "COUNT(2)", "COUNT(0)", "COUNT(TRUE)"])
    def test_bare_row_count_with_multiple_datasets_is_dropped_with_a_warning(self, expression: str) -> None:
        doc = _ossie_doc(datasets=self._customers_and_orders(), metrics=[_ossie_metric("order_count", expression)])
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [ConverterIssue(ConverterIssueType.ROW_COUNT_METRIC_DROPPED, "order_count")]

    def test_ratio_with_a_bare_count_star_is_dropped_as_a_whole(self) -> None:
        doc = _ossie_doc(
            datasets=self._customers_and_orders(),
            metrics=[
                _ossie_metric("revenue", "SUM(orders.amount)"),
                _ossie_metric("avg_order_value", "(SUM(orders.amount)) / (COUNT(*))"),
            ],
        )
        result = OssieToMSIConverter().convert(doc)

        assert [m.name for m in result.output.metrics] == ["revenue"]
        assert result.issues == [ConverterIssue(ConverterIssueType.ROW_COUNT_METRIC_DROPPED, "avg_order_value")]

    def test_ratio_with_a_distinct_row_count_is_dropped_as_a_whole(self) -> None:
        doc = _ossie_doc(
            datasets=self._customers_and_orders(),
            metrics=[
                _ossie_metric("revenue", "SUM(orders.amount)"),
                _ossie_metric("avg_order_value", "(SUM(orders.amount)) / (COUNT(DISTINCT *))"),
            ],
        )
        result = OssieToMSIConverter().convert(doc)

        assert [m.name for m in result.output.metrics] == ["revenue"]
        assert result.issues == [ConverterIssue(ConverterIssueType.ROW_COUNT_METRIC_DROPPED, "avg_order_value")]

    def test_qualified_count_star_in_ratio_binds_both_sides_to_the_same_dataset(self) -> None:
        doc = _ossie_doc(
            datasets=self._customers_and_orders(),
            metrics=[_ossie_metric("avg_order_value", "(SUM(orders.amount)) / (COUNT(orders.*))")],
        )
        result = OssieToMSIConverter().convert(doc).output

        by_name = {m.name: m for m in result.metrics}
        for sub_metric in ("avg_order_value_numerator", "avg_order_value_denominator"):
            params = by_name[sub_metric].type_params.metric_aggregation_params
            assert params is not None
            assert params.semantic_model == "orders"

    def test_schema_qualified_count_star_matches_dataset_by_last_segment(self) -> None:
        doc = _ossie_doc(
            datasets=self._customers_and_orders(),
            metrics=[_ossie_metric("order_count", "COUNT(db.orders.*)")],
        )
        result = OssieToMSIConverter().convert(doc).output

        params = result.metrics[0].type_params.metric_aggregation_params
        assert params is not None
        assert params.semantic_model == "orders"

    def test_count_star_of_unknown_dataset_is_dropped_with_a_warning(self) -> None:
        doc = _ossie_doc(
            datasets=self._customers_and_orders(),
            metrics=[_ossie_metric("order_count", "COUNT(nope.*)")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert [i.element_name for i in result.issues] == ["order_count"]

    def test_count_star_matching_several_datasets_by_last_segment_is_dropped_with_a_warning(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("a.orders", fields=[_ossie_field("order_id")]),
                _ossie_dataset("b.orders", fields=[_ossie_field("order_id")]),
            ],
            metrics=[_ossie_metric("order_count", "COUNT(orders.*)")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert [i.element_name for i in result.issues] == ["order_count"]

    @pytest.mark.parametrize("expression", ["COUNT(orders.*, amount)", "COUNT(db.orders, *)"])
    def test_unsupported_count_star_forms_are_dropped_with_an_issue(self, expression: str) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("order_id"), _ossie_field("amount")])],
            metrics=[_ossie_metric("odd_count", expression)],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [
            ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "odd_count")
        ]

    @pytest.mark.parametrize(
        "expression",
        [
            "COUNT(DISTINCT *)",
            "COUNT(DISTINCT 1)",
            "COUNT(DISTINCT orders.*)",
            "COUNT(DISTINCT (*))",
            "COUNT(DISTINCT (1))",
            "(COUNT(DISTINCT *))",
            "COUNT(DISTINCT *) * 100",
            "COALESCE(COUNT(DISTINCT 1), 0)",
            "CAST(COUNT(DISTINCT *) AS INT)",
        ],
    )
    def test_distinct_of_a_row_count_is_dropped_with_a_warning(self, expression: str) -> None:
        """COUNT(DISTINCT *) and friends are valid SQL but answer 'does any row exist' (0 or 1), not a

        meaningful total. Falling back to a raw SUM of it would be a nested aggregate MetricFlow cannot
        run, bound to a guessed dataset; dropped instead, the same as an unresolvable COUNT(*). Caught
        whether it is the whole expression, redundantly parenthesized, or wrapped in another function.
        """
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("order_id"), _ossie_field("amount")])],
            metrics=[_ossie_metric("odd_count", expression)],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert [i.element_name for i in result.issues] == ["odd_count"]

    def test_ratio_expression_produces_ratio_metric(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("amount"), _ossie_field("order_id")],
                )
            ],
            metrics=[_ossie_metric("arpu", "(SUM(amount)) / (COUNT(order_id))")],
        )
        result = OssieToMSIConverter().convert(doc).output

        ratio = next(m for m in result.metrics if m.type == MetricType.RATIO)
        assert ratio.name == "arpu"
        assert ratio.type_params.numerator is not None
        assert ratio.type_params.denominator is not None
        assert ratio.type_params.numerator.name == "arpu_numerator"
        assert ratio.type_params.denominator.name == "arpu_denominator"

    def test_ratio_sub_metrics_are_simple(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("cnt")])],
            metrics=[_ossie_metric("ratio", "(SUM(amount)) / (COUNT(cnt))")],
        )
        result = OssieToMSIConverter().convert(doc).output

        simple_metrics = [m for m in result.metrics if m.type == MetricType.SIMPLE]
        assert len(simple_metrics) == 2
        names = {m.name for m in simple_metrics}
        assert names == {"ratio_numerator", "ratio_denominator"}
        assert all(m.type_params.is_private is False for m in simple_metrics)
        assert next(m for m in result.metrics if m.name == "ratio").type_params.is_private is False

    def test_ratio_with_nullif_zero_denominator_produces_ratio_metric(self) -> None:
        """MetricFlow adds NULLIF(denominator, 0) to a RATIO itself, so the denominator metric is the bare aggregate."""
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("order_id")])],
            metrics=[_ossie_metric("arpu", "(SUM(amount)) / NULLIF((COUNT(order_id)), 0)")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.issues == []
        metrics = {m.name: m for m in result.output.metrics}
        assert metrics["arpu"].type == MetricType.RATIO
        denominator = metrics["arpu_denominator"].type_params
        assert denominator.metric_aggregation_params is not None
        assert denominator.metric_aggregation_params.agg == AggregationType.COUNT
        assert denominator.expr == "order_id"

    @pytest.mark.parametrize("denominator", ["NULLIF(COUNT(order_id), 1)", "NULLIF(COUNT(order_id), '0')"])
    def test_ratio_denominator_nullif_other_than_zero_is_kept(self, denominator: str) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("order_id")])],
            metrics=[_ossie_metric("arpu", f"(SUM(amount)) / {denominator}")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert [i.element_name for i in result.issues] == ["arpu"]

    def test_ratio_sub_metric_names_pass_metricflow_validation(self) -> None:
        """MetricFlow rejects names containing a double underscore, so generated names must not use one."""
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("order_id"), _ossie_field("amount"), _ossie_field("ordered_on", is_time=True)],
                    primary_key=["order_id"],
                )
            ],
            metrics=[_ossie_metric("avg_order_value", "(SUM(orders.amount)) / (COUNT(DISTINCT orders.order_id))")],
        )
        manifest = OssieToMSIConverter().convert(doc).output

        assert {m.name for m in manifest.metrics} == {
            "avg_order_value",
            "avg_order_value_numerator",
            "avg_order_value_denominator",
        }
        errors = SemanticManifestValidator().validate_semantic_manifest(manifest).errors
        assert [e.message for e in errors] == []

    def test_ratio_sub_metric_name_does_not_reuse_a_document_metric_name(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("cnt")])],
            metrics=[
                _ossie_metric("ratio", "(SUM(amount)) / (COUNT(cnt))"),
                _ossie_metric("ratio_numerator", "SUM(amount)"),
            ],
        )
        result = OssieToMSIConverter().convert(doc).output

        ratio = next(m for m in result.metrics if m.name == "ratio")
        assert ratio.type_params.numerator is not None
        assert ratio.type_params.numerator.name == "ratio_numerator_2"
        names = [m.name for m in result.metrics]
        assert len(names) == len(set(names))
        assert set(names) == {"ratio", "ratio_numerator", "ratio_numerator_2", "ratio_denominator"}
        assert next(m for m in result.metrics if m.name == "ratio_numerator").type_params.is_private is False
        assert next(m for m in result.metrics if m.name == "ratio_numerator_2").type_params.is_private is False

    def test_ratio_sub_metric_name_does_not_reuse_a_generated_name(self) -> None:
        """A metric named like another ratio's generated helper keeps its name; the helper moves aside."""
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("cnt")])],
            metrics=[
                _ossie_metric("a", "(SUM(amount)) / (COUNT(cnt))"),
                _ossie_metric("a_numerator", "(SUM(amount)) / (SUM(cnt))"),
            ],
        )
        result = OssieToMSIConverter().convert(doc).output

        names = [m.name for m in result.metrics]
        assert len(names) == len(set(names))
        assert set(names) == {
            "a", "a_numerator_2", "a_denominator",
            "a_numerator", "a_numerator_numerator", "a_numerator_denominator",
        }

    def test_composite_aggregate_expression_is_dropped_with_issue(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders")],
            metrics=[_ossie_metric("complex", "SUM(a) + SUM(b)")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [
            ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "complex")
        ]

    @pytest.mark.parametrize(
        "expression",
        [
            "price * quantity",
            "SUM(MAX(amount))",
            "SUM(DISTINCT amount)",
            "SUM(MY_UDAF(amount))",
            "SUM((SELECT x FROM other_table LIMIT 1))",
        ],
    )
    def test_unsafe_or_non_aggregate_expression_is_dropped_with_issue(
        self, expression: str
    ) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("unsupported", expression)],
        )

        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [
            ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "unsupported")
        ]

    def test_compound_scalar_expression_cannot_span_semantic_models(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("orders", fields=[_ossie_field("amount")]),
                _ossie_dataset("refunds", fields=[_ossie_field("amount")]),
            ],
            metrics=[
                _ossie_metric(
                    "net_amount",
                    "SUM(orders.amount + refunds.amount)",
                )
            ],
        )

        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [
            ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "net_amount")
        ]

    def test_dax_measure_is_not_reinterpreted_as_sql_simple_metric(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("Sales")],
            metrics=[
                _ossie_metric(
                    "Revenue",
                    "SUM(Sales[Amount])",
                    dialect=OssieDialect.DAX,
                )
            ],
        )

        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [
            ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "Revenue")
        ]

    def test_metric_description_carried_over(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("revenue", "SUM(amount)", description="Total revenue")],
        )
        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics[0].description == "Total revenue"

    def test_no_metrics_produces_empty_list(self) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("orders")])
        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics == []

    def test_dataset_qualified_column_reference(self) -> None:
        """A metric referencing 'dataset.col' should resolve the semantic_model to that dataset."""
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("revenue", "SUM(orders.amount)")],
        )
        result = OssieToMSIConverter().convert(doc).output

        m = result.metrics[0]
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.semantic_model == "orders"
        assert m.type_params.expr == "amount"

    def test_sum_boolean_qualified_column_resolves_semantic_model(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("customers", fields=[_ossie_field("customer_id")]),
                _ossie_dataset("orders", fields=[_ossie_field("order_id")]),
            ],
            metrics=[
                _ossie_metric(
                    "has_order",
                    "SUM(CASE WHEN orders.order_id IS NOT NULL THEN 1 ELSE 0 END)",
                )
            ],
        )
        result = OssieToMSIConverter().convert(doc).output

        metric = result.metrics[0]
        assert metric.type_params.metric_aggregation_params is not None
        assert metric.type_params.metric_aggregation_params.agg == AggregationType.SUM_BOOLEAN
        assert metric.type_params.metric_aggregation_params.semantic_model == "orders"

    def test_fully_qualified_column_preserves_dataset_name(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "analytics.orders",
                    fields=[_ossie_field("order_id")],
                )
            ],
            metrics=[_ossie_metric("order_count", "COUNT(analytics.orders.order_id)")],
        )
        result = OssieToMSIConverter().convert(doc).output

        metric = result.metrics[0]
        assert metric.type_params.metric_aggregation_params is not None
        assert metric.type_params.metric_aggregation_params.semantic_model == "analytics.orders"

    @pytest.mark.parametrize(
        ("expression", "expected_agg", "expected_expr"),
        [
            ("SUM(orders.gross - orders.tax)", AggregationType.SUM, "gross - tax"),
            ("SUM(COALESCE(orders.tax, 0))", AggregationType.SUM, "COALESCE(tax, 0)"),
            ("MAX(orders.gross - orders.tax)", AggregationType.MAX, "gross - tax"),
            ("SUM(amount * 0.5)", AggregationType.SUM, "amount * 0.5"),
            ("AVG(CAST(orders.tax AS DOUBLE))", AggregationType.AVERAGE, "CAST(tax AS DOUBLE)"),
            (
                "COUNT(DISTINCT orders.status || orders.region)",
                AggregationType.COUNT_DISTINCT,
                "status || region",
            ),
            (
                "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY orders.gross - orders.tax)",
                AggregationType.PERCENTILE,
                "gross - tax",
            ),
        ],
    )
    def test_compound_aggregate_argument_is_unqualified_as_a_whole(
        self, expression: str, expected_agg: AggregationType, expected_expr: str
    ) -> None:
        """Every column reference inside the aggregate argument loses its dataset qualifier;
        the surrounding expression is kept intact rather than sliced at the last dot."""
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[
                        _ossie_field("amount"),
                        _ossie_field("gross"),
                        _ossie_field("tax"),
                        _ossie_field("status"),
                        _ossie_field("region"),
                    ],
                )
            ],
            metrics=[_ossie_metric("m", expression)],
        )
        result = OssieToMSIConverter().convert(doc).output

        m = result.metrics[0]
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.agg == expected_agg
        assert m.type_params.metric_aggregation_params.semantic_model == "orders"
        assert m.type_params.expr == expected_expr

    @pytest.mark.parametrize("function, fraction, order", [
        ("PERCENTILE_CONT", "0.25", "amount DESC"),
        ("PERCENTILE_CONT", "0.50000000000000001", "amount DESC"),
        ("PERCENTILE_DISC", "0.25", "amount DESC"),
        ("PERCENTILE_DISC", "0.5", "amount DESC"),
        ("PERCENTILE_CONT", "0.5", "amount, tax"),
    ])
    def test_unrepresentable_percentile_order_is_reported(self, function: str, fraction: str, order: str) -> None:
        sql = f"{function}({fraction}) WITHIN GROUP (ORDER BY {order})"
        metric = OssieMetric(name="p", expression=OssieExpression(sql=sql))
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("tax")])],
            metrics=[metric, _ossie_metric("total", "SUM(amount)")],
        )
        result = OssieToMSIConverter().convert(doc)
        assert [m.name for m in result.output.metrics] == ["total"]
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "p")]

    @pytest.mark.parametrize("order", ["amount", "amount ASC", "amount DESC"])
    def test_percentile_cont_0_5_produces_median(self, order: str) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("median_amount", f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {order})")],
        )
        result = OssieToMSIConverter().convert(doc).output

        m = result.metrics[0]
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.agg == AggregationType.MEDIAN
        assert m.type_params.metric_aggregation_params.agg_params is None
        assert m.type_params.expr == "amount"

    def test_percentile_cont_non_median_carries_percentile_param(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("p95_amount", "PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY amount)")],
        )
        result = OssieToMSIConverter().convert(doc).output

        m = result.metrics[0]
        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.agg == AggregationType.PERCENTILE
        assert m.type_params.metric_aggregation_params.agg_params is not None
        assert m.type_params.metric_aggregation_params.agg_params.percentile == 0.95
        assert m.type_params.expr == "amount"


def _multi_dialect_expr(*pairs: tuple[str, str], sql: str | None = None) -> OssieExpression:
    """Build an expression carrying more than one dialect, in the given order."""
    return OssieExpression(
        sql=sql,
        nonportable_dialects=[OssieDialectExpression(dialect=dialect, expression=expr) for dialect, expr in pairs],
    )


_SNOWFLAKE_METRIC = (OssieDialect.SNOWFLAKE, "SUM(orders.amt_snowflake_only)")
_PORTABLE_SQL_METRIC = "SUM(orders.amount)"
_ANSI_METRIC = (OssieDialect.ANSI_SQL, "SUM(orders.amount_ansi)")


def _doc_with_metric_expression(expression: OssieExpression) -> OssieSemanticModel:
    return _ossie_doc(
        datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
        metrics=[OssieMetric(name="revenue", expression=expression)],
    )


def _postgres_field(sql, dialect=OssieDialect.POSTGRES, override=None, *, datatype="Decimal"):
    expression = {"sql": sql}
    if override is not None:
        expression["nonportable_dialects"] = [{"dialect": "POSTGRES", "expression": override}]
    document = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "sample",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "result", "datatype": datatype, "dimension": {}, "expression": expression},
        ]}],
    })
    model = OssieToMSIConverter(dialect=dialect).convert(document).output.semantic_models[0]
    return model.dimensions[0].expr


@pytest.mark.parametrize("function", ["GREATEST", "LEAST"])
def test_postgres_portable_comparison_propagates_null(function):
    sql = f"{function}(x, y, z)"
    guard = "x IS NULL OR y IS NULL OR z IS NULL"
    assert _postgres_field(sql) == f"CASE WHEN {guard} THEN NULL ELSE {sql} END"
    assert _postgres_field(sql, override=sql) == sql
    assert _postgres_field(sql, OssieDialect.SNOWFLAKE) == sql


@pytest.mark.parametrize(("function", "other"), [("GREATEST", "TRUE"), ("LEAST", "FALSE")])
@pytest.mark.parametrize("operand", ["NOT CAST(NULL AS BOOLEAN)", "NOT TRUE", "NOT FALSE", "NOT (x OR y)"])
def test_postgres_comparison_checks_the_whole_negated_argument(function, other, operand):
    sql = f"{function}({operand}, {other})"
    assert _postgres_field(sql, datatype="Boolean") == (
        f"CASE WHEN ({operand}) IS NULL OR {other} IS NULL THEN NULL ELSE {sql} END"
    )
    assert _postgres_field(sql, override=sql, datatype="Boolean") == sql
    assert _postgres_field(sql, OssieDialect.SNOWFLAKE, datatype="Boolean") == sql


def test_postgres_nested_comparison_groups_predicates():
    sql = "GREATEST(x, LEAST(y IS NULL, NOT z))"
    assert _postgres_field(sql, datatype="Boolean") == (
        "CASE WHEN x IS NULL OR (y IS NULL) IS NULL OR (NOT z) IS NULL "
        f"THEN NULL ELSE {sql} END"
    )


def test_postgres_nested_comparison_checks_every_input():
    sql = _postgres_field("GREATEST(LEAST(x, z), y)")
    assert sql == "CASE WHEN x IS NULL OR z IS NULL OR y IS NULL THEN NULL ELSE GREATEST(LEAST(x, z), y) END"


@pytest.mark.parametrize("sql", [
    "'GREATEST(x, y)'", "custom.least(x, y)", '"greatest"(x, y)', "GREATEST(RANDOM(), x)",
])
def test_postgres_comparison_leaves_other_calls_alone(sql):
    assert _postgres_field(sql) == sql


@pytest.mark.parametrize("function", ["GREATEST", "LEAST"])
def test_postgres_aggregate_over_portable_comparison_field(function):
    field = OssieField(name="larger", expression=OssieExpression(sql=f"{function}(x, z)"))
    doc = _ossie_doc(
        datasets=[_ossie_dataset("orders", fields=[field])],
        metrics=[OssieMetric(name="total", expression=OssieExpression(sql="SUM(orders.larger)"))],
    )
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    assert result.output.metrics[0].type_params.expr == (
        f"(CASE WHEN x IS NULL OR z IS NULL THEN NULL ELSE {function}(x, z) END)"
    )


def test_postgres_comparison_in_aggregate():
    expr = OssieExpression(sql="SUM(GREATEST(orders.amount, 0))")
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(_doc_with_metric_expression(expr))
    assert result.output.metrics[0].type_params.expr == (
        "CASE WHEN amount IS NULL OR 0 IS NULL THEN NULL ELSE GREATEST(amount, 0) END"
    )


@pytest.mark.parametrize("function", ["GREATEST", "LEAST"])
def test_postgres_round_keeps_the_null_guard_on_a_comparison(function):
    sql = f"ROUND({function}(x, NULL), 1)"
    guarded = f"CASE WHEN x IS NULL OR NULL IS NULL THEN NULL ELSE {function}(x, NULL) END"
    assert _postgres_field(sql) == f"ROUND(CAST({guarded} AS NUMERIC), 1)"
    assert _postgres_field(sql, override=sql) == sql


def test_postgres_comparison_preserves_surrounding_sql():
    sql = 'GREATEST(x, y) + "greatest"(z, 1) /* untouched */'
    assert _postgres_field(sql) == (
        'CASE WHEN x IS NULL OR y IS NULL THEN NULL ELSE GREATEST(x, y) END + "greatest"(z, 1) /* untouched */'
    )


class TestOssieToMSIDialectSelection:
    def test_the_top_level_sql_wins_over_a_vendor_dialect(self) -> None:
        doc = _doc_with_metric_expression(_multi_dialect_expr(_SNOWFLAKE_METRIC, sql=_PORTABLE_SQL_METRIC))

        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics[0].type_params.expr == "amount"

    def test_ansi_sql_still_takes_precedence_over_the_top_level_sql(self) -> None:
        doc = _doc_with_metric_expression(_multi_dialect_expr(_ANSI_METRIC, sql=_PORTABLE_SQL_METRIC))

        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics[0].type_params.expr == "amount_ansi"

    def test_field_expression_prefers_the_top_level_sql_over_a_vendor_dialect(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[
                        OssieField(
                            name="region",
                            expression=_multi_dialect_expr(
                                (OssieDialect.SNOWFLAKE, "region_snowflake_only"), sql="region_portable"
                            ),
                        )
                    ],
                )
            ]
        )

        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert [(d.name, d.expr) for d in sm.dimensions] == [("region", "region_portable")]

    def test_first_entry_is_still_used_when_no_portable_dialect_is_present(self) -> None:
        doc = _doc_with_metric_expression(
            _multi_dialect_expr(
                (OssieDialect.SNOWFLAKE, "SUM(orders.amt_snowflake_only)"),
                (OssieDialect.DAX, "SUM(orders.amt_dax_only)"),
            )
        )

        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics[0].type_params.expr == "amt_snowflake_only"

    def test_an_unregistered_dialect_is_valid_but_the_metric_is_dropped_with_an_issue(self) -> None:
        doc = _doc_with_metric_expression(
            OssieExpression(
                nonportable_dialects=[OssieDialectExpression(dialect="FakeDB", expression="SUM(orders.amount)")]
            )
        )

        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "revenue") in result.issues

    def test_a_sql_only_metric_expression_is_converted(self) -> None:
        doc = _doc_with_metric_expression(OssieExpression(sql="SUM(orders.amount)"))

        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics[0].type_params.expr == "amount"
        assert result.issues == []

    def test_a_sql_only_field_expression_is_converted(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[OssieField(name="amount_usd", expression=OssieExpression(sql="amount * 1.1"))],
                )
            ]
        )

        result = OssieToMSIConverter().convert(doc)

        assert result.output.semantic_models[0].dimensions[0].expr == "amount * 1.1"
        assert result.issues == []

    def test_an_ossie_sql_2026_entry_is_opaque(self) -> None:
        # apache/ossie#868: only the top-level `sql` is portable.
        doc = _doc_with_metric_expression(_multi_dialect_expr(("OSSIE_SQL_2026", "SUM(orders.amount)")))

        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "revenue") in result.issues

    @pytest.mark.parametrize("opaque_first", [False, True])
    def test_opaque_entry_does_not_displace_a_vendor_expression(self, opaque_first: bool) -> None:
        entries = [("OSSIE_SQL_2026", "SUM(orders.wrong_amount)"), _SNOWFLAKE_METRIC]
        if not opaque_first:
            entries.reverse()
        doc = _doc_with_metric_expression(_multi_dialect_expr(*entries))

        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics[0].type_params.expr == "amt_snowflake_only"
        assert result.issues == []

    def test_the_top_level_sql_wins_over_an_opaque_entry(self) -> None:
        doc = _doc_with_metric_expression(
            _multi_dialect_expr(("OSSIE_SQL_2026", "SUM(orders.wrong_amount)"), sql=_PORTABLE_SQL_METRIC)
        )

        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics[0].type_params.expr == "amount"
        assert result.issues == []

    @pytest.mark.parametrize("tag", ["OSSIE_SQL_2026", "ossie_sql_2026"])
    def test_opaque_only_field_is_omitted(self, tag: str) -> None:
        field = OssieField(name="region", expression=_multi_dialect_expr((tag, "UPPER(region)")))
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[field])])

        result = OssieToMSIConverter().convert(doc)

        assert result.output.semantic_models[0].dimensions == []
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_FIELD_EXPRESSION, "region")]

    @pytest.mark.parametrize("preferred", [OssieDialect.ANSI_SQL, OssieDialect.DAX])
    def test_non_sql_entries_cannot_supply_a_dimension(self, preferred: OssieDialect) -> None:
        expression = _multi_dialect_expr(
            ("OSSIE_SQL_2026", "UPPER(region)"),
            (OssieDialect.DAX, "UPPER(Orders[Region])"),
        )
        field = OssieField(name="region", expression=expression)
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[field])])

        result = OssieToMSIConverter(dialect=preferred).convert(doc)

        assert result.output.semantic_models[0].dimensions == []
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_FIELD_EXPRESSION, "region")]

        with_sql = expression.model_copy(update={"sql": "UPPER(region)"})
        doc.datasets[0].fields[0] = field.model_copy(update={"expression": with_sql})
        result = OssieToMSIConverter(dialect=preferred).convert(doc)
        assert result.output.semantic_models[0].dimensions[0].expr == "UPPER(region)"
        assert result.issues == []

    def test_the_first_entry_of_the_converter_dialect_wins_when_the_dialect_is_repeated(self) -> None:
        # `nonportable_dialects` has no `uniqueItems` constraint, so the same dialect may be listed twice.
        doc = _doc_with_metric_expression(
            _multi_dialect_expr(
                (OssieDialect.ANSI_SQL, "SUM(orders.amount)"),
                (OssieDialect.ANSI_SQL, "SUM(orders.amount_duplicate)"),
            )
        )

        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics[0].type_params.expr == "amount"

    def test_the_dataset_of_a_column_is_resolved_with_the_same_dialect_preference(self) -> None:
        # `unrelated` is declared first, so resolving the field expression positionally
        # would miss `orders` and fall back to it.
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("unrelated", fields=[_ossie_field("other_column")]),
                _ossie_dataset(
                    "orders",
                    fields=[
                        OssieField(
                            name="amount",
                            expression=_multi_dialect_expr(
                                (OssieDialect.SNOWFLAKE, "amt_snowflake_only"), sql="amount_portable"
                            ),
                        )
                    ],
                ),
            ],
            metrics=[
                OssieMetric(
                    name="revenue",
                    expression=OssieExpression(sql="SUM(amount_portable)"),
                )
            ],
        )

        result = OssieToMSIConverter().convert(doc).output

        agg_params = result.metrics[0].type_params.metric_aggregation_params
        assert agg_params.semantic_model == "orders"


class TestOssieToMSIReviewRegressions:
    @pytest.mark.parametrize(
        ("expression", "agg", "scalar"),
        [
            ("SUM(price * qty)", AggregationType.SUM, "price * qty"),
            (
                "SUM(CASE WHEN status='paid' THEN 1 ELSE 0 END)",
                AggregationType.SUM_BOOLEAN,
                "status = 'paid'",
            ),
            (
                "SUM(CASE WHEN status='paid' THEN amount ELSE 0 END)",
                AggregationType.SUM,
                "CASE WHEN status = 'paid' THEN amount ELSE 0 END",
            ),
            (
                "SUM(CASE status WHEN 'paid' THEN 1 ELSE 0 END)",
                AggregationType.SUM,
                "CASE status WHEN 'paid' THEN 1 ELSE 0 END",
            ),
            ("AVG(POWER(price, 2))", AggregationType.AVERAGE, "POWER(price, 2)"),
            ("SUM(orders.price * qty)", AggregationType.SUM, "price * qty"),
            ("SUM(orders.price * orders.qty)", AggregationType.SUM, "price * qty"),
        ],
    )
    def test_review_compound_columns_resolve_individually(
        self, expression: str, agg: AggregationType, scalar: str
    ) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("refunds", fields=[_ossie_field("refund_id")]),
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field(name) for name in ("price", "qty", "status", "amount")],
                ),
            ],
            metrics=[_ossie_metric("m", expression)],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.issues == []
        metric = result.output.metrics[0]
        assert metric.type_params.expr == scalar
        assert metric.type_params.metric_aggregation_params.agg == agg
        assert metric.type_params.metric_aggregation_params.semantic_model == "orders"

    @pytest.mark.parametrize(
        "expression",
        [
            "SUM(price * fee)",
            "SUM(price * missing)",
            "SUM(amount * price)",
            "SUM(orders.price + amount)",
            "SUM(nope.price)",
            "SUM(CASE WHEN refunds.fee > 0 THEN orders.price ELSE 0 END)",
        ],
    )
    def test_review_ambiguous_or_cross_model_columns_are_still_refused(self, expression: str) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("refunds", fields=[_ossie_field("fee"), _ossie_field("amount")]),
                _ossie_dataset("orders", fields=[_ossie_field("price"), _ossie_field("amount")]),
            ],
            metrics=[_ossie_metric("m", expression)],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "m")]

    @pytest.mark.parametrize("expression", ["SUM(o.amount)", "SUM(ORDERS.amount)"])
    def test_review_single_dataset_alias_is_bound_and_unqualified(self, expression: str) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("m", expression)],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.issues == []
        assert result.output.metrics[0].type_params.expr == "amount"
        assert result.output.metrics[0].type_params.metric_aggregation_params.semantic_model == "orders"

    def test_review_multiple_unknown_aliases_do_not_bind_to_the_only_dataset(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("m", "SUM(o.amount + r.amount)")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "m")]

    def test_review_quoted_identifiers_remain_quoted_in_scalar_output(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("Amount Paid")])],
            metrics=[_ossie_metric("m", 'SUM(orders."Amount Paid")')],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.issues == []
        assert result.output.metrics[0].type_params.expr == '"Amount Paid"'

    def test_review_casefold_qualifier_does_not_select_between_duplicate_dataset_leaves(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("a.orders", fields=[_ossie_field("amount")]),
                _ossie_dataset("b.orders", fields=[_ossie_field("amount")]),
            ],
            metrics=[_ossie_metric("m", "SUM(ORDERS.amount)")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "m")]

    def test_review_compound_physical_columns_resolve_through_field_expressions(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("refunds", fields=[_ossie_field("id")]),
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("price", "unit_price"), _ossie_field("qty", "unit_count")],
                ),
            ],
            metrics=[_ossie_metric("m", "SUM(unit_price * unit_count)")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.issues == []
        assert result.output.metrics[0].type_params.expr == "unit_price * unit_count"
        assert result.output.metrics[0].type_params.metric_aggregation_params.semantic_model == "orders"

    def test_review_boolean_scalar_loses_all_qualifiers(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("status")])],
            metrics=[_ossie_metric("m", "SUM(CASE WHEN orders.status = 'paid' THEN 1 ELSE 0 END)")],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.issues == []
        assert result.output.metrics[0].type_params.expr == "status = 'paid'"

    @pytest.mark.parametrize(
        "scalar",
        [
            "DATEDIFF(day, start_date, end_date)",
            "DATEADD(day, 1, order_date)",
            "DATE_PART('year', order_date)",
            "YEAR(order_date)",
            "QUARTER(order_date)",
            "MONTH(order_date)",
            "DAY(order_date)",
            "DAYOFYEAR(order_date)",
            "HOUR(order_date)",
            "MINUTE(order_date)",
            "SECOND(order_date)",
            "DATE_TRUNC('month', order_date)",
            "order_date + INTERVAL '1' DAY",
            "CONCAT(status, region)",
            "LEFT(status, 2)",
            "RIGHT(status, 2)",
            "LTRIM(status)",
            "RTRIM(status)",
            "REPLACE(status, 'a', 'b')",
            "SPLIT_PART(status, '-', 1)",
            "POSITION('a' IN status)",
            "CHARINDEX('a', status)",
            "CONTAINS(status, 'a')",
            "STARTSWITH(status, 'a')",
            "ENDSWITH(status, 'a')",
            "REGEXP_LIKE(status, 'a')",
            "TRUNC(amount, 2)",
            "SIGN(amount)",
            "POWER(amount, 2)",
            "SQRT(amount)",
            "EXP(amount)",
            "LN(amount)",
            "LOG(2, amount)",
            "LOG10(amount)",
            "NVL2(amount, amount, 0)",
            "ZEROIFNULL(amount)",
            "NULLIFZERO(amount)",
            "TRY_CAST(amount AS DECIMAL(10, 2))",
            "CASE WHEN (status, region) IN (('paid', 'west')) THEN amount ELSE 0 END",
        ],
    )
    def test_review_required_scalar_functions_preserve_one_aggregate(self, scalar: str) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("unrelated", fields=[_ossie_field("id")]),
                _ossie_dataset(
                    "orders",
                    fields=[
                        _ossie_field(name)
                        for name in ("start_date", "end_date", "order_date", "status", "region", "amount")
                    ],
                ),
            ],
            metrics=[OssieMetric(name="m", expression=OssieExpression(sql=f"MAX({scalar})"))],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.issues == []
        metric = result.output.metrics[0]
        assert metric.type_params.metric_aggregation_params.agg == AggregationType.MAX
        assert metric.type_params.metric_aggregation_params.semantic_model == "orders"
        assert metric.type_params.expr == sqlglot.parse_one(scalar, read="snowflake").sql(dialect="snowflake")

    @pytest.mark.parametrize(
        "expression",
        [
            "SUM(POWER(MY_UDAF(amount), 2))",
            "SUM(CONCAT(status, (SELECT region FROM other_table)))",
            "MAX(SUM(amount) OVER ())",
            "SUM(DISTINCT POWER(amount, 2))",
        ],
    )
    def test_review_new_scalar_support_does_not_admit_unsafe_children(self, expression: str) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("m", expression)],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "m")]

    @pytest.mark.parametrize("preferred", [OssieDialect.ANSI_SQL, OssieDialect.DAX])
    def test_review_non_sql_preference_falls_back_to_portable_metric(self, preferred: OssieDialect) -> None:
        doc = _doc_with_metric_expression(
            _multi_dialect_expr(
                (OssieDialect.DAX, "SUM(Sales[Amount])"), _SNOWFLAKE_METRIC, sql=_PORTABLE_SQL_METRIC
            )
        )
        result = OssieToMSIConverter(dialect=preferred).convert(doc)

        assert result.issues == []
        assert result.output.metrics[0].type_params.expr == "amount"

    def test_review_non_sql_first_entry_falls_back_to_first_readable_sql(self) -> None:
        doc = _doc_with_metric_expression(
            _multi_dialect_expr((OssieDialect.DAX, "SUM(Sales[Amount])"), _SNOWFLAKE_METRIC)
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.issues == []
        assert result.output.metrics[0].type_params.expr == "amt_snowflake_only"

    def test_review_configured_sql_dialect_still_wins_over_portable_alternative(self) -> None:
        doc = _doc_with_metric_expression(_multi_dialect_expr(_SNOWFLAKE_METRIC, sql=_PORTABLE_SQL_METRIC))
        result = OssieToMSIConverter(dialect=OssieDialect.SNOWFLAKE).convert(doc)

        assert result.issues == []
        assert result.output.metrics[0].type_params.expr == "amt_snowflake_only"

    @pytest.mark.parametrize(
        "dialect",
        [
            OssieDialect.DAX,
            OssieDialect.MDX,
            OssieDialect.MAQL,
            OssieDialect.TABLEAU,
            OssieDialect.SIGMA,
            OssieDialect.THOUGHTSPOT,
        ],
    )
    def test_review_non_sql_only_is_refused_even_if_it_looks_like_sql(self, dialect: OssieDialect) -> None:
        doc = _doc_with_metric_expression(_multi_dialect_expr((dialect, "SUM(orders.amount)")))
        result = OssieToMSIConverter(dialect=dialect).convert(doc)

        assert result.output.metrics == []
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "revenue")]

    @pytest.mark.parametrize(
        ("dialect", "scalar"),
        [
            (OssieDialect.SNOWFLAKE, "DATEDIFF(day, orders.start_date, orders.end_date)"),
            (OssieDialect.DATABRICKS, "DATEADD(day, 1, orders.start_date)"),
            (OssieDialect.BIGQUERY, "DATE_DIFF(orders.end_date, orders.start_date, DAY)"),
        ],
    )
    def test_review_selected_sql_dialect_is_used_for_parse_and_render(
        self, dialect: OssieDialect, scalar: str
    ) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("start_date"), _ossie_field("end_date")])],
            metrics=[_ossie_metric("m", f"MAX({scalar}) / MAX({scalar})", dialect=dialect)],
        )
        result = OssieToMSIConverter(dialect=dialect).convert(doc)

        assert result.issues == []
        assert len(result.output.metrics) == 3
        for metric in result.output.metrics[:2]:
            assert metric.type_params.metric_aggregation_params.semantic_model == "orders"
            assert "orders." not in metric.type_params.expr
            tree = sqlglot.parse_one(metric.type_params.expr, read=dialect.value.lower())
            assert {column.name for column in tree.find_all(sqlglot.exp.Column)} <= {"start_date", "end_date"}


def _dbt_meta(meta: dict) -> OssieNonportableExtension:
    """The `DBT` entry dbt -> Ossie writes for a `config.meta` dict."""
    return OssieNonportableExtension(vendor_name=OssieVendor.DBT.value, data={"meta": meta})


class TestOssieToMSIConfigMetaRoundTrip:
    """The DBT nonportable_extensions entry this converter's forward direction writes (#42)
    round-trips back to config.meta; extensions from another vendor do not."""

    def test_field_custom_extension_becomes_entity_config_meta(self) -> None:
        ext = [_dbt_meta({"group_label": "IDs"})]
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("order_id", nonportable_extensions=ext)],
                    primary_key=["order_id"],
                )
            ]
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.entities[0].config is not None
        assert sm.entities[0].config.meta == {"group_label": "IDs"}

    def test_field_custom_extension_becomes_dimension_config_meta(self) -> None:
        ext = [_dbt_meta({"value_format": "$#,##0"})]
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount", nonportable_extensions=ext)])]
        )
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.dimensions[0].config is not None
        assert sm.dimensions[0].config.meta == {"value_format": "$#,##0"}

    def test_dataset_custom_extension_becomes_semantic_model_config_meta(self) -> None:
        ext = [_dbt_meta({"view_label": "Orders"})]
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", nonportable_extensions=ext)])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.config is not None
        assert sm.config.meta == {"view_label": "Orders"}

    def test_metric_custom_extension_becomes_metric_config_meta(self) -> None:
        ext = [_dbt_meta({"group_label": "Revenue"})]
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("revenue", "SUM(amount)", nonportable_extensions=ext)],
        )
        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics[0].config is not None
        assert result.metrics[0].config.meta == {"group_label": "Revenue"}

    def test_ratio_helpers_do_not_inherit_parent_config_meta(self) -> None:
        ext = [_dbt_meta({"group_label": "ARPU"})]
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("order_id")])],
            metrics=[_ossie_metric("arpu", "(SUM(amount)) / (COUNT(order_id))", nonportable_extensions=ext)],
        )
        result = OssieToMSIConverter().convert(doc).output

        ratio = next(m for m in result.metrics if m.type == MetricType.RATIO)
        assert ratio.config is not None
        assert ratio.config.meta["group_label"] == "ARPU"
        assert set(ratio.config.meta) == {"group_label", "ossie"}
        assert set(ratio.config.meta["ossie"]) == {"generated_ratio_helpers"}
        provenance = ratio.config.meta["ossie"]["generated_ratio_helpers"]
        assert provenance["version"] == 2
        assert provenance["names"] == ["arpu_numerator", "arpu_denominator"]
        sub_metrics = [m for m in result.metrics if m.type == MetricType.SIMPLE]
        assert {m.name for m in sub_metrics} == {"arpu_numerator", "arpu_denominator"}
        assert all(m.config is None for m in sub_metrics)

    def test_non_dbt_vendor_extension_does_not_become_config_meta(self) -> None:
        ext = [OssieNonportableExtension(vendor_name=OssieVendor.SIGMA.value, data={"foo": "bar"})]
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[_ossie_field("status", nonportable_extensions=ext)])])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.dimensions[0].config is None

    def test_no_custom_extensions_produces_no_config(self) -> None:
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[_ossie_field("status")])])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.dimensions[0].config is None

    def test_extra_dbt_extension_records_duplicate_issue(self) -> None:
        ext = [
            _dbt_meta({"group_label": "First"}),
            _dbt_meta({"group_label": "Second"}),
        ]
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[_ossie_field("status", nonportable_extensions=ext)])])
        result = OssieToMSIConverter().convert(doc)

        assert result.output.semantic_models[0].dimensions[0].config is not None
        assert result.output.semantic_models[0].dimensions[0].config.meta == {"group_label": "First"}
        assert result.issues == [
            ConverterIssue(ConverterIssueType.DUPLICATE_DBT_CUSTOM_EXTENSION, "status")
        ]

    def test_malformed_extension_on_dropped_metric_is_not_reported(self) -> None:
        ext = [_dbt_meta("not an object")]
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("customers", fields=[_ossie_field("customer_id")]),
                _ossie_dataset("orders", fields=[_ossie_field("order_id")]),
            ],
            metrics=[_ossie_metric("order_count", "COUNT(*)", nonportable_extensions=ext)],
        )
        result = OssieToMSIConverter().convert(doc)

        assert result.output.metrics == []
        assert result.issues == [
            ConverterIssue(ConverterIssueType.ROW_COUNT_METRIC_DROPPED, "order_count")
        ]

    def test_dbt_entry_without_meta_key_is_left_alone(self) -> None:
        # dbt config, as in the spec's dataset example, is not config.meta.
        ext = [OssieNonportableExtension(vendor_name=OssieVendor.DBT.value, data={"materialized": "table"})]
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", nonportable_extensions=ext)])
        result = OssieToMSIConverter().convert(doc)

        assert result.output.semantic_models[0].config is None
        assert result.issues == []

    def test_dbt_config_entry_does_not_take_the_meta_slot(self) -> None:
        ext = [
            OssieNonportableExtension(vendor_name=OssieVendor.DBT.value, data={"materialized": "table"}),
            _dbt_meta({"view_label": "Orders"}),
        ]
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", nonportable_extensions=ext)])
        result = OssieToMSIConverter().convert(doc)

        assert result.output.semantic_models[0].config is not None
        assert result.output.semantic_models[0].config.meta == {"view_label": "Orders"}
        assert result.issues == []

    @pytest.mark.parametrize("meta", [None, "Orders", ["not", "an", "object"]])
    def test_non_object_meta_is_skipped_with_issue(self, meta: object) -> None:
        ext = [OssieNonportableExtension(vendor_name=OssieVendor.DBT.value, data={"meta": meta})]
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[_ossie_field("status", nonportable_extensions=ext)])])
        result = OssieToMSIConverter().convert(doc)

        assert result.output.semantic_models[0].dimensions[0].config is None
        assert result.issues == [
            ConverterIssue(ConverterIssueType.INVALID_DBT_CUSTOM_EXTENSION, "status")
        ]

    def test_empty_meta_does_not_take_the_meta_slot(self) -> None:
        ext = [_dbt_meta({}), _dbt_meta({"group_label": "IDs"})]
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[_ossie_field("status", nonportable_extensions=ext)])])
        result = OssieToMSIConverter().convert(doc)

        assert result.output.semantic_models[0].dimensions[0].config is not None
        assert result.output.semantic_models[0].dimensions[0].config.meta == {"group_label": "IDs"}
        assert result.issues == []

    def test_field_datatype_replaces_meta_ossie_datatype(self) -> None:
        ext = [_dbt_meta({"ossie": {"datatype": "Integer", "note": "kept"}, "group_label": "Amounts"})]
        field = _ossie_field("amount", nonportable_extensions=ext, datatype=OssieDataType.DECIMAL)
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[field])])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.dimensions[0].config is not None
        assert sm.dimensions[0].config.meta == {
            "ossie": {"datatype": "Decimal", "note": "kept"},
            "group_label": "Amounts",
        }

    def test_metric_datatype_replaces_meta_ossie_datatype(self) -> None:
        ext = [_dbt_meta({"ossie": {"datatype": "Integer"}})]
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount")])],
            metrics=[_ossie_metric("revenue", "SUM(amount)", nonportable_extensions=ext, datatype=OssieDataType.DECIMAL)],
        )
        result = OssieToMSIConverter().convert(doc).output

        assert result.metrics[0].config is not None
        assert result.metrics[0].config.meta == {"ossie": {"datatype": "Decimal"}}

    def test_datatype_is_not_added_to_meta(self) -> None:
        ext = [_dbt_meta({"group_label": "Amounts"})]
        field = _ossie_field("amount", nonportable_extensions=ext, datatype=OssieDataType.DECIMAL)
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[field])])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.dimensions[0].config is not None
        assert sm.dimensions[0].config.meta == {"group_label": "Amounts"}

    def test_meta_ossie_datatype_is_kept_without_ossie_datatype(self) -> None:
        ext = [_dbt_meta({"ossie": {"datatype": "Integer"}})]
        doc = _ossie_doc(datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount", nonportable_extensions=ext)])])
        sm = OssieToMSIConverter().convert(doc).output.semantic_models[0]

        assert sm.dimensions[0].config is not None
        assert sm.dimensions[0].config.meta == {"ossie": {"datatype": "Integer"}}

    @pytest.mark.parametrize(
        "native_datatype, meta_datatype, expected",
        [
            (None, "Integer", OssieDataType.INTEGER),
            (DataType.INTEGER, "Integer", OssieDataType.INTEGER),
            # The native datatype wins on export, so the conflicting meta copy must not win on the way back.
            (DataType.DATETIME_TZ, "Boolean", OssieDataType.DATE_TIME_TZ),
        ],
    )
    def test_dimension_datatype_survives_dbt_round_trip(
        self, native_datatype: Optional[DataType], meta_datatype: str, expected: OssieDataType
    ) -> None:
        dimension = PydanticDimension(
            name="status",
            type=DimensionType.CATEGORICAL,
            datatype=native_datatype,
            metadata=default_meta(),
            config=PydanticSemanticLayerElementConfig(meta={"ossie": {"datatype": meta_datatype}}),
        )
        semantic_model = semantic_model_with_guaranteed_meta(name="orders", dimensions=[dimension])
        manifest = _manifest(semantic_models=[semantic_model])

        first = MSIToOssieConverter().convert(manifest).output
        again = MSIToOssieConverter().convert(OssieToMSIConverter().convert(first).output).output

        assert first.datasets[0].fields[0].datatype is expected
        assert again.datasets[0].fields[0].datatype is expected

    def test_edited_datatypes_survive_dbt_round_trip(self) -> None:
        # The DBT entries still hold the meta.ossie.datatype from before the edit to Decimal.
        stale = [_dbt_meta({"ossie": {"datatype": "Integer"}})]
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders", fields=[_ossie_field("amount", nonportable_extensions=stale, datatype=OssieDataType.DECIMAL)]
                )
            ],
            metrics=[_ossie_metric("revenue", "SUM(amount)", nonportable_extensions=stale, datatype=OssieDataType.DECIMAL)],
        )

        again = MSIToOssieConverter().convert(OssieToMSIConverter().convert(doc).output).output

        assert again.datasets[0].fields[0].datatype is OssieDataType.DECIMAL
        assert (again.metrics or [])[0].datatype is OssieDataType.DECIMAL


class TestOssieToMSIRoundTrip:
    def test_ratio_round_trips_do_not_accumulate_generated_metrics(self) -> None:
        """Generated helpers remain public in MSI but do not accumulate on an unchanged round trip."""
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("amount"), _ossie_field("order_id")],
                    primary_key=["order_id"],
                )
            ],
            metrics=[
                _ossie_metric("avg_order_value", "SUM(orders.amount) / COUNT(DISTINCT orders.order_id)")
            ],
        )

        canonical_expression = None
        for _ in range(3):
            forward = OssieToMSIConverter().convert(doc)
            assert forward.issues == []
            assert {m.name for m in forward.output.metrics} == {
                "avg_order_value",
                "avg_order_value_numerator",
                "avg_order_value_denominator",
            }
            assert {m.name for m in forward.output.metrics if m.name != "avg_order_value"} == {
                "avg_order_value_numerator",
                "avg_order_value_denominator",
            }

            backward = MSIToOssieConverter().convert(forward.output)
            assert backward.issues == []
            assert [m.name for m in backward.output.metrics or []] == ["avg_order_value"]
            output_expression = backward.output.metrics[0].expression
            expression = output_expression.sql or output_expression.nonportable_dialects[0].expression
            if canonical_expression is not None:
                assert expression == canonical_expression
            canonical_expression = expression
            doc = backward.output

    def test_ratio_helpers_do_not_hide_document_metrics_with_colliding_names(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("order_id")])
            ],
            metrics=[
                _ossie_metric("avg", "SUM(amount) / COUNT(order_id)"),
                _ossie_metric("avg_numerator", "SUM(amount)"),
                _ossie_metric("second_avg", "SUM(amount) / COUNT(order_id)"),
            ],
        )

        forward = OssieToMSIConverter().convert(doc)
        assert forward.issues == []
        assert next(m for m in forward.output.metrics if m.name == "avg_numerator").type_params.is_private is False
        assert next(m for m in forward.output.metrics if m.name == "avg_numerator_2").type_params.is_private is False

        backward = MSIToOssieConverter().convert(forward.output)
        assert backward.issues == []
        assert {m.name for m in backward.output.metrics or []} == {"avg", "avg_numerator", "second_avg"}

    def test_nested_ratio_helpers_are_inlined_without_false_warnings(self) -> None:
        doc = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("amount"), _ossie_field("order_id")])],
            metrics=[
                _ossie_metric(
                    "nested_avg",
                    "(SUM(orders.amount) / COUNT(orders.order_id)) / SUM(orders.amount)",
                )
            ],
        )

        forward = OssieToMSIConverter().convert(doc)
        assert forward.issues == []
        assert {m.name for m in forward.output.metrics if m.name != "nested_avg"} == {
            "nested_avg_numerator",
            "nested_avg_numerator_numerator",
            "nested_avg_numerator_denominator",
            "nested_avg_denominator",
        }

        backward = MSIToOssieConverter().convert(forward.output)
        assert backward.issues == []
        assert [m.name for m in backward.output.metrics or []] == ["nested_avg"]

    def test_metric_field_alias_round_trips_to_its_source_expression(self) -> None:
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("distinct_names", AggregationType.COUNT_DISTINCT, expr="customer_full_name")],
        )
        original = _manifest([orders], [_simple_metric("unique_customer_names", "distinct_names")])
        exported = MSIToOssieConverter().convert(original).output
        result = OssieToMSIConverter().convert(exported)

        # The source manifest has no time spine or aggregation time dimension, so both are reported (#309).
        assert {i.issue_type for i in result.issues} == {
            ConverterIssueType.TIME_SPINE_LOSS,
            ConverterIssueType.AGG_TIME_DIMENSION_LOSS,
        }
        assert result.output.metrics[0].type_params.expr == "customer_full_name"

    def test_compound_field_expression_expands_with_correct_precedence(self) -> None:
        original = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("net", "gross - tax")])],
            metrics=[_ossie_metric("doubled_net", "SUM(2 * orders.net)")],
        )
        result = OssieToMSIConverter().convert(original)

        assert result.issues == []
        assert result.output.metrics[0].type_params.expr == "2 * (gross - tax)"

    def test_sum_over_case_round_trip_does_not_double_aggregate(self) -> None:
        expression = "SUM(CASE WHEN orders.status = 'paid' THEN amount ELSE 0 END)"
        original = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("status"), _ossie_field("amount")],
                )
            ],
            metrics=[_ossie_metric("paid_revenue", expression)],
        )

        forward = OssieToMSIConverter().convert(original)

        assert forward.issues == []
        metric = forward.output.metrics[0]
        assert metric.type_params.metric_aggregation_params is not None
        assert metric.type_params.metric_aggregation_params.agg == AggregationType.SUM
        assert metric.type_params.expr == "CASE WHEN status = 'paid' THEN amount ELSE 0 END"

        backward = MSIToOssieConverter().convert(forward.output)

        assert backward.issues == []
        assert (
            backward.output.metrics[0].expression.sql
            == "SUM(CASE WHEN orders.status = 'paid' THEN orders.amount ELSE 0 END)"
        )

    def test_ossie_to_msi_to_ossie_preserves_structure(self, snapshot: SnapshotAssertion) -> None:
        """Ossie → MSI → Ossie preserves dataset names, fields, and metric expressions."""
        original = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    source="analytics.orders",
                    fields=[
                        _ossie_field("order_id"),
                        _ossie_field("status"),
                        _ossie_field("created_at", is_time=True),
                        _ossie_field("amount"),
                    ],
                    primary_key=["order_id"],
                    nonportable_extensions=[],
                )
            ],
            metrics=[_ossie_metric("revenue", "SUM(orders.amount)")],
        )

        # This snapshot is about structure, so leave out the time spine the builder adds.
        original = original.model_copy(update={"nonportable_extensions": None})

        msi = OssieToMSIConverter().convert(original).output
        assert msi.semantic_models[0].measures == []

        ossie_doc = MSIToOssieConverter().convert(msi).output

        dataset = ossie_doc.datasets[0]
        assert dataset.name == "orders"

        field_names = {f.name for f in dataset.fields or []}
        assert "order_id" in field_names
        assert "status" in field_names
        assert "created_at" in field_names
        assert "amount" in field_names

        metrics = ossie_doc.metrics or []
        assert len(metrics) == 1
        assert metrics[0].name == "revenue"
        assert metrics[0].expression.sql == "SUM(orders.amount)"
        assert ossie_doc.to_ossie_yaml() == snapshot

    def test_count_star_round_trips_to_a_portable_sum_one(self) -> None:
        """COUNT(orders.*) survives one round trip as the portable SUM(1), not the original invalid expr '*'.

        The dataset is not recovered on this leg: MSI has already collapsed the metric to agg=SUM, expr='1'
        by the time it reaches MSIToOssieConverter (MetricFlow's own transform runs first), and SUM(1) has
        no qualifier to recover a dataset from. Emitting COUNT(<dataset>.*) instead, to carry the dataset
        through, was tried and reverted: it is outside the Ossie expression spec, several engines reject or
        misinterpret it, and no sibling converter recognizes it as a row count. SUM(1) is what every engine
        agrees on.

        Converting SUM(1) forward again, with more than one dataset, now refuses rather than silently
        picking the first dataset: SUM of a constant has no column to place it in a dataset, so it goes
        through the same ambiguity check as COUNT(*) and is dropped with ROW_COUNT_METRIC_DROPPED instead of
        a plausible but wrong semantic_model. The dataset is genuinely lost by this point, not recoverable; refusing is
        the honest outcome, not a bug to fix on the next leg.
        """
        original = _ossie_doc(
            datasets=[
                _ossie_dataset("customers", fields=[_ossie_field("customer_id")]),
                _ossie_dataset("orders", fields=[_ossie_field("order_id"), _ossie_field("amount")]),
            ],
            metrics=[
                _ossie_metric("order_count", "COUNT(orders.*)"),
                _ossie_metric("avg_order_value", "(SUM(orders.amount)) / (COUNT(orders.*))"),
            ],
        )

        msi = OssieToMSIConverter().convert(original).output
        ossie_doc = MSIToOssieConverter().convert(msi).output

        expressions = {m.name: m.expression.sql for m in ossie_doc.metrics or []}
        assert set(expressions) == {"order_count", "avg_order_value", "avg_order_value_numerator", "avg_order_value_denominator"}
        assert expressions["order_count"] == "SUM(1)"
        assert "SUM(1)" in expressions["avg_order_value"]

        # A lossy family is deliberately not folded away. Its public numerator
        # remains, while ambiguous row counts and their dependent ratio are dropped.
        again = OssieToMSIConverter().convert(ossie_doc)
        assert [m.name for m in again.output.metrics] == ["avg_order_value_numerator"]
        assert {i.element_name for i in again.issues} == {
            "order_count", "avg_order_value", "avg_order_value_denominator"
        }

    def test_ratio_round_trips_with_nullif_denominator(self) -> None:
        """MSI -> Ossie writes NULLIF(denominator, 0); Ossie -> MSI reads it back as the same RATIO."""
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[
                _measure("revenue", agg=AggregationType.SUM, expr="amount"),
                _measure("order_count", agg=AggregationType.COUNT, expr="order_id"),
            ],
        )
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
        ossie_doc = MSIToOssieConverter().convert(
            _manifest(
                semantic_models=[orders],
                metrics=[_simple_metric("revenue", "revenue"), _simple_metric("order_count", "order_count"), arpu],
            )
        ).output

        back = OssieToMSIConverter().convert(ossie_doc)

        # The source manifest has no time spine or aggregation time dimension, so both are reported.
        assert {i.issue_type for i in back.issues} == {
            ConverterIssueType.TIME_SPINE_LOSS,
            ConverterIssueType.AGG_TIME_DIMENSION_LOSS,
        }
        metrics = {m.name: m for m in back.output.metrics}
        assert metrics["arpu"].type == MetricType.RATIO
        assert metrics["arpu_numerator"].type == MetricType.SIMPLE
        assert metrics["arpu_denominator"].type == MetricType.SIMPLE

    def test_discrete_percentile_survives_round_trip(self) -> None:
        """A PERCENTILE_DISC metric keeps use_discrete_percentile through MSI -> Ossie -> MSI."""
        orders = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("amount", agg=AggregationType.SUM, expr="amount")],
        )
        metric = PydanticMetric(
            name="p95_amount",
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(
                expr="amount",
                metric_aggregation_params=PydanticMetricAggregationParams(
                    semantic_model="orders",
                    agg=AggregationType.PERCENTILE,
                    agg_params=PydanticMeasureAggregationParameters(
                        percentile=0.95,
                        use_discrete_percentile=True,
                    ),
                    agg_time_dimension=None,
                    non_additive_dimension=None,
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

        ossie_doc = MSIToOssieConverter().convert(
            _manifest(semantic_models=[orders], metrics=[metric])
        ).output

        ossie_expr = ossie_doc.metrics[0].expression.sql
        assert ossie_expr == "PERCENTILE_DISC(0.95) WITHIN GROUP (ORDER BY orders.amount)"

        back = OssieToMSIConverter().convert(ossie_doc).output
        m = back.metrics[0]

        assert m.type_params.metric_aggregation_params is not None
        assert m.type_params.metric_aggregation_params.agg == AggregationType.PERCENTILE
        assert m.type_params.metric_aggregation_params.agg_params is not None
        assert m.type_params.metric_aggregation_params.agg_params.use_discrete_percentile is True

    def test_compound_aggregate_argument_survives_round_trip(self) -> None:
        """Ossie → MSI → Ossie keeps a compound aggregate argument intact."""
        original = _ossie_doc(
            datasets=[_ossie_dataset("orders", fields=[_ossie_field("gross"), _ossie_field("tax")])],
            metrics=[
                _ossie_metric("net_sales", "SUM(orders.gross - orders.tax)"),
                _ossie_metric("tax_or_zero", "SUM(COALESCE(orders.tax, 0))"),
            ],
        )

        msi = OssieToMSIConverter().convert(original).output
        ossie_doc = MSIToOssieConverter().convert(msi).output

        metrics = ossie_doc.metrics or []
        expressions = {m.name: m.expression.sql for m in metrics}
        assert expressions == {
            "net_sales": "SUM(orders.gross - orders.tax)",
            "tax_or_zero": "SUM(COALESCE(orders.tax, 0))",
        }

    @staticmethod
    def _sum_metric(name: str, expr: str, semantic_model: str) -> PydanticMetric:
        return PydanticMetric(
            name=name,
            description=None,
            type=MetricType.SIMPLE,
            type_params=PydanticMetricTypeParams(
                expr=expr,
                metric_aggregation_params=PydanticMetricAggregationParams(
                    semantic_model=semantic_model,
                    agg=AggregationType.SUM,
                    agg_params=None,
                    agg_time_dimension=None,
                    non_additive_dimension=None,
                ),
            ),
            filter=None,
            metadata=default_meta(),
            config=None,
        )

    def test_compound_input_over_an_undeclared_column_survives_round_trip(self) -> None:
        """MSI → Ossie → MSI keeps a metric whose compound input reads a column no dimension declares.

        With a second semantic model in the manifest, an unqualified column leaves the metric
        without an owner on the way back, and it is dropped.
        """
        consents = semantic_model_with_guaranteed_meta(name="consents", dimensions=[_dimension("channel")])
        customers = semantic_model_with_guaranteed_meta(name="customers", dimensions=[_dimension("country")])
        metric = self._sum_metric("consents_granted", "case when granted then 1 else 0 end", "consents")

        ossie_doc = MSIToOssieConverter().convert(
            _manifest(semantic_models=[consents, customers], metrics=[metric])
        ).output
        assert ossie_doc.metrics[0].expression.sql == "SUM(case when consents.granted then 1 else 0 end)"

        back = OssieToMSIConverter().convert(ossie_doc)
        assert ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION not in {i.issue_type for i in back.issues}
        [returned] = back.output.metrics
        assert returned.name == "consents_granted"
        assert returned.type_params.metric_aggregation_params.semantic_model == "consents"

    def test_compound_input_keeps_its_column_when_a_same_named_dimension_reads_another(self) -> None:
        """MSI → Ossie → MSI keeps reading column amount when the dimension named amount reads net_amount.

        Left unqualified, `amount` in the Ossie metric names the `amount` field, and the round trip
        returned COALESCE(net_amount, 0).
        """
        orders = semantic_model_with_guaranteed_meta(
            name="orders", dimensions=[_dimension("amount", expr="net_amount")]
        )
        metric = self._sum_metric("total", "COALESCE(amount, 0)", "orders")

        ossie_doc = MSIToOssieConverter().convert(_manifest(semantic_models=[orders], metrics=[metric])).output
        assert ossie_doc.metrics[0].expression.sql == "SUM(COALESCE(orders.amount_input, 0))"

        [returned] = OssieToMSIConverter().convert(ossie_doc).output.metrics
        assert returned.type_params.expr == "COALESCE(amount, 0)"


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("EXTRACT(DAYOFWEEK FROM d)", "EXTRACT(ISODOW FROM d)"),
        ("EXTRACT(DAYOFYEAR FROM d)", "EXTRACT(DOY FROM d)"),
        ("DATE_PART('DayOfYear', d)", "DATE_PART('doy', d)"),
        ("EXTRACT(/* fiscal */ dayofyear FROM d) + DATE_PART('dayofweek', d)",
         "EXTRACT(/* fiscal */ DOY FROM d) + DATE_PART('isodow', d)"),
        ("vendor.date_part('dayofyear', d)", "vendor.date_part('dayofyear', d)"),
        ("'EXTRACT(DAYOFYEAR FROM d)'", "'EXTRACT(DAYOFYEAR FROM d)'"),
        ("DATE_PART('DayOfWeek', d)", "DATE_PART('isodow', d)"),
        ("DATE_PART('dayofweek', d) + EXTRACT(dayofweek FROM d)",
         "DATE_PART('isodow', d) + EXTRACT(ISODOW FROM d)"),
        ("EXTRACT(/* fiscal */ DAYOFWEEK FROM d)", "EXTRACT(/* fiscal */ ISODOW FROM d)"),
        ("vendor.date_part('dayofweek', d)", "vendor.date_part('dayofweek', d)"),
        ("CASE WHEN d IS NULL THEN 'EXTRACT(DAYOFWEEK FROM d)' ELSE 'dayofweek' END",
         "CASE WHEN d IS NULL THEN 'EXTRACT(DAYOFWEEK FROM d)' ELSE 'dayofweek' END"),
    ],
)
def test_postgres_portable_date_part_dimension(sql, expected):
    expr = {"sql": sql}
    assert _export_weekday_dimension(expr, OssieDialect.POSTGRES) == expected
    assert _export_weekday_dimension(expr, OssieDialect.ANSI_SQL) == sql


@pytest.mark.parametrize("native", ["DATE_PART('doy', d) + 1", "DATE_PART('dayofyear', d)"])
def test_postgres_explicit_expression_wins_over_portable_day_of_year(native):
    expression = {
        "sql": "EXTRACT(DAYOFYEAR FROM d)",
        "nonportable_dialects": [{"dialect": "POSTGRES", "expression": native}],
    }
    assert _export_weekday_dimension(expression, OssieDialect.POSTGRES) == native


def test_postgres_preserves_day_of_year_in_a_warehouse_fallback():
    sql = "EXTRACT(DAYOFYEAR FROM d)"
    expression = {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}
    assert _export_weekday_dimension(expression, OssieDialect.POSTGRES) == sql


def test_postgres_weekday_dialect_selection():
    sql = "EXTRACT(DAYOFWEEK FROM d)"
    expr = {
        "sql": sql,
        "nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "wrong_column"}],
    }
    assert _export_weekday_dimension(expr, OssieDialect.POSTGRES) == "EXTRACT(ISODOW FROM d)"
    expr["nonportable_dialects"].append({"dialect": "POSTGRES", "expression": "EXTRACT(DOW FROM d)"})
    assert _export_weekday_dimension(expr, OssieDialect.POSTGRES) == "EXTRACT(DOW FROM d)"


@pytest.mark.parametrize("tag", ["OSSIE_SQL_2026", "ossie_sql_2026"])
@pytest.mark.parametrize("part", ["DAYOFWEEK", "DAYOFYEAR"])
def test_postgres_omits_opaque_date_part_dimension(tag, part):
    expr = _multi_dialect_expr((tag, f"EXTRACT({part} FROM d)"))
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(_weekday_document(expr))
    assert [d.name for d in result.output.semantic_models[0].dimensions] == ["d"]
    assert ConverterIssue(ConverterIssueType.UNSUPPORTED_FIELD_EXPRESSION, "weekday") in result.issues


def _weekday_document(expression):
    return OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "calendar",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "d", "datatype": "Date", "dimension": {}, "expression": {"sql": "d"}},
            {"name": "weekday", "datatype": "Integer", "dimension": {}, "expression": expression},
        ]}],
    })


def _export_weekday_dimension(expression, dialect):
    document = _weekday_document(expression)
    model = OssieToMSIConverter(dialect=dialect).convert(document).output.semantic_models[0]
    return next(d.expr for d in model.dimensions if d.name == "weekday")


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("YEAR(d)", "EXTRACT(YEAR FROM d)"),
        ("quarter(d)", "EXTRACT(QUARTER FROM d)"),
        ("Month(d)", "EXTRACT(MONTH FROM d)"),
        ("DAY(d)", "EXTRACT(DAY FROM d)"),
        ("DAYOFYEAR(d)", "EXTRACT(DOY FROM d)"),
        ("HOUR(d)", "EXTRACT(HOUR FROM d)"),
        ("MINUTE(d)", "EXTRACT(MINUTE FROM d)"),
        ("SECOND(d)", "FLOOR(EXTRACT(SECOND FROM d))"),
        ("YEAR(COALESCE(d, d)) + MONTH(d)", "EXTRACT(YEAR FROM COALESCE(d, d)) + EXTRACT(MONTH FROM d)"),
        ("SECOND(d) + EXTRACT(DAYOFWEEK FROM d)", "FLOOR(EXTRACT(SECOND FROM d)) + EXTRACT(ISODOW FROM d)"),
        ("EXTRACT(DAYOFWEEK FROM d) + DAYOFYEAR(DATEADD(day, 1, d))",
         "EXTRACT(ISODOW FROM d) + EXTRACT(DOY FROM CAST(((1) * INTERVAL '1 DAY' + (d)) AS DATE))"),
        ("YEAR(/* keep */ d)", "EXTRACT(YEAR FROM /* keep */ d)"),
        ("vendor.year(d)", "vendor.year(d)"),
        ('"YEAR"(d)', '"YEAR"(d)'),
        ("'YEAR(d)'", "'YEAR(d)'"),
        ("YEAR(d, d)", "YEAR(d, d)"),
        ("YEAR()", "YEAR()"),
    ],
)
def test_postgres_direct_extraction(sql, expected):
    assert _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES) == expected
    assert _export_weekday_dimension({"sql": sql}, OssieDialect.ANSI_SQL) == sql


@pytest.mark.parametrize("dialect", ["POSTGRES", "ANSI_SQL"])
def test_postgres_direct_extraction_preserves_warehouse_sql(dialect):
    expr = {"nonportable_dialects": [{"dialect": dialect, "expression": "YEAR(d)"}]}
    if dialect == "POSTGRES":
        expr["sql"] = "MONTH(d)"
    assert _export_weekday_dimension(expr, OssieDialect.POSTGRES) == "YEAR(d)"


@pytest.mark.parametrize(("sql", "expected"), [
    ("MAX(SECOND(events.d))", "FLOOR(EXTRACT(SECOND FROM d))"),
    ("MIN(DAYOFYEAR(events.d))", "EXTRACT(DOY FROM d)"),
    ("MAX(YEAR(DATEADD('month', 1, events.d)))", "EXTRACT(YEAR FROM d + INTERVAL '1 MONTH')"),
    ("MIN(MONTH(DATEADD(months, 2, events.d)))", "EXTRACT(MONTH FROM d + INTERVAL '2 MONTH')"),
    ("MAX(YEAR(DATEADD(day, 1, events.d)))", "EXTRACT(YEAR FROM CAST(((1) * INTERVAL '1 DAY' + (d)) AS DATE))"),
])
def test_postgres_direct_extraction_in_metric(sql, expected):
    metric = OssieMetric(name="date_part", expression=OssieExpression(sql=sql))
    doc = _weekday_document({"sql": "d"}).model_copy(update={"metrics": [metric]})
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    assert [m.type_params.expr for m in result.output.metrics] == [expected]


@pytest.mark.parametrize(("condition", "expected"), [
    ("d >= DATEADD(day, -30, d)", "d >= CAST(((-30) * INTERVAL '1 DAY' + (d)) AS DATE)"),
    ("DATEDIFF(day, d, d) >= 0", "(CAST(d AS DATE) - CAST(d AS DATE)) >= 0"),
    ("ROUND(DATEDIFF(day, d, d), 1) >= 0", "ROUND(CAST((CAST(d AS DATE) - CAST(d AS DATE)) AS DECIMAL), 1) >= 0"),
])
def test_postgres_weekday_with_unit_first_date_arithmetic(condition, expected):
    predicate = f"EXTRACT(DAYOFWEEK FROM d) IN (6, 7) AND {condition}"
    doc = _weekday_document({"sql": "d"})
    metric = OssieMetric(
        name="weekend_recent",
        expression=OssieExpression(sql=f"SUM(CASE WHEN {predicate} THEN 1 ELSE 0 END)"),
    )
    doc = doc.model_copy(update={"metrics": [metric]})
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    assert [metric.name for metric in result.output.metrics] == ["weekend_recent"]
    assert result.output.metrics[0].type_params.expr == f"EXTRACT(ISODOW FROM d) IN (6, 7) AND {expected}"
    assert not any(issue.issue_type == ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION for issue in result.issues)


@pytest.mark.parametrize("unit", ["year", "quarter", "month", "week", "hour", "minute", "second"])
@pytest.mark.parametrize(("part", "expected"), [("DAYOFWEEK", "ISODOW"), ("DAYOFYEAR", "DOY")])
def test_date_part_with_calendar_difference_keeps_the_metric(unit, part, expected):
    sql = (
        f"SUM(CASE WHEN EXTRACT({part} FROM d) = 7 "
        f"AND DATEDIFF({unit}, d, DATEADD(day, 1, d)) > 0 THEN 1 ELSE 0 END)"
    )
    metric = OssieMetric(name="boundary", expression=OssieExpression(sql=sql))
    doc = _weekday_document({"sql": "d"}).model_copy(update={"metrics": [metric]})
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    assert [m.name for m in result.output.metrics] == ["boundary"]
    condition = result.output.metrics[0].type_params.expr
    assert f"EXTRACT({expected} FROM d)" in condition
    if unit == "week":
        assert condition.count("DATE_TRUNC('WEEK',") == 2
    if unit in ("year", "quarter", "month"):
        assert condition.count(f"EXTRACT({unit.upper()} FROM") == 2


@pytest.mark.parametrize(("part", "expected"), [("DAYOFWEEK", "ISODOW"), ("DAYOFYEAR", "DOY")])
def test_postgres_date_part_in_aggregate_input(part, expected):
    document = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "calendar",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "d", "datatype": "Date", "dimension": {}, "expression": {"sql": "d"}},
        ]}],
        "metrics": [{"name": "max_part", "expression": {"sql": f"MAX(EXTRACT({part} FROM events.d))"}}],
    })
    manifest = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(document).output
    assert manifest.metrics[0].type_params.expr == f"EXTRACT({expected} FROM d)"


@pytest.mark.parametrize("upper", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_key_roles_keep_field_names_and_source_expressions(upper: bool, reverse: bool) -> None:
    def key(name: str) -> str:
        return name.upper() if upper else name

    orders = _ossie_dataset(
        "orders", fields=[_ossie_field("order_id"), _ossie_field("customer_id", "buyer_id")],
        primary_key=[key("order_id")],
    )
    customers = _ossie_dataset(
        "customers", fields=[_ossie_field("customer_id", "id"), _ossie_field("customer_code", "code")],
        primary_key=[key("customer_id")], unique_keys=[[key("customer_code")]],
    )
    source, target = ("customers", "orders") if reverse else ("orders", "customers")
    rel = _ossie_relationship("buyer", source, target, [key("customer_id")], [key("customer_id")])
    if reverse:
        rel = rel.model_copy(update={"cardinality": OssieCardinality.ONE_TO_MANY})
    doc = _ossie_doc(datasets=[orders, customers], relationships=[rel])
    result = OssieToMSIConverter().convert(doc)
    assert result.issues == []
    manifest = result.output
    entities = {
        sm.name: [(e.name, e.type.value, e.expr) for e in sm.entities]
        for sm in manifest.semantic_models
    }
    assert entities == {
        "orders": [("order_id", "primary", None), ("customer_id", "foreign", "buyer_id")],
        "customers": [("customer_id", "primary", "id"), ("customer_code", "unique", "code")],
    }
    [back] = MSIToOssieConverter().convert(manifest).output.relationships
    assert (back.from_dataset, back.to) == ("orders", "customers")
    assert back.from_columns == back.to_columns == ["customer_id"]


def test_shared_entity_reports_only_additional_relationships() -> None:
    doc = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("customer_id", "buyer_id")]),
            _ossie_dataset("customer", fields=[_ossie_field("customer_id", "id")], primary_key=["customer_id"]),
            _ossie_dataset("archive", fields=[_ossie_field("customer_id", "old_id")], primary_key=["customer_id"]),
        ],
        relationships=[_ossie_relationship("buyer", "orders", "customer", ["customer_id"], ["customer_id"])],
    )
    result = OssieToMSIConverter().convert(doc)
    [issue] = result.issues
    assert issue.issue_type == ConverterIssueType.IMPLICIT_ENTITY_RELATIONSHIP
    assert issue.element_name == (
        "entity 'customer_id' (archive.customer_id = orders.customer_id, archive.customer_id = customer.customer_id)"
    )
    assert [sm.entities[0].expr for sm in result.output.semantic_models] == ["buyer_id", "id", "old_id"]
    returned = MSIToOssieConverter().convert(result.output).output
    assert {(r.from_dataset, r.to) for r in returned.relationships or []} == {
        ("orders", "customer"), ("orders", "archive"), ("archive", "customer")
    }


def test_shared_foreign_entities_and_declared_reverse_links_are_quiet() -> None:
    reverse = _ossie_relationship("buyer", "customer", "orders", ["customer_id"], ["CUSTOMER_ID"])
    reverse = reverse.model_copy(update={"cardinality": OssieCardinality.ONE_TO_MANY})
    doc = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("CUSTOMER_ID")]),
            _ossie_dataset("returns", fields=[_ossie_field("customer_id")]),
            _ossie_dataset("customer", fields=[_ossie_field("customer_id")], unique_keys=[["customer_id"]]),
        ],
        relationships=[
            reverse,
            _ossie_relationship("refund", "returns", "customer", ["customer_id"], ["customer_id"]),
        ],
    )
    assert OssieToMSIConverter().convert(doc).issues == []


def test_shared_entity_does_not_match_a_different_key_on_the_same_pair() -> None:
    doc = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("id"), _ossie_field("customer_id")], primary_key=["id"]),
            _ossie_dataset("customer", fields=[_ossie_field("ID"), _ossie_field("customer_id")],
                           primary_key=["ID"], unique_keys=[["customer_id"]]),
        ],
        relationships=[_ossie_relationship("buyer", "orders", "customer", ["customer_id"], ["customer_id"])],
    )
    result = OssieToMSIConverter().convert(doc)
    assert [issue.element_name for issue in result.issues] == ["entity 'id' (customer.ID = orders.id)"]


def test_composite_relationship_only_covers_the_declared_column_pairs() -> None:
    keys = ["tenant_id", "region"]
    doc = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field(k) for k in keys]),
            _ossie_dataset("tenant", fields=[_ossie_field(k) for k in keys], primary_key=["tenant_id"]),
            _ossie_dataset("archive", fields=[_ossie_field("tenant_id")], primary_key=["tenant_id"]),
        ],
        relationships=[_ossie_relationship("tenant_region", "orders", "tenant", keys, keys)],
    )
    result = OssieToMSIConverter().convert(doc)
    assert [i.element_name for i in result.issues if i.issue_type == ConverterIssueType.IMPLICIT_ENTITY_RELATIONSHIP] == [
        "entity 'tenant_id' (archive.tenant_id = orders.tenant_id, archive.tenant_id = tenant.tenant_id)"
    ]


def test_many_shared_keys_produce_one_bounded_warning_per_entity() -> None:
    doc = _ossie_doc(datasets=[
        _ossie_dataset(f"table_{i}", fields=[_ossie_field("id")], primary_key=["id"])
        for i in range(30)
    ])
    result = OssieToMSIConverter().convert(doc)
    [issue] = result.issues
    assert issue.issue_type == ConverterIssueType.IMPLICIT_ENTITY_RELATIONSHIP
    assert "table_0.id" in issue.element_name
    assert "432 more" in issue.element_name
    assert len(MSIToOssieConverter().convert(result.output).output.relationships) == 435


def _postgres_division_field(sql, dialect=OssieDialect.POSTGRES, override=None):
    expression = {"sql": sql}
    if override is not None:
        expression["nonportable_dialects"] = [{"dialect": "POSTGRES", "expression": override}]
    document = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "sample",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "result", "datatype": "Decimal", "dimension": {}, "expression": expression},
        ]}],
    })
    model = OssieToMSIConverter(dialect=dialect).convert(document).output.semantic_models[0]
    return model.dimensions[0].expr


@pytest.mark.parametrize(("sql", "expected"), [
    ("x / y", "x * CAST(1 AS NUMERIC) / y"),
    ("ROUND(x / y, 0)", "ROUND(CAST(x * CAST(1 AS NUMERIC) / y AS NUMERIC), 0)"),
    ("x / (y / z)", "x * CAST(1 AS NUMERIC) / (y * CAST(1 AS NUMERIC) / z)"),
    ("x / y / z", "x * CAST(1 AS NUMERIC) / y * CAST(1 AS NUMERIC) / z"),
    ("x /* / */ / NULLIF(y, 0)", "x /* / */ * CAST(1 AS NUMERIC) / NULLIF(y, 0)"),
    ("'a/b'", "'a/b'"),
    ('"a/b"', '"a/b"'),
    ("x % y", "x % y"),
])
def test_postgres_portable_true_division(sql, expected):
    assert _postgres_division_field(sql) == expected
    assert _postgres_division_field(sql, override=sql) == sql
    assert _postgres_division_field(sql, OssieDialect.SNOWFLAKE) == sql


def test_postgres_division_in_ratio_inputs_preserves_ratio():
    expr = OssieExpression(sql="SUM(orders.amount / 2) / NULLIF(SUM(orders.amount), 0)")
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(_doc_with_metric_expression(expr))
    numerator, denominator, ratio = result.output.metrics
    assert numerator.type_params.expr == "amount * CAST(1 AS NUMERIC) / 2"
    assert denominator.type_params.expr == "amount"
    assert ratio.type == MetricType.RATIO


def test_postgres_division_in_a_rounded_ratio_input():
    expr = OssieExpression(sql="SUM(ROUND(orders.amount / 2, 1)) / SUM(orders.amount)")
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(_doc_with_metric_expression(expr))
    numerator, denominator, ratio = result.output.metrics
    assert numerator.type_params.expr == "ROUND(CAST(amount * CAST(1 AS NUMERIC) / 2 AS DECIMAL), 1)"
    assert denominator.type_params.expr == "amount"
    assert ratio.type == MetricType.RATIO


def test_postgres_division_preserves_nested_ratio_metrics():
    expr = OssieExpression(sql="(SUM(orders.amount) / COUNT(orders.amount)) / SUM(orders.amount)")
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(_doc_with_metric_expression(expr))
    assert [metric.type for metric in result.output.metrics] == [
        MetricType.SIMPLE, MetricType.SIMPLE, MetricType.RATIO, MetricType.SIMPLE, MetricType.RATIO
    ]


def test_postgres_division_in_expanded_field():
    field = OssieField(name="rate", expression=OssieExpression(sql="x / y"))
    doc = _ossie_doc(
        datasets=[_ossie_dataset("orders", fields=[field])],
        metrics=[OssieMetric(name="average", expression=OssieExpression(sql="AVG(orders.rate)"))],
    )
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    assert result.output.metrics[0].type_params.expr == "(x * CAST(1 AS DECIMAL(38, 0)) / y)"


class TestJoinedFilterConditions:
    """Conditions on a related dataset become MetricFlow filters through the relationship's entity."""

    @staticmethod
    def _doc(
        expression: str,
        *,
        with_relationship: bool = True,
        primary_entity: Optional[str] = "order",
        second_relationship: bool = False,
    ):
        dbt_data: dict = {"defaults": {"agg_time_dimension": "ordered_at"}}
        if primary_entity:
            dbt_data["primary_entity"] = primary_entity
        orders = _ossie_dataset(
            "orders",
            fields=[
                _ossie_field("customer_id"),
                _ossie_field("ordered_at", is_time=True),
                _ossie_field("channel"),
                _ossie_field("amount"),
            ],
            nonportable_extensions=[OssieNonportableExtension(vendor_name="DBT", data=dbt_data)],
        )
        customers = _ossie_dataset(
            "customers",
            fields=[
                _ossie_field("customer_id"),
                _ossie_field("region", "region_code"),
                _ossie_field("first_order_on", is_time=True),
            ],
            primary_key=["customer_id"],
            nonportable_extensions=[],
        )
        relationships = (
            [_ossie_relationship("orders_customers", "orders", "customers", ["customer_id"], ["customer_id"])]
            if with_relationship
            else []
        )
        if second_relationship:
            relationships.append(
                _ossie_relationship("orders_sellers", "orders", "customers", ["channel"], ["customer_id"])
            )
        relationships = relationships or None
        return _ossie_doc(
            datasets=[orders, customers],
            metrics=[_ossie_metric("filtered_revenue", expression)],
            relationships=relationships,
        )

    @staticmethod
    def _converted(doc: OssieSemanticModel):
        result = OssieToMSIConverter().convert(doc)
        metric = next((m for m in result.output.metrics if m.name == "filtered_revenue"), None)
        return result, metric

    @pytest.mark.parametrize("count", [1, 10, 11, 12])
    def test_related_filter_preserves_literal_and_column_boundaries(self, count):
        values = ["ossie_ref_0"] if count == 1 else [f"region_{i}" for i in range(count)]
        condition = " OR ".join(f"customers.region = '{v}'" for v in values)
        result, metric = self._converted(self._doc(f"SUM(CASE WHEN {condition} THEN orders.amount END)"))
        assert metric is not None
        expected = " OR ".join("{{ Dimension('customer_id__region') }} = '%s'" % v for v in values)
        assert [f.where_sql_template for f in metric.filter.where_filters] == [expected]
        assert [i.issue_type for i in result.issues] == [ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS]

    @pytest.mark.parametrize(
        ("dialect", "function"),
        [
            (OssieDialect.ANSI_SQL, "DATE_TRUNC"),
            (OssieDialect.POSTGRES, "DATE_TRUNC"),
            (OssieDialect.POSTGRES, "DATE_PART"),
            (OssieDialect.TRINO, "DATE_TRUNC"),
            (OssieDialect.DUCKDB, "DATE_DIFF"),
        ],
    )
    def test_related_column_used_as_a_date_unit_stays_a_reference(self, dialect, function):
        # SQLGlot quotes a keyword in this position, which would break the Jinja reference.
        end = ", CURRENT_DATE" if function == "DATE_DIFF" else ""
        sql = f"{function}(customers.region, customers.first_order_on{end}) IS NULL"
        doc = self._doc("SUM(orders.amount)")
        expression = _multi_dialect_expr((dialect, f"SUM(CASE WHEN {sql} THEN orders.amount END)"))
        doc = doc.model_copy(update={"metrics": [doc.metrics[0].model_copy(update={"expression": expression})]})
        result = OssieToMSIConverter(dialect=dialect).convert(doc)
        assert [f.where_sql_template for f in result.output.metrics[0].filter.where_filters] == [
            f"{function}({{{{ Dimension('customer_id__region') }}}}, "
            f"{{{{ TimeDimension('customer_id__first_order_on', 'day') }}}}{end}) IS NULL"
        ]

    @pytest.mark.parametrize("name", ["month", "year", "day", "hour"])
    def test_postgres_date_part_preserves_a_grain_named_operand(self, name):
        # The filter name check needs the column before MetricFlow can interpret
        # a trailing time grain. Older parsers turned it into a fixed unit.
        tree = sqlglot.parse_one(
            f"DATE_PART(customers.{name}, customers.first_order_on)", read="postgres"
        )
        columns = {(c.table, c.name) for c in tree.find_all(sqlglot.exp.Column)}
        assert columns == {("customers", name), ("customers", "first_order_on")}

    @pytest.mark.parametrize("name", ["month", "year", "day", "hour"])
    def test_postgres_date_part_applies_the_same_filter_policy_as_a_direct_reference(self, name):
        # A unit column must reach the same dimension checks as a plain filter.
        # In particular, a rejected grain name must not escape as a literal.
        def convert(condition):
            doc = self._doc("SUM(orders.amount)")
            doc.datasets[1].fields.append(_ossie_field(name, datatype=OssieDataType.STRING))
            sql = f"SUM(CASE WHEN {condition} THEN orders.amount END)"
            expr = _multi_dialect_expr((OssieDialect.POSTGRES, sql))
            model = doc.model_copy(update={"metrics": [doc.metrics[0].model_copy(update={"expression": expr})]})
            return OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(model)

        direct = convert(f"customers.{name} IS NULL")
        result = convert(f"DATE_PART(customers.{name}, customers.first_order_on) = 1")
        if not direct.output.metrics:
            assert not result.output.metrics
            assert result.issues == direct.issues
            assert [issue.issue_type.value for issue in result.issues] == ["FILTER_DIMENSION_NAME_CONFLICT"]
            return

        dimension = direct.output.metrics[0].filter.where_filters[0].where_sql_template.removesuffix(" IS NULL")
        date = "{{ TimeDimension('customer_id__first_order_on', 'day') }}"
        assert [f.where_sql_template for f in result.output.metrics[0].filter.where_filters] == [
            f"DATE_PART({dimension}, {date}) = 1"
        ]

    @pytest.mark.parametrize("name", ["doy", "calendar_month"])
    def test_postgres_date_part_distinguishes_a_unit_column_from_a_literal(self, name) -> None:
        doc = self._doc("SUM(orders.amount)")
        doc.datasets[1].fields.append(_ossie_field(name, datatype=OssieDataType.STRING))
        sql = (
            f"SUM(CASE WHEN DATE_PART(customers.{name}, customers.first_order_on) = 78 "
            "AND DATE_PART('doy', customers.first_order_on) = 78 THEN orders.amount END)"
        )
        expression = _multi_dialect_expr((OssieDialect.POSTGRES, sql))
        doc = doc.model_copy(update={"metrics": [doc.metrics[0].model_copy(update={"expression": expression})]})
        result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
        date = "{{ TimeDimension('customer_id__first_order_on', 'day') }}"
        assert [f.where_sql_template for f in result.output.metrics[0].filter.where_filters] == [
            "DATE_PART({{ Dimension('customer_id__%s') }}, " % name + date + ") = 78",
            f"DATE_PART('doy', {date}) = 78",
        ]

    def test_condition_on_a_related_dataset_becomes_a_filter(self) -> None:
        _, metric = self._converted(
            self._doc(
                "SUM(CASE WHEN (customers.region = 'EMEA') AND (orders.channel = 'web') THEN orders.amount END)"
            )
        )

        assert metric is not None
        assert metric.type_params.metric_aggregation_params.semantic_model == "orders"
        assert metric.type_params.expr == "CASE WHEN channel = 'web' THEN amount END"
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }} = 'EMEA'"
        ]

    def test_filtered_count_keeps_zero_for_an_empty_total(self) -> None:
        result, metric = self._converted(
            self._doc("COUNT(CASE WHEN customers.region = 'missing' THEN orders.amount END)")
        )

        assert metric.type_params.fill_nulls_with == 0
        assert metric.filter is not None
        assert [i.issue_type for i in result.issues] == [ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS]

    def test_condition_on_a_related_dataset_reports_the_group_loss(self) -> None:
        # A grouped COUNT keeps groups with no EMEA order (0) in the source; the MetricFlow filter leaves them out.
        result, metric = self._converted(
            self._doc("COUNT(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        )

        assert metric is not None
        assert metric.filter is not None
        assert [i for i in result.issues if i.element_name == "filtered_revenue"] == [
            ConverterIssue(ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS, "filtered_revenue")
        ]

    @pytest.mark.parametrize(
        ("condition", "expr"),
        [
            ("customers.region = 'EMEA'", "customer_id"),
            (
                "(customers.region = 'EMEA') AND (orders.channel = 'web')",
                "CASE WHEN channel = 'web' THEN customer_id END",
            ),
        ],
    )
    def test_count_distinct_with_a_related_condition_becomes_a_filter(self, condition: str, expr: str) -> None:
        # sqlglot holds the CASE of COUNT(DISTINCT CASE ...) inside a Distinct node.
        result, metric = self._converted(
            self._doc(f"COUNT(DISTINCT CASE WHEN {condition} THEN orders.customer_id END)")
        )

        assert metric is not None
        assert metric.type_params.metric_aggregation_params.agg == AggregationType.COUNT_DISTINCT
        assert metric.type_params.expr == expr
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }} = 'EMEA'"
        ]
        assert [i for i in result.issues if i.element_name == "filtered_revenue"] == [
            ConverterIssue(ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS, "filtered_revenue")
        ]

    def test_count_distinct_over_two_arguments_with_a_related_condition_is_still_dropped(self) -> None:
        # MetricFlow's COUNT_DISTINCT takes one expression.
        result, metric = self._converted(
            self._doc("COUNT(DISTINCT CASE WHEN customers.region = 'EMEA' THEN orders.customer_id END, orders.channel)")
        )

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    @pytest.mark.parametrize("agg", ["SUM", "AVG", "MAX"])
    def test_other_distinct_aggregates_with_a_related_condition_are_still_dropped(self, agg: str) -> None:
        # The split reads any one-expression DISTINCT, but MetricFlow has no distinct form of these aggregations.
        result, metric = self._converted(
            self._doc(f"{agg}(DISTINCT CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        )

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_ratio_with_a_related_condition_reports_the_group_loss_once(self) -> None:
        result, metric = self._converted(
            self._doc(
                "(SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END))"
                " / NULLIF(COUNT(CASE WHEN customers.region = 'EMEA' THEN orders.customer_id END), 0)"
            )
        )

        assert metric is not None
        assert [i.issue_type for i in result.issues] == [ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS]
        assert result.issues[0].element_name == "filtered_revenue"

    def test_condition_on_the_own_dataset_reports_nothing(self) -> None:
        # It stays in the CASE, which keeps every group as the source does.
        result, metric = self._converted(self._doc("SUM(CASE WHEN orders.channel = 'web' THEN orders.amount END)"))

        assert metric is not None
        assert metric.filter is None
        assert not [i for i in result.issues if i.issue_type is ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS]

    @pytest.mark.parametrize("name", [grain.value for grain in TimeGranularity] + ["Year", "MONTH"])
    @pytest.mark.parametrize("is_time", [False, True])
    def test_filter_dimension_named_like_a_time_grain(self, name: str, is_time: bool) -> None:
        doc = self._doc(f"SUM(CASE WHEN customers.{name} IS NOT NULL THEN orders.amount END)")
        doc.datasets[1].fields.append(_ossie_field(name, is_time=is_time))

        result, metric = self._converted(doc)

        assert metric is None
        assert result.issues == [ConverterIssue(ConverterIssueType.FILTER_DIMENSION_NAME_CONFLICT, "filtered_revenue")]

    @pytest.mark.parametrize("name", ["fiscal_year", "days", "day_code"])
    def test_filter_dimension_containing_a_time_grain_keeps_its_reference(self, name: str) -> None:
        doc = self._doc(f"SUM(CASE WHEN customers.{name} = 'year' THEN orders.amount END)")
        doc.datasets[1].fields.append(_ossie_field(name))

        _, metric = self._converted(doc)

        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__%s') }} = 'year'" % name
        ]

    def test_local_time_grain_name_conflicts_only_when_moved_into_a_filter(self) -> None:
        def convert(operator: str):
            doc = self._doc(
                f"SUM(CASE WHEN orders.year = 2024 {operator} customers.region = 'EMEA' THEN orders.amount END)"
            )
            doc.datasets[0].fields.append(_ossie_field("year"))
            return self._converted(doc)

        # AND leaves the local condition in SQL. OR needs a reference to order__year.
        _, metric = convert("AND")
        assert metric.type_params.expr == "CASE WHEN year = 2024 THEN amount END"
        result, metric = convert("OR")
        assert metric is None
        assert result.issues == [ConverterIssue(ConverterIssueType.FILTER_DIMENSION_NAME_CONFLICT, "filtered_revenue")]

    def test_aggregation_time_named_like_a_time_grain_still_uses_metric_time(self) -> None:
        doc = self._doc("SUM(CASE WHEN orders.day >= customers.first_order_on THEN orders.amount END)")
        orders = doc.datasets[0]
        orders.fields.append(_ossie_field("day", is_time=True))
        orders.nonportable_extensions[0].data["defaults"]["agg_time_dimension"] = "day"

        _, metric = self._converted(doc)

        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ TimeDimension('metric_time', 'day') }} >= {{ TimeDimension('customer_id__first_order_on', 'day') }}"
        ]

    def test_filter_name_conflict_drops_the_whole_ratio_without_leaking_helpers(self) -> None:
        doc = self._doc(
            "SUM(orders.amount) / NULLIF(COUNT(DISTINCT CASE WHEN customers.month = 1 THEN orders.customer_id END), 0)"
        )
        doc.datasets[1].fields.append(_ossie_field("month"))
        doc.metrics.append(_ossie_metric("total", "SUM(orders.amount)"))

        result, _ = self._converted(doc)

        assert [m.name for m in result.output.metrics] == ["total"]
        assert result.issues == [ConverterIssue(ConverterIssueType.FILTER_DIMENSION_NAME_CONFLICT, "filtered_revenue")]

    def test_bare_condition_and_related_time_dimension(self) -> None:
        _, metric = self._converted(
            self._doc(
                "SUM(CASE WHEN (customers.region) AND (orders.ordered_at >= customers.first_order_on)"
                " THEN orders.amount END)"
            )
        )

        assert metric is not None
        assert metric.type_params.expr == "amount"
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }}",
            "{{ TimeDimension('metric_time', 'day') }} >= {{ TimeDimension('customer_id__first_order_on', 'day') }}",
        ]

    def test_own_column_compared_with_a_related_one_uses_the_primary_entity(self) -> None:
        result, metric = self._converted(
            self._doc("SUM(CASE WHEN orders.channel = customers.region THEN orders.amount END)")
        )

        assert metric is not None
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('order__channel') }} = {{ Dimension('customer_id__region') }}"
        ]
        orders = next(sm for sm in result.output.semantic_models if sm.name == "orders")
        assert orders.primary_entity == "order"

    @pytest.mark.parametrize("one_to_one,unique", [(False, False), (False, True), (True, False)])
    def test_joined_filter_accepts_the_reverse_declaration(self, one_to_one: bool, unique: bool) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' AND orders.amount > 20 THEN orders.amount END)")
        orders, customers = doc.datasets
        if one_to_one:
            orders = orders.model_copy(update={"unique_keys": [["customer_id"]]})
        if unique:
            customers = customers.model_copy(update={"primary_key": None, "unique_keys": [["customer_id"]]})
        reverse = _ossie_relationship("buyer", "customers", "orders", ["CUSTOMER_ID"], ["customer_id"])
        cardinality = OssieCardinality.ONE_TO_ONE if one_to_one else OssieCardinality.ONE_TO_MANY
        doc = doc.model_copy(update={
            "datasets": [orders, customers],
            "relationships": [reverse.model_copy(update={"cardinality": cardinality})],
        })

        result, metric = self._converted(doc)

        assert metric is not None
        assert metric.type_params.expr == "CASE WHEN amount > 20 THEN amount END"
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }} = 'EMEA'"
        ]
        assert ConverterIssue(ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS, "filtered_revenue") in result.issues
        assert doc.relationships[0].from_dataset == "customers"
        assert doc.relationships[0].cardinality is cardinality

    def test_forward_one_to_many_is_not_a_filter_path_even_with_two_key_entities(self) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        orders, customers = doc.datasets
        orders = orders.model_copy(update={"unique_keys": [["customer_id"]]})
        rel = doc.relationships[0].model_copy(update={"cardinality": OssieCardinality.ONE_TO_MANY})
        doc = doc.model_copy(update={"datasets": [orders, customers], "relationships": [rel]})

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_reverse_one_to_one_requires_a_key_even_when_another_join_exports_the_entity(self) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        reverse = _ossie_relationship("buyer", "customers", "orders", ["customer_id"], ["customer_id"])
        # The archive join exports orders.customer_id as a foreign entity, not a key.
        archive = _ossie_dataset("archive", fields=[_ossie_field("id")], primary_key=["id"])
        other = _ossie_relationship("archived", "orders", "archive", ["customer_id"], ["id"])
        doc = doc.model_copy(update={
            "datasets": [*doc.datasets, archive],
            "relationships": [reverse.model_copy(update={"cardinality": OssieCardinality.ONE_TO_ONE}), other],
        })

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_reverse_filter_rejects_a_second_owner_of_the_same_entity(self) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        reverse = _ossie_relationship("buyer", "customers", "orders", ["customer_id"], ["customer_id"])
        archive = _ossie_dataset(
            "archive", fields=[_ossie_field("CUSTOMER_ID"), _ossie_field("region")], primary_key=["CUSTOMER_ID"],
        )
        doc = doc.model_copy(update={
            "datasets": [*doc.datasets, archive],
            "relationships": [reverse.model_copy(update={"cardinality": OssieCardinality.ONE_TO_MANY})],
        })

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    @pytest.mark.parametrize("reverse_first", [False, True])
    def test_two_join_paths_in_opposite_directions_are_ambiguous(self, reverse_first: bool) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        orders, customers = doc.datasets
        orders = orders.model_copy(update={"fields": [*orders.fields, _ossie_field("seller_id")]})
        customers = customers.model_copy(update={
            "fields": [*customers.fields, _ossie_field("seller_id")], "unique_keys": [["seller_id"]],
        })
        seller = _ossie_relationship("seller", "customers", "orders", ["seller_id"], ["seller_id"])
        seller = seller.model_copy(update={"cardinality": OssieCardinality.ONE_TO_MANY})
        buyer = doc.relationships[0]
        doc = doc.model_copy(update={
            "datasets": [orders, customers],
            "relationships": [seller, buyer] if reverse_first else [buyer, seller],
        })

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    @pytest.mark.parametrize("cardinality", [None, OssieCardinality.MANY_TO_ONE, OssieCardinality.ONE_TO_ONE])
    def test_reverse_join_requires_a_traversable_path_and_an_exported_entity(self, cardinality) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        # orders.customer_id is neither a key nor a foreign entity for these declarations.
        rel = _ossie_relationship("buyer", "customers", "orders", ["customer_id"], ["customer_id"])
        doc = doc.model_copy(update={"relationships": [rel.model_copy(update={"cardinality": cardinality})]})

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize(
        "dataset, field",
        [("orders", "customer_id"), ("customers", "customer_id"), ("customers", "region"), ("orders", "channel")],
    )
    def test_joined_filter_needs_exported_fields(self, reverse: bool, dataset: str, field: str) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = orders.channel THEN orders.amount END)")
        datasets = []
        for ds in doc.datasets:
            if ds.name == dataset:
                fields = [
                    f.model_copy(update={"expression": _multi_dialect_expr(("OSSIE_SQL_2026", f.name))})
                    if f.name == field else f for f in ds.fields
                ]
                ds = ds.model_copy(update={"fields": fields})
            datasets.append(ds)
        relationship = doc.relationships[0]
        if reverse:
            relationship = relationship.model_copy(update={
                "from_dataset": "customers", "to": "orders", "cardinality": OssieCardinality.ONE_TO_MANY,
            })
        doc = doc.model_copy(update={
            "datasets": datasets,
            "relationships": [relationship],
            "metrics": [*doc.metrics, _ossie_metric("total", "SUM(orders.amount)")],
        })

        result, metric = self._converted(doc)

        assert metric is None
        assert [m.name for m in result.output.metrics] == ["total"]
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_FIELD_EXPRESSION, field) in result.issues
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues
        if field == "customer_id":
            assert ConverterIssue(ConverterIssueType.MISSING_RELATIONSHIP_ENTITY, relationship.name) in result.issues

    def test_skipped_time_dimension_drops_the_ratio_without_leaving_helpers(self) -> None:
        doc = self._doc(
            "SUM(CASE WHEN customers.first_order_on IS NOT NULL THEN orders.amount END) / SUM(orders.amount)"
        )
        orders, customers = doc.datasets
        time = customers.fields[2].model_copy(update={
            "expression": _multi_dialect_expr(("OSSIE_SQL_2026", "first_order_on")),
        })
        customers = customers.model_copy(update={"fields": [*customers.fields[:2], time]})
        result, metric = self._converted(doc.model_copy(update={"datasets": [orders, customers]}))

        assert metric is None
        assert not result.output.metrics
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_related_dataset_without_a_relationship_is_still_dropped(self) -> None:
        result, metric = self._converted(
            self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)", with_relationship=False)
        )

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    @pytest.mark.parametrize("condition", [
        "MAX(customers.region) = 'EMEA'",
        "COUNT(customers.region) OVER () > 0",
        "orders.channel = 'web' AND MAX(customers.region) = 'EMEA'",
        "customers.region = 'EMEA' OR COUNT(customers.region) OVER () > 0",
    ])
    def test_related_filter_rejects_unsafe_conditions(self, condition: str) -> None:
        sql = f"SUM(CASE WHEN {condition} THEN orders.amount END)"
        result, metric = self._converted(self._doc(sql))
        assert metric is None
        assert result.issues == [ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue")]

    @pytest.mark.parametrize("condition", [
        "LOWER(customers.region) IN ('emea', 'apac')",
        "REGION_CODE(customers.region) = 'EMEA'",
        "customers.region IN (SELECT MAX('EMEA'))",
        "customers.region = (SELECT MAX('EMEA') OVER ())",
    ])
    def test_related_filter_preserves_valid_conditions(self, condition: str) -> None:
        sql = f"SUM(CASE WHEN {condition} THEN orders.amount END)"
        result, metric = self._converted(self._doc(sql))
        assert metric is not None
        expected = condition.replace("customers.region", "{{ Dimension('customer_id__region') }}")
        assert metric.filter.where_filters[0].where_sql_template == expected
        assert [i.issue_type for i in result.issues] == [ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS]

    def test_own_column_in_a_joined_condition_without_a_primary_entity_is_still_dropped(self) -> None:
        result, metric = self._converted(
            self._doc(
                "SUM(CASE WHEN orders.channel = customers.region THEN orders.amount END)", primary_entity=None
            )
        )

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    @pytest.mark.parametrize(
        "relationship",
        [
            # customers gets the entity id, not customer_id, so MetricFlow cannot resolve customer_id__region.
            _ossie_relationship("orders_customers", "orders", "customers", ["customer_id"], ["id"]),
            # From the value's dataset to many related rows: no join MetricFlow allows through the entity.
            _ossie_relationship("orders_customers", "orders", "customers", ["customer_id"], ["customer_id"]).model_copy(
                update={"cardinality": OssieCardinality.ONE_TO_MANY}
            ),
        ],
    )
    def test_relationship_metricflow_cannot_join_through_is_still_dropped(self, relationship) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        customers = next(d for d in doc.datasets if d.name == "customers")
        customers = customers.model_copy(
            update={"fields": [*customers.fields, _ossie_field("id")], "primary_key": relationship.to_columns}
        )
        doc = doc.model_copy(
            update={
                "datasets": [customers if d.name == "customers" else d for d in doc.datasets],
                "relationships": [relationship],
            }
        )

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_key_columns_match_field_names_case_insensitively(self) -> None:
        # As in entity classification (#476): the entity is the field's name, whatever the key's case.
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        doc = doc.model_copy(
            update={
                "datasets": [
                    d.model_copy(update={"primary_key": ["CUSTOMER_ID"]}) if d.name == "customers" else d
                    for d in doc.datasets
                ],
                "relationships": [
                    _ossie_relationship("orders_customers", "orders", "customers", ["Customer_Id"], ["CUSTOMER_ID"])
                ],
            }
        )

        _, metric = self._converted(doc)

        assert metric is not None
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }} = 'EMEA'"
        ]

    @pytest.mark.parametrize("on_customers", [False, True])
    @pytest.mark.parametrize("column", ["CUSTOMER_ID", "Customer_Id", "customer_id"])
    def test_joined_filter_rejects_colliding_entity_names_even_for_an_exact_match(
        self, on_customers: bool, column: str
    ) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        datasets = []
        for dataset in doc.datasets:
            if dataset.name == "orders" or on_customers:
                dataset = dataset.model_copy(update={"fields": [*dataset.fields, _ossie_field("CUSTOMER_ID")]})
            if dataset.name == "customers":
                dataset = dataset.model_copy(update={"primary_key": [column]})
            datasets.append(dataset)
        doc = doc.model_copy(
            update={
                "datasets": datasets,
                "relationships": [_ossie_relationship("orders_customers", "orders", "customers", [column], [column])],
            }
        )

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            # customers_snapshot also keys on customer_id: import could not tell which dataset customer_id__region is.
            ({"primary_key": ["customer_id"]}, None),
            ({"unique_keys": [["customer_id"]]}, None),
            ({"primary_key": ["CUSTOMER_ID"]}, None),
            # customer_id is only a column of customers_snapshot, not a key: the reference stays unambiguous.
            ({"primary_key": ["snapshot_id"]}, "{{ Dimension('customer_id__region') }} = 'EMEA'"),
        ],
    )
    def test_entity_that_another_dataset_also_keys_on_is_dropped(self, key: dict, expected: Optional[str]) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        snapshot = _ossie_dataset(
            "customers_snapshot",
            fields=[_ossie_field("snapshot_id"), _ossie_field("customer_id"), _ossie_field("region")],
            nonportable_extensions=[],
        ).model_copy(update=key)
        doc = doc.model_copy(update={"datasets": [*doc.datasets, snapshot]})

        result, metric = self._converted(doc)

        if expected is None:
            assert metric is None
            assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues
        else:
            assert metric is not None
            assert [f.where_sql_template for f in metric.filter.where_filters] == [expected]
            again = OssieToMSIConverter().convert(MSIToOssieConverter().convert(result.output).output)
            assert [
                f.where_sql_template
                for m in again.output.metrics
                if m.name == "filtered_revenue"
                for f in m.filter.where_filters
            ] == [expected]

    @pytest.mark.parametrize("condition", ["customers.REGION = 'EMEA'", "orders.CHANNEL = customers.region"])
    def test_joined_condition_requires_the_declared_field_spelling(self, condition: str) -> None:
        doc = self._doc(f"SUM(CASE WHEN {condition} THEN orders.amount END)")

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_joined_condition_normalizes_the_main_dimension_in_the_filter_only(self) -> None:
        doc = self._doc("SUM(CASE WHEN orders.CHANNEL = customers.region THEN orders.amount END)", primary_entity="ORDER")
        orders, customers = doc.datasets
        fields = [_ossie_field("CHANNEL", "sales_channel") if f.name == "channel" else f for f in orders.fields]
        orders = orders.model_copy(update={"fields": fields})

        result, metric = self._converted(doc.model_copy(update={"datasets": [orders, customers]}))

        assert metric is not None
        assert metric.filter.where_filters[0].where_sql_template == (
            "{{ Dimension('order__channel') }} = {{ Dimension('customer_id__region') }}"
        )
        dimension = next(d for d in result.output.semantic_models[0].dimensions if d.name == "CHANNEL")
        assert dimension.expr == "sales_channel"

    def test_uppercase_entity_uses_lowercase_filter_and_preserves_both_keys(self) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        orders, customers = doc.datasets
        orders = orders.model_copy(update={"fields": [_ossie_field("CUSTOMER_ID"), *orders.fields[1:]]})
        customers = customers.model_copy(update={
            "fields": [_ossie_field("CUSTOMER_ID"), *customers.fields[1:]],
            "primary_key": ["CUSTOMER_ID"],
        })
        rel = _ossie_relationship("buyer", "orders", "customers", ["CUSTOMER_ID"], ["CUSTOMER_ID"])
        doc = doc.model_copy(update={"datasets": [orders, customers], "relationships": [rel]})

        result, metric = self._converted(doc)

        assert metric is not None
        assert metric.filter.where_filters[0].where_sql_template == "{{ Dimension('customer_id__region') }} = 'EMEA'"
        assert [sm.entities[0].name for sm in result.output.semantic_models] == ["CUSTOMER_ID", "CUSTOMER_ID"]
        returned = MSIToOssieConverter().convert(result.output).output
        _, again = self._converted(returned)
        assert again is not None
        assert again.filter == metric.filter

    @pytest.mark.parametrize("upper_dataset", ["orders", "customers"])
    def test_joined_filter_matches_unique_entity_names_across_case(self, upper_dataset: str) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        datasets = []
        for dataset in doc.datasets:
            if dataset.name == upper_dataset:
                dataset = dataset.model_copy(update={
                    "fields": [_ossie_field("CUSTOMER_ID", "buyer_id"), *dataset.fields[1:]],
                })
            datasets.append(dataset)
        doc = doc.model_copy(update={"datasets": datasets})

        result, metric = self._converted(doc)

        assert metric is not None
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }} = 'EMEA'"
        ]
        model = next(sm for sm in result.output.semantic_models if sm.name == upper_dataset)
        assert [(e.name, e.expr) for e in model.entities] == [("CUSTOMER_ID", "buyer_id")]
        returned = MSIToOssieConverter().convert(result.output).output
        assert len(returned.relationships) == 1
        _, again = self._converted(returned)
        assert again is not None
        assert again.filter == metric.filter

    @staticmethod
    def _shared_key_doc(*, from_main: bool, consent_fields: tuple = ("email_consent",)):
        # Three datasets keyed on `customer`, as dbt projects often spread a customer's attributes.
        customers = _ossie_dataset(
            "customers",
            fields=[_ossie_field("customer"), _ossie_field("city"), _ossie_field("signed_up_on", is_time=True)],
            primary_key=["customer"],
            nonportable_extensions=[
                OssieNonportableExtension(vendor_name="DBT", data={"defaults": {"agg_time_dimension": "signed_up_on"}})
            ],
        )
        segments = _ossie_dataset(
            "customer_segments",
            fields=[_ossie_field("customer"), _ossie_field("spend_band")],
            primary_key=["customer"],
            nonportable_extensions=[],
        )
        consent = _ossie_dataset(
            "customer_consent",
            fields=[_ossie_field("customer"), *(_ossie_field(name) for name in consent_fields)],
            primary_key=["customer"],
            nonportable_extensions=[],
        )
        ends = ("customers", "customer_segments") if from_main else ("customer_segments", "customers")
        relationships = [
            _ossie_relationship("segments", *ends, ["customer"], ["customer"]),
            _ossie_relationship("consent", "customer_consent", "customers", ["customer"], ["customer"]),
        ]
        return _ossie_doc(
            datasets=[customers, segments, consent],
            metrics=[
                _ossie_metric(
                    "high_spend_customers",
                    "COUNT(CASE WHEN customer_segments.spend_band = 'high' THEN customers.customer END)",
                )
            ],
            relationships=[r.model_copy(update={"cardinality": OssieCardinality.ONE_TO_ONE}) for r in relationships],
        )

    @pytest.mark.parametrize("from_main", [False, True])
    def test_filter_through_an_entity_several_datasets_key_on(self, from_main: bool) -> None:
        # Only customer_segments has spend_band, so MetricFlow joins it for customer__spend_band.
        result = OssieToMSIConverter().convert(self._shared_key_doc(from_main=from_main))

        metric = next(m for m in result.output.metrics if m.name == "high_spend_customers")
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer__spend_band') }} = 'high'"
        ]
        assert ConverterIssue(ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS, "high_spend_customers") in result.issues
        # dbt -> Ossie resolves the reference to customer_segments again, and the filter comes back unchanged.
        again = OssieToMSIConverter().convert(MSIToOssieConverter().convert(result.output).output)
        metric = next(m for m in again.output.metrics if m.name == "high_spend_customers")
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer__spend_band') }} = 'high'"
        ]
        assert not SemanticManifestValidator().validate_semantic_manifest(again.output).errors

    @pytest.mark.parametrize("from_main", [False, True])
    @pytest.mark.parametrize("name", ["spend_band", "Spend_Band"])
    def test_dimension_that_two_datasets_keyed_on_the_entity_declare_is_dropped(
        self, from_main: bool, name: str
    ) -> None:
        # MetricFlow cannot plan customer__spend_band when two of the joinable models declare it.
        doc = self._shared_key_doc(from_main=from_main, consent_fields=("email_consent", name))

        result = OssieToMSIConverter().convert(doc)

        assert not any(m.name == "high_spend_customers" for m in result.output.metrics)
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "high_spend_customers") in result.issues

    def test_same_name_that_is_no_dimension_of_another_dataset_keeps_the_filter(self) -> None:
        # customer_consent's spend_band is a unique key, so it becomes an entity there, not a dimension.
        doc = self._shared_key_doc(from_main=False, consent_fields=("email_consent", "spend_band"))
        doc = doc.model_copy(update={"datasets": [
            ds.model_copy(update={"unique_keys": [["spend_band"]]}) if ds.name == "customer_consent" else ds
            for ds in doc.datasets
        ]})

        result = OssieToMSIConverter().convert(doc)

        metric = next(m for m in result.output.metrics if m.name == "high_spend_customers")
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer__spend_band') }} = 'high'"
        ]

    @pytest.mark.parametrize("key", [
        {"primary_key": ["CUSTOMER_ID"]},
        {"unique_keys": [["CUSTOMER_ID"]]},
    ])
    def test_another_key_owner_differing_only_in_case_blocks_the_filter(self, key: dict) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        snapshot = _ossie_dataset(
            "snapshot", fields=[_ossie_field("CUSTOMER_ID"), _ossie_field("region")],
            nonportable_extensions=[],
        ).model_copy(update=key)
        doc = doc.model_copy(update={"datasets": [*doc.datasets, snapshot]})

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("name", ["customer_id", "CUSTOMER_ID"])
    def test_stored_primary_entity_without_a_key_does_not_block_the_filter(self, name: str, reverse: bool) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        orders, customers = doc.datasets
        # Only customers has a join key. Give it a distinct primary entity so
        # both models can declare region in a valid MetricFlow manifest.
        customers = customers.model_copy(update={
            "primary_key": None,
            "unique_keys": [["customer_id"]],
            "nonportable_extensions": [OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": "profile"})],
        })
        snapshot = _ossie_dataset(
            "snapshot", fields=[_ossie_field("region")],
            nonportable_extensions=[OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": name})],
        )
        datasets = [orders, customers, snapshot]
        if reverse:
            datasets.reverse()
        result, metric = self._converted(doc.model_copy(update={"datasets": datasets}))

        expected = "{{ Dimension('customer_id__region') }} = 'EMEA'"
        assert metric is not None
        assert metric.filter.where_filters[0].where_sql_template == expected
        assert not SemanticManifestValidator().validate_semantic_manifest(result.output).errors
        returned = MSIToOssieConverter().convert(result.output).output
        exported, again = self._converted(returned)
        assert again is not None
        assert again.filter.where_filters[0].where_sql_template == expected
        assert not SemanticManifestValidator().validate_semantic_manifest(exported.output).errors

    @pytest.mark.parametrize("name", ["REGION", "Region"])
    def test_filter_uses_metricflow_dimension_spelling(self, name: str) -> None:
        doc = self._doc(f"SUM(CASE WHEN customers.{name} = 'EMEA' THEN orders.amount END)")
        orders, customers = doc.datasets
        customers = customers.model_copy(update={
            "fields": [customers.fields[0], _ossie_field(name, "region_code")],
        })
        result, metric = self._converted(doc.model_copy(update={"datasets": [orders, customers]}))

        assert metric is not None
        assert metric.filter.where_filters[0].where_sql_template == "{{ Dimension('customer_id__region') }} = 'EMEA'"
        dimension = result.output.semantic_models[1].dimensions[0]
        assert (dimension.name, dimension.expr) == (name, "region_code")
        returned = MSIToOssieConverter().convert(result.output).output
        _, again = self._converted(returned)
        assert again is not None
        assert again.filter == metric.filter

    def test_joined_time_dimension_uses_metricflow_spelling(self) -> None:
        doc = self._doc("SUM(CASE WHEN customers.Started IS NOT NULL THEN orders.amount END)")
        orders, customers = doc.datasets
        customers = customers.model_copy(update={
            "fields": [customers.fields[0], _ossie_field("Started", is_time=True)],
        })
        _, metric = self._converted(doc.model_copy(update={"datasets": [orders, customers]}))

        assert metric is not None
        assert "TimeDimension('customer_id__started', 'day')" in metric.filter.where_filters[0].where_sql_template

    @pytest.mark.parametrize("names", [("region", "REGION"), ("REGION", "region")])
    def test_joined_dimension_must_be_unique_after_lowercasing(self, names) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        orders, customers = doc.datasets
        customers = customers.model_copy(update={
            "fields": [customers.fields[0], *[_ossie_field(name) for name in names]],
        })
        result, metric = self._converted(doc.model_copy(update={"datasets": [orders, customers]}))

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_case_only_match_must_not_choose_between_two_paths(self) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        orders, customers = doc.datasets
        orders = orders.model_copy(update={"fields": [_ossie_field("CUSTOMER_ID"), *orders.fields[1:]]})
        customers = customers.model_copy(update={
            "fields": [*customers.fields, _ossie_field("channel")], "unique_keys": [["channel"]],
        })
        other = _ossie_relationship("other", "customers", "orders", ["channel"], ["channel"])
        doc = doc.model_copy(update={
            "datasets": [orders, customers],
            "relationships": [*doc.relationships, other.model_copy(update={"cardinality": OssieCardinality.ONE_TO_MANY})],
        })

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_own_column_resolves_through_the_primary_key_field_name(self) -> None:
        # As for related datasets: the primary entity is named after the field, whatever the key's case.
        doc = self._doc(
            "SUM(CASE WHEN orders.channel = customers.region THEN orders.amount END)", primary_entity=None
        )
        doc = doc.model_copy(
            update={
                "datasets": [
                    d.model_copy(update={"fields": [_ossie_field("order_id"), *d.fields], "primary_key": ["ORDER_ID"]})
                    if d.name == "orders"
                    else d
                    for d in doc.datasets
                ]
            }
        )
        expected = ["{{ Dimension('order_id__channel') }} = {{ Dimension('customer_id__region') }}"]

        result, metric = self._converted(doc)

        assert metric is not None
        assert [f.where_sql_template for f in metric.filter.where_filters] == expected
        again = OssieToMSIConverter().convert(MSIToOssieConverter().convert(result.output).output)
        metric = next(m for m in again.output.metrics if m.name == "filtered_revenue")
        assert [f.where_sql_template for f in metric.filter.where_filters] == expected
        assert not SemanticManifestValidator().validate_semantic_manifest(again.output).errors

    def test_related_column_that_is_not_a_key_of_the_related_dataset_is_still_dropped(self) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        doc = doc.model_copy(
            update={
                "datasets": [
                    d.model_copy(update={"primary_key": None}) if d.name == "customers" else d for d in doc.datasets
                ]
            }
        )

        result, metric = self._converted(doc)

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues

    def test_round_trip_refuses_a_constant_filtered_through_an_entity(self) -> None:
        # dbt -> Ossie leaves the reference unresolved, so the count is refused rather than read as one of customers.
        manifest = OssieToMSIConverter().convert(
            self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        ).output
        orders_metric = next(m for m in manifest.metrics if m.name == "filtered_revenue")
        constant = orders_metric.copy(
            update={
                "name": "emea_orders",
                "type_params": orders_metric.type_params.copy(update={"expr": "1"}),
            }
        )
        manifest = manifest.copy(update={"metrics": [*manifest.metrics, constant]})

        again = OssieToMSIConverter().convert(MSIToOssieConverter().convert(manifest).output)

        assert not any(m.name == "emea_orders" for m in again.output.metrics)
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "emea_orders") in again.issues

    def test_round_trip_keeps_a_metric_filtered_through_an_entity(self) -> None:
        doc = self._doc("SUM(CASE WHEN customers.region = 'EMEA' THEN orders.amount END)")
        manifest = OssieToMSIConverter().convert(doc).output
        again = OssieToMSIConverter().convert(MSIToOssieConverter().convert(manifest).output)

        metric = next(m for m in again.output.metrics if m.name == "filtered_revenue")
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }} = 'EMEA'"
        ]
        assert not SemanticManifestValidator().validate_semantic_manifest(again.output).errors

    def test_round_trip_keeps_a_count_distinct_filtered_through_an_entity(self) -> None:
        doc = self._doc("COUNT(DISTINCT CASE WHEN customers.region = 'EMEA' THEN orders.customer_id END)")
        manifest = OssieToMSIConverter().convert(doc).output
        again = OssieToMSIConverter().convert(MSIToOssieConverter().convert(manifest).output)

        metric = next(m for m in again.output.metrics if m.name == "filtered_revenue")
        assert metric.type_params.metric_aggregation_params.agg == AggregationType.COUNT_DISTINCT
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }} = 'EMEA'"
        ]
        assert not SemanticManifestValidator().validate_semantic_manifest(again.output).errors

    @pytest.mark.parametrize(
        "condition",
        [
            "customers.region = 'EMEA'",
            "public.customers.region = 'EMEA'",  # the dataset name with its schema
        ],
    )
    def test_related_column_named_by_dataset_and_field_becomes_a_filter(self, condition: str) -> None:
        _, metric = self._converted(self._doc(f"SUM(CASE WHEN {condition} THEN orders.amount END)"))

        assert metric is not None
        assert [f.where_sql_template for f in metric.filter.where_filters] == [
            "{{ Dimension('customer_id__region') }} = 'EMEA'"
        ]

    @pytest.mark.parametrize(
        ("condition", "second_relationship"),
        [
            ("c.region = 'EMEA'", False),  # an alias no dataset is named: an Ossie metric has no FROM
            ("customers.region = 'EMEA'", True),  # the dataset joined twice: which join is not said
            ("customers.region_code = 'EMEA'", False),  # the source column, not the declared field name
            ("CUSTOMERS.REGION = 'EMEA'", False),  # not the declared names as written
        ],
    )
    def test_unresolvable_related_column_is_still_dropped(self, condition: str, second_relationship: bool) -> None:
        result, metric = self._converted(
            self._doc(
                f"SUM(CASE WHEN {condition} THEN orders.amount END)", second_relationship=second_relationship
            )
        )

        assert metric is None
        assert ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, "filtered_revenue") in result.issues


@pytest.mark.parametrize(("part", "interval", "date_result"), [
    ("year", "1 YEAR", True), ("quarter", "3 MONTH", True), ("month", "1 MONTH", True),
    ("week", "7 DAY", True), ("day", "1 DAY", True), ("hour", "1 HOUR", False),
    ("minute", "1 MINUTE", False), ("second", "1 SECOND", False),
])
def test_postgres_dateadd_dimension(part, interval, date_result):
    result = _export_weekday_dimension({"sql": f"DateAdd({part}, -1, d)"}, OssieDialect.POSTGRES)
    assert f"INTERVAL '{interval}'" in result
    assert "-1" in result and "DATEADD" not in result.upper()
    assert (" AS DATE" in result) == date_result


@pytest.mark.parametrize("sql", [
    "custom.DATEADD(day, 1, d)", '"DATEADD"(day, 1, d)', "'DATEADD(day, 1, d)'",
    "DATEADD(unknown, 1, d)", "DATEADD('day', 1, d)", "DATEADD(day, 1)",
    "DATEADD(day, /* missing */ , d)", "DATEADD(day, 1, ())", "DATEADD(, 1, d)",
    "DATEADD(hour, 1, )", "DATEADD(minute, 1, ())",
    "DATEADD(day, , d)", "DATEADD(day, 1, )", "DATEADD(day, 1, d, 2)",
])
def test_postgres_dateadd_preserves_unrelated_sql(sql):
    assert _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES) == sql


def test_postgres_dateadd_preserves_explicit_sql():
    portable = "DATEADD(day, 1, d)"
    native = "DATEADD(day, 2, d)"
    override = {"sql": portable, "nonportable_dialects": [{"dialect": "POSTGRES", "expression": native}]}
    assert _export_weekday_dimension(override, OssieDialect.POSTGRES) == native
    assert _export_weekday_dimension({"sql": portable}, OssieDialect.SNOWFLAKE) == portable
    fallback = {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": native}]}
    assert _export_weekday_dimension(fallback, OssieDialect.POSTGRES) == native


def test_postgres_dateadd_nested_calls_preserve_operands():
    sql = "DATEADD(hour, COALESCE(n, 0) + 1, DATEADD(quarter, -2, d))"
    result = _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES)
    assert result.count("INTERVAL") == 2
    assert "COALESCE(n, 0) + 1" in result and "-2" in result
    assert result.count(" AS DATE") == 1


@pytest.mark.parametrize("sql", [
    "DATEADD(month, 1, DATE '2024-01-31')",
    "DATEADD(week, n, CAST(d AS DATE))",
    "DATEADD(day, 1, ((d)))",
    "DATEADD(day, 1, CURRENT_DATE)",
    "DATEADD(day, 1, (DATEADD(month, 1, d)))",
    "DATEADD(day, 1, DATEADD(month, 1, d))",
    "DATEADD(day, COALESCE(n, 0), /* input */ d)",
])
def test_postgres_dateadd_known_dates(sql):
    result = _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES)
    assert result.startswith("CAST(") and result.endswith(" AS DATE)")
    assert "DATEADD" not in result.upper()
    if "DATEADD(month, 1, d)" in sql:
        assert result.count(" AS DATE)") == 2


@pytest.mark.parametrize("sql", [
    "DATEADD(month, 1, TIMESTAMP '2024-01-31 12:34:56')",
    "DATEADD(month, 1, unknown_column)",
    "DATEADD(month, 1, CAST(d AS TIMESTAMP))",
    "DATEADD(month, 1, DATEADD(hour, 1, d))",
])
def test_postgres_dateadd_never_truncates_an_unknown_input(sql):
    result = _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES)
    assert " AS DATE)" not in result and "INTERVAL" in result


@pytest.mark.parametrize("datatype", ["Date", "DateTime", "DateTimeTz"])
def test_postgres_dateadd_qualified_metric_input(datatype):
    metric = OssieMetric(name="latest", expression=OssieExpression(sql="MAX(DATEADD(quarter, 1, events.d))"))
    doc = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0", "name": "calendar",
        "datasets": [
            {"name": "other", "source": "public.other", "fields": [
                {"name": "d", "datatype": "Date", "dimension": {}, "expression": {"sql": "d"}},
            ]},
            {"name": "events", "source": "public.events", "fields": [
                {"name": "d", "datatype": datatype, "dimension": {}, "expression": {"sql": "d"}},
            ]},
        ],
        "metrics": [metric],
    })
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    sql = result.output.metrics[0].type_params.expr
    assert "INTERVAL '3 MONTH'" in sql
    assert (" AS DATE)" in sql) == (datatype == "Date")


def test_postgres_dateadd_preserves_literals_comments_and_multiple_calls():
    sql = (
        "CASE WHEN status = 'it''s DATEADD(day, 1, d)' "
        "THEN DATEADD(day, /* , ) */ n + 1, d) ELSE DATEADD(week, -1, d) END"
    )
    assert _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES) == (
        "CASE WHEN status = 'it''s DATEADD(day, 1, d)' "
        "THEN CAST((( /* , ) */ n + 1) * INTERVAL '1 DAY' + (d)) AS DATE) "
        "ELSE CAST(((-1) * INTERVAL '7 DAY' + (d)) AS DATE) END"
    )


@pytest.mark.parametrize(("sql", "expected"), [
    ("YEAR(DATEADD('month', 1, d))", "EXTRACT(YEAR FROM d + INTERVAL '1 MONTH')"),
    ("MONTH(DATEADD(months, 2, ts))", "EXTRACT(MONTH FROM ts + INTERVAL '2 MONTH')"),
    ("DAY(DateAdd(dd, 1, d))", "EXTRACT(DAY FROM d + INTERVAL '1 DAY')"),
    ("YEAR(DATEADD(qtr, 1, d))", "EXTRACT(YEAR FROM d + INTERVAL '3 MONTH')"),
    ("YEAR(d) + DATEDIFF('day', d, ts)", "EXTRACT(YEAR FROM d) + (CAST(ts AS DATE) - CAST(d AS DATE))"),
])
def test_postgres_extraction_preserves_date_arithmetic_fallback(sql, expected):
    # These spellings still need the existing SQLGlot rendering pass.
    assert _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES) == expected


def test_postgres_dateadd_with_extraction_keeps_the_date_result():
    sql = "DATEADD(month, YEAR(d) - 2023, d)"
    assert _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES) == (
        "CAST(((EXTRACT(YEAR FROM d) - 2023) * INTERVAL '1 MONTH' + (d)) AS DATE)"
    )


@pytest.mark.parametrize("datatype", ["Date", "DateTime", "DateTimeTz"])
def test_postgres_dateadd_round_trip_uses_source_type(datatype):
    doc = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "calendar",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "d", "datatype": datatype, "dimension": {}, "expression": {"sql": "raw_d"}},
            {"name": "shifted", "datatype": datatype, "dimension": {},
             "expression": {"sql": "DATEADD(month, 1, raw_d)"}},
        ]}],
    })
    export = OssieToMSIConverter(dialect=OssieDialect.POSTGRES)
    manifest = export.convert(doc).output
    returned = MSIToOssieConverter(OssieDialect.POSTGRES).convert(manifest).output
    for result in (manifest, export.convert(returned).output):
        sql = next(d.expr for d in result.semantic_models[0].dimensions if d.name == "shifted")
        assert "INTERVAL '1 MONTH'" in sql and "raw_d" in sql
        assert (" AS DATE)" in sql) == (datatype == "Date")


def test_postgres_dateadd_expands_a_calculated_metric_input():
    doc = _weekday_document({"sql": "DATEADD(month, 1, d)"})
    metric = OssieMetric(name="latest", expression=OssieExpression(sql="MAX(events.weekday)"))
    doc = doc.model_copy(update={"metrics": [metric]})
    manifest = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc).output
    sql = manifest.metrics[0].type_params.expr
    assert "INTERVAL '1 MONTH'" in sql and " AS DATE)" in sql and "weekday" not in sql


@pytest.mark.parametrize("other", ["DateTime", "DateTimeTz", "String", "Date", None])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("spelling", ["created_at", "CREATED_AT", '"created_at"'])
def test_postgres_dateadd_shared_source(other, reverse, spelling):
    fields = [
        {"name": "created_on", "datatype": "Date", "expression": {"sql": " created_at "}, "dimension": {}},
        {"name": "created_ts", "datatype": other, "expression": {"sql": spelling}, "dimension": {}},
        {"name": "next_ts", "datatype": "DateTime", "dimension": {},
         "expression": {"sql": "DATEADD(day, 1, created_at)"}},
    ]
    doc = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0", "name": "orders",
        "datasets": [{"name": "events", "source": "public.events", "fields": fields[::-1] if reverse else fields}],
        "metrics": [{"name": "latest", "expression": {"sql": "MAX(events.next_ts)"}}],
    })
    manifest = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc).output
    dimension = next(d.expr for d in manifest.semantic_models[0].dimensions if d.name == "next_ts")
    for sql in (dimension, manifest.metrics[0].type_params.expr):
        assert "created_at" in sql and "INTERVAL '1 DAY'" in sql
        assert (" AS DATE)" in sql) == (other in ("Date", None))


def test_postgres_dateadd_preserves_quoted_case():
    sql = 'DATEADD(day, 1, D) = DATEADD(day, 1, "D")'
    result = _export_weekday_dimension({"sql": sql}, OssieDialect.POSTGRES)
    left, right = result.split(" = ")
    assert " AS DATE)" in left and " AS DATE)" not in right
    assert '(D)' in left and '("D")' in right


@pytest.mark.parametrize("operand", ["d", "D", "events.d", "events.D"])
def test_postgres_dateadd_single_dataset_metric(operand):
    doc = _weekday_document({"sql": "1"})
    metric = OssieMetric(name="latest", expression=OssieExpression(sql=f"MAX(DATEADD(day, 1, {operand}))"))
    doc = doc.model_copy(update={"metrics": [metric]})
    result = OssieToMSIConverter(dialect=OssieDialect.POSTGRES).convert(doc)
    assert " AS DATE)" in result.output.metrics[0].type_params.expr
