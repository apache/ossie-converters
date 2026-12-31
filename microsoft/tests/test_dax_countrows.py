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

"""COUNTROWS of the measure's own table, translated in that table's dataset-scoped metric.

COUNTROWS(table) counts the rows of a table, which COUNT(*) counts over the dataset. The
translation exists only in the dataset of that table: COUNT(*) reads no dataset, so a
model-scoped metric built on it has no grain (apache/ossie#1047). Where no row matches,
DAX returns BLANK, not 0 (checked in Power BI on 2026-12-18: COUNTROWS(FILTER(B, <no row
matches>)) is BLANK), so the count is wrapped in NULLIF(..., 0), and its NULL reads as BLANK.
"""

import sqlite3

import pytest
import sqlglot

from ossie_microsoft._dax_to_sql import (
    RowColumn,
    counts_rows,
    translate_column,
    translate_measure,
)
from ossie_microsoft._sql_to_dax import translate as translate_sql_to_dax

HOME = "Sales"

_ROWS = "NULLIF(COUNT(*), 0)"
_FILTERED_ROWS = "NULLIF((COUNT(*) FILTER (WHERE COALESCE(Quantity, 0) > 1)), 0)"


def resolve(table, column):
    model = {
        ("Sales", "Amount"): ("Sales", "Amount", "Decimal"),
        ("Sales", "Quantity"): ("Sales", "Quantity", "Integer"),
        ("Customer", "Discount"): ("Customer", "Discount", "Decimal"),
    }
    return model.get((table, column))


def _parses_everywhere(sql):
    for dialect in (None, "databricks", "snowflake", "bigquery", "postgres", "duckdb"):
        sqlglot.parse_one(sql, read=dialect)


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("COUNTROWS('Sales')", _ROWS),
        ("COUNTROWS(Sales)", _ROWS),
        # DAX table names are case-insensitive, so the table is the measure's own.
        ("COUNTROWS('sales')", _ROWS),
        ("COUNTROWS(FILTER('Sales', 'Sales'[Quantity] > 1))", _FILTERED_ROWS),
        ("COUNTROWS(FILTER(Sales, Sales[Quantity] > 1))", _FILTERED_ROWS),
        ("CALCULATE(COUNTROWS('Sales'), KEEPFILTERS('Sales'[Quantity] > 1))", _FILTERED_ROWS),
        ("CALCULATE(COUNTROWS('Sales'), FILTER('Sales', 'Sales'[Quantity] > 1))", _FILTERED_ROWS),
        (
            "COUNTROWS(FILTER('Sales', 'Sales'[Quantity] > 1 && 'Sales'[Amount] > 10))",
            "NULLIF((COUNT(*) FILTER (WHERE COALESCE(Quantity, 0) > 1 AND "
            "COALESCE(Amount, 0) > 10)), 0)",
        ),
        ("COUNTROWS('Sales') * 2", "NULLIF(COUNT(*), 0) * 2"),
        ("COUNTROWS('Sales') + 1", "COALESCE(NULLIF(COUNT(*), 0), 0) + 1"),
        (
            "DIVIDE(SUM('Sales'[Amount]), COUNTROWS('Sales'))",
            "SUM(Amount) / NULLIF(NULLIF(COUNT(*), 0), 0)",
        ),
    ],
)
def test_countrows_of_the_home_table_is_translated_by_rule(dax, sql):
    translated, reason = translate_measure(dax, resolve, dataset=HOME)
    assert reason is None
    assert translated == sql
    _parses_everywhere(translated)


def test_a_measure_reference_to_a_row_count_is_translated():
    translated, reason = translate_measure(
        "[Rows] * 2", resolve, {"Rows": "COUNTROWS('Sales')"}, dataset=HOME
    )
    assert reason is None
    assert translated == "NULLIF(COUNT(*), 0) * 2"


