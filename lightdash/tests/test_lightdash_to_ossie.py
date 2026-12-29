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

from ossie import OssieDataType, OssieDialect

from ossie_lightdash import ConverterIssueType, LightdashToOssieConverter, OssieToLightdashConverter


@pytest.mark.parametrize("dialect,sql,expected", [
    (OssieDialect.ANSI_SQL, "CAST(x AS date)", "CAST(ds.x AS date)"),
    (OssieDialect.ANSI_SQL, "EXTRACT(year FROM d)", "EXTRACT(year FROM ds.d)"),
    (OssieDialect.SNOWFLAKE, "DATE_TRUNC(year, d)", "DATE_TRUNC(year, ds.d)"),
    (OssieDialect.BIGQUERY, "DATE_TRUNC(d, YEAR)", "DATE_TRUNC(ds.d, YEAR)"),
    (OssieDialect.ANSI_SQL, "DATE_TRUNC('year', d)", "DATE_TRUNC('year', ds.d)"),
    (OssieDialect.ANSI_SQL, "other.col + other . col + x", "other.col + other . col + ds.x"),
    (OssieDialect.ANSI_SQL, "date + year + other", "ds.date + ds.year + ds.other"),
    (OssieDialect.SNOWFLAKE, "x::date", "ds.x::date"),
    (OssieDialect.ANSI_SQL, "CAST(x AS DECIMAL(10, 2))", "CAST(ds.x AS DECIMAL(10, 2))"),
    (OssieDialect.ANSI_SQL, "COALESCE(x, 'date') /* year */ -- other\n", "COALESCE(ds.x, 'date') /* year */ -- other\n"),
    (OssieDialect.ANSI_SQL, '"date" + "year"', 'ds."date" + ds."year"'),
    (OssieDialect.BIGQUERY, '`date` + `year`', 'ds.`date` + ds.`year`'),
    (OssieDialect.ANSI_SQL, "x + (SELECT MAX(x) FROM other)", "ds.x + (SELECT MAX(x) FROM other)"),
])
def test_import_qualifies_only_column_references(dialect, sql, expected):
    model = {"name": "ds", "columns": [
        {"name": name} for name in ["x", "d", "date", "year", "other", "col", "decimal"]
    ] + [{"name": "calculated", "meta": {"dimension": {"sql": sql}}}]}
    result = LightdashToOssieConverter(dialect).convert({"models": [model]}, schema="public")
    assert result.output.datasets[0].fields[-1].expression.nonportable_dialects[0].expression == expected
    assert result.issues == []


def test_import_reports_unparsed_sql_without_guessing_column_positions():
    sql = "x + vendor_syntax @@@"
    model = {"name": "ds", "columns": [
        {"name": "x"}, {"name": "calculated", "meta": {"dimension": {"sql": sql}}}
    ]}
    result = LightdashToOssieConverter().convert({"models": [model]}, schema="public")
    assert result.output.datasets[0].fields[-1].expression.nonportable_dialects[0].expression == sql
    assert [(issue.issue_type, issue.element_name) for issue in result.issues] == [
        (ConverterIssueType.COLUMN_QUALIFICATION_SKIPPED, "calculated")
    ]

SCHEMA_YML = {
    "version": 2,
    "models": [
        {
            "name": "orders",
            "description": "One row per order",
            "meta": {
                "primary_key": "order_id",
                "ai_hint": ["Orders placed in the web shop.", "One row per order."],
                "joins": [
                    {
                        "join": "customers",
                        "sql_on": "${orders.customer_id} = ${customers.customer_id}",
                    }
                ],
                "metrics": {
                    "conversion_rate": {
                        "type": "number",
                        "label": "Conversion rate",
                        "format": "percent",
                        "round": 1,
                        "sql": "SUM(${TABLE}.completed_count) / NULLIF(SUM(${TABLE}.total_count), 0)",
                    }
                },
            },
            "columns": [
                {
                    "name": "order_date",
                    "description": "Date the order was placed",
                    "meta": {"dimension": {"label": "Order date", "type": "date"}},
                },
                {
                    "name": "status",
                    "meta": {
                        "dimension": {
                            "label": "Status",
                            "type": "string",
                            "ai_hint": "Order lifecycle stage.",
                        }
                    },
                },
                {
                    "name": "updated_at",
                    "meta": {
                        "dimension": {"type": "timestamp", "time_intervals": "OFF"}
                    },
                },
                {
                    "name": "shipped_at",
                    "meta": {
                        "dimension": {"type": "timestamp", "time_intervals": ["DAY", "MONTH"]}
                    },
                },
                {
                    "name": "amount",
                    "description": "Order amount",
                    "meta": {
                        "dimension": {"type": "number"},
                        "metrics": {
                            "total_amount": {
                                "type": "sum",
                                "label": "Total amount",
                                "format": "usd",
                                "ai_hint": "Revenue before refunds.",
                            },
                            "latest_amount": {"type": "max"},
                            "median_amount": {"type": "median"},
                            "p90_amount": {"type": "percentile", "percentile": 90},
                        }
                    },
                },
                {"name": "completed_count"},
                {"name": "total_count"},
                {
                    "name": "customer_id",
                    "meta": {
                        "metrics": {
                            "unique_customers": {"type": "count_distinct"},
                        }
                    },
                },
            ],
        },
        {
            "name": "customers",
            "meta": {"primary_key": ["customer_id", "region"]},
            "columns": [{"name": "customer_id"}],
        },
    ],
}


def _raw_lightdash_data(element):
    for extension in element.nonportable_extensions or []:
        if extension.vendor_name.upper() == "LIGHTDASH":
            return extension.data
    return {}


def _metric(document, name):
    """Look a metric up by its Lightdash name (stashed in the extension)."""
    return next(
        m
        for m in document.metrics
        if _raw_lightdash_data(m).get("name") == name
    )


def _lightdash_data(element):
    data = _raw_lightdash_data(element)
    data.pop("name", None)
    data.pop("model", None)
    return data


