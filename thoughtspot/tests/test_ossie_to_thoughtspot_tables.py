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

"""Tests for `build_table`: one Ossie dataset -> one Table or SQL View document.

Fixtures build raw Ossie dataset/field dicts directly, the same way
test_tml_to_ossie_fields.py builds raw TML column dicts -- `build_table`'s
input contract is the dataset dict, not any particular document it came from.
"""
import json

import pytest

from ossie_thoughtspot.constants import (
    DATASET_STASH_CONNECTION_NAME,
    DATASET_STASH_SOURCE_PARTS,
    DATASET_STASH_SOURCE_PARTS_DB,
    DATASET_STASH_SOURCE_PARTS_DB_TABLE,
    DATASET_STASH_SOURCE_PARTS_SCHEMA,
    DATASET_STASH_SQL_OUTPUT_COLUMNS,
    DATASET_STASH_TML_OBJECT,
    DATASET_STASH_TML_OBJECT_WITNESS,
    DATASET_STASH_UNSURFACED_COLUMNS,
    FIELD_STASH_DATA_TYPE,
    FIELD_STASH_DATA_TYPE_WITNESS,
    FIELD_STASH_DB_COLUMN_NAME,
    FIELD_STASH_DB_COLUMN_NAME_WITNESS,
)
from ossie_thoughtspot.issues import IssueLog
from ossie_thoughtspot.ossie_to_thoughtspot import build_table
from ossie_thoughtspot.ossie_to_thoughtspot import convert as to_tml
from ossie_thoughtspot.tml import DocumentSet, TmlDocument, dump_document, load_document
from ossie_thoughtspot.tml_to_ossie import convert as tml_to_ossie_convert


def _dump(document):
    return dump_document(document)


def _stash(**payload):
    return [{"vendor_name": "THOUGHTSPOT", "data": json.dumps({"_v": 1, **payload})}]


def _field(name, expression, *, label=None, datatype=None, description=None, field_stash=None):
    field: dict = {"name": name}
    if label is not None:
        field["label"] = label
    field["expression"] = {"nonportable_dialects": expression}
    if datatype is not None:
        field["datatype"] = datatype
    if description is not None:
        field["description"] = description
    if field_stash is not None:
        field["custom_extensions"] = _stash(**field_stash)
    return field


def _physical(name, identifier=None, **kwargs):
    """A field whose expression is a single bare SQL identifier -- the
    hand-authored shape of a physical column."""
    return _field(name, [{"dialect": "ANSI_SQL", "expression": identifier or name}], **kwargs)


def _round_tripped_physical(name, table, column, **kwargs):
    """A field whose expression is the THOUGHTSPOT-dialect verbatim bracket
    reference a prior TML -> Ossie trip would have produced."""
    return _field(name, [{"dialect": "THOUGHTSPOT", "expression": f"[{table}::{column}]"}], **kwargs)


def _computed(name, expr, **kwargs):
    return _field(name, [{"dialect": "THOUGHTSPOT", "expression": expr}], **kwargs)


def _dataset(name, source, fields=None, *, description=None, dataset_stash=None):
    dataset: dict = {"name": name, "source": source}
    if fields is not None:
        dataset["fields"] = fields
    if description is not None:
        dataset["description"] = description
    if dataset_stash is not None:
        dataset["custom_extensions"] = _stash(**dataset_stash)
    return dataset


