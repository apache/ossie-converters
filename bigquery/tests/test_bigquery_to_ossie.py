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

"""Tests for importing BigQuery Property Graph DDL into Ossie."""

import warnings
from pathlib import Path

import pytest
import yaml

from ossie_bigquery.bigquery_to_ossie import (
    BigQueryConversionError,
    convert_bigquery_to_ossie,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _convert(ddl):
    return yaml.safe_load(convert_bigquery_to_ossie(ddl))


class TestSchoolGraph:
    def test_imports_datasets_keys_fields_metrics_and_relationships(self):
        ddl = (FIXTURES / "school_graph.sql").read_text(encoding="utf-8")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            model = _convert(ddl)

        assert model["name"] == "SchoolGraph"
        assert [dataset["name"] for dataset in model["datasets"]] == [
            "College", "Department", "Course"
        ]

        college, department, course = model["datasets"]
        assert college["source"] == "university.College"
        assert college["primary_key"] == ["college_id"]
        college_fields = {field["name"]: field for field in college["fields"]}
        assert college_fields["college_name"]["description"] == "College name"
        assert college_fields["college_name"]["ai_context"] == {"synonyms": ["school"]}
        assert "datatype" not in college_fields["college_id"]

        department_fields = {field["name"]: field for field in department["fields"]}
        assert department["primary_key"] == ["dept_id"]
        assert department_fields["budget"]["description"] == "Department budget in USD"
        assert department_fields["budget_or_zero"]["expression"]["nonportable_dialects"] == [
            {"dialect": "BIGQUERY", "expression": "COALESCE(budget, 0)"}
        ]
        department_metrics = {metric["name"]: metric for metric in department["metrics"]}
        assert department_metrics["total_budget"]["expression"]["nonportable_dialects"] == [
            {"dialect": "BIGQUERY", "expression": "SUM(budget)"}
        ]
        assert department_metrics["avg_budget_property"]["expression"]["nonportable_dialects"] == [
            {"dialect": "BIGQUERY", "expression": "AVG(budget_or_zero)"}
        ]

        course_metrics = {metric["name"]: metric for metric in course["metrics"]}
        assert course_metrics["computed_avg_credits"]["expression"]["nonportable_dialects"] == [
            {
                "dialect": "BIGQUERY",
                "expression": "SAFE_DIVIDE(SUM(credits), NULLIF(COUNT(course_id), 0))",
            }
        ]
        assert "metrics" not in model

        assert model["relationships"] == [
            {
                "name": "CollegeDept_to_Department_destination",
                "from": "College",
                "to": "Department",
                "from_columns": ["college_id"],
                "to_columns": ["college_id"],
                "cardinality": "OneToMany",
            },
            {
                "name": "DeptCourse_to_Course_destination",
                "from": "Department",
                "to": "Course",
                "from_columns": ["dept_id"],
                "to_columns": ["dept_id"],
                "cardinality": "OneToMany",
            },
        ]

        messages = [str(item.message) for item in caught]
        assert any("computed_avg_credits" in message and "inlined" in message for message in messages)
        assert any("avg_budget_inline" in message and "unmatched rows" in message for message in messages)
        assert not any("avg_budget_property" in message for message in messages)

    def test_preserves_bigquery_extensions_on_fields_and_measures(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(id)
          PROPERTIES (
            id,
            balance OPTIONS(extensions=[('unit', 'USD'), ('currency', 'USD')]),
            MEASURE(SUM(balance)) AS total OPTIONS(extensions=[('aggregation', 'gross')])
          )
        )"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            model = _convert(ddl)

        dataset = model["datasets"][0]
        balance = next(field for field in dataset["fields"] if field["name"] == "balance")
        total = dataset["metrics"][0]
        assert balance["nonportable_extensions"] == [
            {
                "vendor_name": "BIGQUERY",
                "data": {
                    "extensions": [
                        {"key": "unit", "value": "USD"},
                        {"key": "currency", "value": "USD"},
                    ]
                },
            }
        ]
        assert total["nonportable_extensions"] == [
            {
                "vendor_name": "BIGQUERY",
                "data": {
                    "extensions": [{"key": "aggregation", "value": "gross"}]
                },
            }
        ]
        assert not any("extension" in str(item.message).lower() for item in caught)

    def test_maps_self_referential_edge_to_its_foreign_key(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.Organization
        NODE TABLES (
          graph_db.Employee KEY(emp_id) PROPERTIES(emp_id)
        )
        EDGE TABLES (
          graph_db.Employee AS Manages
            SOURCE KEY(manager_id) REFERENCES Employee(emp_id)
            DESTINATION KEY(emp_id) REFERENCES Employee(emp_id)
            NO PROPERTIES
        )"""

        model = _convert(ddl)

        assert model["relationships"] == [
            {
                "name": "Manages_to_Employee_source",
                "from": "Employee",
                "to": "Employee",
                "from_columns": ["manager_id"],
                "to_columns": ["emp_id"],
                "cardinality": "ManyToOne",
            }
        ]
        assert {field["name"] for field in model["datasets"][0]["fields"]} == {
            "emp_id",
            "manager_id",
        }

    def test_maps_self_referential_edge_when_foreign_key_is_on_destination(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.Organization
        NODE TABLES (
          graph_db.Employee KEY(emp_id) PROPERTIES(emp_id)
        )
        EDGE TABLES (
          graph_db.Employee AS ReportsTo
            SOURCE KEY(emp_id) REFERENCES Employee(emp_id)
            DESTINATION KEY(manager_id) REFERENCES Employee(emp_id)
            NO PROPERTIES
        )"""

        model = _convert(ddl)

        assert model["relationships"] == [
            {
                "name": "ReportsTo_to_Employee_destination",
                "from": "Employee",
                "to": "Employee",
                "from_columns": ["manager_id"],
                "to_columns": ["emp_id"],
                "cardinality": "ManyToOne",
            }
        ]
        assert {field["name"] for field in model["datasets"][0]["fields"]} == {
            "emp_id",
            "manager_id",
        }

    def test_maps_self_referential_edge_when_both_endpoints_use_node_key(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.Organization
        NODE TABLES (
          graph_db.Employee KEY(emp_id) PROPERTIES(emp_id)
        )
        EDGE TABLES (
          graph_db.Employee AS Self
            SOURCE KEY(emp_id) REFERENCES Employee(emp_id)
            DESTINATION KEY(emp_id) REFERENCES Employee(emp_id)
            NO PROPERTIES
        )"""

        model = _convert(ddl)

        assert model["relationships"] == [
            {
                "name": "Self_to_Employee_source",
                "from": "Employee",
                "to": "Employee",
                "from_columns": ["emp_id"],
                "to_columns": ["emp_id"],
                "cardinality": "ManyToOne",
            }
        ]

    def test_rejects_self_referential_edge_with_two_foreign_key_sides(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.Organization
        NODE TABLES (
          graph_db.Employee KEY(emp_id) PROPERTIES(emp_id)
        )
        EDGE TABLES (
          graph_db.Employee AS Colleagues
            SOURCE KEY(employee_id) REFERENCES Employee(emp_id)
            DESTINATION KEY(colleague_id) REFERENCES Employee(emp_id)
            NO PROPERTIES
        )"""

        with pytest.raises(
            BigQueryConversionError,
            match="must identify one endpoint KEY as the node KEY",
        ):
            _convert(ddl)

    def test_inlines_derived_measures_and_reports_loss_of_names(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(id)
          PROPERTIES (
            id, balance,
            MEASURE(SUM(balance)) AS total,
            MEASURE(COUNT(id)) AS count,
            MEASURE(SAFE_DIVIDE(AGG(total), AGG(count))) AS average
          )
        )"""
        with pytest.warns(UserWarning, match="named measure references are not preserved"):
            model = _convert(ddl)
        metrics = {metric["name"]: metric for metric in model["datasets"][0]["metrics"]}
        assert metrics["average"]["expression"]["nonportable_dialects"][0]["expression"] == (
            "SAFE_DIVIDE(SUM(balance), COUNT(id))"
        )

    def test_materializes_an_edge_with_its_own_properties_and_measures(self):
        ddl = """CREATE PROPERTY GRAPH bank.Transfers
        NODE TABLES (
          bank.Account KEY(id) PROPERTIES(id, name)
        )
        EDGE TABLES (
          bank.Transfer KEY(transfer_id)
            SOURCE KEY(from_id) REFERENCES Account
            DESTINATION KEY(to_id) REFERENCES Account
            PROPERTIES (
              transfer_id, from_id, to_id, amount,
              MEASURE(SUM(amount)) AS total_amount
            )
        )"""
        model = _convert(ddl)
        transfer = model["datasets"][1]
        assert transfer["name"] == "Transfer"
        assert transfer["primary_key"] == ["transfer_id"]
        assert {field["name"] for field in transfer["fields"]} == {
            "transfer_id", "from_id", "to_id", "amount"
        }
        assert transfer["metrics"][0]["name"] == "total_amount"
        assert model["relationships"] == [
            {
                "name": "Transfer_to_Account_source",
                "from": "Transfer",
                "to": "Account",
                "from_columns": ["from_id"],
                "to_columns": ["id"],
                "cardinality": "ManyToOne",
            },
            {
                "name": "Transfer_to_Account_destination",
                "from": "Transfer",
                "to": "Account",
                "from_columns": ["to_id"],
                "to_columns": ["id"],
                "cardinality": "ManyToOne",
            },
        ]

    def test_warns_when_bigquery_uses_table_primary_key_missing_from_ddl(self):
        ddl = "CREATE PROPERTY GRAPH graph_db.G NODE TABLES (graph_db.Account PROPERTIES(id))"
        with pytest.warns(UserWarning, match="table primary key is not present in graph DDL"):
            model = _convert(ddl)
        assert "primary_key" not in model["datasets"][0]

    def test_warns_when_all_source_columns_cannot_be_enumerated_from_ddl(self):
        ddl = "CREATE PROPERTY GRAPH graph_db.G NODE TABLES (graph_db.Account KEY(id))"
        with pytest.warns(UserWarning, match="DDL does not list those columns"):
            model = _convert(ddl)
        assert [field["name"] for field in model["datasets"][0]["fields"]] == ["id"]

    def test_rejects_unknown_and_circular_measure_references(self):
        unknown = """CREATE PROPERTY GRAPH graph_db.G NODE TABLES (
          graph_db.Account KEY(id)
          PROPERTIES (id, MEASURE(AGG(missing)) AS total)
        )"""
        with pytest.raises(BigQueryConversionError, match="Unknown measure 'missing'"):
            _convert(unknown)

        circular = """CREATE PROPERTY GRAPH graph_db.G NODE TABLES (
          graph_db.Account KEY(id)
          PROPERTIES (
            id,
            MEASURE(AGG(second_metric)) AS first_metric,
            MEASURE(AGG(first_metric)) AS second_metric
          )
        )"""
        with pytest.raises(BigQueryConversionError, match="Circular BigQuery measure"):
            _convert(circular)

    def test_rejects_measure_referencing_undeclared_graph_property(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G NODE TABLES (
          graph_db.Account KEY(id)
          PROPERTIES (id, MEASURE(SUM(unlisted_amount)) AS total)
        )"""
        with pytest.raises(
            BigQueryConversionError,
            match="not declared as a graph property",
        ):
            _convert(ddl)

    def test_rejects_metric_name_that_collides_with_key_field(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G NODE TABLES (
          graph_db.Department KEY(id)
          PROPERTIES (name, MEASURE(COUNT(name)) AS id)
        )"""
        with pytest.raises(
            BigQueryConversionError,
            match="both a field and a metric named 'id'",
        ):
            _convert(ddl)

    def test_rejects_metric_name_that_collides_with_relationship_field(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Department KEY(id)
            PROPERTIES (id, MEASURE(COUNT(id)) AS owner_id),
          graph_db.Owner KEY(id) PROPERTIES(id)
        )
        EDGE TABLES (
          graph_db.Department AS DepartmentOwner
            SOURCE KEY(id) REFERENCES Department(id)
            DESTINATION KEY(owner_id) REFERENCES Owner(id)
            NO PROPERTIES
        )"""
        with pytest.raises(
            BigQueryConversionError,
            match="both a field and a metric named 'owner_id'",
        ):
            _convert(ddl)

    def test_reports_field_and_measure_name_collision_clearly(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G NODE TABLES (
          graph_db.Account KEY(id)
          PROPERTIES (name, MEASURE(COUNT(name)) AS name)
        )"""
        with pytest.raises(
            BigQueryConversionError,
            match="defines both a field and a measure named 'name'",
        ):
            _convert(ddl)

    def test_property_measure_does_not_warn_for_unmatched_rows(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G NODE TABLES (
          graph_db.Department KEY(id)
            PROPERTIES (
              id,
              COALESCE(budget, 0) AS budget_or_zero,
              MEASURE(AVG(budget_or_zero)) AS average_budget
            )
        )"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            _convert(ddl)

        assert not any("unmatched rows" in str(item.message) for item in caught)

    @pytest.mark.parametrize(
        "expression, message",
        [
            ("COUNT(*)", r"COUNT\(\*\) or COUNT\(1\)"),
            ("COUNT(1)", r"COUNT\(\*\) or COUNT\(1\)"),
            ("COUNTIF(active)", "unsupported aggregate 'COUNT_IF'"),
            (
                "SUM(amount) FILTER (WHERE active)",
                "aggregate FILTER",
            ),
            (
                "SUM(amount) + amount",
                "outside an aggregate",
            ),
            (
                "SUM(amount) OVER (PARTITION BY active)",
                "subquery or window expression",
            ),
            (
                "(SELECT MAX(amount) FROM account)",
                "subquery or window expression",
            ),
        ],
    )
    def test_rejects_measure_expressions_outside_bigquery_support(self, expression, message):
        ddl = f"""CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(id)
            PROPERTIES (id, amount, active, MEASURE({expression}) AS total)
        )"""
        with pytest.raises(BigQueryConversionError, match=message):
            _convert(ddl)

    def test_accepts_documented_distinct_and_scalar_measure_forms(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(id)
            PROPERTIES (
              id, principal, interest, active,
              MEASURE(SUM(principal + interest) * 1.15) AS total_debt,
              MEASURE(COUNT(DISTINCT CASE WHEN active THEN id ELSE NULL END)) AS active_count
            )
        )"""
        with pytest.warns(UserWarning, match="unmatched rows"):
            model = _convert(ddl)
        metrics = {metric["name"]: metric for metric in model["datasets"][0]["metrics"]}

        assert metrics["total_debt"]["expression"]["nonportable_dialects"][0]["expression"] == (
            "SUM(principal + interest) * 1.15"
        )
        assert "COUNT(DISTINCT CASE WHEN active THEN id ELSE NULL END)" == (
            metrics["active_count"]["expression"]["nonportable_dialects"][0]["expression"]
        )

    def test_warns_when_derived_measure_inlines_null_sensitive_dependency(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(id)
            PROPERTIES (
              id, amount,
              MEASURE(AVG(COALESCE(amount, 0))) AS average_amount,
              MEASURE(AGG(average_amount)) AS derived_average
            )
        )"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            model = _convert(ddl)

        derived = model["datasets"][0]["metrics"][1]
        assert derived["expression"]["nonportable_dialects"][0]["expression"] == (
            "AVG(COALESCE(amount, 0))"
        )
        messages = [str(item.message) for item in caught]
        assert sum("unmatched rows" in message for message in messages) == 2

    def test_rejects_aggregate_property_without_measure_keyword(self):
        invalid = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(id) PROPERTIES (id, SUM(amount) AS total)
        )"""
        with pytest.raises(BigQueryConversionError, match="row-level expression"):
            _convert(invalid)

    def test_rejects_non_graph_statements_and_extra_statements(self):
        with pytest.raises(BigQueryConversionError, match="Expected 'CREATE'"):
            _convert("DROP PROPERTY GRAPH graph_db.G")
        model = _convert(
            "CREATE PROPERTY GRAPH IF NOT EXISTS graph_db.G "
            "NODE TABLES (graph_db.A KEY(id) NO PROPERTIES)"
        )
        assert model["name"] == "G"
        with pytest.raises(BigQueryConversionError, match="cannot combine OR REPLACE"):
            _convert(
                "CREATE OR REPLACE PROPERTY GRAPH IF NOT EXISTS graph_db.G "
                "NODE TABLES (graph_db.A KEY(id) NO PROPERTIES)"
            )
        with pytest.raises(BigQueryConversionError, match="additional DDL"):
            _convert(
                "CREATE PROPERTY GRAPH graph_db.G NODE TABLES (graph_db.A KEY(id)); "
                "DROP PROPERTY GRAPH graph_db.G"
            )

    def test_empty_input_is_rejected(self):
        with pytest.raises(BigQueryConversionError, match="input is empty"):
            convert_bigquery_to_ossie("  ")

    def test_imports_multiple_roots_and_quoted_identifiers(self):
        ddl = """CREATE PROPERTY GRAPH `graph-db`.`Graph One`
        NODE TABLES (
          `graph-db`.`Course Table` AS Course KEY(`course-id`)
            PROPERTIES (`course-id`, credits),
          `graph-db`.Department KEY(dept_id) PROPERTIES(dept_id, name)
        )"""
        model = _convert(ddl)

        assert model["name"] == "Graph One"
        assert [dataset["name"] for dataset in model["datasets"]] == [
            "Course", "Department"
        ]
        course = model["datasets"][0]
        assert course["source"] == "`graph-db`.`Course Table`"
        assert course["primary_key"] == ["course-id"]
        assert {field["name"] for field in course["fields"]} == {
            "course-id", "credits"
        }

    def test_imports_multiple_unconnected_node_tables(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Orders KEY(order_id) PROPERTIES(order_id),
          graph_db.Customers KEY(customer_id) PROPERTIES(customer_id)
        )"""
        model = _convert(ddl)

        assert [dataset["name"] for dataset in model["datasets"]] == [
            "Orders", "Customers"
        ]
        assert "relationships" not in model

    def test_imports_bigquery_information_schema_aliases_with_hyphenated_project_ids(self):
        ddl = """CREATE PROPERTY GRAPH `project-1.graphs.Graph`
        NODE TABLES (
          `project-1.data.Account` AS project-1.data.Account
            KEY(id) PROPERTIES(id),
          `project-1.data.Merchant` AS project-1.data.Merchant
            KEY(id) PROPERTIES(id)
        )
        EDGE TABLES (
          `project-1.data.Purchase` AS project-1.data.Purchase
            KEY(purchase_id)
            SOURCE KEY(account_id) REFERENCES project-1.data.Account(id)
            DESTINATION KEY(merchant_id) REFERENCES project-1.data.Merchant(id)
            NO PROPERTIES
        )"""
        model = _convert(ddl)

        assert [dataset["name"] for dataset in model["datasets"]] == [
            "Account",
            "Merchant",
            "Purchase",
        ]
        assert model["relationships"][0]["to"] == "Account"
        assert model["relationships"][1]["to"] == "Merchant"

    def test_node_keys_remain_fields_when_not_listed_as_properties(self):
        ddl = """CREATE PROPERTY GRAPH bank.Graph
        NODE TABLES (
          bank.Account KEY(account_id) PROPERTIES(name),
          bank.Merchant KEY(merchant_id) PROPERTIES(name)
        )
        EDGE TABLES (
          bank.Purchase KEY(purchase_id)
            SOURCE KEY(account_id) REFERENCES Account(account_id)
            DESTINATION KEY(merchant_id) REFERENCES Merchant(merchant_id)
            NO PROPERTIES
        )"""
        model = _convert(ddl)

        account, merchant = model["datasets"][:2]
        assert {field["name"] for field in account["fields"]} == {
            "name", "account_id"
        }
        assert {field["name"] for field in merchant["fields"]} == {
            "name", "merchant_id"
        }
        assert model["relationships"][0]["from"] == "Purchase"

    def test_labels_without_property_clauses_use_bigquery_defaults(self):
        ddl = """CREATE PROPERTY GRAPH bank.Graph
        NODE TABLES (
          bank.Account KEY(id) LABEL Customer,
          bank.Department KEY(dept_id) DEFAULT LABEL NO PROPERTIES
        )"""
        with pytest.warns(UserWarning) as caught:
            model = _convert(ddl)

        assert [dataset["name"] for dataset in model["datasets"]] == [
            "Account", "Department"
        ]
        assert [field["name"] for field in model["datasets"][0]["fields"]] == ["id"]
        assert [field["name"] for field in model["datasets"][1]["fields"]] == ["dept_id"]
        assert any("all source columns" in str(item.message) for item in caught)

    def test_imports_composite_keys_and_all_columns_except(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(account_id, region_id)
            PROPERTIES ARE ALL COLUMNS EXCEPT (private_note),
          graph_db.Snapshot KEY(snapshot_id) PROPERTIES(id)
        )
        EDGE TABLES (
          graph_db.SnapshotAccount AS SnapshotAccount KEY(snapshot_id)
            SOURCE KEY(account_id, region_id)
              REFERENCES Account(account_id, region_id)
            DESTINATION KEY(snapshot_id) REFERENCES Snapshot(snapshot_id)
            NO PROPERTIES
        )"""
        with pytest.warns(UserWarning, match="all source columns except private_note"):
            model = _convert(ddl)

        account, snapshot, edge = model["datasets"]
        assert account["primary_key"] == ["account_id", "region_id"]
        assert snapshot["name"] == "Snapshot"
        assert edge["name"] == "SnapshotAccount"
        assert edge["primary_key"] == ["snapshot_id"]
        assert {field["name"] for field in account["fields"]} == {
            "account_id", "region_id"
        }
        assert model["relationships"] == [
            {
                "name": "SnapshotAccount_to_Account_source",
                "from": "SnapshotAccount",
                "to": "Account",
                "from_columns": ["account_id", "region_id"],
                "to_columns": ["account_id", "region_id"],
                "cardinality": "ManyToOne",
            },
            {
                "name": "SnapshotAccount_to_Snapshot_destination",
                "from": "SnapshotAccount",
                "to": "Snapshot",
                "from_columns": ["snapshot_id"],
                "to_columns": ["snapshot_id"],
                "cardinality": "ManyToOne",
            },
        ]

    def test_simple_edge_defined_on_source_endpoint(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(account_id) PROPERTIES(account_id),
          graph_db.Branch KEY(branch_id) PROPERTIES(branch_id)
        )
        EDGE TABLES (
          graph_db.Account AS AccountBranch KEY(account_id)
            SOURCE KEY(account_id) REFERENCES Account(account_id)
            DESTINATION KEY(branch_id) REFERENCES Branch(branch_id)
            NO PROPERTIES
        )"""
        model = _convert(ddl)

        assert model["relationships"] == [
            {
                "name": "AccountBranch_to_Branch_destination",
                "from": "Account",
                "to": "Branch",
                "from_columns": ["branch_id"],
                "to_columns": ["branch_id"],
                "cardinality": "ManyToOne",
            }
        ]
        assert "branch_id" in {
            field["name"] for field in model["datasets"][0]["fields"]
        }

    def test_merges_properties_from_multiple_labels_and_warns_on_label_metadata(self):
        ddl = """CREATE PROPERTY GRAPH graph_db.G
        NODE TABLES (
          graph_db.Account KEY(id)
            LABEL Customer OPTIONS(description="Customer", synonyms=["buyer"])
              PROPERTIES(id, name OPTIONS(description="Full name", synonyms=["display name"])),
            graph_db.Account AS Supplier KEY(id)
              LABEL Vendor PROPERTIES(id, vendor_code)
        )"""
        with pytest.warns(UserWarning) as caught:
            model = _convert(ddl)

        assert [dataset["name"] for dataset in model["datasets"]] == [
            "Account", "Supplier"
        ]
        fields = {field["name"]: field for field in model["datasets"][0]["fields"]}
        assert fields["name"]["ai_context"] == {"synonyms": ["display name"]}
        assert fields["name"]["description"] == "Full name"
        messages = [str(item.message) for item in caught]
        assert any("Label metadata on 'Customer'" in message for message in messages)
        assert any("Graph label 'Customer'" in message for message in messages)