@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        ("COUNTROWS('Customer')", "counts the rows of 'Customer', not only its own table 'Sales'"),
        (
            "COUNTROWS(FILTER('Customer', 'Customer'[Discount] > 0))",
            "counts the rows of 'Customer', not only its own table 'Sales'",
        ),
        ("COUNTROWS(ALL('Sales'))", "another table expression (ALL, VALUES, ...)"),
        ("COUNTROWS(VALUES('Sales'[Region]))", "another table expression (ALL, VALUES, ...)"),
        (
            "COUNTROWS(FILTER(ALL('Sales'), 'Sales'[Quantity] > 1))",
            "another table expression (ALL, VALUES, ...)",
        ),
        # A variable named like the home table is a table expression, not the table.
        (
            "VAR Sales = FILTER('Sales', 'Sales'[Quantity] > 1) RETURN COUNTROWS(Sales)",
            "another table expression (ALL, VALUES, ...)",
        ),
        (
            "COUNTROWS(FILTER('Sales', 'Customer'[Discount] > 0))",
            "'Customer'[Discount] is a column of another table",
        ),
        ("COUNTROWS(FILTER('Sales', FALSE()))", "reads no column of 'Sales'"),
        ("COUNTROWS(FILTER('Sales'))", "FILTER takes a table and a condition"),
        ("COUNTROWS('Sales', 'Sales')", "takes one table"),
        ("COUNTROWS()", "takes one table"),
        (
            "CALCULATE(COUNTROWS('Sales'), KEEPFILTERS('Customer'[Discount] > 0))",
            "the measure reads 'Customer', not only its own table 'Sales'",
        ),
        ("SUMX('Sales', COUNTROWS('Sales'))", "nested aggregation"),
        ("COUNTBLANK('Sales'[Amount])", "reads no dataset"),
    ],
)
def test_countrows_refusals_in_a_dataset_scoped_metric(dax, reason):
    sql, why = translate_measure(dax, resolve, dataset=HOME)
    assert sql is None
    assert reason in why, why


@pytest.mark.parametrize(
    "dax",
    [
        "COUNTROWS('Sales')",
        "COUNTROWS(FILTER('Sales', 'Sales'[Quantity] > 1))",
        "COUNTROWS('Customer')",
    ],
)
def test_countrows_is_refused_at_model_level(dax):
    # Without a dataset the measure is model-scoped, where COUNT(*) reads no dataset.
    sql, reason = translate_measure(dax, resolve)
    assert sql is None
    assert "reads no dataset" in reason


def test_countrows_is_refused_in_a_calculated_column():
    columns = {"Amount": RowColumn("amount", None, "number")}
    sql, reason = translate_column("COUNTROWS('Sales')", "Sales", columns)
    assert sql is None
    assert "calculated column" in reason


# The rows of the table with a quantity of 1, 2 and 3; the filters below pick some of them,
# and the empty filter picks none. ``WHERE`` plays the filter context of the metric.
_ROWS_OF_SALES = [(10.0, 1), (20.0, 2), (30.0, 3)]


@pytest.mark.parametrize(
    ("dax", "where", "expected"),
    [
        ("COUNTROWS('Sales')", "1 = 1", 3),
        ("COUNTROWS('Sales')", "Quantity > 99", None),
        ("COUNTROWS(FILTER('Sales', 'Sales'[Quantity] > 1))", "1 = 1", 2),
        # Rows exist, but none satisfies the condition: DAX BLANK, not 0.
        ("COUNTROWS(FILTER('Sales', 'Sales'[Quantity] > 99))", "1 = 1", None),
        ("COUNTROWS(FILTER('Sales', 'Sales'[Quantity] > 1))", "Quantity > 99", None),
        ("CALCULATE(COUNTROWS('Sales'), KEEPFILTERS('Sales'[Quantity] > 2))", "1 = 1", 1),
        ("COUNTROWS('Sales') * 2", "Quantity > 99", None),
        # DAX: BLANK + 1 is 1, so the translation's COALESCE gives 1 with no rows.
        ("COUNTROWS('Sales') + 1", "Quantity > 99", 1),
        ("DIVIDE(SUM('Sales'[Amount]), COUNTROWS('Sales'))", "1 = 1", 20.0),
        ("DIVIDE(SUM('Sales'[Amount]), COUNTROWS('Sales'))", "Quantity > 99", None),
    ],
)
def test_countrows_executes_to_blank_where_no_row_matches(dax, where, expected):
    sql, reason = translate_measure(dax, resolve, dataset=HOME)
    assert reason is None, reason
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE Sales (Amount REAL, Quantity INTEGER)")
        connection.executemany("INSERT INTO Sales VALUES (?, ?)", _ROWS_OF_SALES)
        (value,) = connection.execute(f"SELECT {sql} FROM Sales WHERE {where}").fetchone()
    finally:
        connection.close()
    assert value == expected


