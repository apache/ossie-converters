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

"""Omni window measures <-> Ossie `OVER (...)` expressions."""

import copy
import warnings

import pytest
from _util import parse

from ossie_omni import convert_omni_to_ossie, convert_ossie_to_omni
from ossie_omni._common import ConversionError, dump_yaml

BASE = "order_items.total_sale_price"


def omni_files(**measures):
    view = {"schema": "ecomm", "dimensions": {
        "id": {"primary_key": True}, "created_at": {}, "status": {}, "sale_price": {}},
        "measures": {"total_sale_price": {"sql": "${sale_price}", "aggregate_type": "sum"},
                     **measures}}
    return {"views/order_items.view.yaml": dump_yaml(view)}


def to_ossie(files, **kwargs):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        model = parse(convert_omni_to_ossie(files, **kwargs))
    return model, [str(w.message) for w in caught]


def metric(model, name):
    return next(m for m in model["metrics"] if m["name"] == name)


def expr_of(m):
    return m["expression"]["nonportable_dialects"][0]["expression"]


def without_stash(model):
    model = copy.deepcopy(model)
    for m in model["metrics"]:
        m.pop("nonportable_extensions", None)
    return model


def back_to_omni(model):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        files = convert_ossie_to_omni(dump_yaml(model))
    return parse(files["views/order_items.view.yaml"]), [str(w.message) for w in caught]


CASES = [
    ("rolling_frame",
     {"sql": f"AVG(${{{BASE}}})",
      "window": {"order_by": [{"field": "order_items.created_at", "null_sort": "nulls_first"}],
                 "offset_start": -6, "offset_end": 0}},
     (f"AVG({BASE}) OVER (ORDER BY order_items.created_at NULLS FIRST "
     "ROWS BETWEEN 6 PRECEDING AND CURRENT ROW)")),
    ("partitioned_desc",
     {"sql": f"SUM(${{{BASE}}})",
      "window": {"partition_by": ["order_items.status"],
                 "order_by": [{"field": "order_items.created_at", "desc": True,
                               "null_sort": "nulls_last"}],
                 "offset_end": 0}},
     (f"SUM({BASE}) OVER (PARTITION BY order_items.status ORDER BY order_items.created_at "
     "DESC NULLS LAST ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)")),
    ("following_rows",
     {"sql": f"AVG(${{{BASE}}})",
      "window": {"order_by": [{"field": "order_items.created_at"}],
                 "offset_start": -1, "offset_end": 1}},
     f"AVG({BASE}) OVER (ORDER BY order_items.created_at ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING)"),
    ("partition_only",
     {"sql": f"SUM(${{{BASE}}})", "window": {"partition_by": ["order_items.status"]}},
     f"SUM({BASE}) OVER (PARTITION BY order_items.status)"),
    ("ranking",
     {"sql": "RANK()",
      "window": {"order_by": [{"field": BASE, "desc": True}]}},
     f"RANK() OVER (ORDER BY {BASE} DESC)"),
    ("ranking_ignores_frame",
     {"sql": "ROW_NUMBER()",
      "window": {"order_by": [{"field": "order_items.created_at"}],
                 "offset_start": -3, "offset_end": 0}},
     "ROW_NUMBER() OVER (ORDER BY order_items.created_at)"),
    ("bare_field_names_use_the_view",
     {"sql": f"SUM(${{{BASE}}})",
      "window": {"partition_by": ["status"], "order_by": [{"field": "created_at"}]}},
     f"SUM({BASE}) OVER (PARTITION BY order_items.status ORDER BY order_items.created_at)"),
    ("no_order_means_whole_partition",
     {"sql": f"SUM(${{{BASE}}})",
      "window": {"partition_by": ["order_items.status"], "offset_start": -1}},
     (f"SUM({BASE}) OVER (PARTITION BY order_items.status "
     "ROWS BETWEEN 1 PRECEDING AND UNBOUNDED FOLLOWING)")),
]


@pytest.mark.parametrize("name,measure,expected", CASES, ids=[c[0] for c in CASES])
def test_window_measure_becomes_an_over_expression(name, measure, expected):
    model, _ = to_ossie(omni_files(**{name: measure}))
    assert expr_of(metric(model, name)) == expected


def test_range_frame_with_offsets_warns_but_is_emitted():
    measure = {"sql": f"SUM(${{{BASE}}})",
               "window": {"order_by": [{"field": "order_items.created_at"}],
                          "offset_start": -2, "offset_end": 2, "offset_type": "range"}}
    model, warns = to_ossie(omni_files(running=measure))
    assert expr_of(metric(model, "running")).endswith("RANGE BETWEEN 2 PRECEDING AND 2 FOLLOWING)")
    assert any("RANGE frame" in w for w in warns)


