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

"""End-to-end round trips through the same serialization boundary the CLI uses
(OssieSemanticModel -> YAML text -> re-parsed OssieSemanticModel), for every fixture."""

import pytest
import yaml
from ossie import OssieSemanticModel

from ossie_sigma.ossie_to_sigma import OssieToSigmaConverter
from ossie_sigma.sigma_to_ossie import SigmaToOssieConverter

from .helpers import load_fixture, normalize


FIXTURES = ["fixtureA_sigma.json", "fixtureB_sigma.json", "fixtureC_sigma.json"]


@pytest.mark.parametrize("fixture_name", FIXTURES)
def test_sigma_osi_sigma_roundtrip_through_yaml_serialization(fixture_name):
    spec = load_fixture(fixture_name)

    document = SigmaToOssieConverter().convert(spec).output
    yaml_text = document.to_ossie_yaml()

    serialized = yaml.safe_load(yaml_text)
    assert next(iter(serialized)) == "version"
    assert serialized["name"] == spec["name"]
    assert "semantic_model" not in serialized
    assert "nonportable_dialects" not in serialized
    assert "vendors" not in serialized
    reparsed_document = OssieSemanticModel.model_validate(serialized)
    reconstructed_spec = OssieToSigmaConverter().convert(reparsed_document).output

    assert normalize(reconstructed_spec) == normalize(spec)


@pytest.mark.parametrize("fixture_name", FIXTURES)
def test_osi_sigma_osi_roundtrip_preserves_portable_fields(fixture_name):
    """Sigma -> Ossie -> Sigma -> Ossie: the second Ossie document's portable
    (non-nonportable_extensions) content must match the first, even though the Sigma
    spec in between round-trips through JSON."""
    spec = load_fixture(fixture_name)

    document_1 = SigmaToOssieConverter().convert(spec).output
    spec_2 = OssieToSigmaConverter().convert(document_1).output
    document_2 = SigmaToOssieConverter().convert(spec_2).output

    def portable(document):
        return {
            "datasets": [
                (d.name, d.source, [(f.name, f.datatype) for f in d.fields or []]) for d in document.datasets
            ],
            "relationships": [
                (r.name, r.from_dataset, r.to, r.from_columns, r.to_columns) for r in document.relationships or []
            ],
            "metrics": [(m.name,) for m in document.metrics or []],
        }

    assert portable(document_1) == portable(document_2)


@pytest.mark.parametrize("expression_form", ["sql", "nonportable_dialects"])
@pytest.mark.parametrize(
    ("formula", "expected_sql", "expected_back"),
    [
        ("Median([amount])",
         'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "orders"."amount")',
         "PercentileCont([amount], 0.5)"),
        ("PercentileCont([amount], 0.9)",
         'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "orders"."amount")',
         "PercentileCont([amount], 0.9)"),
        ("PercentileDisc([amount], 0.9)",
         'PERCENTILE_DISC(0.9) WITHIN GROUP (ORDER BY "orders"."amount")',
         "PercentileDisc([amount], 0.9)"),
    ],
)
def test_percentile_metrics_round_trip_without_native_sigma_metadata(
    expression_form, formula, expected_sql, expected_back
):
    spec = {
        "kind": "data-model",
        "schemaVersion": 1,
        "name": "percentiles",
        "pages": [{
            "id": "page",
            "name": "Model",
            "elements": [{
                "id": "orders",
                "kind": "table",
                "name": "orders",
                "source": {
                    "kind": "warehouse-table",
                    "connectionId": "fixture-connection",
                    "path": ["db", "public", "orders"],
                },
                "columns": [{"id": "amount", "formula": "[amount]"}],
                "metrics": [{"id": "stat", "name": "stat", "formula": formula}],
            }],
        }],
    }
    imported = SigmaToOssieConverter().convert(spec)
    assert not imported.issues
    assert {
        d.dialect: d.expression for d in imported.output.metrics[0].expression.nonportable_dialects
    }["ANSI_SQL"] == expected_sql
    data = yaml.safe_load(imported.output.to_ossie_yaml())

    # Remove every native formula and stash: a same-vendor round trip would
    # otherwise reuse the original formula and never exercise SQL translation.
    nodes = [data, *data["datasets"], *data["datasets"][0]["fields"], *data["metrics"]]
    for node in nodes:
        node.pop("nonportable_extensions", None)
        if "expression" in node:
            sql = next(
                d["expression"] for d in node["expression"]["nonportable_dialects"] if d["dialect"] == "ANSI_SQL"
            )
            node["expression"] = (
                {"sql": sql} if expression_form == "sql"
                else {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}
            )
    document = OssieSemanticModel.from_ossie_yaml(yaml.safe_dump(data))
    exported = OssieToSigmaConverter().convert(document)
    assert not exported.issues
    element = exported.output["pages"][0]["elements"][0]
    assert [metric["formula"] for metric in element["metrics"]] == [expected_back]

    reimported = SigmaToOssieConverter().convert(exported.output)
    assert not reimported.issues
    portable_expressions = {
        d.dialect: d.expression for d in reimported.output.metrics[0].expression.nonportable_dialects
    }
    assert portable_expressions["ANSI_SQL"] == expected_sql


