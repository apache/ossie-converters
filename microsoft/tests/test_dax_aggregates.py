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

"""Tests for the column aggregates translated by rule: COUNT, DISTINCTCOUNT, MEDIAN,
PERCENTILE.INC and the STDEV / VAR family, and the aggregates refused with a reason."""

import sqlite3

import pytest
import sqlglot

from ossie_microsoft._dax_to_sql import RowColumn, translate_column, translate_measure


def resolve(table, column):
    model = {
        ("Sales", "Amount"): ("Sales", "Amount", "Decimal"),
        ("Sales", "Customer"): ("Sales", "Customer", "String"),
        ("Sales", "OrderDate"): ("Sales", "OrderDate", "Date"),
        ("Sales", "Clock"): ("Sales", "Clock", "Time"),
        ("Sales", "Paid"): ("Sales", "Paid", "Boolean"),
        ("Sales", "Note"): ("Sales", "Note", None),
        ("Order Lines", "Qty"): ("Order Lines", "Qty", "Integer"),
    }
    return model.get((table, column))


def _parses_everywhere(sql):
    for dialect in (None, "databricks", "snowflake", "bigquery", "postgres", "duckdb"):
        sqlglot.parse_one(sql, read=dialect)


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("COUNT('Sales'[Amount])", "COUNT(Sales.Amount)"),
        ("COUNT('Sales'[Customer])", "COUNT(Sales.Customer)"),
        ("COUNT('Sales'[OrderDate])", "COUNT(Sales.OrderDate)"),
        ("COUNT('Sales'[Clock])", "COUNT(Sales.Clock)"),
        (
            "DISTINCTCOUNT('Sales'[Customer])",
            "(COUNT(DISTINCT Sales.Customer) "
            "+ MAX(CASE WHEN Sales.Customer IS NULL THEN 1 ELSE 0 END))",
        ),
        (
            "DISTINCTCOUNT('Sales'[Paid])",
            "(COUNT(DISTINCT Sales.Paid) + MAX(CASE WHEN Sales.Paid IS NULL THEN 1 ELSE 0 END))",
        ),
        (
            "DISTINCTCOUNT('Sales'[Clock])",
            "(COUNT(DISTINCT Sales.Clock) "
            "+ MAX(CASE WHEN Sales.Clock IS NULL THEN 1 ELSE 0 END))",
        ),
        ("MEDIAN('Sales'[Amount])", "MEDIAN(Sales.Amount)"),
        ("MEDIAN('Order Lines'[Qty])", 'MEDIAN("Order Lines".Qty)'),
        ("PERCENTILE.INC('Sales'[Amount], 0.9)",
         "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY Sales.Amount)"),
        ("PERCENTILE.INC('Sales'[Amount], 1)",
         "PERCENTILE_CONT(1) WITHIN GROUP (ORDER BY Sales.Amount)"),
        ("STDEV.S('Sales'[Amount])", "STDDEV_SAMP(Sales.Amount)"),
        ("VAR.S('Sales'[Amount])", "VAR_SAMP(Sales.Amount)"),
        # They compose like the other aggregates: a count is a number that may be BLANK.
        ("DIVIDE(SUM('Sales'[Amount]), COUNT('Sales'[Customer]))",
         "SUM(Sales.Amount) / NULLIF(COUNT(Sales.Customer), 0)"),
        ("IF(MEDIAN('Sales'[Amount]) > 10, 1, 0)",
         "CASE WHEN COALESCE(MEDIAN(Sales.Amount), 0) > 10 THEN 1 ELSE 0 END"),
        # The DISTINCTCOUNT sum binds as one value: * multiplies the whole count.
        (
            "DISTINCTCOUNT('Sales'[Customer]) * 10",
            "(COUNT(DISTINCT Sales.Customer) "
            "+ MAX(CASE WHEN Sales.Customer IS NULL THEN 1 ELSE 0 END)) * 10",
        ),
    ],
)
def test_aggregates_translated_by_rule(dax, sql):
    assert translate_measure(dax, resolve) == (sql, None)
    _parses_everywhere(sql)


