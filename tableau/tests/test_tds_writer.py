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

import xml.etree.ElementTree as ET

import pytest

from ossie.models import OssieSemanticModel, OssieField
from ossie_tableau.convert import convert_file
from ossie_tableau.losses import KNOWN_KINDS
from ossie_tableau.tds_writer import BigQueryConn, SnowflakeConn, write_tds

CONN = SnowflakeConn("acct.snowflakecomputing.com", "WH", "DB", "SCH", "R")


def _ex(dialect, e):
    return {"nonportable_dialects": [{"dialect": dialect, "expression": e}]}


def _doc():
    return OssieSemanticModel.model_validate({
        "name": "star",
        "datasets": [
            {"name": "FACT", "source": "DB.SCH.FACT", "primary_key": ["ID"], "fields": [
                {"name": "ID", "expression": _ex("SNOWFLAKE", "ID"), "datatype": "Integer"},
                {"name": "CUST", "expression": _ex("SNOWFLAKE", "CUST"), "dimension": {}, "datatype": "String", "label": "Customer"},
                {"name": "AMT", "expression": _ex("SNOWFLAKE", "AMT"), "datatype": "Decimal", "description": "Order amount"},
                {"name": "AMT2", "expression": _ex("TABLEAU", "[FACT].[AMT] * 2"), "datatype": "Decimal"},
                {"name": "WEIRD", "expression": _ex("SNOWFLAKE", "REGEXP_SUBSTR(CUST, 'x')"), "dimension": {}},
            ]},
            {"name": "DIM", "source": "DB.SCH.DIM", "primary_key": ["CUST"], "fields": [
                {"name": "CUST", "expression": _ex("SNOWFLAKE", "CUST"), "dimension": {}, "datatype": "String"},
                {"name": "REGION", "expression": _ex("SNOWFLAKE", "REGION"), "dimension": {}, "datatype": "String"},
            ]},
        ],
        "relationships": [{"name": "r", "from": "FACT", "to": "DIM", "from_columns": ["CUST"], "to_columns": ["CUST"]}],
        "metrics": [
            {"name": "total", "expression": _ex("SNOWFLAKE", "SUM(FACT.AMT)")},
            {"name": "ratio", "expression": _ex("SNOWFLAKE", "SUM(FACT.AMT) / COUNT(DISTINCT FACT.CUST)")},
            {"name": "star", "expression": _ex("SNOWFLAKE", "COUNT(*)")},
            {"name": "native", "expression": _ex("TABLEAU", "AVG([FACT].[AMT])")},
        ],
    })


@pytest.mark.unit
def test_well_formed_and_deterministic():
    a, b = write_tds(_doc(), CONN), write_tds(_doc(), CONN)
    ET.fromstring(a.xml)
    assert a.xml == b.xml


@pytest.mark.unit
def test_losses_are_classified_not_silent():
    kinds = {(l.kind, l.name) for l in write_tds(_doc(), CONN).losses}
    assert ("untranslatable_expression", "FACT.WEIRD") in kinds
    assert ("untranslatable_expression", "star") not in kinds
    assert {k for k, _ in kinds} <= KNOWN_KINDS


@pytest.mark.unit
def test_formulas_use_local_names():
    root = ET.fromstring(write_tds(_doc(), CONN).xml)
    formulas = {c.get("caption"): c.find("calculation").get("formula") for c in root.findall("column") if c.find("calculation") is not None}
    assert formulas["total"] == "SUM([AMT])"
    assert formulas["ratio"] == "SUM([AMT]) / COUNTD([CUST])"
    assert formulas["native"] == "AVG([AMT])"
    assert formulas["AMT2"] == "[AMT] * 2"
    assert formulas["star"] == "COUNT(*)"


@pytest.mark.unit
def test_fixed_point(tmp_path):
    doc = _doc()
    p = tmp_path / "x.tds"
    p.write_text(write_tds(doc, CONN).xml)
    (r,) = convert_file(p)
    d = r.document
    assert [x.name for x in d.datasets] == ["FACT", "DIM"]
    assert {f.name for f in d.datasets[0].fields} == {"ID", "CUST", "AMT", "AMT2"}
    assert [(x.from_dataset, x.to, x.from_columns, x.to_columns) for x in d.relationships] == [("FACT", "DIM", ["CUST"], ["CUST"])]
    assert d.datasets[1].primary_key == ["CUST"]
    assert d.datasets[1].unique_keys is None
    assert {m.name for m in d.metrics} == {"total", "ratio", "native", "star"}
    assert d.datasets[0].source == "DB.SCH.FACT"


@pytest.mark.unit
def test_undeclared_relationship_key_becomes_hidden_column():
    doc = OssieSemanticModel.model_validate({
        "name": "m",
        "datasets": [{"name": "F", "source": "DB.SCH.F", "fields": [{"name": "A", "expression": _ex("ANSI_SQL", "A"), "dimension": {}}]},
                     {"name": "D", "source": "DB.SCH.D", "primary_key": ["K"],
                      "fields": [{"name": "B", "expression": _ex("ANSI_SQL", "B"), "dimension": {}}]}],
        "relationships": [{"name": "r", "from": "F", "to": "D", "from_columns": ["K"], "to_columns": ["K"]}],
    })
    res = write_tds(doc, CONN)
    root = ET.fromstring(res.xml)
    assert len(list(root.iter("relationship"))) == 1
    assert [c.get("name") for c in root.iter("column") if c.get("hidden") == "true"] == ["[K]", "[K (D)]"]
    assert {"relationship_key_synthesized"} <= {l.kind for l in res.losses} <= KNOWN_KINDS | {"datatype_defaulted"}