@pytest.mark.parametrize(
    ("sql", "formula"),
    [
        (
            'PERCENTILE_CONT(9E-1) WITHIN GROUP (ORDER BY "orders"."amount")',
            "PercentileCont([amount], 9E-1)",
        ),
        (
            'PERCENTILE_DISC(0.9) WITHIN GROUP (ORDER BY "orders"."amount" + 1e+1)',
            "PercentileDisc(([amount] + 1e+1), 0.9)",
        ),
    ],
)
def test_percentile_round_trip_preserves_scientific_notation(sql, formula):
    document = OssieSemanticModel.from_ossie_yaml(
        f"""
version: 0.3.0.dev0
name: percentiles
datasets:
  - name: orders
    source: db.public.orders
    fields:
      - name: amount
        datatype: Decimal
        expression:
          sql: amount
metrics:
  - name: stat
    expression:
      sql: {sql}
"""
    )

    exported = OssieToSigmaConverter().convert(document)
    assert not exported.issues
    element = exported.output["pages"][0]["elements"][0]
    assert [metric["formula"] for metric in element["metrics"]] == [formula]

    reimported = SigmaToOssieConverter().convert(exported.output)
    assert not reimported.issues
    expressions = {
        d.dialect: d.expression for d in reimported.output.metrics[0].expression.nonportable_dialects
    }
    assert expressions["ANSI_SQL"] == sql


def _two_pages(first: dict, second: dict) -> dict:
    """Two table elements on two pages, over `orders` and `orders_archive`."""

    def table(element_id: str, table_name: str, extra: dict) -> dict:
        return {
            "id": element_id,
            "kind": "table",
            "source": {"kind": "warehouse-table", "path": ["db", "s", table_name]},
            "columns": [{"id": f"{element_id}_amount", "name": "Amount", "formula": f"[{table_name}/amount]"}],
            "metrics": [{"id": f"{element_id}_total", "name": "total", "formula": "Sum([Amount])"}],
            **extra,
        }

    return {
        "kind": "data-model",
        "name": "two_pages",
        "schemaVersion": 1,
        "pages": [
            {"id": "p1", "name": "Page 1", "elements": [table("o1", "orders", first)]},
            {"id": "p2", "name": "Page 2", "elements": [table("o2", "orders_archive", second)]},
        ],
    }


def _ansi(expression) -> str:
    return next(d.expression for d in expression.nonportable_dialects if d.dialect == "ANSI_SQL")


