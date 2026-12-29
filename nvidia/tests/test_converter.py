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

"""Tests for Apache Ossie ↔ native NVIDIA Auto Ontology conversion."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import warnings
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

from ossie_nvidia_auto_ontology.converter import (
    AutoOntologyConversionError,
    convert_auto_ontology_to_ossie,
    convert_ossie_to_auto_ontology,
    main,
)
from ossie_nvidia_auto_ontology.native_converter import (
    _SQL_TYPE_BY_OSSIE_DATATYPE,
    _index_native_document,
    _ossie_datatype,
    _parse_source,
    _reconcile_native_relationships,
    _separate_aggregates,
    _simple_source_column,
)

OSSIE_VERSION = "0.3.0.dev0"
FIXTURES = Path(__file__).parent / "fixtures"
VALIDATOR = Path(__file__).resolve().parents[2] / "ossie" / "validation" / "validate.py"
SCHEMA = Path(__file__).resolve().parents[2] / "ossie" / "core-spec" / "ossie-schema.json"


def _ossie_yaml() -> str:
    return (FIXTURES / "sales.ossie.yaml").read_text(encoding="utf-8")


def _auto_ontology_yaml() -> str:
    return (FIXTURES / "sales.auto_ontology.yaml").read_text(encoding="utf-8")


def _native_extension(item: dict[str, Any]) -> dict[str, Any]:
    extension = next(
        value
        for value in item.get("nonportable_extensions") or []
        if value["vendor_name"] == "NVIDIA_AUTO_ONTOLOGY"
    )
    return extension["data"]


def _manual_sql(native: dict[str, Any], name: str) -> str:
    attribute = next(
        item
        for item in native["semantic_layer"]["sql_attributes"]["manual"]
        if item["name"] == name
    )
    return str(attribute["sql"])


def _ids(value: Any) -> set[str]:
    result: set[str] = set()
    if isinstance(value, dict):
        if isinstance(value.get("id"), str):
            result.add(value["id"])
        for child in value.values():
            result.update(_ids(child))
    elif isinstance(value, list):
        for child in value:
            result.update(_ids(child))
    return result


def test_checked_in_fixture_is_exact_native_contract() -> None:
    expected = yaml.safe_load(_auto_ontology_yaml())
    actual = yaml.safe_load(convert_ossie_to_auto_ontology(_ossie_yaml()))

    assert actual == expected
    assert set(actual) == {"data_layer", "semantic_layer", "zones"}
    assert "version" not in actual
    assert "model" not in actual
    assert "terms" not in actual
    assert set(actual["semantic_layer"]["sql_attributes"]) == {
        "manual",
        "table",
        "sql",
        "bridge_table",
    }
    assert "columns_attributes" in actual["semantic_layer"]["terms"][0]


def test_ossie_ids_are_deterministic_and_references_resolve() -> None:
    first = yaml.safe_load(convert_ossie_to_auto_ontology(_ossie_yaml()))
    second = yaml.safe_load(convert_ossie_to_auto_ontology(_ossie_yaml()))

    assert _ids(first) == _ids(second)
    assert first == second
    catalog_column_ids = {
        column["id"]
        for database in first["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        for column in table["columns"]
    }
    for attribute in first["semantic_layer"]["sql_attributes"]["manual"]:
        assert set(attribute["sql_column_is"]) <= catalog_column_ids
    for analysis in first["semantic_layer"]["custom_analyses"]:
        assert analysis["sql_column_is"]
        assert set(analysis["sql_column_is"]) <= catalog_column_ids


def test_generated_ossie_passes_official_validation(tmp_path: Path) -> None:
    output_path = tmp_path / "converted.ossie.yaml"
    output_path.write_text(
        convert_auto_ontology_to_ossie(_auto_ontology_yaml()), encoding="utf-8"
    )

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), str(output_path)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Validation PASSED" in result.stdout


def test_round_trip_preserves_ossie_semantics_and_global_metrics() -> None:
    result = yaml.safe_load(
        convert_auto_ontology_to_ossie(convert_ossie_to_auto_ontology(_ossie_yaml()))
    )
    model = result
    datasets = {dataset["name"]: dataset for dataset in model["datasets"]}
    order_fields = {field["name"]: field for field in datasets["orders"]["fields"]}

    assert model["name"] == "analytics"
    assert datasets["orders"]["primary_key"] == ["order_id"]
    assert (
        order_fields["net_total"]["expression"]["nonportable_dialects"][0]["expression"]
        == "subtotal - discount"
    )
    assert [metric["name"] for metric in model["metrics"]] == ["revenue_per_customer"]
    assert _native_extension(model)["native_document"]["zones"] == []
    assert model["relationships"][0] == {
        "name": "orders_customer_id_to_customers",
        "from": "orders",
        "to": "customers",
        "from_columns": ["customer_id"],
        "to_columns": ["customer_id"],
    }


def test_edited_ossie_expressions_replace_preserved_native_sql() -> None:
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(_auto_ontology_yaml()))
    model = ossie
    orders = next(
        dataset for dataset in model["datasets"] if dataset["name"] == "orders"
    )
    net_total = next(
        field for field in orders["fields"] if field["name"] == "net_total"
    )
    net_total["expression"]["nonportable_dialects"][0]["expression"] = "subtotal + discount"
    model["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"] = (
        "SUM(orders.discount)"
    )

    regenerated = yaml.safe_load(
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    )
    sql_attribute = regenerated["semantic_layer"]["sql_attributes"]["manual"][0]
    analysis = regenerated["semantic_layer"]["custom_analyses"][0]

    assert "subtotal + discount" in sql_attribute["sql"]
    assert "subtotal - discount" not in sql_attribute["sql"]
    assert "SUM(orders.discount)" in analysis["sql"]
    assert "COUNT(DISTINCT customers.customer_id)" not in analysis["sql"]


def test_native_round_trip_preserves_ids_catalog_sql_source_and_zones() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    database = native["data_layer"]["databases"][0]
    database["dialect"] = "snowflake"
    first_column = database["schemas"][0]["tables"][0]["columns"][0]
    first_column["type"] = "NUMBER"
    first_column["sample_values"] = ["1", "2"]
    database["schemas"][0]["tables"].append(
        {
            "id": "native-audit-table",
            "name": "audit_log",
            "description": "Catalog-only table",
            "pk": [],
            "type": "table",
            "columns": [
                {
                    "id": "native-audit-column",
                    "name": "message",
                    "description": "",
                    "type": "TEXT",
                    "sample_values": [],
                    "is_nullable": True,
                    "is_unique": False,
                }
            ],
        }
    )
    native["zones"] = [{"id": "zone-1", "name": "finance"}]
    manual = native["semantic_layer"]["sql_attributes"]["manual"]
    native["semantic_layer"]["sql_attributes"]["table"] = manual
    native["semantic_layer"]["sql_attributes"]["manual"] = []

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    assert _native_extension(ossie)["native_document"] == native

    restored = yaml.safe_load(
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    )
    restored_database = restored["data_layer"]["databases"][0]
    restored_first_column = restored_database["schemas"][0]["tables"][0]["columns"][0]

    assert _ids(restored) == _ids(native)
    assert restored_database["dialect"] == "snowflake"
    assert restored_first_column["type"] == "NUMBER"
    assert restored_first_column["sample_values"] == ["1", "2"]
    assert any(
        table["id"] == "native-audit-table"
        for table in restored_database["schemas"][0]["tables"]
    )
    assert restored["semantic_layer"]["sql_attributes"]["manual"] == []
    assert (
        restored["semantic_layer"]["sql_attributes"]["table"][0]["id"]
        == manual[0]["id"]
    )
    assert restored["zones"] == [{"id": "zone-1", "name": "finance"}]


def test_relationship_edits_replace_preserved_native_records() -> None:
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(_auto_ontology_yaml()))
    relationship = ossie["relationships"][0]
    relationship["from_columns"] = ["order_id"]

    regenerated = yaml.safe_load(
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    )

    assert regenerated["data_layer"]["joins"][0]["join_columns"] == [
        {"source": "order_id", "target": "customer_id"}
    ]
    orders_table = next(
        table
        for table in regenerated["data_layer"]["databases"][0]["schemas"][0]["tables"]
        if table["name"] == "orders"
    )
    order_id = next(
        column["id"]
        for column in orders_table["columns"]
        if column["name"] == "order_id"
    )
    assert regenerated["data_layer"]["foreign_keys"][0]["source_column_id"] == order_id


@pytest.mark.parametrize(
    ("suffix", "use_ids"),
    [
        ("", False),
        ("\n", False),
        (";", False),
        ("\nWHERE orders.subtotal >= 200", False),
        ("\nWHERE orders.subtotal >= 200;\n", False),
        (" WHERE EXISTS (SELECT 1 UNION ALL SELECT 2)", False),
        (" WHERE orders.subtotal IN (SELECT MAX(x) FROM t GROUP BY k)", False),
        ("", True),
    ],
)
@pytest.mark.filterwarnings("error::UserWarning")
def test_edited_relationship_updates_the_generated_metric_join(
    suffix: str, use_ids: bool
) -> None:
    model = yaml.safe_load(_ossie_yaml())
    _add_field(model, "orders", "bill_to_id")
    _add_field(model, "orders", "subtotal")
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    if use_ids:
        fk = native["data_layer"]["foreign_keys"][0]
        native["data_layer"]["joins"][0]["join_columns"] = [
            {"source": fk["source_column_id"], "target": fk["target_column_id"]}
        ]
    analysis = native["semantic_layer"]["custom_analyses"][0]
    analysis["sql"] += suffix
    exported = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    unchanged = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(exported)))
    assert unchanged["semantic_layer"]["custom_analyses"][0]["sql"] == analysis["sql"]

    for doc in (model, exported):
        doc["relationships"][0]["from_columns"] = ["bill_to_id"]
    fresh = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    edited = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(exported)))

    expected = fresh["semantic_layer"]["custom_analyses"][0]["sql"]
    assert '"orders"."bill_to_id" = "customers"."customer_id"' in expected
    actual = edited["semantic_layer"]["custom_analyses"][0]
    assert actual["sql"] == expected + suffix
    assert actual["id"] == analysis["id"]


@pytest.mark.parametrize(
    ("prefix", "suffix"),
    [
        ("", " AND orders.subtotal > 0"),
        ("/* custom */ ", ""),
        ("", " GROUP BY orders.customer_id"),
        ("", " UNION ALL SELECT 123"),
        ("", " WHERE TRUE UNION ALL SELECT 123"),
        ("", " WHERE 1=1 GROUP BY customers.customer_id"),
        ("", " WHERE orders.subtotal >= 200 HAVING COUNT(DISTINCT customers.customer_id) > 1"),
        ("", " ORDER BY 1"),
        ("", " LIMIT 1"),
        ("", " JOIN regions r ON r.id = customers.region_id"),
        ("", " WHERE TRUE ORDER BY 1 LIMIT 1"),
        ("", " WHERE TRUE; SELECT 123"),
    ],
)
def test_edit_preserves_custom_native_sql(prefix: str, suffix: str) -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    analysis = native["semantic_layer"]["custom_analyses"][0]
    analysis["sql"] = prefix + analysis["sql"] + suffix
    exported = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    _add_field(exported, "orders", "bill_to_id")
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        unchanged = yaml.safe_load(
            convert_ossie_to_auto_ontology(yaml.safe_dump(exported))
        )
    assert unchanged["semantic_layer"]["custom_analyses"][0]["sql"] == analysis["sql"]

    exported["relationships"][0]["from_columns"] = ["bill_to_id"]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", UserWarning)
        edited = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(exported)))

    assert edited["semantic_layer"]["custom_analyses"][0]["sql"] == analysis["sql"]
    if prefix:  # Cannot identify the old generated join in arbitrary SQL.
        assert not caught
    else:
        assert len(caught) == 1
        assert caught[0].category is UserWarning
        message = str(caught[0].message)
        assert "revenue_per_customer" in message
        assert "previous join key" in message
        assert "SELECT" not in message


def test_relationship_deletion_removes_preserved_native_records() -> None:
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(_auto_ontology_yaml()))
    ossie.pop("relationships")

    regenerated = yaml.safe_load(
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    )

    assert regenerated["data_layer"]["joins"] == []
    assert regenerated["data_layer"]["foreign_keys"] == []
    assert regenerated["semantic_layer"]["semantic_fks"] == []


def test_a_semantic_only_relationship_does_not_become_a_physical_constraint() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["data_layer"]["joins"] = []
    native["data_layer"]["foreign_keys"] = []

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    assert yaml.safe_load(ossie)["relationships"]
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))

    assert restored["data_layer"]["joins"] == []
    assert restored["data_layer"]["foreign_keys"] == []
    assert (
        restored["semantic_layer"]["semantic_fks"]
        == native["semantic_layer"]["semantic_fks"]
    )


def test_a_physical_only_relationship_gains_no_join_or_semantic_fk() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["data_layer"]["joins"] = []
    native["semantic_layer"]["semantic_fks"] = []

    restored = yaml.safe_load(
        convert_ossie_to_auto_ontology(
            convert_auto_ontology_to_ossie(yaml.safe_dump(native))
        )
    )

    assert restored["data_layer"]["joins"] == []
    assert restored["semantic_layer"]["semantic_fks"] == []
    assert (
        restored["data_layer"]["foreign_keys"] == native["data_layer"]["foreign_keys"]
    )


def test_relationship_records_survive_a_native_cycle_unchanged() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["semantic_layer"]["semantic_fks"][0].update(
        use_in_join_paths=False,
        method="value_confirmed",
        containment=0.99,
        vector_distance=0.04,
        join_verified=False,
        rationale="Pending review",
    )

    model = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(model))

    assert restored["data_layer"]["joins"] == native["data_layer"]["joins"]
    assert (
        restored["data_layer"]["foreign_keys"] == native["data_layer"]["foreign_keys"]
    )
    assert (
        restored["semantic_layer"]["semantic_fks"]
        == native["semantic_layer"]["semantic_fks"]
    )


def test_only_column_pairs_added_in_ossie_are_generated() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["data_layer"]["joins"] = []
    native["data_layer"]["foreign_keys"] = []
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    relationship = ossie["relationships"][0]
    relationship["from_columns"].append("order_id")
    relationship["to_columns"].append("customer_id")

    restored = yaml.safe_load(
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    )

    assert [join["join_columns"] for join in restored["data_layer"]["joins"]] == [
        [{"source": "order_id", "target": "customer_id"}]
    ]
    assert len(restored["data_layer"]["foreign_keys"]) == 1
    assert (
        restored["semantic_layer"]["semantic_fks"][0]
        == native["semantic_layer"]["semantic_fks"][0]
    )
    assert len(restored["semantic_layer"]["semantic_fks"]) == 2


def _physical_fk_native(
    extra_orders_columns: list[str],
    extra_customers_columns: list[str],
    foreign_keys: list[tuple[str, str]],
    customers_pk: list[str] | None = None,
) -> dict[str, Any]:
    """The sample model linked only by physical foreign keys, orders -> customers."""
    native = yaml.safe_load(_auto_ontology_yaml())
    native["data_layer"]["joins"] = []
    native["semantic_layer"]["semantic_fks"] = []
    tables = {
        table["name"]: table
        for table in native["data_layer"]["databases"][0]["schemas"][0]["tables"]
    }
    for table_name, names in (
        ("orders", extra_orders_columns),
        ("customers", extra_customers_columns),
    ):
        for name in names:
            tables[table_name]["columns"].append(
                {
                    "id": f"{table_name}-{name}",
                    "name": name,
                    "description": "",
                    "type": "",
                    "sample_values": [],
                    "is_nullable": True,
                    "is_unique": False,
                }
            )
    if customers_pk is not None:
        tables["customers"]["pk"] = customers_pk
    column_ids = {
        (table_name, column["name"]): column["id"]
        for table_name, table in tables.items()
        for column in table["columns"]
    }
    native["data_layer"]["foreign_keys"] = [
        {
            "source_column_id": column_ids[("orders", source)],
            "target_column_id": column_ids[("customers", target)],
        }
        for source, target in foreign_keys
    ]
    return native


def _relationship_columns(ossie: dict[str, Any]) -> dict[str, list[tuple[str, str]]]:
    return {
        relationship["name"]: list(
            zip(relationship["from_columns"], relationship["to_columns"], strict=True)
        )
        for relationship in ossie["relationships"]
    }


def test_independent_foreign_keys_into_one_column_are_separate_relationships() -> None:
    native = _physical_fk_native(
        ["referrer_id"],
        [],
        [("customer_id", "customer_id"), ("referrer_id", "customer_id")],
    )

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))

    assert _relationship_columns(yaml.safe_load(ossie)) == {
        "orders_customer_id_to_customers": [("customer_id", "customer_id")],
        "orders_referrer_id_to_customers": [("referrer_id", "customer_id")],
    }
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    assert restored["data_layer"]["joins"] == []
    assert (
        restored["data_layer"]["foreign_keys"] == native["data_layer"]["foreign_keys"]
    )


def test_foreign_keys_covering_a_composite_primary_key_stay_one_relationship() -> None:
    native = _physical_fk_native(
        ["region"],
        ["region"],
        [("region", "region"), ("customer_id", "customer_id")],
        customers_pk=["customer_id", "region"],
    )

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    assert _relationship_columns(ossie) == {
        "orders_customer_id_region_to_customers": [
            ("customer_id", "customer_id"),
            ("region", "region"),
        ],
    }


_QUOTED_COLUMNS = {
    "select", "from", "null", "true", "false", "current_date", "GrossWeight", "order", "current_user"
}


@pytest.mark.parametrize(
    ("source_columns", "target_columns"),
    [
        (["Account Ref", "tenant.code"], ["Account Key", 'Tenant "Code"']),
        (["select", "source_scope"], ["from", "target_scope"]),
        (["null", "false"], ["true", "target_scope"]),
        (["current_date", "GrossWeight"], ["order", "current_user"]),
    ],
    ids=["spaces-dots-and-quotes", "reserved-identifiers", "literal-names", "value-and-case"],
)
def test_relationship_fields_reference_quoted_physical_columns(
    source_columns: list[str], target_columns: list[str]
) -> None:
    native = _physical_fk_native(
        source_columns,
        target_columns,
        list(zip(source_columns, target_columns, strict=True)),
        customers_pk=target_columns,
    )
    exported = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    model = yaml.safe_load(exported)
    [relationship] = model["relationships"]
    datasets = {d["name"]: d for d in model["datasets"]}
    for side, raw_columns in (("from", source_columns), ("to", target_columns)):
        ds = datasets[relationship[side]]
        fields = {f["name"]: f for f in ds["fields"]}
        for field, raw in zip(relationship[f"{side}_columns"], raw_columns, strict=True):
            assert field in fields
            expression = fields[field]["expression"]["nonportable_dialects"][0]["expression"]
            assert _simple_source_column(expression, ds["name"], "") == raw
            if not raw.replace("_", "").isalnum() or raw in _QUOTED_COLUMNS:
                assert expression == '"' + raw.replace('"', '""') + '"'
    assert datasets[relationship["to"]]["primary_key"] == relationship["to_columns"]
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(exported))
    assert restored["data_layer"]["foreign_keys"] == native["data_layer"]["foreign_keys"]


@pytest.mark.parametrize(
    ("column", "reference"),
    [("AccountRef", 'orders."AccountRef"'), ("select", 'orders."select"')],
    ids=["mixed-case", "reserved"],
)
def test_a_metric_keeps_the_quotes_of_a_quoted_source_column(
    column: str, reference: str
) -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    orders = next(d for d in ossie["datasets"] if d["name"] == "orders")
    orders["fields"].append(
        {
            "name": "account",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "ANSI_SQL", "expression": f'"{column}"'}
                ]
            },
        }
    )
    ossie["metrics"] = [
        {
            "name": "accounts",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "ANSI_SQL", "expression": "COUNT(DISTINCT orders.account)"}
                ]
            },
        }
    ]

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    [analysis] = native["semantic_layer"]["custom_analyses"]
    assert f"COUNT(DISTINCT {reference})" in analysis["sql"]


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        ("current_date", '"current_date"'),
        ("CURRENT_USER", '"CURRENT_USER"'),
        ("current_timestamp", '"current_timestamp"'),
        ("current_catalog", '"current_catalog"'),
        ("user", '"user"'),
        ("current_schema", '"current_schema"'),
        ("order", '"order"'),
        ("group", '"group"'),
        ("GrossWeight", '"GrossWeight"'),
        ("order_count", "order_count"),
        ("current_date_id", "current_date_id"),
    ],
)
def test_physical_column_expressions_read_the_named_column(column: str, expected: str) -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    database = native["data_layer"]["databases"][0]
    orders = next(t for t in database["schemas"][0]["tables"] if t["name"] == "orders")
    physical = next(c for c in orders["columns"] if c["name"] == "order_date")
    physical["name"] = column

    model = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    dataset = next(d for d in model["datasets"] if d["name"] == "orders")
    field = next(f for f in dataset["fields"] if f["name"] == "order_date")
    assert field["expression"]["nonportable_dialects"][0]["expression"] == expected


def test_a_relationship_named_by_a_sql_attribute_field_keeps_its_column() -> None:
    """Earlier exports named a key column by a single-column SQL attribute."""
    sql = (
        'SELECT customer_id AS "Customer Ref" FROM "analytics"."public"."orders" '
        'AS "orders" WHERE subtotal > 100'
    )
    ossie = yaml.safe_load(_ossie_yaml())
    orders = next(d for d in ossie["datasets"] if d["name"] == "orders")
    orders["fields"].append(
        {
            "name": "customer_ref",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "ANSI_SQL", "expression": "customer_id"}
                ]
            },
            "nonportable_extensions": [
                {
                    "vendor_name": "NVIDIA_AUTO_ONTOLOGY",
                    "data": {
                        "entity": "sql_attribute",
                        "sql": sql,
                        "ossie_expression": "customer_id",
                    },
                }
            ],
        }
    )
    [relationship] = ossie["relationships"]
    relationship["from_columns"] = ["customer_ref"]

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    columns = {
        column["id"]: (table["name"], column["name"])
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        for column in table["columns"]
    }
    assert ("orders", "customer_ref") not in columns.values()
    assert [
        (columns[fk["source_column_id"]], columns[fk["target_column_id"]])
        for fk in native["data_layer"]["foreign_keys"]
    ] == [(("orders", "customer_id"), ("customers", "customer_id"))]
    assert [
        attribute["sql"]
        for group in native["semantic_layer"]["sql_attributes"].values()
        for attribute in group
        if attribute["name"] == "customer_ref"
    ] == [sql]


def test_a_metric_exported_over_a_sql_attribute_keeps_its_stored_query() -> None:
    """Earlier exports named a metric's column by a single-column SQL attribute."""
    analysis_sql = (
        'SELECT SUM(orders.subtotal) AS "recent_subtotal" '
        'FROM "analytics"."public"."orders" AS "orders" '
        "WHERE orders.order_date > '2020-01-01'"
    )
    native = yaml.safe_load(_auto_ontology_yaml())
    orders = next(
        term for term in native["semantic_layer"]["terms"] if term["name"] == "orders"
    )
    native["semantic_layer"]["sql_attributes"]["manual"].append(
        {
            "id": "big-subtotal",
            "name": "big_subtotal",
            "description": "",
            "sql": 'SELECT subtotal AS "big_subtotal" '
            'FROM "analytics"."public"."orders" AS "orders" WHERE subtotal > 100',
            "sql_column_is": [],
            "term_id": orders["id"],
        }
    )
    native["semantic_layer"]["custom_analyses"].append(
        {
            "id": "recent-subtotal",
            "name": "recent_subtotal",
            "description": "",
            "sql": analysis_sql,
            "sql_column_is": [],
        }
    )
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    metric = next(m for m in ossie["metrics"] if m["name"] == "recent_subtotal")
    # The form an earlier export wrote.
    metric["expression"]["nonportable_dialects"][0]["expression"] = (
        "SUM(orders.big_subtotal)"
    )
    _native_extension(metric)["ossie_expression"] = "SUM(orders.big_subtotal)"

    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    [analysis] = [
        analysis
        for analysis in restored["semantic_layer"]["custom_analyses"]
        if analysis["name"] == "recent_subtotal"
    ]
    assert analysis["sql"] == analysis_sql