@pytest.mark.unit
def test_qualified_sql_becomes_source_column():
    """Snowflake READ emits table.column; the Ossie field name is often a label."""
    doc = OssieSemanticModel.model_validate({
        "name": "sv",
        "datasets": [{"name": "CUSTOMERS", "source": "SUPERSTORE.AGENTS.CUSTOMERS", "primary_key": ["CUSTOMER_ID"],
                      "fields": [
                          {"name": "CUSTOMER_ID", "expression": _ex("SNOWFLAKE", "customers.CUSTOMER_ID"),
                           "dimension": {}, "datatype": "String"},
                          {"name": "CUSTOMER_ACCOUNT_NAME", "expression": _ex("SNOWFLAKE", "customers.CUSTOMER_NAME"),
                           "dimension": {}, "datatype": "String", "label": "Customer"},
                      ]}],
        "metrics": [{"name": "UNIQUE_CUSTOMERS", "expression": _ex("SNOWFLAKE", "COUNT(DISTINCT customers.CUSTOMER_ID)")}],
    })
    res = write_tds(doc, CONN)
    kinds = {l.kind for l in res.losses}
    assert "untranslatable_expression" not in kinds
    root = ET.fromstring(res.xml)
    remotes = {r.findtext("remote-name") for r in root.iter("metadata-record") if r.get("class") == "column"}
    assert remotes == {"CUSTOMER_ID", "CUSTOMER_NAME"}
    captions = {c.get("caption") or c.get("name") for c in root.findall("column")}
    assert "Customer" in captions or "CUSTOMER_ACCOUNT_NAME" in captions
    formulas = {c.get("caption"): (c.find("calculation").get("formula") if c.find("calculation") is not None else None)
                for c in root.findall("column")}
    assert formulas["UNIQUE_CUSTOMERS"] == "COUNTD([CUSTOMER_ID])"


@pytest.mark.unit
def test_metric_can_reference_another_metric():
    doc = OssieSemanticModel.model_validate({
        "name": "m",
        "datasets": [{"name": "ORDERS", "source": "SUPERSTORE.AGENTS.ORDER_LINES", "primary_key": ["ORDER_ID"],
                      "fields": [
                          {"name": "ORDER_ID", "expression": _ex("SNOWFLAKE", "orders.ORDER_ID"), "dimension": {}, "datatype": "String"},
                          {"name": "SALES_AMOUNT", "expression": _ex("SNOWFLAKE", "orders.SALES"), "datatype": "Decimal"},
                      ]}],
        "metrics": [
            {"name": "TOTAL_SALES", "expression": _ex("SNOWFLAKE", "SUM(orders.SALES)")},
            {"name": "AVERAGE_ORDER_VALUE", "expression": _ex("SNOWFLAKE", "SUM(orders.SALES) / NULLIF(orders.total_sales, 0)")},
        ],
    })
    res = write_tds(doc, CONN)
    assert "untranslatable_expression" not in {l.kind for l in res.losses}
    root = ET.fromstring(res.xml)
    formulas = {c.get("caption"): c.find("calculation").get("formula") for c in root.findall("column") if c.find("calculation") is not None}
    assert formulas["TOTAL_SALES"] == "SUM([SALES])"
    assert "TOTAL_SALES" in formulas["AVERAGE_ORDER_VALUE"] or "SALES" in formulas["AVERAGE_ORDER_VALUE"]


def _object_columns(root):
    return {c.get("caption"): c for c in root.findall("column") if c.get("datatype") == "table"}


def _ds(name, metrics=None, fields=()):
    return {"name": name, "source": f"DB.SCH.{name}", "primary_key": ["ID"], "fields": [
        {"name": "ID", "expression": {"sql": "ID"}, "datatype": "Integer"},
        {"name": "AMT", "expression": {"sql": "AMT"}, "datatype": "Decimal"}, *fields], "metrics": metrics}


def _two_datasets(a_metrics=None, b_metrics=None, metrics=None, b_fields=()):
    return OssieSemanticModel.model_validate({
        "name": "m",
        "datasets": [_ds("A", a_metrics), _ds("B", b_metrics, b_fields)],
        "relationships": [{"name": "r", "from": "A", "to": "B", "from_columns": ["ID"], "to_columns": ["ID"]}],
        "metrics": metrics})


def _count_doc(count_name, per_a="SUM(B.AMT) / AGG(A.{})"):
    return _two_datasets([{"name": count_name, "expression": {"sql": "COUNT(*)"}, "description": "rows of A"}],
                         metrics=[{"name": "per_a", "expression": {"sql": per_a.format(count_name)}}])


def _round_trip(doc, tmp_path):
    p = tmp_path / "m.tds"
    p.write_text(write_tds(doc, CONN).xml)
    return convert_file(p)[0]


def _formulas(res):
    return {c.get("caption"): c.find("calculation").get("formula") for c in ET.fromstring(res.xml).findall("column") if c.find("calculation") is not None}


@pytest.mark.unit
# AGG(dataset.metric) is the spec's form; the bare dataset.metric form is kept for documents written before it.
@pytest.mark.parametrize("per_a", ["SUM(B.AMT) / AGG(A.{})", "SUM(B.AMT) / A.{}"])
def test_dataset_count_star_is_the_object_column(tmp_path, per_a):
    res = write_tds(_count_doc("a_rows", per_a), CONN)
    assert not res.losses
    root = ET.fromstring(res.xml)
    objects = _object_columns(root)
    assert objects["A"].get("{http://www.tableausoftware.com/xml/user}ossie-name") == "a_rows"
    assert objects["A"].findtext("desc/formatted-text/run") == "rows of A"
    assert objects["B"].get("{http://www.tableausoftware.com/xml/user}ossie-name") is None
    formulas = {c.get("caption"): c.find("calculation").get("formula") for c in root.findall("column") if c.find("calculation") is not None}
    assert "a_rows" not in formulas
    assert formulas["per_a"] == f"SUM([AMT (B)]) / COUNT({objects['A'].get('name')})"

    p = tmp_path / "m.tds"
    p.write_text(res.xml)
    result = convert_file(p)[0]
    back = result.document
    metrics = {d.name: {m.name: (m.expression.nonportable_dialects[0].expression, m.description) for m in d.metrics or []} for d in back.datasets}
    assert metrics == {"A": {"a_rows": ("COUNT(*)", "rows of A")}, "B": {"B_Count": ("COUNT(*)", None)}}
    model = {m.name: m.expression.nonportable_dialects[0].expression for m in back.metrics or []}
    assert model["per_a"] == "SUM([B].[AMT]) / [A].[a_rows]"
    assert (result.stats["metrics"], result.stats["dataset_metrics"]) == (1, 2)


@pytest.mark.unit
def test_dataset_count_star_named_as_tableau_has_no_ossie_name(tmp_path):
    res = write_tds(_count_doc("A_Count"), CONN)
    assert all(c.get("{http://www.tableausoftware.com/xml/user}ossie-name") is None for c in _object_columns(ET.fromstring(res.xml)).values())
    p = tmp_path / "m.tds"
    p.write_text(res.xml)
    back = convert_file(p)[0].document
    assert [m.name for m in back.datasets[0].metrics] == ["A_Count"]


