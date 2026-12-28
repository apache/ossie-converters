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

from ossie import (
    OssieAIContextObject,
    OssieNonportableExtension,
    OssieDataType,
    OssieDataset,
    OssieDialect,
    OssieDialectExpression,
    OssieDimension,
    OssieSemanticModel,
    OssieExpression,
    OssieField,
    OssieMetric,
    OssieRelationship,
)

from ossie_lightdash import (
    ConverterIssueType,
    LightdashToOssieConverter,
    OssieToLightdashConverter,
)


def _ansi(expression: str) -> OssieExpression:
    return OssieExpression(
        nonportable_dialects=[
            OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression=expression)
        ]
    )


def _document() -> OssieSemanticModel:
    orders = OssieDataset(
        name="orders",
        source="analytics_db.marts.orders",
        description="One row per order",
        fields=[
            OssieField(
                name="order_date",
                expression=_ansi("order_date"),
                dimension=OssieDimension(is_time=True),
                label="Order date",
            ),
            OssieField(
                name="status",
                expression=_ansi("status"),
                dimension=OssieDimension(is_time=False),
            ),
            OssieField(name="amount", expression=_ansi("amount")),
            OssieField(name="customer_id", expression=_ansi("customer_id")),
        ],
    )
    customers = OssieDataset(
        name="customers",
        source="analytics_db.marts.customers",
        fields=[OssieField(name="customer_id", expression=_ansi("customer_id"))],
    )
    metrics = [
        OssieMetric(
            name="total_amount",
            expression=_ansi("SUM(orders.amount)"),
            description="Sum of order amounts",
            nonportable_extensions=[
                OssieNonportableExtension(
                    vendor_name="LIGHTDASH",
                    data={"label": "Total amount", "format": "usd"},
                )
            ],
        ),
        OssieMetric(
            name="conversion_rate",
            expression=_ansi(
                "SUM(orders.completed_count) / NULLIF(SUM(orders.total_count), 0)"
            ),
            nonportable_extensions=[
                OssieNonportableExtension(
                    vendor_name="LIGHTDASH",
                    data={"format": "percent", "round": 1},
                )
            ],
        ),
        OssieMetric(
            name="p90_amount",
            expression=_ansi("PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY orders.amount)"),
        ),
        OssieMetric(
            name="distinct_amount",
            expression=_ansi("SUM(DISTINCT orders.amount)"),
        ),
        OssieMetric(
            name="completed_rate",
            expression=_ansi("AVG(CASE WHEN orders.status = 'completed' THEN 1 ELSE 0 END)"),
        ),
        OssieMetric(
            name="cross_dataset",
            expression=_ansi("SUM(orders.amount) / COUNT(customers.customer_id)"),
        ),
        OssieMetric(
            name="foreign_vendor_metric",
            expression=_ansi("SUM(orders.amount)"),
            nonportable_extensions=[
                OssieNonportableExtension(vendor_name="somebi", data={"x": 1})
            ],
        ),
    ]
    relationships = [
        OssieRelationship.model_validate(
            {
                "name": "orders_to_customers",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
            }
        )
    ]
    return OssieSemanticModel(
        version="0.3.0.dev0",
        name="sales",
        datasets=[orders, customers],
        metrics=metrics,
        relationships=relationships,
    )


def _model(output, name):
    return next(m for m in output["models"] if m["name"] == name)


def _column(model, name):
    return next(c for c in model["columns"] if c["name"] == name)


@pytest.mark.parametrize("source,expected", [
    ('"analytics"."marts"."orders"', "orders"),
    ('`my-project.marts.orders`', "orders"),
    ('`analytics`.`marts`.`orders`', "orders"),
    ('[analytics].[marts].[orders]', "orders"),
    ('(SELECT * FROM raw.orders)', "sales_orders"),
    ('"marts"."order.items"', "sales_orders"),
])
def test_export_names_and_join_references_use_the_same_safe_mapping(source, expected):
    document = _document()
    document.datasets[0] = document.datasets[0].model_copy(
        update={"name": "sales_orders", "source": source}
    )
    document.relationships[0] = document.relationships[0].model_copy(
        update={"from_dataset": "sales_orders"}
    )
    result = OssieToLightdashConverter().convert_models(document)
    assert result.output[0]["name"] == expected
    assert result.output[0]["sql_from"] == source
    assert result.output[0]["joins"][0]["sql_on"] == (
        f"${{{expected}.customer_id}} = ${{customers.customer_id}}"
    )
    assert OssieToLightdashConverter().convert(document).output["models"][0]["name"] == expected


def test_export_rejects_an_unsafe_fallback_name():
    document = _document()
    document.datasets[0] = document.datasets[0].model_copy(
        update={"name": "../outside", "source": "(SELECT * FROM raw.orders)"}
    )
    with pytest.raises(ValueError, match="no safe Lightdash model name"):
        OssieToLightdashConverter().convert_models(document)


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("hidden", [True, False])
def test_presentation_metadata(native, hidden):
    doc = _document().model_dump(by_alias=True, exclude_none=True)
    field = doc["datasets"][0]["fields"][0]
    metric = doc["metrics"][0]
    for item in [field, metric]:
        item["display_name"] = "Portable"
        item["extended_metadata"] = {"hidden": hidden}
        item["nonportable_extensions"] = []
        if native:
            item["nonportable_extensions"].append({
                "vendor_name": "LIGHTDASH",
                "data": {"label": "Specific", "hidden": not hidden},
            })
    result = OssieToLightdashConverter().convert(OssieSemanticModel.model_validate(doc))
    orders = _model(result.output, "orders")
    dimension = _column(orders, "order_date")["meta"]["dimension"]
    total = _column(orders, "amount")["meta"]["metrics"]["total_amount"]
    for item in (dimension, total):
        assert item["label"] == ("Specific" if native else "Portable")
        assert item["hidden"] is (not hidden if native else hidden)
    assert total["type"] == "sum"


def test_measure_only_field_stays_hidden_with_explicit_false():
    doc = _document().model_dump(by_alias=True, exclude_none=True)
    field = doc["datasets"][0]["fields"][2]
    field["extended_metadata"] = {"hidden": False}
    field["nonportable_extensions"] = [{"vendor_name": "LIGHTDASH", "data": {"hidden": False}}]
    result = OssieToLightdashConverter().convert(OssieSemanticModel.model_validate(doc))
    orders = _model(result.output, "orders")
    assert _column(orders, "amount")["meta"]["dimension"]["hidden"] is True


@pytest.mark.parametrize("scoped", [True, False])
def test_metric_presentation_preserves_name_and_formula(scoped):
    doc = _document().model_dump(by_alias=True, exclude_none=True)
    metric = {
        "name": "adjusted",
        "display_name": "Adjusted amount",
        "extended_metadata": {"hidden": True},
        "expression": {"sql": "SUM(amount) + 1" if scoped else "SUM(orders.amount) + 1"},
    }
    doc["metrics"] = [] if scoped else [metric]
    if scoped:
        doc["datasets"][0]["metrics"] = [metric]
    result = OssieToLightdashConverter().convert(OssieSemanticModel.model_validate(doc))
    model = _model(result.output, "orders")
    exported = model["meta"]["metrics"]["adjusted"]
    assert exported["label"] == "Adjusted amount"
    assert exported["hidden"] is True
    assert exported["sql"] == "SUM(${TABLE}.amount) + 1"


@pytest.mark.parametrize("hidden", [True, False])
def test_native_visibility_without_portable_metadata_keeps_legacy_field_label(hidden):
    doc = _document().model_dump(by_alias=True, exclude_none=True)
    for item in (doc["datasets"][0]["fields"][0], doc["metrics"][0]):
        item["nonportable_extensions"] = [
            {"vendor_name": "LIGHTDASH", "data": {"label": "Native", "hidden": hidden}}
        ]
    result = OssieToLightdashConverter().convert(OssieSemanticModel.model_validate(doc))
    orders = _model(result.output, "orders")
    assert _column(orders, "order_date")["meta"]["dimension"] == {
        "label": "Order date", "type": "date", "hidden": hidden,
    }
    assert _column(orders, "amount")["meta"]["metrics"]["total_amount"]["hidden"] is hidden


def test_model_extension_cannot_override_validated_identity():
    document = _document()
    document.datasets[0] = document.datasets[0].model_copy(update={
        "nonportable_extensions": [OssieNonportableExtension(
            vendor_name="LIGHTDASH",
            data={"name": "../outside", "sql_from": "wrong", "type": "chart"},
        )]
    })
    model = OssieToLightdashConverter().convert_models(document).output[0]
    assert (model["name"], model["sql_from"], model["type"]) == (
        "orders", "analytics_db.marts.orders", "model"
    )


def test_export_prefers_portable_sql_over_an_unrelated_vendor_dialect():
    document = _document()
    document.datasets[0].fields[0] = document.datasets[0].fields[0].model_copy(update={
        "expression": OssieExpression(sql="order_date", nonportable_dialects=[
            OssieDialectExpression(dialect=OssieDialect.MDX, expression="[wrong]"),
            OssieDialectExpression(dialect="OSSIE_SQL_2026", expression="[opaque]"),
        ])
    })
    result = OssieToLightdashConverter(OssieDialect.BIGQUERY).convert_models(document)
    assert result.output[0]["dimensions"][0]["sql"] == "${TABLE}.order_date"
    assert not any(issue.issue_type is ConverterIssueType.DIALECT_UNAVAILABLE for issue in result.issues)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("EXTRACT(DAYOFWEEK FROM d)", "EXTRACT(ISODOW FROM d)"),
        ("DATE_PART('DayOfWeek', d)", "DATE_PART('isodow', d)"),
        ("EXTRACT(DAYOFYEAR FROM d)", "EXTRACT(DOY FROM d)"),
        ("DATE_PART('DayOfYear', d)", "DATE_PART('doy', d)"),
        ("EXTRACT(/* fiscal */ dayofyear FROM d) + DATE_PART('dayofweek', d)",
         "EXTRACT(/* fiscal */ DOY FROM d) + DATE_PART('isodow', d)"),
        ("vendor.date_part('dayofyear', d)", "vendor.date_part('dayofyear', d)"),
        ("'EXTRACT(DAYOFYEAR FROM d)'", "'EXTRACT(DAYOFYEAR FROM d)'"),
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
    assert _export_date_part_dimension(expr, OssieDialect.POSTGRES) == expected
    assert _export_date_part_dimension(expr, OssieDialect.ANSI_SQL) == sql


