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

from pathlib import Path

import pytest
import yaml
from ossie import (
    OssieDataset,
    OssieDialect,
    OssieDialectExpression,
    OssieExpression,
    OssieField,
    OssieMetric,
    OssieNonportableExtension,
    OssieSemanticModel,
    OssieVendor,
)

from ossie import OssieRelationship
from pydantic import ValidationError

from ossie_sigma.converter_issues import ConverterIssueType
from ossie_sigma.ossie_to_sigma import OssieToSigmaConverter, _stable_id
from ossie_sigma.sigma_formula import sql_to_sigma_formula
from ossie_sigma.sigma_to_ossie import SigmaToOssieConverter

from .helpers import load_fixture, normalize

EXAMPLES_DIR = Path(__file__).parent.parent.parent / "ossie" / "examples"


def test_roundtrip_fixture_a_is_byte_identical():
    spec = load_fixture("fixtureA_sigma.json")
    document = SigmaToOssieConverter().convert(spec).output
    reconstructed = OssieToSigmaConverter().convert(document).output
    assert normalize(reconstructed) == normalize(spec)


@pytest.mark.parametrize("edit", ["replace", "remove", "update_references"])
def test_export_reports_stale_element_references(edit):
    document = SigmaToOssieConverter().convert(load_fixture("fixtureA_sigma.json")).output
    orders = next(dataset for dataset in document.datasets if dataset.name == "Orders")
    if edit == "remove":
        orders.nonportable_extensions.clear()
    else:
        orders.nonportable_extensions[0].data["id"] = "newOrders"
    if edit == "update_references":
        for item in document.metrics + document.relationships:
            item.nonportable_extensions[0].data["element_id"] = "newOrders"

    result = OssieToSigmaConverter().convert(document)
    elements = [element for page in result.output["pages"] for element in page["elements"]]
    if edit == "update_references":
        assert not result.issues
        updated = next(element for element in elements if element["id"] == "newOrders")
        assert [metric["id"] for metric in updated["metrics"]] == [
            "metricTotalAmount", "metricOrderCount", "metricUnnamed",
        ]
        assert [rel["id"] for rel in updated["relationships"]] == ["relOrdersToCustomers"]
        return

    assert all(not element.get("metrics") and not element.get("relationships") for element in elements)
    assert [issue.element_name for issue in result.issues] == [
        "Total Amount", "Order Count", "metricUnnamed", "Orders.Customers",
    ]
    for issue in result.issues:
        assert issue.issue_type is ConverterIssueType.STALE_ELEMENT_REFERENCE
        assert "elemOrders" in issue.detail


def test_stale_metric_reference_does_not_affect_other_objects():
    document = SigmaToOssieConverter().convert(load_fixture("fixtureA_sigma.json")).output
    document.metrics[0].nonportable_extensions[0].data["element_id"] = "missing"

    result = OssieToSigmaConverter().convert(document)

    (issue,) = result.issues
    assert issue.issue_type is ConverterIssueType.STALE_ELEMENT_REFERENCE
    assert issue.element_name == "Total Amount"
    assert "missing" in issue.detail
    orders = next(e for e in result.output["pages"][0]["elements"] if e["id"] == "elemOrders")
    assert [metric["id"] for metric in orders["metrics"]] == ["metricOrderCount", "metricUnnamed"]
    assert [rel["id"] for rel in orders["relationships"]] == ["relOrdersToCustomers"]


def test_roundtrip_fixture_b_is_byte_identical():
    spec = load_fixture("fixtureB_sigma.json")
    document = SigmaToOssieConverter().convert(spec).output
    reconstructed = OssieToSigmaConverter().convert(document).output
    assert normalize(reconstructed) == normalize(spec)


@pytest.mark.parametrize("key", [["line_no", "order_id"], ["LINE_NO", "order_id"]])
def test_composite_primary_key_uses_field_ids_in_key_order(key):
    dataset = OssieDataset(
        name="lines", source="shop.public.lines", primary_key=key,
        fields=[
            OssieField(name="order_id", expression=_ansi("order_id")),
            OssieField(name="line_no", expression=_ansi("raw_line")),
        ],
    )
    result = OssieToSigmaConverter().convert(OssieSemanticModel(name="shop", datasets=[dataset]))
    element = result.output["pages"][0]["elements"][0]
    assert element["uniqueKeys"] == [c["id"] for c in reversed(element["columns"])]
    assert not result.issues


def _collisions(result) -> list:
    return [i for i in result.issues if i.issue_type is ConverterIssueType.FIELD_NAME_CASE_COLLISION]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name", ["masse", "maße", "MASSE"])
def test_primary_key_names_the_first_declared_case_variant(reverse, name):
    # "masse" and "maße" are equal after casefold(), so Ossie reads them as one field
    # and a key entry names the first declared, whichever spelling the entry uses.
    fields = [
        OssieField(name="line", expression=_ansi("line")),
        OssieField(name="masse", expression=_ansi("price")),
        OssieField(name="maße", expression=_ansi("tax")),
    ]
    if reverse:
        fields.reverse()
    first = "maße" if reverse else "masse"
    ds = OssieDataset(
        name="lines", source="shop.public.lines", fields=fields, primary_key=["line", name],
    )
    result = OssieToSigmaConverter().convert(OssieSemanticModel(name="shop", datasets=[ds]))
    element = result.output["pages"][0]["elements"][0]
    ids = {field.name: column["id"] for field, column in zip(fields, element["columns"])}
    assert element["uniqueKeys"] == [ids["line"], ids[first]]
    [issue] = result.issues
    assert issue.issue_type is ConverterIssueType.FIELD_NAME_CASE_COLLISION
    assert issue.element_name == "lines"
    assert f"'{name}'" in issue.detail and f"first declared, '{first}'" in issue.detail


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name", ["masse", "maße", "MASSE"])
def test_primary_key_never_rebinds_an_omitted_field(reverse, name):
    fields = [
        OssieField(name="masse", expression=OssieExpression(sql="REGEXP_REPLACE(raw_line, '-', '')")),
        OssieField(name="maße", expression=_ansi("tax")),
    ]
    if reverse:
        fields.reverse()
    dataset = OssieDataset(name="lines", source="shop.public.lines", primary_key=[name], fields=fields)
    result = OssieToSigmaConverter().convert(OssieSemanticModel(name="shop", datasets=[dataset]))
    element = result.output["pages"][0]["elements"][0]
    column, = element["columns"]
    assert len(_collisions(result)) == 1
    if reverse:
        assert element["uniqueKeys"] == [column["id"]]
    else:
        # The first declared spelling was omitted; the exported "maße" must not stand in.
        assert "uniqueKeys" not in element
        assert any(i.issue_type is ConverterIssueType.UNIQUE_KEY_COLUMN_UNRESOLVED for i in result.issues)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("key", ["masse", "maße", "MASSE"])
def test_primary_key_and_join_share_the_same_column_after_roundtrip(reverse, key):
    physical = "tax" if reverse else "price"
    fields = [
        OssieField(name="masse", expression=_ansi("price")),
        OssieField(name="maße", expression=_ansi("tax")),
    ]
    if reverse:
        fields.reverse()
    model = OssieSemanticModel(
        name="shop",
        datasets=[
            OssieDataset(name="orders", source="shop.public.orders", fields=fields, primary_key=[key]),
            OssieDataset(name="buyers", source="shop.public.buyers", fields=[
                OssieField(name="id", expression=_ansi("id")),
            ]),
        ],
        relationships=[OssieRelationship(name="buyer", from_dataset="orders", to="buyers",
                                         from_columns=[key], to_columns=["id"])],
    )
    converter = OssieToSigmaConverter()
    result = converter.convert(model)
    assert {i.element_name for i in _collisions(result)} == {"orders", "orders.buyer"}
    first = result.output
    restored = SigmaToOssieConverter().convert(first).output
    for spec in (first, converter.convert(restored).output):
        orders = spec["pages"][0]["elements"][0]
        column = next(c for c in orders["columns"] if c["formula"] == f"[orders/{physical}]")
        assert orders["uniqueKeys"] == [column["id"]]
        assert orders["relationships"][0]["keys"][0]["sourceColumnId"] == column["id"]