def test_countrows_of_an_empty_table_is_blank():
    # From the docs, not run: Microsoft Learn and dax.guide both say a table with no rows gives
    # BLANK for COUNTROWS. The translation makes it NULL, which reads as BLANK.
    sql, reason = translate_measure("COUNTROWS('Sales')", resolve, dataset=HOME)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE Sales (Amount REAL, Quantity INTEGER)")
        (value,) = connection.execute(f"SELECT {sql} FROM Sales").fetchone()
    finally:
        connection.close()
    assert value is None


_ROW_COUNT_MEASURES = {"Orders": "COUNTROWS(Sales)", "Revenue": "SUM(Sales[Amount])"}


@pytest.mark.parametrize(
    ("dax", "expected"),
    [
        ("COUNTROWS(Sales)", True),
        ("VAR n = COUNTROWS(Sales) RETURN n", True),
        ("SUM(Sales[Amount]) + COUNTROWS(Sales)", True),
        ("SWITCH(TRUE(), COUNTROWS(Sales) > 1, 5, 0)", True),
        # A reference to a measure whose body counts rows counts rows: the translator expands
        # it, so the measure's translation is a row count of its own table.
        ("[Orders]", True),
        ("[Orders] * 2", True),
        ("SUM(Sales[Amount]) + [Orders]", True),
        # A reference to a measure without a row count, and a column named like one, do not.
        ("[Revenue] * 2", False),
        ("SUM(Sales[COUNTROWS])", False),
        ("SUM(Sales[Amount]", False),
    ],
)
def test_counts_rows_sees_a_row_count_inline_or_by_reference(dax, expected):
    assert counts_rows(dax, _ROW_COUNT_MEASURES) is expected


def test_counts_rows_without_the_measures_sees_only_the_inline_form():
    assert counts_rows("[Orders]") is False
    assert counts_rows("COUNTROWS(Sales)") is True


def test_counts_rows_finds_a_row_count_inside_a_cycle_of_measure_references():
    # A and B reference each other; A also counts rows. The walk must stop at the repeated
    # reference and still see the row count, rather than recursing until it gives up.
    cycle = {"A": "[B] + COUNTROWS(Sales)", "B": "[A] * 2"}
    assert counts_rows("[A]", cycle) is True
    assert counts_rows("[B]", {"A": "[B] + 1", "B": "[A] * 2"}) is False


@pytest.mark.parametrize(
    "dax", ["COUNTROWS(Sales)", "COUNTROWS(FILTER(Sales, Sales[Quantity] > 1))"]
)
def test_a_row_count_round_trips_to_the_same_blank_on_an_empty_table(dax):
    # DAX -> SQL -> DAX: the translation is NULL where no row matches, and the reverse
    # translation maps that NULLIF(COUNT(*), 0) back to COUNTROWS, which is BLANK there.
    sql, reason = translate_measure(dax, resolve, dataset=HOME)
    assert reason is None
    back, why = translate_sql_to_dax(sql, "OSSIE_SQL_2026", lambda name: None, lambda: "Sales")
    if "FILTER" in dax:
        # The filter condition is not translated back: the DAX stays the source of truth.
        assert back is None and why
    else:
        assert back == "COUNTROWS('Sales')"
