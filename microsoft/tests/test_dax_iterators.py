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

"""Tests for the X-iterators (SUMX, AVERAGEX, ...): the row expression is translated in
the row context of the iterated table and aggregated, as DAX does."""

import sqlite3

import pytest
import sqlglot

from ossie_microsoft._dax_to_sql import RowColumn, translate_column, translate_measure


def resolve(table, column):
    model = {
        ("Sales", "Qty"): ("Sales", "Qty", "Integer"),
        ("Sales", "Price"): ("Sales", "Price", "Decimal"),
        ("Sales", "Discount"): ("Sales", "Discount", "Decimal"),
        ("Sales", "Shipped"): ("Sales", "Shipped", "Date"),
        ("Sales", "Clock"): ("Sales", "Clock", "Time"),
        ("Sales", "Customer"): ("Sales", "Customer", "String"),
        ("Sales", "Paid"): ("Sales", "Paid", "Boolean"),
        ("Product", "Cost"): ("Product", "Cost", "Decimal"),
        ("Order Lines", "Qty"): ("Order Lines", "Qty", "Integer"),
    }
    return model.get((table, column))


def _parses_everywhere(sql):
    for dialect in (None, "databricks", "snowflake", "bigquery", "postgres", "duckdb"):
        sqlglot.parse_one(sql, read=dialect)


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("SUMX('Sales', 'Sales'[Qty] * 'Sales'[Price])", "SUM(Sales.Qty * Sales.Price)"),
        ("SUMX(Sales, Sales[Qty])", "SUM(Sales.Qty)"),
        ("SUMX('Order Lines', 'Order Lines'[Qty])", 'SUM("Order Lines".Qty)'),
        ("AVERAGEX('Sales', 'Sales'[Qty] * 'Sales'[Price])", "AVG(Sales.Qty * Sales.Price)"),
        ("MINX('Sales', 'Sales'[Price])", "MIN(Sales.Price)"),
        ("MAXX('Sales', 'Sales'[Shipped])", "MAX(Sales.Shipped)"),
        ("COUNTX('Sales', 'Sales'[Customer])", "COUNT(Sales.Customer)"),
        ("COUNTX('Sales', 'Sales'[Clock])", "COUNT(Sales.Clock)"),
        ("MINX('Sales', 'Sales'[Clock])", "MIN(Sales.Clock)"),
        ("MAXX('Sales', 'Sales'[Clock])", "MAX(Sales.Clock)"),
        ("MEDIANX('Sales', 'Sales'[Price] * 2)", "MEDIAN(Sales.Price * 2)"),
        ("PERCENTILEX.INC('Sales', 'Sales'[Price], 0.25)",
         "PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY Sales.Price)"),
        ("STDEVX.S('Sales', 'Sales'[Price])", "STDDEV_SAMP(Sales.Price)"),
        ("VARX.S('Sales', 'Sales'[Price])", "VAR_SAMP(Sales.Price)"),
        # Row-level BLANK rules: BLANK - x is -x, so each operand is COALESCEd and two
        # BLANKs stay BLANK (skipped by SUM, as in DAX).
        ("SUMX('Sales', 'Sales'[Price] - 'Sales'[Discount])",
         "SUM(CASE WHEN Sales.Price IS NULL AND Sales.Discount IS NULL THEN NULL "
         "ELSE COALESCE(Sales.Price, 0) - COALESCE(Sales.Discount, 0) END)"),
        ("SUMX('Sales', IF('Sales'[Qty] > 10, 'Sales'[Price], 0))",
         "SUM(CASE WHEN COALESCE(Sales.Qty, 0) > 10 THEN Sales.Price ELSE 0 END)"),
        # An iterator composes like any aggregate.
        ("DIVIDE(SUMX('Sales', 'Sales'[Qty] * 'Sales'[Price]), SUM('Sales'[Qty]))",
         "SUM(Sales.Qty * Sales.Price) / NULLIF(SUM(Sales.Qty), 0)"),
    ],
)
def test_iterators(dax, sql):
    assert translate_measure(dax, resolve) == (sql, None)
    _parses_everywhere(sql)