def test_window_on_compound_sql_warns_and_keeps_the_original_measure():
    measure = {"sql": f"${{{BASE}}} - LAG(${{{BASE}}})",
               "window": {"order_by": [{"field": "order_items.created_at"}]}}
    model, warns = to_ossie(omni_files(change=measure))
    assert "OVER" not in expr_of(metric(model, "change"))
    assert any("not a single function call" in w for w in warns)
    stash = metric(model, "change")["nonportable_extensions"][0]["data"]
    assert stash["measure"]["window"] == measure["window"]


@pytest.mark.parametrize("name,measure,expected", CASES, ids=[c[0] for c in CASES])
def test_omni_ossie_omni_keeps_the_window_with_the_stash(name, measure, expected):
    model, _ = to_ossie(omni_files(**{name: measure}))
    view, _ = back_to_omni(model)
    assert view["measures"][name]["window"] == measure["window"]
    assert view["measures"][name]["sql"] == measure["sql"]


@pytest.mark.parametrize("name,measure,expected",
                         [c for c in CASES if c[0] not in ("bare_field_names_use_the_view",
                                                           "ranking_ignores_frame")],
                         ids=[c[0] for c in CASES
                              if c[0] not in ("bare_field_names_use_the_view",
                                              "ranking_ignores_frame")])
def test_omni_ossie_omni_rebuilds_the_window_from_the_expression_alone(name, measure, expected):
    model, _ = to_ossie(omni_files(**{name: measure}))
    view, _ = back_to_omni(without_stash(model))
    out = view["measures"][name]
    assert out["sql"] == measure["sql"]
    want = dict(measure["window"])
    if "offset_start" in want and "offset_end" not in want and want.get("order_by"):
        want["offset_end"] = 0  # with ORDER BY an omitted end is the current row, written out
    assert out["window"] == want


def ossie_model(expression):
    """order_items with a `total_sale_price` metric and one window metric `w`."""
    def metric_of(name, expr):
        return {"name": name, "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL", "expression": expr}]}}
    return {"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "order_items", "source": "ecomm.order_items", "primary_key": ["id"],
         "fields": [{"name": n, "expression": {"nonportable_dialects": [
             {"dialect": "ANSI_SQL", "expression": n}]}}
             for n in ("id", "created_at", "status", "sale_price")]}],
        "metrics": [metric_of("total_sale_price", "SUM(order_items.sale_price)"),
                    metric_of("w", expression)]}


@pytest.mark.parametrize("expression,window", [
    (("SUM(order_items.total_sale_price) OVER (ORDER BY order_items.created_at "
     "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"),
     {"order_by": [{"field": "order_items.created_at"}], "offset_end": 0}),
    (("SUM(order_items.total_sale_price) OVER (ORDER BY order_items.created_at "
     "RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"),
     {"order_by": [{"field": "order_items.created_at"}], "offset_end": 0,
      "offset_type": "range"}),
    (("SUM(order_items.total_sale_price) OVER (PARTITION BY order_items.status, order_items.id "
     "ORDER BY order_items.created_at DESC, order_items.id ASC NULLS LAST)"),
     {"partition_by": ["order_items.status", "order_items.id"],
      "order_by": [{"field": "order_items.created_at", "desc": True},
                   {"field": "order_items.id", "null_sort": "nulls_last"}]}),
    (("sum(order_items.total_sale_price) over (order by order_items.created_at "
     "rows 3 preceding)"),
     {"order_by": [{"field": "order_items.created_at"}], "offset_start": -3, "offset_end": 0}),
    ("SUM(order_items.total_sale_price) OVER ()", {}),
])
def test_ossie_over_clause_becomes_window_parameters(expression, window):
    view, warns = back_to_omni(ossie_model(expression))
    assert view["measures"]["w"]["window"] == window
    assert view["measures"]["w"]["sql"].startswith(("SUM(", "sum("))
    assert "${order_items.total_sale_price}" in view["measures"]["w"]["sql"]
    assert not any("window" in w for w in warns)