def test_omitted_column_does_not_shorten_a_composite_primary_key():
    dataset = OssieDataset(
        name="lines", source="shop.public.lines", primary_key=["order_id", "line_no"],
        fields=[
            OssieField(name="order_id", expression=_ansi("order_id")),
            OssieField(name="line_no", expression=OssieExpression(sql="REGEXP_REPLACE(raw_line, '-', '')")),
        ],
    )
    result = OssieToSigmaConverter().convert(OssieSemanticModel(name="shop", datasets=[dataset]))
    element = result.output["pages"][0]["elements"][0]
    assert [c["formula"] for c in element["columns"]] == ["[lines/order_id]"]
    assert "uniqueKeys" not in element
    assert [issue.issue_type for issue in result.issues] == [
        ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE,
        ConverterIssueType.UNIQUE_KEY_COLUMN_UNRESOLVED,
    ]


@pytest.mark.parametrize("second, expected", [
    ("inode-abc123/USER_UUID", ["ORGANIZATION_UUID", "USER_UUID"]),
    ("inode-abc123/UNMODELED", None),
])
def test_composite_unique_keys_are_preserved_even_when_not_portable(second, expected):
    spec = load_fixture("fixtureB_sigma.json")
    element = next(e for e in spec["pages"][0]["elements"] if e["id"] == "elemOrgUsers")
    element["uniqueKeys"] = ["colOrgUuid", second]

    result = SigmaToOssieConverter().convert(spec)
    dataset = next(d for d in result.output.datasets if d.name == "Org Users")
    assert dataset.primary_key == expected
    unresolved = [i for i in result.issues if i.issue_type == ConverterIssueType.UNIQUE_KEY_COLUMN_UNRESOLVED]
    assert [i.element_name for i in unresolved] == (["Org Users"] if expected is None else [])
    restored = OssieToSigmaConverter().convert(result.output).output
    assert normalize(restored) == normalize(spec)


def test_foreign_origin_document_synthesizes_valid_spec():
    """An Ossie document never touched by Sigma (no SIGMA nonportable_extensions) must
    still convert to a structurally valid Sigma spec, with synthesized ids and
    formulas best-effort translated from ANSI SQL."""
    document = OssieSemanticModel.model_validate(
        yaml.safe_load((EXAMPLES_DIR / "tpcds_semantic_model.yaml").read_text())
    )
    result = OssieToSigmaConverter().convert(document)
    spec = result.output

    assert spec["kind"] == "data-model"
    assert spec["pages"]
    element_names = {e["name"] for p in spec["pages"] for e in p["elements"]}
    assert "store_sales" in element_names

    store_sales = next(e for p in spec["pages"] for e in p["elements"] if e["name"] == "store_sales")
    assert all("id" in c and "formula" in c for c in store_sales["columns"])
    # Plain passthrough columns get no explicit `name` (matches Sigma's own convention).
    plain_column = next(c for c in store_sales["columns"] if c["formula"] == "[store_sales/ss_sold_date_sk]")
    assert "name" not in plain_column

    # Single-dataset metrics are attached to their owning element ...
    assert any(m["name"] == "total_sales" for m in store_sales.get("metrics", []))
    # ... while genuinely cross-dataset metrics are dropped with a recorded issue,
    # not silently discarded and not incorrectly attached to one dataset.
    issue_types = {i.issue_type for i in result.issues}
    assert ConverterIssueType.CROSS_DATASET_METRIC_DROPPED in issue_types


def test_dataset_scoped_metrics_stay_on_their_declaring_element():
    """The M2 bare-reference fixture has only dataset-scoped metrics.

    In particular, do not promote them to the model-level collection before
    export: their bare field names are valid only in the declaring dataset.
    """
    document = OssieSemanticModel.model_validate(
        yaml.safe_load(
            (EXAMPLES_DIR.parent / "compliance" / "portability" / "m2" / "m2_aggregates_bare.ossie.yaml")
            .read_text()
        )
    )

    result = OssieToSigmaConverter().convert(document)
    elements = {
        element["name"]: element
        for page in result.output["pages"]
        for element in page["elements"]
    }

    metrics = elements["sales"]["metrics"]
    assert [metric["name"] for metric in metrics] == [
        "sum_amount",
        "count_orders",
        "distinct_customers",
        "avg_amount",
        "min_amount",
        "max_amount",
    ]
    assert [metric["formula"] for metric in metrics] == [
        "Sum([amount])",
        "Count([order_id])",
        "CountDistinct([customer_id])",
        "Avg([amount])",
        "Min([amount])",
        "Max([amount])",
    ]


def test_dataset_scoped_metric_homonyms_are_scoped_by_declaring_element():
    def dataset(name: str) -> OssieDataset:
        return OssieDataset(
            name=name,
            source=f"db.public.{name}",
            fields=[OssieField(name="amount", expression=_ansi("amount"))],
            metrics=[OssieMetric(name="total", expression=_ansi("SUM(amount)"))],
        )

    result = OssieToSigmaConverter().convert(
        OssieSemanticModel(name="m", datasets=[dataset("orders"), dataset("refunds")])
    )
    elements = {
        element["name"]: element
        for page in result.output["pages"]
        for element in page["elements"]
    }

    assert elements["orders"]["metrics"][0]["name"] == "total"
    assert elements["refunds"]["metrics"][0]["name"] == "total"
    assert elements["orders"]["metrics"][0]["id"] != elements["refunds"]["metrics"][0]["id"]
    assert not result.issues


def test_same_element_metric_id_collision_is_reported_without_duplicate_export():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[OssieField(name="amount", expression=_ansi("amount"))],
                metrics=[OssieMetric(name="total", expression=_ansi("SUM(amount)"))],
            )
        ],
        metrics=[OssieMetric(name="total", expression=_ansi("MAX(orders.amount)"))],
    )

    result = OssieToSigmaConverter().convert(document)
    metrics = result.output["pages"][0]["elements"][0]["metrics"]

    assert [metric["formula"] for metric in metrics] == ["Max([amount])"]
    assert [issue.issue_type for issue in result.issues] == [ConverterIssueType.METRIC_COLLISION_DROPPED]


def test_untranslatable_dataset_scoped_metric_is_reported_and_omitted():
    expression = OssieExpression(
        nonportable_dialects=[
            OssieDialectExpression(
                dialect=OssieDialect.ANSI_SQL,
                expression="SUM(amount) OVER (PARTITION BY region)",
            )
        ]
    )
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                metrics=[OssieMetric(name="running_total", expression=expression)],
            )
        ],
    )

    result = OssieToSigmaConverter().convert(document)

    assert "metrics" not in result.output["pages"][0]["elements"][0]
    assert [issue.issue_type for issue in result.issues] == [ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE]


def test_dataset_metric_source_column_is_reported_and_omitted():
    """Do not write the invalid Sigma reference `[source/amount]`."""
    document = OssieSemanticModel(
        name="m0_sales",
        datasets=[
            OssieDataset(
                name="sales",
                source="samples.sales.orders",
                fields=[OssieField(name="amount", expression=_ansi("amount"))],
                metrics=[OssieMetric(name="total_amount", expression=OssieExpression(sql="SUM(source.amount)"))],
            )
        ],
    )

    result = OssieToSigmaConverter().convert(document)

    assert "metrics" not in result.output["pages"][0]["elements"][0]
    assert len(result.issues) == 1
    assert result.issues[0].issue_type == ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE
    assert "source.column" in result.issues[0].detail

    # A native formula takes precedence over the SQL fallback.
    metric = document.datasets[0].metrics[0]
    native = OssieDialectExpression(dialect=OssieDialect.SIGMA, expression="Sum([amount])")
    expression = OssieExpression(sql="SUM(source.amount)", nonportable_dialects=[native])
    document.datasets[0].metrics[0] = metric.model_copy(update={"expression": expression})
    result = OssieToSigmaConverter().convert(document)
    assert result.output["pages"][0]["elements"][0]["metrics"][0]["formula"] == "Sum([amount])"
    assert not result.issues