@pytest.mark.parametrize("native", ["DATE_PART('doy', d) + 1", "DATE_PART('dayofyear', d)"])
def test_postgres_explicit_expression_wins_over_portable_day_of_year(native):
    expression = {
        "sql": "EXTRACT(DAYOFYEAR FROM d)",
        "nonportable_dialects": [{"dialect": "POSTGRES", "expression": native}],
    }
    assert _export_date_part_dimension(expression, OssieDialect.POSTGRES) == native


def test_postgres_weekday_dialect_selection():
    sql = "EXTRACT(DAYOFWEEK FROM d)"
    expr = {
        "sql": sql,
        "nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "wrong_column"}],
    }
    assert _export_date_part_dimension(expr, OssieDialect.POSTGRES) == "EXTRACT(ISODOW FROM d)"
    expr["nonportable_dialects"].append({"dialect": "POSTGRES", "expression": "EXTRACT(DOW FROM d)"})
    assert _export_date_part_dimension(expr, OssieDialect.POSTGRES) == "EXTRACT(DOW FROM d)"


@pytest.mark.parametrize("sql", ["EXTRACT(DAYOFWEEK FROM d)", "EXTRACT(DAYOFYEAR FROM d)"])
def test_postgres_preserves_date_parts_in_a_warehouse_fallback(sql):
    expression = {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}
    assert _export_date_part_dimension(expression, OssieDialect.POSTGRES) == sql


def test_postgres_ignores_opaque_day_of_year_when_ansi_is_available():
    expression = {
        "nonportable_dialects": [
            {"dialect": "OSSIE_SQL_2026", "expression": "EXTRACT(DAYOFYEAR FROM d)"},
            {"dialect": "ANSI_SQL", "expression": "EXTRACT(YEAR FROM d)"},
        ]
    }
    assert _export_date_part_dimension(expression, OssieDialect.POSTGRES) == "EXTRACT(YEAR FROM d)"


def _date_part_document(expression):
    return OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "calendar",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "d", "datatype": "Date", "dimension": {}, "expression": {"sql": "d"}},
            {"name": "date_part_value", "datatype": "Integer", "dimension": {}, "expression": expression},
        ]}],
    })


def _export_date_part_dimension(expression, dialect):
    document = _date_part_document(expression)
    model = OssieToLightdashConverter(dialect).convert(document).output["models"][0]
    return _column(model, "date_part_value")["meta"]["dimension"]["sql"]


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
    model = OssieToLightdashConverter(OssieDialect.POSTGRES).convert(document).output["models"][0]
    assert model["meta"]["metrics"]["max_part"]["sql"] == f"EXTRACT({expected} FROM ${{TABLE}}.d)"


def _export_extraction(expression, dialect):
    document = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "calendar",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "d", "datatype": "DateTime", "dimension": {}, "expression": {"sql": "d"}},
            {"name": "part", "datatype": "Integer", "dimension": {}, "expression": expression},
        ]}],
    })
    model = OssieToLightdashConverter(dialect).convert(document).output["models"][0]
    return _column(model, "part")["meta"]["dimension"]["sql"]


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
        ("YEAR(d) + EXTRACT(DAYOFWEEK FROM d)", "EXTRACT(YEAR FROM d) + EXTRACT(ISODOW FROM d)"),
        ("DATE_PART('dayofweek', d) + SECOND(d) + YEAR(d)",
         "DATE_PART('isodow', d) + FLOOR(EXTRACT(SECOND FROM d)) + EXTRACT(YEAR FROM d)"),
        ("YEAR(/* keep */ d)", "EXTRACT(YEAR FROM /* keep */ d)"),
        ("vendor.year(d)", "vendor.year(d)"),
        ('"YEAR"(d)', '"YEAR"(d)'),
        ("'YEAR(d)'", "'YEAR(d)'"),
    ],
)
def test_postgres_portable_extraction_calls(sql, expected):
    assert _export_extraction({"sql": sql}, OssieDialect.POSTGRES) == expected
    assert _export_extraction({"sql": sql}, OssieDialect.ANSI_SQL) == sql


@pytest.mark.parametrize("dialect", ["POSTGRES", "ANSI_SQL"])
def test_postgres_preserves_vendor_extraction_calls(dialect):
    expr = {"nonportable_dialects": [{"dialect": dialect, "expression": "YEAR(d)"}]}
    if dialect == "POSTGRES":
        expr["sql"] = "MONTH(d)"
    assert _export_extraction(expr, OssieDialect.POSTGRES) == "YEAR(d)"


def test_postgres_second_in_metric_input():
    document = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "calendar",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": "d", "datatype": "DateTime", "dimension": {}, "expression": {"sql": "d"}},
        ]}],
        "metrics": [{"name": "latest", "expression": {"sql": "MAX(SECOND(events.d))"}}],
    })
    model = OssieToLightdashConverter(OssieDialect.POSTGRES).convert(document).output["models"][0]
    assert model["meta"]["metrics"]["latest"]["sql"] == "FLOOR(EXTRACT(SECOND FROM ${TABLE}.d))"