class TestDbColumnName:
    def test_every_column_carries_db_column_name(self):
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS",
            fields=[_physical("order_date"), _physical("amount", "o_amount")],
            dataset_stash={DATASET_STASH_CONNECTION_NAME: "My Snowflake"},
        )
        table = build_table(dataset, IssueLog())
        assert table.kind == "table"
        columns = table.body["columns"]
        assert len(columns) == 2
        for column in columns:
            assert "db_column_name" in column
        assert columns[0] == {
            "name": "order_date",
            "db_column_name": "order_date",
            "db_column_properties": {"data_type": "INT64"},
        }
        assert columns[1]["db_column_name"] == "o_amount"

    def test_db_column_name_is_present_even_when_equal_to_name(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[_physical("status")])
        table = build_table(dataset, IssueLog())
        column = table.body["columns"][0]
        assert column["name"] == column["db_column_name"] == "status"

    def test_a_quoted_warehouse_column_is_unquoted_into_db_column_name(self):
        # A reserved word reaches the document quoted (`"on"`), because bare it
        # would not parse. `db_column_name` must carry the warehouse's own
        # spelling, so the quotes come back off -- left on, it would name a
        # column called `"on"`, quotes included, which no warehouse has.
        dataset = _dataset(
            "store", "TPCDS.PUBLIC.STORE", fields=[_physical("is_open", '"on"')]
        )
        table = build_table(dataset, IssueLog())
        assert table.body["columns"][0]["db_column_name"] == "on"

    def test_a_doubled_quote_inside_a_quoted_column_is_undoubled(self):
        # The forward direction writes a column displayed as `Size (")` as
        # `"Size ("")"`. Matching only non-quote characters rejected exactly
        # the strings this converter itself produces, so the field was not
        # recognised as physical at all and was dropped as untranslatable.
        dataset = _dataset(
            "parts", "SALES.PUBLIC.PARTS", fields=[_physical("size_in", '"Size ("")"')]
        )
        table = build_table(dataset, IssueLog())
        assert table.body["columns"][0]["db_column_name"] == 'Size (")'

    def test_a_foreign_vendor_dialect_still_supplies_db_column_name(self):
        """An Ossie document from another converter carries neither a
        THOUGHTSPOT dialect nor a ThoughtSpot stash, so the physical column can
        only come from the field's own `expression` -- which is exactly what
        core-spec PR #486 settles it to mean.

        `DATABRICKS` is the real case: `metric_view_to_ossie` emits its
        dimensions in that dialect, so this is the shape a
        TML -> Ossie -> Metric View -> Ossie -> TML trip hands back. Every
        other test on this path uses ANSI_SQL, which left the dialect-agnostic
        branch correct by construction and unproven.
        """
        field = _field(
            "total_amount",
            [{"dialect": "DATABRICKS", "expression": "o_totalprice"}],
            label="Total Amount",
        )
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[field])
        log = IssueLog()
        table = build_table(dataset, log)
        column = table.body["columns"][0]
        assert column["name"] == "Total Amount"
        assert column["db_column_name"] == "o_totalprice"
        assert not log.has_errors(), log.as_dicts()

    def test_a_round_tripped_bracket_reference_supplies_db_column_name(self):
        # A prior TML -> Ossie trip leaves the table's own physical column
        # *display* name inside the verbatim THOUGHTSPOT bracket, not in
        # label/name -- label/name are the Model's own display name, which
        # a computed field's surfacing column can set independently.
        field = _round_tripped_physical("order_date", "ORDERS", "O_ORDERDATE", label="Order Date")
        dataset = _dataset("ORDERS", "SALES.PUBLIC.ORDERS", fields=[field])
        log = IssueLog()
        table = build_table(dataset, log)
        column = table.body["columns"][0]
        assert column["name"] == "O_ORDERDATE"
        assert column["db_column_name"] == "O_ORDERDATE"
        # The default is reported, not silent -- see
        # TestRoundTripAgainstTheForwardDirection for the case where it is
        # wrong (the display name and the true db_column_name differed).
        assert any(i["code"] == "TS-FIELD-DB-COLUMN-NAME-ASSUMED" for i in log.as_dicts())

    def test_a_stashed_db_column_name_is_preferred_over_the_bracket_display_name(self):
        # The bracket names the table's display name ("Order Date"); the
        # field's own stash carries the true warehouse name separately when
        # the forward direction saw the two differ, and that value wins --
        # no assumption, no issue -- as long as its witness (the display
        # name it was recorded for) still matches.
        field = _round_tripped_physical(
            "order_date", "ORDERS", "Order Date",
            field_stash={
                FIELD_STASH_DB_COLUMN_NAME: "O_ORDERDATE",
                FIELD_STASH_DB_COLUMN_NAME_WITNESS: "Order Date",
            },
        )
        dataset = _dataset("ORDERS", "SALES.PUBLIC.ORDERS", fields=[field])
        log = IssueLog()
        table = build_table(dataset, log)
        column = table.body["columns"][0]
        assert column["name"] == "Order Date"
        assert column["db_column_name"] == "O_ORDERDATE"
        assert not [i for i in log.as_dicts() if i["code"] == "TS-FIELD-DB-COLUMN-NAME-ASSUMED"]
        assert not [i for i in log.as_dicts() if i["code"] == "TS-FIELD-DB-COLUMN-NAME-STALE"]

    def test_a_stashed_db_column_name_whose_witness_no_longer_matches_is_dropped(self):
        # The field was retargeted to a different physical column since the
        # stash was written (Amount -> Total Amount, the exact scenario a
        # retargeted reference produces) -- the stashed warehouse name
        # describes the OLD column and must not be applied to the new one.
        field = _round_tripped_physical(
            "amount", "ORDERS", "Total Amount",
            field_stash={
                FIELD_STASH_DB_COLUMN_NAME: "O_AMOUNT",
                FIELD_STASH_DB_COLUMN_NAME_WITNESS: "Amount",
            },
        )
        dataset = _dataset("ORDERS", "SALES.PUBLIC.ORDERS", fields=[field])
        log = IssueLog()
        table = build_table(dataset, log)
        column = table.body["columns"][0]
        assert column["name"] == "Total Amount"
        assert column["db_column_name"] == "Total Amount"
        assert any(i["code"] == "TS-FIELD-DB-COLUMN-NAME-STALE" for i in log.as_dicts())


class TestAmbiguousColumnReference:
    """A THOUGHTSPOT-dialect bracket whose table or column part itself
    contains "::" is genuinely ambiguous -- `split_column_ref` correctly
    refuses to guess which "::" is the real delimiter rather than silently
    mis-splitting one. That refusal must surface as a reported issue, not
    an uncaught exception out of `build_table`."""

    def test_an_ambiguous_bracket_is_reported_and_the_column_is_omitted(self):
        # format_column_ref("A::B", "y") produces "[A::B::y]" -- two
        # non-overlapping "::" delimiters, so identifiers.split_column_ref
        # raises rather than picking one.
        field = _round_tripped_physical("x", "A::B", "y")
        dataset = _dataset("A::B", "SALES.PUBLIC.WIDGETS", fields=[field])
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.body["columns"] == []
        issues = [i for i in log.as_dicts() if i["code"] == "TS-FIELD-COLUMN-REF-MALFORMED"]
        assert len(issues) == 1
        assert "[A::B::y]" in issues[0]["message"]

    def test_an_empty_table_part_is_reported_the_same_way(self):
        # format_column_ref("", "y") produces "[::y]" -- the bracket body
        # never matches the [TABLE::Column] shape at all (no non-empty table
        # part before a "::"), a different `split_column_ref` failure from
        # the genuinely ambiguous case above, caught and reported the same
        # way.
        field = _round_tripped_physical("x", "", "y")
        dataset = _dataset("", "SALES.PUBLIC.WIDGETS", fields=[field])
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.body["columns"] == []
        issues = [i for i in log.as_dicts() if i["code"] == "TS-FIELD-COLUMN-REF-MALFORMED"]
        assert len(issues) == 1
        assert "[::y]" in issues[0]["message"]


class TestDataTypeCompulsory:
    def test_a_datatype_less_field_still_gets_a_data_type(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[_physical("note")])
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.body["columns"][0]["db_column_properties"] == {"data_type": "INT64"}

    def test_a_declared_datatype_maps_through(self):
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS", fields=[_physical("amount", datatype="Integer")]
        )
        table = build_table(dataset, IssueLog())
        assert table.body["columns"][0]["db_column_properties"]["data_type"] == "INT64"


class TestDeclaredLoss:
    @pytest.mark.parametrize("datatype", ["Float", "Time", "DateTimeTz", "Opaque"])
    def test_each_declared_loss_datatype_raises_an_issue_naming_the_loss(self, datatype):
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS", fields=[_physical("field_a", datatype=datatype)]
        )
        log = IssueLog()
        build_table(dataset, log)
        issues = [i for i in log.as_dicts() if i["code"] == "TS-FIELD-DATATYPE-DECLARED-LOSS"]
        assert len(issues) == 1
        assert datatype in issues[0]["message"]

    def test_a_lossless_datatype_raises_no_declared_loss_issue(self):
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS", fields=[_physical("amount", datatype="Integer")]
        )
        log = IssueLog()
        build_table(dataset, log)
        assert not [i for i in log.as_dicts() if i["code"] == "TS-FIELD-DATATYPE-DECLARED-LOSS"]