@pytest.mark.parametrize(
    "expression",
    [
        "SUM(customers.amount)",
        "SUM(missing.amount)",
        "SUM(db.customers.amount)",
        'SUM("customers"."amount")',
        "SUM(amount + customers.amount)",
    ],
)
def test_dataset_metric_from_another_dataset_is_reported_and_omitted(expression):
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[OssieField(name="amount", expression=_ansi("amount"))],
                metrics=[
                    OssieMetric(name="cust_total", expression=_ansi(expression)),
                    OssieMetric(name="local_total", expression=_ansi("SUM(amount)")),
                ],
            ),
            OssieDataset(
                name="customers",
                source="db.public.customers",
                fields=[OssieField(name="amount", expression=_ansi("amount"))],
            ),
        ],
    )

    result = OssieToSigmaConverter().convert(document)

    orders, customers = result.output["pages"][0]["elements"]
    assert [m["formula"] for m in orders["metrics"]] == ["Sum([amount])"]
    assert "metrics" not in customers
    assert [(issue.issue_type, issue.element_name) for issue in result.issues] == [
        (ConverterIssueType.CROSS_DATASET_METRIC_DROPPED, "orders.cust_total")
    ]


@pytest.mark.parametrize(
    ("formula", "expected"),
    [("Sum([amount])", ["Sum([amount])"]), (None, []), ("   ", []), (42, [])],
)
def test_dataset_metric_native_formula_overrides_source_column_sql(formula, expected):
    """A preserved Sigma formula remains authoritative over portable SQL."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[OssieField(name="amount", expression=_ansi("amount"))],
                metrics=[
                    OssieMetric(
                        name="total_amount",
                        expression=OssieExpression(sql="SUM(source.amount)"),
                        nonportable_extensions=[
                            OssieNonportableExtension(
                                vendor_name=OssieVendor.SIGMA.value,
                                data={"native": {"formula": formula}},
                            )
                        ],
                    )
                ],
            )
        ],
    )

    result = OssieToSigmaConverter().convert(document)

    metrics = result.output["pages"][0]["elements"][0].get("metrics", [])
    assert [m["formula"] for m in metrics] == expected
    if expected:
        assert not result.issues
    else:
        assert [issue.issue_type for issue in result.issues] == [ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE]


def test_dataset_metric_referencing_unbuilt_column_is_reported_and_omitted():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[
                    OssieField(name="amount", expression=_ansi("amount")),
                    OssieField(
                        name="a",
                        expression=_ansi("SUM(amount) OVER (PARTITION BY amount)"),
                    ),
                ],
                metrics=[OssieMetric(name="total_a", expression=_ansi("SUM(a)"))],
            )
        ],
    )

    result = OssieToSigmaConverter().convert(document)
    element = result.output["pages"][0]["elements"][0]

    assert [column["formula"] for column in element["columns"]] == ["[orders/amount]"]
    assert "metrics" not in element
    assert any(
        issue.issue_type is ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE
        and issue.element_name == "orders.total_a"
        for issue in result.issues
    )


def test_invalid_metric_is_pruned_before_metric_id_deduplication():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="sales",
                source="db.public.sales",
                fields=[
                    OssieField(name="amount", expression=_ansi("amount")),
                    OssieField(name="a", expression=_ansi("sales.b + 1")),
                    OssieField(name="b", expression=_ansi("sales.a + 1")),
                ],
                metrics=[OssieMetric(name="total_amount", expression=_ansi("SUM(amount)"))],
            )
        ],
        metrics=[OssieMetric(name="total_amount", expression=_ansi("SUM(sales.a)"))],
    )

    result = OssieToSigmaConverter().convert(document)
    metrics = result.output["pages"][0]["elements"][0]["metrics"]

    assert [(metric["name"], metric["formula"]) for metric in metrics] == [("total_amount", "Sum([amount])")]
    assert all(issue.issue_type is not ConverterIssueType.METRIC_COLLISION_DROPPED for issue in result.issues)


def test_ids_are_deterministic_across_repeated_conversions():
    document = OssieSemanticModel.model_validate(
        yaml.safe_load((EXAMPLES_DIR / "tpcds_semantic_model.yaml").read_text())
    )
    spec_1 = OssieToSigmaConverter().convert(document).output
    spec_2 = OssieToSigmaConverter().convert(document).output
    assert normalize(spec_1) == normalize(spec_2)


def test_synthesized_ids_are_stable_across_processes():
    """uuid5 over a fixed namespace, not hash()/uuid4 — a re-export that minted new ids
    would silently orphan every Sigma object referencing the old ones, so this pins the
    exact values rather than only asserting two in-process runs agree (PYTHONHASHSEED
    randomization would not show up in a same-process comparison)."""
    assert _stable_id("element", "store_sales") == "83ae98f0bda0511baf98cd58fd394974"
    assert _stable_id("column", "store_sales", "ss_sold_date_sk") == "48b667ffa9535d08bcc1d0a48b878a99"
    assert _stable_id("metric", "store_sales", "total_sales") == "9d4cc3056b0c5c698664c4803f12dd72"


def test_relationship_ids_are_scoped_by_owning_dataset():
    """Two unrelated relationships sharing a name, on different table pairs, must not
    collide onto the same synthesized Sigma relationship id."""
    # The SDK rejects repeated relationship names (apache/ossie#1198); build the
    # model without validation to keep the converter's id scoping covered.
    document = OssieSemanticModel.model_construct(
        name="m",
        datasets=[
            OssieDataset(name="orders", source="db.public.orders"),
            OssieDataset(name="shipments", source="db.public.shipments"),
            OssieDataset(name="customers", source="db.public.customers"),
            OssieDataset(name="carriers", source="db.public.carriers"),
        ],
        relationships=[
            OssieRelationship(
                name="Parent", **{"from": "orders"}, to="customers", from_columns=["x"], to_columns=["y"]
            ),
            OssieRelationship(
                name="Parent", **{"from": "shipments"}, to="carriers", from_columns=["x"], to_columns=["y"]
            ),
        ],
    )

    spec = OssieToSigmaConverter().convert(document).output
    rel_ids = [
        rel["id"]
        for page in spec["pages"]
        for element in page["elements"]
        for rel in element.get("relationships", [])
    ]
    assert len(rel_ids) == 2
    assert len(set(rel_ids)) == 2, "relationships with the same name on different dataset pairs must not collide"


def test_legacy_semantic_model_wrapper_is_rejected():
    with pytest.raises(ValidationError, match="semantic_model"):
        OssieSemanticModel(semantic_model=[])


def _unequal_relationship(name, from_dataset, to):
    return OssieRelationship.model_construct(
        name=name,
        from_dataset=from_dataset,
        to=to,
        from_columns=["region_id", "sub_id"],
        to_columns=["region_id"],
    )


def test_relationship_column_arity_mismatch_is_recorded_not_silently_truncated():
    """zip() truncates to the shorter array; that must be a recorded issue, not a silent
    drop of the extra key column(s)."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="orders", source="db.public.orders"),
            OssieDataset(name="regions", source="db.public.regions"),
        ],
    ).model_copy(
        update={"relationships": [_unequal_relationship("OrderRegion", "orders", "regions")]}
    )

    result = OssieToSigmaConverter().convert(document)

    issue_types = {i.issue_type for i in result.issues}
    assert ConverterIssueType.RELATIONSHIP_COLUMN_ARITY_MISMATCH in issue_types

    rel = next(
        r for p in result.output["pages"] for e in p["elements"] for r in e.get("relationships", [])
    )
    # The mismatch is still recorded rather than crashing the conversion, but only
    # one key pair can be formed from a 2-vs-1 mismatch.
    assert len(rel["keys"]) == 1