# Measures for the composition test: a DISTINCTCOUNT measure used by * and DIVIDE.
COMPOSED_MEASURES = {
    "Customers": "DISTINCTCOUNT('Sales'[Customer])",
    "Lines": "COUNTA('Sales'[Amount])",
}


@pytest.mark.parametrize(
    ("dax", "value"),
    [
        # Customer holds 'a', 'b' and BLANK: DISTINCTCOUNT is 3, COUNTA(Amount) is 1.
        ("DISTINCTCOUNT('Sales'[Customer]) * 10", 30),
        ("[Customers] * 10", 30),
        ("DIVIDE([Customers], [Lines])", 3),
        ("DIVIDE([Customers] * 10, [Lines])", 30),
    ],
)
def test_distinctcount_composes_as_one_value(dax, value):
    # Runs the emitted expression on SQLite; the BLANK row is the one the MAX term counts.
    sql, reason = translate_measure(dax, resolve, COMPOSED_MEASURES)
    assert reason is None, reason
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Sales (Customer TEXT, Amount NUMERIC)")
    rows = [("a", 1), ("b", None), (None, None)]
    connection.executemany("INSERT INTO Sales VALUES (?, ?)", rows)
    assert connection.execute(f"SELECT {sql} FROM Sales").fetchone()[0] == value


@pytest.mark.parametrize(
    ("values", "distinct"),
    [
        (["a", "b", "a"], 2),          # no BLANK: plain COUNT(DISTINCT)
        (["a", None, "b", None], 3),   # BLANK counts as one more distinct value
        ([None, None], 1),             # only BLANK: one distinct value
        ([], None),                    # no rows: BLANK, as in DAX
    ],
)
def test_the_distinctcount_rule_counts_blank_once(values, distinct):
    # Runs the emitted expression on SQLite against the DAX result.
    sql, _ = translate_measure("DISTINCTCOUNT('Sales'[Customer])", resolve)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Sales (Customer TEXT)")
    connection.executemany("INSERT INTO Sales VALUES (?)", [(v,) for v in values])
    assert connection.execute(f"SELECT {sql} FROM Sales").fetchone()[0] == distinct


@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        ("COUNT('Sales'[Paid])", "TRUE/FALSE"),
        ("COUNT('Sales'[Note])", "type the model does not give"),
        ("DISTINCTCOUNT('Sales'[Note])", "type the model does not give"),
        ("MEDIAN('Sales'[Customer])", "MEDIAN over a text column"),
        ("STDEV.S('Sales'[OrderDate])", "STDEV.S over a date column"),
        ("MEDIAN('Sales'[Amount], 1)", "one fully qualified column"),
        ("MEDIAN(SUM('Sales'[Amount]))", "one fully qualified column"),
        ("COUNT('Sales'[Missing])", "does not resolve"),
        ("PERCENTILE.INC('Sales'[Amount], 1.5)", "between 0 and 1"),
        ("PERCENTILE.INC('Sales'[Amount], [Total])", "between 0 and 1"),
        ("PERCENTILE.INC('Sales'[Customer], 0.5)", "over a text column"),
        ("PERCENTILE.INC('Sales'[Amount])", "takes 2 arguments"),
        ("PERCENTILE.EXC('Sales'[Amount], 0.5)", "k * (n + 1)"),
        ("COUNTROWS('Sales')", "reads no dataset"),
        ("COUNTBLANK('Sales'[Amount])", "reads no dataset"),
        # AVERAGEA, MINA and MAXA over a text, date or untyped column, or a column that is not
        # one fully qualified argument: each reason names what the translator needs.
        ("AVERAGEA('Sales'[Customer])", "AVERAGEA over a text column is not translated"),
        ("MINA('Sales'[Customer])", "MINA over a text column is not translated"),
        ("MAXA('Sales'[OrderDate])", "translated only over a numeric or TRUE/FALSE column"),
        ("AVERAGEA('Sales'[Clock])", "not over a time column"),
        ("AVERAGEA('Sales'[Note])", "type the model does not give"),
        ("MINA('Sales'[Amount], 1)", "one fully qualified column"),
        ("MAXA(SUM('Sales'[Amount]))", "one fully qualified column"),
        ("AVERAGEA('Sales'[Missing])", "does not resolve"),
        # DAX errors below two non-blank rows; SQL's population forms give 0 for one row.
        ("STDEV.P('Sales'[Amount])", "STDEV.P raises an error below two non-blank rows"),
        ("VAR.P('Sales'[Amount])", "VAR.P raises an error below two non-blank rows"),
    ],
)
def test_aggregate_refusals(dax, reason):
    sql, why = translate_measure(dax, resolve)
    assert sql is None
    assert reason in why, why


