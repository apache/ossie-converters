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
"""`AGG(dataset.metric)` in a model-scoped metric.

Core-spec Metric Scoping rule 6: a model-scoped metric MAY evaluate a
dataset-scoped metric with `AGG(dataset.metric)`, and that is the only way it
may refer to a metric. The dataset-scoped metric is built as a formula, so the
call becomes a reference to that formula's id, which ThoughtSpot evaluates in
the consuming query's context.

The tests that matter most are the refusals. Each case below has a plausible
wrong answer that imports cleanly: a row-level read of a pre-aggregated
column, a model metric referring to itself after its id was renamed, or a
field read where a metric was named.
"""
from __future__ import annotations

import copy
import json

import pytest

from ossie_thoughtspot.ossie_to_thoughtspot import convert


def _expr(sql: str) -> dict:
    return {"nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": sql}]}


BASE = {
    "version": "0.3.0.dev0",
    "name": "agg_ref",
    "datasets": [
        {
            "name": "sales",
            "source": "samples.sales.orders",
            "fields": [
                {"name": "amount", "expression": _expr("amount"), "datatype": "Decimal"},
                {"name": "order_id", "expression": _expr("order_id"), "datatype": "Integer"},
            ],
            "metrics": [
                {"name": "total_amount", "expression": _expr("SUM(amount)"),
                 "datatype": "Decimal"},
                {"name": "order_count", "expression": _expr("COUNT(order_id)"),
                 "datatype": "Integer"},
            ],
        }
    ],
    "metrics": [],
}


def _convert(model_metrics: list[dict], dataset_metrics: list[dict] | None = None):
    doc = copy.deepcopy(BASE)
    doc["metrics"] = model_metrics
    if dataset_metrics is not None:
        doc["datasets"][0]["metrics"] = dataset_metrics
    result = convert(doc)
    model = result.documents.model
    body = model if isinstance(model, dict) else model.body
    formulas = {f["name"]: f["expr"] for f in body.get("formulas") or []}
    ids = {f["name"]: f["id"] for f in body.get("formulas") or []}
    issues = result.issues.as_dicts()
    return formulas, ids, issues


def _untranslatable(issues, name):
    return any(
        i["code"] == "TS-MODEL-METRIC-UNTRANSLATABLE" and i["object_ref"].endswith(name)
        for i in issues
    )


def test_agg_of_a_dataset_metric_is_its_formula():
    formulas, ids, issues = _convert([
        {"name": "avg_order_value",
         "expression": _expr("AGG(sales.total_amount) / AGG(sales.order_count)"),
         "datatype": "Decimal"},
    ])
    assert formulas["avg_order_value"] == (
        f"[{ids['total_amount']}] / [{ids['order_count']}]"
    )
    assert not [i for i in issues if i["severity"] == "ERROR"]


def test_agg_is_case_insensitive_like_any_unquoted_name():
    formulas, ids, _ = _convert([
        {"name": "doubled", "expression": _expr("agg(SALES.Total_Amount) * 2"),
         "datatype": "Decimal"},
    ])
    assert formulas["doubled"] == f"[{ids['total_amount']}] * 2"


def test_a_model_metric_sharing_the_name_refers_to_the_dataset_metric():
    # Both are named total_amount, so one formula id is renamed. The model
    # metric must name the dataset metric's id, whatever it became, and
    # never its own: that would be a formula referring to itself.
    formulas, ids, issues = _convert([
        {"name": "total_amount", "expression": _expr("AGG(sales.total_amount) * 2"),
         "datatype": "Decimal"},
    ])
    model_exprs = [e for n, e in formulas.items() if e.endswith("* 2")]
    assert len(model_exprs) == 1
    dataset_id = next(i for n, i in ids.items() if formulas[n] == "sum ( [sales::amount] )")
    assert model_exprs[0] == f"[{dataset_id}] * 2"
    assert not [i for i in issues if i["severity"] == "ERROR"]


def test_agg_of_an_unknown_metric_is_refused():
    _, _, issues = _convert([
        {"name": "m", "expression": _expr("AGG(sales.no_such_metric)"), "datatype": "Decimal"},
    ])
    assert _untranslatable(issues, "m")


def test_agg_of_a_field_is_refused():
    # Rule 6: AGG of a field is invalid. A field read here would be a row
    # value where an aggregate was asked for.
    _, _, issues = _convert([
        {"name": "m", "expression": _expr("AGG(sales.amount)"), "datatype": "Decimal"},
    ])
    assert _untranslatable(issues, "m")


def test_agg_of_a_metric_that_did_not_build_is_refused():
    _, _, issues = _convert(
        [{"name": "m", "expression": _expr("AGG(sales.broken)"), "datatype": "Decimal"}],
        dataset_metrics=[
            {"name": "broken", "expression": _expr("ROW_NUMBER() OVER (ORDER BY amount)"),
             "datatype": "Decimal"},
        ],
    )
    assert _untranslatable(issues, "broken")
    assert _untranslatable(issues, "m")