class TestSourceSplitting:
    def test_a_three_part_source_splits_correctly(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS")
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.kind == "table"
        assert table.body["db"] == "SALES"
        assert table.body["schema"] == "PUBLIC"
        assert table.body["db_table"] == "ORDERS"
        assert not [i for i in log.as_dicts() if "SOURCE" in i["code"]]

    @pytest.mark.parametrize("source", ["SALES.ORDERS", "ORDERS"])
    def test_a_two_or_one_part_source_raises_an_issue_rather_than_a_malformed_table(self, source):
        dataset = _dataset("orders", source)
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.kind == "table"
        assert any(i["code"] == "TS-DATASET-SOURCE-MALFORMED" for i in log.as_dicts())

    def test_a_query_source_produces_a_sql_view_document(self):
        dataset = _dataset("recent_orders", "SELECT * FROM orders WHERE recent = true")
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.kind == "sql_view"
        assert table.body["sql_query"] == "SELECT * FROM orders WHERE recent = true"
        assert not [i for i in log.as_dicts() if "SOURCE" in i["code"]]

    def test_a_stashed_tml_object_overrides_a_looks_like_a_query_source(self):
        # A query that happens to be stored under a stashed sql_view kind
        # must not be re-classified by the whitespace heuristic. The witness
        # (the source it was stashed against) still matches, so the stash
        # wins even though this particular source's derived kind agrees
        # anyway -- see the next two tests for cases where it does not.
        source = "SELECT * FROM orders"
        dataset = _dataset(
            "recent_orders", source,
            dataset_stash={
                DATASET_STASH_TML_OBJECT: "sql_view",
                DATASET_STASH_TML_OBJECT_WITNESS: source,
            },
        )
        table = build_table(dataset, IssueLog())
        assert table.kind == "sql_view"

    def test_a_matching_witness_prefers_the_stash_over_a_disagreeing_derivation(self):
        # The source LOOKS like a plain table reference (_derive_kind would
        # call it "table"), but the stash says this dataset came from a
        # sql_view -- and its witness still matches the live source, so the
        # stash wins despite disagreeing with the heuristic.
        source = "SALES.PUBLIC.ORDERS"
        dataset = _dataset(
            "orders", source,
            dataset_stash={
                DATASET_STASH_TML_OBJECT: "sql_view",
                DATASET_STASH_TML_OBJECT_WITNESS: source,
            },
        )
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.kind == "sql_view"
        assert not any(i["code"] == "TS-DATASET-TML-OBJECT-STALE" for i in log.as_dicts())

    def test_a_stale_tml_object_witness_is_dropped_and_the_kind_re_derived(self):
        # The dataset's source has moved on since the stash was written (a
        # query rewritten into a table reference) -- reusing the stale kind
        # would silently misread the new source under the old rules.
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS",
            dataset_stash={
                DATASET_STASH_TML_OBJECT: "sql_view",
                DATASET_STASH_TML_OBJECT_WITNESS: "SELECT * FROM orders",
            },
        )
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.kind == "table"
        assert any(i["code"] == "TS-DATASET-TML-OBJECT-STALE" for i in log.as_dicts())

    def test_a_stashed_source_parts_entry_is_used_when_it_still_agrees(self):
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS",
            dataset_stash={
                DATASET_STASH_SOURCE_PARTS: {
                    DATASET_STASH_SOURCE_PARTS_DB: "SALES",
                    DATASET_STASH_SOURCE_PARTS_SCHEMA: "PUBLIC",
                    DATASET_STASH_SOURCE_PARTS_DB_TABLE: "ORDERS",
                }
            },
        )
        table = build_table(dataset, IssueLog())
        assert (table.body["db"], table.body["schema"], table.body["db_table"]) == (
            "SALES", "PUBLIC", "ORDERS",
        )

    def test_a_stale_stashed_source_parts_entry_is_dropped_and_re_derived(self):
        # The dataset's source has moved on since the stash was written --
        # reusing the stale parts would silently discard the edit.
        dataset = _dataset(
            "orders", "SALES.PUBLIC.RENAMED_ORDERS",
            dataset_stash={
                DATASET_STASH_SOURCE_PARTS: {
                    DATASET_STASH_SOURCE_PARTS_DB: "SALES",
                    DATASET_STASH_SOURCE_PARTS_SCHEMA: "PUBLIC",
                    DATASET_STASH_SOURCE_PARTS_DB_TABLE: "ORDERS",
                }
            },
        )
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.body["db_table"] == "RENAMED_ORDERS"
        assert any(i["code"] == "TS-DATASET-SOURCE-PARTS-STALE" for i in log.as_dicts())


class TestQuotedIdentifierIsNotMisreadAsAQuery:
    """A quoted identifier segment may legitimately contain whitespace
    (`"ORDER TABLE"`) -- classifying a source by "contains whitespace"
    alone would misread it as a query and emit an unimportable sql_view
    document with the whole dotted string as its query, with no issue to
    say so."""

    def test_a_quoted_identifier_with_a_space_is_still_a_table(self):
        dataset = _dataset("orders", 'SALES.PUBLIC."ORDER TABLE"')
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.kind == "table"
        assert (table.body["db"], table.body["schema"], table.body["db_table"]) == (
            "SALES", "PUBLIC", "ORDER TABLE",
        )
        assert not [i for i in log.as_dicts() if "SOURCE" in i["code"]]

    def test_an_ordinary_three_part_name_is_unaffected(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS")
        table = build_table(dataset, IssueLog())
        assert table.kind == "table"
        assert table.body["db_table"] == "ORDERS"

    def test_a_genuine_query_is_still_a_sql_view(self):
        dataset = _dataset("recent_orders", "SELECT * FROM orders WHERE recent = true")
        table = build_table(dataset, IssueLog())
        assert table.kind == "sql_view"


class TestConnectionDependentSpelling:
    def test_boolean_spelling_is_taken_from_the_stash_when_present(self):
        field = _physical(
            "is_active", datatype="Boolean",
            field_stash={FIELD_STASH_DATA_TYPE: "BOOL", FIELD_STASH_DATA_TYPE_WITNESS: "Boolean"},
        )
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[field])
        table = build_table(dataset, IssueLog())
        assert table.body["columns"][0]["db_column_properties"]["data_type"] == "BOOL"

    def test_boolean_spelling_defaults_when_no_stash_is_present(self):
        field = _physical("is_active", datatype="Boolean")
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[field])
        table = build_table(dataset, IssueLog())
        assert table.body["columns"][0]["db_column_properties"]["data_type"] == "BOOLEAN"

    def test_float_spelling_is_taken_from_the_stash_when_present(self):
        field = _physical(
            "weight", datatype="Float",
            field_stash={FIELD_STASH_DATA_TYPE: "FLOAT", FIELD_STASH_DATA_TYPE_WITNESS: "Float"},
        )
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[field])
        log = IssueLog()
        table = build_table(dataset, log)
        assert table.body["columns"][0]["db_column_properties"]["data_type"] == "FLOAT"
        # Still a declared loss -- the stash only fixes the spelling, not the
        # Float/Decimal collapse itself.
        assert any(i["code"] == "TS-FIELD-DATATYPE-DECLARED-LOSS" for i in log.as_dicts())

    def test_float_spelling_defaults_when_no_stash_is_present(self):
        field = _physical("weight", datatype="Float")
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[field])
        table = build_table(dataset, IssueLog())
        assert table.body["columns"][0]["db_column_properties"]["data_type"] == "DOUBLE"


