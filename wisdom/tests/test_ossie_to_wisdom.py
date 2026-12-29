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
from pathlib import Path

import pytest

from ossie import (
    OssieNonportableExtension,
    OssieDataset,
    OssieDialect,
    OssieDialectExpression,
    OssieExpression,
    OssieField,
    OssieRelationship,
    OssieSemanticModel,
)
from ossie_wisdom import ConverterIssueType, OssieToWisdomConverter, WisdomToOssieConverter
from ossie_wisdom.wisdom_to_ossie import RELATIONSHIP_TYPE_NOTES

FIXTURE = Path(__file__).parent / "fixtures" / "sample_export.json"


def _snowflake(expression):
    return OssieExpression(nonportable_dialects=[OssieDialectExpression(dialect=OssieDialect.SNOWFLAKE, expression=expression)])


def _expr(*dialect_expressions):
    return OssieExpression(
        nonportable_dialects=[
            OssieDialectExpression(dialect=dialect, expression=expression)
            for dialect, expression in dialect_expressions
        ]
    )


@pytest.fixture(scope="module")
def ossie_document():
    export = json.loads(FIXTURE.read_text())
    return WisdomToOssieConverter().convert(export).output


@pytest.fixture(scope="module")
def result(ossie_document):
    return OssieToWisdomConverter().convert(ossie_document, exported_at="2026-07-10T00:00:00+00:00")


@pytest.fixture(scope="module")
def export(result):
    return result.output


def _issues_of(result, issue_type):
    return [issue for issue in result.issues if issue.issue_type is issue_type]


def _table(export, name):
    return next(
        table["zsheet_json"] for table in export["tables"] if table["zsheet_json"]["ref"]["name"] == name
    )


def test_export_envelope(export):
    assert export["version"] == "1.0"
    assert export["export_metadata"]["domain_name"] == "Sample Sales"
    assert export["export_metadata"]["source_domain_id"] == export["domain"]["zsheet_json"]["ref"]["uuid"]
    domain = export["domain"]["zsheet_json"]
    assert domain["zsheetType"] == "DOMAIN"
    assert domain["description"] == "Synthetic sales domain used for converter tests"


def test_ai_context_splits_into_instructions_and_knowledge(export):
    domain = export["domain"]["zsheet_json"]
    assert domain["domainSystemInstructions"] == "Only answer questions about sales data."
    assert [knowledge["content"] for knowledge in domain["knowledge"]] == [
        "The fiscal year starts in February.",
        "Pipeline refers to open orders expected to close this quarter.",
    ]


def test_tables_and_locations(export):
    orders = _table(export, "orders")
    assert orders["location"]["database"] == "analytics"
    assert orders["location"]["schema"] == "sales"
    assert orders["location"]["dbTable"] == "orders"
    assert orders["primaryKey"] == {"columns": ["order_id"]}
    assert _table(export, "customers")["primaryKey"] == {"columns": ["customer_id"]}
    metadata = {entry["zsheet_uuid"]: entry for entry in export["table_metadata"]}
    assert metadata[orders["ref"]["uuid"]]["table_name"] == "orders"


@pytest.mark.parametrize(
    ("dialect", "name", "expression"),
    [
        ("ansi", 'a"b', '"a""b"'),
        ("snowflake", 'a."b"', '"a.""b"""'),
        ("bigquery", "a`b", None),
        ("databricks", "a.`b`", "`a.``b```"),
    ],
)
def test_escaped_column_stays_a_column_on_repeated_round_trips(dialect, name, expression):
    export = json.loads(FIXTURE.read_text())
    export["connections"][0]["dialect"] = dialect
    table = _table(export, "orders")
    table["columns"].append({"name": name, "description": "physical"})
    # Verify column identity independently of the BigQuery writer's escape style.
    formula = (expression or "amount") + " + 1"
    table["formulas"].append({"name": "adjusted", "expression": formula})

    for _ in range(2):
        model = WisdomToOssieConverter().convert(export).output
        field = next(f for f in model.datasets[0].fields if f.name == name)
        if expression is not None:
            assert field.expression.nonportable_dialects[0].expression == expression
        export = OssieToWisdomConverter().convert(model).output
        table = _table(export, "orders")
        columns = {c["name"]: c for c in table["columns"]}
        formulas = {f["name"]: f["expression"] for f in table["formulas"]}
        assert name in columns
        assert columns[name]["description"] == "physical"
        assert name not in formulas
        assert formulas["adjusted"] == formula