_K_ZERO = (
    "PERCENTILE.INC with k = 0 is not translated: the DAX reference gives both the smallest "
    "value and an error for k = 0, and the result is not verified (k above 0 and at most 1 is "
    "translated)"
)
_K_RANGE = (
    "PERCENTILE.INC is translated only with a literal k between 0 and 1 (DAX raises an error "
    "outside that range)"
)


# PERCENTILE.INC(col, 0) did not return in the Power BI service (DAX query view, 2026-12-18;
# cancelled after 2.5 minutes), and the DAX reference gives both the smallest value and an
# error for k = 0, so PERCENTILE_CONT(0) is not emitted.
@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        ("PERCENTILE.INC('Sales'[Amount], 0)", _K_ZERO),
        ("PERCENTILE.INC('Sales'[Amount], 0.0)", _K_ZERO),
        ("PERCENTILE.INC('Sales'[Amount], 0e0)", _K_ZERO),
        ("CALCULATE(PERCENTILE.INC('Sales'[Amount], 0), KEEPFILTERS('Sales'[Amount] > 1))",
         "the expression in CALCULATE is not translated: " + _K_ZERO),
        # Not a literal: refused by the literal rule, so no PERCENTILE_CONT(0) either.
        ("PERCENTILE.INC('Sales'[Amount], -0)", _K_RANGE),
        ("PERCENTILE.INC('Sales'[Amount], 1 - 1)", _K_RANGE),
    ],
)
def test_percentile_inc_k_zero_is_refused(dax, reason):
    sql, why = translate_measure(dax, resolve)
    assert sql is None
    assert why == reason


def test_percentile_inc_k_above_zero_still_translates():
    sql, why = translate_measure("PERCENTILE.INC('Sales'[Amount], 0.5)", resolve)
    assert why is None
    assert sql == "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY Sales.Amount)"


def test_aggregates_are_refused_in_calculated_columns():
    columns = {"Amount": RowColumn("amount", None, "number")}
    sql, why = translate_column("MEDIAN('Orders'[Amount])", "Orders", columns)
    assert sql is None
    assert "ranges over the whole table" in why


_LOGICAL_PAIR = "CASE WHEN {c} IS NULL THEN NULL WHEN {c} THEN 1 ELSE 0 END"


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("MINA('Sales'[Amount])", "MIN(Sales.Amount)"),
        ("MAXA('Sales'[Amount])", "MAX(Sales.Amount)"),
        ("MINA('Sales'[Paid])", "MIN(" + _LOGICAL_PAIR.format(c="Sales.Paid") + ")"),
        ("MAXA('Sales'[Paid])", "MAX(" + _LOGICAL_PAIR.format(c="Sales.Paid") + ")"),
        # With no usable value MINA and MAXA are BLANK, so * and > guard them as any BLANK.
        ("MAXA('Sales'[Amount]) * 2", "MAX(Sales.Amount) * 2"),
        # MINA is BLANK with no usable value, so + guards it like any BLANK number.
        ("MINA('Sales'[Amount]) + 1", "COALESCE(MIN(Sales.Amount), 0) + 1"),
        (
            "IF(MINA('Sales'[Amount]) > 10, 1, 0)",
            "CASE WHEN COALESCE(MIN(Sales.Amount), 0) > 10 THEN 1 ELSE 0 END",
        ),
        (
            "CALCULATE(MINA('Sales'[Amount]), KEEPFILTERS('Sales'[Customer] = \"a\"))",
            "(MIN(Sales.Amount) FILTER (WHERE COALESCE(Sales.Customer, '') ILIKE 'a'))",
        ),
    ],
)
def test_averagea_mina_and_maxa_are_translated_by_rule(dax, sql):
    assert translate_measure(dax, resolve) == (sql, None)
    _parses_everywhere(sql)