class TestReload:
    def test_the_emitted_table_document_reloads(self):
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS",
            fields=[_physical("order_date"), _physical("amount")],
            dataset_stash={DATASET_STASH_CONNECTION_NAME: "My Snowflake"},
        )
        table = build_table(dataset, IssueLog())
        reloaded = load_document(_dump(table))
        assert reloaded.kind == "table"
        assert reloaded.body["name"] == dataset["name"]

    def test_the_emitted_sql_view_document_reloads(self):
        dataset = _dataset(
            "recent_orders", "SELECT * FROM orders",
            fields=[_physical("order_id")],
            dataset_stash={DATASET_STASH_CONNECTION_NAME: "My Snowflake"},
        )
        table = build_table(dataset, IssueLog())
        reloaded = load_document(_dump(table))
        assert reloaded.kind == "sql_view"
        assert reloaded.body["sql_query"] == "SELECT * FROM orders"


class TestConnectionFallback:
    def test_a_connection_name_argument_is_used_when_nothing_is_stashed(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS")
        table = build_table(dataset, IssueLog(), connection_name="Fallback Connection")
        assert table.body["connection"] == {"name": "Fallback Connection"}

    def test_a_stashed_connection_name_wins_over_the_argument(self):
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS", dataset_stash={DATASET_STASH_CONNECTION_NAME: "Stashed Connection"}
        )
        table = build_table(dataset, IssueLog(), connection_name="Fallback Connection")
        assert table.body["connection"] == {"name": "Stashed Connection"}

    def test_no_connection_at_all_omits_the_block_and_raises_an_issue(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS")
        log = IssueLog()
        table = build_table(dataset, log)
        assert "connection" not in table.body
        assert any(i["code"] == "TS-DATASET-CONNECTION-MISSING" for i in log.as_dicts())


# ---------------------------------------------------------------------------
# Own tests: the two shapes judged most likely to hide a real bug.
# ---------------------------------------------------------------------------

class TestComputedFieldsAreNotMisreadAsColumns:
    """A dataset with a genuine computed field mixed in among physical ones is
    exactly the input a Model-building step will hand this module in practice
    (a dataset's Ossie fields are not pre-sorted into physical vs. computed).
    Getting this wrong either drops a physical column or invents a column
    for a formula -- both produce a Table document a Model can silently
    reference incorrectly, one document kind an isolated single-field test
    would never exercise."""

    def test_a_computed_field_produces_no_table_column(self):
        physical = _physical("amount")
        computed = _computed("net_amount", "[ORDERS::amount] - [ORDERS::cost]")
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[physical, computed])
        table = build_table(dataset, IssueLog())
        names = {c["name"] for c in table.body["columns"]}
        assert names == {"amount"}

    def test_a_thoughtspot_only_aggregate_expression_is_also_skipped(self):
        # The THOUGHTSPOT dialect is present but is a function call, not a
        # bare reference -- must not be mistaken for a bracketed physical
        # column just because a bracket appears somewhere inside it.
        computed = _computed("total", "sum ( [ORDERS::amount] )")
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[computed])
        table = build_table(dataset, IssueLog())
        assert table.body["columns"] == []


class TestSqlViewColumnsUseOutputAliasNotDbColumnName:
    """SQL View columns bind to a query output alias (`sql_output_column`),
    never `db_column_name` -- a prior task shipped with SQL views completely
    broken while every existing test used a table document, because nothing
    exercised the SQL View column shape at all. These tests exist so that
    failure mode cannot repeat silently here."""

    def test_sql_view_columns_carry_sql_output_column_not_db_column_name(self):
        field = _physical("customer_id", "cust_id_out")
        dataset = _dataset("recent_orders", "SELECT cust_id_out FROM orders", fields=[field])
        table = build_table(dataset, IssueLog())
        column = table.body["sql_view_columns"][0]
        assert column["sql_output_column"] == "cust_id_out"
        assert "db_column_name" not in column

    def test_a_stashed_output_alias_wins_over_the_expressions_own_identifier(self):
        field = _round_tripped_physical("customer_id", "recent_orders", "customer_id")
        dataset = _dataset(
            "recent_orders", "SELECT cust_id_out AS customer_id FROM orders",
            fields=[field],
            dataset_stash={
                DATASET_STASH_TML_OBJECT: "sql_view",
                DATASET_STASH_SQL_OUTPUT_COLUMNS: {"customer_id": "cust_id_out"},
            },
        )
        table = build_table(dataset, IssueLog())
        column = table.body["sql_view_columns"][0]
        assert column["sql_output_column"] == "cust_id_out"

    def test_unsurfaced_columns_land_in_sql_view_columns_not_columns(self):
        dataset = _dataset(
            "recent_orders", "SELECT a, b FROM orders",
            dataset_stash={
                DATASET_STASH_TML_OBJECT: "sql_view",
                DATASET_STASH_UNSURFACED_COLUMNS: [
                    {"name": "b", "sql_output_column": "b",
                     "db_column_properties": {"data_type": "VARCHAR"}}
                ],
            },
        )
        table = build_table(dataset, IssueLog())
        assert "columns" not in table.body
        assert table.body["sql_view_columns"] == [
            {"name": "b", "sql_output_column": "b", "db_column_properties": {"data_type": "VARCHAR"}}
        ]