@pytest.mark.parametrize("source, target", [(0, 1), (1, 0)])
def test_same_named_elements_roundtrip_with_unique_dataset_names(source, target):
    spec = _two_pages({"name": "orders"}, {"name": "orders"})
    ids = ["o1", "o2"]
    spec["pages"][source]["elements"][0]["relationships"] = [
        {
            "id": "rel",
            "name": "other",
            "targetElementId": ids[target],
            "keys": [{"sourceColumnId": f"{ids[source]}_amount", "targetColumnId": f"{ids[target]}_amount"}],
        }
    ]

    result = SigmaToOssieConverter().convert(spec)
    model = result.output
    names = ["orders", "orders_2"]
    assert [d.name for d in model.datasets] == names
    assert [m.name for m in model.metrics] == ["orders_total", "orders_2_total"]
    assert [_ansi(m.expression) for m in model.metrics] == ['SUM("orders"."Amount")', 'SUM("orders_2"."Amount")']
    relationship = model.relationships[0]
    assert (relationship.from_dataset, relationship.to) == (names[source], names[target])
    assert [(i.element_name, i.detail) for i in result.issues if i.issue_type.value == "DATASET_RENAMED"] == [
        ("orders", "Another table element uses this name. Element 'o2' was imported as 'orders_2'.")
    ]

    serialized = yaml.safe_load(model.to_ossie_yaml())
    reparsed = OssieSemanticModel.model_validate(serialized)
    assert OssieToSigmaConverter().convert(reparsed).output == spec


def test_renaming_an_aliased_dataset_in_ossie_survives_export():
    spec = _two_pages({"name": "orders"}, {"name": "orders"})
    serialized = yaml.safe_load(SigmaToOssieConverter().convert(spec).output.to_ossie_yaml())
    serialized["datasets"][1]["name"] = "archive"

    exported = OssieToSigmaConverter().convert(OssieSemanticModel.model_validate(serialized)).output
    assert [p["elements"][0]["name"] for p in exported["pages"]] == ["orders", "archive"]


def test_element_names_that_differ_only_by_case_are_kept():
    spec = _two_pages({"name": "Orders"}, {"name": "orders"})

    result = SigmaToOssieConverter().convert(spec)
    model = result.output
    assert [d.name for d in model.datasets] == ["Orders", "orders"]
    assert [_ansi(m.expression) for m in model.metrics] == ['SUM("Orders"."Amount")', 'SUM("orders"."Amount")']
    assert not [i for i in result.issues if i.issue_type.value == "DATASET_RENAMED"]
    assert OssieToSigmaConverter().convert(model).output == spec


def test_dataset_alias_skips_a_name_already_in_use():
    spec = _two_pages({"name": "orders"}, {"name": "orders"})
    spec["pages"][0]["elements"].append({**spec["pages"][0]["elements"][0], "id": "o3", "name": "orders_2", "metrics": []})
    del spec["pages"][0]["elements"][1]["metrics"]

    model = SigmaToOssieConverter().convert(spec).output
    assert [d.name for d in model.datasets] == ["orders", "orders_2", "orders_3"]
    assert OssieToSigmaConverter().convert(model).output == spec


def test_unnamed_element_whose_id_clashes_stays_unnamed_on_export():
    spec = _two_pages({"name": "o2"}, {})

    model = SigmaToOssieConverter().convert(spec).output
    assert [d.name for d in model.datasets] == ["o2", "o2_2"]
    assert OssieToSigmaConverter().convert(model).output == spec


def test_formulas_that_name_a_renamed_element_still_resolve():
    spec = _two_pages({"name": "orders"}, {"name": "orders"})
    archive = spec["pages"][1]["elements"][0]
    archive["columns"].append({"id": "double", "name": "Double", "formula": "[orders/Amount] * 2"})
    archive["metrics"][0]["formula"] = "Sum([orders/Double])"

    result = SigmaToOssieConverter().convert(spec)
    dataset = result.output.datasets[1]
    assert _ansi(dataset.fields[1].expression) == '"amount" * 2'
    assert _ansi(result.output.metrics[1].expression) == 'SUM("orders_2"."Double")'
    assert OssieToSigmaConverter().convert(result.output).output == spec