@pytest.mark.unit
def test_count_metric_names_do_not_rename_model_metrics(tmp_path):
    doc = _two_datasets(metrics=[{"name": "A_Count", "expression": {"sql": "COUNT(DISTINCT A.ID)"}}])
    back = _round_trip(doc, tmp_path).document
    assert [m.name for m in back.metrics] == ["A_Count"]
    assert [m.name for m in back.datasets[0].metrics] == ["A_Count"]


@pytest.mark.unit
def test_count_metrics_of_two_datasets_keep_the_same_name(tmp_path):
    count = [{"name": "n_rows", "expression": {"sql": "COUNT(*)"}}]
    doc = _two_datasets(count, count, [{"name": "ratio", "expression": {"sql": "AGG(B.n_rows) / AGG(A.n_rows)"}}])
    back = _round_trip(doc, tmp_path).document
    assert {d.name: [m.name for m in d.metrics] for d in back.datasets} == {"A": ["n_rows"], "B": ["n_rows"]}
    assert back.metrics[0].expression.nonportable_dialects[0].expression == "[B].[n_rows] / [A].[n_rows]"


@pytest.mark.unit
@pytest.mark.parametrize("column", ["B_Count", "B_COUNT"])
def test_count_metric_name_does_not_clash_with_a_field(tmp_path, column):
    # Fields and dataset metrics share a dataset's namespace, and identifiers are case insensitive,
    # so the count metric takes the suffix.
    doc = _two_datasets(b_fields=[{"name": "B_Count", "expression": {"sql": column}, "datatype": "Integer"}])
    back = _round_trip(doc, tmp_path).document
    b = back.datasets[1]
    assert [f.name for f in b.fields] == ["ID", "AMT", column]
    assert [m.name for m in b.metrics] == ["B_Count_2"]


@pytest.mark.unit
@pytest.mark.parametrize("doc,label", [
    # A qualified name is only that dataset's count: B's `n` is not written (cross-dataset), and A's count must not stand in for it.
    (_two_datasets([{"name": "n", "expression": {"sql": "COUNT(*)"}}], [{"name": "n", "expression": {"sql": "SUM(A.AMT)"}}],
                   [{"name": "x", "expression": {"sql": "SUM(B.AMT) / B.n"}}]), "x"),
    (_two_datasets([{"name": "n", "expression": {"sql": "COUNT(*)"}}], [{"name": "n", "expression": {"sql": "SUM(A.AMT)"}}],
                   [{"name": "x", "expression": {"sql": "SUM(B.AMT) / AGG(B.n)"}}]), "x"),
    # In a field expression a bare name is a source column, never another dataset's count.
    (_two_datasets([{"name": "row_count", "expression": {"sql": "COUNT(*)"}}],
                   b_fields=[{"name": "rc2", "expression": {"sql": "row_count * 2"}, "datatype": "Integer"}]), "B.rc2"),
    (_two_datasets([{"name": "row_count", "expression": {"sql": "COUNT(*)"}}],
                   b_fields=[{"name": "rc2", "expression": {"nonportable_dialects": [{"dialect": "TABLEAU", "expression": "[row_count] * 2"}]}, "datatype": "Integer"}]), "B.rc2"),
    # A bare name that several datasets' counts share is ambiguous.
    (_two_datasets([{"name": "row_count", "expression": {"sql": "COUNT(*)"}}], [{"name": "row_count", "expression": {"sql": "COUNT(*)"}}],
                   [{"name": "x", "expression": {"sql": "SUM(B.AMT) / row_count"}}]), "x"),
])
def test_a_count_is_never_taken_from_another_dataset(doc, label):
    res = write_tds(doc, CONN)
    assert label in {l.name for l in res.losses if l.kind == "untranslatable_expression"}
    assert not any("__tableau_internal_object_id__" in f for f in _formulas(res).values())


@pytest.mark.unit
def test_a_bare_count_name_resolves_when_one_dataset_has_it():
    doc = _two_datasets([{"name": "a_rows", "expression": {"sql": "COUNT(*)"}}], metrics=[{"name": "x", "expression": {"sql": "SUM(B.AMT) / a_rows"}}])
    res = write_tds(doc, CONN)
    assert not res.losses
    assert _formulas(res)["x"].startswith("SUM([AMT (B)]) / COUNT([__tableau_internal_object_id__].[A_")


@pytest.mark.unit
def test_dataset_metrics_that_are_not_written_are_reported():
    doc = _two_datasets([
        {"name": "n", "expression": {"sql": "COUNT(*)"}},
        {"name": "total", "expression": {"sql": "SUM(AMT)"}},
        {"name": "cross", "expression": {"sql": "SUM(B.AMT)"}},
        {"name": "bad_agg", "expression": {"sql": "AGG(B.other)"}},
    ])
    res = write_tds(doc, CONN)
    assert [(l.kind, l.name) for l in res.losses] == [
        ("dataset_metric", "A.cross"),
        ("dataset_metric", "A.bad_agg"),
    ]
    assert {l.severity for l in res.losses} == {"error"}
    assert "total" in _formulas(res)