def test_fields_split_into_columns_and_formulas(export):
    orders = _table(export, "orders")
    column_names = [column["name"] for column in orders["columns"]]
    assert "order_id" in column_names
    # A quoted bare-name expression is recognized as a plain column.
    assert "Discount - Percent" in column_names
    formulas = {formula["name"]: formula for formula in orders["formulas"]}
    assert set(formulas) == {"is_large"}
    assert formulas["is_large"]["expression"] == 'CASE WHEN "orders"."amount" > 100 THEN TRUE ELSE FALSE END'
    assert formulas["is_large"]["properties"]["displayName"] == "Is Large"
    status = next(column for column in orders["columns"] if column["name"] == "status")
    assert status["description"] == "Current order status"
    assert status["properties"]["displayName"] == "Order Status"


def test_metrics_attach_to_referenced_tables(export):
    orders_measures = {measure["name"] for measure in _table(export, "orders")["measures"]}
    customers_measures = {measure["name"] for measure in _table(export, "customers")["measures"]}
    assert orders_measures == {"total_amount"}
    assert customers_measures == {"customers_total_amount"}


def test_wisdom_extensions_are_consumed_on_round_trip(result):
    assert _issues_of(result, ConverterIssueType.CUSTOM_EXTENSION_DROPPED) == []
    assert _issues_of(result, ConverterIssueType.RELATIONSHIP_TYPE_UNRESOLVED) == []


def test_relationship_types_restored(export):
    edges = export["domain"]["zsheet_json"]["relationshipGraph"]["relationships"]
    types = [edge["properties"]["relationshipType"] for edge in edges]
    assert types == ["MANY_TO_ONE", "ONE_TO_MANY", "MANY_TO_MANY", "MANY_TO_ONE"]
    compound = edges[3]["properties"]["compoundJoinCondition"]["nestedCondition"]
    assert compound["logicalOperator"] == "AND"
    assert len(compound["conditions"]) == 2


def _without_uuids(value):
    if isinstance(value, dict):
        return {key: _without_uuids(item) for key, item in value.items() if key != "uuid"}
    if isinstance(value, list):
        return [_without_uuids(item) for item in value]
    return value


def test_relationships_round_trip_from_wisdom(export):
    original = json.loads(FIXTURE.read_text())["domain"]["zsheet_json"]["relationshipGraph"]["relationships"]
    # The OR-joined edge is not representable in Ossie and is dropped (with an issue) on the way in.
    representable = [
        edge
        for edge in original
        if edge["properties"].get("compoundJoinCondition", {}).get("nestedCondition", {}).get("logicalOperator") != "OR"
    ]
    edges = export["domain"]["zsheet_json"]["relationshipGraph"]["relationships"]
    # ZSheet uuids are regenerated from names, so compare everything else.
    assert _without_uuids(edges) == _without_uuids(representable)


def test_connections_are_per_dialect(export):
    dialects = {connection["dialect"] for connection in export["connections"]}
    assert dialects == {"snowflake", "ansi"}
    assert _table(export, "orders")["location"]["connectionId"] == "et-connection-snowflake"
    assert _table(export, "tags")["location"]["connectionId"] == "et-connection-ansi"


def test_round_trip_preserves_ossie_document(ossie_document, export):
    round_tripped = WisdomToOssieConverter().convert(export).output
    assert round_tripped == ossie_document


def test_deterministic_output(ossie_document, export):
    again = OssieToWisdomConverter().convert(ossie_document, exported_at="2026-07-10T00:00:00+00:00").output
    assert again == export


def test_unrepresentable_elements_are_reported():
    dataset = OssieDataset(
        name="orders",
        source="analytics.sales.orders",
        unique_keys=[["order_id"]],
        fields=[
            OssieField(name="order_id", expression=_snowflake("order_id"), ai_context="the identifier"),
        ],
    )
    document = OssieSemanticModel(
        name="first",
        datasets=[dataset],
        relationships=[
            OssieRelationship(
                name="orders_to_missing",
                from_dataset="orders",
                to="missing",
                from_columns=["x"],
                to_columns=["y"],
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.UNIQUE_KEYS_DROPPED)] == ["orders"]
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.AI_CONTEXT_DROPPED)] == [
        "orders.order_id"
    ]
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.RELATIONSHIP_DROPPED)] == [
        "orders_to_missing"
    ]
    assert result.output["domain"]["zsheet_json"]["relationshipGraph"]["relationships"] == []