@pytest.mark.parametrize(
    ("dialect", "is_column"),
    [
        ("ANSI_SQL", True),
        ("SNOWFLAKE", True),
        ("BIGQUERY", False),
        ("DATABRICKS", False),
    ],
)
@pytest.mark.parametrize("with_opaque_entry", [False, True])
def test_a_double_quoted_field_is_a_column_only_where_quotes_name_one(
    dialect: str, is_column: bool, with_opaque_entry: bool
) -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    orders = next(d for d in ossie["datasets"] if d["name"] == "orders")
    orders["fields"].append(
        {
            "name": "channel",
            "expression": {
                "nonportable_dialects": [{"dialect": dialect, "expression": '"web"'}]
            },
        }
    )

    if with_opaque_entry:
        orders["fields"][-1]["expression"]["nonportable_dialects"].append(
            {"dialect": "OSSIE_SQL_2026", "expression": '"web"'}
        )

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    term = next(t for t in native["semantic_layer"]["terms"] if t["name"] == "orders")
    column_attributes = [a["name"] for a in term["columns_attributes"]]
    sql_attributes = [
        attribute["sql"]
        for group in native["semantic_layer"]["sql_attributes"].values()
        for attribute in group
        if attribute["name"] == "channel"
    ]
    if is_column:
        assert "channel" in column_attributes
        assert sql_attributes == []
    else:
        # In these dialects "web" is a string, so the field is no column.
        assert "channel" not in column_attributes
        [sql] = sql_attributes
        assert sql.startswith('SELECT "web" AS "channel"')


def test_a_composite_key_and_an_independent_link_are_kept_apart() -> None:
    native = _physical_fk_native(
        ["region", "referrer_code"],
        ["region", "referral_code"],
        [
            ("customer_id", "customer_id"),
            ("region", "region"),
            ("referrer_code", "referral_code"),
        ],
        customers_pk=["customer_id", "region"],
    )

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    assert _relationship_columns(ossie) == {
        "orders_customer_id_region_to_customers": [
            ("customer_id", "customer_id"),
            ("region", "region"),
        ],
        "orders_referrer_code_to_customers": [("referrer_code", "referral_code")],
    }


@pytest.mark.parametrize(
    "customers_pk",
    [
        pytest.param([], id="no-primary-key-recorded"),
        pytest.param(["customer_number"], id="references-a-non-primary-key"),
        pytest.param(["customer_id"], id="only-one-column-in-the-primary-key"),
    ],
)
def test_foreign_keys_with_distinct_targets_stay_one_relationship(
    customers_pk: list[str],
) -> None:
    """Nothing shows these pairs are independent, so they stay one key."""
    native = _physical_fk_native(
        ["region"],
        ["region", "customer_number"],
        [("region", "region"), ("customer_id", "customer_id")],
        customers_pk=customers_pk,
    )

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))

    assert _relationship_columns(yaml.safe_load(ossie)) == {
        "orders_customer_id_region_to_customers": [
            ("customer_id", "customer_id"),
            ("region", "region"),
        ],
    }
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    assert restored["data_layer"]["joins"] == []
    assert (
        restored["data_layer"]["foreign_keys"] == native["data_layer"]["foreign_keys"]
    )