def test_relationship_arity_mismatch_element_names_are_scoped_by_owning_dataset():
    """Relationship identity is already scoped by (dataset_name, rel.name) (see
    test_relationship_ids_are_scoped_by_owning_dataset); an arity-mismatch issue's
    element_name must be scoped the same way, or two unrelated relationships sharing a
    name on different table pairs become indistinguishable in the issue list."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="orders", source="db.public.orders"),
            OssieDataset(name="customers", source="db.public.customers"),
            OssieDataset(name="shipments", source="db.public.shipments"),
            OssieDataset(name="carriers", source="db.public.carriers"),
        ],
    ).model_copy(
        update={
            "relationships": [
                _unequal_relationship("Parent", "orders", "customers"),
                _unequal_relationship("Parent", "shipments", "carriers"),
            ]
        }
    )

    result = OssieToSigmaConverter().convert(document)

    arity_issues = [
        i for i in result.issues if i.issue_type == ConverterIssueType.RELATIONSHIP_COLUMN_ARITY_MISMATCH
    ]
    assert len(arity_issues) == 2
    element_names = {i.element_name for i in arity_issues}
    assert len(element_names) == 2, "arity-mismatch issues for same-named relationships must not collide"


def test_model_level_metadata_round_trips_through_ossie_and_back():
    spec = load_fixture("fixtureA_sigma.json")
    spec.update(
        createdAt="2024-01-01T00:00:00Z",
        createdBy="user-1",
        updatedAt="2024-02-01T00:00:00Z",
        updatedBy="user-2",
        ownerId="user-1",
        url="https://app.sigmacomputing.com/data-model/11111111",
    )
    document = SigmaToOssieConverter().convert(spec).output
    reconstructed = OssieToSigmaConverter().convert(document).output
    for key in ("createdAt", "createdBy", "updatedAt", "updatedBy", "ownerId", "url"):
        assert reconstructed[key] == spec[key]


@pytest.mark.parametrize(
    ("dialect", "amount", "metric_sql"),
    [
        (OssieDialect.ANSI_SQL, "amount", "SUM(orders.amount)"),
        (OssieDialect.DATABRICKS, "`amount`", "SUM(`orders`.`amount`)"),
        (OssieDialect.SNOWFLAKE, '"amount"', 'SUM("orders"."amount")'),
        (OssieDialect.BIGQUERY, "`amount`", "SUM(`orders`.`amount`)"),
        (OssieDialect.SNOWFLAKE, '"amount"', 'SUM("customers"."public"."orders"."amount")'),
        (OssieDialect.BIGQUERY, "`amount`", "SUM(`customers.public.orders`.amount)"),
    ],
)
def test_sql_only_dialect_exports_fields_and_places_metrics(dialect, amount, metric_sql):
    def expression(sql):
        return OssieExpression(nonportable_dialects=[OssieDialectExpression(dialect=dialect, expression=sql)])

    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="customers",
                source="db.public.customers",
                fields=[OssieField(name="customer_id", expression=expression("customer_id"))],
            ),
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[
                    OssieField(name="amount", expression=expression(amount)),
                    OssieField(name="discount", expression=expression(f"{amount} * 0.9")),
                ],
            )
        ],
        metrics=[OssieMetric(name="total", expression=expression(metric_sql))],
    )
    result = OssieToSigmaConverter().convert(document)
    customers, element = result.output["pages"][0]["elements"]
    assert not customers.get("metrics")
    assert [column["formula"] for column in element["columns"]] == ["[orders/amount]", "([orders/amount] * 0.9)"]
    assert [metric["formula"] for metric in element["metrics"]] == ["Sum([amount])"]
    assert not result.issues


def test_untranslatable_expression_omits_the_column_instead_of_faking_a_formula():
    """`formula` is required on every Sigma column and the data model API validates the
    whole document before applying any of it, so a placeholder would fail the entire
    upload rather than degrade one column."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[
                    OssieField(
                        name="ok",
                        expression=OssieExpression(
                            nonportable_dialects=[OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression="amount")]
                        ),
                    ),
                    OssieField(
                        name="untranslatable",
                        expression=OssieExpression(
                            nonportable_dialects=[
                                OssieDialectExpression(
                                    dialect=OssieDialect.ANSI_SQL,
                                    expression="SUM(amount) OVER (PARTITION BY region)",
                                )
                            ]
                        ),
                    ),
                    OssieField(
                        name="no_usable_dialect",
                        expression=OssieExpression(
                            nonportable_dialects=[OssieDialectExpression(dialect=OssieDialect.MDX, expression="[Measures].[X]")]
                        ),
                    ),
                ],
            )
        ],
        metrics=[
            OssieMetric(
                name="untranslatable_metric",
                expression=OssieExpression(
                    nonportable_dialects=[
                        OssieDialectExpression(
                            dialect=OssieDialect.ANSI_SQL,
                            expression="SUM(orders.amount) OVER (PARTITION BY orders.region)",
                        )
                    ]
                ),
            )
        ],
    )

    result = OssieToSigmaConverter().convert(document)
    element = result.output["pages"][0]["elements"][0]

    assert [c["name"] for c in element["columns"]] == ["ok"]
    assert not element.get("metrics")
    assert all(c.get("formula") for c in element["columns"])
    assert (
        sum(1 for i in result.issues if i.issue_type is ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE) == 3
    )


@pytest.mark.parametrize(
    ("sql", "expected_formula"),
    [
        (
            "CASE WHEN SUM(orders.hours) > 0 THEN SUM(orders.amount) ELSE NULL END",
            "If((Sum([hours]) > 0), Sum([amount]), Null())",
        ),
        (
            "CASE WHEN SUM(orders.hours) > 0 THEN SUM(orders.amount) END",
            "If((Sum([hours]) > 0), Sum([amount]))",
        ),
        (
            "SUM(orders.amount) / NULLIF(SUM(orders.hours), 0)",
            "(Sum([amount]) / NullIf(Sum([hours]), 0))",
        ),
    ],
)
def test_null_returning_ansi_metrics_are_kept(sql, expected_formula):
    """A metric that returns NULL for some inputs (a gate or a guarded ratio) must
    reach the Sigma spec instead of being omitted as not translatable."""
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[
                    OssieField(
                        name=column,
                        expression=OssieExpression(
                            nonportable_dialects=[OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression=column)]
                        ),
                    )
                    for column in ("amount", "hours")
                ],
            )
        ],
        metrics=[
            OssieMetric(
                name="gated",
                expression=OssieExpression(
                    nonportable_dialects=[OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression=sql)]
                ),
            )
        ],
    )

    result = OssieToSigmaConverter().convert(document)
    element = result.output["pages"][0]["elements"][0]

    assert [m["formula"] for m in element.get("metrics", [])] == [expected_formula]
    assert not any(i.issue_type is ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE for i in result.issues)


@pytest.mark.parametrize("with_sibling", [False, True])
def test_authoritative_sql_exports_fields_and_places_metrics(with_sibling):
    def expression(sql):
        dialects = [OssieDialectExpression(dialect="OSSIE_SQL_2026",
                                           expression="0")] if with_sibling else None
        return OssieExpression(sql=sql, nonportable_dialects=dialects)

    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.sch.orders",
                fields=[OssieField(name="amount", expression=expression("amount * 2"))],
            )
        ],
        metrics=[OssieMetric(name="revenue", expression=expression("SUM(orders.amount)"))],
    )

    result = OssieToSigmaConverter().convert(document)
    element = result.output["pages"][0]["elements"][0]

    assert [column["formula"] for column in element["columns"]] == ["([orders/amount] * 2)"]
    assert [metric["formula"] for metric in element["metrics"]] == ["Sum([amount])"]
    assert not result.issues


