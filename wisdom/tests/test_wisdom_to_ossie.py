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

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from ossie import OssieDialect, OssieSemanticModel
from ossie_wisdom import ConverterIssueType, OssieToWisdomConverter, WisdomToOssieConverter

FIXTURE = Path(__file__).parent / "fixtures" / "sample_export.json"


@pytest.fixture(scope="module")
def result():
    export = json.loads(FIXTURE.read_text())
    return WisdomToOssieConverter().convert(export)


@pytest.fixture(scope="module")
def model(result):
    return result.output


def _issues_of(result, issue_type):
    return [issue for issue in result.issues if issue.issue_type is issue_type]


def test_model_name_and_description(model):
    assert model.name == "Sample Sales"
    assert model.description == "Synthetic sales domain used for converter tests"


def test_knowledge_becomes_model_ai_context(model):
    assert model.ai_context == (
        "Only answer questions about sales data.\n"
        "- The fiscal year starts in February.\n"
        "- Pipeline refers to open orders expected to close this quarter."
    )


def test_datasets(model):
    datasets = {dataset.name: dataset for dataset in model.datasets}
    assert set(datasets) == {"orders", "customers", "tags"}
    assert datasets["orders"].source == "analytics.sales.orders"
    assert datasets["orders"].description == "Customer orders"
    # Explicit primaryKey wins; otherwise per-column isPrimaryKey flags are collected.
    assert datasets["customers"].primary_key == ["customer_id"]
    assert datasets["orders"].primary_key == ["order_id"]
    assert datasets["tags"].primary_key is None


def test_columns_become_fields(model):
    orders = next(dataset for dataset in model.datasets if dataset.name == "orders")
    fields = {field.name: field for field in orders.fields}
    assert fields["order_id"].expression.nonportable_dialects[0].expression == "order_id"
    assert fields["order_id"].expression.nonportable_dialects[0].dialect == OssieDialect.SNOWFLAKE
    assert fields["order_date"].dimension.is_time is True
    assert fields["order_id"].dimension is None
    assert fields["status"].label == "Order Status"
    assert fields["status"].description == "Current order status"
    # Hidden columns are included.
    assert "amount" in fields
    # Non-identifier column names are quoted in the expression so they parse as SQL.
    assert fields["Discount - Percent"].expression.nonportable_dialects[0].expression == '"Discount - Percent"'


@pytest.mark.parametrize(
    ("dialect", "quote", "keyword", "ordinary"),
    [
        ("ansi", '"', "current_catalog", "qualify"),
        ("ansi_sql", '"', "current_schema", "sample"),
        ("snowflake", '"', "qualify", "limit"),
        ("databricks", "`", "anti", "unnest"),
        ("bigquery", "`", "unnest", "anti"),
    ],
)
def test_sql_keywords_are_column_references(dialect, quote, keyword, ordinary):
    export = json.loads(FIXTURE.read_text())
    export["connections"][0]["dialect"] = dialect
    table = export["tables"][0]["zsheet_json"]
    names = ["order", "SELECT", "Group", "current_date", "Current_User", "current_timestamp", "NULL", "true", keyword]
    if dialect in ("ansi", "ansi_sql"):
        names.append("user")
    controls = ["order_count", "current_date_id", "selected", ordinary]
    table["columns"].extend({"name": name} for name in names + controls)

    model = WisdomToOssieConverter().convert(export).output
    orders = next(dataset for dataset in model.datasets if dataset.name == "orders")
    expressions = {field.name: field.expression.nonportable_dialects[0].expression for field in orders.fields}
    for name in names:
        assert expressions[name] == f"{quote}{name}{quote}"
    for name in controls:
        assert expressions[name] == name

    restored = OssieToWisdomConverter().convert(model).output
    columns = restored["tables"][0]["zsheet_json"]["columns"]
    assert {column["name"] for column in columns} >= set(names + controls)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a`b", r"`a\`b`"),
        (r"a\b", r"`a\\b`"),
        (r"a\`b", r"`a\\\`b`"),
        ("ends\\", r"`ends\\`"),
    ],
)
def test_bigquery_column_escapes_survive_import_and_export(name, expected):
    export = json.loads(FIXTURE.read_text())
    export["connections"][0]["dialect"] = "bigquery"
    table = export["tables"][0]["zsheet_json"]
    table["columns"].append({"name": name})
    table["formulas"].append({"name": "adjusted", "expression": expected + " + 1"})
    model = WisdomToOssieConverter().convert(export).output
    orders = next(ds for ds in model.datasets if ds.name == "orders")
    expressions = {f.name: f.expression.nonportable_dialects[0].expression for f in orders.fields}
    assert expressions[name] == expected
    restored = OssieToWisdomConverter().convert(model).output["tables"][0]["zsheet_json"]
    assert name in {c["name"] for c in restored["columns"]}
    assert {f["name"]: f["expression"] for f in restored["formulas"]}["adjusted"] == expected + " + 1"