@pytest.mark.unit
def test_dataset_scoped_metrics_write_and_roundtrip_issue_728(tmp_path):
    doc = OssieSemanticModel.model_validate({
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": "shop.public.orders",
                "primary_key": ["id"],
                "fields": [
                    {"name": "id", "expression": {"sql": "id"}, "datatype": "String"},
                    {"name": "customer_id", "expression": {"sql": "customer_id"}, "datatype": "String"},
                    {"name": "amount", "expression": {"sql": "amount"}, "datatype": "Decimal"},
                ],
                "metrics": [
                    {"name": "order_count", "expression": {"sql": "COUNT(*)"}},
                    {"name": "revenue", "expression": {"sql": "SUM(amount)"}},
                    {"name": "avg_order_value", "expression": {"sql": "SUM(amount) / NULLIF(COUNT(id), 0)"}},
                    {"name": "order_count_2", "expression": {"sql": "COUNT(*)"}},
                ],
            },
            {
                "name": "customers",
                "source": "shop.public.customers",
                "primary_key": ["id"],
                "fields": [
                    {"name": "id", "expression": {"sql": "id"}, "datatype": "String"},
                    {"name": "region", "expression": {"sql": "region"}, "datatype": "String"},
                ],
                "metrics": [
                    {"name": "customer_count", "expression": {"sql": "COUNT(DISTINCT id)"}},
                ],
            },
        ],
        "relationships": [
            {"name": "orders_customers", "from": "orders", "to": "customers", "from_columns": ["customer_id"], "to_columns": ["id"]},
        ],
        "metrics": [
            {"name": "revenue_per_customer", "expression": {"sql": "AGG(orders.revenue) / AGG(customers.customer_count)"}},
        ],
    })
    res = write_tds(doc, CONN)
    assert not res.losses
    root = ET.fromstring(res.xml)
    objects = _object_columns(root)
    assert objects["orders"].get("{http://www.tableausoftware.com/xml/user}ossie-name") == "order_count"
    formulas = _formulas(res)
    assert formulas["revenue"] == "SUM([amount])"
    assert formulas["avg_order_value"] == "SUM([amount]) / IF COUNT([id]) = 0 THEN NULL ELSE COUNT([id]) END"
    assert formulas["order_count_2"] == f"COUNT({objects['orders'].get('name')})"
    assert formulas["customer_count"] == "COUNTD([id (customers)])"
    rev_col = next(c for c in root.findall("column") if c.get("caption") == "revenue")
    cust_col = next(c for c in root.findall("column") if c.get("caption") == "customer_count")
    assert rev_col.get("{http://www.tableausoftware.com/xml/user}ossie-dataset") == "orders"
    assert cust_col.get("{http://www.tableausoftware.com/xml/user}ossie-dataset") == "customers"
    assert formulas["revenue_per_customer"] == f"{rev_col.get('name')} / {cust_col.get('name')}"

    p = tmp_path / "shop.tds"
    p.write_text(res.xml)
    back = convert_file(p)[0].document
    ds_metric_names = {d.name: sorted(m.name for m in d.metrics or []) for d in back.datasets}
    assert ds_metric_names == {
        "orders": ["avg_order_value", "order_count", "order_count_2", "revenue"],
        "customers": ["customer_count", "customers_Count"],
    }
    assert [m.name for m in back.metrics or []] == ["revenue_per_customer"]
    model_metric = back.metrics[0].expression.nonportable_dialects
    assert model_metric[0].expression == "[orders].[revenue] / [customers].[customer_count]"
    # A model metric evaluates a dataset metric with AGG(dataset.metric), never by its bare name (spec rule 6).
    assert model_metric[1].expression == 'AGG("orders"."revenue") / AGG("customers"."customer_count")'


@pytest.mark.unit
def test_colliding_dataset_metric_names_roundtrip(tmp_path):
    doc = _two_datasets(
        a_metrics=[{"name": "total", "expression": {"sql": "SUM(AMT)"}}],
        b_metrics=[{"name": "total", "expression": {"sql": "SUM(AMT)"}}],
        metrics=[{"name": "diff", "expression": {"sql": "AGG(A.total) - AGG(B.total)"}}],
    )
    res = write_tds(doc, CONN)
    assert not res.losses
    root = ET.fromstring(res.xml)
    ds_cols = [c for c in root.findall("column") if c.get("{http://www.tableausoftware.com/xml/user}ossie-dataset")]
    assert sorted((c.get("caption"), c.get("{http://www.tableausoftware.com/xml/user}ossie-dataset"), c.get("{http://www.tableausoftware.com/xml/user}ossie-name")) for c in ds_cols) == [
        ("total (A)", "A", "total"),
        ("total (B)", "B", "total"),
    ]
    back = _round_trip(doc, tmp_path).document
    assert {d.name: sorted(m.name for m in d.metrics or []) for d in back.datasets} == {
        "A": ["A_Count", "total"],
        "B": ["B_Count", "total"],
    }
    assert back.metrics[0].expression.nonportable_dialects[0].expression == "[A].[total] - [B].[total]"


@pytest.mark.unit
def test_dataset_metric_tableau_dialect_and_same_dataset_dep(tmp_path):
    doc = _two_datasets(
        a_metrics=[
            {"name": "revenue", "expression": _ex("TABLEAU", "SUM([AMT])")},
            {"name": "avg_amt", "expression": _ex("TABLEAU", "[revenue] / COUNT([ID])")},
        ],
    )
    res = write_tds(doc, CONN)
    assert not res.losses
    root = ET.fromstring(res.xml)
    formulas = _formulas(res)
    assert formulas["revenue"] == "SUM([AMT])"
    rev_col = next(c for c in root.findall("column") if c.get("caption") == "revenue")
    assert formulas["avg_amt"] == f"{rev_col.get('name')} / COUNT([ID])"

    # The TABLEAU form keeps the reference. SQL cannot name another metric of the dataset (spec rules 1 and 7), so it is inlined.
    back = _round_trip(doc, tmp_path).document
    avg = next(m for m in back.datasets[0].metrics if m.name == "avg_amt")
    assert [e.expression for e in avg.expression.nonportable_dialects] == ["[A].[revenue] / COUNT([A].[ID])", "(SUM((AMT))) / COUNT((ID))"]


@pytest.mark.unit
def test_non_identifier_dataset_name_keeps_metric_scoped(tmp_path):
    doc = OssieSemanticModel.model_validate({
        "name": "shop",
        "datasets": [
            {
                "name": "order items",
                "source": "DB.SCH.ORDER_ITEMS",
                "fields": [{"name": "amount", "expression": {"sql": "amount"}, "datatype": "Decimal"}],
                "metrics": [{"name": "revenue", "expression": {"sql": "SUM(amount)"}}],
            },
            {
                "name": "order_items",
                "source": "DB.SCH.ORDER_ITEMS_ALT",
                "fields": [{"name": "amount", "expression": {"sql": "amount"}, "datatype": "Decimal"}],
                "metrics": [{"name": "alt_revenue", "expression": {"sql": "SUM(amount)"}}],
            },
        ],
    })
    res = write_tds(doc, CONN)
    assert not res.losses
    back = _round_trip(doc, tmp_path).document
    assert not (back.metrics or [])
    by_ds = {d.name: sorted(m.name for m in d.metrics or []) for d in back.datasets}
    assert by_ds == {
        "order_items": ["order_items_Count", "revenue"],
        "order_items_acct_snowflakecomputing_com": ["alt_revenue", "order_items_Count"],
    }