def test_adding_a_link_does_not_rename_existing_relationships() -> None:
    single = _physical_fk_native([], [], [("customer_id", "customer_id")])
    with_second_link = _physical_fk_native(
        ["referrer_id"],
        [],
        [("customer_id", "customer_id"), ("referrer_id", "customer_id")],
    )

    before = _relationship_columns(
        yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(single)))
    )
    after = _relationship_columns(
        yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(with_second_link)))
    )

    assert before == {
        "orders_customer_id_to_customers": [("customer_id", "customer_id")]
    }
    assert after["orders_customer_id_to_customers"] == [("customer_id", "customer_id")]
    assert len(after) == 2


def test_links_that_cover_a_composite_key_ambiguously_are_all_kept_apart() -> None:
    """Two links reach ``region``, so which one completes the key is unknown."""
    native = _physical_fk_native(
        ["region", "billing_region"],
        ["region"],
        [
            ("customer_id", "customer_id"),
            ("region", "region"),
            ("billing_region", "region"),
        ],
        customers_pk=["customer_id", "region"],
    )

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    assert all(len(columns) == 1 for columns in _relationship_columns(ossie).values())
    assert len(ossie["relationships"]) == 3


def _table_ids(native: dict[str, Any]) -> dict[str, str]:
    return {
        table["name"]: table["id"]
        for table in native["data_layer"]["databases"][0]["schemas"][0]["tables"]
    }


def _add_attribute(native: dict[str, Any], term_name: str, column_id: str) -> str:
    term = next(
        term for term in native["semantic_layer"]["terms"] if term["name"] == term_name
    )
    attribute_id = f"{term_name}-{column_id}-attribute"
    term["columns_attributes"].append(
        {
            "id": attribute_id,
            "name": f"{term_name} {column_id}",
            "description": "",
            "column_id": column_id,
        }
    )
    return attribute_id


def test_a_join_that_overlaps_an_earlier_one_keeps_all_its_columns() -> None:
    native = _physical_fk_native(["region"], ["region"], [])
    tables = _table_ids(native)
    native["data_layer"]["joins"] = [
        {
            "source_table_id": tables["orders"],
            "target_table_id": tables["customers"],
            "join_columns": [{"source": "customer_id", "target": "customer_id"}],
        },
        {
            "source_table_id": tables["orders"],
            "target_table_id": tables["customers"],
            "join_columns": [
                {"source": "customer_id", "target": "customer_id"},
                {"source": "region", "target": "region"},
            ],
        },
    ]

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    assert _relationship_columns(ossie) == {
        "orders_customer_id_to_customers": [("customer_id", "customer_id")],
        "orders_customer_id_region_to_customers": [
            ("customer_id", "customer_id"),
            ("region", "region"),
        ],
    }


def test_split_links_pick_their_dataset_from_all_links_of_the_table_pair() -> None:
    """Only one of the two terms on ``orders`` has both linking columns."""
    native = _physical_fk_native(
        ["referrer_id"],
        [],
        [("customer_id", "customer_id"), ("referrer_id", "customer_id")],
    )
    tables = _table_ids(native)
    orders_columns = {
        column["name"]: column["id"]
        for table in native["data_layer"]["databases"][0]["schemas"][0]["tables"]
        if table["name"] == "orders"
        for column in table["columns"]
    }
    _add_attribute(native, "orders", orders_columns["referrer_id"])
    native["semantic_layer"]["terms"].append(
        {
            "id": "order-summary-term",
            "name": "order_summary",
            "description": "",
            "represents": [tables["orders"]],
            "columns_attributes": [
                {
                    "id": "order-summary-customer",
                    "name": "customer_id",
                    "description": "",
                    "column_id": orders_columns["customer_id"],
                }
            ],
        }
    )

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    # The added attribute exposes referrer_id, so the relationship names its field.
    assert _relationship_columns(ossie) == {
        "orders_customer_id_to_customers": [("customer_id", "customer_id")],
        "orders_referrer_id_to_customers": [
            ("orders_orders_referrer_id", "customer_id")
        ],
    }


def test_links_a_join_leaves_pick_their_dataset_from_all_links_of_the_pair() -> None:
    """The join covers customer_id; referrer_id alone fits both terms."""
    native = _physical_fk_native(
        ["referrer_id"],
        [],
        [("customer_id", "customer_id"), ("referrer_id", "customer_id")],
    )
    tables = _table_ids(native)
    orders_columns = {
        column["name"]: column["id"]
        for table in native["data_layer"]["databases"][0]["schemas"][0]["tables"]
        if table["name"] == "orders"
        for column in table["columns"]
    }
    _add_attribute(native, "orders", orders_columns["referrer_id"])
    native["semantic_layer"]["terms"].append(
        {
            "id": "order-summary-term",
            "name": "order_summary",
            "description": "",
            "represents": [tables["orders"]],
            "columns_attributes": [
                {
                    "id": "order-summary-referrer",
                    "name": "referrer_id",
                    "description": "",
                    "column_id": orders_columns["referrer_id"],
                }
            ],
        }
    )
    native["data_layer"]["joins"] = [
        {
            "source_table_id": tables["orders"],
            "target_table_id": tables["customers"],
            "join_columns": [{"source": "customer_id", "target": "customer_id"}],
        }
    ]

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    # Only orders has both linking columns, so both relationships leave it.
    assert [(item["from"], item["to"]) for item in ossie["relationships"]] == [
        ("orders", "customers"),
        ("orders", "customers"),
    ]


def test_a_composite_key_known_only_from_semantic_fks_stays_one_relationship() -> None:
    native = _physical_fk_native(["region"], ["region"], [])
    native["data_layer"]["foreign_keys"] = []
    columns = {
        (table["name"], column["name"]): column["id"]
        for table in native["data_layer"]["databases"][0]["schemas"][0]["tables"]
        for column in table["columns"]
    }
    customer_attribute = next(
        attribute["id"]
        for term in native["semantic_layer"]["terms"]
        if term["name"] == "customers"
        for attribute in term["columns_attributes"]
        if attribute["column_id"] == columns[("customers", "customer_id")]
    )
    region_attribute = _add_attribute(
        native, "customers", columns[("customers", "region")]
    )
    native["semantic_layer"]["semantic_fks"] = [
        {
            "column_attribute_id": customer_attribute,
            "column_id": columns[("orders", "customer_id")],
        },
        {
            "column_attribute_id": region_attribute,
            "column_id": columns[("orders", "region")],
        },
    ]

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))

    # The added attribute exposes the target's region, so its field is named.
    assert _relationship_columns(yaml.safe_load(ossie)) == {
        "orders_customer_id_region_to_customers": [
            ("customer_id", "customer_id"),
            ("region", "customers_customers_region"),
        ],
    }
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    assert restored["data_layer"]["joins"] == []
    assert restored["data_layer"]["foreign_keys"] == []
    assert (
        restored["semantic_layer"]["semantic_fks"]
        == native["semantic_layer"]["semantic_fks"]
    )


def test_a_join_without_usable_columns_splits_its_fallback_foreign_keys() -> None:
    native = _physical_fk_native(
        ["referrer_id"],
        [],
        [("customer_id", "customer_id"), ("referrer_id", "customer_id")],
    )
    tables = _table_ids(native)
    native["data_layer"]["joins"] = [
        {
            "source_table_id": tables["orders"],
            "target_table_id": tables["customers"],
            "join_columns": [],
        }
    ]

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    assert _relationship_columns(ossie) == {
        "orders_customer_id_to_customers": [("customer_id", "customer_id")],
        "orders_referrer_id_to_customers": [("referrer_id", "customer_id")],
    }


def test_relationship_reconciliation_preserves_catalog_only_records() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    schema = native["data_layer"]["databases"][0]["schemas"][0]
    orders = next(table for table in schema["tables"] if table["name"] == "orders")
    order_id = next(
        column["id"] for column in orders["columns"] if column["name"] == "order_id"
    )
    schema["tables"].append(
        {
            "id": "audit-table",
            "name": "audit_log",
            "description": "",
            "pk": [],
            "type": "table",
            "columns": [
                {
                    "id": "audit-column",
                    "name": "order_id",
                    "description": "",
                    "type": "",
                    "sample_values": [],
                    "is_nullable": True,
                    "is_unique": False,
                }
            ],
        }
    )
    audit_join = {
        "source_table_id": orders["id"],
        "target_table_id": "audit-table",
        "join_columns": [{"source": "order_id", "target": "order_id"}],
    }
    audit_fk = {
        "source_column_id": order_id,
        "target_column_id": "audit-column",
    }
    native["data_layer"]["joins"].append(audit_join)
    native["data_layer"]["foreign_keys"].append(audit_fk)

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    ossie.pop("relationships")
    regenerated = yaml.safe_load(
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    )

    assert regenerated["data_layer"]["joins"] == [audit_join]
    assert regenerated["data_layer"]["foreign_keys"] == [audit_fk]


def _add_field(ossie: dict[str, Any], dataset_name: str, name: str) -> None:
    dataset = next(item for item in ossie["datasets"] if item["name"] == dataset_name)
    dataset["fields"].append(
        {
            "name": name,
            "expression": {
                "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": name}]
            },
            "dimension": {"is_time": False},
        }
    )


def _relationship(name: str, columns: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "name": name,
        "from": "orders",
        "to": "customers",
        "from_columns": [source for source, _ in columns],
        "to_columns": [target for _, target in columns],
    }


def _relationship_links(ossie: dict[str, Any]) -> set[tuple[tuple[str, str], ...]]:
    return {
        tuple(zip(item["from_columns"], item["to_columns"], strict=True))
        for item in ossie["relationships"]
    }


def _join_pairs(native: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        (join["source_table_id"], join["target_table_id"])
        for join in native["data_layer"]["joins"]
    ]


def test_relationships_between_the_same_tables_share_one_join() -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    _add_field(ossie, "orders", "bill_to_customer_id")
    ossie["relationships"].append(
        _relationship(
            "orders_bill_to_customers", [("bill_to_customer_id", "customer_id")]
        )
    )

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    # Auto Ontology stores one join per pair of tables; the first keeps it.
    assert len(_join_pairs(native)) == 1
    assert native["data_layer"]["joins"][0]["join_columns"] == [
        {"source": "customer_id", "target": "customer_id"}
    ]
    assert len(native["data_layer"]["foreign_keys"]) == 2
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    assert _relationship_links(restored) == {
        (("customer_id", "customer_id"),),
        (("bill_to_customer_id", "customer_id"),),
    }


def test_the_join_a_table_pair_keeps_is_its_widest_relationship() -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    _add_field(ossie, "orders", "bill_to_customer_id")
    _add_field(ossie, "orders", "region")
    _add_field(ossie, "customers", "region")
    ossie["relationships"] = [
        _relationship("orders_bill_to", [("bill_to_customer_id", "customer_id")]),
        _relationship(
            "orders_customer_in_region",
            [("customer_id", "customer_id"), ("region", "region")],
        ),
    ]

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    # A single-column link is told apart on export; a composite one is not.
    assert native["data_layer"]["joins"][0]["join_columns"] == [
        {"source": "customer_id", "target": "customer_id"},
        {"source": "region", "target": "region"},
    ]
    assert len(_join_pairs(native)) == 1
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    assert _relationship_links(restored) == {
        (("bill_to_customer_id", "customer_id"),),
        (("customer_id", "customer_id"), ("region", "region")),
    }


@pytest.mark.filterwarnings("error::UserWarning")
def test_a_relationship_added_beside_a_native_join_keeps_that_join() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    _add_field(ossie, "orders", "bill_to_customer_id")
    ossie["relationships"].append(
        _relationship(
            "orders_bill_to_customers", [("bill_to_customer_id", "customer_id")]
        )
    )

    imported = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    assert imported["data_layer"]["joins"] == native["data_layer"]["joins"]
    assert (
        imported["semantic_layer"]["custom_analyses"]
        == native["semantic_layer"]["custom_analyses"]
    )
    restored = yaml.safe_load(
        convert_auto_ontology_to_ossie(yaml.safe_dump(imported))
    )
    # The join stands for its own link only, not every link between the tables.
    assert (("bill_to_customer_id", "customer_id"),) in _relationship_links(restored)
    assert len(restored["relationships"]) == 2


def test_relationships_beside_a_snapshot_share_one_join_per_pair() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    _add_field(ossie, "customers", "first_order_id")
    _add_field(ossie, "customers", "last_order_id")
    ossie["relationships"] += [
        {
            "name": f"customers_{column}",
            "from": "customers",
            "to": "orders",
            "from_columns": [column],
            "to_columns": ["order_id"],
        }
        for column in ("first_order_id", "last_order_id")
    ]

    imported = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    # The snapshot keeps its join; the new pair gets one join, not two.
    tables = _table_ids(imported)
    assert _join_pairs(imported) == [
        (tables["orders"], tables["customers"]),
        (tables["customers"], tables["orders"]),
    ]
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(imported)))
    assert {
        (("first_order_id", "order_id"),),
        (("last_order_id", "order_id"),),
    } <= _relationship_links(restored)


def test_a_snapshot_join_without_table_ids_is_kept() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["data_layer"]["joins"].append(
        {"target_table_id": "unknown-table", "join_columns": []}
    )

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    regenerated = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))

    assert regenerated["data_layer"]["joins"] == native["data_layer"]["joins"]


def test_multiple_databases_are_supported_and_name_falls_back() -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    model = ossie
    model["datasets"][1]["source"] = "crm.public.customers"
    model["relationships"] = []
    model["metrics"] = []

    native_yaml = convert_ossie_to_auto_ontology(yaml.safe_dump(ossie))
    native = yaml.safe_load(native_yaml)
    database_names = {
        schema["database_name"]
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
    }
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(native_yaml))

    assert database_names == {"analytics", "crm"}
    assert len(native["data_layer"]["databases"]) == 2
    assert restored["name"] == "auto_ontology_model"