def test_one_to_one_note_restores_relationship_type():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="a", source="db.s.a"),
            OssieDataset(name="b", source="db.s.b"),
        ],
        relationships=[
            OssieRelationship(
                name="a_to_b",
                from_dataset="a",
                to="b",
                from_columns=["id"],
                to_columns=["id"],
                ai_context="one-to-one relationship",
            )
        ],
    )
    export = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00").output
    edges = export["domain"]["zsheet_json"]["relationshipGraph"]["relationships"]
    assert edges[0]["properties"]["relationshipType"] == "ONE_TO_ONE"


def test_relationship_note_with_surrounding_whitespace_still_matches():
    # A YAML block scalar (`ai_context: |`) loads with a trailing newline.
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="a", source="db.s.a"),
            OssieDataset(name="b", source="db.s.b"),
        ],
        relationships=[
            OssieRelationship(
                name="a_to_b",
                from_dataset="a",
                to="b",
                from_columns=["id"],
                to_columns=["id"],
                ai_context="one-to-one relationship\n",
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    edge = result.output["domain"]["zsheet_json"]["relationshipGraph"]["relationships"][0]
    assert edge["properties"]["relationshipType"] == "ONE_TO_ONE"
    assert _issues_of(result, ConverterIssueType.AI_CONTEXT_DROPPED) == []


def test_free_text_relationship_note_is_not_read_as_a_type_marker():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="orders", source="db.s.orders"),
            OssieDataset(name="customers", source="db.s.customers"),
        ],
        relationships=[
            OssieRelationship(
                name="orders_to_customers",
                from_dataset="orders",
                to="customers",
                from_columns=["customer_id"],
                to_columns=["id"],
                ai_context="one-to-many, orders to customers",
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    edge = result.output["domain"]["zsheet_json"]["relationshipGraph"]["relationships"][0]
    assert edge["properties"]["relationshipType"] == "MANY_TO_ONE"
    assert edge["leftDataSource"]["zsheet"]["name"] == "orders"
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.AI_CONTEXT_DROPPED)] == [
        "orders_to_customers"
    ]


def test_one_to_many_note_restores_relationship_type_and_direction():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="orders", source="db.s.orders"),
            OssieDataset(name="customers", source="db.s.customers"),
        ],
        relationships=[
            OssieRelationship(
                name="orders_to_customers",
                from_dataset="orders",
                to="customers",
                from_columns=["customer_fk"],
                to_columns=["id"],
                ai_context="one-to-many relationship",
            )
        ],
    )
    export = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00").output
    edge = export["domain"]["zsheet_json"]["relationshipGraph"]["relationships"][0]
    assert edge["properties"]["relationshipType"] == "ONE_TO_MANY"
    assert edge["leftDataSource"]["zsheet"]["name"] == "customers"
    assert edge["rightDataSource"]["zsheet"]["name"] == "orders"
    condition = edge["properties"]["joinCondition"]
    assert (condition["leftColumn"]["name"], condition["leftColumn"]["zsheetRef"]["name"]) == ("id", "customers")
    assert (condition["rightColumn"]["name"], condition["rightColumn"]["zsheetRef"]["name"]) == (
        "customer_fk",
        "orders",
    )


def _wisdom_extension(data):
    return OssieNonportableExtension(vendor_name="WISDOM", data=data)