@pytest.mark.parametrize("dialect", [OssieDialect.ANSI_SQL, OssieDialect.DATABRICKS])
def test_export_reports_functions_with_untranslated_options(dialect):
    def field(name, sql):
        return OssieField(name=name, expression=OssieExpression(
            nonportable_dialects=[OssieDialectExpression(dialect=dialect, expression=sql)]
        ))

    document = OssieSemanticModel(name="m", datasets=[
        OssieDataset(name="orders", source="db.sch.orders", fields=[
            field("rounded", "ROUND(amount, 2)"),
            field("left_trimmed", "LTRIM(name)"),
            field("whole_amount", "ROUND(amount)"),
            field("trimmed", "TRIM(name)"),
        ]),
    ])
    result = OssieToSigmaConverter().convert(document)
    columns = result.output["pages"][0]["elements"][0]["columns"]
    assert [column["formula"] for column in columns] == ["Round([orders/amount])", "Trim([orders/name])"]
    assert {issue.element_name for issue in result.issues
            if issue.issue_type == ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE} == {
        "orders.rounded", "orders.left_trimmed",
    }


def test_synthesized_spec_carries_a_schema_version():
    """`schemaVersion` is required by the create/update endpoints."""
    document = OssieSemanticModel.model_validate(
        yaml.safe_load((EXAMPLES_DIR / "tpcds_semantic_model.yaml").read_text())
    )
    assert OssieToSigmaConverter().convert(document).output["schemaVersion"] == 1


def test_only_numeric_datatypes_get_a_coarse_format_and_dates_never_get_kind_date():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="t",
                source="db.public.t",
                fields=[
                    OssieField(
                        name=datatype.lower(),
                        datatype=datatype,
                        expression=OssieExpression(
                            nonportable_dialects=[
                                OssieDialectExpression(
                                    dialect=OssieDialect.ANSI_SQL, expression=datatype.lower()
                                )
                            ]
                        ),
                    )
                    for datatype in (
                        "String",
                        "Integer",
                        "Decimal",
                        "Float",
                        "Boolean",
                        "Date",
                        "Time",
                        "DateTime",
                        "DateTimeTz",
                    )
                ],
            )
        ],
    )

    columns = OssieToSigmaConverter().convert(document).output["pages"][0]["elements"][0]["columns"]
    kinds = {c["formula"].strip("[]").rsplit("/", 1)[-1]: c["format"]["kind"] for c in columns if "format" in c}
    assert kinds == {
        "integer": "number",
        "decimal": "number",
        "float": "number",
    }
    # Only number columns get a format. Date columns get none, so Sigma uses its own
    # default. We must never write the format "date": Sigma does not know that name and
    # would reject the whole model.
    assert {c["formula"].strip("[]").rsplit("/", 1)[-1] for c in columns if "format" not in c} == {
        "date",
        "datetime",
        "datetimetz",
        "string",
        "boolean",
        "time",
    }
    assert all(c["format"]["kind"] != "date" for c in columns if "format" in c)


def _relationship_model(
    dim_day_key: str = "date_key",
    reverse: bool = False,
    dim_day_dialect: OssieDialect = OssieDialect.ANSI_SQL,
) -> OssieSemanticModel:
    """One fact joined to two dimensions: one on a differently named column, one on a
    column that has the same name on both sides."""

    def dataset(name: str, *fields: str, dialect: OssieDialect = OssieDialect.ANSI_SQL) -> OssieDataset:
        return OssieDataset(
            name=name,
            source=f"db.public.{name}",
            fields=[
                OssieField(
                    name=f,
                    expression=OssieExpression(
                        nonportable_dialects=[OssieDialectExpression(dialect=dialect, expression=f)]
                    ),
                )
                for f in fields
            ],
        )

    datasets = [
        dataset("dim_day", "date_key", dialect=dim_day_dialect),
        dataset("dim_day_alt", "calendar_date"),
        dataset("fact_day", "calendar_date"),
    ]
    return OssieSemanticModel(
        name="m",
        datasets=datasets[::-1] if reverse else datasets,
        relationships=[
            OssieRelationship(
                name="fact_day_to_dim_day",
                **{"from": "fact_day"},
                to="dim_day",
                from_columns=["calendar_date"],
                to_columns=[dim_day_key],
            ),
            OssieRelationship(
                name="fact_day_to_dim_day_alt",
                **{"from": "fact_day"},
                to="dim_day_alt",
                from_columns=["calendar_date"],
                to_columns=["calendar_date"],
            ),
        ],
    )


@pytest.mark.parametrize("reverse", [False, True], ids=["targets_first", "targets_last"])
def test_relationship_keys_use_the_column_id_of_each_side(reverse):
    """The target key must be a column id of the target element. Looking it up in the
    source element wrote the bare name when the names differed, and the source column's
    id when they matched; Sigma rejects both. Relationships are built after every
    element, so a target that comes later in `datasets` resolves too."""
    result = OssieToSigmaConverter().convert(_relationship_model(reverse=reverse))

    elements = {e["name"]: e for p in result.output["pages"] for e in p["elements"]}
    fact = elements["fact_day"]
    fact_column_id = fact["columns"][0]["id"]
    for relationship in fact["relationships"]:
        target = next(e for e in elements.values() if e["id"] == relationship["targetElementId"])
        [key] = relationship["keys"]
        assert key["sourceColumnId"] == fact_column_id
        assert key["targetColumnId"] == target["columns"][0]["id"]
        assert key["targetColumnId"] in {c["id"] for c in target["columns"]}
    assert not result.issues


def _aliased_field_model(ambiguous: bool = False) -> OssieSemanticModel:
    """A dimension whose field is named for an entity but whose expression is the
    warehouse column, which is what msi-to-ossie emits for a MetricFlow entity with
    an `expr`. The relationship then keys on the expression, not the field name."""

    def field(name: str, expression: str) -> OssieField:
        return OssieField(
            name=name,
            expression=OssieExpression(
                nonportable_dialects=[OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression=expression)]
            ),
        )

    dim_fields = [field("merchant_id", "merchant_1_id")]
    if ambiguous:
        dim_fields.append(field("merchant_id_again", "merchant_1_id"))
    return OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(name="dim_merchant", source="db.public.dim_merchant", fields=dim_fields),
            OssieDataset(
                name="fact_sales",
                source="db.public.fact_sales",
                fields=[field("merchant_id", "merchant_id")],
            ),
        ],
        relationships=[
            OssieRelationship(
                name="fact_sales_to_dim_merchant",
                **{"from": "fact_sales"},
                to="dim_merchant",
                from_columns=["merchant_id"],
                to_columns=["merchant_1_id"],
            )
        ],
    )


def test_relationship_field_names_ignore_case_on_both_sides():
    model = _relationship_model(dim_day_key="DATE_KEY")
    model.relationships[0].from_columns[0] = "CALENDAR_DATE"

    result = OssieToSigmaConverter().convert(model)

    target, _, fact = result.output["pages"][0]["elements"]
    [key] = fact["relationships"][0]["keys"]
    assert key["sourceColumnId"] == fact["columns"][0]["id"]
    assert key["targetColumnId"] == target["columns"][0]["id"]
    assert not result.issues


@pytest.mark.parametrize("key", ["merchant_id", "MERCHANT_ID"])
def test_relationship_field_name_precedes_another_fields_expression(key):
    model = _aliased_field_model()
    dimension, fact = model.datasets
    dimension.fields.append(OssieField(name="legacy_id", expression=_ansi(key)))
    fact.fields[0] = OssieField(name="merchant_id", expression=_ansi("buyer_id"))
    fact.fields.append(OssieField(name="former_buyer", expression=_ansi(key)))
    model.relationships[0].from_columns[0] = key
    model.relationships[0].to_columns[0] = key

    result = OssieToSigmaConverter().convert(model)

    target, source = result.output["pages"][0]["elements"]
    [key_ids] = source["relationships"][0]["keys"]
    assert key_ids["sourceColumnId"] == source["columns"][0]["id"]
    assert key_ids["targetColumnId"] == target["columns"][0]["id"]
    assert not result.issues


def _case_variant_join_model(side: str, key: str, first: OssieField, second: OssieField) -> OssieSemanticModel:
    model = _aliased_field_model()
    target, source = model.datasets
    dataset = source if side == "from" else target
    dataset.fields[:] = [first, second, OssieField(name="legacy_id", expression=_ansi(key))]
    rel = model.relationships[0]
    if side == "from":
        rel.from_columns[0] = key
    else:
        rel.to_columns[0] = key
    return model