def test_sumx_follows_dax_blank_rules_on_sqlite():
    # Price - Discount per row: BLANK - 2 is -2, 5 - BLANK is 5, BLANK - BLANK is skipped.
    sql, _ = translate_measure("SUMX('Sales', 'Sales'[Price] - 'Sales'[Discount])", resolve)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Sales (Price REAL, Discount REAL)")
    connection.executemany(
        "INSERT INTO Sales VALUES (?, ?)", [(10, 1), (None, 2), (5, None), (None, None)]
    )
    assert connection.execute(f"SELECT {sql} FROM Sales").fetchone()[0] == 9 - 2 + 5
    connection.execute("DELETE FROM Sales")
    assert connection.execute(f"SELECT {sql} FROM Sales").fetchone()[0] is None  # BLANK


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        # The folded test drops its column, but the other column still reads the dataset.
        ("SUMX('Sales', IF(ISNUMBER('Sales'[Customer]), 1, 'Sales'[Qty]))",
         "SUM(CASE WHEN FALSE THEN 1 ELSE Sales.Qty END)"),
        ("SUMX('Sales', 'Sales'[Qty] * IF(ISNUMBER('Sales'[Customer]), 1, 0))",
         "SUM(Sales.Qty * CASE WHEN FALSE THEN 1 ELSE 0 END)"),
        # A type test that does not fold keeps its column in the SQL, so it still reads.
        ("SUMX('Sales', IF(ISTEXT('Sales'[Customer]), 1, 0))",
         "SUM(CASE WHEN Sales.Customer IS NOT NULL THEN 1 ELSE 0 END)"),
    ],
)
def test_a_row_expression_that_still_reads_a_column_translates(dax, sql):
    assert translate_measure(dax, resolve) == (sql, None)
    _parses_everywhere(sql)


def test_a_mixed_row_expression_sums_the_column_that_remains_on_sqlite():
    # DAX: ISNUMBER of text is FALSE, so each row contributes its Qty.
    sql, _ = translate_measure(
        "SUMX('Sales', IF(ISNUMBER('Sales'[Customer]), 1, 'Sales'[Qty]))", resolve
    )
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Sales (Qty INTEGER, Customer TEXT)")
    connection.executemany("INSERT INTO Sales VALUES (?, ?)", [(3, "a"), (4, None)])
    assert connection.execute(f"SELECT {sql} FROM Sales").fetchone()[0] == 7


@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        ("SUMX('Sales', 'Product'[Cost])", "needs RELATED"),
        ("SUMX('Sales', [Total])", "context transition"),
        ("SUMX('Sales', SUM('Sales'[Qty]))", "nested aggregation"),
        ("SUMX('Sales', SUMX('Sales', 'Sales'[Qty]))", "nested aggregation"),
        ("SUMX('Sales', 1)", "reads no column"),
        ("SUMX(VALUES('Sales'[Qty]), 'Sales'[Qty])", "table named directly"),
        # A type test that folds to a constant drops its column out of the SQL, so the
        # aggregate reads no dataset, as with SUMX('Sales', 1).
        ("COUNTAX('Sales', ISNUMBER('Sales'[Customer]))", "reads no column"),
        ("SUMX('Sales', IF(ISNUMBER('Sales'[Customer]), 1, 0))", "reads no column"),
        ("SUMX('Sales', IF(ISTEXT('Sales'[Qty]), 1, 0))", "reads no column"),
        ("SUMX('Sales', IF(ISNONTEXT('Sales'[Qty]), 1, 0))", "reads no column"),
        ("SUMX('Sales', IF(ISLOGICAL('Sales'[Qty]), 1, 0))", "reads no column"),
        ("SUMX('Sales', IF(ISBOOLEAN('Sales'[Qty]), 1, 0))", "reads no column"),
        ("SUMX('Sales', IF(ISNUMERIC('Sales'[Paid]), 1, 0))", "reads no column"),
        ("SUMX('Sales', IF(ISSTRING('Sales'[Qty]), 1, 0))", "reads no column"),
        ("SUMX('Sales', IF(ISNUMBER(ISTEXT('Sales'[Customer])), 1, 0))", "reads no column"),
        ("SUMX('Sales', 'Sales'[Customer])", "SUMX of a text row expression"),
        ("COUNTX('Sales', 'Sales'[Paid])", "COUNTX of a boolean row expression"),
        ("SUMX('Sales')", "takes 2 arguments"),
        ("PERCENTILEX.INC('Sales', 'Sales'[Price], 2)", "between 0 and 1"),
        ("SUMX('Sales', 'Sales'[Missing])", "does not resolve"),
        ("PERCENTILEX.EXC('Sales', 'Sales'[Price], 0.5)", "PERCENTILEX.EXC"),
        # DAX errors below two non-blank values; SQL's population forms give 0 for one row.
        ("STDEVX.P('Sales', 'Sales'[Price])", "STDEVX.P raises an error below two non-blank rows"),
        ("VARX.P('Sales', 'Sales'[Price])", "VARX.P raises an error below two non-blank rows"),
    ],
)
def test_iterator_refusals(dax, reason):
    sql, why = translate_measure(dax, resolve)
    assert sql is None
    assert reason in why, why