def test_metric_on_an_omitted_column_of_a_renamed_element_is_reported():
    spec = _two_pages({"name": "orders"}, {"name": "orders"})
    spec["pages"][1]["elements"][0]["metrics"][0]["formula"] = "Sum([orders/Amount])"
    serialized = yaml.safe_load(SigmaToOssieConverter().convert(spec).output.to_ossie_yaml())
    serialized["datasets"][1]["fields"][0]["expression"] = {
        "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "RANK() OVER (ORDER BY amount)"}]
    }

    result = OssieToSigmaConverter().convert(OssieSemanticModel.model_validate(serialized))
    assert "metrics" not in result.output["pages"][1]["elements"][0]
    assert [i.element_name for i in result.issues] == ["orders_2.Amount", "orders_2.total"]


def test_same_named_metrics_roundtrip_without_model_name_collisions():
    spec = load_fixture("fixtureA_sigma.json")
    orders, customers = [e for p in spec["pages"] for e in p["elements"] if e["kind"] == "table"]
    orders["metrics"] = [{"id": "sales", "name": "total", "formula": "Sum([Amount])"}]
    customers["metrics"] = [
        {"id": "buyers", "name": "total", "formula": "Count([Customer ID])"},
        {"id": "reserved", "name": "Orders_total", "formula": "Count([Customer Name])"},
    ]

    result = SigmaToOssieConverter().convert(spec)
    assert [issue.issue_type.value for issue in result.issues] == ["METRIC_RENAMED", "METRIC_RENAMED"]
    model = result.output
    assert [m.name for m in model.metrics] == ["Orders_total_2", "Customers_total", "Orders_total"]
    serialized = yaml.safe_load(model.to_ossie_yaml())
    reparsed = OssieSemanticModel.model_validate(serialized)
    assert OssieToSigmaConverter().convert(reparsed).output == spec

    serialized["metrics"][0]["name"] = "revenue"
    edited = OssieSemanticModel.model_validate(serialized)
    exported = OssieToSigmaConverter().convert(edited).output
    assert exported["pages"][0]["elements"][0]["metrics"][0]["name"] == "revenue"


@pytest.mark.parametrize(
    "collision, expected_names, edited_name",
    [
        (False, ["total"], "revenue"),
        (True, ["Orders_total", "Orders_total_2"], "revenue"),
        (True, ["Orders_total", "Orders_total_2"], "total"),
    ],
)
def test_unnamed_metric_roundtrips_and_keeps_edits(collision, expected_names, edited_name):
    spec = load_fixture("fixtureA_sigma.json")
    orders = spec["pages"][0]["elements"][0]
    orders["metrics"] = [{"id": "total", "formula": "Sum([Amount])"}]
    if collision:
        orders["metrics"].append({"id": "other", "name": "total", "formula": "Count([Order ID])"})

    model = SigmaToOssieConverter().convert(spec).output
    assert [m.name for m in model.metrics] == expected_names
    serialized = yaml.safe_load(model.to_ossie_yaml())
    reparsed = OssieSemanticModel.model_validate(serialized)
    assert OssieToSigmaConverter().convert(reparsed).output == spec

    serialized["metrics"][0]["name"] = edited_name
    edited = OssieSemanticModel.model_validate(serialized)
    exported = OssieToSigmaConverter().convert(edited).output
    orders["metrics"][0]["name"] = edited_name
    assert exported == spec


def test_editing_an_unnamed_relationship_survives_export():
    spec = load_fixture("fixtureA_sigma.json")
    relationship = spec["pages"][0]["elements"][0]["relationships"][0]
    del relationship["name"]
    model = SigmaToOssieConverter().convert(spec).output
    assert OssieToSigmaConverter().convert(model).output == spec

    serialized = yaml.safe_load(model.to_ossie_yaml())
    serialized["relationships"][0]["name"] = "buyer"
    edited = OssieSemanticModel.model_validate(serialized)
    exported = OssieToSigmaConverter().convert(edited).output
    relationship["name"] = "buyer"
    assert exported == spec


def test_metric_renamed_says_when_an_unnamed_metric_id_clashes():
    spec = load_fixture("fixtureA_sigma.json")
    orders = spec["pages"][0]["elements"][0]
    orders["metrics"] = [
        {"id": "total", "formula": "Sum([Amount])"},
        {"id": "other", "name": "total", "formula": "Count([Order ID])"},
    ]

    issues = SigmaToOssieConverter().convert(spec).issues
    assert [issue.detail for issue in issues if issue.issue_type.value == "METRIC_RENAMED"] == [
        "This unnamed metric's ID is also the name or ID of another metric. Imported as 'Orders_total' at model scope.",
        "Multiple metrics use this name. Imported as 'Orders_total_2' at model scope.",
    ]