@pytest.mark.parametrize("side", ["from", "to"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("key", ["merchant_id", "MERCHANT_ID", "Merchant_Id"])
def test_relationship_case_variants_name_the_first_declared_field(side, reverse, key):
    variants = [
        OssieField(name="merchant_id", expression=_ansi("buyer_id")),
        OssieField(name="MERCHANT_ID", expression=_ansi("seller_id")),
    ]
    if reverse:
        variants.reverse()
    model = _case_variant_join_model(side, key, *variants)

    result = OssieToSigmaConverter().convert(model)

    dim, fact = result.output["pages"][0]["elements"]
    [pair] = fact["relationships"][0]["keys"]
    element, column = (fact, "sourceColumnId") if side == "from" else (dim, "targetColumnId")
    assert pair[column] == element["columns"][0]["id"]
    [issue] = result.issues
    assert issue.issue_type is ConverterIssueType.FIELD_NAME_CASE_COLLISION
    assert issue.element_name == "fact_sales.fact_sales_to_dim_merchant"
    assert f"first declared, '{variants[0].name}'" in issue.detail


@pytest.mark.parametrize("side", ["from", "to"])
@pytest.mark.parametrize("key", ["merchant_id", "MERCHANT_ID"])
def test_relationship_never_rebinds_an_omitted_case_variant(side, key):
    model = _case_variant_join_model(
        side, key,
        OssieField(name="merchant_id", expression=OssieExpression(sql="REGEXP_REPLACE(raw_id, '-', '')")),
        OssieField(name="MERCHANT_ID", expression=_ansi("seller_id")),
    )

    result = OssieToSigmaConverter().convert(model)

    _, fact = result.output["pages"][0]["elements"]
    assert not fact.get("relationships")
    [unresolved] = [i for i in result.issues if i.issue_type is ConverterIssueType.RELATIONSHIP_COLUMN_UNRESOLVED]
    assert "'merchant_id'" in unresolved.detail and "omitted" in unresolved.detail
    assert len(_collisions(result)) == 1


@pytest.mark.parametrize("key", ["date_key", "DATE_KEY"])
def test_omitted_relationship_field_does_not_fall_back_to_an_expression(key):
    model = _relationship_model(dim_day_key=key, dim_day_dialect=OssieDialect.MDX)
    model.datasets[0].fields.append(OssieField(name="legacy_key", expression=_ansi(key)))

    result = OssieToSigmaConverter().convert(model)

    _, alternate, fact = result.output["pages"][0]["elements"]
    assert [r["targetElementId"] for r in fact["relationships"]] == [alternate["id"]]
    assert any(
        i.issue_type == ConverterIssueType.RELATIONSHIP_COLUMN_UNRESOLVED and "omitted" in i.detail
        for i in result.issues
    )


def test_relationship_key_resolves_through_a_field_expression():
    """`to_columns` naming a field's expression rather than the field still resolves."""
    result = OssieToSigmaConverter().convert(_aliased_field_model())

    elements = {e["name"]: e for p in result.output["pages"] for e in p["elements"]}
    [relationship] = elements["fact_sales"]["relationships"]
    [key] = relationship["keys"]
    assert key["targetColumnId"] == elements["dim_merchant"]["columns"][0]["id"]
    assert not result.issues


def test_ambiguous_field_expression_is_not_guessed_at():
    """Two fields sharing one expression cannot identify a column, so the fallback
    declines and the existing unresolved-column issue is reported as before."""
    result = OssieToSigmaConverter().convert(_aliased_field_model(ambiguous=True))

    unresolved = [i for i in result.issues if i.issue_type is ConverterIssueType.RELATIONSHIP_COLUMN_UNRESOLVED]
    assert len(unresolved) == 1
    assert "merchant_1_id" in unresolved[0].detail


def test_relationship_column_missing_from_its_dataset_is_reported():
    result = OssieToSigmaConverter().convert(_relationship_model(dim_day_key="no_such_column"))

    unresolved = [i for i in result.issues if i.issue_type is ConverterIssueType.RELATIONSHIP_COLUMN_UNRESOLVED]
    assert len(unresolved) == 1
    assert "no_such_column" in unresolved[0].detail
    assert "dim_day" in unresolved[0].detail


def test_relationship_to_an_omitted_column_is_dropped_and_reported():
    """A field with no usable expression gets no Sigma column. A key pointing at it can
    never resolve, so the relationship is dropped and the converter says why."""
    result = OssieToSigmaConverter().convert(_relationship_model(dim_day_dialect=OssieDialect.MDX))

    elements = {e["name"]: e for p in result.output["pages"] for e in p["elements"]}
    dim_day_id = elements["dim_day"]["id"]
    fact = elements["fact_day"]
    assert [r["targetElementId"] for r in fact["relationships"]] != []
    assert all(r["targetElementId"] != dim_day_id for r in fact["relationships"])
    unresolved = [i for i in result.issues if i.issue_type is ConverterIssueType.RELATIONSHIP_COLUMN_UNRESOLVED]
    assert len(unresolved) == 1
    assert "date_key" in unresolved[0].detail
    assert "omitted" in unresolved[0].detail


def _ansi(sql: str) -> OssieExpression:
    return OssieExpression(nonportable_dialects=[OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression=sql)])


def test_format_defaults_apply_to_numeric_and_temporal_columns_and_metrics():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="t",
                source="db.public.t",
                fields=[
                    OssieField(name=datatype.lower(), datatype=datatype, expression=_ansi(datatype.lower()))
                    for datatype in (
                        "Integer",
                        "Decimal",
                        "Float",
                        "Date",
                        "DateTime",
                        "DateTimeTz",
                        "Time",
                        "String",
                        "Boolean",
                        "Opaque",
                    )
                ],
            )
        ],
        metrics=[
            OssieMetric(name="m_untyped", expression=_ansi("SUM(t.integer)")),
            OssieMetric(name="m_decimal", datatype="Decimal", expression=_ansi("SUM(t.decimal)")),
            OssieMetric(name="m_date", datatype="Date", expression=_ansi("MAX(t.date)")),
            OssieMetric(name="m_string", datatype="String", expression=_ansi("MAX(t.string)")),
        ],
    )

    defaults = {
        "number": {"displayNullAs": "-"},
        "datetime": {"formatString": "%Y-%m-%d"},
    }
    result = OssieToSigmaConverter(format_defaults=defaults).convert(document)
    element = result.output["pages"][0]["elements"][0]

    col_formats = {c["formula"].strip("[]").split("/")[-1]: c.get("format") for c in element["columns"]}
    assert col_formats["integer"] == {"kind": "number", "displayNullAs": "-"}
    assert col_formats["decimal"] == {"kind": "number", "displayNullAs": "-"}
    assert col_formats["float"] == {"kind": "number", "displayNullAs": "-"}
    assert col_formats["date"] == {"kind": "datetime", "formatString": "%Y-%m-%d"}
    assert col_formats["datetime"] == {"kind": "datetime", "formatString": "%Y-%m-%d"}
    assert col_formats["datetimetz"] == {"kind": "datetime", "formatString": "%Y-%m-%d"}
    assert col_formats["time"] is None
    assert col_formats["string"] is None
    assert col_formats["boolean"] is None
    assert col_formats["opaque"] is None

    metric_formats = {m["name"]: m.get("format") for m in element["metrics"]}
    assert metric_formats == {
        "m_untyped": {"kind": "number", "displayNullAs": "-"},
        "m_decimal": {"kind": "number", "displayNullAs": "-"},
        "m_date": {"kind": "datetime", "formatString": "%Y-%m-%d"},
        "m_string": None,
    }
    assert any(i.issue_type is ConverterIssueType.OPAQUE_DATATYPE for i in result.issues)