@pytest.mark.parametrize("over,reason", [
    ("ORDER BY order_items.created_at GROUPS BETWEEN 1 PRECEDING AND CURRENT ROW", "GROUPS"),
    ("ORDER BY order_items.created_at ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING",
     "UNBOUNDED FOLLOWING"),
    ("ORDER BY order_items.created_at + 1", "not a plain field"),
    ("ORDER BY order_items.created_at ROWS BETWEEN UNBOUNDED FOLLOWING AND CURRENT ROW",
     "no Omni form"),
    ("w", "unrecognised window clause"),
    ("ORDER BY order_items.created_at PARTITION BY order_items.status", "out of order"),
    ("ORDER BY order_items.created_at ROWS", "unsupported frame 'ROWS'"),
])
def test_unmappable_window_falls_back_to_raw_sql_with_a_warning(over, reason):
    view, warns = back_to_omni(
        ossie_model(f"SUM(order_items.total_sale_price) OVER ({over})"))
    assert "window" not in view["measures"]["w"]
    assert "OVER (" in view["measures"]["w"]["sql"]
    assert any(reason in w for w in warns), warns


@pytest.mark.parametrize("expression", [
    "SUM(SUM(order_items.sale_price)) OVER (ORDER BY order_items.created_at)",
    "SUM(order_items.sale_price) OVER (ORDER BY order_items.created_at)",
    # COUNT(*) counts rows, and a bare name cannot be placed on a view.
    "COUNT(*) OVER (PARTITION BY order_items.status)",
    "SUM(total_sale_price) OVER (ORDER BY order_items.created_at)",
])
def test_window_over_a_column_stays_raw_sql_because_omni_needs_measures(expression):
    view, warns = back_to_omni(ossie_model(expression))
    assert "window" not in view["measures"]["w"]
    assert "OVER (" in view["measures"]["w"]["sql"]
    assert any("must reference measures" in w for w in warns), warns


def ossie_dataset_model(expression, fields=("id", "created_at", "status", "sale_price")):
    """order_items with one dataset-scoped metric `w`."""
    return {"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "order_items", "source": "ecomm.order_items", "primary_key": ["id"],
         "fields": [{"name": n, "expression": {"nonportable_dialects": [
             {"dialect": "ANSI_SQL", "expression": n}]}} for n in fields],
         "metrics": [{"name": "w", "expression": {"nonportable_dialects": [
             {"dialect": "ANSI_SQL", "expression": expression}]}}]}]}


@pytest.mark.parametrize("expression", [
    "SUM(sale_price) OVER (ORDER BY created_at)",
    "AVG(sale_price) OVER (ORDER BY created_at ROWS BETWEEN 6 PRECEDING AND CURRENT ROW)",
    "COUNT(*) OVER (PARTITION BY status)",
])
def test_dataset_scoped_window_over_its_fields_stays_raw_sql(expression):
    view, warns = back_to_omni(ossie_dataset_model(expression))
    assert "window" not in view["measures"]["w"]
    assert "OVER (" in view["measures"]["w"]["sql"]
    assert any("must reference measures" in w for w in warns), warns


def test_dataset_scoped_window_fields_resolve_like_the_rest_of_its_expression():
    # Unquoted names ignore case, and resolve to the Omni dimension name.
    view, _ = back_to_omni(ossie_dataset_model(
        "RANK() OVER (PARTITION BY STATUS ORDER BY created_at DESC)",
        fields=("id", "Created_At", "status")))
    assert view["measures"]["w"]["window"] == {
        "partition_by": ["order_items.status"],
        "order_by": [{"field": "order_items.Created_At", "desc": True}]}


def two_view_model(metrics=(), dataset_metrics=()):
    """orders -> users, with model metrics and dataset metrics on orders."""
    def fields(*names):
        return [{"name": n, "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL", "expression": n}]}} for n in names]

    def metrics_of(pairs):
        return [{"name": n, "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL", "expression": e}]}} for n, e in pairs]
    return {"version": "0.3.0.dev0", "name": "m",
            "datasets": [
                {"name": "orders", "source": "ecomm.orders", "primary_key": ["id"],
                 "fields": fields("id", "user_id", "amount"),
                 "metrics": metrics_of(dataset_metrics)},
                {"name": "users", "source": "ecomm.users", "primary_key": ["id"],
                 "fields": fields("id", "region", "signup")}],
            "relationships": [{"name": "orders_to_users", "from": "orders", "to": "users",
                               "from_columns": ["user_id"], "to_columns": ["id"]}],
            "metrics": metrics_of(metrics)}