def _orders_customers_export(**relationship_fields):
    """Exports one orders -> customers relationship with distinct join columns on each side."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="orders", source="db.s.orders"),
            OssieDataset(name="customers", source="db.s.customers"),
        ],
        relationships=[
            OssieRelationship(
                name="orders_to_customers",
                from_dataset="orders",
                to="customers",
                from_columns=["customer_fk"],
                to_columns=["id"],
                **relationship_fields,
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    return result, result.output["domain"]["zsheet_json"]["relationshipGraph"]["relationships"][0]


def _join_sides(edge):
    condition = edge["properties"]["joinCondition"]
    return (
        (edge["leftDataSource"]["zsheet"]["name"], condition["leftColumn"]["name"]),
        (edge["rightDataSource"]["zsheet"]["name"], condition["rightColumn"]["name"]),
    )


@pytest.mark.parametrize("relationship_type", ["ONE_TO_ONE", "MANY_TO_MANY"])
def test_wisdom_extension_restores_relationship_type(relationship_type):
    result, edge = _orders_customers_export(
        nonportable_extensions=[
            _wisdom_extension(
                {"relationshipType": relationship_type, "normalizedEndpoints": ["orders", "customers"]}
            )
        ],
    )
    assert edge["properties"]["relationshipType"] == relationship_type
    assert _join_sides(edge) == (("orders", "customer_fk"), ("customers", "id"))
    assert result.issues == []


def test_wisdom_extension_restores_one_to_many_and_swaps_sides_back():
    result, edge = _orders_customers_export(
        nonportable_extensions=[
            _wisdom_extension({"relationshipType": "ONE_TO_MANY", "normalizedEndpoints": ["orders", "customers"]})
        ],
    )
    assert edge["properties"]["relationshipType"] == "ONE_TO_MANY"
    assert _join_sides(edge) == (("customers", "id"), ("orders", "customer_fk"))
    condition = edge["properties"]["joinCondition"]
    assert condition["leftColumn"]["zsheetRef"]["name"] == "customers"
    assert condition["rightColumn"]["zsheetRef"]["name"] == "orders"
    assert result.issues == []


@pytest.mark.parametrize("relationship_type", ["ONE_TO_ONE", "MANY_TO_MANY"])
def test_reversed_symmetric_relationship_keeps_its_type(relationship_type):
    # Endpoints recorded the other way round, as if `from`/`to` were swapped after import.
    result, edge = _orders_customers_export(
        ai_context=RELATIONSHIP_TYPE_NOTES[relationship_type],
        nonportable_extensions=[
            _wisdom_extension(
                {"relationshipType": relationship_type, "normalizedEndpoints": ["customers", "orders"]}
            )
        ],
    )
    assert edge["properties"]["relationshipType"] == relationship_type
    assert _join_sides(edge) == (("orders", "customer_fk"), ("customers", "id"))
    assert result.issues == []


def test_flipped_one_to_many_follows_the_flip():
    # Imported as customers -> orders, then deliberately flipped to orders -> customers, so orders is
    # now the many side. The export follows the flip as MANY_TO_ONE instead of swapping it back.
    result, edge = _orders_customers_export(
        nonportable_extensions=[
            _wisdom_extension({"relationshipType": "ONE_TO_MANY", "normalizedEndpoints": ["customers", "orders"]})
        ],
    )
    assert edge["properties"]["relationshipType"] == "MANY_TO_ONE"
    assert _join_sides(edge) == (("orders", "customer_fk"), ("customers", "id"))
    assert result.issues == []


def test_wisdom_extension_with_stale_endpoints_exports_many_to_one():
    # An endpoint now points at a different dataset, as if the relationship was edited after import.
    result, edge = _orders_customers_export(
        nonportable_extensions=[
            _wisdom_extension({"relationshipType": "ONE_TO_MANY", "normalizedEndpoints": ["orders", "users"]})
        ],
    )
    assert edge["properties"]["relationshipType"] == "MANY_TO_ONE"
    assert _join_sides(edge) == (("orders", "customer_fk"), ("customers", "id"))
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.RELATIONSHIP_TYPE_UNRESOLVED)] == [
        "orders_to_customers"
    ]
    assert _issues_of(result, ConverterIssueType.CUSTOM_EXTENSION_DROPPED) == []


@pytest.mark.parametrize(
    "data",
    [
        {"relationshipType": "SIDEWAYS", "normalizedEndpoints": ["orders", "customers"]},
        {"relationshipType": {"unexpected": "shape"}, "normalizedEndpoints": ["orders", "customers"]},
        {"relationshipType": "ONE_TO_MANY", "normalizedEndpoints": "orders,customers"},
        {"relationshipType": "ONE_TO_MANY"},
        {"_v": 2, "relationshipType": "ONE_TO_MANY", "normalizedEndpoints": ["orders", "customers"]},
        {"_v": "1", "relationshipType": "ONE_TO_MANY", "normalizedEndpoints": ["orders", "customers"]},
    ],
)
def test_malformed_wisdom_extension_exports_many_to_one(data):
    result, edge = _orders_customers_export(nonportable_extensions=[_wisdom_extension(data)])
    assert edge["properties"]["relationshipType"] == "MANY_TO_ONE"
    assert _join_sides(edge) == (("orders", "customer_fk"), ("customers", "id"))
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.RELATIONSHIP_TYPE_UNRESOLVED)] == [
        "orders_to_customers"
    ]
    assert _issues_of(result, ConverterIssueType.CUSTOM_EXTENSION_DROPPED) == []


def test_consumed_wisdom_extension_is_not_reported_as_dropped():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.s.orders",
                nonportable_extensions=[_wisdom_extension({"note": "not read by the converter"})],
            ),
            OssieDataset(name="customers", source="db.s.customers"),
        ],
        relationships=[
            OssieRelationship(
                name="orders_to_customers",
                from_dataset="orders",
                to="customers",
                from_columns=["customer_fk"],
                to_columns=["id"],
                nonportable_extensions=[
                    _wisdom_extension(
                        {"relationshipType": "ONE_TO_ONE", "normalizedEndpoints": ["orders", "customers"]}
                    )
                ],
            ),
            OssieRelationship(
                name="customers_to_orders",
                from_dataset="customers",
                to="orders",
                from_columns=["id"],
                to_columns=["customer_fk"],
                nonportable_extensions=[
                    _wisdom_extension(
                        {"relationshipType": "ONE_TO_ONE", "normalizedEndpoints": ["customers", "orders"]}
                    ),
                    OssieNonportableExtension(vendor_name="SIGMA", data={}),
                ],
            ),
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    edges = result.output["domain"]["zsheet_json"]["relationshipGraph"]["relationships"]
    assert [edge["properties"]["relationshipType"] for edge in edges] == ["ONE_TO_ONE", "ONE_TO_ONE"]
    # Only the WISDOM relationship entries are read; the dataset entry and the other vendor's are still dropped.
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.CUSTOM_EXTENSION_DROPPED)] == [
        "orders",
        "customers_to_orders",
    ]


@pytest.mark.parametrize("relationship_type", ["ONE_TO_MANY", "ONE_TO_ONE", "MANY_TO_MANY"])
def test_legacy_note_without_wisdom_extension_restores_relationship_type(relationship_type):
    # Documents generated before the WISDOM extension only carry the note.
    result, edge = _orders_customers_export(ai_context=f"  {RELATIONSHIP_TYPE_NOTES[relationship_type]}\n")
    assert edge["properties"]["relationshipType"] == relationship_type
    assert result.issues == []


def test_wisdom_extension_wins_over_a_conflicting_note():
    result, edge = _orders_customers_export(
        ai_context="one-to-many relationship",
        nonportable_extensions=[
            _wisdom_extension({"relationshipType": "ONE_TO_ONE", "normalizedEndpoints": ["orders", "customers"]})
        ],
    )
    assert edge["properties"]["relationshipType"] == "ONE_TO_ONE"
    assert _join_sides(edge) == (("orders", "customer_fk"), ("customers", "id"))
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.AI_CONTEXT_DROPPED)] == [
        "orders_to_customers"
    ]


def test_note_is_read_when_wisdom_extension_is_stale():
    result, edge = _orders_customers_export(
        ai_context="one-to-one relationship",
        nonportable_extensions=[
            _wisdom_extension({"relationshipType": "ONE_TO_ONE", "normalizedEndpoints": ["orders", "users"]})
        ],
    )
    assert edge["properties"]["relationshipType"] == "ONE_TO_ONE"
    assert [(issue.issue_type, issue.element_name) for issue in result.issues] == [
        (ConverterIssueType.CUSTOM_EXTENSION_DROPPED, "orders_to_customers")
    ]


def test_renamed_dataset_keeps_many_to_many_through_its_note():
    # Imported as orders MANY_TO_MANY tags, then `tags` was renamed to `order_tags` in Ossie, which
    # updates `to` but not the WISDOM entry. MANY_TO_ONE would tell Wisdom `to` is unique and fan out joins.
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="orders", source="db.s.orders"),
            OssieDataset(name="order_tags", source="db.s.order_tags"),
        ],
        relationships=[
            OssieRelationship(
                name="orders_to_tags",
                from_dataset="orders",
                to="order_tags",
                from_columns=["order_id"],
                to_columns=["order_id"],
                ai_context=RELATIONSHIP_TYPE_NOTES["MANY_TO_MANY"],
                nonportable_extensions=[
                    _wisdom_extension({"relationshipType": "MANY_TO_MANY", "normalizedEndpoints": ["orders", "tags"]})
                ],
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    edge = result.output["domain"]["zsheet_json"]["relationshipGraph"]["relationships"][0]
    assert edge["properties"]["relationshipType"] == "MANY_TO_MANY"
    assert [(issue.issue_type, issue.element_name) for issue in result.issues] == [
        (ConverterIssueType.CUSTOM_EXTENSION_DROPPED, "orders_to_tags")
    ]


@pytest.mark.parametrize("data", [{}, {"_v": 2, "relationshipType": "ONE_TO_MANY"}])
def test_unreadable_wisdom_extension_falls_back_to_the_note(data):
    result, edge = _orders_customers_export(
        ai_context="one-to-one relationship", nonportable_extensions=[_wisdom_extension(data)]
    )
    assert edge["properties"]["relationshipType"] == "ONE_TO_ONE"
    assert [(issue.issue_type, issue.element_name) for issue in result.issues] == [
        (ConverterIssueType.CUSTOM_EXTENSION_DROPPED, "orders_to_customers")
    ]


def test_unresolved_metric_attaches_to_first_dataset():
    from ossie import OssieMetric

    document = OssieSemanticModel(
        name="m",
        datasets=[OssieDataset(name="a", source="db.s.a"), OssieDataset(name="b", source="db.s.b")],
        metrics=[OssieMetric(name="row_count", expression=_snowflake("COUNT(*)"))],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    export = result.output
    assert [measure["name"] for measure in _table(export, "a")["measures"]] == ["row_count"]
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.METRIC_TABLE_UNRESOLVED)] == [
        "row_count"
    ]


def test_sql_only_field_is_exported_without_missing_issue():
    """A field expressed only in the top-level sql is exported, with no spurious
    MISSING_DIALECT_EXPRESSION issue (#442)."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="analytics.sales.orders",
                fields=[OssieField(name="region", expression=OssieExpression(sql="o_region"))],
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    formulas = {formula["name"]: formula["expression"] for formula in _table(result.output, "orders").get("formulas", [])}
    assert formulas == {"region": "o_region"}
    assert _issues_of(result, ConverterIssueType.MISSING_DIALECT_EXPRESSION) == []


def test_sql_only_metric_is_exported_without_missing_issue():
    """A metric expressed only in the top-level sql is exported as a measure, with no
    spurious MISSING_DIALECT_EXPRESSION issue (#442)."""
    from ossie import OssieMetric

    document = OssieSemanticModel(
        name="m",
        datasets=[OssieDataset(name="orders", source="analytics.sales.orders")],
        metrics=[
            OssieMetric(name="total_amount", expression=OssieExpression(sql="SUM(orders.amount)"))
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    measures = {measure["name"]: measure["expression"] for measure in _table(result.output, "orders").get("measures", [])}
    assert measures == {"total_amount": "SUM(orders.amount)"}
    assert _issues_of(result, ConverterIssueType.MISSING_DIALECT_EXPRESSION) == []


def test_sql_is_preferred_over_an_ossie_sql_2026_entry():
    """The top-level sql is authoritative over an OSSIE_SQL_2026 entry (apache/ossie#617)."""
    from ossie import OssieMetric

    document = OssieSemanticModel(
        name="m",
        datasets=[OssieDataset(name="orders", source="analytics.sales.orders", fields=[])],
        metrics=[
            OssieMetric(
                name="total_amount",
                expression=OssieExpression(
                    sql="SUM(orders.amount)",
                    nonportable_dialects=[OssieDialectExpression(dialect="OSSIE_SQL_2026", expression="COUNT(*)")],
                ),
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    measures = _table(result.output, "orders").get("measures", [])
    assert "SUM(orders.amount)" in json.dumps(measures)
    assert "COUNT(*)" not in json.dumps(measures)


def test_ossie_sql_2026_entries_are_opaque():
    """An OSSIE_SQL_2026 entry is opaque (apache/ossie#868), so it is no portable fallback."""
    from ossie import OssieMetric

    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="analytics.sales.orders",
                fields=[OssieField(name="region", expression=_expr(("OSSIE_SQL_2026", "orders.region")))],
            )
        ],
        metrics=[OssieMetric(name="total_amount", expression=_expr(("OSSIE_SQL_2026", "SUM(orders.amount)")))],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    assert sorted(issue.element_name for issue in _issues_of(result, ConverterIssueType.MISSING_DIALECT_EXPRESSION)) == [
        "orders.region",
        "total_amount",
    ]
    assert _issues_of(result, ConverterIssueType.METRIC_TABLE_UNRESOLVED) == []


def test_ansi_sql_preferred_over_the_top_level_sql():
    """ANSI_SQL wins over the top-level sql when both are present."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="analytics.sales.orders",
                fields=[
                    OssieField(
                        name="region",
                        expression=OssieExpression(
                            sql="portable_region",
                            nonportable_dialects=[
                                OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression="ansi_region")
                            ],
                        ),
                    )
                ],
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    formulas = {formula["name"]: formula["expression"] for formula in _table(result.output, "orders").get("formulas", [])}
    assert formulas == {"region": "ansi_region"}


def test_native_dialect_preferred_over_the_top_level_sql():
    """A native dialect (SNOWFLAKE) wins over the top-level sql when both are present."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="analytics.sales.orders",
                fields=[
                    OssieField(
                        name="region",
                        expression=OssieExpression(
                            sql="portable_region",
                            nonportable_dialects=[
                                OssieDialectExpression(dialect=OssieDialect.SNOWFLAKE, expression="snow_region")
                            ],
                        ),
                    )
                ],
            )
        ],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    formulas = {formula["name"]: formula["expression"] for formula in _table(result.output, "orders").get("formulas", [])}
    assert formulas == {"region": "snow_region"}


def test_unusable_dialect_still_reports_missing_expression():
    """A metric whose only dialect matches neither the dataset dialect nor ANSI_SQL, and
    that has no top-level sql, still reports MISSING_DIALECT_EXPRESSION and falls back to the first
    listed expression. Guards the fallback chain against silently accepting any dialect (#442)."""
    from ossie import OssieMetric

    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="analytics.sales.orders",
                fields=[OssieField(name="id", expression=_snowflake("id"))],
            )
        ],
        metrics=[OssieMetric(name="row_count", expression=_expr((OssieDialect.BIGQUERY, "COUNT(orders.id)")))],
    )
    result = OssieToWisdomConverter().convert(document, exported_at="2026-07-10T00:00:00+00:00")
    measures = {measure["name"]: measure["expression"] for measure in _table(result.output, "orders").get("measures", [])}
    assert measures == {"row_count": "COUNT(orders.id)"}
    assert [issue.element_name for issue in _issues_of(result, ConverterIssueType.MISSING_DIALECT_EXPRESSION)] == [
        "row_count"
    ]