def _scalar(sql, ddl, rows):
    """Run ``SELECT sql FROM Sales`` on SQLite over ``rows``, after ``CREATE TABLE``."""
    connection = sqlite3.connect(":memory:")
    connection.execute(f"CREATE TABLE Sales ({ddl})")
    marks = ", ".join("?" for _ in ddl.split(","))
    connection.executemany(f"INSERT INTO Sales VALUES ({marks})", rows)
    return connection.execute(f"SELECT {sql} FROM Sales").fetchone()[0]


@pytest.mark.parametrize(
    ("dax", "rows", "expected"),
    [
        # MINA and MAXA skip blanks; with no usable value they are BLANK (Power BI, 2026-12-18).
        ("MINA('Sales'[Amount])", [(5,), (None,), (3,)], 3),
        ("MINA('Sales'[Amount])", [(-2,), (4,)], -2),
        ("MINA('Sales'[Amount])", [(None,), (None,)], None),
        ("MINA('Sales'[Amount])", [], None),
        ("MINA('Sales'[Amount]) + 1", [], 1),
        ("MAXA('Sales'[Amount])", [(-3,), (-1,)], -1),
        ("MAXA('Sales'[Amount])", [(None,)], None),
        ("MAXA('Sales'[Amount])", [], None),
        # Filtered to the blank rows, no usable value is left: BLANK, as the check showed.
        ("CALCULATE(MINA('Sales'[Amount]), KEEPFILTERS(ISBLANK('Sales'[Amount])))",
         [(1,), (None,), (3,)], None),
        ("CALCULATE(MAXA('Sales'[Amount]), KEEPFILTERS(ISBLANK('Sales'[Amount])))",
         [(1,), (None,), (3,)], None),
    ],
)
def test_averagea_mina_and_maxa_over_numbers_match_dax(dax, rows, expected):
    sql, reason = translate_measure(dax, resolve)
    assert reason is None, reason
    assert _scalar(sql, "Amount NUMERIC", rows) == expected


@pytest.mark.parametrize(
    ("dax", "rows", "expected"),
    [
        # The only value is TRUE: the blank is skipped, so MINA is 1, not the 0 of a blank.
        ("MINA('Sales'[Paid])", [(1,), (None,)], 1),
        ("MINA('Sales'[Paid])", [(0,), (1,), (None,)], 0),
        ("MINA('Sales'[Paid])", [(None,)], None),
        ("MINA('Sales'[Paid])", [], None),
        ("MAXA('Sales'[Paid])", [(0,), (None,)], 0),
        ("MAXA('Sales'[Paid])", [(1,), (None,)], 1),
        ("MAXA('Sales'[Paid])", [], None),
    ],
)
def test_averagea_mina_and_maxa_over_booleans_match_dax(dax, rows, expected):
    sql, reason = translate_measure(dax, resolve)
    assert reason is None, reason
    assert _scalar(sql, "Paid INTEGER", rows) == expected


@pytest.mark.parametrize(
    ("dax", "rows", "expected"),
    [
        # No row matches the filter: BLANK, as the Power BI check showed for MINA and MAXA.
        ("CALCULATE(MINA('Sales'[Amount]), KEEPFILTERS('Sales'[Amount] > 3))", [(1,), (2,)], None),
        ("CALCULATE(MAXA('Sales'[Amount]), KEEPFILTERS('Sales'[Amount] > 3))", [(1,), (2,)], None),
        # The blank row fails the filter (0 > 3 is false); 5 and 7 remain.
        ("CALCULATE(MINA('Sales'[Amount]), KEEPFILTERS('Sales'[Amount] > 3))",
         [(5,), (None,), (7,), (2,)], 5),
        ("CALCULATE(MAXA('Sales'[Amount]), KEEPFILTERS('Sales'[Amount] > 3))",
         [(5,), (None,), (7,), (2,)], 7),
    ],
)
def test_averagea_mina_and_maxa_under_a_filter_match_dax(dax, rows, expected):
    sql, reason = translate_measure(dax, resolve)
    assert reason is None, reason
    assert _scalar(sql, "Amount NUMERIC", rows) == expected