class TestUnsurfacedColumns:
    def test_unsurfaced_table_columns_are_restored_verbatim(self):
        dataset = _dataset(
            "orders", "SALES.PUBLIC.ORDERS",
            fields=[_physical("amount")],
            dataset_stash={
                DATASET_STASH_UNSURFACED_COLUMNS: [
                    {"name": "internal_flag", "db_column_name": "INTERNAL_FLAG",
                     "db_column_properties": {"data_type": "BOOLEAN"}}
                ]
            },
        )
        table = build_table(dataset, IssueLog())
        names = [c["name"] for c in table.body["columns"]]
        assert names == ["amount", "internal_flag"]

    def test_a_field_retargeted_onto_a_previously_unsurfaced_column_is_not_duplicated(self):
        # "Total Amount" was unsurfaced when the stash was written. The
        # field was then retargeted onto it ([ORDERS::Amount] ->
        # [ORDERS::Total Amount]) -- it is surfaced now, so blindly
        # restoring the stale unsurfaced_columns entry would emit it twice
        # under the same display name, which does not import.
        field = _round_tripped_physical(
            "amount", "ORDERS", "Total Amount",
            field_stash={
                FIELD_STASH_DB_COLUMN_NAME: "O_AMOUNT",
                FIELD_STASH_DB_COLUMN_NAME_WITNESS: "Amount",
            },
        )
        dataset = _dataset(
            "ORDERS", "SALES.PUBLIC.ORDERS",
            fields=[field],
            dataset_stash={
                DATASET_STASH_UNSURFACED_COLUMNS: [
                    {"name": "Total Amount", "db_column_name": "O_TOTAL_AMOUNT",
                     "db_column_properties": {"data_type": "DOUBLE"}},
                ],
            },
        )
        log = IssueLog()
        table = build_table(dataset, log)
        names = [c["name"] for c in table.body["columns"]]
        assert names == ["Total Amount"]
        assert len(names) == len(set(names))
        # The field itself was still retargeted (a real edit, correctly
        # reported) -- only the now-redundant unsurfaced duplicate is
        # dropped, and that drop is silent: nothing was lost, so there is
        # nothing to name in a SECOND issue about it.
        codes = [i["code"] for i in log.as_dicts()]
        assert codes.count("TS-FIELD-DB-COLUMN-NAME-STALE") == 1
        assert not any("unsurfaced" in i["message"].lower() for i in log.as_dicts())

    def test_an_unrelated_unsurfaced_column_is_unaffected_by_a_retarget_elsewhere(self):
        # A collision on ONE column must not suppress an unrelated
        # unsurfaced column that genuinely still has no live field.
        field = _round_tripped_physical(
            "amount", "ORDERS", "Total Amount",
            field_stash={
                FIELD_STASH_DB_COLUMN_NAME: "O_AMOUNT",
                FIELD_STASH_DB_COLUMN_NAME_WITNESS: "Amount",
            },
        )
        dataset = _dataset(
            "ORDERS", "SALES.PUBLIC.ORDERS",
            fields=[field],
            dataset_stash={
                DATASET_STASH_UNSURFACED_COLUMNS: [
                    {"name": "Total Amount", "db_column_name": "O_TOTAL_AMOUNT",
                     "db_column_properties": {"data_type": "DOUBLE"}},
                    {"name": "Internal Flag", "db_column_name": "INTERNAL_FLAG",
                     "db_column_properties": {"data_type": "BOOLEAN"}},
                ],
            },
        )
        table = build_table(dataset, IssueLog())
        names = [c["name"] for c in table.body["columns"]]
        assert names == ["Total Amount", "Internal Flag"]


class TestDatasetAiContextHasNoHomeInTml:
    """Table TML (both kinds) has no synonym or instruction field at all --
    this loss is unconditional, so it must always be reported, not only when
    some other recovery path happens to fail."""

    def test_a_string_ai_context_raises_an_issue(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[_physical("amount")])
        dataset["ai_context"] = "Use this table for revenue questions."
        log = IssueLog()
        build_table(dataset, log)
        assert any(i["code"] == "TS-DATASET-AI-CONTEXT-UNSUPPORTED" for i in log.as_dicts())

    def test_an_object_ai_context_also_raises_an_issue(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[_physical("amount")])
        dataset["ai_context"] = {"synonyms": ["sales"]}
        log = IssueLog()
        build_table(dataset, log)
        assert any(i["code"] == "TS-DATASET-AI-CONTEXT-UNSUPPORTED" for i in log.as_dicts())

    def test_no_ai_context_raises_nothing(self):
        dataset = _dataset("orders", "SALES.PUBLIC.ORDERS", fields=[_physical("amount")])
        log = IssueLog()
        build_table(dataset, log)
        assert not [i for i in log.as_dicts() if i["code"] == "TS-DATASET-AI-CONTEXT-UNSUPPORTED"]