@pytest.mark.unit
def test_dataset_metric_tableau_dialect_independent_of_declaration_order(tmp_path):
    doc = _two_datasets(
        a_metrics=[
            {"name": "avg_amt", "expression": _ex("TABLEAU", "[revenue] / COUNT([ID])")},
            {"name": "revenue", "expression": _ex("TABLEAU", "SUM([AMT])")},
        ],
    )
    res = write_tds(doc, CONN)
    assert not res.losses
    root = ET.fromstring(res.xml)
    formulas = _formulas(res)
    rev_col = next(c for c in root.findall("column") if c.get("caption") == "revenue")
    assert formulas["revenue"] == "SUM([AMT])"
    assert formulas["avg_amt"] == f"{rev_col.get('name')} / COUNT([ID])"
    back = _round_trip(doc, tmp_path).document
    assert sorted(m.name for m in back.datasets[0].metrics or []) == ["A_Count", "avg_amt", "revenue"]


@pytest.mark.unit
def test_model_metric_references_a_count_column_with_agg(tmp_path):
    doc = _two_datasets([{"name": "n", "expression": {"sql": "COUNT(*)"}}], metrics=[{"name": "x", "expression": {"sql": "SUM(B.AMT) / AGG(A.n)"}}])
    back = _round_trip(doc, tmp_path).document
    assert back.metrics[0].expression.nonportable_dialects[1].expression == 'SUM((B.AMT)) / AGG(A."n")'


@pytest.mark.unit
@pytest.mark.parametrize("sql", [
    "AGG(revenue) / NULLIF(COUNT(ID), 0)",
    "AGG(A.revenue)",
    "revenue / NULLIF(COUNT(ID), 0)",
    # A measure of the source, not the dataset's own `revenue`.
    "AGG(source.revenue)",
])
def test_dataset_metric_sql_cannot_use_another_metric(sql):
    # A dataset-scoped metric reads declared fields, and calls AGG only as AGG(source.measure) (spec rules 1 and 7).
    res = write_tds(_two_datasets([{"name": "revenue", "expression": {"sql": "SUM(AMT)"}}, {"name": "x", "expression": {"sql": sql}}]), CONN)
    assert [(l.kind, l.name) for l in res.losses] == [("untranslatable_expression", "A.x")]
    assert _formulas(res) == {"revenue": "SUM([AMT])"}


@pytest.mark.unit
def test_dataset_metric_source_column_is_not_a_field_of_that_name():
    # Field `gross` reads column NET, so `source.gross` is column GROSS, which field `total` reads.
    doc = _two_datasets([{"name": "a", "expression": {"sql": "SUM(source.gross)"}}, {"name": "b", "expression": {"sql": "SUM(gross)"}}])
    fields = doc.datasets[0].fields
    fields += [
        OssieField.model_validate({"name": "gross", "expression": {"sql": "NET"}, "datatype": "Decimal"}),
        OssieField.model_validate({"name": "total", "expression": {"sql": "GROSS"}, "datatype": "Decimal"}),
    ]
    res = write_tds(doc, CONN)
    assert {l.kind for l in res.losses} <= {"field_renamed"}
    assert _formulas(res) == {"a": "SUM([GROSS])", "b": "SUM([NET])"}


_CUMULATIVE = """SUM(orders.total_sales) OVER (
        PARTITION BY EXCLUDING orders.order_date
        ORDER BY orders.order_date
        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
      )"""
_MOVING = """AVG(orders.total_sales) OVER (
        PARTITION BY EXCLUDING orders.order_date
        ORDER BY orders.order_date
        ROWS BETWEEN 6 PRECEDING AND CURRENT ROW
      )"""
_LAG = """orders.total_profit - LAG(orders.total_profit) OVER (
        PARTITION BY EXCLUDING orders.order_month
        ORDER BY orders.order_month
      )"""


def _window_doc():
    return OssieSemanticModel.model_validate({
        "name": "w",
        "datasets": [{"name": "ORDERS", "source": "SUPERSTORE.AGENTS.ORDER_LINES", "primary_key": ["ORDER_ID"],
                      "fields": [
                          {"name": "ORDER_ID", "expression": _ex("SNOWFLAKE", "orders.ORDER_ID"), "dimension": {}, "datatype": "String"},
                          {"name": "SALES_AMOUNT", "expression": _ex("SNOWFLAKE", "orders.SALES"), "datatype": "Decimal"},
                          {"name": "PROFIT_AMOUNT", "expression": _ex("SNOWFLAKE", "orders.PROFIT"), "datatype": "Decimal"},
                      ]}],
        "metrics": [
            {"name": "TOTAL_SALES", "expression": _ex("SNOWFLAKE", "SUM(orders.SALES)")},
            {"name": "TOTAL_PROFIT", "expression": _ex("SNOWFLAKE", "SUM(orders.PROFIT)")},
            {"name": "CUMULATIVE_SALES", "expression": _ex("SNOWFLAKE", _CUMULATIVE)},
            {"name": "MOVING_AVG_SALES_7D", "expression": _ex("SNOWFLAKE", _MOVING)},
            {"name": "PROFIT_VS_PREVIOUS_MONTH", "expression": _ex("SNOWFLAKE", _LAG)},
        ],
    })


@pytest.mark.unit
def test_excluding_window_to_tableau_shapes():
    from ossie_tableau.tds_writer import _excluding_window_to_tableau
    resolve = lambda ident: "[" + ident.rsplit(".", 1)[-1].upper() + "]"
    assert _excluding_window_to_tableau(_CUMULATIVE, resolve) == "RUNNING_SUM([TOTAL_SALES])"
    assert _excluding_window_to_tableau(_MOVING, resolve) == "WINDOW_AVG([TOTAL_SALES], -6, 0)"
    assert _excluding_window_to_tableau(_LAG, resolve) == "[TOTAL_PROFIT] - LOOKUP([TOTAL_PROFIT], -1)"
    assert _excluding_window_to_tableau("SUM(a) OVER (ORDER BY b)", resolve) is None