def test_shared_physical_source_uses_one_catalog_table_and_valid_ossie(
    tmp_path: Path,
) -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    model = ossie
    model["datasets"].append(
        {
            "name": "order_amounts",
            "source": "analytics.public.orders",
            "fields": [
                {
                    "name": "subtotal",
                    "expression": {
                        "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "subtotal"}]
                    },
                }
            ],
        }
    )

    native_yaml = convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    native = yaml.safe_load(native_yaml)
    order_tables = [
        table
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        if table["name"] == "orders"
    ]
    represented_ids = {
        term["name"]: term["represents"][0]
        for term in native["semantic_layer"]["terms"]
    }

    assert len(order_tables) == 1
    assert {column["name"] for column in order_tables[0]["columns"]} >= {
        "order_id",
        "subtotal",
        "discount",
    }
    assert represented_ids["orders"] == represented_ids["order_amounts"]

    restored = yaml.safe_load(convert_auto_ontology_to_ossie(native_yaml))
    assert {
        dataset["name"] for dataset in restored["datasets"]
    } >= {"orders", "order_amounts"}
    output_path = tmp_path / "shared-source.ossie.yaml"
    output_path.write_text(yaml.safe_dump(restored), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(VALIDATOR), str(output_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_cross_database_ossie_metric_is_rejected() -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    ossie["datasets"][1]["source"] = "crm.public.customers"

    with pytest.raises(AutoOntologyConversionError, match="spans multiple databases"):
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie))


def test_cross_database_full_query_field_is_rejected() -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    model = ossie
    model["datasets"][1]["source"] = "crm.public.customers"
    model["metrics"] = []
    model["relationships"] = []
    model["datasets"][0]["fields"].append(
        {
            "name": "remote_customer",
            "expression": {
                "nonportable_dialects": [
                    {
                        "dialect": "ANSI_SQL",
                        "expression": (
                            "SELECT customers.customer_id "
                            "FROM crm.public.customers AS customers"
                        ),
                    }
                ]
            },
        }
    )

    with pytest.raises(
        AutoOntologyConversionError, match="SQL attribute.*multiple databases"
    ):
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie))


@pytest.mark.parametrize("kind", ["sql_attribute", "custom_analysis"])
def test_cross_database_auto_ontology_sql_objects_are_rejected(kind: str) -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    model = ossie
    model["datasets"][1]["source"] = "crm.public.customers"
    model["metrics"] = []
    model["relationships"] = []
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))
    terms = {term["name"]: term for term in native["semantic_layer"]["terms"]}
    columns = {
        (schema["database_name"], table["name"], column["name"]): column["id"]
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        for column in table["columns"]
    }
    sql = (
        "SELECT orders.order_id, customers.customer_id "
        "FROM analytics.public.orders AS orders "
        "JOIN crm.public.customers AS customers "
        "ON orders.customer_id = customers.customer_id"
    )
    sql_column_is = [
        columns[("analytics", "orders", "order_id")],
        columns[("crm", "customers", "customer_id")],
    ]
    if kind == "sql_attribute":
        native["semantic_layer"]["sql_attributes"]["manual"].append(
            {
                "id": "cross-db-attribute",
                "name": "cross_db",
                "description": "",
                "sql": sql,
                "sql_column_is": sql_column_is,
                "term_id": terms["orders"]["id"],
            }
        )
    else:
        native["semantic_layer"]["custom_analyses"].append(
            {
                "id": "cross-db-analysis",
                "name": "cross_db",
                "description": "",
                "sql": sql,
                "sql_column_is": sql_column_is,
            }
        )

    with pytest.raises(AutoOntologyConversionError, match="spans multiple databases"):
        convert_auto_ontology_to_ossie(yaml.safe_dump(native))


def test_relationships_emit_join_physical_fk_and_semantic_fk() -> None:
    native = yaml.safe_load(convert_ossie_to_auto_ontology(_ossie_yaml()))

    assert len(native["data_layer"]["joins"]) == 1
    assert native["data_layer"]["joins"][0]["join_columns"] == [
        {"source": "customer_id", "target": "customer_id"}
    ]
    assert len(native["data_layer"]["foreign_keys"]) == 1
    assert len(native["semantic_layer"]["semantic_fks"]) == 1

    native["data_layer"]["joins"] = []
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    assert restored["relationships"][0]["from"] == "orders"
    assert restored["relationships"][0]["to"] == "customers"


def _with_relationship(**changes: Any) -> str:
    """The sales Ossie fixture with *changes* made to its one relationship."""
    ossie = yaml.safe_load(_ossie_yaml())
    ossie["relationships"][0] |= changes
    return yaml.safe_dump(ossie, sort_keys=False)


def _links(native: dict[str, Any]) -> dict[str, Any]:
    return {
        "joins": native["data_layer"]["joins"],
        "foreign_keys": native["data_layer"]["foreign_keys"],
        "semantic_fks": native["semantic_layer"]["semantic_fks"],
    }


def test_a_one_to_many_relationship_imports_as_the_same_foreign_key() -> None:
    expected = yaml.safe_load(convert_ossie_to_auto_ontology(_ossie_yaml()))
    reversed_side = yaml.safe_load(
        convert_ossie_to_auto_ontology(
            _with_relationship(
                **{
                    "from": "customers",
                    "to": "orders",
                    "cardinality": "OneToMany",
                }
            )
        )
    )

    assert _links(reversed_side) == _links(expected)


def test_a_one_to_many_self_relationship_leads_from_the_referencing_column() -> None:
    # Unlike orders_to_customers, the two sides name different columns, so
    # swapping the datasets without their columns would show.
    ossie = yaml.safe_load(_ossie_yaml())
    orders = next(item for item in ossie["datasets"] if item["name"] == "orders")
    orders["fields"].append(
        {
            "name": "parent_order_id",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "ANSI_SQL", "expression": "parent_order_id"}
                ]
            },
        }
    )
    ossie["relationships"].append(
        {
            "name": "order_children",
            "from": "orders",
            "to": "orders",
            "from_columns": ["order_id"],
            "to_columns": ["parent_order_id"],
            "cardinality": "OneToMany",
        }
    )

    restored = yaml.safe_load(
        convert_auto_ontology_to_ossie(
            convert_ossie_to_auto_ontology(yaml.safe_dump(ossie))
        )
    )

    link = next(
        item for item in restored["relationships"] if item["from"] == item["to"]
    )
    assert (link["from_columns"], link["to_columns"]) == (
        ["parent_order_id"],
        ["order_id"],
    )


def test_a_many_to_one_cardinality_changes_nothing() -> None:
    assert yaml.safe_load(
        convert_ossie_to_auto_ontology(_with_relationship(cardinality="ManyToOne"))
    ) == yaml.safe_load(convert_ossie_to_auto_ontology(_ossie_yaml()))


def test_an_unknown_cardinality_is_rejected() -> None:
    with pytest.raises(AutoOntologyConversionError, match="unknown cardinality"):
        convert_ossie_to_auto_ontology(_with_relationship(cardinality="ManyToMany"))


def test_a_relationship_between_two_keys_exports_as_one_to_one() -> None:
    ossie = yaml.safe_load(_with_relationship(cardinality="OneToOne"))
    orders = next(item for item in ossie["datasets"] if item["name"] == "orders")
    orders["primary_key"] = ["customer_id"]

    restored = yaml.safe_load(
        convert_auto_ontology_to_ossie(
            convert_ossie_to_auto_ontology(yaml.safe_dump(ossie))
        )
    )

    assert restored["relationships"][0]["cardinality"] == "OneToOne"


def test_a_relationship_to_a_key_exports_without_cardinality() -> None:
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(_auto_ontology_yaml()))

    # ManyToOne is what Ossie reads when a relationship states none.
    assert "cardinality" not in restored["relationships"][0]


def _sample_uniqueness(
    native: dict[str, Any], table_name: str, **is_unique: bool
) -> dict[str, Any]:
    table = next(
        table
        for table in native["data_layer"]["databases"][0]["schemas"][0]["tables"]
        if table["name"] == table_name
    )
    for column in table["columns"]:
        if column["name"] in is_unique:
            column["is_unique"] = is_unique[column["name"]]
    return table


def _datasets(native: dict[str, Any]) -> dict[str, dict[str, Any]]:
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    return {dataset["name"]: dataset for dataset in ossie["datasets"]}


def test_sampled_uniqueness_is_a_key_only_where_a_relationship_references_it() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    _sample_uniqueness(native, "customers", customer_id=True, name=True)["pk"] = []
    _sample_uniqueness(native, "orders", order_date=True, subtotal=True)

    datasets = _datasets(native)

    # orders.customer_id references customers.customer_id.
    assert datasets["customers"]["unique_keys"] == [["customer_id"]]
    # Distinct values in a sample do not make a date or an amount a key.
    assert "unique_keys" not in datasets["orders"]


def test_a_referenced_column_with_repeated_sample_values_is_not_a_key() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    _sample_uniqueness(native, "customers", customer_id=False)["pk"] = []

    assert "unique_keys" not in _datasets(native)["customers"]


def test_a_unique_key_the_primary_key_states_is_not_repeated() -> None:
    datasets = _datasets(yaml.safe_load(_auto_ontology_yaml()))

    assert datasets["customers"]["primary_key"] == ["customer_id"]
    assert "unique_keys" not in datasets["customers"]


