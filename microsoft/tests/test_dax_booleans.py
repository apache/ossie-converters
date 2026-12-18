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

"""Boolean comparisons and conditions: ``=`` and ``<>`` against TRUE, FALSE, BLANK() or
another boolean, a boolean as a condition, and NOT / AND / OR over booleans.

A BLANK boolean reads as FALSE in all of them. The expected results are the ones checked
in the Power BI service (DAX query view, 18 December 2026) over a table whose Paid column
holds TRUE, BLANK, FALSE, FALSE, as in ``msft/catalog/verified_in_power_bi.md``. The
executed tests count rows with Qty = 1 on each row, so a SUMX over Qty is the row count.
"""

import sqlite3

import pytest
import sqlglot

from ossie_microsoft._dax_to_sql import RowColumn, translate_column, translate_measure

ROWS = [
    # id, paid, qty, shipped, is_firm
    (1, True, 1, False, True),
    (2, None, 1, None, False),
    (3, False, 1, True, True),
    (4, False, 1, None, False),
]


def resolve(table, column):
    model = {
        ("Orders", "Paid"): ("Orders", "Paid", "Boolean"),
        ("Orders", "Qty"): ("Orders", "Qty", "Integer"),
        ("Orders", "Region"): ("Orders", "Region", "String"),
        ("Orders", "Select"): ("Orders", "Select", "Boolean"),
        ("Order Lines", "Qty"): ("Order Lines", "Qty", "Integer"),
        ("Order Lines", "Is Paid"): ("Order Lines", "Is Paid", "Boolean"),
    }
    return model.get((table, column))


COLUMNS = {
    "Paid": RowColumn("paid", None, "boolean"),
    "Shipped": RowColumn("shipped", None, "boolean"),
    "Is Firm": RowColumn("is_firm", None, "boolean", nullable=False),
}


def _parses_everywhere(sql):
    for dialect in (None, "databricks", "snowflake", "postgres", "duckdb"):
        sqlglot.parse_one(sql, read=dialect)