@pytest.mark.unit
def test_excluding_windows_write_as_table_calcs():
    res = write_tds(_window_doc(), CONN)
    kinds = {l.kind for l in res.losses}
    assert "untranslatable_expression" not in kinds
    assert "table_calc_translated" in kinds
    root = ET.fromstring(res.xml)
    formulas = {c.get("caption"): c.find("calculation").get("formula")
                for c in root.findall("column") if c.find("calculation") is not None}
    assert formulas["CUMULATIVE_SALES"].startswith("RUNNING_SUM(")
    assert formulas["MOVING_AVG_SALES_7D"].startswith("WINDOW_AVG(")
    assert "LOOKUP(" in formulas["PROFIT_VS_PREVIOUS_MONTH"]


@pytest.mark.unit
def test_excluding_windows_roundtrip_keep_all_metrics(tmp_path):
    res = write_tds(_window_doc(), CONN)
    path = tmp_path / "w.tds"
    path.write_text(res.xml)
    back = convert_file(path)[0]
    names = {m.name for m in (back.document.metrics or [])}
    assert {"TOTAL_SALES", "TOTAL_PROFIT", "CUMULATIVE_SALES", "MOVING_AVG_SALES_7D", "PROFIT_VS_PREVIOUS_MONTH"} <= names
    assert {l.kind for l in back.losses} & {"untranslatable_expression", "row_level_calc", "table_calc", "aggregate_over_expression"} == set()


@pytest.mark.unit
def test_composed_metric_roundtrip_is_not_row_level(tmp_path):
    doc = OssieSemanticModel.model_validate({
        "name": "m",
        "datasets": [{"name": "ORDERS", "source": "SUPERSTORE.AGENTS.ORDER_LINES", "primary_key": ["ORDER_ID"],
                      "fields": [
                          {"name": "ORDER_ID", "expression": _ex("SNOWFLAKE", "orders.ORDER_ID"), "dimension": {}, "datatype": "String"},
                          {"name": "SALES_AMOUNT", "expression": _ex("SNOWFLAKE", "orders.SALES"), "datatype": "Decimal"},
                      ]}],
        "metrics": [
            {"name": "TOTAL_SALES", "expression": _ex("SNOWFLAKE", "SUM(orders.SALES)")},
            {"name": "AVERAGE_ORDER_VALUE", "expression": _ex("SNOWFLAKE", "SUM(orders.SALES) / NULLIF(orders.total_sales, 0)")},
        ],
    })
    res = write_tds(doc, CONN)
    path = tmp_path / "m.tds"
    path.write_text(res.xml)
    back = convert_file(path)[0]
    names = {m.name for m in (back.document.metrics or [])}
    assert "TOTAL_SALES" in names and "AVERAGE_ORDER_VALUE" in names
    assert "row_level_calc" not in {l.kind for l in back.losses}


@pytest.mark.unit
def test_sql_only_field_becomes_tableau_calc():
    doc = _doc()
    doc.datasets[0].fields.append(OssieField.model_validate(
        {"name": "UP", "datatype": "String", "dimension": {}, "expression": _ex("SNOWFLAKE", "UPPER(CUST)")}))
    r = write_tds(doc, CONN)
    assert ("untranslatable_expression", "FACT.UP") not in {(l.kind, l.name) for l in r.losses}
    root = ET.fromstring(r.xml)
    formulas = {c.get("caption"): c.find("calculation").get("formula") for c in root.findall("column") if c.find("calculation") is not None}
    assert formulas["UP"] == "UPPER([CUST])"


@pytest.mark.unit
@pytest.mark.parametrize("src,out", [
    ("(SELECT * FROM t WHERE id IN (1,2))", "SELECT * FROM t WHERE id IN (1,2)"),
    ("((SELECT 1))", "(SELECT 1)"),
    ("(SELECT 1) UNION (SELECT 2)", "(SELECT 1) UNION (SELECT 2)"),
    ("(SELECT ')' )", "SELECT ')' "),
    ("(SELECT 1 -- )\n)", "SELECT 1 -- )\n"),
    ("(SELECT 1", "(SELECT 1"),
    ("SELECT 1", "SELECT 1"),
    ("(SELECT COUNT(*) FROM (t))", "SELECT COUNT(*) FROM (t)"),
])
def test_unwrap_parens(src, out):
    from ossie_tableau.tds_writer import _unwrap_parens
    assert _unwrap_parens(src) == out


@pytest.mark.unit
def test_unwrap_parens_inverts_wrapping():
    from hypothesis import given, strategies as st
    from ossie_tableau.tds_writer import _unwrap_parens
    balanced = st.recursive(st.sampled_from(["a", "1, 2", "'x'", ""]), lambda c: st.tuples(c, c).map(lambda t: f"{t[0]}({t[1]}){t[0]}"), max_leaves=6)

    @given(balanced)
    def check(s):
        assert _unwrap_parens(f"({s})") == s
    check()


@pytest.mark.unit
def test_custom_sql_source_ending_in_paren_survives_write_and_reconvert(tmp_path):
    sql = "SELECT * FROM t WHERE id IN (1,2)"
    d = OssieSemanticModel.model_validate({"name": "q", "datasets": [{"name": "Q", "source": f"({sql})", "fields": [
        {"name": "id", "expression": _ex("SNOWFLAKE", "id"), "datatype": "Integer"}]}]})
    res = write_tds(d, CONN)
    rel = next(e for e in ET.fromstring(res.xml).iter("relation") if e.get("type") == "text")
    assert rel.text == sql
    p = tmp_path / "q.tds"
    p.write_text(res.xml)
    (r,) = convert_file(p)
    assert r.document.datasets[0].source == sql
    p.write_text(write_tds(r.document, CONN).xml)
    assert next(e for e in ET.parse(p).getroot().iter("relation") if e.get("type") == "text").text == sql