_K_ZERO = (
    "PERCENTILEX.INC with k = 0 is not translated: the DAX reference gives both the smallest "
    "value and an error for k = 0, and the result is not verified (k above 0 and at most 1 is "
    "translated)"
)
_K_RANGE = (
    "PERCENTILEX.INC is translated only with a literal k between 0 and 1 (DAX raises an error "
    "outside that range)"
)


# PERCENTILEX.INC(T, T[Val], 0) did not return in the Power BI service (DAX query view,
# 2026-12-18; cancelled after 2.5 minutes), and the DAX reference gives both the smallest
# value and an error for k = 0, so PERCENTILE_CONT(0) is not emitted.
@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        ("PERCENTILEX.INC('Sales', 'Sales'[Price], 0)", _K_ZERO),
        ("PERCENTILEX.INC('Sales', 'Sales'[Price], 0.0)", _K_ZERO),
        ("PERCENTILEX.INC('Sales', 'Sales'[Price], 0e0)", _K_ZERO),
        ("PERCENTILEX.INC(FILTER('Sales', 'Sales'[Qty] > 1), 'Sales'[Price], 0)", _K_ZERO),
        # Not a literal: refused by the literal rule, so no PERCENTILE_CONT(0) either.
        ("PERCENTILEX.INC('Sales', 'Sales'[Price], -0)", _K_RANGE),
        ("PERCENTILEX.INC('Sales', 'Sales'[Price], 1 - 1)", _K_RANGE),
    ],
)
def test_percentilex_inc_k_zero_is_refused(dax, reason):
    sql, why = translate_measure(dax, resolve)
    assert sql is None
    assert why == reason


def test_percentilex_inc_k_above_zero_still_translates():
    sql, why = translate_measure("PERCENTILEX.INC('Sales', 'Sales'[Price], 0.5)", resolve)
    assert why is None
    assert sql == "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY Sales.Price)"


def test_percentilex_exc_is_refused_at_k_zero_too():
    sql, why = translate_measure("PERCENTILEX.EXC('Sales', 'Sales'[Price], 0)", resolve)
    assert sql is None
    assert why == "PERCENTILEX.EXC has no faithful OSSIE_SQL_2026 equivalent"


def test_a_variable_is_not_a_table():
    sql, why = translate_measure("VAR t = 1 RETURN SUMX(t, 'Sales'[Qty])", resolve)
    assert sql is None
    assert "table named directly" in why


def test_iterators_are_refused_in_calculated_columns():
    columns = {"Qty": RowColumn("qty", None, "number")}
    sql, why = translate_column("SUMX('Orders', 'Orders'[Qty])", "Orders", columns)
    assert sql is None
    assert "ranges over a whole table" in why