class TestRoundTripAgainstTheForwardDirection:
    """Feed a real TML Table document through the forward direction and back
    through `build_table`, and compare against the original -- the strongest
    check available, because a unit test built from a hand-written Ossie
    fixture can be unknowingly wrong about what the forward direction
    actually produces."""

    def _model_and_table(self):
        table_doc = TmlDocument(
            kind="table",
            body={
                "name": "ORDERS",
                "db": "SALES", "schema": "PUBLIC", "db_table": "ORDERS",
                "connection": {"name": "My Snowflake"},
                "columns": [
                    {"name": "Order Date", "db_column_name": "O_ORDERDATE",
                     "db_column_properties": {"data_type": "DATE"}},
                    {"name": "Amount", "db_column_name": "O_AMOUNT",
                     "db_column_properties": {"data_type": "DOUBLE"}},
                    {"name": "Is Priority", "db_column_name": "O_IS_PRIORITY",
                     "db_column_properties": {"data_type": "BOOL"}},
                    {"name": "Internal Note", "db_column_name": "O_NOTE",
                     "db_column_properties": {"data_type": "VARCHAR"}},
                ],
            },
            guid=None,
        )
        model_doc = TmlDocument(
            kind="model",
            body={
                "name": "Sales Analytics",
                "model_tables": [{"name": "ORDERS"}],
                "columns": [
                    {"name": "Order Date", "column_id": "ORDERS::Order Date",
                     "properties": {"column_type": "ATTRIBUTE"}},
                    {"name": "Amount", "column_id": "ORDERS::Amount",
                     "properties": {"column_type": "ATTRIBUTE"}},
                    {"name": "Is Priority", "column_id": "ORDERS::Is Priority",
                     "properties": {"column_type": "ATTRIBUTE"}},
                    # "Internal Note" is deliberately not surfaced -- it must
                    # come back as an unsurfaced column, not a field.
                ],
            },
            guid=None,
        )
        return DocumentSet(model=model_doc, tables=(table_doc,)), table_doc

    def test_round_trip_reproduces_the_original_table_structurally(self):
        document_set, original = self._model_and_table()
        ossie = tml_to_ossie_convert(document_set)
        [dataset] = ossie.model["datasets"]

        log = IssueLog()
        rebuilt = build_table(dataset, log)

        assert rebuilt.kind == "table"
        assert rebuilt.body["name"] == original.body["name"]
        assert rebuilt.body["db"] == original.body["db"]
        assert rebuilt.body["schema"] == original.body["schema"]
        assert rebuilt.body["db_table"] == original.body["db_table"]
        assert rebuilt.body["connection"] == original.body["connection"]

        by_name = {c["name"]: c for c in rebuilt.body["columns"]}
        assert set(by_name) == {c["name"] for c in original.body["columns"]}
        for original_column in original.body["columns"]:
            rebuilt_column = by_name[original_column["name"]]
            assert rebuilt_column["db_column_properties"]["data_type"] == (
                original_column["db_column_properties"]["data_type"]
            )

        # "Internal Note" was never surfaced by the Model, so it round-trips
        # verbatim through unsurfaced_columns, db_column_name included.
        assert by_name["Internal Note"]["db_column_name"] == "O_NOTE"

        # "Order Date", "Amount" and "Is Priority" WERE surfaced, and each
        # has a display name that differs from its true db_column_name. The
        # forward direction stashes that true name separately for exactly
        # this case, and it round-trips exactly rather than falling back to
        # the display-name assumption. A hand-written fixture that happens
        # to set bracket-name equal to db_column_name would never expose a
        # regression here; only a real forward-then-reverse round trip does.
        assert by_name["Order Date"]["db_column_name"] == "O_ORDERDATE"
        assert by_name["Amount"]["db_column_name"] == "O_AMOUNT"
        assert by_name["Is Priority"]["db_column_name"] == "O_IS_PRIORITY"
        assert not [i for i in log.as_dicts() if i["code"] == "TS-FIELD-DB-COLUMN-NAME-ASSUMED"]


class TestPhysicalLabelCollisions:
    @pytest.mark.parametrize("label", ["Amount", "同一名稱"])
    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("local", [False, True])
    @pytest.mark.parametrize("view", [False, True])
    def test_metrics_keep_their_source_columns(self, label, reverse, local, view):
        fields = [
            {"name": name, "label": label, "datatype": "Integer", "expression": {"sql": raw}}
            for name, raw in [("mass", "weight"), ("fee", "cost")]
        ]
        if reverse:
            fields.reverse()
        source = "SELECT weight, cost FROM warehouse" if view else "shop.public.warehouse"
        dataset = _dataset("parcels", source, fields)
        doc = {"name": "shop", "version": "0.3.0.dev0", "datasets": [dataset]}
        prefix = "" if local else "parcels."
        (dataset if local else doc)["metrics"] = [
            {"name": f"total_{key}", "expression": {"sql": f"SUM({prefix}{key})"}}
            for key in ("mass", "fee")
        ]

        docs = to_tml(doc).documents
        table = docs.tables[0].body
        key = "sql_output_column" if view else "db_column_name"
        physical = {c[key]: c["name"] for c in table["sql_view_columns" if view else "columns"]}
        assert set(physical) == {"weight", "cost"}
        assert len(set(physical.values())) == 2
        model = docs.model.body
        ids = [c["column_id"] for c in model["columns"] if "column_id" in c]
        assert ids == [f"parcels::{physical[f['expression']['sql']]}" for f in fields]
        formulas = {f["name"]: f["expr"] for f in model["formulas"]}
        for metric, raw in [("total_mass", "weight"), ("total_fee", "cost")]:
            assert f"[parcels::{physical[raw]}]" in formulas[metric]
        assert [field["label"] for field in fields] == [label, label]

    def test_a_repeated_source_still_shares_one_column_and_suffixes_are_reserved(self):
        fields = [
            _physical("mass", "weight", label="Value"),
            _physical("fee", "cost", label="Value"),
            _physical("fee_again", "cost", label="Value"),
            _physical("other", "amount", label="Value_2"),
        ]
        table = build_table(_dataset("parcels", "warehouse", fields), IssueLog())
        assert [(c["name"], c["db_column_name"]) for c in table.body["columns"]] == [
            ("Value", "weight"), ("Value_3", "cost"), ("Value_2", "amount")
        ]

    def test_explicit_native_reference_keeps_its_original_name(self):
        fields = [
            _physical("mass", "weight", label="Cost"),
            _round_tripped_physical("fee", "parcels", "Cost"),
        ]
        table = build_table(_dataset("parcels", "warehouse", fields), IssueLog())
        assert [(c["name"], c["db_column_name"]) for c in table.body["columns"]] == [
            ("Cost_2", "weight"), ("Cost", "Cost")
        ]

    def test_portable_and_native_aliases_of_one_column_still_share_it(self):
        fields = [
            _physical("fee", "Cost", label="Cost"),
            _round_tripped_physical("other", "parcels", "Cost"),
        ]
        table = build_table(_dataset("parcels", "warehouse", fields), IssueLog())
        assert [c["name"] for c in table.body["columns"]] == ["Cost"]

    @pytest.mark.parametrize("view", [True, False])
    def test_only_a_view_uses_the_stashed_output_alias_to_identify_the_source(self, view):
        fields = [_physical("a", "weight", label="Qty"), _physical("b", "cost", label="Qty")]
        source = "SELECT weight AS amount FROM warehouse" if view else "shop.public.warehouse"
        dataset = _dataset("parcels", source, fields, dataset_stash={
            DATASET_STASH_SQL_OUTPUT_COLUMNS: {"a": "amount", "b": "amount"},
        })
        table = build_table(dataset, IssueLog())
        if view:
            assert [c["sql_output_column"] for c in table.body["sql_view_columns"]] == ["amount"]
        else:
            assert [c["db_column_name"] for c in table.body["columns"]] == ["weight", "cost"]

    def test_duplicate_display_names_alone_do_not_change_source_names(self):
        fields = [dict(_physical(name), display_name="數量") for name in ("weight", "cost")]
        table = build_table(_dataset("parcels", "warehouse", fields), IssueLog())
        assert [(c["name"], c["db_column_name"]) for c in table.body["columns"]] == [
            ("weight", "weight"), ("cost", "cost")
        ]

    @pytest.mark.parametrize("computed_first", [False, True])
    def test_computed_field_resolves_the_correct_physical_alias(self, computed_first):
        fields = [_physical("mass", "weight", label="Qty"), _physical("fee", "cost", label="Qty")]
        computed = {"name": "adjusted", "expression": {"sql": "fee + 1"}}
        fields.insert(0 if computed_first else len(fields), computed)
        docs = to_tml({
            "name": "shop", "version": "0.3.0.dev0",
            "datasets": [_dataset("parcels", "shop.public.warehouse", fields)],
        }).documents
        assert "[parcels::Qty_2]" in docs.model.body["formulas"][0]["expr"]