def test_format_defaults_yield_to_per_field_and_per_metric_overrides():
    def sigma_ext(payload: dict) -> list[OssieNonportableExtension]:
        return [OssieNonportableExtension(vendor_name=OssieVendor.SIGMA.value, data=payload)]

    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[
                    OssieField(
                        name="custom_amount",
                        datatype="Decimal",
                        expression=_ansi("custom_amount"),
                        nonportable_extensions=sigma_ext(
                            {"format": {"kind": "number", "formatString": "#,##0.00", "currencySymbol": "$"}}
                        ),
                    ),
                    OssieField(
                        name="native_amount",
                        datatype="Integer",
                        expression=_ansi("native_amount"),
                        nonportable_extensions=sigma_ext(
                            {"native": {"format": {"kind": "number", "prefix": "€"}}}
                        ),
                    ),
                    OssieField(name="plain_qty", datatype="Integer", expression=_ansi("plain_qty")),
                    OssieField(
                        name="custom_date",
                        datatype="DateTime",
                        expression=_ansi("custom_date"),
                        nonportable_extensions=sigma_ext(
                            {"format": {"kind": "datetime", "formatString": "%b %d, %Y"}}
                        ),
                    ),
                    OssieField(name="plain_date", datatype="Date", expression=_ansi("plain_date")),
                ],
            )
        ],
        metrics=[
            OssieMetric(
                name="custom_metric",
                expression=_ansi("SUM(orders.custom_amount)"),
                nonportable_extensions=sigma_ext(
                    {
                        "explicit_name": True,
                        "native": {"format": {"kind": "number", "formatString": "#,##0"}},
                    }
                ),
            ),
            OssieMetric(name="plain_metric", expression=_ansi("SUM(orders.plain_qty)")),
        ],
    )

    defaults = {
        "number": {"displayNullAs": "-"},
        "datetime": {"formatString": "%Y-%m-%d"},
    }
    element = OssieToSigmaConverter(format_defaults=defaults).convert(document).output["pages"][0]["elements"][0]

    col_formats = {c["formula"].strip("[]").split("/")[-1]: c["format"] for c in element["columns"]}
    assert col_formats["custom_amount"] == {"kind": "number", "formatString": "#,##0.00", "currencySymbol": "$"}
    assert col_formats["native_amount"] == {"kind": "number", "prefix": "€"}
    assert col_formats["plain_qty"] == {"kind": "number", "displayNullAs": "-"}
    assert col_formats["custom_date"] == {"kind": "datetime", "formatString": "%b %d, %Y"}
    assert col_formats["plain_date"] == {"kind": "datetime", "formatString": "%Y-%m-%d"}

    metric_formats = {m["name"]: m["format"] for m in element["metrics"]}
    assert metric_formats["custom_metric"] == {"kind": "number", "formatString": "#,##0"}
    assert metric_formats["plain_metric"] == {"kind": "number", "displayNullAs": "-"}


def test_format_defaults_built_in_fallback_when_number_omitted():
    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[
                    OssieField(name="qty", datatype="Integer", expression=_ansi("qty")),
                    OssieField(name="created_at", datatype="Date", expression=_ansi("created_at")),
                ],
            )
        ],
        metrics=[OssieMetric(name="total_qty", expression=_ansi("SUM(orders.qty)"))],
    )

    element = (
        OssieToSigmaConverter(format_defaults={"datetime": {"formatString": "%Y-%m-%d"}})
        .convert(document)
        .output["pages"][0]["elements"][0]
    )
    col_formats = {c["formula"].strip("[]").split("/")[-1]: c.get("format") for c in element["columns"]}
    assert col_formats["qty"] == {"kind": "number"}
    assert col_formats["created_at"] == {"kind": "datetime", "formatString": "%Y-%m-%d"}
    assert "format" not in element["metrics"][0]


def test_format_defaults_preserve_fixture_overrides_while_filling_unformatted_metrics():
    spec = load_fixture("fixtureA_sigma.json")
    document = SigmaToOssieConverter().convert(spec).output
    reconstructed = OssieToSigmaConverter(
        format_defaults={"number": {"displayNullAs": "-"}}
    ).convert(document).output

    orders = reconstructed["pages"][0]["elements"][0]
    by_id = {c["id"]: c for c in orders["columns"]}
    # Original column formats stay untouched (no displayNullAs merge).
    assert by_id["colAmount"]["format"]["displayNullAs"] == "—"
    assert by_id["colCreatedAt"]["format"] == {"kind": "datetime", "formatString": "%Y-%m-%d"}
    # Columns without a format or datatype stay unformatted.
    assert "format" not in by_id["colOrderId"]

    metrics_by_id = {m["id"]: m for m in orders["metrics"]}
    # Preserved metric native format wins over defaults.
    assert metrics_by_id["metricTotalAmount"]["format"] == {
        "kind": "number",
        "formatString": "#,##0",
        "currencySymbol": "$",
    }
    # Metrics without a preserved format receive the number default.
    assert metrics_by_id["metricOrderCount"]["format"] == {"kind": "number", "displayNullAs": "-"}
    assert metrics_by_id["metricUnnamed"]["format"] == {"kind": "number", "displayNullAs": "-"}


@pytest.mark.parametrize(
    ("bad_defaults", "match"),
    [
        (["number"], "mapping"),
        ({"date": {"formatString": "%Y-%m-%d"}}, "Unsupported format kind"),
        ({"number": "bad"}, "must be a mapping"),
        ({"number": {"kind": "datetime"}}, "conflicting kind"),
    ],
)
def test_format_defaults_rejects_invalid_input(bad_defaults, match):
    with pytest.raises(ValueError, match=match):
        OssieToSigmaConverter(format_defaults=bad_defaults)


def test_format_defaults_allows_explicit_matching_kind_and_copies_input():
    defaults = {"number": {"kind": "number", "displayNullAs": "-"}}
    converter = OssieToSigmaConverter(format_defaults=defaults)
    defaults["number"]["displayNullAs"] = "MUTATED"

    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="t",
                source="db.public.t",
                fields=[OssieField(name="n", datatype="Integer", expression=_ansi("n"))],
            )
        ],
    )
    col = converter.convert(document).output["pages"][0]["elements"][0]["columns"][0]
    assert col["format"] == {"kind": "number", "displayNullAs": "-"}


@pytest.mark.parametrize("cardinality,native", [
    ("ManyToOne", "N:1"), ("OneToMany", "1:N"), ("OneToOne", "1:1"),
])
def test_relationship_cardinality_is_portable_and_overrides_native_stash(cardinality, native):
    spec = load_fixture("fixtureA_sigma.json")
    document = SigmaToOssieConverter().convert(spec).output
    rel = document.relationships[0]
    # The fixture's native metadata contains N:1; editing Ossie must win.
    document.relationships[0] = OssieRelationship.model_validate({
        **rel.model_dump(mode="json", by_alias=True), "cardinality": cardinality,
    })
    result = OssieToSigmaConverter().convert(document).output
    emitted = next(r for p in result["pages"] for e in p["elements"]
                   for r in e.get("relationships", []))
    original = next(r for p in spec["pages"] for e in p["elements"]
                    for r in e.get("relationships", []))
    assert emitted["relationshipType"] == native
    assert emitted["targetElementId"] == original["targetElementId"]
    assert emitted["keys"] == original["keys"]
    restored = SigmaToOssieConverter().convert(result).output.relationships[0]
    assert restored.cardinality == cardinality
    assert (restored.from_dataset, restored.to) == (rel.from_dataset, rel.to)
    assert restored.from_columns == rel.from_columns
    assert restored.to_columns == rel.to_columns


@pytest.mark.parametrize("native", ["N:N", "invalid", [], {}])
def test_unsupported_native_cardinality_does_not_become_many_to_one(native):
    spec = load_fixture("fixtureA_sigma.json")
    rel = next(r for p in spec["pages"] for e in p["elements"]
               for r in e.get("relationships", []))
    rel["relationshipType"] = native
    result = SigmaToOssieConverter().convert(spec)
    assert not result.output.relationships
    assert any(i.issue_type == ConverterIssueType.RELATIONSHIP_DROPPED
               and "cardinality" in i.detail for i in result.issues)