def _orders_sql_attribute(sql: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert the fixture with *sql* as an orders SQL attribute.

    Returns the Ossie field it becomes and the whole Ossie document.
    """
    native = yaml.safe_load(_auto_ontology_yaml())
    orders = next(
        term for term in native["semantic_layer"]["terms"] if term["name"] == "orders"
    )
    native["semantic_layer"]["sql_attributes"]["sql"].append(
        {
            "id": "discounted-orders",
            "name": "discounted",
            "description": "Orders that received a discount",
            "sql": sql,
            "sql_column_is": [],
            "term_id": orders["id"],
        }
    )
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    field = next(
        field
        for dataset in ossie["datasets"]
        if dataset["name"] == "orders"
        for field in dataset["fields"]
        if field["name"] == "discounted"
    )
    return field, ossie


def _restored_sql_attribute(ossie: dict[str, Any]) -> dict[str, Any]:
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))
    [restored_attribute] = restored["semantic_layer"]["sql_attributes"]["sql"]
    assert restored_attribute["id"] == "discounted-orders"
    return restored_attribute


def test_a_filter_becomes_a_boolean_field_holding_its_condition() -> None:
    sql = 'SELECT * FROM "analytics"."public"."orders" WHERE "discount" > 0'
    field, ossie = _orders_sql_attribute(sql)

    assert field["expression"]["nonportable_dialects"][0]["expression"] == '"discount" > 0'
    assert field["datatype"] == "Boolean"
    assert _restored_sql_attribute(ossie)["sql"] == sql


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(
            'SELECT * FROM "analytics"."public"."orders" AS "o" '
            'JOIN "analytics"."public"."customers" AS "c" '
            'ON "o"."customer_id" = "c"."customer_id" WHERE "c"."vip"',
            id="join",
        ),
        pytest.param(
            'SELECT * FROM "analytics"."public"."orders" AS "o", '
            '"analytics"."public"."customers" AS "c" WHERE "c"."vip"',
            id="comma-join",
        ),
        pytest.param(
            'SELECT * FROM "analytics"."public"."orders" WHERE "discount" > 0 LIMIT 10',
            id="limit",
        ),
        pytest.param(
            'SELECT * FROM "analytics"."public"."orders" WHERE "discount" > 0 '
            'GROUP BY "customer_id" HAVING COUNT(*) > 1',
            id="group-by",
        ),
        pytest.param(
            'SELECT DISTINCT * FROM "analytics"."public"."orders" WHERE "discount" > 0',
            id="distinct",
        ),
        pytest.param(
            'SELECT * FROM "analytics"."public"."orders" WHERE "discount" > 0 '
            'ORDER BY "subtotal"',
            id="order-by",
        ),
        pytest.param(
            'SELECT * FROM "analytics"."public"."orders" WHERE "discount" > 0 '
            'UNION SELECT * FROM "analytics"."public"."orders" WHERE "subtotal" > 0',
            id="union",
        ),
        pytest.param(
            'SELECT * FROM (SELECT * FROM "analytics"."public"."orders") AS "o" '
            'WHERE "discount" > 0',
            id="subquery",
        ),
    ],
)
def test_a_query_that_does_more_than_filter_one_table_is_no_boolean_field(
    sql: str,
) -> None:
    field, ossie = _orders_sql_attribute(sql)

    assert "datatype" not in field
    assert field["expression"]["nonportable_dialects"][0]["expression"] == "*"
    assert _restored_sql_attribute(ossie)["sql"] == sql


def test_a_name_auto_ontology_qualified_is_exported_plain_and_restored() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    orders = next(
        term for term in native["semantic_layer"]["terms"] if term["name"] == "orders"
    )
    orders["name"] = "orders (analytics.public.orders)"

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    assert {dataset["name"] for dataset in ossie["datasets"]} == {
        "orders",
        "customers",
    }
    assert ossie["relationships"][0]["from"] == "orders"

    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))
    restored_orders = next(
        term
        for term in restored["semantic_layer"]["terms"]
        if term["id"] == orders["id"]
    )
    assert restored_orders["name"] == "orders (analytics.public.orders)"


def test_a_foreign_key_column_without_an_attribute_is_exported_as_a_field() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    orders = next(
        term for term in native["semantic_layer"]["terms"] if term["name"] == "orders"
    )
    # Auto Ontology gives a foreign-key column no attribute of its own.
    orders["columns_attributes"] = [
        attribute
        for attribute in orders["columns_attributes"]
        if attribute["name"] != "customer_id"
    ]

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    fields = {
        field["name"]: field
        for dataset in ossie["datasets"]
        if dataset["name"] == "orders"
        for field in dataset["fields"]
    }
    assert fields["customer_id"]["expression"]["nonportable_dialects"][0]["expression"] == (
        "customer_id"
    )

    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))
    restored_orders = next(
        term
        for term in restored["semantic_layer"]["terms"]
        if term["id"] == orders["id"]
    )
    assert "customer_id" not in {
        attribute["name"] for attribute in restored_orders["columns_attributes"]
    }


def test_a_qualified_name_stays_qualified_where_the_plain_name_is_taken() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    orders = next(
        term for term in native["semantic_layer"]["terms"] if term["name"] == "orders"
    )
    orders["name"] = "customers (analytics.public.orders)"

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    datasets = {item["name"]: item for item in yaml.safe_load(ossie)["datasets"]}

    assert set(datasets) == {"customers", "customers_analytics_public_orders"}
    assert datasets["customers_analytics_public_orders"]["ai_context"] == {
        "synonyms": ["customers (analytics.public.orders)"]
    }
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    assert {term["name"] for term in restored["semantic_layer"]["terms"]} == {
        "customers",
        "customers (analytics.public.orders)",
    }


def _term(native: dict[str, Any], name: str) -> dict[str, Any]:
    return next(
        term for term in native["semantic_layer"]["terms"] if term["name"] == name
    )


def _attribute(term: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in term["columns_attributes"] if item["name"] == name)


def _display_named_native() -> dict[str, Any]:
    """The sales fixture as Auto Ontology names things, for people."""
    native = yaml.safe_load(_auto_ontology_yaml())
    orders = _term(native, "orders")
    orders["name"] = "Customer Orders"
    _attribute(orders, "order_date")["name"] = "Order Date"
    _attribute(_term(native, "customers"), "customer_id")["name"] = "Customer Number"
    native["semantic_layer"]["sql_attributes"]["manual"][0]["name"] = "Net Total %"
    analysis = native["semantic_layer"]["custom_analyses"][0]
    analysis["name"] = "Revenue per Customer"
    # Auto Ontology aliases each table by its term's name.
    analysis["sql"] = (
        'SELECT SUM("Customer Orders".subtotal) / COUNT(DISTINCT '
        'customers.customer_id) AS "Revenue per Customer" FROM '
        '"analytics"."public"."orders" AS "Customer Orders" JOIN '
        '"analytics"."public"."customers" AS "customers" ON '
        '"Customer Orders"."customer_id" = "customers"."customer_id"'
    )
    return native


def test_display_names_become_identifiers_and_come_back() -> None:
    native = _display_named_native()

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    model = yaml.safe_load(ossie)
    datasets = {dataset["name"]: dataset for dataset in model["datasets"]}
    order_fields = {
        item["name"]: item for item in datasets["customer_orders"]["fields"]
    }

    assert set(datasets) == {"customer_orders", "customers"}
    assert set(order_fields) == {"order_id", "customer_id", "order_date", "net_total"}
    assert [metric["name"] for metric in model["metrics"]] == ["revenue_per_customer"]
    # Only a name the identifier does not spell out is kept as a synonym.
    assert order_fields["net_total"]["ai_context"] == {"synonyms": ["Net Total %"]}
    assert "ai_context" not in order_fields["order_date"]
    assert "ai_context" not in datasets["customer_orders"]
    assert (
        model["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"]
        == "SUM(customer_orders.subtotal) / COUNT(DISTINCT customers.customer_number)"
    )
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    assert restored["semantic_layer"] == native["semantic_layer"]
    assert restored["data_layer"] == native["data_layer"]


def test_round_trip_keeps_term_generation_status_and_note() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    _term(native, "orders").update(
        generation_status="fallback",
        generation_note="the model returned no structured result",
    )
    _term(native, "customers").update(generation_status="generated", generation_note=None)

    model = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(model))

    for name in ("orders", "customers"):
        assert _term(restored, name) == _term(native, name)


@pytest.mark.parametrize("description", ["Completed purchases", ""])
def test_edited_description_does_not_restore_a_placeholder_status(description: str) -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    _term(native, "orders").update(
        generation_status="fallback", generation_note="no candidate columns"
    )
    model = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    orders = next(item for item in model["datasets"] if item["name"] == "orders")
    orders["description"] = description

    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    term = _term(restored, "orders")

    assert term["description"] == description
    assert term.get("generation_status", "generated") == "generated"
    assert term.get("generation_note") is None


def test_keys_and_relationships_name_the_fields_that_read_them() -> None:
    model = yaml.safe_load(
        convert_auto_ontology_to_ossie(yaml.safe_dump(_display_named_native()))
    )
    datasets = {dataset["name"]: dataset for dataset in model["datasets"]}

    assert datasets["customers"]["primary_key"] == ["customer_number"]
    assert datasets["customer_orders"]["primary_key"] == ["order_id"]
    assert model["relationships"] == [
        {
            "name": "customer_orders_customer_id_to_customers",
            "from": "customer_orders",
            "to": "customers",
            "from_columns": ["customer_id"],
            "to_columns": ["customer_number"],
        }
    ]


def _orders_with_amount_metric(expression: str) -> dict[str, Any]:
    ossie = yaml.safe_load(_ossie_yaml())
    orders = next(dataset for dataset in ossie["datasets"] if dataset["name"] == "orders")
    orders["fields"].append(
        {
            "name": "amount",
            "expression": {
                "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": expression}]
            },
        }
    )
    ossie["metrics"] = [
        {
            "name": "total_amount",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}
                ]
            },
        }
    ]
    return ossie


def _orders_table(native: dict[str, Any]) -> dict[str, Any]:
    return next(
        table
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        if table["name"] == "orders"
    )


def _m5_model(variant: str = "agg") -> dict[str, Any]:
    path = SCHEMA.parents[1] / "compliance" / "portability" / "m5" / f"m5_{variant}_ref.ossie.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _m5_export(model: dict[str, Any]) -> tuple[str, set[str], set[str]]:
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    table = native["data_layer"]["databases"][0]["schemas"][0]["tables"][0]
    columns = {c["id"]: c["name"] for c in table["columns"]}
    analysis = next(
        a for a in native["semantic_layer"]["custom_analyses"] if a["name"] == "avg_order_value"
    )
    return analysis["sql"], set(columns.values()), {columns[i] for i in analysis["sql_column_is"]}


def test_m5_agg_and_inline_metrics_use_the_same_sql_and_columns() -> None:
    sql, catalog, linked = _m5_export(_m5_model())
    assert (sql, catalog, linked) == _m5_export(_m5_model("metric"))
    assert catalog == linked == {"amount", "order_id"}
    assert "SUM(sales.amount) / NULLIF(COUNT(sales.order_id), 0)" in sql


def test_agg_resolves_renamed_fields_and_preserves_grouping() -> None:
    model = _m5_model()
    sales = model["datasets"][0]
    sales["fields"][0]["expression"]["sql"] = "net_amount"
    sales["metrics"][0]["expression"]["sql"] = "SUM(amount) - MIN(amount)"
    model["metrics"][0]["expression"]["sql"] = "2 * agg(sales.total_amount)"
    sql, catalog, linked = _m5_export(model)
    assert "2 * (SUM(sales.net_amount) - MIN(sales.net_amount))" in sql
    assert catalog == {"net_amount", "order_id"}
    assert linked == {"net_amount"}


@pytest.mark.parametrize("ref", ["sales.amount", "sales.missing", "total_amount", "other.total_amount"])
def test_unresolved_agg_names_the_model_metric(ref: str) -> None:
    model = _m5_model()
    model["metrics"][0]["expression"]["sql"] = f"AGG({ref})"
    with pytest.raises(AutoOntologyConversionError, match="avg_order_value.*AGG"):
        _m5_export(model)


def test_agg_does_not_inline_a_source_measure() -> None:
    model = _m5_model()
    model["datasets"][0]["metrics"][0]["expression"]["sql"] = "AGG(source.revenue)"
    with pytest.raises(AutoOntologyConversionError, match="avg_order_value.*AGG"):
        _m5_export(model)


def test_agg_as_the_entire_metric_expands_a_calculated_field() -> None:
    model = _m5_model()
    model["datasets"][0]["fields"][0]["expression"]["sql"] = "price * units"
    model["metrics"][0]["expression"]["sql"] = "AGG(sales.total_amount)"
    sql, _, linked = _m5_export(model)
    assert "SUM((sales.price * sales.units))" in sql
    assert linked == {"price", "units"}


def test_agg_does_not_override_a_preferred_ansi_expression() -> None:
    model = _m5_model()
    model["metrics"][0]["expression"]["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": "MAX(sales.amount)"}
    ]
    sql, _, linked = _m5_export(model)
    assert "MAX(sales.amount)" in sql
    assert linked == {"amount"}


def test_agg_does_not_flatten_metrics_across_datasets() -> None:
    model = _m5_model()
    other = deepcopy(model["datasets"][0])
    other.update(name="returns", source="samples.sales.returns")
    model["datasets"].append(other)
    model["metrics"][0]["expression"]["sql"] = "AGG(sales.total_amount) - AGG(returns.total_amount)"
    with pytest.raises(AutoOntologyConversionError, match="avg_order_value.*AGG"):
        _m5_export(model)


def test_quoted_agg_text_is_not_a_metric_reference() -> None:
    model = _m5_model()
    model["metrics"][0]["expression"]["sql"] = "MAX('AGG(sales.amount)')"
    sql, _, _ = _m5_export(model)
    assert "MAX('AGG(sales.amount)')" in sql


def test_metric_field_refs_become_source_columns_on_export() -> None:
    native = yaml.safe_load(
        convert_ossie_to_auto_ontology(
            yaml.safe_dump(_orders_with_amount_metric("o_totalprice"), sort_keys=False)
        )
    )
    column_names = {column["name"] for column in _orders_table(native)["columns"]}
    analysis = native["semantic_layer"]["custom_analyses"][0]

    assert "o_totalprice" in column_names
    assert "amount" not in column_names
    assert "o_totalprice" in analysis["sql"]
    assert "orders.amount" not in analysis["sql"]


def test_metric_source_columns_become_fields_on_import() -> None:
    native_yaml = convert_ossie_to_auto_ontology(
        yaml.safe_dump(_orders_with_amount_metric("o_totalprice"), sort_keys=False)
    )
    model = yaml.safe_load(convert_auto_ontology_to_ossie(native_yaml))
    orders = next(dataset for dataset in model["datasets"] if dataset["name"] == "orders")
    amount = next(field for field in orders["fields"] if field["name"] == "amount")

    assert amount["expression"]["nonportable_dialects"][0]["expression"] == "o_totalprice"
    assert (
        model["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"]
        == "SUM(orders.amount)"
    )


def test_calculated_metric_field_is_inlined_on_export() -> None:
    native = yaml.safe_load(
        convert_ossie_to_auto_ontology(
            yaml.safe_dump(
                _orders_with_amount_metric("o_totalprice / 100.0"), sort_keys=False
            )
        )
    )
    column_names = {column["name"] for column in _orders_table(native)["columns"]}
    analysis = native["semantic_layer"]["custom_analyses"][0]

    assert "o_totalprice" in column_names
    assert "amount" not in column_names
    assert "o_totalprice" in analysis["sql"]
    assert "/ 100" in analysis["sql"]
    assert "orders.amount" not in analysis["sql"]


def test_calculated_metric_field_round_trips_on_import() -> None:
    native_yaml = convert_ossie_to_auto_ontology(
        yaml.safe_dump(
            _orders_with_amount_metric("o_totalprice / 100.0"), sort_keys=False
        )
    )
    model = yaml.safe_load(convert_auto_ontology_to_ossie(native_yaml))

    assert (
        model["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"]
        == "SUM(orders.amount)"
    )


def test_inlined_formula_maps_to_the_calculated_field_not_its_source_column() -> None:
    ossie = _orders_with_amount_metric("o_totalprice / 100.0")
    orders = next(dataset for dataset in ossie["datasets"] if dataset["name"] == "orders")
    orders["fields"].append(
        {
            "name": "price",
            "expression": {
                "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "o_totalprice"}]
            },
        }
    )
    native_yaml = convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    model = yaml.safe_load(convert_auto_ontology_to_ossie(native_yaml))

    assert (
        model["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"]
        == "SUM(orders.amount)"
    )


def test_inlined_field_is_not_remapped_to_a_pass_through_of_the_same_name() -> None:
    # amount is calculated from source column amount; amount_cents passes that
    # column through. Reverse-inline puts orders.amount back; pass-through
    # must not then rename it to amount_cents.
    ossie = _orders_with_amount_metric("amount / 100.0")
    orders = next(dataset for dataset in ossie["datasets"] if dataset["name"] == "orders")
    orders["fields"].append(
        {
            "name": "amount_cents",
            "expression": {
                "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "amount"}]
            },
        }
    )
    native_yaml = convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    model = yaml.safe_load(convert_auto_ontology_to_ossie(native_yaml))

    assert (
        model["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"]
        == "SUM(orders.amount)"
    )


def test_a_metric_that_is_exactly_a_calculated_field_imports() -> None:
    ossie = _orders_with_amount_metric("o_totalprice / 100.0")
    ossie["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"] = "orders.amount"
    native_yaml = convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    model = yaml.safe_load(convert_auto_ontology_to_ossie(native_yaml))

    assert (
        model["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"] == "orders.amount"
    )


def test_export_keeps_analysis_where_when_inlined_parens_differ() -> None:
    # Export wraps an inlined formula in extra parentheses. Native SQL often
    # omits them. Import maps both forms to the field; comparing physical text
    # would rebuild the analysis and drop a WHERE on a no-edit round trip.
    native = yaml.safe_load(
        convert_ossie_to_auto_ontology(
            yaml.safe_dump(
                _orders_with_amount_metric("o_totalprice / 100.0"), sort_keys=False
            )
        )
    )
    native["semantic_layer"]["custom_analyses"][0]["sql"] = (
        'SELECT SUM(orders.o_totalprice / 100.0) AS "total_amount" '
        'FROM "analytics"."public"."orders" AS "orders" '
        "WHERE orders.o_orderstatus = 'F'"
    )
    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native, sort_keys=False))
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    sql = restored["semantic_layer"]["custom_analyses"][0]["sql"]

    assert "WHERE orders.o_orderstatus = 'F'" in sql
    assert "/ 100.0" in sql
    assert "/ 1000" not in sql


def test_export_reuses_stored_sql_when_a_sql_only_field_is_added() -> None:
    native_yaml = convert_ossie_to_auto_ontology(
        yaml.safe_dump(
            _orders_with_amount_metric("o_totalprice / 100.0"), sort_keys=False
        )
    )
    stored = yaml.safe_load(native_yaml)["semantic_layer"]["custom_analyses"][0]["sql"]
    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(native_yaml))
    customers = next(
        dataset for dataset in ossie["datasets"] if dataset["name"] == "customers"
    )
    customers["fields"].append({"name": "segment", "expression": {"sql": "segment"}})

    restored = yaml.safe_load(
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    )

    assert restored["semantic_layer"]["custom_analyses"][0]["sql"] == stored


def test_export_regenerates_analysis_sql_when_the_inlined_field_changes() -> None:
    ossie = yaml.safe_load(
        convert_auto_ontology_to_ossie(
            convert_ossie_to_auto_ontology(
                yaml.safe_dump(
                    _orders_with_amount_metric("o_totalprice / 100.0"), sort_keys=False
                )
            )
        )
    )
    orders = next(dataset for dataset in ossie["datasets"] if dataset["name"] == "orders")
    amount = next(field for field in orders["fields"] if field["name"] == "amount")
    amount["expression"]["nonportable_dialects"][0]["expression"] = "o_totalprice / 1000.0"

    regenerated = yaml.safe_load(
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie, sort_keys=False))
    )
    analysis = regenerated["semantic_layer"]["custom_analyses"][0]
    sql_attribute = next(
        attribute
        for group in regenerated["semantic_layer"]["sql_attributes"].values()
        for attribute in group
        if attribute["name"] == "amount"
    )

    assert "/ 1000" in sql_attribute["sql"]
    assert "/ 1000" in analysis["sql"]
    assert "/ 100.0" not in analysis["sql"]


@pytest.mark.parametrize("portable", [True, False])
@pytest.mark.parametrize(
    ("replacement", "column"),
    [("discount", "discount"), ("amount * 2", "amount")],
)
def test_editing_a_field_that_passed_its_own_name_through(
    portable: bool, replacement: str, column: str
) -> None:
    model = _orders_with_amount_metric("amount")
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    original = native["semantic_layer"]["custom_analyses"][0]
    suffix = "\nWHERE orders.order_id > 0;"
    original["sql"] += suffix
    imported = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))

    for doc in (model, imported):
        orders = next(d for d in doc["datasets"] if d["name"] == "orders")
        amount = next(f for f in orders["fields"] if f["name"] == "amount")
        if portable:
            amount["expression"] = {"sql": replacement}
        else:
            amount["expression"]["nonportable_dialects"][0]["expression"] = replacement

    fresh = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    edited = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(imported)))
    actual = edited["semantic_layer"]["custom_analyses"][0]
    assert actual["sql"] == fresh["semantic_layer"]["custom_analyses"][0]["sql"] + suffix
    assert actual["id"] == original["id"]
    columns = {c["name"]: c["id"] for c in _orders_table(edited)["columns"]}
    assert actual["sql_column_is"] == [columns[column]]


def test_remap_keeps_other_field_substitutions() -> None:
    model = _orders_with_amount_metric("amount")
    _add_field(model, "orders", "net")
    orders = next(d for d in model["datasets"] if d["name"] == "orders")
    orders["fields"][-1]["expression"] = {"sql": "discount"}
    model["metrics"][0]["expression"] = {"sql": "sum(orders.amount) + SUM(orders.net)"}
    native = convert_ossie_to_auto_ontology(yaml.safe_dump(model))
    imported = yaml.safe_load(convert_auto_ontology_to_ossie(native))
    orders = next(d for d in imported["datasets"] if d["name"] == "orders")
    amount = next(f for f in orders["fields"] if f["name"] == "amount")
    amount["expression"] = {"sql": "subtotal"}

    edited = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(imported)))
    sql = edited["semantic_layer"]["custom_analyses"][0]["sql"]
    assert "SUM(orders.subtotal) + SUM(orders.discount)" in sql


def test_unchanged_same_name_field_keeps_custom_analysis() -> None:
    model = _orders_with_amount_metric("amount")
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    original = native["semantic_layer"]["custom_analyses"][0]
    original["sql"] += " WHERE orders.order_id > 0"
    imported = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    _add_field(imported, "orders", "other")
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(imported)))
    assert restored["semantic_layer"]["custom_analyses"][0] == original


def test_keys_and_relationships_may_name_columns_or_fields() -> None:
    """Earlier exports and other tools name physical columns; both import alike."""
    by_field = yaml.safe_load(
        convert_auto_ontology_to_ossie(yaml.safe_dump(_display_named_native()))
    )
    by_column = deepcopy(by_field)
    customers = next(
        dataset for dataset in by_column["datasets"] if dataset["name"] == "customers"
    )
    customers["primary_key"] = ["customer_id"]
    by_column["relationships"][0]["to_columns"] = ["customer_id"]

    restored = [
        yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(document)))
        for document in (by_field, by_column)
    ]

    assert restored[0] == restored[1]
    tables = {
        table["name"]: table
        for table in restored[0]["data_layer"]["databases"][0]["schemas"][0]["tables"]
    }
    assert tables["customers"]["pk"] == ["customer_id"]
    assert restored[0]["data_layer"]["joins"][0]["join_columns"] == [
        {"source": "customer_id", "target": "customer_id"}
    ]


def test_a_plain_ossie_model_resolves_field_named_keys_to_columns() -> None:
    model = yaml.safe_load(_ossie_yaml())
    customers = next(
        dataset for dataset in model["datasets"] if dataset["name"] == "customers"
    )
    key_field = next(
        item for item in customers["fields"] if item["name"] == "customer_id"
    )
    key_field["name"] = "customer_number"
    customers["primary_key"] = ["customer_number"]
    model["relationships"][0]["to_columns"] = ["customer_number"]

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))

    tables = {
        table["name"]: table
        for table in native["data_layer"]["databases"][0]["schemas"][0]["tables"]
    }
    assert tables["customers"]["pk"] == ["customer_id"]
    # The key names a field, so no column of that name reaches the catalog.
    assert [column["name"] for column in tables["customers"]["columns"]] == [
        "customer_id",
        "name",
    ]
    assert native["data_layer"]["joins"][0]["join_columns"] == [
        {"source": "customer_id", "target": "customer_id"}
    ]


def _analysis_expression(sql: str, portable: bool) -> dict[str, Any]:
    if portable:
        return {"sql": sql}
    return {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}


@pytest.mark.parametrize("left,right", [("BUYER", "id"), ("buyer", "ID"), ("Buyer", "Id")])
@pytest.mark.parametrize("portable", [False, True])
def test_key_aliases_use_the_declared_column(left: str, right: str, portable: bool) -> None:
    doc = yaml.safe_load(_ossie_yaml())
    orders, customers = doc["datasets"]
    for dataset, alias in ((orders, "buyer"), (customers, "id")):
        field = next(f for f in dataset["fields"] if f["name"] == "customer_id")
        field["name"] = alias
    customers["primary_key"] = [right]
    orders["unique_keys"] = [[left]]
    doc["relationships"] = [_relationship("buyer_ref", [(left, right)])]
    doc["metrics"] = [
        {
            "name": "buyers",
            "expression": _analysis_expression("COUNT(orders.buyer) + COUNT(customers.id)", portable),
        }
    ]
    result = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(doc)))
    tables = {
        table["name"]: table
        for table in result["data_layer"]["databases"][0]["schemas"][0]["tables"]
    }
    assert tables["customers"]["pk"] == ["customer_id"]
    columns = {c["name"]: c for c in tables["orders"]["columns"]}
    assert columns["customer_id"]["is_unique"]
    assert left not in columns
    assert result["data_layer"]["joins"][0]["join_columns"] == [
        {"source": "customer_id", "target": "customer_id"}
    ]
    sql = result["semantic_layer"]["custom_analyses"][0]["sql"]
    if portable:
        assert " JOIN " not in sql
        assert "COUNT(orders.customer_id)" in sql
        assert "COUNT(customers.customer_id)" in sql
    else:
        assert '"orders"."customer_id" = "customers"."customer_id"' in sql


def test_ambiguous_key_binding_does_not_guess() -> None:
    doc = yaml.safe_load(_ossie_yaml())
    _add_field(doc, "orders", "CUSTOMER_ID")
    with pytest.raises(AutoOntologyConversionError, match="Ambiguous key field"):
        convert_ossie_to_auto_ontology(yaml.safe_dump(doc))


def test_key_column_preserves_quoted_names_and_physical_fallback() -> None:
    from ossie_nvidia_auto_ontology.native_converter import _key_column

    fields = {'"Buyer"': "customer_id", "buyer": "other_id"}
    assert _key_column(fields, '"Buyer"') == "customer_id"
    assert _key_column(fields, '"BUYER"') == '"BUYER"'
    assert _key_column(fields, "physical_id") == "physical_id"


def test_a_key_field_with_only_sql_resolves_to_the_column_it_reads() -> None:
    """Skipped, the field left the key and the join naming `customer_number`,
    a column the table does not have."""
    model = yaml.safe_load(_ossie_yaml())
    customers = next(
        dataset for dataset in model["datasets"] if dataset["name"] == "customers"
    )
    key_field = next(
        item for item in customers["fields"] if item["name"] == "customer_id"
    )
    key_field["name"] = "customer_number"
    key_field["expression"] = {"sql": "customer_id"}
    customers["primary_key"] = ["customer_number"]
    model["relationships"][0]["to_columns"] = ["customer_number"]

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))

    tables = {
        table["name"]: table
        for table in native["data_layer"]["databases"][0]["schemas"][0]["tables"]
    }
    assert tables["customers"]["pk"] == ["customer_id"]
    assert [column["name"] for column in tables["customers"]["columns"]] == [
        "customer_id",
        "name",
    ]
    assert native["data_layer"]["joins"][0]["join_columns"] == [
        {"source": "customer_id", "target": "customer_id"}
    ]


def test_an_export_from_before_identifier_names_keeps_its_identifiers() -> None:
    native = _display_named_native()
    _term(native, "Customer Orders")["name"] = (
        "Customer Orders (analytics.public.orders)"
    )
    model = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    # Earlier exports used Auto Ontology's names, a term's without its suffix,
    # and named the physical columns of keys and relationships.
    renamed = {
        "customer_orders": "Customer Orders",
        "order_date": "Order Date",
        "customer_number": "Customer Number",
        "net_total": "Net Total %",
        "revenue_per_customer": "Revenue per Customer",
    }
    for item in [
        *model["datasets"],
        *(item for dataset in model["datasets"] for item in dataset["fields"]),
        *model["metrics"],
    ]:
        item["name"] = renamed.get(item["name"], item["name"])
        item.pop("ai_context", None)
    for dataset in model["datasets"]:
        dataset["primary_key"] = [
            "customer_id" if column == "customer_number" else column
            for column in dataset["primary_key"]
        ]
    relationship = model["relationships"][0]
    relationship |= {"from": "Customer Orders", "to_columns": ["customer_id"]}

    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))

    assert restored["semantic_layer"] == native["semantic_layer"]
    assert restored["data_layer"] == native["data_layer"]


def test_a_field_renamed_in_ossie_renames_its_attribute() -> None:
    model = yaml.safe_load(
        convert_auto_ontology_to_ossie(yaml.safe_dump(_display_named_native()))
    )
    orders = next(
        dataset for dataset in model["datasets"] if dataset["name"] == "customer_orders"
    )
    order_date = next(item for item in orders["fields"] if item["name"] == "order_date")
    order_date["name"] = "placed_on"

    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))

    names = {
        attribute["name"]
        for attribute in _term(restored, "Customer Orders")["columns_attributes"]
    }
    assert names == {"order_id", "customer_id", "placed_on"}


def test_names_that_meet_as_identifiers_are_told_apart() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    customers = _term(native, "customers")
    _attribute(customers, "customer_name")["name"] = "Customer-ID"
    _attribute(customers, "customer_id")["name"] = "Customer ID"

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    fields = next(
        dataset["fields"]
        for dataset in yaml.safe_load(ossie)["datasets"]
        if dataset["name"] == "customers"
    )

    assert [(item["name"], item.get("ai_context")) for item in fields] == [
        ("customer_id", None),
        ("customer_id_2", {"synonyms": ["Customer-ID"]}),
    ]
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    assert restored["semantic_layer"] == native["semantic_layer"]


@pytest.mark.parametrize(
    ("display_name", "identifier"),
    [
        ("Order Line Item", "order_line_item"),
        ("OrderLineItem", "order_line_item"),
        ("C_NATIONKEY", "c_nationkey"),
        ("Revenue %", "revenue"),
        ("From", "from_"),
        ("select", "select_"),
        ("2024 Total", "field_2024_total"),
        ("%", "field"),
        ("Café Owner", "café_owner"),
    ],
)
def test_names_are_identifiers_sql_reads_unquoted(
    display_name: str, identifier: str
) -> None:
    from sqlglot import exp, parse_one

    from ossie_nvidia_auto_ontology.native_converter import _ossie_identifier

    assert _ossie_identifier(display_name, "field") == identifier
    column = parse_one(f"dataset.{identifier}")
    assert isinstance(column, exp.Column)
    assert column.name == identifier


def test_auto_ontology_requires_one_represented_table_per_term() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    term = native["semantic_layer"]["terms"][0]
    term["represents"].append(native["semantic_layer"]["terms"][1]["represents"][0])

    with pytest.raises(AutoOntologyConversionError, match="exactly one table"):
        convert_auto_ontology_to_ossie(yaml.safe_dump(native))


def test_duplicate_auto_ontology_term_names_are_rejected() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["semantic_layer"]["terms"][1]["name"] = "orders"

    with pytest.raises(
        AutoOntologyConversionError, match="Duplicate Auto Ontology term name"
    ):
        convert_auto_ontology_to_ossie(yaml.safe_dump(native))


def test_duplicate_auto_ontology_field_names_across_attribute_kinds_are_rejected() -> (
    None
):
    native = yaml.safe_load(_auto_ontology_yaml())
    native["semantic_layer"]["sql_attributes"]["manual"][0]["name"] = "order_id"

    with pytest.raises(AutoOntologyConversionError, match="Duplicate field name"):
        convert_auto_ontology_to_ossie(yaml.safe_dump(native))


def test_sql_only_field_and_metric_are_read_from_their_sql() -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    orders = next(dataset for dataset in ossie["datasets"] if dataset["name"] == "orders")
    net_total = next(field for field in orders["fields"] if field["name"] == "net_total")
    net_total["expression"] = {"sql": "orders.net_total * 1.1"}
    ossie["metrics"][0]["expression"] = {"sql": "SUM(orders.net_total)"}

    converted = convert_ossie_to_auto_ontology(yaml.safe_dump(ossie))

    assert "orders.net_total * 1.1" in converted
    assert "SUM((orders.net_total * 1.1))" in converted


@pytest.mark.parametrize("target", ["field", "metric"])
def test_export_rejects_an_opaque_only_expression(target: str) -> None:
    model = yaml.safe_load(_ossie_yaml())
    item = model["metrics"][0] if target == "metric" else model["datasets"][0]["fields"][-1]
    item["expression"] = {
        "nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "subtotal + 111"}]
    }
    with pytest.raises(AutoOntologyConversionError, match=f"{item['name']!r} has no usable expression"):
        convert_ossie_to_auto_ontology(yaml.safe_dump(model))


@pytest.mark.parametrize("vendor_first", [False, True])
def test_export_ignores_opaque_entries_in_fields_and_metrics(vendor_first: bool) -> None:
    model = yaml.safe_load(_ossie_yaml())
    field = model["datasets"][0]["fields"][-1]
    opaque = {"dialect": "OSSIE_SQL_2026", "expression": "subtotal + 111"}
    vendor = {"dialect": "SNOWFLAKE", "expression": "subtotal + 333"}
    field["expression"] = {"nonportable_dialects": [vendor, opaque] if vendor_first else [opaque, vendor]}
    model["metrics"][0]["expression"] = {
        "sql": "SUM(orders.net_total)",
        "nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "COUNT(*)"}],
    }

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    assert "subtotal + 333" in _manual_sql(native, "net_total")
    assert "SUM((orders.subtotal + 333))" in native["semantic_layer"]["custom_analyses"][0]["sql"]

def test_catalog_only_auto_ontology_has_no_representable_terms() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["semantic_layer"]["terms"] = []
    native["semantic_layer"]["sql_attributes"]["manual"] = []
    native["semantic_layer"]["custom_analyses"] = []

    with pytest.raises(AutoOntologyConversionError, match="no representable terms"):
        convert_auto_ontology_to_ossie(yaml.safe_dump(native))


@pytest.mark.parametrize(
    ("expression", "unit"),
    [
        ("DATEDIFF(day, order_date, CURRENT_TIMESTAMP())", "day"),
        ("DATEDIFF(hour, order_date, CURRENT_TIMESTAMP())", "hour"),
        ("TIMESTAMPDIFF(second, order_date, CURRENT_TIMESTAMP())", "second"),
        ("DATEADD(month, 1, order_date)", "month"),
    ],
)
def test_date_part_keywords_do_not_become_catalog_columns(
    expression: str,
    unit: str,
) -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    ossie["datasets"][0]["fields"].append(
        {
            "name": "order_age",
            "expression": {
                "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": expression}]
            },
        }
    )

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))
    orders = next(
        table
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        if table["name"] == "orders"
    )
    column_names = {column["name"] for column in orders["columns"]}
    attribute = next(
        item
        for item in native["semantic_layer"]["sql_attributes"]["manual"]
        if item["name"] == "order_age"
    )
    referenced = {column["id"]: column["name"] for column in orders["columns"]}

    assert unit not in column_names
    assert "order_date" in column_names
    assert unit not in {referenced.get(item) for item in attribute["sql_column_is"]}


def test_auto_ontology_sourced_catalog_is_never_widened_by_sql_identifiers() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    manual = native["semantic_layer"]["sql_attributes"]["manual"][0]
    manual["sql"] = (
        "SELECT DATEDIFF(day, order_date, CURRENT_TIMESTAMP()) + not_a_real_column "
        'AS "net_total" FROM "analytics"."public"."orders" AS "orders"'
    )
    before = {
        column["id"]
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        for column in table["columns"]
    }

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    after_columns = [
        column
        for database in restored["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        for column in table["columns"]
    ]

    assert {column["id"] for column in after_columns} == before
    assert "not_a_real_column" not in {column["name"] for column in after_columns}


@pytest.mark.parametrize("version", ["0.3.0.dev0", "0.3.0", "0.3.1", "0.3.7.dev3"])
def test_any_release_in_the_supported_series_is_accepted(version: str) -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    ossie["version"] = version

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))

    assert native["semantic_layer"]["terms"]


@pytest.mark.parametrize("version", ["0.1.9", "0.2.0", "1.0.0", "", "dev"])
def test_versions_outside_the_supported_series_are_rejected(version: str) -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    ossie["version"] = version

    with pytest.raises(AutoOntologyConversionError, match="Unsupported Ossie version"):
        convert_ossie_to_auto_ontology(yaml.safe_dump(ossie))


def test_dialect_specific_native_sql_survives_a_round_trip() -> None:
    """``TOP n`` is valid Snowflake but the default parser rejects it."""
    native = yaml.safe_load(_auto_ontology_yaml())
    manual = native["semantic_layer"]["sql_attributes"]["manual"][0]
    manual["sql"] = (
        'SELECT TOP 1 "orders"."subtotal" AS "net_total" '
        'FROM "analytics"."public"."orders" AS "orders"'
    )

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))

    assert _manual_sql(restored, "net_total") == manual["sql"]


def test_native_sql_no_dialect_can_parse_is_carried_through_verbatim() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    manual = native["semantic_layer"]["sql_attributes"]["manual"][0]
    manual["sql"] = "SELECT not ((parseable by any dialect"

    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    restored = yaml.safe_load(convert_ossie_to_auto_ontology(ossie))

    assert _manual_sql(restored, "net_total") == manual["sql"]


@pytest.mark.parametrize("legacy_vendor", ["NVIDIA_GSF", "GSF"])
def test_extensions_written_under_the_gsf_name_are_still_read(
    legacy_vendor: str,
) -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["zones"] = [{"id": "zone-emea", "name": "emea"}]
    ossie = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    legacy_ossie = ossie.replace(
        "vendor_name: NVIDIA_AUTO_ONTOLOGY", f"vendor_name: {legacy_vendor}"
    )
    assert legacy_ossie != ossie

    restored = yaml.safe_load(convert_ossie_to_auto_ontology(legacy_ossie))

    assert restored == yaml.safe_load(convert_ossie_to_auto_ontology(ossie))
    assert restored["zones"] == native["zones"]


@pytest.mark.parametrize(
    "expression",
    [
        "DATEDIFF(month, day, CURRENT_TIMESTAMP())",
        "DATEDIFF(day, order_date)",
        "LAST_DAY(day)",
        "TRUNC(day)",
        "SUM(day)",
    ],
)
def test_columns_named_like_units_survive_outside_the_unit_slot(
    expression: str,
) -> None:
    """Only the unit argument itself is treated as a keyword."""
    ossie = yaml.safe_load(_ossie_yaml())
    ossie["datasets"][0]["fields"].append(
        {
            "name": "order_age",
            "expression": {
                "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": expression}]
            },
        }
    )

    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))
    orders = next(
        table
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        if table["name"] == "orders"
    )

    assert "day" in {column["name"] for column in orders["columns"]}


def test_malformed_native_snapshot_fails_alike_in_both_paths() -> None:
    """Indexing and relationship reconciliation read the same snapshot."""
    native = yaml.safe_load(_auto_ontology_yaml())
    native["data_layer"]["databases"].append(
        deepcopy(native["data_layer"]["databases"][0])
    )

    with pytest.raises(
        AutoOntologyConversionError, match="Malformed NVIDIA_AUTO_ONTOLOGY"
    ):
        _index_native_document(native)

    with pytest.raises(
        AutoOntologyConversionError, match="Malformed NVIDIA_AUTO_ONTOLOGY"
    ):
        _reconcile_native_relationships(
            native,
            represented_table_ids=set(),
            foreign_keys=[],
            joins=[],
            semantic_fks=[],
        )


def test_expression_dialect_follows_the_auto_ontology_connection() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["data_layer"]["databases"][0]["dialect"] = "snowflake"

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    orders = next(
        dataset
        for dataset in ossie["datasets"]
        if dataset["name"] == "orders"
    )
    dialects = {
        field["name"]: field["expression"]["nonportable_dialects"][0]["dialect"]
        for field in orders["fields"]
    }

    assert dialects["net_total"] == "SNOWFLAKE"
    # A bare column reference is dialect-neutral.
    assert dialects["order_id"] == "ANSI_SQL"


def test_dialects_ossie_cannot_name_stay_ansi() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    native["data_layer"]["databases"][0]["dialect"] = "mysql"

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    orders = next(
        dataset
        for dataset in ossie["datasets"]
        if dataset["name"] == "orders"
    )
    net_total = next(
        field for field in orders["fields"] if field["name"] == "net_total"
    )

    assert net_total["expression"]["nonportable_dialects"][0]["dialect"] == "ANSI_SQL"


@pytest.mark.parametrize("datatype", sorted(_SQL_TYPE_BY_OSSIE_DATATYPE))
def test_every_mappable_datatype_survives_a_round_trip(datatype: str) -> None:
    ossie = yaml.safe_load(_ossie_yaml())
    orders = next(
        dataset
        for dataset in ossie["datasets"]
        if dataset["name"] == "orders"
    )
    next(field for field in orders["fields"] if field["name"] == "order_id")[
        "datatype"
    ] = datatype

    native = convert_ossie_to_auto_ontology(yaml.safe_dump(ossie))
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(native))
    field = next(
        item
        for dataset in restored["datasets"]
        if dataset["name"] == "orders"
        for item in dataset["fields"]
        if item["name"] == "order_id"
    )

    assert field["datatype"] == datatype


def test_the_physical_type_chosen_for_each_datatype_maps_back_to_it() -> None:
    """The two directions have to be inverses or a cycle would drift."""
    for datatype, sql_type in _SQL_TYPE_BY_OSSIE_DATATYPE.items():
        assert _ossie_datatype(sql_type) == datatype


def test_mapping_covers_the_specs_datatype_vocabulary() -> None:
    """Fail loudly if the spec grows a logical type the mapping ignores."""
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))

    assert set(schema["$defs"]["DataType"]["enum"]) == {
        *_SQL_TYPE_BY_OSSIE_DATATYPE,
        "Opaque",
    }


@pytest.mark.parametrize(
    ("sql_type", "expected"),
    [
        ("TEXT", "String"),
        ("VARCHAR(255)", "String"),
        ("NUMBER(38,0)", "Integer"),
        ("NUMBER(12,2)", "Decimal"),
        ("DECIMAL", "Decimal"),
        ("double precision", "Float"),
        ("TIMESTAMP_NTZ(9)", "DateTime"),
        ("TIMESTAMP(6) WITH TIME ZONE", "DateTimeTz"),
        ("VARIANT", "Opaque"),
        ("GEOGRAPHY", "Opaque"),
        ("", None),
        (None, None),
    ],
)
def test_physical_types_map_onto_the_ossie_vocabulary(
    sql_type: str | None,
    expected: str | None,
) -> None:
    assert _ossie_datatype(sql_type) == expected


def test_auto_ontology_column_types_reach_the_ossie_field() -> None:
    native = yaml.safe_load(_auto_ontology_yaml())
    orders = next(
        table
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        if table["name"] == "orders"
    )
    for column in orders["columns"]:
        column["type"] = "NUMBER(38,0)" if column["name"] == "order_id" else "TEXT"

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    fields = {
        field["name"]: field.get("datatype")
        for dataset in ossie["datasets"]
        if dataset["name"] == "orders"
        for field in dataset["fields"]
    }

    assert fields["order_id"] == "Integer"
    assert fields["customer_id"] == "String"
    # A computed attribute has no column, so Auto Ontology holds no type for it.
    assert fields["net_total"] is None


def test_a_live_auto_ontology_column_type_outranks_an_ossie_datatype() -> None:
    """Auto Ontology reports the physical type; Ossie only names a logical one."""
    native = yaml.safe_load(_auto_ontology_yaml())
    orders = next(
        table
        for database in native["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        if table["name"] == "orders"
    )
    next(column for column in orders["columns"] if column["name"] == "order_id")[
        "type"
    ] = "NUMBER(38,0)"

    ossie = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    next(
        field
        for dataset in ossie["datasets"]
        if dataset["name"] == "orders"
        for field in dataset["fields"]
        if field["name"] == "order_id"
    )["datatype"] = "String"

    restored = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(ossie)))
    column = next(
        column
        for database in restored["data_layer"]["databases"]
        for schema in database["schemas"]
        for table in schema["tables"]
        for column in table["columns"]
        if column["name"] == "order_id"
    )

    assert column["type"] == "NUMBER(38,0)"


def test_old_fictional_auto_ontology_root_is_rejected() -> None:
    old_shape = {
        "version": "1.0",
        "model": {"name": "sales"},
        "terms": [],
    }

    with pytest.raises(
        AutoOntologyConversionError, match="Unsupported Auto Ontology root"
    ):
        convert_auto_ontology_to_ossie(yaml.safe_dump(old_shape))


def test_model_name_override() -> None:
    result = yaml.safe_load(
        convert_auto_ontology_to_ossie(_auto_ontology_yaml(), model_name="sales")
    )
    assert result["name"] == "sales"


@pytest.mark.parametrize(
    ("source", "default_database", "expected"),
    [
        (
            "analytics.public.orders",
            None,
            {
                "database": "analytics",
                "schema": "public",
                "table": "orders",
            },
        ),
        (
            "public.orders",
            "analytics",
            {
                "database": "analytics",
                "schema": "public",
                "table": "orders",
            },
        ),
    ],
)
def test_parse_source(
    source: Any,
    default_database: str | None,
    expected: dict[str, str],
) -> None:
    assert _parse_source(source, default_database) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("order_id", "order_id"),
        ("orders.order_id", "order_id"),
        ("subtotal - discount", None),
    ],
)
def test_simple_source_column(expression: str, expected: str | None) -> None:
    assert _simple_source_column(expression, "orders", "orders") == expected


def test_cli_converts_native_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ossie_path = tmp_path / "model.yaml"
    auto_ontology_path = tmp_path / "model.auto_ontology.yaml"
    ossie_path.write_text(_ossie_yaml(), encoding="utf-8")

    main(["export", "-i", str(ossie_path), "-o", str(auto_ontology_path)])
    assert set(yaml.safe_load(auto_ontology_path.read_text(encoding="utf-8"))) == {
        "data_layer",
        "semantic_layer",
        "zones",
    }

    main(["import", "-i", str(auto_ontology_path), "--name", "sales"])
    output = yaml.safe_load(capsys.readouterr().out)
    assert output["version"] == OSSIE_VERSION
    assert output["name"] == "sales"


@pytest.mark.parametrize("wrapper", [None, [], {}, [{"name": "old", "datasets": []}]])
def test_rejects_legacy_wrapper_even_with_root_model(wrapper: Any) -> None:
    document = yaml.safe_load(_ossie_yaml())
    document["semantic_model"] = wrapper

    with pytest.raises(AutoOntologyConversionError, match="at the root"):
        convert_ossie_to_auto_ontology(yaml.safe_dump(document))


@pytest.mark.parametrize("property_name", ["dialects", "vendors"])
def test_rejects_removed_root_metadata(property_name: str) -> None:
    document = yaml.safe_load(_ossie_yaml())
    document[property_name] = []

    with pytest.raises(
        AutoOntologyConversionError, match="Unsupported Ossie root properties"
    ):
        convert_ossie_to_auto_ontology(yaml.safe_dump(document))


@pytest.mark.parametrize("reverse", [True, False])
def test_generated_analysis_uses_catalog_join(reverse: bool) -> None:
    doc = yaml.safe_load(_ossie_yaml())
    _add_field(doc, "orders", "payer")
    for table in ("orders", "customers"):
        _add_field(doc, table, "region")
    doc["relationships"] = [
        _relationship("payer", [("payer", "customer_id")]),
        _relationship("buyer", [("customer_id", "customer_id"), ("region", "region")]),
    ]
    if reverse:
        doc["relationships"].reverse()
    result = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(doc)))
    join = result["data_layer"]["joins"][0]
    assert len(join["join_columns"]) == 2
    sql = result["semantic_layer"]["custom_analyses"][0]["sql"]
    assert sql.split(" ON ")[1] == (
        '"orders"."customer_id" = "customers"."customer_id" AND '
        '"orders"."region" = "customers"."region"'
    )
    assert len(result["data_layer"]["foreign_keys"]) == 3


def test_generated_analysis_uses_first_join_on_a_tie() -> None:
    doc = yaml.safe_load(_ossie_yaml())
    _add_field(doc, "orders", "payer")
    doc["relationships"].insert(0, _relationship("payer", [("payer", "customer_id")]))
    result = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(doc)))
    join = result["data_layer"]["joins"][0]
    assert join["join_columns"] == [{"source": "payer", "target": "customer_id"}]
    sql = result["semantic_layer"]["custom_analyses"][0]["sql"]
    assert sql.split(" ON ")[1] == '"orders"."payer" = "customers"."customer_id"'
    assert len(result["data_layer"]["foreign_keys"]) == 2


@pytest.mark.parametrize("portable", [False, True])
def test_datasets_on_one_table_each_keep_their_join(portable: bool) -> None:
    doc = yaml.safe_load(_ossie_yaml())
    _add_field(doc, "orders", "payer")
    customers = next(d for d in doc["datasets"] if d["name"] == "customers")
    doc["datasets"].append({**customers, "name": "payers"})
    doc["relationships"].append(
        {**_relationship("payer", [("payer", "customer_id")]), "to": "payers"}
    )
    doc["metrics"].append(
        {
            "name": "payer_count",
            "expression": _analysis_expression("SUM(orders.amount) / COUNT(payers.customer_id)", portable),
        }
    )
    result = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(doc)))
    assert len(result["data_layer"]["joins"]) == 1
    sql = result["semantic_layer"]["custom_analyses"][-1]["sql"]
    if portable:
        assert " JOIN " not in sql
        assert "COUNT(payers.customer_id)" in sql
        assert 'AS "payers"' in sql
    else:
        assert sql.split(" ON ")[1] == '"orders"."payer" = "payers"."customer_id"'


@pytest.mark.parametrize("portable", [False, True])
def test_wider_join_keeps_the_place_of_its_table_pair(portable: bool) -> None:
    doc = yaml.safe_load(_ossie_yaml())
    for table in ("orders", "customers"):
        _add_field(doc, table, "region")
        _add_field(doc, table, "store_id")
    customers = next(d for d in doc["datasets"] if d["name"] == "customers")
    stores = {"name": "stores", "source": "analytics.public.stores"}
    stores["primary_key"] = ["store_id"]
    stores["fields"] = [f for f in customers["fields"] if f["name"] == "store_id"]
    doc["datasets"].append(stores)
    store = _relationship("store", [("store_id", "store_id")])
    doc["relationships"] = [
        _relationship("buyer", [("customer_id", "customer_id")]),
        {**store, "to": "stores"},
        {**store, "name": "home", "from": "customers", "to": "stores"},
        _relationship("wide", [("customer_id", "customer_id"), ("region", "region")]),
    ]
    expression = "SUM(orders.amount) / COUNT(customers.region) / COUNT(stores.store_id)"
    doc["metrics"] = [{"name": "ratio", "expression": _analysis_expression(expression, portable)}]
    result = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(doc)))
    sql = result["semantic_layer"]["custom_analyses"][0]["sql"]
    if portable:
        assert " JOIN " not in sql
        assert sql.count("(SELECT ") == 3
        assert "COUNT(customers.region)" in sql
        assert "COUNT(stores.store_id)" in sql
    else:
        assert '"orders"."customer_id" = "customers"."customer_id"' in sql
        assert '"customers"."store_id"' not in sql


def _tpcds() -> dict[str, Any]:
    return yaml.safe_load((SCHEMA.parents[1] / "examples" / "tpcds_semantic_model.yaml").read_text())


def _analysis(document: dict[str, Any], name: str) -> dict[str, Any]:
    return next(a for a in document["semantic_layer"]["custom_analyses"] if a["name"] == name)


@pytest.mark.parametrize("name", ["store_productivity", "customer_lifetime_value"])
def test_portable_aggregates_keep_each_table_at_its_own_grain(name: str) -> None:
    model = _tpcds()
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    analysis = _analysis(native, name)
    assert " JOIN " not in analysis["sql"]
    assert analysis["sql"].count("(SELECT ") == 2
    assert len(analysis["sql_column_is"]) == 2
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    expected = next(m for m in model["metrics"] if m["name"] == name)
    recovered = next(m for m in restored["metrics"] if m["name"] == name)
    assert recovered["expression"] == expected["expression"]
    again = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(restored)))
    assert _analysis(again, name) == analysis
    sales = next(d for d in restored["datasets"] if d["name"] == "store_sales")
    sales["source"] = "tpcds.public.archive"
    moved = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(restored)))
    assert '"tpcds"."public"."archive"' in _analysis(moved, name)["sql"]


def test_keep_native_subquery_filter_on_import() -> None:
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(_tpcds())))
    analysis = _analysis(native, "store_productivity")
    sql = analysis["sql"].replace('AS "store_sales")', 'AS "store_sales" WHERE ss_store_sk = 1)')
    assert sql != analysis["sql"]
    analysis["sql"] = sql
    restored = convert_auto_ontology_to_ossie(yaml.safe_dump(native))
    metric = next(m for m in yaml.safe_load(restored)["metrics"] if m["name"] == "store_productivity")
    assert "WHERE" in metric["expression"]["nonportable_dialects"][0]["expression"]
    assert _analysis(yaml.safe_load(convert_ossie_to_auto_ontology(restored)), "store_productivity")["sql"] == sql


@pytest.mark.parametrize("sql", [
    "SUM(orders.amount) / COUNT(DISTINCT customers.customer_id)",
    "AVG(customers.customer_id) + MAX(orders.amount) - MIN(orders.amount)",
    "SUM(orders.amount) + SUM(orders.amount) - COUNT(customers.customer_id)",
])
def test_independent_aggregates_are_stable_on_repeated_export(sql: str) -> None:
    model = yaml.safe_load(_ossie_yaml())
    model["datasets"][0]["fields"].append({"name": "amount", "expression": {"sql": "subtotal"}})
    model["metrics"][0]["expression"] = {"sql": sql}
    first = convert_ossie_to_auto_ontology(yaml.safe_dump(model))
    analysis = _analysis(yaml.safe_load(first), "revenue_per_customer")
    assert " JOIN " not in analysis["sql"]
    assert "orders.subtotal" in analysis["sql"]
    assert len(set(analysis["sql_column_is"])) == 2
    restored = convert_auto_ontology_to_ossie(first)
    assert yaml.safe_load(restored)["metrics"][0]["expression"] == {"sql": sql}
    second = convert_ossie_to_auto_ontology(restored)
    assert _analysis(yaml.safe_load(second), "revenue_per_customer") == analysis


def test_explicit_ansi_metric_keeps_its_join_over_portable_sql() -> None:
    model = yaml.safe_load(_ossie_yaml())
    model["metrics"][0]["expression"]["sql"] = "SUM(orders.amount) / COUNT(customers.customer_id)"
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    sql = _analysis(native, "revenue_per_customer")["sql"]
    assert " JOIN " in sql
    assert "COUNT(DISTINCT customers.customer_id)" in sql


def test_tpcds_aggregates_count_idle_stores_and_customers() -> None:
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(_tpcds())))

    # SQLite takes two-part names. Attach the schema and leave the SQL intact otherwise.
    def query(name: str) -> str:
        return _analysis(native, name)["sql"].replace('"tpcds"."public".', '"public".')

    productivity = query("store_productivity")
    lifetime = query("customer_lifetime_value")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            ATTACH ':memory:' AS public;
            CREATE TABLE public.store(s_store_sk INTEGER PRIMARY KEY, s_number_employees INT);
            CREATE TABLE public.customer(c_customer_sk INTEGER PRIMARY KEY);
            CREATE TABLE public.store_sales(ss_store_sk INT, ss_customer_sk INT, ss_ext_sales_price REAL);
            INSERT INTO public.store VALUES (1, 10), (2, 10);
            INSERT INTO public.customer VALUES (1), (2), (3);
            INSERT INTO public.store_sales VALUES (1, 1, 200), (2, 2, 300);
        """)
        assert db.execute(productivity).fetchone() == (25,)
        assert db.execute(lifetime).fetchone()[0] == pytest.approx(500 / 3)
        db.execute("INSERT INTO public.store_sales VALUES (1, 1, 100)")
        assert db.execute(productivity).fetchone() == (30,)
        # With ten employees, missing the idle store and double counting store 1 cancel out.
        db.execute("INSERT INTO public.store VALUES (3, 10)")
        assert db.execute(productivity).fetchone() == (20,)
        db.execute("UPDATE public.store SET s_number_employees = 5 WHERE s_store_sk = 3")
        assert db.execute(productivity).fetchone() == (24,)
        db.execute("DELETE FROM public.store_sales")
        assert db.execute(productivity).fetchone() == (None,)