class TestLightdashToOssie:
    def test_dataset_source_is_qualified(self):
        result = LightdashToOssieConverter().convert(
            SCHEMA_YML, database="analytics_db", schema="marts"
        )
        dataset = result.output.datasets[0]
        assert dataset.source == "analytics_db.marts.orders"
        assert not any(
            issue.issue_type is ConverterIssueType.SOURCE_UNQUALIFIED
            for issue in result.issues
        )

    def test_missing_schema_is_reported(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML)
        dataset = result.output.datasets[0]
        assert dataset.source == "orders"
        assert any(
            issue.issue_type is ConverterIssueType.SOURCE_UNQUALIFIED
            for issue in result.issues
        )

    def test_time_dimension(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        field = result.output.datasets[0].fields[0]
        assert field.name == "order_date"
        assert field.label == "Order date"
        assert field.description == "Date the order was placed"
        assert field.dimension is not None
        # The Lightdash type becomes a datatype; `is_time` is an Ossie role
        # marker with no Lightdash source, so it stays unset.
        assert field.datatype is OssieDataType.DATE
        assert field.dimension.is_time is None
        withdrawn = result.output.datasets[0].fields[2]
        assert withdrawn.name == "updated_at"
        assert withdrawn.dimension.is_time is False
        assert _lightdash_data(withdrawn) == {"type": "timestamp"}
        # A custom interval list is not a role marker: it stays in the extension.
        custom = result.output.datasets[0].fields[3]
        assert custom.dimension.is_time is None
        assert _lightdash_data(custom) == {"type": "timestamp", "time_intervals": ["DAY", "MONTH"]}

    def test_dimension_types_become_datatypes(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        by_name = {
            field.name: field
            for field in result.output.datasets[0].fields
        }
        assert by_name["status"].datatype is OssieDataType.STRING
        assert by_name["order_date"].datatype is OssieDataType.DATE

    def test_typed_metric_becomes_aggregation_expression(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        metric = _metric(result.output, "total_amount")
        assert metric.expression.nonportable_dialects[0].expression == "SUM(orders.amount)"
        assert _lightdash_data(metric) == {"label": "Total amount", "format": "usd"}
        assert metric.ai_context == "Revenue before refunds."

    def test_count_distinct_metric(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        metric = _metric(result.output, "unique_customers")
        assert (
            metric.expression.nonportable_dialects[0].expression
            == "COUNT(DISTINCT orders.customer_id)"
        )

    def test_percentile_metric_becomes_percentile_cont(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        metric = _metric(result.output, "p90_amount")
        assert (
            metric.expression.nonportable_dialects[0].expression
            == "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY orders.amount)"
        )
        assert _lightdash_data(metric) == {}

    def test_sql_metric_expression_is_rewritten(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        metric = _metric(result.output, "conversion_rate")
        assert (
            metric.expression.nonportable_dialects[0].expression
            == "SUM(orders.completed_count) / NULLIF(SUM(orders.total_count), 0)"
        )
        assert _lightdash_data(metric) == {
            "label": "Conversion rate",
            "format": "percent",
            "round": 1,
        }

    def test_join_becomes_relationship(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        relationship = result.output.relationships[0]
        assert relationship.from_dataset == "orders"
        assert relationship.to == "customers"
        assert relationship.from_columns == ["customer_id"]
        assert relationship.to_columns == ["customer_id"]

    def test_percentile_with_sql_orders_by_the_expression(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "metrics": {
                            "p90_custom": {
                                "type": "percentile",
                                "percentile": 90,
                                "sql": "${TABLE}.amount - ${TABLE}.discount",
                            }
                        }
                    },
                    "columns": [],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        metric = _metric(result.output, "p90_custom")
        assert (
            metric.expression.nonportable_dialects[0].expression
            == "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY orders.amount - orders.discount)"
        )
        assert _lightdash_data(metric) == {}

    def test_joined_table_references_become_cross_dataset(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "metrics": {
                            "orders_per_customer": {
                                "type": "number",
                                "sql": "COUNT(${TABLE}.order_id) / COUNT(DISTINCT ${customers.customer_id})",
                            }
                        }
                    },
                    "columns": [],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        metric = _metric(result.output, "orders_per_customer")
        assert (
            metric.expression.nonportable_dialects[0].expression
            == "COUNT(orders.order_id) / COUNT(DISTINCT customers.customer_id)"
        )

    def test_model_metric_without_sql_is_skipped(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {"metrics": {"broken_metric": {"type": "number"}}},
                    "columns": [],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        assert result.output.metrics is None
        assert any(
            issue.issue_type is ConverterIssueType.METRIC_SQL_MISSING
            and issue.element_name == "broken_metric"
            for issue in result.issues
        )

    def test_unparseable_join_is_reported(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "joins": [{"join": "customers", "sql_on": "1 = 1"}],
                    },
                    "columns": [],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        assert result.output.relationships is None
        assert any(
            issue.issue_type is ConverterIssueType.JOIN_SQL_UNPARSED
            for issue in result.issues
        )

    def test_typed_metric_with_sql_aggregates_the_expression(self):
        schema_yml = {
            "models": [
                {
                    "name": "work_orders",
                    "columns": [
                        {
                            "name": "status",
                            "meta": {
                                "metrics": {
                                    "completion_rate": {
                                        "type": "average",
                                        "sql": "CASE WHEN ${status} = 'Completed' THEN 1 ELSE 0 END",
                                    },
                                    "distinct_total": {"type": "sum_distinct"},
                                }
                            },
                        }
                    ],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        assert (
            _metric(result.output, "completion_rate").expression.nonportable_dialects[0].expression
            == "AVG(CASE WHEN work_orders.status = 'Completed' THEN 1 ELSE 0 END)"
        )
        distinct_total = _metric(result.output, "distinct_total")
        assert (
            distinct_total.expression.nonportable_dialects[0].expression
            == "SUM(DISTINCT work_orders.status)"
        )
        assert _lightdash_data(distinct_total) == {}

    def test_metric_reference_is_inlined(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "metrics": {
                            "amount_per_customer": {
                                "type": "number",
                                "sql": "${total_amount} / NULLIF(${unique_customers}, 0)",
                            }
                        }
                    },
                    "columns": [
                        {"name": "amount", "meta": {"metrics": {"total_amount": {"type": "sum"}}}},
                        {
                            "name": "customer_id",
                            "meta": {"metrics": {"unique_customers": {"type": "count_distinct"}}},
                        },
                    ],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        assert (
            _metric(result.output, "amount_per_customer").expression.nonportable_dialects[0].expression
            == "(SUM(orders.amount)) / NULLIF((COUNT(DISTINCT orders.customer_id)), 0)"
        )
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.METRIC_REFERENCE_INLINED
        ] == ["amount_per_customer", "amount_per_customer"]

    def test_bare_field_references_resolve_to_the_dataset(self):
        schema_yml = {
            "models": [
                {
                    "name": "customers",
                    "columns": [
                        {"name": "first_name", "meta": {"dimension": {"type": "string"}}},
                        {
                            "name": "full_name",
                            "meta": {
                                "dimension": {
                                    "type": "string",
                                    "sql": "${first_name} || ' ' || ${TABLE}.last_name",
                                }
                            },
                        },
                        {
                            "name": "order_count",
                            "meta": {
                                "dimension": {
                                    "type": "number",
                                    "sql": "(SELECT COUNT(*) FROM orders WHERE orders.customer_id = ${TABLE}.customer_id)",
                                }
                            },
                        },
                    ],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        by_name = {
            field.name: field.expression.nonportable_dialects[0].expression
            for field in result.output.datasets[0].fields
        }
        assert by_name["full_name"] == "customers.first_name || ' ' || customers.last_name"
        assert by_name["order_count"] == (
            "(SELECT COUNT(*) FROM orders WHERE orders.customer_id = customers.customer_id)"
        )

    def test_parameter_references_skip_the_element(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "metrics": {
                            "my_orders": {
                                "type": "number",
                                "sql": "SUM(CASE WHEN ${TABLE}.owner = ${ld.user.email} THEN 1 END)",
                            }
                        }
                    },
                    "columns": [
                        {
                            "name": "is_recent",
                            "meta": {
                                "dimension": {
                                    "type": "boolean",
                                    "sql": "${TABLE}.order_date >= ${lightdash.parameters.start_date}",
                                }
                            },
                        },
                        {
                            "name": "status_label",
                            "meta": {
                                "dimension": {
                                    "type": "string",
                                    "sql": "{% if ld.query.filters contains 'orders.status' %} 'filtered' {% else %} ${TABLE}.status {% endif %}",
                                }
                            },
                        },
                        {"name": "order_date", "meta": {"dimension": {"type": "date"}}},
                    ],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        dataset = result.output.datasets[0]
        assert [field.name for field in dataset.fields] == ["order_date"]
        assert result.output.metrics is None
        assert sorted(
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.EXPRESSION_NOT_PORTABLE
        ) == ["is_recent", "my_orders", "status_label"]

    def test_aliased_joins_become_relationships(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "joins": [
                            {
                                "join": "date_dim",
                                "alias": "sold_date",
                                "sql_on": "${orders.sold_date_id} = ${sold_date.date_id}",
                                "relationship": "many-to-one",
                            },
                            {
                                "join": "date_dim",
                                "alias": "return_date",
                                "sql_on": "${orders.return_date_id} = ${return_date.date_id}",
                            },
                        ]
                    },
                    "columns": [
                        {
                            "name": "sold_year",
                            "meta": {"dimension": {"type": "number", "sql": "${sold_date.year}"}},
                        }
                    ],
                },
                {"name": "date_dim", "columns": [{"name": "date_id"}, {"name": "year"}]},
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        relationships = result.output.relationships
        assert [(r.name, r.to, r.from_columns, r.to_columns) for r in relationships] == [
            ("orders_to_sold_date", "date_dim", ["sold_date_id"], ["date_id"]),
            ("orders_to_return_date", "date_dim", ["return_date_id"], ["date_id"]),
        ]
        assert _lightdash_data(relationships[0]) == {
            "alias": "sold_date",
            "relationship": "many-to-one",
        }
        field = result.output.datasets[0].fields[0]
        assert field.expression.nonportable_dialects[0].expression == "date_dim.year"
        assert any(
            issue.issue_type is ConverterIssueType.ALIAS_REFERENCE_FLATTENED
            and issue.element_name == "sold_year"
            for issue in result.issues
        )

    def test_expressions_carry_the_warehouse_dialect(self):
        result = LightdashToOssieConverter(OssieDialect.BIGQUERY).convert(
            SCHEMA_YML, schema="marts"
        )
        metric = _metric(result.output, "total_amount")
        assert [d.dialect for d in metric.expression.nonportable_dialects] == [OssieDialect.BIGQUERY]
        field = result.output.datasets[0].fields[0]
        assert field.expression.nonportable_dialects[0].dialect == OssieDialect.BIGQUERY

    def test_primary_key_and_ai_hint_become_dataset_attributes(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        orders, customers = result.output.datasets
        assert orders.primary_key == ["order_id"]
        assert orders.ai_context == "Orders placed in the web shop.\nOne row per order."
        assert customers.primary_key == ["customer_id", "region"]
        status = next(field for field in orders.fields if field.name == "status")
        assert status.ai_context == "Order lifecycle stage."
        assert _lightdash_data(status) == {"type": "string"}

    def test_metric_datatypes_follow_the_aggregation(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        assert _metric(result.output, "unique_customers").datatype is OssieDataType.INTEGER
        assert _metric(result.output, "total_amount").datatype is OssieDataType.DECIMAL
        assert _metric(result.output, "latest_amount").datatype is OssieDataType.DECIMAL
        assert _metric(result.output, "conversion_rate").datatype is None

    def test_config_meta_is_read_and_wins_over_meta(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {"primary_key": "legacy_id"},
                    "config": {
                        "meta": {
                            "primary_key": "order_id",
                            "joins": [
                                {
                                    "join": "customers",
                                    "sql_on": "${orders.customer_id} = ${customers.customer_id}",
                                }
                            ],
                        }
                    },
                    "columns": [
                        {
                            "name": "amount",
                            "meta": {"dimension": {"type": "number", "label": "Amount"}},
                            "config": {
                                "meta": {
                                    "dimension": {"label": "Order amount"},
                                    "metrics": {"total_amount": {"type": "sum"}},
                                }
                            },
                        }
                    ],
                },
                {"name": "customers", "columns": [{"name": "customer_id"}]},
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        orders = result.output.datasets[0]
        assert orders.primary_key == ["order_id"]
        assert orders.fields[0].label == "Order amount"
        assert orders.fields[0].datatype is OssieDataType.DECIMAL
        assert _metric(result.output, "total_amount").expression.nonportable_dialects[0].expression == (
            "SUM(orders.amount)"
        )
        assert result.output.relationships[0].to == "customers"

    def test_metric_names_are_qualified_with_the_model(self):
        result = LightdashToOssieConverter().convert(SCHEMA_YML, schema="marts")
        metric = _metric(result.output, "total_amount")
        assert metric.name == "orders_total_amount"
        assert _raw_lightdash_data(metric)["name"] == "total_amount"
        assert _raw_lightdash_data(metric)["model"] == "orders"
        assert [m.name for m in result.output.metrics][:3] == [
            "orders_total_amount",
            "orders_latest_amount",
            "orders_median_amount",
        ]

    def test_qualified_names_that_still_collide_are_suffixed(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "columns": [{"name": "amount", "meta": {"metrics": {"x_total": {"type": "sum"}}}}],
                },
                {
                    "name": "orders_x",
                    "columns": [{"name": "amount", "meta": {"metrics": {"total": {"type": "sum"}}}}],
                },
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        assert [m.name for m in result.output.metrics] == [
            "orders_x_total",
            "orders_x_total_2",
        ]
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.METRIC_NAME_COLLISION
        ] == ["total"]

    def test_seeds_are_datasets_and_joins_to_missing_models_are_skipped(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "joins": [
                            {"join": "order_statuses", "sql_on": "${orders.status_id} = ${order_statuses.id}"},
                            {"join": "not_in_this_file", "sql_on": "${orders.x} = ${not_in_this_file.x}"},
                        ]
                    },
                    "columns": [{"name": "status_id"}],
                }
            ],
            "seeds": [{"name": "order_statuses", "columns": [{"name": "id"}]}],
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        semantic_model = result.output
        assert [dataset.name for dataset in semantic_model.datasets] == ["orders", "order_statuses"]
        assert [relationship.to for relationship in semantic_model.relationships] == ["order_statuses"]
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.JOIN_TARGET_UNKNOWN
        ] == ["orders -> not_in_this_file"]

    def test_bare_column_names_in_sql_are_qualified(self):
        schema_yml = {
            "models": [
                {
                    "name": "budgets",
                    "meta": {
                        "metrics": {
                            "use_percentage": {
                                "type": "number",
                                "sql": "SUM(budget_use) / NULLIF(SUM(budget_total), 0)",
                            },
                            "mobile_share": {
                                "type": "number",
                                "sql": "SUM(CASE WHEN device_type = 'device_type' THEN 1 END) / COUNT(*)",
                            },
                        }
                    },
                    "columns": [
                        {"name": "budget_use"},
                        {"name": "budget_total"},
                        {"name": "device_type"},
                        {"name": "count", "meta": {"dimension": {"sql": "COUNT(budget_use) OVER ()"}}},
                    ],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        assert _metric(result.output, "use_percentage").expression.nonportable_dialects[0].expression == (
            "SUM(budgets.budget_use) / NULLIF(SUM(budgets.budget_total), 0)"
        )
        # The literal is untouched; the column reference is qualified.
        assert _metric(result.output, "mobile_share").expression.nonportable_dialects[0].expression == (
            "SUM(CASE WHEN budgets.device_type = 'device_type' THEN 1 END) / COUNT(*)"
        )
        # A column named like a function is not qualified when called.
        fields = {f.name: f.expression.nonportable_dialects[0].expression for f in result.output.datasets[0].fields}
        assert fields["count"] == "COUNT(budgets.budget_use) OVER ()"

    def test_portable_import_distinguishes_raw_and_calculated_columns(self):
        model = {
            "name": "orders",
            "columns": [
                {"name": "amount_cents"},
                {"name": "amount", "meta": {"dimension": {"sql": "amount_cents / 100"}}},
            ],
            "meta": {
                "metrics": {
                    "raw_total": {"type": "sum", "sql": "${TABLE}.amount"},
                    "calculated_total": {"type": "sum", "sql": "${amount}"},
                }
            },
        }
        # Older SDKs represent the portable dialect as an enum member.
        dialect = getattr(OssieDialect, "OSSIE_SQL_2026", "OSSIE_SQL_2026")
        result = LightdashToOssieConverter(dialect).convert({"models": [model]}, schema="marts")

        [raw] = result.output.datasets[0].metrics
        [calculated] = result.output.metrics
        if hasattr(OssieDialect, "OSSIE_SQL_2026"):
            assert raw.expression.nonportable_dialects[0].expression == "SUM(source.amount)"
            assert calculated.expression.nonportable_dialects[0].expression == "SUM(orders.amount)"
        else:
            assert raw.expression.sql == "SUM(source.amount)"
            assert calculated.expression.sql == "SUM(orders.amount)"

    @pytest.mark.parametrize(
        ("raw_sql", "expected_source", "dimension"),
        [
            ("${TABLE}.amount", "SUM(source.amount)", {"sql": "amount_cents / 100"}),
            (
                '${TABLE} . "amount"',
                'SUM(source."amount")',
                {"sql": "amount_cents / 100"},
            ),
            (
                "${TABLE}.amount",
                "SUM(source.amount)",
                {"hidden": True, "sql": "amount_cents / 100"},
            ),
        ],
    )
    def test_import_keeps_a_raw_column_distinct_from_a_same_named_dimension(
        self, raw_sql, expected_source, dimension
    ):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {
                        "metrics": {
                            "raw_total": {"type": "sum", "sql": raw_sql},
                            "calculated_total": {"type": "sum", "sql": "${amount}"},
                        }
                    },
                    "columns": [
                        {
                            "name": "amount",
                            "meta": {"dimension": dimension},
                        }
                    ],
                }
            ]
        }

        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")

        assert [
            metric.expression.nonportable_dialects[0].expression
            for metric in result.output.datasets[0].metrics
        ] == [expected_source]
        assert [
            metric.expression.nonportable_dialects[0].expression
            for metric in result.output.metrics
        ] == ["SUM(orders.amount)"]

    @pytest.mark.parametrize(
        ("raw_sql", "expected"),
        [
            ("SUM(${TABLE}.amount)", "SUM(source.amount)"),
            (' sum ( ${TABLE} . "amount" ) ', 'SUM(source."amount")'),
        ],
    )
    def test_number_sum_keeps_the_physical_column(self, raw_sql, expected):
        model = {
            "name": "orders",
            "columns": [{"name": "amount", "meta": {"dimension": {"sql": "amount_cents / 100"}}}],
            "meta": {"metrics": {
                "raw": {"type": "number", "sql": raw_sql},
                "calculated": {"type": "number", "sql": "SUM(${amount})"},
            }},
        }
        result = LightdashToOssieConverter().convert({"models": [model]}, schema="marts")
        [raw] = result.output.datasets[0].metrics
        [calculated] = result.output.metrics
        assert raw.expression.nonportable_dialects[0].expression == expected
        assert calculated.expression.nonportable_dialects[0].expression == "SUM(orders.amount)"

    @pytest.mark.parametrize("sql, expected", [
        ("SUM(${TABLE}.amount) + 1", "SUM(source.amount) + 1"),
        ("SUM(${TABLE}.amount) / 100", "SUM(source.amount) / 100"),
        ("SUM(DISTINCT ${TABLE}.amount)", "SUM(DISTINCT source.amount)"),
        ("AVG(DISTINCT ${TABLE}.amount)", "AVG(DISTINCT source.amount)"),
        ("SUM(${TABLE}.amount * 2)", "SUM(source.amount * 2)"),
        ("SUM(${TABLE}.amount) + SUM(${TABLE}.units)", "SUM(source.amount) + SUM(source.units)"),
        ('SUM(${TABLE}."AMOUNT") / 2', 'SUM(source."AMOUNT") / 2'),
        ("SUM(${TABLE}.amount) /* ${TABLE}.units */", "SUM(source.amount) /* ${TABLE}.units */"),
        ("SUM(CASE WHEN ${TABLE}.code = 'source.code' THEN ${TABLE}.amount END)",
         "SUM(CASE WHEN source.code = 'source.code' THEN source.amount END)"),
    ])
    def test_number_expression_preserves_source_binding_and_operations(self, sql, expected):
        model = {
            "name": "orders",
            "columns": [{"name": "amount", "meta": {"dimension": {"sql": "amount_cents / 100"}}}],
            "meta": {"metrics": {"total": {"type": "number", "sql": sql}}},
        }
        converter = LightdashToOssieConverter()
        result = converter.convert({"models": [model]}, schema="marts")
        assert not result.output.metrics
        [metric] = result.output.datasets[0].metrics
        assert metric.expression.nonportable_dialects[0].expression == expected
        exporter = OssieToLightdashConverter()
        if "DISTINCT" in sql:
            [exported_model] = exporter.convert_models(result.output).output
            assert exported_model["metrics"]["total"] == {"type": "number", "sql": sql}
        exported = exporter.convert(result.output)
        restored = converter.convert(exported.output, schema="marts")
        [metric] = restored.output.datasets[0].metrics
        assert metric.expression.nonportable_dialects[0].expression == expected

    @pytest.mark.parametrize("sql", [
        "SUM(${TABLE}.amount) + SUM(${customers.credit})",
        "SUM(${TABLE}.amount) + SUM(${amount})",
        "SUM(${TABLE}.amount) OVER ()",
        "SUM(${TABLE}.amount) + (SELECT 1)",
        "SUM(${TABLE}.amount) +",
    ])
    def test_unsafe_source_binding_is_reported_and_skipped(self, sql):
        model = {
            "name": "orders",
            "columns": [{"name": "amount", "meta": {"dimension": {"sql": "amount_cents / 100"}}}],
            "meta": {"metrics": {"total": {"type": "number", "sql": sql}}},
        }
        result = LightdashToOssieConverter().convert({"models": [model]}, schema="marts")
        assert not result.output.datasets[0].metrics
        assert not result.output.metrics
        assert any(
            issue.issue_type is ConverterIssueType.SOURCE_METRIC_UNSUPPORTED
            and issue.element_name == "total" for issue in result.issues
        )

    @pytest.mark.parametrize("raw_sql", ["SUM(${TABLE}.amount)", "SUM(${TABLE}.amount) OVER ()"])
    def test_source_metric_is_not_inlined_at_model_scope(self, raw_sql):
        model = {
            "name": "orders",
            "columns": [{"name": "amount", "meta": {"dimension": {"sql": "amount_cents / 100"}}}],
            "meta": {"metrics": {
                "adjusted": {"type": "number", "sql": "${raw} + 1"},
                "raw": {"type": "number", "sql": raw_sql},
            }},
        }
        result = LightdashToOssieConverter().convert({"models": [model]}, schema="marts")
        assert not result.output.metrics
        if "OVER" in raw_sql:
            assert not result.output.datasets[0].metrics
        else:
            [raw] = result.output.datasets[0].metrics
            assert raw.expression.nonportable_dialects[0].expression == "SUM(source.amount)"
        assert any(
            issue.issue_type is ConverterIssueType.SOURCE_METRIC_UNSUPPORTED
            and issue.element_name == "adjusted" for issue in result.issues
        )

    def test_source_metric_preserves_backticks_and_filter_warning(self):
        model = {
            "name": "orders",
            "columns": [{"name": "amount", "meta": {"dimension": {"sql": "amount_cents / 100"}}}],
            "meta": {"metrics": {
                "raw": {"type": "number", "sql": "SUM(${TABLE}.`amount`) + 1",
                        "filters": [{"units": "> 0"}]},
                "other": {"type": "number", "sql": "SUM(${TABLE}.units) + 1"},
            }},
        }
        result = LightdashToOssieConverter(OssieDialect.BIGQUERY).convert(
            {"models": [model]}, schema="marts"
        )
        [raw] = result.output.datasets[0].metrics
        [other] = result.output.metrics
        assert raw.expression.nonportable_dialects[0].expression == "SUM(source.`amount`) + 1"
        assert other.expression.nonportable_dialects[0].expression == "SUM(orders.units) + 1"
        assert [i.issue_type for i in result.issues] == [ConverterIssueType.METRIC_FILTER_NOT_PORTABLE]
        exported = OssieToLightdashConverter(OssieDialect.BIGQUERY).convert(result.output)
        assert exported.output["models"][0]["meta"]["metrics"]["raw"] == model["meta"]["metrics"]["raw"]

    @pytest.mark.parametrize("metric_type, sql", [
        ("sum", "${TABLE}.amount"),
        ("number", "SUM(${TABLE}.amount)"),
    ])
    @pytest.mark.parametrize("name", ["source", "SOURCE"])
    def test_source_field_prevents_raw_column_qualification(self, name, metric_type, sql):
        model = {
            "name": "orders",
            "meta": {"metrics": {"raw_total": {"type": metric_type, "sql": sql}}},
            "columns": [
                {"name": "amount", "meta": {"dimension": {"sql": "amount_cents / 100"}}},
                {"name": name},
            ],
        }

        result = LightdashToOssieConverter().convert({"models": [model]}, schema="marts")

        assert not result.output.datasets[0].metrics
        assert not result.output.metrics
        assert any(
            issue.issue_type is ConverterIssueType.SOURCE_FIELD_COLLISION
            and issue.element_name == "raw_total"
            for issue in result.issues
        )

    def test_chained_and_expression_joins_are_stashed_and_edges_derived(self):
        schema_yml = {
            "models": [
                {
                    "name": "queries",
                    "meta": {
                        "sql_filter": "${TABLE}.deleted = false",
                        "group_details": {"usage": {"label": "Usage"}},
                        "joins": [
                            {"join": "projects", "sql_on": "${queries.project_id} = ${projects.project_id}"},
                            {
                                "join": "organizations",
                                "sql_on": "${projects.organization_id} = ${organizations.organization_id}",
                            },
                            {
                                "join": "users",
                                "sql_on": "LOWER(${queries.user_email}) = ${users.email}",
                            },
                            {
                                "join": "warehouses",
                                "sql_on": "${queries.warehouse_id} = ${warehouses.id} AND ${warehouses.active}",
                            },
                        ],
                    },
                    "columns": [{"name": "project_id"}],
                },
                {
                    "name": "projects",
                    "meta": {
                        "joins": [
                            {
                                "join": "organizations",
                                "sql_on": "${projects.organization_id} = ${organizations.organization_id}",
                                "relationship": "many-to-one",
                            }
                        ]
                    },
                    "columns": [{"name": "project_id"}, {"name": "organization_id"}],
                },
                {"name": "organizations", "columns": [{"name": "organization_id"}]},
                {"name": "users", "columns": [{"name": "email"}]},
                {"name": "warehouses", "columns": [{"name": "id"}, {"name": "active"}]},
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        semantic_model = result.output
        edges = [(r.from_dataset, r.to, r.from_columns, r.to_columns) for r in semantic_model.relationships]
        # The chained edge projects -> organizations is declared on projects
        # too; the declared one wins and carries its extras.
        assert edges == [
            ("queries", "projects", ["project_id"], ["project_id"]),
            ("queries", "warehouses", ["warehouse_id"], ["id"]),
            ("projects", "organizations", ["organization_id"], ["organization_id"]),
        ]
        assert _raw_lightdash_data(semantic_model.relationships[2]) == {"relationship": "many-to-one"}
        stash = _raw_lightdash_data(semantic_model.datasets[0])
        assert stash["sql_filter"] == "${TABLE}.deleted = false"
        assert stash["group_details"] == {"usage": {"label": "Usage"}}
        assert [join["join"] for join in stash["joins"]] == ["organizations", "users", "warehouses"]
        assert {
            (issue.issue_type.value, issue.element_name)
            for issue in result.issues
            if issue.issue_type in (ConverterIssueType.JOIN_STASHED, ConverterIssueType.JOIN_SQL_UNPARSED)
        } == {
            ("JOIN_STASHED", "queries -> organizations"),
            ("JOIN_SQL_UNPARSED", "queries -> users"),
            ("JOIN_STASHED", "queries -> warehouses"),
        }

    def test_chained_join_without_a_declared_edge_derives_one(self):
        schema_yml = {
            "models": [
                {
                    "name": "users",
                    "meta": {
                        "joins": [
                            {"join": "roles", "sql_on": "${users.id} = ${roles.user_id}"},
                            {"join": "projects", "sql_on": "${roles.project_id} = ${projects.id}"},
                        ]
                    },
                    "columns": [{"name": "id"}],
                },
                {"name": "roles", "columns": [{"name": "user_id"}, {"name": "project_id"}]},
                {"name": "projects", "columns": [{"name": "id"}]},
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        edges = [(r.from_dataset, r.to) for r in result.output.relationships]
        assert edges == [("users", "roles"), ("roles", "projects")]

    def test_column_meta_outside_dimension_is_stashed(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "columns": [
                        {
                            "name": "amount",
                            "meta": {
                                "dimension": {"type": "number"},
                                "additional_dimensions": {"amount_bucket": {"type": "string", "sql": "CASE WHEN ${TABLE}.amount > 100 THEN 'big' ELSE 'small' END"}},
                            },
                        }
                    ],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        field = result.output.datasets[0].fields[0]
        assert _lightdash_data(field) == {
            "type": "number",
            "column_meta": {
                "additional_dimensions": {
                    "amount_bucket": {"type": "string", "sql": "CASE WHEN ${TABLE}.amount > 100 THEN 'big' ELSE 'small' END"}
                }
            },
        }

    def test_every_column_is_a_dimension_unless_hidden(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "columns": [
                        {"name": "plain"},
                        {"name": "shown", "meta": {"dimension": {"hidden": False, "type": "string"}}},
                        {"name": "hidden_key", "meta": {"dimension": {"hidden": True, "type": "number", "label": "Key"}}},
                    ],
                }
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        fields = {f.name: f for f in result.output.datasets[0].fields}
        assert fields["plain"].dimension is not None
        assert fields["shown"].dimension is not None
        assert _lightdash_data(fields["shown"]) == {"type": "string"}
        assert fields["hidden_key"].dimension is None
        assert fields["hidden_key"].datatype is OssieDataType.DECIMAL
        assert fields["hidden_key"].label == "Key"
        assert _lightdash_data(fields["hidden_key"]) == {"type": "number"}

    def test_filters_that_other_consumers_cannot_see_are_reported(self):
        schema_yml = {
            "models": [
                {
                    "name": "orders",
                    "meta": {"sql_filter": "${TABLE}.deleted = false"},
                    "columns": [
                        {
                            "name": "amount",
                            "meta": {
                                "metrics": {
                                    "paid_amount": {"type": "sum", "filters": [{"status": "paid"}]},
                                    "total_amount": {"type": "sum"},
                                }
                            },
                        }
                    ],
                },
                {"name": "customers", "meta": {"required_filters": [{"region": "EU"}]}, "columns": []},
            ]
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts")
        # The values are stashed for Lightdash, and the loss for everyone else is reported.
        paid = _metric(result.output, "paid_amount")
        assert paid.expression.nonportable_dialects[0].expression == "SUM(orders.amount)"
        assert _lightdash_data(paid) == {"filters": [{"status": "paid"}]}
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.METRIC_FILTER_NOT_PORTABLE
        ] == ["paid_amount"]
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.ROW_FILTER_NOT_PORTABLE
        ] == ["orders", "customers"]

    def test_catalog_types_fill_the_gaps_but_never_override_authored_types(self):
        from ossie_lightdash.catalog import warehouse_type_to_datatype

        assert warehouse_type_to_datatype("INT64") is OssieDataType.INTEGER
        assert warehouse_type_to_datatype("NUMBER(38,0)") is OssieDataType.INTEGER
        assert warehouse_type_to_datatype("NUMBER(12,2)") is OssieDataType.DECIMAL
        assert warehouse_type_to_datatype("NUMERIC") is OssieDataType.DECIMAL
        assert warehouse_type_to_datatype("character varying(255)") is OssieDataType.STRING
        assert warehouse_type_to_datatype("TIMESTAMP_TZ(9)") is OssieDataType.DATE_TIME_TZ
        assert warehouse_type_to_datatype("ARRAY<STRING>") is None

        schema_yml = {
            "models": [
                {
                    "name": "results",
                    "columns": [
                        {"name": "points", "meta": {"dimension": {"type": "string"}}},
                        {"name": "position", "meta": {"dimension": {"label": "Position"}}},
                        {"name": "race_date"},
                        {"name": "payload"},
                        {"name": "laps", "meta": {"metrics": {"total_laps": {"type": "sum"}}}},
                    ],
                },
                {"name": "orphan", "columns": [{"name": "id"}]},
            ]
        }
        catalog = {
            "results": {
                "points": "FLOAT64",
                "position": "INT64",
                "race_date": "DATE",
                "payload": "STRUCT<a INT64>",
                "laps": "INT64",
            }
        }
        result = LightdashToOssieConverter().convert(schema_yml, schema="marts", catalog=catalog)
        fields = {f.name: f for f in result.output.datasets[0].fields}
        assert fields["points"].datatype is OssieDataType.STRING  # authored wins
        assert fields["position"].datatype is OssieDataType.INTEGER  # gap filled
        assert fields["race_date"].datatype is OssieDataType.DATE  # no meta at all
        assert fields["payload"].datatype is None  # outside the vocabulary
        # A catalog type also feeds the metric datatype.
        assert _metric(result.output, "total_laps").datatype is OssieDataType.DECIMAL
        assert [
            issue.element_name
            for issue in result.issues
            if issue.issue_type is ConverterIssueType.CATALOG_MODEL_MISSING
        ] == ["orphan"]

    def test_lightdash_model_file_is_read_like_dbt_meta(self):
        from ossie_lightdash.dbt_project import model_file_to_dbt_model

        model_file = {
            "type": "model",
            "name": "orders",
            "label": "Orders",
            "description": "One row per order",
            "sql_from": "SELECT * FROM marts.orders WHERE deleted = false",
            "primary_key": "order_id",
            "sql_filter": "${TABLE}.season >= 2025",
            "joins": [{"join": "customers", "sql_on": "${orders.customer_id} = ${customers.customer_id}"}],
            "metrics": {"aov": {"type": "number", "sql": "${total_amount} / NULLIF(${order_count}, 0)"}},
            "dimensions": [
                {"name": "order_id", "type": "number", "sql": "${TABLE}.order_id", "hidden": True,
                 "metrics": {"order_count": {"type": "count_distinct"}}},
                {"name": "amount", "type": "number", "sql": "${TABLE}.amount", "format": "usd",
                 "metrics": {"total_amount": {"type": "sum"}}},
                {"name": "customer_id", "type": "string", "sql": "${TABLE}.customer_id"},
                {"name": "amount_bucket", "type": "string", "sql": "CASE WHEN ${amount} > 100 THEN 'big' ELSE 'small' END"},
            ],
        }
        schema_yml = {"models": [model_file_to_dbt_model(model_file),
                                 {"name": "customers", "columns": [{"name": "customer_id"}]}]}
        result = LightdashToOssieConverter().convert(schema_yml, schema="ignored")
        orders = result.output.datasets[0]
        assert orders.source == "SELECT * FROM marts.orders WHERE deleted = false"
        assert orders.primary_key == ["order_id"]
        assert _raw_lightdash_data(orders) == {"label": "Orders", "sql_filter": "${TABLE}.season >= 2025"}
        fields = {f.name: f for f in orders.fields}
        assert fields["order_id"].dimension is None  # hidden
        assert fields["amount"].datatype is OssieDataType.DECIMAL
        assert fields["amount"].expression.nonportable_dialects[0].expression == "amount"  # ${TABLE}.amount collapses
        assert _lightdash_data(fields["amount"]) == {"type": "number", "format": "usd"}
        assert fields["amount_bucket"].expression.nonportable_dialects[0].expression == (
            "CASE WHEN orders.amount > 100 THEN 'big' ELSE 'small' END"
        )
        assert _metric(result.output, "aov").expression.nonportable_dialects[0].expression == (
            "(SUM(orders.amount)) / NULLIF((COUNT(DISTINCT orders.order_id)), 0)"
        )
        assert result.output.relationships[0].to == "customers"
        assert not any(i.issue_type is ConverterIssueType.SOURCE_UNQUALIFIED for i in result.issues)


@pytest.mark.parametrize("native,cardinality", [
    ("many-to-one", "ManyToOne"), ("one-to-many", "OneToMany"), ("one-to-one", "OneToOne"),
])
def test_import_promotes_join_cardinality(native, cardinality, assert_valid_ossie):
    schema = {"models": [
        {"name": "customers", "meta": {"joins": [{
            "join": "orders", "alias": "purchases", "relationship": native,
            "sql_on": "${customers.tenant} = ${purchases.tenant_id} AND ${customers.id} = ${purchases.customer_id}",
        }]}, "columns": [{"name": "tenant"}, {"name": "id"}]},
        {"name": "orders", "columns": [{"name": "tenant_id"}, {"name": "customer_id"}]},
    ]}
    model = LightdashToOssieConverter().convert(schema, schema="public").output
    rel = model.relationships[0]
    assert rel.cardinality == cardinality
    assert (rel.from_dataset, rel.to) == ("customers", "orders")
    assert rel.from_columns == ["tenant", "id"]
    assert rel.to_columns == ["tenant_id", "customer_id"]
    assert_valid_ossie(model)


@pytest.mark.parametrize("native", ["many-to-many", "invalid", [], {}])
def test_unsupported_join_cardinality_is_stashed_without_portable_edge(native):
    from ossie_lightdash import OssieToLightdashConverter

    join = {"join": "b", "relationship": native, "sql_on": "${a.id} = ${b.id}"}
    schema = {"models": [{"name": "a", "meta": {"joins": [join]}, "columns": [{"name": "id"}]},
                         {"name": "b", "columns": [{"name": "id"}]}]}
    result = LightdashToOssieConverter().convert(schema, schema="public")
    assert not result.output.relationships
    assert any(i.issue_type is ConverterIssueType.JOIN_CARDINALITY_UNSUPPORTED for i in result.issues)
    restored = OssieToLightdashConverter().convert(result.output).output
    assert next(m for m in restored["models"] if m["name"] == "a")["meta"]["joins"] == [join]


@pytest.mark.parametrize("alias", ["assigned_roles", None])
def test_unsupported_cardinality_keeps_reference_for_later_chained_join(alias):
    from ossie_lightdash import OssieToLightdashConverter

    reference = alias or "roles"
    roles_join = {"join": "roles", "relationship": "many-to-many",
                  "sql_on": f"${{users.role_id}} = ${{{reference}.id}}"}
    if alias:
        roles_join["alias"] = alias
    projects_join = {"join": "projects", "relationship": "many-to-one",
                     "sql_on": f"${{{reference}.project_id}} = ${{projects.id}}"}
    schema = {"models": [
        {"name": "users", "columns": [{"name": "role_id"}],
         "meta": {"joins": [roles_join, projects_join]}},
        {"name": "roles", "columns": [{"name": "id"}, {"name": "project_id"}]},
        {"name": "projects", "columns": [{"name": "id"}]},
    ]}
    result = LightdashToOssieConverter().convert(schema, schema="public")
    [rel] = result.output.relationships
    assert (rel.from_dataset, rel.to) == ("roles", "projects")
    assert rel.from_columns == ["project_id"]
    assert rel.to_columns == ["id"]
    assert any(i.issue_type is ConverterIssueType.JOIN_CARDINALITY_UNSUPPORTED for i in result.issues)
    assert not any(i.issue_type is ConverterIssueType.JOIN_SQL_UNPARSED for i in result.issues)
    restored = OssieToLightdashConverter().convert(result.output).output
    users = next(m for m in restored["models"] if m["name"] == "users")
    assert users["meta"]["joins"] == [roles_join, projects_join]


@pytest.mark.parametrize("cardinality", ["many-to-many", "unknown", [], {}])
@pytest.mark.parametrize("alias", [None, "assigned_warehouses"])
def test_unsupported_cardinality_keeps_chained_pairs_in_its_own_condition(cardinality, alias):
    from ossie_lightdash import OssieToLightdashConverter

    target = alias or "warehouses"
    roles_join = {"join": "roles", "alias": "assigned_roles", "relationship": "many-to-one",
                  "sql_on": "${users.role_id} = ${assigned_roles.id}"}
    warehouses_join = {"join": "warehouses", "relationship": cardinality,
        "sql_on": (f"${{users.wh_id}} = ${{{target}.id}} AND "
                   f"${{assigned_roles.region}} = ${{{target}.region}} AND "
                   f"${{{target}.tenant}} = ${{assigned_roles.tenant}}")}
    if alias:
        warehouses_join["alias"] = alias
    schema = {"models": [
        {"name": "users", "columns": [{"name": "role_id"}, {"name": "wh_id"}],
         "meta": {"joins": [roles_join, warehouses_join]}},
        {"name": "roles", "columns": [{"name": col} for col in ["id", "region", "tenant"]]},
        {"name": "warehouses", "columns": [{"name": col} for col in ["id", "region", "tenant"]]},
    ]}
    result = LightdashToOssieConverter().convert(schema, schema="public")
    rels = result.output.relationships or []
    assert {(r.from_dataset, r.to) for r in rels} == {("users", "roles"), ("roles", "warehouses")}
    chained = next(r for r in rels if r.from_dataset == "roles")
    assert chained.from_columns == ["region", "tenant"]
    assert chained.to_columns == ["region", "tenant"]
    assert any(i.issue_type is ConverterIssueType.JOIN_CARDINALITY_UNSUPPORTED for i in result.issues)
    assert not any(i.issue_type is ConverterIssueType.JOIN_SQL_UNPARSED for i in result.issues)
    restored = OssieToLightdashConverter().convert(result.output).output
    users = next(m for m in restored["models"] if m["name"] == "users")
    assert users["meta"]["joins"] == [roles_join, warehouses_join]


class TestAdditionalDimensionReferences:
    """An additional dimension has no Ossie field, so references to it are inlined."""

    @staticmethod
    def _convert(additional_dimensions, *, metrics=None, columns=(), joins=None, other_models=()):
        orders = {
            "name": "orders",
            "meta": {"metrics": metrics or {}, "joins": joins or []},
            "columns": [
                {"name": "discount"},
                {"name": "amount", "meta": {"additional_dimensions": additional_dimensions}},
                *columns,
            ],
        }
        return LightdashToOssieConverter().convert(
            {"models": [orders, *other_models]}, schema="marts"
        )

    @staticmethod
    def _sql(element):
        return element.expression.nonportable_dialects[0].expression

    @staticmethod
    def _issues(result):
        return [(issue.issue_type, issue.element_name) for issue in result.issues]

    def test_references_from_metrics_and_dimensions_are_inlined(self):
        additional = {"net_amount": {"type": "number", "sql": "${amount} - ${discount}"}}
        result = self._convert(
            additional,
            metrics={"total_net": {"type": "sum", "sql": "${net_amount}"}},
            columns=[
                {
                    "name": "net_doubled",
                    "meta": {
                        "dimension": {"sql": "${orders.net_amount} * 2"},
                        "metrics": {"avg_net": {"type": "average", "sql": "${net_amount}"}},
                    },
                }
            ],
        )
        dataset = result.output.datasets[0]
        assert [field.name for field in dataset.fields] == ["discount", "amount", "net_doubled"]
        assert self._sql(dataset.fields[2]) == "(orders.amount - orders.discount) * 2"
        assert {metric.name: self._sql(metric) for metric in result.output.metrics} == {
            "orders_avg_net": "AVG((orders.amount - orders.discount))",
            "orders_total_net": "SUM((orders.amount - orders.discount))",
        }
        assert self._issues(result) == [
            (ConverterIssueType.ADDITIONAL_DIMENSION_INLINED, name)
            for name in ("net_doubled", "avg_net", "total_net")
        ]
        # The definition itself is still kept for the export.
        assert _lightdash_data(dataset.fields[1])["column_meta"] == {
            "additional_dimensions": additional
        }

    @pytest.mark.parametrize(("sql", "expected"), [
        ("${TABLE}.amount - ${TABLE}.discount", "SUM((orders.amount - orders.discount))"),
        ("amount - discount", "SUM((orders.amount - orders.discount))"),
        ("${half} * 3", "SUM(((orders.amount / 2) * 3))"),
    ])
    def test_inlined_sql_is_rewritten_like_the_rest(self, sql, expected):
        result = self._convert(
            {"half": {"sql": "${amount} / 2"}, "net": {"sql": sql}},
            metrics={"total": {"type": "sum", "sql": "${net}"}},
        )
        assert self._sql(result.output.metrics[0]) == expected

    def test_a_column_or_metric_with_the_same_name_wins(self):
        result = self._convert(
            {"discount": {"sql": "0"}, "revenue": {"sql": "0"}},
            metrics={
                "revenue": {"type": "sum", "sql": "${amount}"},
                "discounts": {"type": "sum", "sql": "${discount}"},
                "doubled": {"type": "number", "sql": "${revenue} * 2"},
            },
        )
        assert [self._sql(metric) for metric in result.output.metrics] == [
            "SUM(orders.amount)", "SUM(orders.discount)", "(SUM(orders.amount)) * 2",
        ]

    @pytest.mark.parametrize("additional", [
        {"net": {"type": "number"}},
        {"net": {"sql": "${net} + 1"}},
        {"net": {"sql": "${gross}"}, "gross": {"sql": "${net}"}},
    ], ids=["no sql", "references itself", "cycle"])
    def test_unresolvable_dimension_skips_the_element(self, additional):
        result = self._convert(additional, metrics={"total": {"type": "sum", "sql": "${net}"}})
        assert result.output.metrics is None
        assert self._issues(result) == [
            (ConverterIssueType.ADDITIONAL_DIMENSION_UNSUPPORTED, "total")
        ]

    def test_dimension_with_query_time_sql_is_not_portable(self):
        result = self._convert(
            {"net": {"sql": "${amount} * ${lightdash.parameters.rate}"}},
            metrics={"total": {"type": "sum", "sql": "${net}"}},
        )
        assert result.output.metrics is None
        assert self._issues(result) == [(ConverterIssueType.EXPRESSION_NOT_PORTABLE, "total")]

    @pytest.mark.parametrize("reference", ["customers", "buyer"])
    def test_dimension_of_a_joined_model_skips_the_element(self, reference):
        join = {"join": "customers", "sql_on": "${orders.customer_id} = ${%s.id}" % reference}
        if reference != "customers":
            join["alias"] = reference
        customers = {
            "name": "customers",
            "columns": [
                {"name": "id", "meta": {"additional_dimensions": {"bucket": {"sql": "${id} % 10"}}}}
            ],
        }
        result = self._convert(
            {},
            metrics={"buckets": {"type": "count_distinct", "sql": "${%s.bucket}" % reference}},
            columns=[{"name": "customer_id"}],
            joins=[join],
            other_models=[customers],
        )
        assert result.output.metrics is None
        assert self._issues(result) == [
            (ConverterIssueType.ADDITIONAL_DIMENSION_UNSUPPORTED, "buckets")
        ]