def test_agg_of_a_pre_aggregated_dataset_metric_reads_its_column():
    # AGG(source.measure) is carried as a pre-aggregated COLUMN, not a
    # formula. A formula over that column compiles to AGG(column) in the
    # consuming query: live-probed against a Snowflake semantic view, where
    # `[AMOUNT] * 2` gave `AGG(AMOUNT) * 2` and `[AMOUNT] / [QUANTITY]` gave
    # `AGG(AMOUNT) / NULLIF(AGG(QUANTITY), 0.0)`.
    formulas, _, issues = _convert(
        [{"name": "m", "expression": _expr("AGG(sales.saved) * 2"),
          "datatype": "Decimal"}],
        dataset_metrics=[
            {"name": "saved", "expression": _expr("AGG(source.saved_total)"),
             "datatype": "Decimal"},
        ],
    )
    assert formulas["m"] == "[sales::saved_total] * 2"
    assert not [i for i in issues if i["severity"] == "ERROR"]


def test_an_aggregate_around_agg_is_refused():
    # ThoughtSpot rejects sum ( ) over a pre-aggregated column at import
    # ("expects 1st argument to be not aggregated"), and the specification
    # defines no aggregate of AGG's result.
    _, _, issues = _convert([
        {"name": "m", "expression": _expr("SUM(AGG(sales.total_amount))"),
         "datatype": "Decimal"},
    ])
    assert _untranslatable(issues, "m")


def test_an_aggregate_inside_agg_is_refused():
    _, _, issues = _convert([
        {"name": "m", "expression": _expr("AGG(SUM(sales.amount))"),
         "datatype": "Decimal"},
    ])
    assert _untranslatable(issues, "m")


def test_agg_in_a_dataset_scoped_metric_is_refused():
    # Rule 7: a dataset-scoped metric MUST NOT call AGG of a metric.
    _, _, issues = _convert(
        [],
        dataset_metrics=[
            {"name": "total_amount", "expression": _expr("SUM(amount)"),
             "datatype": "Decimal"},
            {"name": "again", "expression": _expr("AGG(sales.total_amount)"),
             "datatype": "Decimal"},
        ],
    )
    assert _untranslatable(issues, "again")


def test_agg_names_the_renamed_id_when_two_datasets_share_a_metric_name():
    # Two datasets each declare total_amount, so the second dataset metric's
    # formula id is renamed when it is allocated. AGG(returns.total_amount)
    # must name that renamed id, not the one derived from the name, which
    # belongs to sales's metric.
    doc = copy.deepcopy(BASE)
    returns = copy.deepcopy(doc["datasets"][0])
    returns["name"] = "returns"
    returns["source"] = "samples.sales.returns"
    returns["metrics"] = [
        {"name": "total_amount", "expression": _expr("SUM(amount) * 10"),
         "datatype": "Decimal"},
    ]
    doc["datasets"].append(returns)
    doc["metrics"] = [
        {"name": "returned", "expression": _expr("AGG(returns.total_amount)"),
         "datatype": "Decimal"},
    ]
    body = convert(doc).documents.model.body
    formulas = body.get("formulas") or []
    returns_id = next(f["id"] for f in formulas if f["expr"] == "(sum ( [returns::amount] )) * 10")
    sales_id = next(f["id"] for f in formulas if f["expr"] == "sum ( [sales::amount] )")
    assert returns_id != sales_id
    returned = next(f["expr"] for f in formulas if f["name"] == "returned")
    assert returned == f"[{returns_id}]"


def _stashed(**payload):
    return [{"vendor_name": "THOUGHTSPOT", "data": json.dumps({"_v": 1, **payload})}]


@pytest.mark.parametrize("payload", [
    {"shape": "scalar_formula_plus_aggregation"},
    {"aggregation_explicit_none": True},
    {"column_aggregation_value": "AVERAGE"},
])
def test_agg_of_a_metric_whose_aggregate_is_on_its_column_is_refused(payload):
    # The formula of such a metric can be row-level, with the aggregate on the
    # column; a formula reference reads only the expression, so binding to it
    # would sum (amount - order_id) row by row instead of AVG x 2.
    formulas, _, issues = _convert(
        [{"name": "m", "expression": _expr("AGG(sales.avg_net) * 2"),
          "datatype": "Decimal"}],
        dataset_metrics=[
            {"name": "avg_net", "expression": _expr("AVG(amount - order_id)"),
             "datatype": "Decimal", "custom_extensions": _stashed(**payload)},
        ],
    )
    assert "m" not in formulas
    assert _untranslatable(issues, "m")


