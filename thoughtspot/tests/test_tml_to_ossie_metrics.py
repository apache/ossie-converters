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
from ossie_thoughtspot import stash
from ossie_thoughtspot.constants import METRIC_STASH_SHAPE, STASH_TML_NAME
from ossie_thoughtspot.issues import IssueLog
from ossie_thoughtspot.expressions import GROUP_AGGREGATE_CALL_NAMES, Variant
from ossie_thoughtspot.tml import DocumentSet, TmlDocument
from ossie_thoughtspot.tml_to_ossie import (
    _contains_aggregate_call, convert, convert_field, convert_metric,
)


def _resolve(table, column):
    """`(dataset, warehouse column)` -- the dataset is the table lower-cased,
    unless the table is named "MISSING", which resolves to nothing at all."""
    return None if table == "MISSING" else (table.lower(), column.lower())


class TestConvertMetric:
    def _table(self, name):
        return {"ORDERS": {"name": "ORDERS", "columns": [
            {"name": "AMOUNT", "db_column_name": "AMOUNT",
             "db_column_properties": {"data_type": "DOUBLE"}},
        ]}}.get(name)

    # -- Row 1 of the truth table: column_id + aggregation. --
    def test_physical_column_with_aggregation_becomes_an_aggregate_metric(self):
        log = IssueLog()
        metric = convert_metric(
            {"name": "Total Amount", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "SUM"}},
            {}, self._table, _resolve, log,
        )
        assert metric is not None
        dialects = metric["expression"]["nonportable_dialects"]
        assert {"dialect": "THOUGHTSPOT", "expression": "sum ( [ORDERS::AMOUNT] )"} in dialects
        assert {"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"} in dialects
        assert log.as_dicts() == []

    # -- Row 2: formula_id -> a *scalar* expr + aggregation. The two compose. --
    def test_scalar_formula_composes_with_the_column_aggregation(self):
        log = IssueLog()
        formulas = {"formula_Net": {"id": "formula_Net", "expr": "[A::x] - [A::y]"}}
        metric = convert_metric(
            {"name": "Average Net", "formula_id": "formula_Net",
             "properties": {"column_type": "MEASURE", "aggregation": "AVERAGE"}},
            formulas, self._table, _resolve, log,
        )
        assert metric is not None
        dialects = metric["expression"]["nonportable_dialects"]
        assert {"dialect": "THOUGHTSPOT", "expression": "average ( [A::x] - [A::y] )"} in dialects
        # [A::x] - [A::y] is compound, not a bare reference, so it is not portable
        # on its own — no ANSI_SQL sibling can be composed around it either, and
        # an issue records why (from expression_entries's own non-portability check).
        assert "ANSI_SQL" not in [d["dialect"] for d in dialects]
        issues = log.as_dicts()
        assert len(issues) == 1

    def test_scalar_formula_composes_and_the_ansi_sql_sibling_appears_when_portable(self):
        # The other half of the same rule: when the scalar formula IS a bare,
        # resolvable reference, composing produces a real ANSI_SQL sibling too, not
        # just a THOUGHTSPOT-only rendering.
        log = IssueLog()
        formulas = {"formula_Bare": {"id": "formula_Bare", "expr": "[ORDERS::AMOUNT]"}}
        metric = convert_metric(
            {"name": "Average Amount", "formula_id": "formula_Bare",
             "properties": {"column_type": "MEASURE", "aggregation": "AVERAGE"}},
            formulas, self._table, _resolve, log,
        )
        dialects = metric["expression"]["nonportable_dialects"]
        assert {"dialect": "THOUGHTSPOT", "expression": "average ( [ORDERS::AMOUNT] )"} in dialects
        assert {"dialect": "ANSI_SQL", "expression": "AVG(orders.amount)"} in dialects
        assert log.as_dicts() == []

    # -- Row 3: formula_id -> an *aggregate* expr. The column aggregation is a no-op. --
    def test_aggregate_formula_ignores_the_column_aggregation(self):
        # The documented no-op: the formula's own outer call already aggregates,
        # and ThoughtSpot's UI sets a column aggregation on a formula column like
        # this routinely, redundant or not -- so this must be silent, not just
        # correct. A warning here would fire on a large fraction of ordinary,
        # correct metrics.
        log = IssueLog()
        formulas = {"formula_Sum": {"id": "formula_Sum", "expr": "sum ( [A::x] )"}}
        metric = convert_metric(
            {"name": "Odd Max Of Sum", "formula_id": "formula_Sum",
             "properties": {"column_type": "MEASURE", "aggregation": "MAX"}},
            formulas, self._table, _resolve, log,
        )
        dialects = metric["expression"]["nonportable_dialects"]
        assert {"dialect": "THOUGHTSPOT", "expression": "sum ( [A::x] )"} in dialects
        assert not any("MAX" in d["expression"] for d in dialects)
        assert not any(i["severity"] == "WARNING" for i in log.as_dicts())

    def test_count_distinct_maps_to_count_distinct(self):
        log = IssueLog()
        metric = convert_metric(
            {"name": "Unique Customers", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "COUNT_DISTINCT"}},
            {}, self._table, _resolve, log,
        )
        dialects = metric["expression"]["nonportable_dialects"]
        assert {"dialect": "THOUGHTSPOT", "expression": "unique count ( [ORDERS::AMOUNT] )"} \
            in dialects
        assert {"dialect": "ANSI_SQL", "expression": "COUNT(DISTINCT orders.amount)"} in dialects

    def test_none_aggregation_means_no_aggregate(self):
        log = IssueLog()
        metric = convert_metric(
            {"name": "Raw Amount", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "NONE"}},
            {}, self._table, _resolve, log,
        )
        assert metric["expression"]["nonportable_dialects"] == [
            {"dialect": "THOUGHTSPOT", "expression": "[ORDERS::AMOUNT]"},
            {"dialect": "ANSI_SQL", "expression": "orders.amount"},
        ]
        assert log.as_dicts() == []

    def test_std_deviation_and_variance_map(self):
        log = IssueLog()
        stddev_metric = convert_metric(
            {"name": "Amount Stddev", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "STD_DEVIATION"}},
            {}, self._table, _resolve, log,
        )
        variance_metric = convert_metric(
            {"name": "Amount Variance", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "VARIANCE"}},
            {}, self._table, _resolve, log,
        )
        assert {"dialect": "THOUGHTSPOT", "expression": "stddev ( [ORDERS::AMOUNT] )"} \
            in stddev_metric["expression"]["nonportable_dialects"]
        assert {"dialect": "ANSI_SQL", "expression": "STDDEV(orders.amount)"} \
            in stddev_metric["expression"]["nonportable_dialects"]
        assert {"dialect": "THOUGHTSPOT", "expression": "variance ( [ORDERS::AMOUNT] )"} \
            in variance_metric["expression"]["nonportable_dialects"]
        assert {"dialect": "ANSI_SQL", "expression": "VARIANCE(orders.amount)"} \
            in variance_metric["expression"]["nonportable_dialects"]

    @pytest.mark.parametrize("expr", [
        "sum(   [A::x]  )",
        "sum(\n  [A::x]\n)",
        "count ( [A::x] )",
    ])
    def test_the_thoughtspot_entry_is_the_verbatim_formula_expr(self, expr):
        # The no-op (aggregate-formula) shape must carry the exact source text,
        # untouched — never a reconstruction — even under adversarial whitespace,
        # and even though a *different* column-level aggregation is present and
        # must be discarded rather than applied.
        log = IssueLog()
        formulas = {"formula_Weird": {"id": "formula_Weird", "expr": expr}}
        metric = convert_metric(
            {"name": "Weird", "formula_id": "formula_Weird",
             "properties": {"column_type": "MEASURE", "aggregation": "MAX"}},
            formulas, self._table, _resolve, log,
        )
        thoughtspot_entries = [
            d for d in metric["expression"]["nonportable_dialects"] if d["dialect"] == "THOUGHTSPOT"
        ]
        assert thoughtspot_entries == [{"dialect": "THOUGHTSPOT", "expression": expr}]

    def test_a_metric_name_that_normalises_differently_stashes_the_exact_name(self):
        log = IssueLog()
        metric = convert_metric(
            {"name": "Gross Margin %!!", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "SUM"}},
            {}, self._table, _resolve, log,
        )
        assert metric["name"] == "gross_margin"
        assert "label" not in metric  # metrics have no label field
        assert stash.read_stash(metric)[STASH_TML_NAME] == "Gross Margin %!!"

    def test_a_metric_that_needs_neither_tml_name_nor_shape_stashes_nothing(self):
        # A converted document stays clean where ThoughtSpot added nothing.
        # Both conditions have to hold at once here: the name must normalise to
        # itself, AND the shape must be the "formula" default — the one shape
        # that needs no stash entry, because it is also what a document with no
        # stash defaults to on the way back.
        log = IssueLog()
        formulas = {"formula_Revenue": {"id": "formula_Revenue", "expr": "sum ( [A::x] )"}}
        metric = convert_metric(
            {"name": "revenue", "formula_id": "formula_Revenue",
             "properties": {"column_type": "MEASURE", "aggregation": "NONE"}},
            formulas, self._table, _resolve, log,
        )
        assert metric["name"] == "revenue"
        assert "custom_extensions" not in metric

    def test_shape_is_stashed_even_when_the_name_is_unchanged(self):
        # A column_id metric is shape `column_aggregation`, not the default
        # `formula` — it needs the stash entry regardless of whether the name
        # also needed one, so an unchanged name must not suppress it.
        log = IssueLog()
        metric = convert_metric(
            {"name": "amount", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "SUM"}},
            {}, self._table, _resolve, log,
        )
        assert metric["name"] == "amount"
        payload = stash.read_stash(metric)
        assert payload[METRIC_STASH_SHAPE] == "column_aggregation"
        assert STASH_TML_NAME not in payload

    def test_each_shape_is_stashed_with_its_own_enum_value(self):
        # Pins all three enum spellings the stash schema defines, and confirms
        # each survives a read_stash round trip. The "formula" shape is the one
        # value that is never written (see the empty-payload test above), so its
        # absence here is itself the assertion for that row.
        log = IssueLog()
        column_aggregation_metric = convert_metric(
            {"name": "Total Amount", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "SUM"}},
            {}, self._table, _resolve, log,
        )
        formulas = {"formula_Net": {"id": "formula_Net", "expr": "[A::x] - [A::y]"}}
        scalar_plus_aggregation_metric = convert_metric(
            {"name": "Average Net", "formula_id": "formula_Net",
             "properties": {"column_type": "MEASURE", "aggregation": "AVERAGE"}},
            formulas, self._table, _resolve, log,
        )
        formulas = {"formula_Sum": {"id": "formula_Sum", "expr": "sum ( [A::x] )"}}
        formula_metric = convert_metric(
            {"name": "Odd Max Of Sum", "formula_id": "formula_Sum",
             "properties": {"column_type": "MEASURE", "aggregation": "MAX"}},
            formulas, self._table, _resolve, log,
        )

        assert stash.read_stash(column_aggregation_metric)[METRIC_STASH_SHAPE] == "column_aggregation"
        assert (
            stash.read_stash(scalar_plus_aggregation_metric)[METRIC_STASH_SHAPE]
            == "scalar_formula_plus_aggregation"
        )
        assert METRIC_STASH_SHAPE not in stash.read_stash(formula_metric)

    def test_datatype_is_emitted_only_for_a_bare_aggregate_over_a_typed_column(self):
        log = IssueLog()

        count_metric = convert_metric(
            {"name": "Order Count", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "COUNT"}},
            {}, self._table, _resolve, log,
        )
        count_distinct_metric = convert_metric(
            {"name": "Distinct Count", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "COUNT_DISTINCT"}},
            {}, self._table, _resolve, log,
        )
        sum_metric = convert_metric(
            {"name": "Total", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "SUM"}},
            {}, self._table, _resolve, log,
        )
        formulas = {"formula_Sum": {"id": "formula_Sum", "expr": "sum ( [A::x] )"}}
        formula_metric = convert_metric(
            {"name": "Formula Total", "formula_id": "formula_Sum",
             "properties": {"column_type": "MEASURE", "aggregation": "NONE"}},
            formulas, self._table, _resolve, log,
        )

        assert count_metric["datatype"] == "Integer"
        assert count_distinct_metric["datatype"] == "Integer"
        assert sum_metric["datatype"] == "Decimal"  # the physical column's own mapped type
        assert "datatype" not in formula_metric  # a formula has no declared type anywhere

    def test_a_formula_id_with_no_matching_formulas_entry_raises_an_issue(self):
        log = IssueLog()
        metric = convert_metric(
            {"name": "Orphan", "formula_id": "formula_Nonexistent",
             "properties": {"column_type": "MEASURE", "aggregation": "SUM"}},
            {}, self._table, _resolve, log,
        )
        assert metric is None
        issues = log.as_dicts()
        assert len(issues) == 1
        assert "Orphan" in issues[0]["message"]
        assert "formula_Nonexistent" in issues[0]["message"]

    # -- Tests of my own, beyond everything specified above. --
    #
    # 1. An unrecognised `aggregation` value must not raise KeyError. A missing
    #    formula_id is already guarded against a bare KeyError above; the
    #    _AGGREGATION lookup is exactly the same shape of hazard on a different
    #    dict: a malformed or newer-than-this-converter TML value hitting an
    #    unguarded lookup would crash the whole conversion instead of degrading
    #    one metric. Chosen because it is the most direct sibling of a failure
    #    mode already treated as important elsewhere in this suite, just applied
    #    to a different lookup.
    def test_an_unrecognised_aggregation_value_logs_and_falls_back_to_none(self):
        log = IssueLog()
        metric = convert_metric(
            {"name": "Mystery", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE", "aggregation": "BOGUS"}},
            {}, self._table, _resolve, log,
        )
        assert metric is not None
        assert metric["expression"]["nonportable_dialects"] == [
            {"dialect": "THOUGHTSPOT", "expression": "[ORDERS::AMOUNT]"},
            {"dialect": "ANSI_SQL", "expression": "orders.amount"},
        ]
        issues = log.as_dicts()
        assert len(issues) == 1
        assert "BOGUS" in issues[0]["message"]

    # 2. An ATTRIBUTE column must not become a metric. Building one for it here
    #    would surface the same TML column as two competing Ossie objects (a field
    #    from convert_field and a metric from here) once a future caller runs both
    #    functions over every columns[] entry, so this boundary needs to be
    #    enforced on this function's own side, not only on convert_field's
    #    ATTRIBUTE-only check.
    def test_an_attribute_column_is_not_a_metric(self):
        log = IssueLog()
        assert convert_metric(
            {"name": "Amount", "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "ATTRIBUTE"}},
            {}, self._table, _resolve, log,
        ) is None
        assert log.as_dicts() == []

    # -- One more, mirroring convert_field's own coverage of the same shape. --
    def test_neither_column_id_nor_formula_id_logs_and_returns_none(self):
        log = IssueLog()
        metric = convert_metric(
            {"name": "Nothing", "properties": {"column_type": "MEASURE"}},
            {}, self._table, _resolve, log,
        )
        assert metric is None
        issues = log.as_dicts()
        assert len(issues) == 1
        assert "column_id" in issues[0]["message"]
        assert "formula_id" in issues[0]["message"]

    # -- A guard against silent double aggregation, narrowed to the one shape
    # -- worth a warning: an aggregate nested inside a still-scalar outer call.
    # -- An aggregate *as the outer call* (sum(...), group_aggregate(...), ...)
    # -- is the documented, common no-op ThoughtSpot's UI produces routinely,
    # -- and must stay silent -- warning there would fire on a large fraction
    # -- of ordinary, correct metrics.
    @pytest.mark.parametrize("expr", [
        "sum ( [T::x] )",
        "average ( [T::x] )",
        "unique count ( [T::x] )",
        "group_aggregate ( sum ( [T::x] ) , query_groups ( ) , query_filters ( ) )",
    ])
    def test_an_aggregate_outer_call_is_silent_even_with_a_redundant_aggregation(self, expr):
        log = IssueLog()
        formulas = {"formula_X": {"id": "formula_X", "expr": expr}}
        metric = convert_metric(
            {"name": "X", "formula_id": "formula_X",
             "properties": {"column_type": "MEASURE", "aggregation": "SUM"}},
            formulas, self._table, _resolve, log,
        )
        thoughtspot_entries = [
            d for d in metric["expression"]["nonportable_dialects"] if d["dialect"] == "THOUGHTSPOT"
        ]
        assert thoughtspot_entries == [{"dialect": "THOUGHTSPOT", "expression": expr}]
        assert not any(i["severity"] == "WARNING" for i in log.as_dicts())

    def test_an_aggregate_nested_inside_a_scalar_wrapper_does_not_get_double_aggregated(self):
        # The case an outer-call-only check cannot catch: round's own outer call
        # is scalar, but sum is buried one level inside it -- the one shape
        # where a reader might expect composition and not get it, so it is the
        # one shape worth a warning.
        log = IssueLog()
        formulas = {"formula_R": {"id": "formula_R", "expr": "round ( sum ( [T::x] ) , 2 )"}}
        metric = convert_metric(
            {"name": "Rounded", "formula_id": "formula_R",
             "properties": {"column_type": "MEASURE", "aggregation": "AVERAGE"}},
            formulas, self._table, _resolve, log,
        )
        thoughtspot_entries = [
            d for d in metric["expression"]["nonportable_dialects"] if d["dialect"] == "THOUGHTSPOT"
        ]
        assert thoughtspot_entries == [
            {"dialect": "THOUGHTSPOT", "expression": "round ( sum ( [T::x] ) , 2 )"}
        ]
        warnings = [i for i in log.as_dicts() if i["severity"] == "WARNING"]
        assert len(warnings) == 1
        assert warnings[0]["code"] == "TS-METRIC-AGGREGATION-ALREADY-AGGREGATED"

    def test_group_aggregate_nested_inside_a_scalar_wrapper_also_warns_once(self):
        # Same shape as the round(sum(x), 2) case above, but with
        # group_aggregate as the buried aggregate rather than a bare sum --
        # confirming the nested-detection path recognises the broadened set,
        # not only the original eight TML-aggregation-mapped names.
        log = IssueLog()
        formulas = {"formula_GA": {"id": "formula_GA", "expr": (
            "round ( group_aggregate ( sum ( [T::x] ) , query_groups ( ) , "
            "query_filters ( ) ) , 2 )"
        )}}
        metric = convert_metric(
            {"name": "Rounded GA", "formula_id": "formula_GA",
             "properties": {"column_type": "MEASURE", "aggregation": "AVERAGE"}},
            formulas, self._table, _resolve, log,
        )
        thoughtspot_entries = [
            d for d in metric["expression"]["nonportable_dialects"] if d["dialect"] == "THOUGHTSPOT"
        ]
        assert thoughtspot_entries == [
            {"dialect": "THOUGHTSPOT", "expression": formulas["formula_GA"]["expr"]}
        ]
        assert not any(
            d["expression"].startswith("average (") for d in metric["expression"]["nonportable_dialects"]
        )
        warnings = [i for i in log.as_dicts() if i["severity"] == "WARNING"]
        assert len(warnings) == 1
        assert warnings[0]["code"] == "TS-METRIC-AGGREGATION-ALREADY-AGGREGATED"

    def test_a_genuinely_scalar_formula_still_composes_despite_the_new_guard(self):
        # The guard must not break the case this whole feature exists for.
        log = IssueLog()
        formulas = {"formula_Net": {"id": "formula_Net", "expr": "[A::x] - [A::y]"}}
        metric = convert_metric(
            {"name": "Average Net", "formula_id": "formula_Net",
             "properties": {"column_type": "MEASURE", "aggregation": "AVERAGE"}},
            formulas, self._table, _resolve, log,
        )
        thoughtspot_entries = [
            d for d in metric["expression"]["nonportable_dialects"] if d["dialect"] == "THOUGHTSPOT"
        ]
        assert thoughtspot_entries == [
            {"dialect": "THOUGHTSPOT", "expression": "average ( [A::x] - [A::y] )"}
        ]
        assert not any(
            i["code"] == "TS-METRIC-AGGREGATION-ALREADY-AGGREGATED" for i in log.as_dicts()
        )

    # -- Field/metric wording and codes must match the object being converted. --
    def test_a_missing_physical_column_on_a_metric_says_metric_not_field(self):
        log = IssueLog()
        metric = convert_metric(
            {"name": "Ghost Metric", "column_id": "ORDERS::NOPE",
             "properties": {"column_type": "MEASURE", "aggregation": "SUM"}},
            {}, self._table, _resolve, log,
        )
        assert metric is not None
        issues = log.as_dicts()
        assert any(i["code"] == "TS-METRIC-PHYSICAL-COLUMN-MISSING" for i in issues)
        assert all("field" not in i["message"] for i in issues)
        assert all("TS-FIELD-" not in i["code"] for i in issues)

    def test_a_non_portable_metric_expression_says_metric_not_field(self):
        log = IssueLog()
        formulas = {"formula_Net": {"id": "formula_Net", "expr": "[A::x] - [A::y]"}}
        metric = convert_metric(
            {"name": "Net", "formula_id": "formula_Net",
             "properties": {"column_type": "MEASURE", "aggregation": "NONE"}},
            formulas, self._table, _resolve, log,
        )
        assert metric is not None
        issues = log.as_dicts()
        thoughtspot_only = [i for i in issues if i["code"] == "TS-EXPR-THOUGHTSPOT-ONLY"]
        assert len(thoughtspot_only) == 1
        assert "metric" in thoughtspot_only[0]["message"]
        assert "field" not in thoughtspot_only[0]["message"]

    def test_field_side_wording_and_codes_are_unchanged(self):
        # The fix must not touch convert_field's own behaviour at all.
        log = IssueLog()
        field = convert_field(
            {"name": "Ghost", "column_id": "ORDERS::NOPE",
             "properties": {"column_type": "ATTRIBUTE"}},
            {}, self._table, _resolve, log,
        )
        assert field is not None
        issues = log.as_dicts()
        assert len(issues) == 1
        assert issues[0]["code"] == "TS-FIELD-PHYSICAL-COLUMN-MISSING"
        assert "field" in issues[0]["message"]


class TestConvertMetricMalformedName:
    """The metric-scope half of the same fix as
    `TestConvertFieldMalformedName` in test_tml_to_ossie_fields.py: a
    `columns[]` entry with no `name`, or a non-string `name`, used to raise a
    bare `KeyError`/`TypeError` out of `convert_metric` instead of degrading
    with an issue. See https://github.com/apache/ossie/issues/469.
    """

    def _table(self, name):
        return {"ORDERS": {"name": "ORDERS", "columns": [
            {"name": "AMOUNT", "db_column_name": "AMOUNT",
             "db_column_properties": {"data_type": "DOUBLE"}},
        ]}}.get(name)

    def test_a_column_with_no_name_logs_and_returns_none(self):
        log = IssueLog()
        metric = convert_metric(
            {"column_id": "ORDERS::AMOUNT", "properties": {"column_type": "MEASURE"}},
            {}, self._table, _resolve, log,
        )
        assert metric is None
        assert [i["code"] for i in log.as_dicts()] == ["TS-METRIC-NO-NAME"]

    @pytest.mark.parametrize("bad_name", [42, None, True, False, 3.5])
    def test_a_non_string_name_logs_and_returns_none(self, bad_name):
        log = IssueLog()
        metric = convert_metric(
            {"name": bad_name, "column_id": "ORDERS::AMOUNT",
             "properties": {"column_type": "MEASURE"}},
            {}, self._table, _resolve, log,
        )
        assert metric is None
        assert [i["code"] for i in log.as_dicts()] == ["TS-METRIC-NAME-INVALID"]


class TestContainsAggregateCall:
    """Layer (a) + (b) at the unit level: the broadened set, checked at any depth."""

    @pytest.mark.parametrize("expr", [
        "group_aggregate ( sum ( [T::x] ) , query_groups ( ) , query_filters ( ) )",
        "sql_number_aggregate_op ( 'STDDEV_POP({0})' , [T::x] )",
        "sql_int_aggregate_op ( 'COUNT({0})' , [T::x] )",
        "round ( sum ( [A::x] ) , 2 )",
        "sum ( [A::x] )",
        "unique count ( [A::x] )",
    ])
    def test_detected(self, expr):
        assert _contains_aggregate_call(expr) is True

    @pytest.mark.parametrize("expr", [
        "[A::x] - [A::y]",
        "least ( [A::x] , [A::y] )",
        "[ORDERS::AMOUNT]",
    ])
    def test_not_detected(self, expr):
        assert _contains_aggregate_call(expr) is False


class TestEveryGroupedAggregateIsRecognisedAsAlreadyAggregated:
    """The double-aggregation guard has to know the WHOLE aggregate vocabulary.

    `_AGGREGATE_CALL_NAMES` named `group_aggregate` alone, above a comment
    asserting "there is exactly one such construct", while the same package's
    reverse inventory registered four shorthands and two further
    `sql_*_aggregate_op` variants. A MEASURE column whose formula used any of
    them was classified as a scalar formula and had its own `aggregation`
    composed on top -- `sum ( group_sum ( ... ) )` -- with no issue raised.
    That is a wrong number, not a wrong spelling.

    Derived from the shared vocabulary rather than listed here, so a name added
    to the inventory is covered by this test without a second edit.
    """

    #: ThoughtSpot's grouped-aggregation functions, written out rather than read
    #: from the constant under test. The first version of this test parametrised
    #: itself from `GROUP_AGGREGATE_CALL_NAMES`, so it passed for ANY subset --
    #: a guard that cannot fire, the exact class it was written to prevent, and
    #: it duly passed while four of the nine were missing. Duplication is the
    #: point: this list is the oracle, and it must be maintained by hand against
    #: ThoughtSpot's formula reference.
    THOUGHTSPOT_GROUP_FUNCTIONS = (
        "group_aggregate", "group_average", "group_count", "group_max",
        "group_min", "group_stddev", "group_sum", "group_unique_count",
        "group_variance",
    )

    def test_the_constant_covers_every_thoughtspot_group_function(self):
        missing = sorted(set(self.THOUGHTSPOT_GROUP_FUNCTIONS) - GROUP_AGGREGATE_CALL_NAMES)
        assert not missing, (
            f"these grouped aggregates are not recognised as already-aggregated, "
            f"so a metric using one is double-aggregated silently: {missing}"
        )

    @pytest.mark.parametrize("call", THOUGHTSPOT_GROUP_FUNCTIONS)
    def test_a_grouped_aggregate_formula_is_not_wrapped_again(self, call):
        expr = f"{call} ( [ORDERS::Amount] , {{ [ORDERS::Region] }} , query_filters ( ) )"
        emitted = self._thoughtspot_expression_for(expr)
        assert emitted == expr, f"{call} was re-aggregated: {emitted!r}"

    @pytest.mark.parametrize("variant", sorted(
        v.value for v in Variant if v.value.endswith("_aggregate_op")
    ))
    def test_an_aggregate_passthrough_is_not_wrapped_again(self, variant):
        expr = f'{variant} ( "MAX({{0}})" , [ORDERS::Amount] )'
        emitted = self._thoughtspot_expression_for(expr)
        assert emitted == expr, f"{variant} was re-aggregated: {emitted!r}"

    @staticmethod
    def _thoughtspot_expression_for(expr):
        table = TmlDocument(kind="table", guid=None, body={
            "name": "ORDERS", "db": "D", "schema": "S", "db_table": "ORDERS",
            "connection": {"name": "C"},
            "columns": [
                {"name": "Amount", "db_column_name": "AMT",
                 "db_column_properties": {"data_type": "DOUBLE"}},
                {"name": "Region", "db_column_name": "RGN",
                 "db_column_properties": {"data_type": "VARCHAR"}},
            ]})
        model = TmlDocument(kind="model", guid=None, body={
            "name": "M", "model_tables": [{"name": "ORDERS"}],
            "formulas": [{"id": "f1", "name": "R", "expr": expr}],
            "columns": [{"name": "R", "formula_id": "f1",
                         "properties": {"column_type": "MEASURE", "aggregation": "SUM"}}]})
        result = convert(DocumentSet(model=model, tables=(table,)))
        for metric in result.model.get("metrics") or []:
            for entry in metric["expression"]["nonportable_dialects"]:
                if entry["dialect"] == "THOUGHTSPOT":
                    return entry["expression"]
        raise AssertionError("no THOUGHTSPOT dialect entry was emitted")


class TestTheSumDefaultOnlyAppliesWhereSumMeansSomething:
    """ThoughtSpot's implicit SUM for a MEASURE column with no `aggregation`
    is correct for a number and nonsense for anything else: a VARCHAR or DATE
    column marked MEASURE came out as `sum ( [t::col] )`, which is not a valid
    metric and which nothing warned about.

    Raised by @jbonofre reviewing apache/ossie#463, as the cost of the default
    that PR introduced.
    """

    @staticmethod
    def _table_with(data_type):
        def lookup(name):
            if name != "ORDERS":
                return None
            return {"name": "ORDERS", "columns": [
                {"name": "C", "db_column_name": "C",
                 "db_column_properties": {"data_type": data_type}},
            ]}
        return lookup

    @staticmethod
    def _convert(lookup, properties, log):
        return convert_metric(
            {"name": "C", "column_id": "ORDERS::C", "properties": properties},
            {}, lookup, _resolve, log,
        )

    @staticmethod
    def _thoughtspot(metric):
        return next(
            e["expression"] for e in metric["expression"]["nonportable_dialects"]
            if e["dialect"] == "THOUGHTSPOT"
        )

    @pytest.mark.parametrize("data_type", ["INT64", "DOUBLE", "FLOAT"])
    def test_a_numeric_column_still_gets_the_default(self, data_type):
        log = IssueLog()
        metric = self._convert(
            self._table_with(data_type), {"column_type": "MEASURE"}, log,
        )
        assert self._thoughtspot(metric) == "sum ( [ORDERS::C] )"
        assert not [i for i in log.as_dicts() if "NOT-SUMMABLE" in i["code"]]

    @pytest.mark.parametrize("data_type", ["VARCHAR", "DATE", "BOOL"])
    def test_a_non_summable_column_declines_the_default_and_says_so(self, data_type):
        log = IssueLog()
        metric = self._convert(
            self._table_with(data_type), {"column_type": "MEASURE"}, log,
        )
        assert self._thoughtspot(metric) == "[ORDERS::C]", "SUM was composed anyway"
        codes = [i["code"] for i in log.as_dicts()]
        assert "TS-METRIC-AGGREGATION-DEFAULT-NOT-SUMMABLE" in codes, codes

    @pytest.mark.parametrize(
        "aggregation,emitted",
        # The emitted spelling is TML's, not the enum's: COUNT_DISTINCT is
        # written `unique count`. Asserting the literal keeps this test honest
        # about what actually reaches a document.
        [("COUNT", "count"), ("COUNT_DISTINCT", "unique count"),
         ("SUM", "sum"), ("MIN", "min")],
    )
    def test_an_explicit_aggregation_is_never_second_guessed(self, aggregation, emitted):
        # The author said so. `count ( [t::name] )` over a VARCHAR is ordinary,
        # and even an odd choice is an instruction rather than a default.
        log = IssueLog()
        metric = self._convert(
            self._table_with("VARCHAR"),
            {"column_type": "MEASURE", "aggregation": aggregation}, log,
        )
        assert self._thoughtspot(metric) == f"{emitted} ( [ORDERS::C] )"
        assert not [i for i in log.as_dicts() if "NOT-SUMMABLE" in i["code"]]

    def test_an_undeclared_type_keeps_the_default(self):
        """The guard declines only on a type it can READ and knows is not
        summable. Withholding the default because a column declares no type
        would reintroduce the raw-per-row bug the default exists to fix -- the
        default's whole premise is that ThoughtSpot sums when nothing says
        otherwise, and 'no declared type' is not 'not a number'.
        """
        def lookup(name):
            return {"name": "ORDERS", "columns": [{"name": "C", "db_column_name": "C"}]}

        log = IssueLog()
        metric = self._convert(lookup, {"column_type": "MEASURE"}, log)
        assert self._thoughtspot(metric) == "sum ( [ORDERS::C] )"
        assert not [i for i in log.as_dicts() if "NOT-SUMMABLE" in i["code"]]

    def test_the_decline_does_not_duplicate_the_unmapped_datatype_warning(self):
        # The guard reads the physical datatype, and so does `_metric_datatype`
        # right after it. Reading it twice against the real log would report an
        # unmappable type twice for one column.
        def lookup(name):
            return {"name": "ORDERS", "columns": [
                {"name": "C", "db_column_name": "C",
                 "db_column_properties": {"data_type": "NOT_A_REAL_TYPE"}},
            ]}

        log = IssueLog()
        self._convert(lookup, {"column_type": "MEASURE"}, log)
        unmapped = [i for i in log.as_dicts() if "DATATYPE-UNMAPPED" in i["code"]]
        assert len(unmapped) <= 1, unmapped


class TestTheSummabilityAllowListIsComplete:
    """@jbonofre's review of apache/ossie-converters#18 asked whether an
    allow-list can lose a real numeric measure: if some numeric TML type maps
    to an Ossie type outside `_SUMMABLE_DATATYPES`, its SUM default is declined
    and the column comes back as raw per-row values -- the exact bug the
    default exists to prevent, in the silent direction.

    The answer is no, and this is the table-driven check he asked for: it walks
    the WHOLE TML -> Ossie map rather than a sample, so adding a numeric type
    to `datatypes._TO_OSSIE` without adding its Ossie name to
    `_SUMMABLE_DATATYPES` fails here.
    """

    #: Which TML types are numeric is a fact about ThoughtSpot, stated once.
    NUMERIC_TML_TYPES = {"INT64", "DOUBLE", "FLOAT"}

    def test_every_numeric_tml_type_maps_into_the_summable_set(self):
        from ossie_thoughtspot import datatypes
        from ossie_thoughtspot.tml_to_ossie import _SUMMABLE_DATATYPES

        unknown = self.NUMERIC_TML_TYPES - set(datatypes._TO_OSSIE)
        assert not unknown, f"NUMERIC_TML_TYPES names types the map does not have: {unknown}"
        lost = {
            tml_type: datatypes._TO_OSSIE[tml_type]
            for tml_type in self.NUMERIC_TML_TYPES
            if datatypes._TO_OSSIE[tml_type] not in _SUMMABLE_DATATYPES
        }
        assert not lost, (
            f"these numeric TML types map outside _SUMMABLE_DATATYPES, so a real "
            f"numeric measure would silently lose its SUM default: {lost}"
        )

    def test_every_non_numeric_tml_type_maps_outside_it(self):
        # The other half: a type that is not numeric must not be summable, or
        # the guard passes something it should have declined.
        from ossie_thoughtspot import datatypes
        from ossie_thoughtspot.tml_to_ossie import _SUMMABLE_DATATYPES

        wrong = {
            tml_type: ossie
            for tml_type, ossie in datatypes._TO_OSSIE.items()
            if tml_type not in self.NUMERIC_TML_TYPES and ossie in _SUMMABLE_DATATYPES
        }
        assert not wrong, f"non-numeric TML types treated as summable: {wrong}"

    @pytest.mark.parametrize("tml_type", sorted({"INT64", "DOUBLE", "FLOAT"}))
    def test_a_numeric_column_end_to_end_keeps_its_sum(self, tml_type):
        # The map check above is static. This drives the real code path, so a
        # guard that reads the type differently from `_TO_OSSIE` is caught too.
        def lookup(_name):
            return {"name": "ORDERS", "columns": [
                {"name": "C", "db_column_name": "C",
                 "db_column_properties": {"data_type": tml_type}}]}

        metric = convert_metric(
            {"name": "C", "column_id": "ORDERS::C",
             "properties": {"column_type": "MEASURE"}},
            {}, lookup, _resolve, IssueLog(),
        )
        emitted = next(e["expression"] for e in metric["expression"]["nonportable_dialects"]
                       if e["dialect"] == "THOUGHTSPOT")
        assert emitted == "sum ( [ORDERS::C] )", emitted

    def test_an_unmapped_type_keeps_the_default_rather_than_declining(self):
        # Why the allow-list cannot lose a numeric even in principle: the guard
        # declines only on a type it RECOGNISES as non-summable. A type outside
        # the map reads as unknown, and unknown keeps the default. A deny-list
        # would behave identically here; the allow-list is not the risk.
        def lookup(_name):
            return {"name": "ORDERS", "columns": [
                {"name": "C", "db_column_name": "C",
                 "db_column_properties": {"data_type": "NUMBER"}}]}

        log = IssueLog()
        metric = convert_metric(
            {"name": "C", "column_id": "ORDERS::C",
             "properties": {"column_type": "MEASURE"}},
            {}, lookup, _resolve, log,
        )
        emitted = next(e["expression"] for e in metric["expression"]["nonportable_dialects"]
                       if e["dialect"] == "THOUGHTSPOT")
        assert emitted == "sum ( [ORDERS::C] )", emitted
        assert not [i for i in log.as_dicts() if "NOT-SUMMABLE" in i["code"]]


class TestAnUntypedFormulaSaysSoWhenItTakesTheDefault:
    """A formula declares no datatype anywhere in TML, so the summability guard
    cannot follow it: `sum ( concat ( ... ) )` is composable and uncheckable.

    Declining instead would mean never defaulting any scalar formula, since
    none is ever typed -- so it composes and reports that it could not check.
    Raised by @jbonofre reviewing apache/ossie-converters#18.
    """

    @staticmethod
    def _lookup(_name):
        return {"name": "ORDERS", "columns": [
            {"name": "First", "db_column_name": "F",
             "db_column_properties": {"data_type": "VARCHAR"}}]}

    def _convert(self, properties, log, expr="concat ( [ORDERS::First] , 'x' )"):
        return convert_metric(
            {"name": "M", "formula_id": "f1", "properties": properties},
            {"f1": {"id": "f1", "name": "M", "expr": expr}},
            self._lookup, _resolve, log,
        )

    def test_a_defaulted_scalar_formula_composes_and_reports(self):
        log = IssueLog()
        metric = self._convert({"column_type": "MEASURE"}, log)
        emitted = next(e["expression"] for e in metric["expression"]["nonportable_dialects"]
                       if e["dialect"] == "THOUGHTSPOT")
        assert emitted == "sum ( concat ( [ORDERS::First] , 'x' ) )"
        codes = [i["code"] for i in log.as_dicts()]
        assert "TS-METRIC-AGGREGATION-DEFAULT-UNTYPED-FORMULA" in codes, codes

    def test_an_explicit_aggregation_is_not_reported(self):
        # The author said so; only the implicit default is uncheckable.
        log = IssueLog()
        self._convert({"column_type": "MEASURE", "aggregation": "SUM"}, log)
        assert not [i for i in log.as_dicts() if "UNTYPED-FORMULA" in i["code"]]

    def test_a_formula_that_already_aggregates_is_not_reported(self):
        # It never reaches the compose branch, so there is no default to warn
        # about -- warning here would fire on the commonest shape there is.
        log = IssueLog()
        self._convert({"column_type": "MEASURE"}, log, expr="sum ( [ORDERS::First] )")
        assert not [i for i in log.as_dicts() if "UNTYPED-FORMULA" in i["code"]]