@pytest.mark.parametrize("cardinality,native", [
    (None, "N:1"), ("ManyToOne", "N:1"), ("OneToMany", "1:N"), ("OneToOne", "1:1"),
])
def test_fresh_relationship_exports_cardinality_and_composite_keys(cardinality, native):
    model = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0", "name": "m", "datasets": [
            {"name": name, "source": f"db.s.{name}", "fields": [
                {"name": col, "expression": {"sql": col}} for col in ["id", "tenant"]
            ]} for name in ["a", "b"]
        ], "relationships": [{"name": "r", "from": "a", "to": "b",
                              "from_columns": ["tenant", "id"], "to_columns": ["id", "tenant"],
                              **({"cardinality": cardinality} if cardinality else {})}],
    })
    spec = OssieToSigmaConverter().convert(model).output
    a, b = [e for p in spec["pages"] for e in p["elements"]]
    rel = a["relationships"][0]
    assert rel["relationshipType"] == native
    a_ids = {c["formula"]: c["id"] for c in a["columns"]}
    b_ids = {c["formula"]: c["id"] for c in b["columns"]}
    assert rel["keys"] == [
        {"sourceColumnId": a_ids["[a/tenant]"], "targetColumnId": b_ids["[b/id]"]},
        {"sourceColumnId": a_ids["[a/id]"], "targetColumnId": b_ids["[b/tenant]"]},
    ]


@pytest.mark.parametrize("cardinality,native", [
    ("ManyToOne", "N:1"), ("OneToMany", "1:N"), ("OneToOne", "1:1"),
])
def test_imported_omitted_relationship_type_survives_yaml_and_explicit_edit(cardinality, native):
    spec = load_fixture("fixtureA_sigma.json")
    original = next(r for p in spec["pages"] for e in p["elements"]
                    for r in e.get("relationships", []))
    del original["relationshipType"]
    imported = SigmaToOssieConverter().convert(spec).output
    # Exercise serialization, not only the in-memory model: absence must survive
    # without being confused with a fresh relationship's default N:1.
    serialized = yaml.safe_dump(imported.model_dump(mode="json", by_alias=True, exclude_none=True))
    document = OssieSemanticModel.model_validate(yaml.safe_load(serialized))
    assert document.relationships[0].cardinality is None
    reconstructed = OssieToSigmaConverter().convert(document).output
    assert normalize(reconstructed) == normalize(spec)
    emitted = next(r for p in reconstructed["pages"] for e in p["elements"]
                   for r in e.get("relationships", []))
    assert "relationshipType" not in emitted

    rel = document.relationships[0]
    document.relationships[0] = OssieRelationship.model_validate({
        **rel.model_dump(mode="json", by_alias=True), "cardinality": cardinality,
    })
    edited = OssieToSigmaConverter().convert(document).output
    emitted = next(r for p in edited["pages"] for e in p["elements"]
                   for r in e.get("relationships", []))
    assert emitted == {**original, "relationshipType": native}


def test_names_written_in_ossie_survive_a_sigma_extension_without_an_id():
    """Only imported objects carry an ID-based name, and those always store `id`.
    A metric or relationship whose SIGMA extension holds only `format` or
    `native` was written in Ossie, so its name is exported."""

    def sigma_ext(payload: dict) -> list[OssieNonportableExtension]:
        return [OssieNonportableExtension(vendor_name=OssieVendor.SIGMA, data=payload)]

    document = OssieSemanticModel(
        name="m",
        datasets=[
            OssieDataset(
                name="orders",
                source="db.public.orders",
                fields=[
                    OssieField(name="amount", datatype="Decimal", expression=_ansi("amount")),
                    OssieField(name="customer_id", datatype="Integer", expression=_ansi("customer_id")),
                ],
            ),
            OssieDataset(
                name="customers",
                source="db.public.customers",
                fields=[OssieField(name="id", datatype="Integer", expression=_ansi("id"))],
            ),
        ],
        relationships=[
            OssieRelationship(
                name="buyer",
                **{"from": "orders"},
                to="customers",
                from_columns=["customer_id"],
                to_columns=["id"],
                nonportable_extensions=sigma_ext({"description": "Who placed the order"}),
            )
        ],
        metrics=[
            OssieMetric(
                name="revenue",
                expression=_ansi("SUM(orders.amount)"),
                nonportable_extensions=sigma_ext({"format": {"kind": "number", "formatString": "#,##0"}}),
            )
        ],
    )

    element = OssieToSigmaConverter().convert(document).output["pages"][0]["elements"][0]
    assert [metric.get("name") for metric in element["metrics"]] == ["revenue"]
    assert [rel.get("name") for rel in element["relationships"]] == ["buyer"]


@pytest.mark.parametrize("names", [("maße", "masse"), ("masse", "maße"), ("cust", "Cust")])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("omitted", [None, 0, 1])
@pytest.mark.parametrize("portable", [False, True])
def test_metric_scopes_and_primary_key_use_the_same_declaration(names, reverse, omitted, portable):
    def expr(sql):
        return OssieExpression(sql=sql) if portable else _ansi(sql)

    fields = [OssieField(name=name, expression=expr(raw))
              for name, raw in zip(names, ("old_id", "new_id"))]
    if reverse:
        fields.reverse()
    if omitted is not None:
        fields[omitted] = OssieField(name=fields[omitted].name, expression=expr("SUM(x) OVER ()"))
    ref = names[1]
    doc = OssieSemanticModel(
        name="shop",
        datasets=[OssieDataset(
            name="orders", source="db.public.orders", fields=fields, primary_key=[ref],
            metrics=[OssieMetric(name="local", expression=expr(f"SUM({ref})"))],
        )],
        metrics=[OssieMetric(name="total", expression=expr(f"MAX(orders.{names[0].upper()})"))],
    )
    result = OssieToSigmaConverter().convert(doc)
    element = result.output["pages"][0]["elements"][0]
    assert any(
        issue.issue_type is ConverterIssueType.FIELD_NAME_CASE_COLLISION
        and issue.element_name == "orders.local"
        and f"Metric operand '{ref}'" in issue.detail
        for issue in result.issues
    )
    if omitted == 0:
        assert "uniqueKeys" not in element
        assert "metrics" not in element
        assert any(i.element_name == "orders.local" for i in result.issues)
    else:
        first = fields[0].name
        assert element["uniqueKeys"] == [element["columns"][0]["id"]]
        assert [m["formula"] for m in element["metrics"]] == [f"Max([{first}])", f"Sum([{first}])"]
        assert element["columns"][0]["formula"] == ("[orders/new_id]" if reverse else "[orders/old_id]")


def test_metric_resolution_preserves_quoted_names_and_native_formulas():
    doc = OssieSemanticModel(
        name="shop",
        datasets=[OssieDataset(
            name="orders", source="db.public.orders",
            fields=[OssieField(name="maße", expression=_ansi("old_id")),
                    OssieField(name="masse", expression=_ansi("new_id"))],
            metrics=[
                OssieMetric(name="quoted", expression=_ansi('SUM("masse")')),
                OssieMetric(name="native", expression=OssieExpression(
                    sql="SUM(masse)", nonportable_dialects=[
                        OssieDialectExpression(dialect=OssieDialect.SIGMA, expression="Sum([masse])")
                    ])),
                OssieMetric(name="both", expression=_ansi('SUM(masse) + MAX("masse")')),
            ],
        )],
    )
    element = OssieToSigmaConverter().convert(doc).output["pages"][0]["elements"][0]
    assert [m["formula"] for m in element["metrics"]] == [
        "Sum([masse])", "Sum([masse])", "(Sum([maße]) + Max([masse]))",
    ]


@pytest.mark.parametrize("operand", ["other.amount", "db.orders.amount", "source.amount"])
def test_metric_lookup_does_not_rebind_foreign_or_source_columns(operand):
    def unexpected_lookup(name):
        pytest.fail(f"Unexpected local lookup for {name} in {operand}")

    sql = f"SUM({operand})"
    assert sql_to_sigma_formula(sql, "orders", metric_field=unexpected_lookup) == sql_to_sigma_formula(sql, "orders")