class TestOssieToLightdash:
    def test_time_dimension_exports_date_type(self):
        result = OssieToLightdashConverter().convert(_document())
        column = _column(_model(result.output, "orders"), "order_date")
        assert column["meta"]["dimension"] == {"label": "Order date", "type": "date"}

    def test_dimension_with_nothing_to_say_needs_no_meta(self):
        # Every Lightdash column is a dimension by default.
        result = OssieToLightdashConverter().convert(_document())
        column = _column(_model(result.output, "orders"), "status")
        assert "meta" not in column

    def test_measure_only_field_becomes_a_hidden_dimension(self):
        result = OssieToLightdashConverter().convert(_document())
        column = _column(_model(result.output, "orders"), "amount")
        assert column["meta"]["dimension"] == {"hidden": True}

    def test_simple_aggregation_becomes_column_metric(self):
        result = OssieToLightdashConverter().convert(_document())
        column = _column(_model(result.output, "orders"), "amount")
        metric = column["meta"]["metrics"]["total_amount"]
        assert metric["type"] == "sum"
        assert metric["label"] == "Total amount"
        assert metric["format"] == "usd"
        assert metric["description"] == "Sum of order amounts"
        assert "sql" not in metric

    def test_complex_expression_becomes_model_metric(self):
        result = OssieToLightdashConverter().convert(_document())
        metric = _model(result.output, "orders")["meta"]["metrics"]["conversion_rate"]
        assert metric["type"] == "number"
        assert (
            metric["sql"]
            == "SUM(${TABLE}.completed_count) / NULLIF(SUM(${TABLE}.total_count), 0)"
        )
        assert metric["format"] == "percent"
        assert metric["round"] == 1

    def test_metric_over_a_joined_dataset_lives_on_the_joining_model(self):
        result = OssieToLightdashConverter().convert(_document())
        metric = _model(result.output, "orders")["meta"]["metrics"]["cross_dataset"]
        assert metric == {
            "type": "number",
            "sql": "SUM(${TABLE}.amount) / COUNT(${customers.customer_id})",
        }
        assert not any(
            issue.issue_type is ConverterIssueType.CROSS_DATASET_METRIC_DROPPED
            for issue in result.issues
        )

    def test_metric_over_an_unjoined_dataset_is_dropped_with_issue(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        # customers does not join orders, so no model can host the metric.
        tampered = tampered.model_copy(
            update={
                "relationships": [],
                "metrics": [
                    *tampered.metrics,
                    OssieMetric(
                        name="reversed",
                        expression=_ansi("COUNT(customers.customer_id) / SUM(orders.amount)"),
                    ),
                ],
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert "metrics" not in _model(result.output, "customers").get("meta", {})
        assert {
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.CROSS_DATASET_METRIC_DROPPED
        } == {"cross_dataset", "reversed"}

    def test_field_references_resolve_through_declared_joins(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        orders = tampered.datasets[0]
        orders.fields.append(
            OssieField(
                name="customer_key",
                expression=_ansi("UPPER(customers.customer_id)"),
                dimension=OssieDimension(),
            )
        )
        customers = tampered.datasets[1]
        customers.fields.append(
            OssieField(
                name="last_order_status",
                expression=_ansi("orders.status"),
                dimension=OssieDimension(),
            )
        )
        result = OssieToLightdashConverter().convert(tampered)
        joined = _column(_model(result.output, "orders"), "customer_key")
        assert joined["meta"]["dimension"]["sql"] == "UPPER(${customers.customer_id})"
        unjoined = _column(_model(result.output, "customers"), "last_order_status")
        assert unjoined["meta"]["dimension"]["sql"] == "orders.status"
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.FIELD_REFERENCE_UNJOINED
        ] == ["last_order_status"]

    def test_preferred_dialect_falls_back_to_ansi_then_reports(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        orders = tampered.datasets[0]
        orders.fields[1] = OssieField(
            name="status",
            expression=OssieExpression(
                nonportable_dialects=[
                    OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression="status"),
                    OssieDialectExpression(
                        dialect=OssieDialect.BIGQUERY, expression="LOWER(status)"
                    ),
                ]
            ),
            dimension=OssieDimension(),
        )
        orders.fields.append(
            OssieField(
                name="snowflake_only",
                expression=OssieExpression(
                    nonportable_dialects=[
                        OssieDialectExpression(
                            dialect=OssieDialect.SNOWFLAKE, expression="status::VARCHAR"
                        )
                    ]
                ),
                dimension=OssieDimension(),
            )
        )
        result = OssieToLightdashConverter(OssieDialect.BIGQUERY).convert(tampered)
        model = _model(result.output, "orders")
        assert _column(model, "status")["meta"]["dimension"]["sql"] == "LOWER(status)"
        assert (
            _column(model, "snowflake_only")["meta"]["dimension"]["sql"] == "status::VARCHAR"
        )
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.DIALECT_UNAVAILABLE
        ] == ["snowflake_only"]

    def test_foreign_extension_is_reported(self):
        result = OssieToLightdashConverter().convert(_document())
        assert any(
            issue.issue_type is ConverterIssueType.FOREIGN_EXTENSION_IGNORED
            and issue.element_name == "foreign_vendor_metric"
            for issue in result.issues
        )

    def test_extension_vendor_name_is_the_registered_token(self):
        result = LightdashToOssieConverter().convert(
            {"models": [{"name": "t", "columns": [{"name": "c", "meta": {"dimension": {"format": "usd"}}}]}]},
            schema="s",
        )
        field = result.output.datasets[0].fields[0]
        assert field.nonportable_extensions[0].vendor_name == "LIGHTDASH"
        # Documents written before the registration used the lowercase name.
        legacy_document = result.output.model_copy(deep=True)
        legacy_document.datasets[0].fields[0] = field.model_copy(
            update={"nonportable_extensions": [
                OssieNonportableExtension(vendor_name="lightdash", data=field.nonportable_extensions[0].data)
            ]}
        )
        legacy = OssieToLightdashConverter().convert(legacy_document)
        assert _column(_model(legacy.output, "t"), "c")["meta"]["dimension"]["format"] == "usd"
        assert not any(
            issue.issue_type is ConverterIssueType.FOREIGN_EXTENSION_IGNORED for issue in legacy.issues
        )

    def test_extension_cannot_override_structural_keys(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        metric = tampered.metrics[0].model_copy(
            update={
                "nonportable_extensions": [
                    OssieNonportableExtension(
                        vendor_name="LIGHTDASH",
                        data={"label": "Total amount", "sql": "1 + 1", "description": "stale"},
                    )
                ]
            }
        )
        tampered.metrics[0] = metric
        result = OssieToLightdashConverter().convert(tampered)
        column = _column(_model(result.output, "orders"), "amount")
        exported = column["meta"]["metrics"]["total_amount"]
        assert exported["label"] == "Total amount"
        assert "sql" not in exported
        assert exported["description"] == "Sum of order amounts"

    def test_mismatched_relationship_columns_are_skipped(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        relationship = OssieRelationship.model_construct(
            name="broken",
            from_dataset="orders",
            to="customers",
            from_columns=["customer_id", "order_id"],
            to_columns=["customer_id"],
        )
        tampered.relationships[0] = relationship
        result = OssieToLightdashConverter().convert(tampered)
        assert "joins" not in _model(result.output, "orders").get("meta", {})
        assert any(
            issue.issue_type is ConverterIssueType.RELATIONSHIP_COLUMNS_MISMATCHED
            and issue.element_name == "broken"
            for issue in result.issues
        )

    @pytest.mark.parametrize("key", ["customer_id", "CUSTOMER_ID"])
    def test_join_uses_declared_dimension_names_with_alias(self, key):
        doc = _document()
        rel = doc.relationships[0].model_copy(update={"from_columns": [key], "to_columns": [key]})
        doc.relationships[0] = rel
        doc.relationships.append(rel.model_copy(update={"name": "referrer"}))
        result = OssieToLightdashConverter().convert(doc)
        joins = _model(result.output, "orders")["meta"]["joins"]
        assert [j["sql_on"] for j in joins] == [
            "${orders.customer_id} = ${customers.customer_id}",
            "${orders.customer_id} = ${referrer.customer_id}",
        ]

    def test_join_resolves_each_dataset_independently(self):
        doc = _document()
        doc.datasets[1].fields[0] = OssieField(name="Customer_Id", expression=_ansi("id"))
        doc.relationships[0].from_columns[0] = "CUSTOMER_ID"
        doc.relationships[0].to_columns[0] = "CUSTOMER_ID"
        result = OssieToLightdashConverter().convert(doc)
        [join] = _model(result.output, "orders")["meta"]["joins"]
        assert join["sql_on"] == "${orders.customer_id} = ${customers.Customer_Id}"

    def test_relationship_becomes_join(self):
        result = OssieToLightdashConverter().convert(_document())
        joins = _model(result.output, "orders")["meta"]["joins"]
        assert joins == [
            {
                "join": "customers",
                "sql_on": "${orders.customer_id} = ${customers.customer_id}",
                "relationship": "many-to-one",
            }
        ]

    def test_percentile_cont_becomes_percentile_metric(self):
        result = OssieToLightdashConverter().convert(_document())
        column = _column(_model(result.output, "orders"), "amount")
        assert column["meta"]["metrics"]["p90_amount"] == {
            "type": "percentile",
            "percentile": 90,
        }
        assert column["meta"]["metrics"]["distinct_amount"] == {"type": "sum_distinct"}

    def test_aggregation_over_expression_becomes_typed_model_metric(self):
        result = OssieToLightdashConverter().convert(_document())
        metric = _model(result.output, "orders")["meta"]["metrics"]["completed_rate"]
        assert metric == {
            "type": "average",
            "sql": "CASE WHEN ${TABLE}.status = 'completed' THEN 1 ELSE 0 END",
        }

    def test_repeated_relationship_gets_an_alias(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        tampered.relationships.append(
            OssieRelationship.model_validate(
                {
                    "name": "orders_to_referrer",
                    "from": "orders",
                    "to": "customers",
                    "from_columns": ["amount"],
                    "to_columns": ["customer_id"],
                }
            )
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert _model(result.output, "orders")["meta"]["joins"] == [
            {
                "join": "customers",
                "sql_on": "${orders.customer_id} = ${customers.customer_id}",
                "relationship": "many-to-one",
            },
            {
                "join": "customers",
                "alias": "orders_to_referrer",
                "sql_on": "${orders.amount} = ${orders_to_referrer.customer_id}",
                "relationship": "many-to-one",
            },
        ]

    def test_self_join_gets_an_alias(self):
        tampered = _document().model_copy(deep=True)
        tampered.relationships.append(
            OssieRelationship.model_validate(
                {
                    "name": "orders_to_parent",
                    "from": "orders",
                    "to": "orders",
                    "from_columns": ["amount"],
                    "to_columns": ["order_id"],
                }
            )
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert _model(result.output, "orders")["meta"]["joins"][-1] == {
            "join": "orders",
            "alias": "orders_to_parent",
            "sql_on": "${orders.amount} = ${orders_to_parent.order_id}",
            "relationship": "many-to-one",
        }

    def test_join_alias_and_attributes_restore_from_extension(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        tampered.relationships[0] = OssieRelationship.model_validate(
            {
                "name": "orders_to_customers",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
                "nonportable_extensions": [
                    {
                        "vendor_name": "LIGHTDASH",
                        "data": {"alias": "buyer", "relationship": "many-to-one", "sql_on": "1 = 1"},
                    }
                ],
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert _model(result.output, "orders")["meta"]["joins"] == [
            {
                "join": "customers",
                "alias": "buyer",
                "sql_on": "${orders.customer_id} = ${buyer.customer_id}",
                "relationship": "many-to-one",
            }
        ]

    def test_primary_key_and_ai_context_become_model_meta(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        datasets = tampered.datasets
        datasets[0] = datasets[0].model_copy(
            update={
                "primary_key": ["order_id"],
                "ai_context": "Orders placed in the web shop.\nOne row per order.",
            }
        )
        datasets[1] = datasets[1].model_copy(
            update={
                "primary_key": ["customer_id", "region"],
                "ai_context": OssieAIContextObject(
                    instructions="Customer master data.",
                    synonyms=("clients", "buyers"),
                ),
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        orders_meta = _model(result.output, "orders")["meta"]
        assert orders_meta["primary_key"] == "order_id"
        assert orders_meta["ai_hint"] == [
            "Orders placed in the web shop.",
            "One row per order.",
        ]
        customers_meta = _model(result.output, "customers")["meta"]
        assert customers_meta["primary_key"] == ["customer_id", "region"]
        assert customers_meta["ai_hint"] == [
            "Customer master data.",
            "Also known as: clients, buyers",
        ]

    def test_field_and_metric_ai_context_become_ai_hints(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        orders = tampered.datasets[0]
        orders.fields[1] = orders.fields[1].model_copy(update={"ai_context": "Order lifecycle stage."})
        orders.fields[2] = orders.fields[2].model_copy(
            update={"ai_context": "Gross amount.", "datatype": OssieDataType.DECIMAL}
        )
        metrics = tampered.metrics
        metrics[0] = metrics[0].model_copy(update={"ai_context": "Revenue before refunds."})
        result = OssieToLightdashConverter().convert(tampered)
        model = _model(result.output, "orders")
        assert _column(model, "status")["meta"]["dimension"]["ai_hint"] == "Order lifecycle stage."
        # A hidden dimension keeps its hint and its type.
        assert _column(model, "amount")["meta"]["dimension"] == {
            "hidden": True,
            "ai_hint": "Gross amount.",
            "type": "number",
        }
        assert _column(model, "amount")["meta"]["metrics"]["total_amount"]["ai_hint"] == (
            "Revenue before refunds."
        )

    def test_time_axis_withdrawn_becomes_time_intervals_off(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        orders = tampered.datasets[0]
        orders.fields[0] = orders.fields[0].model_copy(
            update={"datatype": OssieDataType.DATE, "dimension": OssieDimension(is_time=False)}
        )
        result = OssieToLightdashConverter().convert(tampered)
        column = _column(_model(result.output, "orders"), "order_date")
        assert column["meta"]["dimension"] == {
            "label": "Order date",
            "type": "date",
            "time_intervals": "OFF",
        }

    def test_meta_can_be_placed_under_config(self):
        result = OssieToLightdashConverter(meta_under_config=True).convert(_document())
        model = _model(result.output, "orders")
        assert "meta" not in model
        assert model["config"]["meta"]["joins"][0]["join"] == "customers"
        column = _column(model, "order_date")
        assert "meta" not in column
        assert column["config"]["meta"]["dimension"]["type"] == "date"

    def test_lightdash_metric_name_comes_from_the_stash_then_the_prefix(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        tampered = tampered.model_copy(
            update={
                "metrics": [
                    OssieMetric(
                        name="orders_total_amount",
                        expression=_ansi("SUM(orders.amount)"),
                        nonportable_extensions=[
                            OssieNonportableExtension(
                                vendor_name="LIGHTDASH",
                                data={"name": "total_amount", "label": "Total"},
                            )
                        ],
                    ),
                    OssieMetric(name="orders_max_amount", expression=_ansi("MAX(orders.amount)")),
                    OssieMetric(name="min_amount", expression=_ansi("MIN(orders.amount)")),
                ]
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        metrics = _column(_model(result.output, "orders"), "amount")["meta"]["metrics"]
        assert metrics == {
            "total_amount": {"type": "sum", "label": "Total"},
            "max_amount": {"type": "max"},
            "min_amount": {"type": "min"},
        }

    def test_unqualified_metric_is_placed_on_the_stashed_model(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        tampered = tampered.model_copy(
            update={
                "metrics": [
                    OssieMetric(
                        name="customers_row_count",
                        expression=_ansi("COUNT(*)"),
                        nonportable_extensions=[
                            OssieNonportableExtension(
                                vendor_name="LIGHTDASH",
                                data={"name": "row_count", "model": "customers"},
                            )
                        ],
                    ),
                    OssieMetric(name="unplaceable", expression=_ansi("COUNT(*)")),
                ]
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert _model(result.output, "customers")["meta"]["metrics"] == {
            "row_count": {"type": "number", "sql": "COUNT(*)"}
        }
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.CROSS_DATASET_METRIC_DROPPED
        ] == ["unplaceable"]

    def test_stashed_joins_and_meta_restore_the_explore(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        datasets = tampered.datasets
        datasets[0] = datasets[0].model_copy(
            update={
                "nonportable_extensions": [
                    OssieNonportableExtension(
                        vendor_name="LIGHTDASH",
                        data={
                                "sql_filter": "${TABLE}.deleted = false",
                                "joins": [
                                    {
                                        "join": "customers",
                                        "sql_on": "${orders.customer_id} = ${customers.customer_id} AND ${customers.active}",
                                    },
                                    {"join": "regions", "sql_on": "${customers.region_id} = ${regions.id}"},
                                ],
                            },
                    )
                ]
            }
        )
        datasets[1] = datasets[1].model_copy(
            update={
                "fields": [
                    datasets[1].fields[0].model_copy(
                        update={
                            "nonportable_extensions": [
                                OssieNonportableExtension(
                                    vendor_name="LIGHTDASH",
                                    data={"column_meta": {"additional_dimensions": {"id_prefix": {"type": "string", "sql": "LEFT(${TABLE}.customer_id, 2)"}}}},
                                )
                            ]
                        }
                    )
                ]
            }
        )
        regions = OssieDataset(
            name="regions",
            source="analytics_db.marts.regions",
            fields=[OssieField(name="id", expression=_ansi("id"))],
        )
        tampered = tampered.model_copy(
            update={
                "datasets": [*datasets, regions],
                "metrics": [
                    OssieMetric(
                        name="regional_spread",
                        expression=_ansi("COUNT(orders.customer_id) / COUNT(DISTINCT regions.id)"),
                    ),
                ],
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        orders = _model(result.output, "orders")
        # The stashed join replaces the generated one to the same target and
        # the chained join is appended; the model meta comes back as is.
        assert orders["meta"]["joins"] == [
            {
                "join": "customers",
                "sql_on": "${orders.customer_id} = ${customers.customer_id} AND ${customers.active}",
            },
            {"join": "regions", "sql_on": "${customers.region_id} = ${regions.id}"},
        ]
        assert orders["meta"]["sql_filter"] == "${TABLE}.deleted = false"
        # A metric over the chained target resolves through the stashed join.
        assert orders["meta"]["metrics"]["regional_spread"] == {
            "type": "number",
            "sql": "COUNT(${TABLE}.customer_id) / COUNT(DISTINCT ${regions.id})",
        }
        customer_id = _column(_model(result.output, "customers"), "customer_id")
        assert customer_id["meta"]["additional_dimensions"] == {
            "id_prefix": {"type": "string", "sql": "LEFT(${TABLE}.customer_id, 2)"}
        }

    def test_lightdash_model_files_are_deployable_as_they_are(self):
        document = _document()
        tampered = document.model_copy(deep=True)
        datasets = tampered.datasets
        datasets[0] = datasets[0].model_copy(
            update={
                "primary_key": ["order_id"],
                "nonportable_extensions": [
                    OssieNonportableExtension(
                        vendor_name="LIGHTDASH",
                        data={"sql_filter": "${TABLE}.deleted = false", "label": "Orders"},
                    )
                ],
            }
        )
        result = OssieToLightdashConverter().convert_models(tampered)
        orders = next(m for m in result.output if m["name"] == "orders")
        assert list(orders)[:4] == ["type", "name", "label", "description"]
        assert orders["type"] == "model"
        assert orders["sql_from"] == "analytics_db.marts.orders"
        assert orders["primary_key"] == "order_id"
        assert orders["sql_filter"] == "${TABLE}.deleted = false"
        assert orders["joins"][0]["join"] == "customers"
        assert orders["metrics"]["conversion_rate"]["type"] == "number"
        dimensions = {d["name"]: d for d in orders["dimensions"]}
        # Every dimension carries its own type and sql; a measure-only field
        # is a hidden one; column metrics sit under their dimension.
        assert dimensions["order_date"] == {
            "name": "order_date",
            "type": "date",
            "label": "Order date",
            "sql": "${TABLE}.order_date",
        }
        assert dimensions["amount"]["hidden"] is True
        assert dimensions["amount"]["sql"] == "${TABLE}.amount"
        assert dimensions["amount"]["metrics"]["total_amount"]["type"] == "sum"
        # No datatype on `status`: the type is assumed and reported.
        assert dimensions["status"]["type"] == "string"
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.DIMENSION_TYPE_DEFAULTED
        ] == ["orders.status", "orders.amount", "orders.customer_id", "customers.customer_id"]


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
    model = OssieToLightdashConverter(dialect).convert(document).output["models"][0]
    return _column(model, "result")["meta"]["dimension"]["sql"]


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


def _postgres_aggregate_input(operand):
    document = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "sample",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": name, "datatype": "Integer", "expression": {"sql": name}} for name in ("x", "y")
        ]}],
        "metrics": [{"name": "total", "expression": {"sql": f"SUM({operand})"}}],
    })
    model = OssieToLightdashConverter(OssieDialect.POSTGRES).convert(document).output["models"][0]
    return model["meta"]["metrics"]["total"]["sql"]


def test_postgres_comparison_in_aggregate():
    assert _postgres_aggregate_input("GREATEST(events.x, events.y)") == (
        "CASE WHEN ${TABLE}.x IS NULL OR ${TABLE}.y IS NULL THEN NULL ELSE GREATEST(${TABLE}.x, ${TABLE}.y) END"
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


class TestReviewFindings:
    """Regressions from the apache/ossie-converters#7 review."""

    def test_stashed_join_resolves_references_by_dataset_name(self):
        """A stashed join names the Lightdash model; expressions name the
        Ossie dataset. When the two differ, the join must still make the
        dataset referenceable, or a cross-dataset metric is dropped with a
        false FIELD_REFERENCE_UNJOINED / CROSS_DATASET_METRIC_DROPPED."""
        store_sales = OssieDataset(
            name="sales_ds",
            source="public.store_sales",
            fields=[
                OssieField(name="customer_sk", expression=_ansi("customer_sk")),
                OssieField(name="amount", expression=_ansi("amount")),
            ],
            nonportable_extensions=[
                OssieNonportableExtension(
                    vendor_name="LIGHTDASH",
                    data={
                            "joins": [
                                {
                                    "join": "customer",
                                    "sql_on": "${store_sales.customer_sk} = ${customer.customer_sk} AND ${customer.active}",
                                }
                            ]
                        },
                )
            ],
        )
        customer = OssieDataset(
            name="customer_ds",
            source="public.customer",
            fields=[
                OssieField(name="customer_sk", expression=_ansi("customer_sk")),
                OssieField(name="segment", expression=_ansi("segment"), dimension=OssieDimension()),
            ],
        )
        document = OssieSemanticModel(
            version="0.3.0.dev0",
            name="sales",
            datasets=[store_sales, customer],
            metrics=[
                OssieMetric(
                    name="amount_per_customer",
                    expression=_ansi("SUM(sales_ds.amount) / COUNT(DISTINCT customer_ds.customer_sk)"),
                )
            ],
        )
        store_sales.fields.append(
            OssieField(
                name="customer_segment",
                expression=_ansi("customer_ds.segment"),
                dimension=OssieDimension(),
            )
        )
        result = OssieToLightdashConverter().convert(document)
        model = _model(result.output, "store_sales")
        assert model["meta"]["joins"][0]["join"] == "customer"
        assert _column(model, "customer_segment")["meta"]["dimension"]["sql"] == "${customer.segment}"
        assert model["meta"]["metrics"]["amount_per_customer"]["sql"] == (
            "SUM(${TABLE}.amount) / COUNT(DISTINCT ${customer.customer_sk})"
        )
        assert result.issues == []

    def test_self_join_keeps_the_models_own_columns_on_table(self):
        """A self-join registers the dataset as a join reference; the
        dataset's own mapping must still win for its own columns."""
        employees = OssieDataset(
            name="employees",
            source="hr.employees",
            fields=[
                OssieField(name="id", expression=_ansi("id")),
                OssieField(name="manager_id", expression=_ansi("manager_id")),
                OssieField(name="name", expression=_ansi("name"), dimension=OssieDimension()),
                OssieField(
                    name="name_upper",
                    expression=_ansi("UPPER(employees.name)"),
                    dimension=OssieDimension(),
                ),
            ],
        )
        document = OssieSemanticModel(
            version="0.3.0.dev0",
            name="hr",
            datasets=[employees],
            relationships=[
                OssieRelationship.model_validate(
                    {
                        "name": "reports_to",
                        "from": "employees",
                        "to": "employees",
                        "from_columns": ["manager_id"],
                        "to_columns": ["id"],
                        "nonportable_extensions": [
                            {"vendor_name": "LIGHTDASH", "data": {"alias": "manager"}}
                        ],
                    }
                )
            ],
            metrics=[OssieMetric(name="headcount", expression=_ansi("COUNT(DISTINCT employees.id)"))],
        )
        result = OssieToLightdashConverter().convert(document)
        model = _model(result.output, "employees")
        assert model["meta"]["joins"] == [
            {
                "join": "employees",
                "alias": "manager",
                "sql_on": "${employees.manager_id} = ${manager.id}",
                "relationship": "many-to-one",
            }
        ]
        assert _column(model, "name_upper")["meta"]["dimension"]["sql"] == "UPPER(${TABLE}.name)"
        assert _column(model, "id")["meta"]["metrics"]["headcount"] == {"type": "count_distinct"}
        assert result.issues == []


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
    model = OssieToLightdashConverter(dialect).convert(doc).output["models"][0]
    return _column(model, "rounded")["meta"]["dimension"]["sql"]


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


@pytest.mark.parametrize(("scale", "expected"), [
    ("1", "1"),
    ("events.digits", "CAST(${TABLE}.digits AS INTEGER)"),
])
def test_postgres_round_in_lightdash_aggregate(scale, expected):
    doc = _round_document({"sql": "ROUND(x, 1)"}).model_dump(exclude_none=True, by_alias=True)
    doc["datasets"][0]["fields"].append({"name": "digits", "datatype": "Integer", "expression": {"sql": "digits"}})
    doc["metrics"] = [{"name": "total", "expression": {"sql": f"SUM(ROUND(events.x, {scale}))"}}]
    model = OssieToLightdashConverter(OssieDialect.POSTGRES).convert(OssieSemanticModel.model_validate(doc))
    assert model.output["models"][0]["meta"]["metrics"]["total"]["sql"] == (
        f"ROUND(CAST(${{TABLE}}.x AS NUMERIC), {expected})"
    )


class TestSecondReviewFindings:
    """Regressions from the second round of the apache/ossie-converters#7 review."""

    def test_cross_model_metric_goes_back_on_the_model_it_came_from(self):
        """A metric on `orders` whose expression reads only `customers`
        columns must export on `orders` again: on `customers` the same SQL
        aggregates over a different set of rows."""
        document = _document()
        tampered = document.model_copy(deep=True).model_copy(
            update={
                "metrics": [
                    OssieMetric(
                        name="orders_customer_count",
                        expression=_ansi("COUNT(DISTINCT customers.customer_id)"),
                        nonportable_extensions=[
                            OssieNonportableExtension(
                                vendor_name="LIGHTDASH",
                                data={"name": "customer_count", "model": "orders"},
                            )
                        ],
                    )
                ]
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "customer_count": {"type": "count_distinct", "sql": "${customers.customer_id}"}
        }
        assert "metrics" not in _model(result.output, "customers").get("meta", {})
        assert result.issues == []

    def test_stashed_model_that_cannot_reach_a_dataset_falls_back_to_the_heuristic(self):
        """`customers` does not join `orders`, so a metric stashed on
        `customers` that reads `orders` goes on `orders` as before."""
        document = _document()
        tampered = document.model_copy(deep=True).model_copy(
            update={
                "metrics": [
                    OssieMetric(
                        name="customers_order_total",
                        expression=_ansi("SUM(orders.amount)"),
                        nonportable_extensions=[
                            OssieNonportableExtension(
                                vendor_name="LIGHTDASH",
                                data={"name": "order_total", "model": "customers"},
                            )
                        ],
                    )
                ]
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert _column(_model(result.output, "orders"), "amount")["meta"]["metrics"] == {
            "order_total": {"type": "sum"}
        }
        assert result.issues == []

    def test_cross_model_metric_round_trips_to_its_own_model(self):
        """Lightdash -> Ossie -> Lightdash keeps a metric on the model that
        declares it, even when its SQL only references the joined model."""
        project = {
            "version": 2,
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "joins": [
                            {
                                "join": "customers",
                                "sql_on": "${orders.customer_id} = ${customers.customer_id}",
                            }
                        ],
                        "metrics": {
                            "active_customers": {
                                "type": "count_distinct",
                                "sql": "${customers.customer_id}",
                            },
                            "customer_tenure": {
                                "type": "number",
                                "sql": "SUM(${customers.tenure_days}) / NULLIF(COUNT(${customers.customer_id}), 0)",
                            },
                        },
                    },
                    "columns": [{"name": "customer_id"}, {"name": "amount"}],
                },
                {
                    "name": "customers",
                    "columns": [{"name": "customer_id"}, {"name": "tenure_days"}],
                },
            ],
        }
        imported = LightdashToOssieConverter().convert(
            project, schema="marts", semantic_model_name="sales"
        )
        assert imported.issues == []
        exported = OssieToLightdashConverter().convert(imported.output)
        assert exported.issues == []
        assert _model(exported.output, "orders")["meta"]["metrics"] == {
            "active_customers": {"type": "count_distinct", "sql": "${customers.customer_id}"},
            "customer_tenure": {
                "type": "number",
                "sql": "SUM(${customers.tenure_days}) / NULLIF(COUNT(${customers.customer_id}), 0)",
            },
        }
        assert "metrics" not in _model(exported.output, "customers").get("meta", {})

    def test_compound_percentile_expression_is_a_sql_metric(self):
        """Two percentiles added together are not one `percentile` metric."""
        document = _document()
        expression = (
            "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY orders.amount)"
            " - PERCENTILE_CONT(0.1) WITHIN GROUP (ORDER BY orders.amount)"
        )
        tampered = document.model_copy(deep=True).model_copy(
            update={"metrics": [OssieMetric(name="amount_spread", expression=_ansi(expression))]}
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert "metrics" not in _column(_model(result.output, "orders"), "amount").get("meta", {})
        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "amount_spread": {
                "type": "number",
                "sql": (
                    "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY ${TABLE}.amount)"
                    " - PERCENTILE_CONT(0.1) WITHIN GROUP (ORDER BY ${TABLE}.amount)"
                ),
            }
        }
        assert result.issues == []

    def test_metrics_that_strip_to_the_same_name_are_both_kept(self):
        """`revenue` and `orders_revenue` on `orders` both want the Lightdash
        name `revenue`. The second keeps its full name and is reported, rather
        than overwriting the first."""
        document = _document()
        tampered = document.model_copy(deep=True).model_copy(
            update={
                "metrics": [
                    OssieMetric(name="revenue", expression=_ansi("SUM(orders.amount)")),
                    OssieMetric(
                        name="orders_revenue",
                        expression=_ansi("SUM(orders.amount) - SUM(orders.completed_count)"),
                    ),
                ]
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        orders = _model(result.output, "orders")
        assert _column(orders, "amount")["meta"]["metrics"] == {"revenue": {"type": "sum"}}
        assert orders["meta"]["metrics"] == {
            "orders_revenue": {
                "type": "number",
                "sql": "SUM(${TABLE}.amount) - SUM(${TABLE}.completed_count)",
            }
        }
        collisions = [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.METRIC_NAME_COLLISION
        ]
        assert len(collisions) == 1
        assert collisions[0].startswith("orders_revenue ")
        assert "'revenue'" in collisions[0] and "'orders_revenue'" in collisions[0]

    def test_metric_names_from_the_extension_that_collide_are_suffixed(self):
        """When the colliding name comes from the extension, the full Ossie
        name can collide too, so the metric gets a suffix."""
        document = _document()
        named = lambda name: [  # noqa: E731
            OssieNonportableExtension(vendor_name="LIGHTDASH", data={"name": name})
        ]
        tampered = document.model_copy(deep=True).model_copy(
            update={
                "metrics": [
                    OssieMetric(name="revenue", expression=_ansi("SUM(orders.amount)")),
                    OssieMetric(
                        name="revenue_2",
                        expression=_ansi("MAX(orders.amount)"),
                        nonportable_extensions=named("revenue"),
                    ),
                    OssieMetric(
                        name="revenue_3",
                        expression=_ansi("MIN(orders.amount)"),
                        nonportable_extensions=named("revenue_2"),
                    ),
                ]
            }
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert _column(_model(result.output, "orders"), "amount")["meta"]["metrics"] == {
            "revenue": {"type": "sum"},
            "revenue_2": {"type": "max"},
            "revenue_3": {"type": "min"},
        }
        assert [
            issue.issue_type for issue in result.issues
        ] == [ConverterIssueType.METRIC_NAME_COLLISION] * 2

    def test_string_literals_and_longer_paths_are_not_rewritten(self):
        """`orders` inside a string literal is data, and `orders` inside
        `warehouse.orders.id` is a schema; neither is a dataset reference."""
        document = _document()
        expression = (
            "SUM(CASE WHEN orders.status = 'see orders.total' "
            "THEN warehouse.orders.id ELSE 0 END)"
        )
        tampered = document.model_copy(deep=True).model_copy(
            update={"metrics": [OssieMetric(name="literal_metric", expression=_ansi(expression))]}
        )
        result = OssieToLightdashConverter().convert(tampered)
        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "literal_metric": {
                "type": "sum",
                "sql": (
                    "CASE WHEN ${TABLE}.status = 'see orders.total' "
                    "THEN warehouse.orders.id ELSE 0 END"
                ),
            }
        }
        assert result.issues == []

    def test_a_dataset_named_only_in_a_literal_is_not_a_cross_dataset_reference(self):
        """A dimension whose SQL mentions `customers` inside a string must not
        raise FIELD_REFERENCE_UNJOINED, and a metric that does so must not be
        dropped as cross-dataset."""
        document = _document()
        tampered = document.model_copy(deep=True)
        tampered = tampered.model_copy(
            update={
                "relationships": [],
                "metrics": [
                    OssieMetric(
                        name="orders_label_count",
                        expression=_ansi("COUNT(CASE WHEN orders.status = 'customers.vip' THEN 1 END)"),
                    )
                ],
            }
        )
        tampered.datasets[0].fields.append(
            OssieField(
                name="source_note",
                expression=_ansi("'from customers.table' || orders.status"),
                dimension=OssieDimension(),
            )
        )
        result = OssieToLightdashConverter().convert(tampered)
        orders = _model(result.output, "orders")
        assert _column(orders, "source_note")["meta"]["dimension"]["sql"] == (
            "'from customers.table' || ${TABLE}.status"
        )
        assert orders["meta"]["metrics"]["label_count"]["sql"] == (
            "CASE WHEN ${TABLE}.status = 'customers.vip' THEN 1 END"
        )
        assert result.issues == []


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
    model = OssieToLightdashConverter(dialect).convert(document).output["models"][0]
    return _column(model, "result")["meta"]["dimension"]["sql"]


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


def _postgres_division_input(operand):
    document = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "sample",
        "datasets": [{"name": "events", "source": "public.events", "fields": [
            {"name": name, "datatype": "Integer", "expression": {"sql": name}} for name in ("x", "y")
        ]}],
        "metrics": [{"name": "total", "expression": {"sql": f"SUM({operand})"}}],
    })
    model = OssieToLightdashConverter(OssieDialect.POSTGRES).convert(document).output["models"][0]
    return model["meta"]["metrics"]["total"]["sql"]


def test_postgres_division_in_aggregate():
    assert _postgres_division_input("events.x / events.y") == "${TABLE}.x * CAST(1 AS NUMERIC) / ${TABLE}.y"


class TestDatasetScopedMetrics:
    """`datasets[].metrics` (core-spec 0.3.0.dev0) export like model-scoped
    metrics, always on their own dataset's model."""

    def _document(self, *metrics):
        document = _document()
        datasets = [
            document.datasets[0].model_copy(update={"metrics": list(metrics)}),
            *document.datasets[1:],
        ]
        return document.model_copy(update={"datasets": datasets, "metrics": []})

    def test_aggregation_over_a_field_becomes_a_column_metric(self):
        document = self._document(
            OssieMetric(name="total_amount", expression=_ansi("SUM(amount)"), description="Total")
        )
        result = OssieToLightdashConverter().convert(document)
        assert _column(_model(result.output, "orders"), "amount")["meta"]["metrics"] == {
            "total_amount": {"description": "Total", "type": "sum"}
        }
        assert result.issues == []

    def test_expression_fields_are_qualified_with_table(self):
        document = self._document(
            OssieMetric(
                name="amount_per_customer",
                expression=_ansi("SUM(amount) / NULLIF(COUNT(DISTINCT customer_id), 0)"),
            ),
            OssieMetric(
                name="orders_completed_amount",
                expression=_ansi("SUM(CASE WHEN status = 'completed' THEN amount ELSE 0 END)"),
            ),
        )
        result = OssieToLightdashConverter().convert(document)
        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "amount_per_customer": {
                "type": "number",
                "sql": "SUM(${TABLE}.amount) / NULLIF(COUNT(DISTINCT ${TABLE}.customer_id), 0)",
            },
            "completed_amount": {
                "type": "sum",
                "sql": "CASE WHEN ${TABLE}.status = 'completed' THEN ${TABLE}.amount ELSE 0 END",
            },
        }
        assert result.issues == []

    def test_source_columns_remain_raw_table_columns_not_calculated_fields(self):
        """`source.amount` is the raw source column, not the `amount` field.

        Lightdash has no separate source-column namespace.  Rendering it as
        `${TABLE}.amount` preserves the raw warehouse binding; attaching the
        metric to the calculated field would instead aggregate that field's
        expression.
        """
        document = self._document(
            OssieMetric(name="total_source_amount", expression=_ansi("SUM(SOURCE.amount)"))
        ).model_copy(deep=True)
        document.datasets[0].fields[2] = document.datasets[0].fields[2].model_copy(
            update={"expression": _ansi("amount_cents / 100")}
        )

        result = OssieToLightdashConverter().convert(document)

        orders = _model(result.output, "orders")
        assert "metrics" not in _column(orders, "amount").get("meta", {})
        assert orders["meta"]["metrics"] == {
            "total_source_amount": {"type": "sum", "sql": "${TABLE}.amount"}
        }
        assert result.issues == []

    def test_source_column_metric_round_trips_past_a_same_named_dimension(self):
        document = self._document(
            OssieMetric(name="raw_total", expression=_ansi("SUM(source.amount)")),
            OssieMetric(name="calculated_total", expression=_ansi("SUM(amount)")),
        ).model_copy(deep=True)
        document.datasets[0].fields[2] = document.datasets[0].fields[2].model_copy(
            update={
                "expression": _ansi("amount_cents / 100"),
                "dimension": OssieDimension(),
            }
        )

        exported = OssieToLightdashConverter().convert(document)
        reimported = LightdashToOssieConverter().convert(
            exported.output,
            database="analytics_db",
            schema="marts",
            semantic_model_name="sales",
        )
        assert [
            metric.expression.nonportable_dialects[0].expression
            for metric in reimported.output.datasets[0].metrics
        ] == ["SUM(source.amount)"]
        assert [
            metric.expression.nonportable_dialects[0].expression
            for metric in reimported.output.metrics
        ] == ["SUM(orders.amount)"]
        reexported = OssieToLightdashConverter().convert(reimported.output)

        orders = _model(reexported.output, "orders")
        assert orders["meta"]["metrics"] == {
            "raw_total": {"type": "sum", "sql": "${TABLE}.amount"}
        }
        assert _column(orders, "amount")["meta"]["metrics"] == {
            "calculated_total": {"type": "sum"}
        }
        assert reimported.issues == []

    def test_source_columns_rewrite_only_outside_literals(self):
        document = self._document(
            OssieMetric(
                name="source_status_amount",
                expression=_ansi(
                    "SUM(CASE WHEN source.status = 'source.amount' THEN source.amount ELSE 0 END)"
                ),
            )
        )

        result = OssieToLightdashConverter().convert(document)

        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "source_status_amount": {
                "type": "sum",
                "sql": (
                    "CASE WHEN ${TABLE}.status = 'source.amount' "
                    "THEN ${TABLE}.amount ELSE 0 END"
                ),
            }
        }
        assert result.issues == []

    @pytest.mark.parametrize(
        ("expression", "expected_sql"),
        [
            ("SUM(source . amount)", "${TABLE}.amount"),
            ("SUM(source.\"amount\")", '${TABLE}."amount"'),
        ],
    )
    def test_source_columns_rewrite_whitespace_and_quoted_identifiers(
        self, expression, expected_sql
    ):
        document = self._document(
            OssieMetric(name="source_amount", expression=_ansi(expression))
        )

        result = OssieToLightdashConverter().convert(document)

        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "source_amount": {"type": "sum", "sql": expected_sql}
        }
        assert result.issues == []

    @pytest.mark.parametrize("literal", ["$$source.amount$$", "$q$source.amount$q$"])
    def test_source_columns_preserve_dollar_quoted_literals(self, literal):
        document = self._document(
            OssieMetric(
                name="source_status_amount",
                expression=_ansi(
                    f"SUM(CASE WHEN source.status = {literal} THEN source.amount ELSE 0 END)"
                ),
            )
        )

        result = OssieToLightdashConverter().convert(document)

        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "source_status_amount": {
                "type": "sum",
                "sql": (
                    f"CASE WHEN ${{TABLE}}.status = {literal} "
                    "THEN ${TABLE}.amount ELSE 0 END"
                ),
            }
        }
        assert result.issues == []

    def test_source_named_dataset_keeps_source_column_off_calculated_field(self):
        """The source qualifier wins even when the dataset is named `source`."""
        source = OssieDataset(
            name="source",
            source="analytics_db.marts.raw_source",
            fields=[
                OssieField(
                    name="amount",
                    expression=_ansi("amount_cents / 100"),
                    dimension=OssieDimension(),
                )
            ],
            metrics=[
                OssieMetric(
                    name="total_source_amount",
                    expression=_ansi("SUM(source.amount)"),
                )
            ],
        )
        document = OssieSemanticModel(
            version="0.3.0.dev0", name="source_model", datasets=[source]
        )

        exported = OssieToLightdashConverter().convert(document)

        model = _model(exported.output, "raw_source")
        assert "metrics" not in _column(model, "amount").get("meta", {})
        assert model["meta"]["metrics"] == {
            "total_source_amount": {"type": "sum", "sql": "${TABLE}.amount"}
        }

        reimported = LightdashToOssieConverter().convert(
            exported.output,
            database="analytics_db",
            schema="marts",
            semantic_model_name="source_model",
        )
        assert reimported.issues == []
        assert [
            metric.expression.nonportable_dialects[0].expression
            for metric in reimported.output.datasets[0].metrics
        ] == ["SUM(source.amount)"]
        reexported = OssieToLightdashConverter().convert(reimported.output)
        assert _model(reexported.output, "raw_source")["meta"]["metrics"] == {
            "total_source_amount": {"type": "sum", "sql": "${TABLE}.amount"}
        }

        # Qualifying a bare field adds the same prefix internally. It must
        # still bind to the calculated dimension, not to the raw column.
        source.metrics[0] = source.metrics[0].model_copy(update={"expression": _ansi("SUM(amount)")})
        bare = OssieToLightdashConverter().convert(document)
        column = _column(_model(bare.output, "raw_source"), "amount")
        assert column["meta"]["metrics"] == {"total_source_amount": {"type": "sum"}}

    def test_model_metric_named_source_remains_a_dataset_reference(self):
        """A model-level `source.amount` is a real dataset reference, not a source column."""
        document = _document().model_copy(deep=True)
        source = OssieDataset(
            name="source",
            source="analytics_db.marts.source",
            fields=[OssieField(name="amount", expression=_ansi("amount"))],
        )
        document = document.model_copy(
            update={
                "datasets": [*document.datasets, source],
                "relationships": [
                    *document.relationships,
                    OssieRelationship.model_validate(
                        {
                            "name": "orders_to_source",
                            "from": "orders",
                            "to": "source",
                            "from_columns": ["customer_id"],
                            "to_columns": ["amount"],
                        }
                    ),
                ],
                "metrics": [
                    OssieMetric(
                        name="orders_source_amount",
                        expression=_ansi("SUM(source.amount)"),
                        nonportable_extensions=[
                            OssieNonportableExtension(
                                vendor_name="LIGHTDASH",
                                data={"model": "orders"},
                            )
                        ],
                    )
                ],
            }
        )

        result = OssieToLightdashConverter().convert(document)

        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "source_amount": {"type": "sum", "sql": "${source.amount}"}
        }
        assert result.issues == []

    def test_dataset_scoped_metric_stays_on_its_dataset(self):
        """Even with no dataset reference in the expression, and more than one
        dataset in the document, the metric is placed, not dropped."""
        document = self._document(OssieMetric(name="order_count", expression=_ansi("COUNT(*)")))
        result = OssieToLightdashConverter().convert(document)
        assert _model(result.output, "orders")["meta"]["metrics"] == {
            "order_count": {"type": "number", "sql": "COUNT(*)"}
        }
        assert "metrics" not in _model(result.output, "customers").get("meta", {})
        assert result.issues == []

    def test_dataset_scoped_metric_round_trips_as_a_model_scoped_metric(self):
        document = self._document(
            OssieMetric(name="total_amount", expression=_ansi("SUM(amount)"))
        )
        exported = OssieToLightdashConverter().convert(document)
        reimported = LightdashToOssieConverter().convert(
            exported.output, database="analytics_db", schema="marts", semantic_model_name="sales"
        )
        assert reimported.issues == []
        metrics = {
            metric.name: metric.expression.nonportable_dialects[0].expression
            for metric in reimported.output.metrics
        }
        assert metrics == {"orders_total_amount": "SUM(orders.amount)"}


@pytest.mark.parametrize("cardinality,native", [
    ("ManyToOne", "many-to-one"), ("OneToMany", "one-to-many"), ("OneToOne", "one-to-one"),
])
@pytest.mark.parametrize("models_format", [False, True])
@pytest.mark.parametrize("residual", ["", " AND ${orders.amount} > 0"])
def test_relationship_cardinality_overrides_stale_native_metadata(cardinality, native, models_format, residual):
    document = _document()
    rel = document.relationships[0].model_dump(mode="json", by_alias=True)
    rel["cardinality"] = cardinality
    rel["nonportable_extensions"] = [{"vendor_name": "LIGHTDASH", "data": {
        "relationship": "many-to-one", "alias": "buyer", "label": "Buyer",
    }}]
    document.relationships[0] = OssieRelationship.model_validate(rel)
    if residual:
        document.datasets[0] = document.datasets[0].model_copy(update={"nonportable_extensions": [
            OssieNonportableExtension(vendor_name="LIGHTDASH", data={"joins": [{
                "join": "customers", "alias": "buyer", "label": "Buyer",
                "relationship": "many-to-one",
                "sql_on": "${orders.customer_id} = ${buyer.customer_id}" + residual,
            }]})
        ]})
    converter = OssieToLightdashConverter()
    if models_format:
        output = converter.convert_models(document).output
        join = next(m for m in output if m["name"] == "orders")["joins"][0]
    else:
        output = converter.convert(document).output
        join = _model(output, "orders")["meta"]["joins"][0]
    assert join["relationship"] == native
    assert join["join"] == "customers"
    assert join["alias"] == "buyer"
    assert join["label"] == "Buyer"
    assert join["sql_on"] == "${orders.customer_id} = ${buyer.customer_id}" + residual


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("field", ["amount", "AMOUNT"])
def test_simple_metric_uses_declared_column_spelling(scoped, field):
    operand = field if scoped else f"orders.{field}"
    metric = OssieMetric(name="total", expression=OssieExpression(sql=f"SUM({operand})"))
    raw = OssieMetric(name="physical", expression=OssieExpression(sql="SUM(source.AMOUNT)"))
    dataset = OssieDataset(
        name="orders", source="public.orders",
        fields=[OssieField(name="amount", expression=OssieExpression(sql="net_amount"))],
        metrics=[raw, metric] if scoped else [raw],
    )
    doc = OssieSemanticModel(name="billing", datasets=[dataset], metrics=None if scoped else [metric])
    result = OssieToLightdashConverter().convert(doc)
    model = _model(result.output, "orders")
    assert _column(model, "amount")["meta"]["metrics"] == {"total": {"type": "sum"}}
    assert model["meta"]["metrics"] == {"physical": {"type": "sum", "sql": "${TABLE}.AMOUNT"}}
    assert not result.issues


def _opaque_expression(*alternatives):
    # On older SDKs the exact uppercase spelling is a supported legacy entry.
    label = "ossie_sql_2026" if hasattr(OssieDialect, "OSSIE_SQL_2026") else "OSSIE_SQL_2026"
    return OssieExpression(
        nonportable_dialects=[
            OssieDialectExpression(dialect=label, expression="wrong"),
            *alternatives,
        ]
    )


@pytest.mark.parametrize("native", [False, True])
def test_opaque_only_field_and_metrics_are_omitted(native):
    document = _document()
    orders = document.datasets[0]
    orders.fields.append(OssieField(name="unavailable", expression=_opaque_expression()))
    document.datasets[0] = orders.model_copy(update={"metrics": [OssieMetric(name="local_metric", expression=_opaque_expression())]})
    document = document.model_copy(update={"metrics": [OssieMetric(name="global_metric", expression=_opaque_expression())]})
    converter = OssieToLightdashConverter()
    result = converter.convert_models(document) if native else converter.convert(document)
    model = result.output[0] if native else result.output["models"][0]
    assert all(item["name"] != "unavailable" for item in model["dimensions" if native else "columns"])
    assert "metrics" not in (model if native else model.get("meta", {}))
    assert {
        issue.element_name for issue in result.issues
        if issue.issue_type is ConverterIssueType.NO_USABLE_DIALECT
    } == {"unavailable", "local_metric", "global_metric"}


@pytest.mark.parametrize(
    "alternative,warning", [("ANSI_SQL", False), ("BIGQUERY", False), ("SNOWFLAKE", True)]
)
def test_opaque_entry_cannot_supply_a_fallback(alternative, warning):
    document = _document()
    document.datasets[0].fields[1] = OssieField(
        name="status",
        expression=_opaque_expression(
            OssieDialectExpression(dialect=alternative, expression="LOWER(status)")
        ),
    )
    result = OssieToLightdashConverter(OssieDialect.BIGQUERY).convert(document)
    column = _column(_model(result.output, "orders"), "status")
    assert column["meta"]["dimension"]["sql"] == "LOWER(status)"
    assert any(
        issue.issue_type is ConverterIssueType.DIALECT_UNAVAILABLE and issue.element_name == "status"
        for issue in result.issues
    ) is warning


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("target", [False, True])
@pytest.mark.parametrize("name", ["masse", "maße", "MASSE"])
def test_join_uses_first_declared_field_on_each_side(reverse, target, name):
    doc = _document()
    doc.metrics.clear()
    fields = [
        OssieField(name="masse", expression=_ansi("price")),
        OssieField(name="maße", expression=_ansi("tax")),
    ]
    if reverse:
        fields.reverse()
    if target:
        doc.datasets[1].fields[:] = fields
        doc.relationships[0].to_columns[:] = [name]
    else:
        doc.datasets[0].fields[:] = fields
        doc.relationships[0].from_columns[:] = [name]
    result = OssieToLightdashConverter().convert_models(doc)
    first = fields[0].name
    left, right = ("customer_id", first) if target else (first, "customer_id")
    assert result.output[0]["joins"][0]["sql_on"] == f"${{orders.{left}}} = ${{customers.{right}}}"
    assert any(i.issue_type is ConverterIssueType.FIELD_NAME_CASE_COLLISION for i in result.issues)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("composite", [False, True])
@pytest.mark.parametrize("key", ["masse", "maße", "MASSE", "CUSTOMER_ID"])
def test_primary_key_and_join_resolve_the_same_field(reverse, composite, key):
    doc = _document()
    doc.metrics.clear()
    orders = doc.datasets[0]
    orders.fields.extend([
        OssieField(name="masse", expression=_ansi("price")),
        OssieField(name="maße", expression=_ansi("tax")),
    ])
    if reverse:
        orders.fields.reverse()
    keys = ["order_date", key] if composite else [key]
    doc.datasets[0] = orders.model_copy(update={"primary_key": keys})
    doc.relationships[0].from_columns[:] = [key]

    result = OssieToLightdashConverter().convert_models(doc)
    model = result.output[0]
    expected = "customer_id" if key == "CUSTOMER_ID" else ("maße" if reverse else "masse")
    assert model["primary_key"] == (["order_date", expected] if composite else expected)
    assert model["joins"][0]["sql_on"] == f"${{orders.{expected}}} = ${{customers.customer_id}}"


def test_omitted_composite_join_does_not_reserve_an_alias():
    doc = _document()
    doc.metrics.clear()
    doc.datasets[0].fields.extend([
        OssieField(name="masse", expression=_opaque_expression()),
        OssieField(name="maße", expression=_ansi("tax")),
    ])
    doc.datasets[1].fields.append(OssieField(name="region", expression=_ansi("region")))
    doc.relationships.insert(0, doc.relationships[0].model_copy(update={
        "name": "incomplete", "from_columns": ["customer_id", "MASSE"],
        "to_columns": ["customer_id", "region"],
    }))
    result = OssieToLightdashConverter().convert_models(doc)
    join, = result.output[0]["joins"]
    assert "alias" not in join
    assert join["sql_on"] == "${orders.customer_id} = ${customers.customer_id}"
    assert [i.element_name for i in result.issues
            if i.issue_type is ConverterIssueType.FIELD_OMITTED] == ["incomplete"]


@pytest.mark.parametrize("name", ["masse", "maße"])
def test_join_does_not_substitute_a_field_for_an_omitted_first_match(name):
    doc = _document()
    doc.metrics.clear()
    doc.datasets[0].fields[:] = [
        OssieField(name="masse", expression=_opaque_expression()),
        OssieField(name="maße", expression=_ansi("tax")),
    ]
    doc.relationships[0].from_columns[:] = [name]
    result = OssieToLightdashConverter().convert_models(doc)
    assert not result.output[0].get("joins")
    assert any(i.issue_type is ConverterIssueType.FIELD_OMITTED for i in result.issues)


@pytest.mark.parametrize("names", [("maße", "masse"), ("cust", "Cust")])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("omitted", [None, 0, 1])
@pytest.mark.parametrize("local", [True, False])
def test_aggregate_key_and_join_share_the_first_declaration(names, reverse, omitted, local):
    doc = _document()
    orders = doc.datasets[0]
    fields = [OssieField(name=n, expression=_ansi(sql)) for n, sql in zip(names, ("price", "tax"))]
    if reverse:
        fields.reverse()
    if omitted is not None:
        fields[omitted] = fields[omitted].model_copy(update={"expression": _opaque_expression()})
    ref = names[1]
    metric = OssieMetric(name="total", expression=_ansi(f"SUM({'' if local else 'orders.'}{ref})"))
    doc.datasets[0] = orders.model_copy(update={
        "fields": fields, "primary_key": [ref], "metrics": [metric] if local else [],
    })
    doc.metrics[:] = [] if local else [metric]
    doc.relationships[0].from_columns[:] = [ref]
    result = OssieToLightdashConverter().convert_models(doc)
    model = result.output[0]
    if omitted == 0:
        assert "primary_key" not in model
        assert not model.get("joins")
        assert not model.get("metrics")
        assert all(not d.get("metrics") for d in model["dimensions"])
        assert any(i.issue_type is ConverterIssueType.FIELD_OMITTED and i.element_name == "total"
                   for i in result.issues)
    else:
        first = fields[0].name
        assert model["primary_key"] == first
        assert model["joins"][0]["sql_on"] == f"${{orders.{first}}} = ${{customers.customer_id}}"
        assert [d["name"] for d in model["dimensions"] if "total" in d.get("metrics", {})] == [first]


def test_omitted_field_does_not_leave_a_partial_key_join_or_dependent_metric():
    document = _document()
    orders = document.datasets[0]
    orders.fields[-1] = OssieField(name="customer_id", expression=_opaque_expression())
    document.datasets[0] = orders.model_copy(update={
        "primary_key": ["order_date", "customer_id"],
        "metrics": [OssieMetric(name="local_count", expression=_ansi("COUNT(customer_id)"))],
    })
    document.metrics.append(
        OssieMetric(name="global_count", expression=_ansi("COUNT(orders.customer_id)"))
    )
    result = OssieToLightdashConverter().convert(document)
    meta = _model(result.output, "orders")["meta"]
    assert "primary_key" not in meta and "joins" not in meta
    assert "global_count" not in meta["metrics"] and "local_count" not in meta["metrics"]
    assert {
        issue.element_name for issue in result.issues
        if issue.issue_type is ConverterIssueType.FIELD_OMITTED
    } == {"orders", "orders_to_customers", "local_count", "global_count"}


@pytest.mark.parametrize("scoped", [True, False])
def test_omitted_field_does_not_rebind_a_bare_metric_to_a_raw_column(scoped):
    metric = OssieMetric(name="total", expression=_ansi("SUM(amount)"))
    dataset = OssieDataset(
        name="orders", source="public.orders",
        fields=[OssieField(name="amount", expression=_opaque_expression())],
        metrics=[metric] if scoped else [],
    )
    doc = OssieSemanticModel(name="billing", datasets=[dataset], metrics=[] if scoped else [metric])
    result = OssieToLightdashConverter().convert(doc)
    assert "metrics" not in _model(result.output, "orders").get("meta", {})
    assert any(i.issue_type is ConverterIssueType.FIELD_OMITTED and i.element_name == "total" for i in result.issues)


def test_omitted_field_keeps_an_exact_match_and_an_explicit_source_reference():
    dataset = OssieDataset(
        name="source", source="public.orders",
        fields=[
            OssieField(name="AMOUNT", expression=_ansi("net_amount")),
            OssieField(name="amount", expression=_opaque_expression()),
        ],
        primary_key=["AMOUNT"],
        metrics=[
            OssieMetric(name="modeled", expression=_ansi("SUM(AMOUNT)")),
            OssieMetric(name="physical", expression=_ansi("SUM(source.amount)")),
        ],
    )
    result = OssieToLightdashConverter().convert(OssieSemanticModel(name="billing", datasets=[dataset]))
    model = result.output["models"][0]
    assert model["meta"]["primary_key"] == "AMOUNT"
    assert _column(model, "AMOUNT")["meta"]["metrics"] == {"modeled": {"type": "sum"}}
    assert model["meta"]["metrics"]["physical"]["sql"] == "${TABLE}.amount"


def test_legacy_portable_entry_follows_the_sdk():
    document = _document()
    document.datasets[0].fields[1] = OssieField(
        name="status",
        expression=OssieExpression(nonportable_dialects=[
            OssieDialectExpression(dialect="OSSIE_SQL_2026", expression="LOWER(status)"),
            OssieDialectExpression(dialect="ANSI_SQL", expression="UPPER(status)"),
        ]),
    )
    result = OssieToLightdashConverter(OssieDialect.BIGQUERY).convert(document)
    expected = "LOWER(status)" if hasattr(OssieDialect, "OSSIE_SQL_2026") else "UPPER(status)"
    assert _column(_model(result.output, "orders"), "status")["meta"]["dimension"]["sql"] == expected


@pytest.mark.parametrize("method", ["convert", "convert_models"])
def test_structured_source_is_rejected_in_both_export_formats(method):
    raw = _document().model_dump(mode="json", by_alias=True, exclude_none=True)
    raw["datasets"][0]["source"] = {"kind": "table", "identifier": ["marts", "sales.orders"]}
    document = OssieSemanticModel.model_validate(raw)
    with pytest.raises(ValueError, match="^Dataset 'orders' requires a source string for Lightdash export$"):
        getattr(OssieToLightdashConverter(), method)(document)


@pytest.mark.parametrize(("part", "interval", "date_result"), [
    ("year", "1 YEAR", True), ("quarter", "3 MONTH", True), ("month", "1 MONTH", True),
    ("week", "7 DAY", True), ("day", "1 DAY", True), ("hour", "1 HOUR", False),
    ("minute", "1 MINUTE", False), ("second", "1 SECOND", False),
])
def test_postgres_dateadd_dimension(part, interval, date_result):
    result = _export_date_part_dimension({"sql": f"DateAdd({part}, -1, d)"}, OssieDialect.POSTGRES)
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
    assert _export_date_part_dimension({"sql": sql}, OssieDialect.POSTGRES) == sql


def test_postgres_dateadd_preserves_explicit_sql():
    portable = "DATEADD(day, 1, d)"
    native = "DATEADD(day, 2, d)"
    override = {"sql": portable, "nonportable_dialects": [{"dialect": "POSTGRES", "expression": native}]}
    assert _export_date_part_dimension(override, OssieDialect.POSTGRES) == native
    assert _export_date_part_dimension({"sql": portable}, OssieDialect.SNOWFLAKE) == portable
    fallback = {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": native}]}
    assert _export_date_part_dimension(fallback, OssieDialect.POSTGRES) == native


def test_postgres_dateadd_nested_calls_preserve_operands():
    sql = "DATEADD(hour, COALESCE(n, 0) + 1, DATEADD(quarter, -2, d))"
    result = _export_date_part_dimension({"sql": sql}, OssieDialect.POSTGRES)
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
    result = _export_date_part_dimension({"sql": sql}, OssieDialect.POSTGRES)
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
    result = _export_date_part_dimension({"sql": sql}, OssieDialect.POSTGRES)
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
    models = OssieToLightdashConverter(OssieDialect.POSTGRES).convert_models(doc).output
    sql = next(m for m in models if m["name"] == "events")["metrics"]["latest"]["sql"]
    assert "INTERVAL '3 MONTH'" in sql
    assert (" AS DATE)" in sql) == (datatype == "Date")


def test_postgres_dateadd_preserves_literals_comments_and_multiple_calls():
    sql = (
        "CASE WHEN status = 'it''s DATEADD(day, 1, d)' "
        "THEN DATEADD(day, /* , ) */ n + 1, d) ELSE DATEADD(week, -1, d) END"
    )
    assert _export_date_part_dimension({"sql": sql}, OssieDialect.POSTGRES) == (
        "CASE WHEN status = 'it''s DATEADD(day, 1, d)' "
        "THEN CAST((( /* , ) */ n + 1) * INTERVAL '1 DAY' + (d)) AS DATE) "
        "ELSE CAST(((-1) * INTERVAL '7 DAY' + (d)) AS DATE) END"
    )


def test_postgres_dateadd_with_extraction_keeps_the_date_result():
    sql = "DATEADD(month, YEAR(d) - 2023, d)"
    assert _export_date_part_dimension({"sql": sql}, OssieDialect.POSTGRES) == (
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
    export = OssieToLightdashConverter(OssieDialect.POSTGRES)
    project = export.convert(doc).output
    returned = LightdashToOssieConverter(OssieDialect.POSTGRES).convert(project, schema="public").output
    for result in (project, export.convert(returned).output):
        sql = _column(result["models"][0], "shifted")["meta"]["dimension"]["sql"]
        assert "INTERVAL '1 MONTH'" in sql and "raw_d" in sql
        assert (" AS DATE)" in sql) == (datatype == "Date")


def test_postgres_dateadd_dataset_scoped_metric_uses_local_field_type():
    doc = _date_part_document({"sql": "d"})
    metric = OssieMetric(name="latest", expression=OssieExpression(sql="MAX(DATEADD(month, 1, d))"))
    dataset = doc.datasets[0].model_copy(update={"metrics": [metric]})
    doc = doc.model_copy(update={"datasets": [dataset]})
    model = OssieToLightdashConverter(OssieDialect.POSTGRES).convert_models(doc).output[0]
    sql = model["metrics"]["latest"]["sql"]
    assert "INTERVAL '1 MONTH'" in sql and " AS DATE)" in sql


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
    export = OssieToLightdashConverter(OssieDialect.POSTGRES)
    model = export.convert_models(doc).output[0]
    dbt = export.convert(doc).output["models"][0]
    for sql in (
        next(d["sql"] for d in model["dimensions"] if d["name"] == "next_ts"),
        _column(dbt, "next_ts")["meta"]["dimension"]["sql"],
    ):
        assert "created_at" in sql and "INTERVAL '1 DAY'" in sql
        assert (" AS DATE)" in sql) == (other in ("Date", None))


def test_postgres_dateadd_preserves_quoted_case():
    sql = 'DATEADD(day, 1, D) = DATEADD(day, 1, "D")'
    result = _export_date_part_dimension({"sql": sql}, OssieDialect.POSTGRES)
    left, right = result.split(" = ")
    assert " AS DATE)" in left and " AS DATE)" not in right
    assert '(D)' in left and '("D")' in right


@pytest.mark.parametrize("operand", ["d", "D", "events.d", "events.D"])
def test_postgres_dateadd_single_dataset_metric(operand):
    doc = _date_part_document({"sql": "1"})
    metric = OssieMetric(name="latest", expression=OssieExpression(sql=f"MAX(DATEADD(day, 1, {operand}))"))
    doc = doc.model_copy(update={"metrics": [metric]})
    model = OssieToLightdashConverter(OssieDialect.POSTGRES).convert_models(doc).output[0]
    assert " AS DATE)" in model["metrics"]["latest"]["sql"]