@pytest.mark.parametrize("view", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_shared_table_aliases_use_one_allocation_for_fields_and_formulas(view, reverse):
    source = "SELECT weight, cost FROM warehouse" if view else "shop.public.warehouse"
    datasets = []
    for name in ("a", "b"):
        fields = [_physical("x", "weight", label="Amount"), _physical("y", "cost", label="Amount")]
        if name == "b":
            fields.reverse()
        datasets.append(_dataset(name, source, fields, dataset_stash={"table_name": "warehouse", "alias": name}))
    if reverse:
        datasets.reverse()
    result = to_tml({
        "name": "shop", "datasets": datasets,
        "metrics": [{"name": f"total_{ds}_{field}", "expression": {"sql": f"SUM({ds}.{field})"}}
                    for ds in ("a", "b") for field in ("x", "y")],
    })
    assert "TS-TABLE-COLUMN-CONFLICT" not in [i["code"] for i in result.issues.as_dicts()]
    docs = result.documents
    assert len(docs.tables) == 1
    columns = docs.tables[0].body["sql_view_columns" if view else "columns"]
    assert len(columns) == 2
    physical = {c["sql_output_column" if view else "db_column_name"]: c["name"] for c in columns}
    assert len(set(physical.values())) == 2
    ids = [c["column_id"] for c in docs.model.body["columns"] if "column_id" in c]
    formulas = {f["name"]: f["expr"] for f in docs.model.body["formulas"]}
    expected = []
    for ds in datasets:
        for field in ds["fields"]:
            raw = {"x": "weight", "y": "cost"}[field["name"]]
            ref = f"{ds['name']}::{physical[raw]}"
            expected.append(ref)
            assert f"[{ref}]" in formulas[f"total_{ds['name']}_{field['name']}"]
    assert ids == expected


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_unquoted_sources_share_a_column_but_quoted_case_is_exact(native, reverse):
    first = _round_tripped_physical("x", "a", "Weight") if native else _physical("x", "Weight", label="Weight")
    fields = [first, _physical("y", "weight", label="Weight")]
    if reverse:
        fields.reverse()
    ds = _dataset("a", "shop.public.warehouse", fields)
    ds["metrics"] = [{"name": "total", "expression": {"sql": "SUM(source.WEIGHT)"}}]
    docs = to_tml({"name": "shop", "datasets": [ds]}).documents
    assert len(docs.tables[0].body["columns"]) == 1
    assert "[a::Weight]" in docs.model.body["formulas"][0]["expr"]
    ds["fields"] = [_physical("x", '"Weight"', label="W"), _physical("y", '"weight"', label="W")]
    ds["metrics"] = [{"name": "total", "expression": {"sql": 'SUM(source."weight")'}}]
    docs = to_tml({"name": "shop", "datasets": [ds]}).documents
    assert [c["db_column_name"] for c in docs.tables[0].body["columns"]] == ["Weight", "weight"]
    assert "[a::W_2]" in docs.model.body["formulas"][0]["expr"]


@pytest.mark.parametrize("other_alias", [False, True])
def test_generated_suffix_cannot_take_a_later_measure_name(other_alias):
    stash = {"table_name": "warehouse"}
    a = _dataset("a", "shop.public.warehouse", [
        _physical("x", "weight", label="Amount"), _physical("y", "cost", label="Amount")
    ], dataset_stash=stash)
    b = _dataset("b", "shop.public.warehouse", [], dataset_stash=stash)
    (b if other_alias else a)["metrics"] = [
        {"name": "total", "datatype": "Integer", "expression": {"sql": "AGG(source.Amount_2)"}}
    ]
    docs = to_tml({"name": "shop", "datasets": [a, b]}).documents
    columns = docs.tables[0].body["columns"]
    assert [(c["name"], c["db_column_name"]) for c in columns] == [
        ("Amount", "weight"), ("Amount_3", "cost"), ("Amount_2", "Amount_2")
    ]
    assert columns[-1]["properties"]["is_pre_aggregated_measure"]


@pytest.mark.parametrize("reverse", [False, True])
def test_recorded_sql_view_alias_beats_a_case_variant_fallback(reverse):
    fields = [_physical("x", "d", label="Day"), _physical("y", "d", label="Day")]
    if reverse:
        fields.reverse()
    ds = _dataset("a", "SELECT d AS D FROM warehouse", fields,
                  dataset_stash={DATASET_STASH_SQL_OUTPUT_COLUMNS: {"x": "D"}})
    columns = build_table(ds, IssueLog()).body["sql_view_columns"]
    assert [(c["name"], c["sql_output_column"]) for c in columns] == [("Day", "D")]


@pytest.mark.parametrize("view", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("names", [("maße", "masse"), ("masse", "maße"), ("cust", "Cust"), ("Amount", "amount")])
@pytest.mark.parametrize("shared_label", [False, True])
def test_metric_scopes_reject_ambiguous_names_independently_of_labels(view, reverse, names, shared_label):
    source = "SELECT weight, cost FROM warehouse" if view else "shop.public.warehouse"
    fields = [_physical(name, raw, label="Amount" if shared_label else raw)
              for name, raw in zip(names, ("weight", "cost"))]
    if reverse:
        fields.reverse()
    ds = _dataset("a", source, fields, dataset_stash={"table_name": "warehouse", "alias": "a"})
    ds["metrics"] = [{"name": "local", "expression": {"sql": f"SUM({names[1]})"}}]
    result = to_tml({
        "name": "shop", "datasets": [ds],
        "metrics": [{"name": "total", "expression": {"sql": f"SUM(a.{names[0].upper()})"}}],
    })
    docs = result.documents
    columns = docs.tables[0].body["sql_view_columns" if view else "columns"]
    physical = {c["sql_output_column" if view else "db_column_name"]: c["name"] for c in columns}
    assert len(set(physical.values())) == 2
    assert not docs.model.body.get("formulas")
    warnings = [i for i in result.issues.as_dicts() if i["code"] == "TS-EXPR-ANSI-UNRESOLVED"]
    assert len(warnings) == 2
    assert all("is ambiguous" in i["message"] for i in warnings)
    for operand in (names[1], f"a.{names[0].upper()}"):
        assert any(f"reference {operand!r} in" in i["message"] for i in warnings)


@pytest.mark.parametrize("operand", ["absent", "unavailable"])
def test_unavailable_metric_operand_is_not_ambiguous(operand):
    ds = _dataset("a", "shop.public.warehouse", [
        _physical("id", "id"),
        _field("unavailable", [{"dialect": "ANSI_SQL", "expression": "MISSING_FUNC(cost)"}]),
    ])
    ds["metrics"] = [{"name": "local", "expression": {"sql": f"SUM({operand})"}}]
    result = to_tml({"name": "shop", "datasets": [ds]})
    warnings = [i for i in result.issues.as_dicts() if i["code"] == "TS-EXPR-ANSI-UNRESOLVED"]
    assert len(warnings) == 1
    assert "does not resolve" in warnings[0]["message"]


@pytest.mark.parametrize("reverse", [False, True])
def test_metric_still_rejects_ambiguous_names_when_one_field_was_dropped(reverse):
    fields = [_field("maße", [{"dialect": "ANSI_SQL", "expression": "MISSING_FUNC(cost)"}]), _physical("masse", "cost")]
    if reverse:
        fields.reverse()
    ds = _dataset("a", "shop.public.warehouse", fields)
    ds["metrics"] = [{"name": "local", "expression": {"sql": "SUM(masse)"}}]
    result = to_tml({"name": "shop", "datasets": [ds], "metrics": [
        {"name": "total", "expression": {"sql": "SUM(a.masse)"}},
    ]})
    assert not result.documents.model.body.get("formulas")
    warnings = [i for i in result.issues.as_dicts() if i["code"] == "TS-EXPR-ANSI-UNRESOLVED"]
    assert len(warnings) == 2
    assert all("is ambiguous" in i["message"] for i in warnings)


def test_quoted_metric_operands_keep_their_own_binding():
    fields = [_physical("masse", "cost"), _physical("maße", "weight")]
    ds = _dataset("a", "shop.public.warehouse", fields)
    result = to_tml({"name": "shop", "datasets": [ds], "metrics": [
        {"name": "total", "expression": {"sql": 'SUM(a."maße")'}},
    ]})
    assert "[a::maße]" in result.documents.model.body["formulas"][0]["expr"]


@pytest.mark.parametrize("reverse_datasets", [False, True])
def test_metric_binding_is_local_to_each_dataset(reverse_datasets):
    fields = [_physical("maße", "weight"), _physical("masse", "cost")]
    datasets = [
        _dataset("a", "shop.public.orders", fields),
        _dataset("b", "shop.public.items", [_physical("masse", "cost")]),
    ]
    result = to_tml({
        "name": "shop", "datasets": datasets[::-1] if reverse_datasets else datasets,
        "metrics": [
            {"name": "quantity", "expression": {"sql": "SUM(a.masse)"}},
            {"name": "price", "expression": {"sql": "SUM(b.maße)"}},
        ],
    })
    formulas = {f["name"]: f["expr"] for f in result.documents.model.body["formulas"]}
    assert "quantity" not in formulas
    assert [i["code"] for i in result.issues.as_dicts()].count("TS-EXPR-ANSI-UNRESOLVED") == 1
    assert "[b::masse]" in formulas["price"]


@pytest.mark.parametrize("reverse", [False, True])
def test_ambiguous_operand_cannot_be_hidden_by_a_neighbouring_field(reverse):
    fields = [_physical("Amount", "weight"), _physical("amount", "cost"), _physical("fee", "tax")]
    if reverse:
        fields.reverse()
    ds = _dataset("a", "shop.public.warehouse", fields)
    ds["metrics"] = [
        {"name": "bad", "expression": {"sql": "SUM(fee + AMOUNT)"}},
        {"name": "good", "expression": {"sql": "SUM(FEE)"}},
    ]
    result = to_tml({"name": "shop", "datasets": [ds]})
    formulas = result.documents.model.body["formulas"]
    assert len(formulas) == 1
    assert "[a::fee]" in formulas[0]["expr"]
    assert [i["code"] for i in result.issues.as_dicts()].count("TS-EXPR-ANSI-UNRESOLVED") == 1


def test_third_spelling_does_not_restore_an_ambiguous_metric_binding():
    fields = [_physical("Amount", "weight"), _physical("amount", "cost"), _physical("AMOUNT", "tax")]
    ds = _dataset("a", "shop.public.warehouse", fields)
    ds["metrics"] = [{"name": "total", "expression": {"sql": "SUM(amount)"}}]
    result = to_tml({"name": "shop", "datasets": [ds]})
    assert not result.documents.model.body.get("formulas")
    assert [i["code"] for i in result.issues.as_dicts()].count("TS-EXPR-ANSI-UNRESOLVED") == 1