@pytest.mark.unit
def test_portable_sql_only_expressions_write_to_tds(tmp_path):
    doc = OssieSemanticModel.model_validate({
        "name": "portable",
        "datasets": [{
            "name": "ORDERS",
            "source": "DB.SCH.ORDERS",
            "fields": [
                {"name": "AMT", "expression": {"sql": "AMT"}, "datatype": "Decimal"},
                {"name": "UP", "expression": {"sql": "UPPER(NAME)"}, "dimension": {}, "datatype": "String"},
                {"name": "NAME", "expression": {"sql": "NAME"}, "dimension": {}, "datatype": "String"},
            ],
        }],
        "metrics": [{"name": "TOTAL_AMT", "expression": {"sql": "SUM(ORDERS.AMT)"}}],
    })
    res = write_tds(doc, CONN)
    assert "untranslatable_expression" not in {l.kind for l in res.losses}
    root = ET.fromstring(res.xml)
    formulas = {c.get("caption"): c.find("calculation").get("formula")
                for c in root.findall("column") if c.find("calculation") is not None}
    assert formulas["UP"] == "UPPER([NAME])"
    assert formulas["TOTAL_AMT"] == "SUM([AMT])"
    p = tmp_path / "portable.tds"
    p.write_text(res.xml)
    back = convert_file(p)[0]
    assert back.document is not None
    assert {m.name for m in back.document.metrics or []} == {"TOTAL_AMT"}


@pytest.mark.unit
@pytest.mark.parametrize("conn,dialect,due,avg", [
    (CONN, "OSSIE_SQL_2026", "DATEADD(day, 3, order_date)", "AVG(DATEDIFF(day, sales.order_date, sales.ship_date))"),
    (CONN, "TABLEAU", "DATEADD('day', 3, [sales].[order_date])", "AVG(DATEDIFF('day', [sales].[order_date], [sales].[ship_date]))"),
    (BigQueryConn("p", "d"), "BIGQUERY", "DATE_ADD(order_date, INTERVAL 3 DAY)", "AVG(DATE_DIFF(sales.ship_date, sales.order_date, DAY))"),
], ids=["ossie_sql-snowflake", "tableau-snowflake", "bigquery-bigquery"])
def test_date_functions_read_part_first(conn, dialect, due, avg, tmp_path):
    # The generic sqlglot reader takes DATEDIFF(end, start, part), but Ossie SQL and Tableau expect
    # DATEDIFF(part, start, end). BigQuery's own DATE_DIFF(end, start, part) is read part-last.
    doc = OssieSemanticModel.model_validate({
        "name": "dates",
        "datasets": [{"name": "sales", "source": "DB.SCH.SALES", "fields": [
            {"name": "order_date", "expression": _ex("OSSIE_SQL_2026", "order_date"), "datatype": "Date"},
            {"name": "ship_date", "expression": _ex("OSSIE_SQL_2026", "ship_date"), "datatype": "Date"},
            {"name": "due_date", "expression": _ex(dialect, due), "datatype": "Date"},
        ]}],
        "metrics": [{"name": "avg_days", "expression": _ex(dialect, avg)}],
    })
    res = write_tds(doc, conn)
    assert "untranslatable_expression" not in {l.kind for l in res.losses}
    formulas = {c.get("caption"): c.find("calculation").get("formula")
                for c in ET.fromstring(res.xml).findall("column") if c.find("calculation") is not None}
    assert formulas["avg_days"] == "AVG(DATEDIFF('day', [order_date], [ship_date]))"
    assert formulas["due_date"] == "DATEADD('day', 3, [order_date])"
    p = tmp_path / "dates.tds"
    p.write_text(res.xml)
    back = convert_file(p)[0].document
    assert back is not None
    (m,) = back.metrics or []
    tab = {d.dialect: d.expression for d in m.expression.nonportable_dialects or []}["TABLEAU"]
    assert tab == "AVG(DATEDIFF('day', [sales].[order_date], [sales].[ship_date]))"


@pytest.mark.unit
@pytest.mark.parametrize("fn", ["DATE_DIFF", "DATEDIFF"])
def test_bigquery_date_diff_reads_part_last(fn):
    doc = OssieSemanticModel.model_validate({
        "name": "dates",
        "datasets": [{"name": "sales", "source": "p.d.sales", "fields": [
            {"name": "order_date", "expression": _ex("BIGQUERY", "order_date"), "datatype": "Date"},
            {"name": "ship_date", "expression": _ex("BIGQUERY", "ship_date"), "datatype": "Date"},
        ]}],
        "metrics": [{"name": "avg_days", "expression": _ex("BIGQUERY", f"AVG({fn}(sales.ship_date, sales.order_date, DAY))")}],
    })
    res = write_tds(doc, BigQueryConn("p", "d"))
    assert "untranslatable_expression" not in {l.kind for l in res.losses}
    formulas = {c.get("caption"): c.find("calculation").get("formula")
                for c in ET.fromstring(res.xml).findall("column") if c.find("calculation") is not None}
    assert formulas["avg_days"] == "AVG(DATEDIFF('day', [order_date], [ship_date]))"


def _same_column_doc(datasets, metrics=()):
    """Datasets with one `amount` column each, as (name, table, metric name, metric SQL)."""
    return OssieSemanticModel.model_validate({
        "name": "shop",
        "datasets": [
            {"name": name, "source": f"DB.SCH.{table}", "fields": [{"name": "amount", "expression": {"sql": "amount"}, "datatype": "Integer"}],
             "metrics": [{"name": metric, "expression": expression}]}
            for name, table, metric, expression in datasets
        ],
        "metrics": [{"name": name, "expression": {"sql": sql}} for name, sql in metrics],
    })


def _column_tables(res):
    """Local column name -> the dataset that its `<map>` entry reads."""
    return {m.get("key"): m.get("value").split(".")[0].strip("[]") for m in ET.fromstring(res.xml).iter("map")}


@pytest.mark.unit
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("qualifier", ["", "own.", "SALES.", "source."])
@pytest.mark.parametrize("dialect", ["sql", "TABLEAU"])
def test_dataset_metrics_of_names_that_differ_only_in_case_read_their_own_table(tmp_path, swap, qualifier, dialect):
    def metric(name, fn):
        prefix = f"{name}." if qualifier == "own." else qualifier
        if dialect == "sql":
            return {"sql": f"{fn}({prefix}amount)"}
        ref = f"[{prefix[:-1]}].[amount]" if prefix else "[amount]"
        return _ex("TABLEAU", f"{fn}({ref})")

    datasets = [("Sales", "T0", "revenue", metric("Sales", "SUM")), ("sales", "T1", "largest", metric("sales", "MAX"))]
    res = write_tds(_same_column_doc(datasets[::-1] if swap else datasets), CONN)
    assert not res.losses
    tables, formulas = _column_tables(res), _formulas(res)
    assert tables[formulas["revenue"][len("SUM("):-1]] == "Sales"
    assert tables[formulas["largest"][len("MAX("):-1]] == "sales"

    p = tmp_path / "shop.tds"
    p.write_text(res.xml)
    back = {d.source: d for d in convert_file(p)[0].document.datasets}
    for table, name in (("T0", "revenue"), ("T1", "largest")):
        d = back[f"DB.SCH.{table}"]
        m, = (m for m in d.metrics if m.name == name)
        tableau, sql = (e.expression for e in m.expression.nonportable_dialects)
        assert f"[{d.name}].[amount]" in tableau
        assert f'"{d.name}"."amount"' in sql or '("amount")' in sql