# --- golden SQL -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        # Measure: a boolean filter that narrows the context, as KEEPFILTERS or FILTER.
        ("CALCULATE(SUM('Orders'[Qty]), KEEPFILTERS('Orders'[Paid] = TRUE()))",
         "(SUM(Orders.Qty) FILTER (WHERE COALESCE(Orders.Paid, FALSE) = TRUE))"),
        ("CALCULATE(SUM('Orders'[Qty]), KEEPFILTERS('Orders'[Paid] = FALSE()))",
         "(SUM(Orders.Qty) FILTER (WHERE COALESCE(Orders.Paid, FALSE) = FALSE))"),
        ("CALCULATE(SUM('Orders'[Qty]), KEEPFILTERS('Orders'[Paid] <> TRUE()))",
         "(SUM(Orders.Qty) FILTER (WHERE COALESCE(Orders.Paid, FALSE) <> TRUE))"),
        ("CALCULATE(SUM('Orders'[Qty]), KEEPFILTERS(NOT('Orders'[Paid] = TRUE())))",
         "(SUM(Orders.Qty) FILTER (WHERE NOT COALESCE(Orders.Paid, FALSE) = TRUE))"),
        # A bare boolean column is its own condition; a BLANK one is FALSE.
        ("SUMX(FILTER('Orders', 'Orders'[Paid]), 'Orders'[Qty])",
         "(SUM(Orders.Qty) FILTER (WHERE COALESCE(Orders.Paid, FALSE)))"),
        ("SUMX(FILTER('Orders', NOT('Orders'[Paid])), 'Orders'[Qty])",
         "(SUM(Orders.Qty) FILTER (WHERE NOT COALESCE(Orders.Paid, FALSE)))"),
        ("SUMX(FILTER('Orders', 'Orders'[Paid] = TRUE() && 'Orders'[Qty] > 0), 'Orders'[Qty])",
         "(SUM(Orders.Qty) FILTER (WHERE COALESCE(Orders.Paid, FALSE) = TRUE AND "
         "COALESCE(Orders.Qty, 0) > 0))"),
        # Iterator row expression: IF on a boolean comparison.
        ("SUMX('Orders', IF('Orders'[Paid] = FALSE(), 'Orders'[Qty], 0))",
         "SUM(CASE WHEN COALESCE(Orders.Paid, FALSE) = FALSE THEN Orders.Qty ELSE 0 END)"),
        # Combinations: nested NOT / OR, and a comparison of two comparisons, keep parentheses.
        ("SUMX(FILTER('Orders', NOT('Orders'[Paid] || 'Orders'[Select])), 'Orders'[Qty])",
         "(SUM(Orders.Qty) FILTER (WHERE NOT (COALESCE(Orders.Paid, FALSE) OR "
         "COALESCE(Orders.\"Select\", FALSE))))"),
        ("SUMX(FILTER('Orders', ('Orders'[Paid] = TRUE()) = ('Orders'[Select] = FALSE())), "
         "'Orders'[Qty])",
         "(SUM(Orders.Qty) FILTER (WHERE (COALESCE(Orders.Paid, FALSE) = TRUE) = "
         "(COALESCE(Orders.\"Select\", FALSE) = FALSE)))"),
        # A quoted table name and a reserved column name are quoted, as everywhere else.
        ("CALCULATE(SUM('Order Lines'[Qty]), KEEPFILTERS('Order Lines'[Is Paid] = TRUE()))",
         '(SUM("Order Lines".Qty) FILTER (WHERE COALESCE("Order Lines"."Is Paid", FALSE) = TRUE))'),
        # BLANK() literals: a constant FALSE in the comparison and the logic.
        ("BLANK() = TRUE()", "FALSE = TRUE"),
        ("BLANK() = FALSE()", "FALSE = FALSE"),
        ("BLANK() <> TRUE()", "FALSE <> TRUE"),
        ("NOT(BLANK())", "NOT FALSE"),
        ("TRUE() && BLANK()", "TRUE AND FALSE"),
        ("FALSE() || BLANK()", "FALSE OR FALSE"),
        ('IF(BLANK(), "yes", "no")', "CASE WHEN COALESCE(NULL, 0) <> 0 THEN 'yes' ELSE 'no' END"),
    ],
)
def test_boolean_measures_translate(dax, sql):
    result, reason = translate_measure(dax, resolve, {})
    assert reason is None, reason
    assert result == sql
    _parses_everywhere(result)


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        # Calculated column: a nullable column is read as COALESCE(x, FALSE).
        ("IF([Paid] = FALSE(), 1, 0)",
         "CASE WHEN COALESCE(paid, FALSE) = FALSE THEN 1 ELSE 0 END"),
        ("IF([Paid] <> TRUE(), 1, 0)",
         "CASE WHEN COALESCE(paid, FALSE) <> TRUE THEN 1 ELSE 0 END"),
        ("IF([Paid], 1, 0)", "CASE WHEN COALESCE(paid, FALSE) THEN 1 ELSE 0 END"),
        ("SWITCH(TRUE(), [Paid] = TRUE(), 1, 0)",
         "CASE WHEN COALESCE(paid, FALSE) = TRUE THEN 1 ELSE 0 END"),
        ("IF([Paid] && NOT([Shipped]), 1, 0)",
         "CASE WHEN COALESCE(paid, FALSE) AND NOT COALESCE(shipped, FALSE) "
         "THEN 1 ELSE 0 END"),
        # A column declared isNullable: false keeps its plain SQL.
        ("IF([Is Firm] = TRUE(), 1, 0)", "CASE WHEN is_firm = TRUE THEN 1 ELSE 0 END"),
        # ISLOGICAL of a comparison is TRUE for any comparison result.
        ("IF(ISLOGICAL([Paid] = TRUE()), 1, 0)", "CASE WHEN TRUE THEN 1 ELSE 0 END"),
    ],
)
def test_boolean_calculated_columns_translate(dax, sql):
    result, reason = translate_column(dax, "Orders", COLUMNS)
    assert reason is None, reason
    assert result == sql
    _parses_everywhere(result)


def test_a_declared_boolean_column_takes_a_boolean_comparison_as_is():
    result, reason = translate_column("[Paid] = TRUE()", "Orders", COLUMNS, kind="boolean")
    assert reason is None, reason
    assert result == "COALESCE(paid, FALSE) = TRUE"


# --- refusals -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        # A boolean compares only with a boolean, TRUE, FALSE or BLANK(): not with a number.
        ("CALCULATE(SUM('Orders'[Qty]), KEEPFILTERS('Orders'[Paid] = 1))",
         "comparing a boolean with a number value"),
        ("SUMX(FILTER('Orders', 'Orders'[Paid] = 'Orders'[Qty]), 'Orders'[Qty])",
         "comparing a boolean with a number value"),
        ("SUMX(FILTER('Orders', 1 = 'Orders'[Paid]), 'Orders'[Qty])",
         "comparing a boolean with a number value"),
        ("SUMX(FILTER('Orders', 'Orders'[Paid] = \"TRUE\"), 'Orders'[Qty])",
         "comparing a boolean value with text"),
        # Ordering booleans is not in the verified set.
        ("SUMX(FILTER('Orders', 'Orders'[Paid] < TRUE()), 'Orders'[Qty])",
         "the < comparison of a boolean"),
        ("SUMX(FILTER('Orders', 'Orders'[Paid] >= FALSE()), 'Orders'[Qty])",
         "the >= comparison of a boolean"),
        # Strict == does not coerce, and is not translated for booleans.
        ("SUMX(FILTER('Orders', 'Orders'[Paid] == TRUE()), 'Orders'[Qty])",
         "arithmetic or comparison on a boolean value"),
        # A plain CALCULATE filter replaces the outer filter, so it stays refused.
        ("CALCULATE(SUM('Orders'[Qty]), 'Orders'[Paid] = TRUE())", "replaces the outer filter"),
        # A bare boolean column outside an iterator or filter is not a measure.
        ("'Orders'[Paid] = TRUE()", "bare column reference"),
        ("[Total] && TRUE()", "logical operand"),
    ],
)
def test_boolean_comparisons_refused_with_a_reason(dax, reason):
    result, message = translate_measure(dax, resolve, {"Total": "SUM('Orders'[Qty])"})
    assert result is None
    assert reason in message