_TEXT_REASON = "{name} " + (
    "over a text column is not translated: DAX counts a text representation of a number by "
    "its value and other text as 0, a rule that depends on how the text parses, and SQL's "
    "CAST parses it differently (to NULL, or an error)"
)
_DATE_REASON = (
    "{name} is translated only over a numeric or TRUE/FALSE column, not over a date column"
)


@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        ("AVERAGEA('Sales'[Customer])", _TEXT_REASON.format(name="AVERAGEA")),
        ("MINA('Sales'[Customer])", _TEXT_REASON.format(name="MINA")),
        ("MAXA('Sales'[Customer])", _TEXT_REASON.format(name="MAXA")),
        ("MAXA('Sales'[OrderDate])", _DATE_REASON.format(name="MAXA")),
        ("MINA('Sales'[OrderDate])", _DATE_REASON.format(name="MINA")),
        (
            "AVERAGEA('Sales'[Clock])",
            "AVERAGEA is translated only over a numeric or TRUE/FALSE column, not over a time "
            "column",
        ),
        (
            "AVERAGEA('Sales'[Note])",
            "AVERAGEA over a column whose type the model does not give is not translated "
            "(whether DAX accepts its values cannot be checked)",
        ),
        (
            "MINA('Sales'[Amount], 1)",
            "MINA is translated only over one fully qualified column (Table[Column])",
        ),
        (
            "MAXA(SUM('Sales'[Amount]))",
            "MAXA is translated only over one fully qualified column (Table[Column])",
        ),
        (
            "AVERAGEA('Sales'[Missing])",
            "column 'Sales'[Missing] does not resolve to exactly one dataset field",
        ),
    ],
)
def test_averagea_mina_and_maxa_refusals_name_the_argument(dax, reason):
    sql, why = translate_measure(dax, resolve)
    assert sql is None
    assert why == reason


def test_averagea_mina_and_maxa_are_refused_in_calculated_columns_and_iterators():
    columns = {"Amount": RowColumn("amount", None, "number")}
    for name in ("AVERAGEA", "MINA", "MAXA"):
        sql, why = translate_column(f"{name}('Orders'[Amount])", "Orders", columns)
        assert sql is None
        assert "ranges over the whole table" in why
        sql, why = translate_measure(f"SUMX('Sales', {name}('Sales'[Amount]))", resolve)
        assert sql is None
        assert "nested aggregation" in why


# AVERAGEA: Power BI ignores a blank in a number and in a Logical column (checked in the Power BI
# service, DAX query view, 2026-12-18), so one form serves nullable and non-nullable columns.


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("AVERAGEA('Sales'[Amount])", "AVG(Sales.Amount)"),
        (
            "AVERAGEA('Sales'[Paid])",
            "AVG(CASE WHEN Sales.Paid THEN 1 WHEN NOT Sales.Paid THEN 0 END)",
        ),
        ("AVERAGEA('Order Lines'[Qty])", 'AVG("Order Lines".Qty)'),
        # An empty AVERAGEA is BLANK, so + and > guard it as they guard any BLANK number.
        ("AVERAGEA('Sales'[Amount]) + 1", "COALESCE(AVG(Sales.Amount), 0) + 1"),
        ("AVERAGEA('Sales'[Amount]) > 1", "COALESCE(AVG(Sales.Amount), 0) > 1"),
        (
            "CALCULATE(AVERAGEA('Sales'[Amount]), KEEPFILTERS('Sales'[Customer] = \"a\"))",
            "(AVG(Sales.Amount) FILTER (WHERE COALESCE(Sales.Customer, '') ILIKE 'a'))",
        ),
    ],
)
def test_averagea_is_translated_by_rule(dax, sql):
    assert translate_measure(dax, resolve) == (sql, None)
    _parses_everywhere(sql)