def _three_tables(orders_relationship: dict, returns_relationship: dict) -> dict:
    """Orders and Returns, each with one relationship to Customers."""

    def table(name: str, relationships: list[dict]) -> dict:
        key = name.lower()
        return {
            "id": key,
            "kind": "table",
            "name": name,
            "source": {"kind": "warehouse-table", "path": ["DB", "S", name.upper()]},
            "columns": [{"id": f"{key}_id", "name": "Customer ID", "formula": f"[{name.upper()}/CUSTOMER_ID]"}],
            **({"relationships": relationships} if relationships else {}),
        }

    def relationship(owner: str, extra: dict) -> dict:
        keys = [{"sourceColumnId": f"{owner}_id", "targetColumnId": "customers_id"}]
        return {"id": f"{owner}_rel", "targetElementId": "customers", "keys": keys, **extra}

    return {
        "kind": "data-model",
        "name": "three_tables",
        "schemaVersion": 1,
        "pages": [
            {
                "id": "p1",
                "name": "Page 1",
                "elements": [
                    table("Customers", []),
                    table("Orders", [relationship("orders", orders_relationship)]),
                    table("Returns", [relationship("returns", returns_relationship)]),
                ],
            }
        ],
    }


def test_same_named_relationships_roundtrip_without_model_name_collisions():
    spec = _three_tables({"name": "Customers"}, {"name": "Customers"})

    result = SigmaToOssieConverter().convert(spec)
    assert [(i.issue_type.value, i.element_name, i.detail) for i in result.issues] == [
        (
            "RELATIONSHIP_RENAMED",
            f"{owner}.Customers",
            f"Multiple relationships use this name. Imported as '{owner}_Customers' at model scope.",
        )
        for owner in ("Orders", "Returns")
    ]
    assert [r.name for r in result.output.relationships] == ["Orders_Customers", "Returns_Customers"]
    serialized = yaml.safe_load(result.output.to_ossie_yaml())
    reparsed = OssieSemanticModel.model_validate(serialized)
    assert OssieToSigmaConverter().convert(reparsed).output == spec

    serialized["relationships"][0]["name"] = "buyer"
    edited = OssieSemanticModel.model_validate(serialized)
    exported = OssieToSigmaConverter().convert(edited).output
    spec["pages"][0]["elements"][1]["relationships"][0]["name"] = "buyer"
    assert exported == spec


def test_relationship_alias_skips_a_name_already_in_use():
    spec = _three_tables({"name": "Customers"}, {"name": "Customers"})
    relationships = spec["pages"][0]["elements"][1]["relationships"]
    relationships.append({**relationships[0], "id": "taken", "name": "Orders_Customers"})

    model = SigmaToOssieConverter().convert(spec).output
    assert [r.name for r in model.relationships] == [
        "Orders_Customers_2", "Orders_Customers", "Returns_Customers",
    ]
    assert OssieToSigmaConverter().convert(model).output == spec


def test_unnamed_relationship_whose_id_clashes_stays_unnamed_on_export():
    spec = _three_tables({}, {"name": "orders_rel"})

    result = SigmaToOssieConverter().convert(spec)
    assert [r.name for r in result.output.relationships] == ["Orders_orders_rel", "Returns_orders_rel"]
    assert result.issues[0].detail.startswith("This unnamed relationship's ID is also the name or ID")
    assert OssieToSigmaConverter().convert(result.output).output == spec


def test_dropped_relationship_does_not_rename_a_unique_one():
    spec = _three_tables({"name": "Customers", "keys": []}, {"name": "Customers"})

    result = SigmaToOssieConverter().convert(spec)
    assert [r.name for r in result.output.relationships] == ["Customers"]
    assert [i.issue_type.value for i in result.issues] == ["RELATIONSHIP_DROPPED"]