def test_dataset_scoped_window_on_another_dataset_is_rejected():
    with pytest.raises(ConversionError, match="unqualified fields"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            convert_ossie_to_omni(dump_yaml(two_view_model(
                dataset_metrics=[("w", "RANK() OVER (PARTITION BY users.region)")])))


@pytest.mark.parametrize("expression", [
    "ROW_NUMBER() OVER (PARTITION BY users.region ORDER BY users.signup)",
    "RANK() OVER (ORDER BY users.signup DESC)",
])
def test_window_measure_whose_function_names_no_view_lands_on_its_window_view(expression):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        files = convert_ossie_to_omni(dump_yaml(two_view_model(metrics=[("w", expression)])))
    assert "w" in parse(files["views/users.view.yaml"])["measures"]
    assert "w" not in (parse(files["views/orders.view.yaml"]).get("measures") or {})


@pytest.mark.parametrize("window,error", [
    ({"partition_by": "order_items.status"}, "partition_by must be a list"),
    ({"order_by": "order_items.created_at"}, "order_by must be a list"),
    ({"order_by": [["order_items.created_at"]]}, "entry must be a field or a mapping"),
])
def test_window_lists_that_are_not_lists_are_rejected(window, error):
    with pytest.raises(ConversionError, match=error):
        to_ossie(omni_files(w={"sql": f"SUM(${{{BASE}}})", "window": window}))


def test_timeframe_on_a_window_field_is_flattened_with_a_warning():
    measure = {"sql": f"SUM(${{{BASE}}})",
               "window": {"partition_by": ["status[date]"],
                          "order_by": [{"field": "order_items.created_at[month]"}]}}
    model, warns = to_ossie(omni_files(w=measure))
    assert expr_of(metric(model, "w")) == (
        f"SUM({BASE}) OVER (PARTITION BY order_items.status ORDER BY order_items.created_at)")
    assert sum("timeframe" in w for w in warns) == 1, warns
    assert metric(model, "w")["nonportable_extensions"][0]["data"]["measure"] == measure


def test_measure_sql_that_is_already_windowed_warns_and_keeps_its_sql():
    measure = {"sql": f"SUM(${{{BASE}}}) OVER (PARTITION BY ${{order_items.status}})",
               "window": {"order_by": [{"field": "order_items.created_at"}]}}
    model, warns = to_ossie(omni_files(w=measure))
    assert expr_of(metric(model, "w")) == f"SUM({BASE}) OVER (PARTITION BY order_items.status)"
    assert any("already has an OVER clause" in w for w in warns), warns


def test_frame_on_a_ranking_function_is_not_exported():
    view, _ = back_to_omni(ossie_model(
        "ROW_NUMBER() OVER (ORDER BY order_items.created_at "
        "ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)"))
    assert view["measures"]["w"]["window"] == {"order_by": [{"field": "order_items.created_at"}]}


def test_field_named_like_a_frame_keyword_is_a_plain_field():
    view, warns = back_to_omni(ossie_model(
        "SUM(order_items.total_sale_price) OVER (ORDER BY order_items.range)"))
    assert view["measures"]["w"]["window"] == {"order_by": [{"field": "order_items.range"}]}
    assert not any("window" in w for w in warns), warns


def test_expression_that_is_not_one_windowed_call_stays_raw_sql_with_a_warning():
    view, warns = back_to_omni(ossie_model(
        "order_items.total_sale_price - LAG(order_items.total_sale_price) "
        "OVER (ORDER BY order_items.created_at)"))
    assert "window" not in view["measures"]["w"]
    assert any("not a trailing OVER clause" in w for w in warns), warns


def test_dataset_scoped_metric_resolves_bare_window_fields_to_its_own_view():
    model = {"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "order_items", "source": "ecomm.order_items", "primary_key": ["id"],
         "fields": [{"name": n, "expression": {"nonportable_dialects": [
             {"dialect": "ANSI_SQL", "expression": n}]}} for n in ("id", "created_at", "status")],
         "metrics": [{"name": "w", "expression": {"nonportable_dialects": [
             {"dialect": "ANSI_SQL", "expression":
              "RANK() OVER (PARTITION BY status ORDER BY created_at DESC)"}]}}]}]}
    view, _ = back_to_omni(model)
    assert view["measures"]["w"] == {
        "sql": "RANK()",
        "window": {"partition_by": ["order_items.status"],
                   "order_by": [{"field": "order_items.created_at", "desc": True}]}}


def test_window_measure_without_window_parameters_is_unchanged():
    model, warns = to_ossie(omni_files(plain={"sql": f"AVG(${{{BASE}}})"}))
    assert expr_of(metric(model, "plain")) == f"AVG({BASE})"
    assert not warns


def test_window_comment_is_neither_a_dimension_nor_a_closing_parenthesis():
    model, _ = to_ossie(omni_files())
    model["metrics"].append({"name": "running", "expression": {
        "sql": f"SUM({BASE} /* ) order_items.status */) OVER (ORDER BY order_items.id)"}})
    view, notes = back_to_omni(model)
    measure = view["measures"]["running"]
    assert not notes
    assert measure["window"]["order_by"][0]["field"] == "order_items.id"
    assert measure["sql"] == f"SUM(${{{BASE}}} /* ) order_items.status */)"