def test_separate_aggregates_need_no_join_path() -> None:
    model = _tpcds()
    model["relationships"] = []
    model["metrics"] = [m for m in model["metrics"] if m["name"] == "store_productivity"]
    native = yaml.safe_load(convert_ossie_to_auto_ontology(yaml.safe_dump(model)))
    assert _analysis(native, "store_productivity")["sql"].count("(SELECT ") == 2
    restored = yaml.safe_load(convert_auto_ontology_to_ossie(yaml.safe_dump(native)))
    assert restored["metrics"][0]["expression"] == model["metrics"][0]["expression"]


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(a.x * b.y) + COUNT(b.y)",
        "SUM(a.x) + COUNT(b.y) + a.x",
        "SUM(a.x) + COUNT(b.y) + COUNT(*)",
        "SUM(a.x) + COUNT(b.y) OVER ()",
        "SUM(a.x) FILTER (WHERE a.x > 0) + COUNT(b.y)",
        "SUM(a.x) FILTER (WHERE TRUE) + COUNT(b.y)",
        "SUM(a.x) + AVG(MAX(b.y))",
        "SUM(a.x) + MEDIAN(b.y)",
        "SUM(a.x) + (SELECT COUNT(b.y) FROM b)",
        "SUM(a.x) + COUNT(a.y)",
    ],
)
def test_do_not_split_ambiguous_or_unsupported_aggregates(sql: str) -> None:
    sources = {key: _parse_source(f"db.public.{key}", None) for key in ("a", "b")}
    assert _separate_aggregates(sql, "metric", sources) is None