def test_a_dataset_named_by_a_number_does_not_stop_agg_resolution():
    doc = copy.deepcopy(BASE)
    doc["datasets"].append({
        "name": 2024, "source": "samples.sales.y2024",
        "fields": [{"name": "n", "expression": _expr("n"), "datatype": "Integer"}],
        "metrics": [{"name": "rows", "expression": _expr("COUNT(*)"),
                     "datatype": "Integer"}],
    })
    doc["metrics"] = [{"name": "m", "expression": _expr("AGG(sales.total_amount) * 2"),
                       "datatype": "Decimal"}]
    assert _formulas_of(convert(doc))["m"] == "[formula_total_amount] * 2"


def test_a_number_named_dataset_with_a_pre_aggregated_metric_does_not_crash():
    doc = copy.deepcopy(BASE)
    doc["datasets"].append({
        "name": 2024, "source": "samples.sales.y2024",
        "fields": [{"name": "n", "expression": _expr("n"), "datatype": "Integer"}],
        "metrics": [{"name": "saved", "expression": _expr("AGG(source.saved_total)"),
                     "datatype": "Decimal"}],
    })
    doc["metrics"] = [{"name": "m", "expression": _expr("AGG(sales.total_amount) * 2"),
                       "datatype": "Decimal"}]
    assert _formulas_of(convert(doc))["m"] == "[formula_total_amount] * 2"


def _formulas_of(result):
    model = result.documents.model
    body = model if isinstance(model, dict) else model.body
    return {f["name"]: f["expr"] for f in body.get("formulas") or []}


@pytest.mark.parametrize("first_is_pre_aggregated", [True, False])
def test_agg_of_a_duplicated_metric_name_is_refused(first_is_pre_aggregated):
    # Which one a binding by name would read depends on declaration order.
    pre = {"name": "saved", "expression": _expr("AGG(source.saved_total)"),
           "datatype": "Decimal"}
    plain = {"name": "saved", "expression": _expr("SUM(amount)"), "datatype": "Decimal"}
    formulas, _, issues = _convert(
        [{"name": "m", "expression": _expr("AGG(sales.saved) * 2"), "datatype": "Decimal"}],
        dataset_metrics=[pre, plain] if first_is_pre_aggregated else [plain, pre],
    )
    assert "m" not in formulas
    assert _untranslatable(issues, "m")


def test_a_vendor_only_agg_source_is_not_read_as_the_metric():
    # The portable expression says SUM(amount); only the SNOWFLAKE entry says
    # AGG(source.rev). AGG(sales.m) means the portable one, never column rev.
    formulas, _, issues = _convert(
        [{"name": "mm", "expression": _expr("AGG(sales.m) * 2"), "datatype": "Decimal"}],
        dataset_metrics=[{
            "name": "m", "datatype": "Decimal",
            "expression": {"nonportable_dialects": [
                {"dialect": "SNOWFLAKE", "expression": "AGG(source.rev)"},
                {"dialect": "OSSIE_SQL_2026", "expression": "SUM(amount)"},
            ]},
        }],
    )
    assert "rev" not in (formulas.get("mm") or "")
    assert "mm" not in formulas
    assert _untranslatable(issues, "mm")


def _dialect_metric(*entries):
    return [{"name": "m", "datatype": "Decimal", "expression": {"nonportable_dialects": [
        {"dialect": d, "expression": e} for d, e in entries]}}]


def _agg_m(*entries):
    return _convert(
        [{"name": "mm", "expression": _expr("AGG(sales.m) * 2"), "datatype": "Decimal"}],
        dataset_metrics=_dialect_metric(*entries),
    )


def test_agg_is_refused_when_the_portable_dialects_disagree():
    formulas, _, issues = _agg_m(
        ("ANSI_SQL", "SUM(amount)"), ("OSSIE_SQL_2026", "AGG(source.rev)"))
    assert "mm" not in formulas
    assert _untranslatable(issues, "mm")


def test_agg_is_refused_when_only_a_vendor_entry_says_agg_source():
    formulas, _, issues = _agg_m(("SNOWFLAKE", "AGG(source.rev)"))
    assert "mm" not in formulas
    assert _untranslatable(issues, "mm")


def test_a_vendor_entry_does_not_veto_a_portable_agg_source():
    formulas, _, _ = _agg_m(
        ("SNOWFLAKE", "SUM(rev)"), ("OSSIE_SQL_2026", "AGG(source.rev)"))
    assert formulas["mm"] == "[sales::rev] * 2"


def test_metric_names_differing_only_in_case_are_duplicates():
    # Unquoted names match without regard to case, so `saved` and `SAVED`
    # are one name declared twice; only one of them is bound.
    formulas, _, issues = _convert(
        [{"name": "m", "expression": _expr("AGG(sales.saved) * 2"), "datatype": "Decimal"}],
        dataset_metrics=[
            {"name": "saved", "expression": _expr("SUM(amount)"), "datatype": "Decimal"},
            {"name": "SAVED", "expression": _expr("AVG(amount)"), "datatype": "Decimal",
             "custom_extensions": _stashed(shape="scalar_formula_plus_aggregation")},
        ],
    )
    assert "m" not in formulas
    assert _untranslatable(issues, "m")