def test_boolean_compared_with_a_number_column_is_refused_in_a_calculated_column():
    result, message = translate_column("IF([Paid] = 1, 1, 0)", "Orders", COLUMNS)
    assert result is None
    assert "comparing a boolean with a number value" in message


# --- executed: the Power BI results ----------------------------------------------------


def _run_sqlite(statement):
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE Orders (id INTEGER, paid INTEGER, qty INTEGER, shipped INTEGER, "
            "is_firm INTEGER)"
        )
        connection.executemany("INSERT INTO Orders VALUES (?, ?, ?, ?, ?)", ROWS)
        return connection.execute(statement).fetchall()
    finally:
        connection.close()


def _run_duckdb(statement):
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE Orders (id INTEGER, paid BOOLEAN, qty INTEGER, shipped BOOLEAN, "
            "is_firm BOOLEAN)"
        )
        connection.executemany("INSERT INTO Orders VALUES (?, ?, ?, ?, ?)", ROWS)
        return connection.execute(statement).fetchall()
    finally:
        connection.close()


ENGINES = {"sqlite": _run_sqlite, "duckdb": _run_duckdb}

#: Row counts from the Power BI service, over TRUE, BLANK, FALSE, FALSE (Qty 1 on each row).
ROW_COUNTS = [
    ("SUMX(FILTER('Orders', 'Orders'[Paid] = TRUE()), 'Orders'[Qty])", 1),
    ("SUMX(FILTER('Orders', 'Orders'[Paid] = FALSE()), 'Orders'[Qty])", 3),
    ("SUMX(FILTER('Orders', 'Orders'[Paid] <> TRUE()), 'Orders'[Qty])", 3),
    ("SUMX(FILTER('Orders', NOT('Orders'[Paid] = TRUE())), 'Orders'[Qty])", 3),
    ("SUMX(FILTER('Orders', 'Orders'[Paid]), 'Orders'[Qty])", 1),
    ("SUMX(FILTER('Orders', NOT('Orders'[Paid])), 'Orders'[Qty])", 3),
]

#: Constant results from the Power BI service, with the value each returned.
CONSTANTS = [
    ('BLANK() = TRUE()', False),
    ('BLANK() = FALSE()', True),
    ('BLANK() <> TRUE()', True),
    ('NOT(BLANK())', True),
    ('TRUE() && BLANK()', False),
    ('FALSE() || BLANK()', False),
    ('IF(BLANK(), "yes", "no")', "no"),
]


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
@pytest.mark.parametrize(("dax", "count"), ROW_COUNTS)
def test_row_counts_match_power_bi(engine, dax, count):
    sql, reason = translate_measure(dax, resolve, {})
    assert reason is None, reason
    rows = ENGINES[engine](f"SELECT ({sql}) FROM Orders")
    assert rows == [(count,)]


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
@pytest.mark.parametrize(("dax", "value"), CONSTANTS)
def test_blank_boolean_constants_match_power_bi(engine, dax, value):
    sql, reason = translate_measure(dax, resolve, {})
    assert reason is None, reason
    rows = ENGINES[engine](f"SELECT {sql}")
    assert rows[0][0] == value


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_calculated_columns_return_the_row_values(engine):
    # Paid is TRUE, BLANK, FALSE, FALSE: BLANK is FALSE for each expression below.
    cases = [
        ("IF([Paid] = FALSE(), 1, 0)", [0, 1, 1, 1]),
        ("IF([Paid], 1, 0)", [1, 0, 0, 0]),
        ("IF([Paid] <> TRUE(), 1, 0)", [0, 1, 1, 1]),
        ("IF([Paid] && NOT([Shipped]), 1, 0)", [1, 0, 0, 0]),
        ("IF([Is Firm] = TRUE(), 1, 0)", [1, 0, 1, 0]),
    ]
    for dax, expected in cases:
        sql, reason = translate_column(dax, "Orders", COLUMNS)
        assert reason is None, reason
        rows = ENGINES[engine](f"SELECT {sql} FROM Orders ORDER BY id")
        assert [int(row[0]) for row in rows] == expected, dax