@pytest.mark.parametrize(
    ("dax", "rows", "expected"),
    [
        # Power BI check, 2026-12-18: [1, blank, 3] averages 2, as AVERAGE does.
        ("AVERAGEA('Sales'[Amount])", [(1,), (None,), (3,)], 2.0),
        ("AVERAGEA('Sales'[Amount])", [(None,), (None,)], None),
        ("AVERAGEA('Sales'[Amount])", [], None),
        ("AVERAGEA('Sales'[Amount]) + 1", [(None,)], 1),
        ("AVERAGEA('Sales'[Amount]) + 1", [(4,)], 5.0),
    ],
)
def test_averagea_over_numbers_ignores_blanks_as_power_bi_does(dax, rows, expected):
    sql, reason = translate_measure(dax, resolve)
    assert reason is None, reason
    assert _scalar(sql, "Amount NUMERIC", rows) == expected


@pytest.mark.parametrize(
    ("dax", "rows", "expected"),
    [
        # Power BI check, 2026-12-18: [TRUE, blank, FALSE, FALSE] averages 1/3, MINA 0, MAXA 1.
        ("AVERAGEA('Sales'[Paid])", [(1,), (None,), (0,), (0,)], pytest.approx(1 / 3)),
        ("AVERAGEA('Sales'[Paid])", [(1,), (0,), (1,), (1,)], 0.75),
        ("AVERAGEA('Sales'[Paid])", [(None,)], None),
        ("AVERAGEA('Sales'[Paid])", [], None),
        ("MINA('Sales'[Paid])", [(1,), (None,), (0,), (0,)], 0),
        ("MAXA('Sales'[Paid])", [(1,), (None,), (0,), (0,)], 1),
        ("MINA('Sales'[Paid])", [(1,), (None,)], 1),
        ("MAXA('Sales'[Paid])", [(0,), (None,)], 0),
        ("MINA('Sales'[Paid])", [(None,)], None),
        ("MAXA('Sales'[Paid])", [], None),
    ],
)
def test_averagea_mina_and_maxa_over_logicals_ignore_blanks(dax, rows, expected):
    sql, reason = translate_measure(dax, resolve)
    assert reason is None, reason
    assert _scalar(sql, "Paid INTEGER", rows) == expected


@pytest.mark.parametrize(
    ("dax", "rows", "expected"),
    [
        # With no matching row AVERAGEA is BLANK; the matching rows 5 and 7 average to 6.
        ("CALCULATE(AVERAGEA('Sales'[Amount]), KEEPFILTERS('Sales'[Amount] > 3))", [(1,), (2,)],
         None),
        ("CALCULATE(AVERAGEA('Sales'[Amount]), KEEPFILTERS('Sales'[Amount] > 3))",
         [(5,), (7,), (2,)], 6.0),
    ],
)
def test_averagea_under_a_filter(dax, rows, expected):
    sql, reason = translate_measure(dax, resolve)
    assert reason is None, reason
    assert _scalar(sql, "Amount NUMERIC", rows) == expected


@pytest.mark.parametrize(
    ("dax", "rows", "expected"),
    [
        # Filtered to the row whose Amount is 5, a blank Logical: no usable value, so BLANK.
        ("CALCULATE(MINA('Sales'[Paid]), KEEPFILTERS('Sales'[Amount] > 3))",
         [(1, 1), (None, 5), (0, 2)], None),
        ("CALCULATE(MAXA('Sales'[Paid]), KEEPFILTERS('Sales'[Amount] > 3))",
         [(1, 1), (None, 5), (0, 2)], None),
        ("CALCULATE(AVERAGEA('Sales'[Paid]), KEEPFILTERS('Sales'[Amount] > 3))",
         [(1, 1), (None, 5), (0, 2)], None),
        # Rows that match keep their Logical values: TRUE and FALSE give MINA 0, MAXA 1.
        ("CALCULATE(MINA('Sales'[Paid]), KEEPFILTERS('Sales'[Amount] > 3))",
         [(1, 1), (None, 5), (0, 6)], 0),
        ("CALCULATE(MAXA('Sales'[Paid]), KEEPFILTERS('Sales'[Amount] > 3))",
         [(1, 1), (None, 5), (1, 6)], 1),
    ],
)
def test_mina_maxa_and_averagea_over_logicals_under_a_filter(dax, rows, expected):
    sql, reason = translate_measure(dax, resolve)
    assert reason is None, reason
    assert _scalar(sql, "Paid INTEGER, Amount NUMERIC", rows) == expected