@pytest.mark.unit
def test_model_metric_with_an_ambiguous_dataset_name_is_a_loss():
    datasets = [("Sales", "T0", "revenue", {"sql": "SUM(amount)"}), ("sales", "T1", "revenue", {"sql": "SUM(amount)"})]
    res = write_tds(_same_column_doc(datasets, [
        ("exact", "SUM(Sales.amount) - SUM(sales.amount)"),
        ("exact_agg", "AGG(Sales.revenue) - AGG(sales.revenue)"),
        ("ambiguous", "SUM(SALES.amount)"),
        ("ambiguous_agg", "AGG(SALES.revenue)"),
    ]), CONN)
    assert {(l.kind, l.name) for l in res.losses} == {("untranslatable_expression", "ambiguous"), ("untranslatable_expression", "ambiguous_agg")}
    tables, formulas = _column_tables(res), _formulas(res)
    first, second = (part[len("SUM("):-1] for part in formulas["exact"].split(" - "))
    assert (tables[first], tables[second]) == ("Sales", "sales")
    first, second = formulas["exact_agg"].split(" - ")
    assert first != second


@pytest.mark.unit
def test_dataset_named_like_the_table_of_another_dataset_keeps_its_own_columns():
    res = write_tds(_same_column_doc([
        ("archive", "orders", "archived", {"sql": "SUM(amount)"}),
        ("orders", "live", "revenue", {"sql": "SUM(amount)"}),
    ], [("total", "SUM(orders.amount)")]), CONN)
    assert not res.losses
    tables, formulas = _column_tables(res), _formulas(res)
    assert tables[formulas["archived"][len("SUM("):-1]] == "archive"
    assert tables[formulas["revenue"][len("SUM("):-1]] == "orders"
    assert tables[formulas["total"][len("SUM("):-1]] == "orders"


def _date_doc(dialect, avg, due):
    return OssieSemanticModel.model_validate({
        "name": "dates",
        "datasets": [{"name": "sales", "source": "DB.SCH.SALES", "fields": [
            {"name": "order_date", "expression": _ex("OSSIE_SQL_2026", "order_date"), "datatype": "Date"},
            {"name": "ship_date", "expression": _ex("OSSIE_SQL_2026", "ship_date"), "datatype": "Date"},
            {"name": "due_date", "expression": _ex(dialect, due), "datatype": "Date"},
        ]}],
        "metrics": [{"name": "avg_days", "expression": _ex(dialect, avg)}],
    })


@pytest.mark.unit
@pytest.mark.parametrize("part,tableau", [
    ("dd", "day"), ("days", "day"), ("mm", "month"), ("mon", "month"), ("yy", "year"), ("yyyy", "year"),
    ("qtr", "quarter"), ("wk", "week"), ("hr", "hour"), ("mi", "minute"), ("sec", "second"),
])
def test_date_part_aliases_read_as_tableau_parts(part, tableau):
    doc = _date_doc("OSSIE_SQL_2026", f"AVG(DATEDIFF({part}, sales.order_date, sales.ship_date))", f"DATEADD({part}, 3, order_date)")
    res = write_tds(doc, CONN)
    assert "untranslatable_expression" not in {l.kind for l in res.losses}
    formulas = {c.get("caption"): c.find("calculation").get("formula")
                for c in ET.fromstring(res.xml).findall("column") if c.find("calculation") is not None}
    assert formulas["avg_days"] == f"AVG(DATEDIFF('{tableau}', [order_date], [ship_date]))"
    assert formulas["due_date"] == f"DATEADD('{tableau}', 3, [order_date])"


@pytest.mark.unit
@pytest.mark.parametrize("conn", [CONN, BigQueryConn("p", "d")], ids=["snowflake", "bigquery"])
@pytest.mark.parametrize("dialect,avg,due", [
    ("OSSIE_SQL_2026", "AVG(DATEDIFF(CURRENT_DATE, sales.order_date, DAY))", "DATEADD(CURRENT_DATE, 3, order_date)"),
    ("ANSI_SQL", "AVG(DATEDIFF(COALESCE(sales.ship_date, sales.order_date), sales.order_date, DAY))",
     "DATEADD(NULL, 3, order_date)"),
    ("OSSIE_SQL_2026", "AVG(DATEDIFF(WEEK(MONDAY), sales.order_date, sales.ship_date))", "DATEADD(WEEK(MONDAY), 3, order_date)"),
], ids=["current_date", "coalesce-null", "week-start"])
def test_date_function_without_a_date_part_is_a_loss(conn, dialect, avg, due):
    # Something other than a date part in the first operand (unit-last text, a call) is an untranslatable part, not a crash.
    res = write_tds(_date_doc(dialect, avg, due), conn)
    lost = {l.name for l in res.losses if l.kind == "untranslatable_expression"}
    assert {"avg_days", "sales.due_date"} <= lost


@pytest.mark.parametrize("parts", [["public.orders"], ["db", "public", "orders"]])
def test_structured_source_does_not_overwrite_tds(tmp_path, parts, capsys):
    import yaml
    from ossie_tableau.cli import main

    model = _doc().model_dump(mode="json", by_alias=True, exclude_none=True)
    dataset = model["datasets"][-1]
    dataset["source"] = {"kind": "table", "identifier": parts}
    src = tmp_path / "model.yaml"
    src.write_text(yaml.safe_dump(model))
    output = tmp_path / "model.tds"
    output.write_text("original")
    with pytest.raises(SystemExit) as error:
        main(["to-tds", str(src), "-o", str(tmp_path), "--server", "server"])
    assert error.value.code == 2
    assert f"Dataset {dataset['name']!r} requires a source string for Tableau export" in capsys.readouterr().err
    assert output.read_text() == "original"
    assert not (tmp_path / "model.tds.loss.json").exists()