def test_ansi_column_reads_the_stored_value_instead_of_the_current_date():
    export = json.loads(FIXTURE.read_text())
    export["connections"][0]["dialect"] = "ansi"
    export["tables"][0]["zsheet_json"]["columns"].append({"name": "current_date"})

    model = WisdomToOssieConverter().convert(export).output
    field = next(field for field in model.datasets[0].fields if field.name == "current_date")
    sql = field.expression.nonportable_dialects[0].expression
    with closing(sqlite3.connect(":memory:")) as db:
        assert db.execute(f'SELECT {sql} FROM (SELECT 71 AS "current_date")').fetchone() == (71,)


def test_column_and_formula_can_use_the_same_keyword():
    export = json.loads(FIXTURE.read_text())
    table = export["tables"][0]["zsheet_json"]
    table["columns"].append({"name": "current_date"})
    table["formulas"].append({"name": "today", "expression": "current_date"})

    model = WisdomToOssieConverter().convert(export).output
    fields = {field.name: field for field in model.datasets[0].fields}
    assert fields["current_date"].expression.nonportable_dialects[0].expression == '"current_date"'
    assert fields["today"].expression.nonportable_dialects[0].expression == "current_date"


def test_formulas_become_fields(model):
    orders = next(dataset for dataset in model.datasets if dataset.name == "orders")
    fields = {field.name: field for field in orders.fields}
    is_large = fields["is_large"]
    assert is_large.expression.nonportable_dialects[0].expression == 'CASE WHEN "orders"."amount" > 100 THEN TRUE ELSE FALSE END'
    assert is_large.expression.nonportable_dialects[0].dialect == OssieDialect.SNOWFLAKE
    assert is_large.label == "Is Large"
    assert is_large.description == "true when the order amount exceeds 100"


def test_formula_colliding_with_column_is_dropped(result, model):
    customers = next(dataset for dataset in model.datasets if dataset.name == "customers")
    assert [field.name for field in customers.fields].count("region") == 1
    dropped = _issues_of(result, ConverterIssueType.DUPLICATE_FIELD_DROPPED)
    assert [issue.element_name for issue in dropped] == ["customers.region"]


def test_unsupported_dialect_falls_back_to_ansi(result, model):
    tags = next(dataset for dataset in model.datasets if dataset.name == "tags")
    assert all(field.expression.nonportable_dialects[0].dialect == OssieDialect.ANSI_SQL for field in tags.fields)
    unsupported = _issues_of(result, ConverterIssueType.UNSUPPORTED_DIALECT)
    assert len(unsupported) == 1
    assert "postgres" in unsupported[0].element_name


def test_relationship_directions(model):
    relationships = {relationship.name: relationship for relationship in model.relationships}
    # MANY_TO_ONE keeps left as the many side.
    many_to_one = relationships["orders_to_customers"]
    assert (many_to_one.from_dataset, many_to_one.to) == ("orders", "customers")
    assert many_to_one.from_columns == ["customer_id"]
    assert many_to_one.to_columns == ["customer_id"]
    # ONE_TO_MANY is flipped so `from` is the many side; the name is deduped.
    flipped = relationships["orders_to_customers_2"]
    assert (flipped.from_dataset, flipped.to) == ("orders", "customers")


def test_non_string_relationship_type_is_kept_as_many_to_one():
    export = json.loads(FIXTURE.read_text())
    edge = export["domain"]["zsheet_json"]["relationshipGraph"]["relationships"][0]
    edge["properties"]["relationshipType"] = {"unexpected": "shape"}
    model = WisdomToOssieConverter().convert(export).output
    relationship = model.relationships[0]
    assert (relationship.from_dataset, relationship.to) == ("orders", "customers")
    assert relationship.ai_context is None
    assert relationship.nonportable_extensions is None