@pytest.mark.parametrize("parts", [["shop", "public", "orders"], ["public.orders"]])
def test_export_rejects_structured_source(ossie_document, parts):
    raw = ossie_document.model_dump(mode="json", by_alias=True, exclude_none=True)
    raw["datasets"][-1]["source"] = {"kind": "table", "identifier": parts}
    document = OssieSemanticModel.model_validate(raw)
    with pytest.raises(ValueError) as error:
        OssieToWisdomConverter().convert(document)
    assert str(error.value) == f"Dataset {document.datasets[-1].name!r} requires a source string for Wisdom export"


def test_cli_reports_structured_source_before_writing(ossie_document, tmp_path, monkeypatch, capsys):
    from ossie_wisdom.cli import main

    raw = ossie_document.model_dump(mode="json", by_alias=True, exclude_none=True)
    dataset = raw["datasets"][-1]
    dataset["source"] = {"kind": "table", "identifier": ["public", "orders"]}
    src = tmp_path / "model.yaml"
    src.write_text(json.dumps(raw), encoding="utf-8")
    out = tmp_path / "domain.json"
    out.write_text("original", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["ossie-wisdom", "ossie-to-wisdom", "-i", str(src), "-o", str(out)])

    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    assert f"Dataset {dataset['name']!r} requires a source string for Wisdom export" in capsys.readouterr().err
    assert out.read_text(encoding="utf-8") == "original"