def _wisdom_extension_data(relationship):
    extensions = [ext for ext in relationship.nonportable_extensions or [] if ext.vendor_name == "WISDOM"]
    assert len(extensions) == 1
    return extensions[0].data


def test_relationship_types_are_stored_in_a_wisdom_extension(model):
    relationships = {relationship.name: relationship for relationship in model.relationships}
    assert _wisdom_extension_data(relationships["orders_to_customers_2"]) == {
        "_v": 1,
        "relationshipType": "ONE_TO_MANY",
        "normalizedEndpoints": ["orders", "customers"],
    }
    assert _wisdom_extension_data(relationships["orders_to_tags"]) == {
        "_v": 1,
        "relationshipType": "MANY_TO_MANY",
        "normalizedEndpoints": ["orders", "tags"],
    }
    # MANY_TO_ONE is what Ossie direction already says, so nothing is stored.
    assert relationships["orders_to_customers"].nonportable_extensions is None
    assert relationships["orders_to_tags_2"].nonportable_extensions is None


def test_one_to_many_gets_no_ai_context_note(model):
    # The note would contradict the flipped direction; the type lives in the WISDOM extension.
    relationships = {relationship.name: relationship for relationship in model.relationships}
    assert relationships["orders_to_customers_2"].ai_context is None


def test_one_to_one_keeps_its_note_and_stores_its_type():
    export = json.loads(FIXTURE.read_text())
    edge = export["domain"]["zsheet_json"]["relationshipGraph"]["relationships"][0]
    edge["properties"]["relationshipType"] = "ONE_TO_ONE"
    relationship = WisdomToOssieConverter().convert(export).output.relationships[0]
    assert relationship.ai_context == "one-to-one relationship"
    assert _wisdom_extension_data(relationship) == {
        "_v": 1,
        "relationshipType": "ONE_TO_ONE",
        "normalizedEndpoints": ["orders", "customers"],
    }


def test_many_to_many_is_kept_with_cardinality_loss(result, model):
    relationships = {relationship.name: relationship for relationship in model.relationships}
    many_to_many = relationships["orders_to_tags"]
    assert many_to_many.ai_context == "many-to-many relationship; cardinality is not representable in Ossie"
    losses = _issues_of(result, ConverterIssueType.CARDINALITY_LOSS)
    assert [issue.element_name for issue in losses] == ["orders <-> tags"]


def test_compound_and_join_is_flattened(model):
    relationships = {relationship.name: relationship for relationship in model.relationships}
    compound = relationships["orders_to_tags_2"]
    assert compound.from_columns == ["order_id", "customer_id"]
    assert compound.to_columns == ["order_id", "customer_id"]


def test_or_join_is_dropped(result, model):
    assert len(model.relationships) == 4
    dropped = _issues_of(result, ConverterIssueType.RELATIONSHIP_DROPPED)
    assert [issue.element_name for issue in dropped] == ["orders <-> tags"]


def test_measures_become_metrics(result, model):
    metrics = {metric.name: metric for metric in model.metrics}
    assert set(metrics) == {"total_amount", "customers_total_amount"}
    total = metrics["total_amount"]
    assert total.expression.nonportable_dialects[0].expression == 'SUM("orders"."amount")'
    assert total.expression.nonportable_dialects[0].dialect == OssieDialect.SNOWFLAKE
    assert total.description == "Total order amount"
    collisions = _issues_of(result, ConverterIssueType.METRIC_NAME_COLLISION)
    assert [issue.element_name for issue in collisions] == ["customers.total_amount"]


def test_stale_measure_is_kept_with_warning(result, model):
    assert any(metric.name == "total_amount" for metric in model.metrics)
    stale = _issues_of(result, ConverterIssueType.STALE_MEASURE)
    assert [issue.element_name for issue in stale] == ["orders.total_amount"]


def test_output_round_trips_through_ossie_yaml(result):
    serialized = yaml.safe_load(result.output.to_ossie_yaml())
    assert next(iter(serialized)) == "version"
    assert serialized["name"] == "Sample Sales"
    assert "semantic_model" not in serialized
    document = OssieSemanticModel.model_validate(serialized)
    assert document == result.output


def test_export_without_tables_is_rejected():
    with pytest.raises(ValueError, match="no tables"):
        WisdomToOssieConverter().convert({"domain": {"zsheet_json": {"ref": {"name": "empty"}}}, "tables": []})
