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

"""Tests for the DAX math and counting functions added with EVEN, ODD, ISO.CEILING, SQRTPI and
COUNTAX, and the refusals that keep the rest of the numeric long tail exact.

Each translation is checked against the value the DAX reference gives for it, and where
SQLite has the function, the SQL is executed on rows.
"""

import math
import sqlite3
from decimal import ROUND_UP, Decimal, localcontext

import pytest
import sqlglot

from ossie_microsoft._dax_to_sql import RowColumn, translate_column, translate_measure


def resolve(table, column):
    model = {
        ("Sales", "Qty"): ("Sales", "Qty", "Integer"),
        ("Sales", "Customer"): ("Sales", "Customer", "String"),
        ("Sales", "Amount"): ("Sales", "Amount", "Decimal"),
    }
    return model.get((table, column))


#: A never-BLANK number and a nullable one, for the calculated-column tests.
COLUMNS = {
    "Qty": RowColumn("qty", None, "number", nullable=False),
    "Amount": RowColumn("amount", None, "number"),
}


def _parses_everywhere(sql):
    for dialect in (None, "databricks", "snowflake", "bigquery", "postgres", "duckdb"):
        sqlglot.parse_one(sql, read=dialect)


# --- golden translations ------------------------------------------------------


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("EVEN(3)", "2 * SIGN(3) * CEIL(CAST(ABS(3) AS DOUBLE) / 2)"),
        ("EVEN(-1.5)", "2 * SIGN(-1.5) * CEIL(CAST(ABS(-1.5) AS DOUBLE) / 2)"),
        (
            "ODD(3)",
            "(CASE WHEN MOD(CEIL(ABS(3)), 2) = 1 THEN CEIL(ABS(3)) ELSE CEIL(ABS(3)) + 1 END)"
            " * CASE WHEN 3 < 0 THEN -1 ELSE 1 END",
        ),
        (
            "ODD(-1.5)",
            "(CASE WHEN MOD(CEIL(ABS(-1.5)), 2) = 1 THEN CEIL(ABS(-1.5)) ELSE CEIL(ABS(-1.5)) + 1"
            " END) * CASE WHEN -1.5 < 0 THEN -1 ELSE 1 END",
        ),
        (
            "ODD(SUM('Sales'[Amount]))",
            "(CASE WHEN MOD(CEIL(ABS(COALESCE(SUM(Sales.Amount), 0))), 2) = 1 THEN"
            " CEIL(ABS(COALESCE(SUM(Sales.Amount), 0))) ELSE CEIL(ABS(COALESCE(SUM(Sales.Amount),"
            " 0))) + 1 END) * CASE WHEN COALESCE(SUM(Sales.Amount), 0) < 0 THEN -1 ELSE 1 END",
        ),
        ("ISO.CEILING(4.42)", "CEIL(4.42)"),
        ("ISO.CEILING(4.42, 1)", "CEIL(4.42)"),
        ("SQRTPI(2)", "SQRT(2 * PI())"),
        ("SQRTPI(ABS(1 - 3))", "SQRT(ABS(1 - 3) * PI())"),
        ("COUNTAX('Sales', 'Sales'[Customer])", "COUNT(Sales.Customer)"),
        ("COUNTAX('Sales', 'Sales'[Qty] > 5)", "COUNT(COALESCE(Sales.Qty, 0) > 5)"),
        ("COUNTAX('Sales', 'Sales'[Qty] * 2)", "COUNT(Sales.Qty * 2)"),
    ],
)
def test_translates_the_new_functions_in_measures(dax, sql):
    translated, reason = translate_measure(dax, resolve)
    assert reason is None
    assert translated == sql
    _parses_everywhere(translated)


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("EVEN([Qty])", "2 * SIGN(qty) * CEIL(CAST(ABS(qty) AS DOUBLE) / 2)"),
        (
            "ODD([Qty])",
            "(CASE WHEN MOD(CEIL(ABS(qty)), 2) = 1 THEN CEIL(ABS(qty)) ELSE CEIL(ABS(qty)) + 1 END)"
            " * CASE WHEN qty < 0 THEN -1 ELSE 1 END",
        ),
        (
            "ODD([Amount])",
            "(CASE WHEN MOD(CEIL(ABS(COALESCE(amount, 0))), 2) = 1"
            " THEN CEIL(ABS(COALESCE(amount, 0))) ELSE CEIL(ABS(COALESCE(amount, 0))) + 1 END)"
            " * CASE WHEN COALESCE(amount, 0) < 0 THEN -1 ELSE 1 END",
        ),
        ("ISO.CEILING([Qty])", "CEIL(qty)"),
        ("ISO.CEILING([Qty], 1.0)", "CEIL(qty)"),
        ("SQRTPI(ABS([Qty]))", "SQRT(ABS(qty) * PI())"),
        ("EVEN([Qty]) + 1", "2 * SIGN(qty) * CEIL(CAST(ABS(qty) AS DOUBLE) / 2) + 1"),
    ],
)
def test_translates_the_new_functions_in_calculated_columns(dax, sql):
    translated, reason = translate_column(dax, "Orders", COLUMNS)
    assert reason is None
    assert translated == sql
    _parses_everywhere(translated)


def test_even_composes_under_multiplication_with_parentheses():
    translated, reason = translate_measure("EVEN(3) * EVEN(-3)", resolve)
    assert reason is None
    # The right operand of * is parenthesised, as the translator does for an equal precedence.
    assert translated == (
        "2 * SIGN(3) * CEIL(CAST(ABS(3) AS DOUBLE) / 2)"
        " * (2 * SIGN(-3) * CEIL(CAST(ABS(-3) AS DOUBLE) / 2))"
    )


# --- refusals -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dax", "kind_text"),
    [('ODD("a")', "text"), ("ODD(DATE(2026, 12, 18))", "date")],
)
def test_odd_of_a_text_or_date_value_is_refused(dax, kind_text):
    sql, reason = translate_measure(dax, resolve)
    assert sql is None
    assert reason == f"arithmetic or comparison on a {kind_text} value is a later tier"


def test_odd_of_a_text_or_date_column_is_refused():
    columns = {
        "Name": RowColumn("name", None, "text"),
        "Joined": RowColumn("joined", None, "date"),
    }
    for dax, kind_text in (("ODD([Name])", "text"), ("ODD([Joined])", "date")):
        sql, reason = translate_column(dax, "Orders", columns)
        assert sql is None
        assert reason == f"arithmetic or comparison on a {kind_text} value is a later tier"


def test_nested_odd_past_the_size_limit_is_refused_not_fatal():
    # Each ODD repeats its argument about four times, so a chain of a few levels is over the
    # fragment limit and is refused with that reason; a 2000-level chain is refused for depth.
    sql, reason = translate_measure("ODD(" * 6 + "3" + ")" * 6, resolve)
    assert sql is None
    assert "too large to translate exactly" in reason
    sql, reason = translate_measure("ODD(" * 2000 + "3" + ")" * 2000, resolve)
    assert sql is None
    assert reason == "the expression is too deeply nested to translate"


def test_atan2_is_refused_because_its_reference_page_does_not_exist():
    _, reason = translate_measure("ATAN2(1, 2)", resolve)
    assert "no page in the DAX function reference" in reason


@pytest.mark.parametrize("name", ["SINH", "COSH", "TANH", "ASINH", "ACOSH", "ATANH"])
def test_hyperbolic_functions_are_refused_with_the_overflow_reason(name):
    _, reason = translate_measure(f"{name}(1)", resolve)
    assert reason.startswith(name + " ")
    assert "hyperbolic" in reason
    assert "overflows" in reason


@pytest.mark.parametrize("name", ["COT", "COTH", "ACOT", "ACOTH"])
def test_reciprocal_trig_functions_are_refused_with_their_division(name):
    _, reason = translate_measure(f"{name}(1)", resolve)
    assert reason.startswith(name + " ")


@pytest.mark.parametrize(
    "dax",
    [
        "GCD(4, 6)",
        "LCM(4, 6)",
        "FACT(3)",
        "MROUND(5, 2)",
        "CURRENCY(1.5)",
        "CONVERT(1, INTEGER)",
        "GEOMEAN('Sales'[Qty])",
        "GEOMEANX('Sales', 'Sales'[Qty])",
        "APPROXIMATEDISTINCTCOUNT('Sales'[Customer])",
        "YEARFRAC(DATE(2020, 1, 1), DATE(2020, 6, 1))",
        "PMT(0.05, 10, 1000)",
        "FV(0.05, 10, -100)",
        "PV(0.05, 10, -100)",
        "NPER(0.05, -100, 1000)",
        "IPMT(0.05, 1, 10, 1000)",
        "SLN(1000, 100, 5)",
        "SYD(1000, 100, 5, 1)",
        "EFFECT(0.05, 12)",
        "NOMINAL(0.05, 12)",
        "DOLLARDE(1.02, 16)",
        "DOLLARFR(1.25, 16)",
        "TBILLYIELD(DATE(2020, 1, 1), DATE(2020, 6, 1), 98)",
        "PDURATION(0.05, 100, 200)",
        "CUMIPMT(0.05, 10, 1000, 1, 10, 0)",
        "CUMPRINC(0.05, 10, 1000, 1, 10, 0)",
        "PPMT(0.05, 1, 10, 1000)",
        "ISPMT(0.05, 1, 10, 1000)",
        "RRI(10, 100, 200)",
        "TBILLEQ(DATE(2020, 1, 1), DATE(2020, 6, 1), 2)",
        "TBILLPRICE(DATE(2020, 1, 1), DATE(2020, 6, 1), 0.02)",
    ],
)
def test_long_tail_numeric_functions_are_refused_by_name(dax):
    sql, reason = translate_measure(dax, resolve)
    assert sql is None
    assert reason
    assert reason.startswith(dax.split("(")[0].upper())


@pytest.mark.parametrize(
    "dax",
    [
        "PMT(0.05, 10, 1000)",
        "SLN(1000, 100, 5)",
        "DOLLARDE(1.02, 16)",
        "TBILLPRICE(DATE(2024, 3, 31), DATE(2024, 6, 1), 0.09)",
    ],
)
def test_financial_refusal_holds_for_every_financial_function(dax):
    # One reason covers all twenty, so it names what they share (DAX's argument checks)
    # and not a division by the rate, which DOLLARDE, DOLLARFR and TBILLPRICE do not have.
    _, reason = translate_measure(dax, resolve)
    assert reason.startswith(dax.split("(")[0] + " is a financial function")
    assert "arguments outside its domain" in reason
    assert "division by the rate" not in reason


@pytest.mark.parametrize(
    "dax",
    ["ISO.CEILING(4.42, 0.05)", "ISO.CEILING(4.42, 2)", "ISO.CEILING(4.42, COALESCE(1, 0))"],
)
def test_iso_ceiling_with_a_significance_other_than_1_is_refused(dax):
    sql, reason = translate_measure(dax, resolve)
    assert sql is None
    assert "significance other than 1" in reason


def test_even_of_a_nullable_aggregate_is_blank_over_no_rows():
    # SUM over no rows is BLANK, and EVEN(BLANK) is BLANK (Power BI, see EVEN_BLANK below).
    sql, reason = translate_measure("EVEN(SUM('Sales'[Qty]))", resolve)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Sales (Qty INTEGER)")
    assert connection.execute(f"SELECT {sql} FROM Sales").fetchone()[0] is None


def test_countax_over_a_table_expression_is_refused():
    sql, reason = translate_measure("COUNTAX(VALUES('Sales'[Qty]), 'Sales'[Qty])", resolve)
    assert sql is None
    assert "another table expression (VALUES, ALL, ...) is a later tier" in reason


def test_countax_reading_another_table_is_refused():
    sql, reason = translate_measure("COUNTAX('Sales', 'Other'[Qty])", resolve)
    assert sql is None
    assert "another table" in reason


# --- execution ------------------------------------------------------------------


def test_even_executes_to_the_documented_values():
    # DAX rounds away from zero to the nearest even integer: 2.5 -> 4, -2.5 -> -4, 1.5 -> 2.
    values = [-2.5, -1, 0, 0.5, 1.5, 2, 3]
    expected = [-4, -2, 0, 2, 2, 2, 4]
    sql, reason = translate_column("EVEN([Qty])", "Orders", COLUMNS)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Orders (qty REAL)")
    connection.executemany("INSERT INTO Orders VALUES (?)", [(v,) for v in values])
    assert [r[0] for r in connection.execute(f"SELECT {sql} FROM Orders")] == expected


def test_even_executes_to_the_documented_values_on_integers():
    # An engine that truncates integer division (SQLite here) must still give EVEN(3) = 4:
    # the translation forces true division, as for MOD and QUOTIENT.
    values = [1, 2, 3, 5, 0, -3]
    expected = [2, 2, 4, 6, 0, -4]
    sql, reason = translate_column("EVEN([Qty])", "Orders", COLUMNS)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Orders (qty INTEGER)")
    connection.executemany("INSERT INTO Orders VALUES (?)", [(v,) for v in values])
    assert [r[0] for r in connection.execute(f"SELECT {sql} FROM Orders")] == expected
    measure, reason = translate_measure("EVEN(3)", resolve)
    assert reason is None
    assert connection.execute(f"SELECT {measure}").fetchone()[0] == 4


def test_even_of_blank_is_blank():
    # Power BI (DAX query view, 2026-12-18): EVEN(BLANK()) is BLANK, ISBLANK True. The BLANK
    # argument is kept, not read as 0 as ODD does, so the formula gives NULL.
    sql, reason = translate_measure("EVEN(BLANK())", resolve)
    assert reason is None
    assert sql == "2 * SIGN(NULL) * CEIL(CAST(ABS(NULL) AS DOUBLE) / 2)"
    connection = sqlite3.connect(":memory:")
    assert connection.execute(f"SELECT {sql}").fetchone()[0] is None


def test_even_of_blank_is_nullable_in_arithmetic():
    # The result is nullable, so the + rule reads it as 0: BLANK + 5 is 5 (the existing
    # rule in test_dax_to_sql.py). Composed from EVEN(BLANK()) = BLANK and that rule; the
    # combined expression was not queried in Power BI.
    sql, reason = translate_measure("EVEN(BLANK()) + 5", resolve)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    assert connection.execute(f"SELECT {sql}").fetchone()[0] == 5


def test_even_over_a_nullable_column_keeps_a_blank_row_blank():
    # Derived, not queried in Power BI: the same NULL-in, NULL-out formula as EVEN(BLANK()).
    sql, reason = translate_column("EVEN([Amount])", "Orders", COLUMNS)
    assert reason is None
    assert sql == "2 * SIGN(amount) * CEIL(CAST(ABS(amount) AS DOUBLE) / 2)"
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Orders (amount REAL)")
    connection.executemany("INSERT INTO Orders VALUES (?)", [(1.5,), (None,), (-2.5,)])
    assert [r[0] for r in connection.execute(f"SELECT {sql} FROM Orders")] == [2, None, -4]


#: ODD of each value as Power BI returns it (verified in the Power BI service, DAX query view,
#: 2026-12-18). BLANK counts as 0, so ODD(BLANK()) is 1, not BLANK.
ODD_POWER_BI = [
    (0, 1), (0.4, 1), (1, 1), (-1, -1), (2, 3), (-2, -3), (3, 3), (1.0000001, 3),
    (2.5, 3), (-0.4, -1), (-1.5, -3), (None, 1),
]


def test_odd_executes_to_the_power_bi_values_on_sqlite():
    sql, reason = translate_column("ODD([Amount])", "Orders", COLUMNS)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Orders (id INTEGER, amount REAL)")
    connection.executemany(
        "INSERT INTO Orders VALUES (?, ?)", [(i, v) for i, (v, _) in enumerate(ODD_POWER_BI)]
    )
    rows = connection.execute(f"SELECT {sql} FROM Orders ORDER BY id").fetchall()
    assert [r[0] for r in rows] == [expected for _, expected in ODD_POWER_BI]


def test_odd_executes_to_the_power_bi_values_on_duckdb():
    duckdb = pytest.importorskip(
        "duckdb", reason="duckdb is not a converter dependency; runs where it is installed"
    )
    sql, reason = translate_column("ODD([Amount])", "Orders", COLUMNS)
    assert reason is None
    connection = duckdb.connect()
    connection.execute("CREATE TABLE Orders (id INTEGER, amount DOUBLE)")
    connection.executemany(
        "INSERT INTO Orders VALUES (?, ?)", [(i, v) for i, (v, _) in enumerate(ODD_POWER_BI)]
    )
    rows = connection.execute(f"SELECT {sql} FROM Orders ORDER BY id").fetchall()
    assert [r[0] for r in rows] == [expected for _, expected in ODD_POWER_BI]


def test_sumx_of_odd_counts_a_blank_row_as_one():
    # Power BI: SUMX over the rows 1, BLANK, 3 of ODD gives 5 (the BLANK row contributes 1).
    sql, reason = translate_measure("SUMX('Sales', ODD('Sales'[Qty]))", resolve)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Sales (Qty INTEGER)")
    connection.executemany("INSERT INTO Sales VALUES (?)", [(1,), (None,), (3,)])
    assert connection.execute(f"SELECT {sql} FROM Sales").fetchone()[0] == 5


def test_iso_ceiling_rounds_toward_positive_infinity():
    # ISO.CEILING(-4.42) is -4; -0.5 rounds up to 0.
    values = [-4.42, -4, 4.42, 0.5, -0.5]
    expected = [-4, -4, 5, 1, 0]
    sql, reason = translate_column("ISO.CEILING([Qty])", "Orders", COLUMNS)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Orders (qty REAL)")
    connection.executemany("INSERT INTO Orders VALUES (?)", [(v,) for v in values])
    assert [r[0] for r in connection.execute(f"SELECT {sql} FROM Orders")] == expected


def test_sqrtpi_executes_to_the_square_root_of_pi():
    # DAX: SQRTPI(1) is 1.772454 (the square root of pi).
    sql, reason = translate_measure("SQRTPI(1)", resolve)
    assert reason is None
    value = sqlite3.connect(":memory:").execute(f"SELECT {sql}").fetchone()[0]
    assert value == pytest.approx(math.sqrt(math.pi))


def test_countax_counts_the_non_blank_results_including_false_comparisons():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Sales (Qty INTEGER, Customer TEXT)")
    connection.executemany(
        "INSERT INTO Sales VALUES (?, ?)",
        [(1, "a"), (6, ""), (None, None), (10, "c")],
    )
    customers, _ = translate_measure("COUNTAX('Sales', 'Sales'[Customer])", resolve)
    # "" is text, so it counts; the BLANK customer does not.
    assert connection.execute(f"SELECT {customers} FROM Sales").fetchone()[0] == 3
    over_five, _ = translate_measure("COUNTAX('Sales', 'Sales'[Qty] > 5)", resolve)
    # A BLANK quantity compares as 0, so the comparison is FALSE, and FALSE is counted.
    assert connection.execute(f"SELECT {over_five} FROM Sales").fetchone()[0] == 4


@pytest.mark.parametrize("dax", ["SQRTPI(-1)", "SQRTPI(1 - 3)"])
def test_sqrtpi_of_a_number_that_may_be_negative_is_refused_in_measures(dax):
    # SQRTPI(x) is SQRT(x * PI()), so it has SQRT's domain: DAX raises an error for a
    # negative number, where SQL engines return NaN, NULL or an error.
    sql, reason = translate_measure(dax, resolve)
    assert sql is None
    assert reason.startswith("SQRTPI of a number that may be negative")


def test_sqrtpi_of_a_column_that_may_be_negative_is_refused():
    sql, reason = translate_column("SQRTPI([Qty])", "Orders", COLUMNS)
    assert sql is None
    assert reason.startswith("SQRTPI of a number that may be negative")


@pytest.mark.parametrize("dax", ["MOD(5, 0)", "QUOTIENT(5, 0)", "MOD(5, -0)"])
def test_mod_and_quotient_by_a_zero_divisor_are_refused_in_measures(dax):
    # DAX raises an error for a zero divisor; the translation would give NULL in SQL.
    sql, reason = translate_measure(dax, resolve)
    assert sql is None
    assert reason.startswith(f"{dax.split('(')[0]} with a divisor that may be zero")


@pytest.mark.parametrize("dax", ["MOD([Qty], [Divisor])", "QUOTIENT([Qty], [Divisor])"])
def test_mod_and_quotient_by_a_column_are_refused(dax):
    # A column may hold zero, so the divisor is not a nonzero literal.
    columns = {**COLUMNS, "Divisor": RowColumn("divisor", None, "number", nullable=False)}
    sql, reason = translate_column(dax, "Orders", columns)
    assert sql is None
    assert reason.startswith(f"{dax.split('(')[0]} with a divisor that may be zero")


def test_mod_by_a_nonzero_literal_translates_and_matches_dax():
    # DAX MOD(n, d) = n - d * INT(n / d): the result takes the sign of the divisor, so
    # MOD(-7, 3) is 2 and MOD(7, 3) is 1; MOD(0, 3) is 0.
    values = [-7, -3, 0, 5, 7]
    expected = [2, 0, 0, 2, 1]
    sql, reason = translate_column("MOD([Qty], 3)", "Orders", COLUMNS)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Orders (qty INTEGER)")
    connection.executemany("INSERT INTO Orders VALUES (?)", [(v,) for v in values])
    assert [r[0] for r in connection.execute(f"SELECT {sql} FROM Orders")] == expected
    quotient, reason = translate_column("QUOTIENT([Qty], -3)", "Orders", COLUMNS)
    assert reason is None
    # SQLite has no two-argument TRUNC; the translation uses TRUNC(x, 0), so register it.
    connection.create_function("TRUNC", 2, lambda x, d: math.trunc(x * 10**d) / 10**d)
    assert [r[0] for r in connection.execute(f"SELECT {quotient} FROM Orders")] == [
        2, 1, 0, -1, -2,
    ]


# --- ROUNDUP of a fixed decimal -------------------------------------------------------

# DAX ROUNDUP rounds away from zero. It is translated only for a fixed decimal (a decimal
# column, whose value is exact in DECIMAL arithmetic), with a literal number of places from 0
# to 4. Every other operand is refused, and the reason names the argument. The operand keeps its
# own scale: the translation truncates it rather than scaling it (see _roundup).
ROUNDUP_COLUMNS = {
    "Price": RowColumn("price", None, "number", nullable=False, number="fixed decimal"),
    "Cost": RowColumn("cost", None, "number", nullable=False, number="fixed decimal"),
    "Fee": RowColumn("fee", None, "number", number="fixed decimal"),
    "Qty": RowColumn("qty", None, "number", nullable=False, number="whole number"),
    "Weight": RowColumn("weight", None, "number", nullable=False),
    "Code": RowColumn("code", None, "text", nullable=False),
}


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        (
            "ROUNDUP([Price], 0)",
            "CASE WHEN price > TRUNC(price, 0) THEN TRUNC(price, 0) + CAST(1 AS DECIMAL(38, 0)) "
            "WHEN price < TRUNC(price, 0) THEN TRUNC(price, 0) - CAST(1 AS DECIMAL(38, 0)) "
            "ELSE TRUNC(price, 0) END",
        ),
        (
            "ROUNDUP([Price], 2)",
            "CASE WHEN price > TRUNC(price, 2) THEN TRUNC(price, 2) + CAST(0.01 AS DECIMAL(38, 2)) "
            "WHEN price < TRUNC(price, 2) THEN TRUNC(price, 2) - CAST(0.01 AS DECIMAL(38, 2)) "
            "ELSE TRUNC(price, 2) END",
        ),
        (
            "ROUNDUP([Price], 4)",
            "CASE WHEN price > TRUNC(price, 4) "
            "THEN TRUNC(price, 4) + CAST(0.0001 AS DECIMAL(38, 4)) "
            "WHEN price < TRUNC(price, 4) "
            "THEN TRUNC(price, 4) - CAST(0.0001 AS DECIMAL(38, 4)) "
            "ELSE TRUNC(price, 4) END",
        ),
        # The operand appears three times, so a difference needs no parentheses: the
        # comparison and TRUNC bind it as a whole.
        (
            "ROUNDUP([Price] - [Cost], 1)",
            "CASE WHEN price - cost > TRUNC(price - cost, 1) "
            "THEN TRUNC(price - cost, 1) + CAST(0.1 AS DECIMAL(38, 1)) "
            "WHEN price - cost < TRUNC(price - cost, 1) "
            "THEN TRUNC(price - cost, 1) - CAST(0.1 AS DECIMAL(38, 1)) "
            "ELSE TRUNC(price - cost, 1) END",
        ),
        # A product binds tighter than the comparison around it, so it is not parenthesised.
        (
            "ROUNDUP([Price] * 2, 0)",
            "CASE WHEN price * 2 > TRUNC(price * 2, 0) "
            "THEN TRUNC(price * 2, 0) + CAST(1 AS DECIMAL(38, 0)) "
            "WHEN price * 2 < TRUNC(price * 2, 0) "
            "THEN TRUNC(price * 2, 0) - CAST(1 AS DECIMAL(38, 0)) "
            "ELSE TRUNC(price * 2, 0) END",
        ),
        (
            "ROUNDUP([Price] * 2, 2)",
            "CASE WHEN price * 2 > TRUNC(price * 2, 2) "
            "THEN TRUNC(price * 2, 2) + CAST(0.01 AS DECIMAL(38, 2)) "
            "WHEN price * 2 < TRUNC(price * 2, 2) "
            "THEN TRUNC(price * 2, 2) - CAST(0.01 AS DECIMAL(38, 2)) "
            "ELSE TRUNC(price * 2, 2) END",
        ),
    ],
)
def test_roundup_of_a_fixed_decimal_is_translated(dax, sql):
    translated, reason = translate_column(dax, "Orders", ROUNDUP_COLUMNS)
    assert reason is None, reason
    assert translated == sql
    _parses_everywhere(translated)


@pytest.mark.parametrize(
    ("dax", "rows", "expected"),
    [
        # Away from zero: 2.5 -> 3, -1.5 -> -2, 0.25 -> 1, -0.25 -> -1, and 0 stays 0.
        ("ROUNDUP([Price], 0)", [(2.5, 0), (-1.5, 0), (0.25, 0), (-0.25, 0), (0.0, 0)],
         [3, -2, 1, -1, 0]),
        # 0.125 -> 0.13 and -0.125 -> -0.13: the rounding is away from zero, not toward +inf.
        ("ROUNDUP([Price], 2)", [(1.25, 0), (-1.25, 0), (0.125, 0), (-0.125, 0)],
         [1.25, -1.25, 0.13, -0.13]),
        # The sign of the difference decides the branch: 1.0 - 2.25 = -1.25 -> -1.3, and the
        # other way round 1.25 -> 1.3. A missing pair of brackets gives 0 - 1.0 - 2.25 instead.
        ("ROUNDUP([Price] - [Cost], 1)", [(1.0, 2.25), (2.25, 1.0)], [-1.3, 1.3]),
        ("ROUNDUP([Price] * 2, 0)", [(-1.5, 0), (1.5, 0)], [-3, 3]),
        ("ROUNDUP([Price] * 2, 1)", [(-0.75, 0), (0.25, 0)], [-1.5, 0.5]),
    ],
)
def test_roundup_of_a_fixed_decimal_matches_dax_on_exact_values(dax, rows, expected):
    # Run on DuckDB with DECIMAL(18, 4) columns, as a fixed decimal is: TRUNC takes the places
    # as a second argument, which SQLite's one-argument TRUNC does not.
    duckdb = pytest.importorskip(
        "duckdb", reason="duckdb is not a converter dependency; runs where it is installed"
    )
    sql, reason = translate_column(dax, "Orders", ROUNDUP_COLUMNS)
    assert reason is None, reason
    connection = duckdb.connect()
    connection.execute("CREATE TABLE Orders (price DECIMAL(18, 4), cost DECIMAL(18, 4))")
    connection.executemany(
        "INSERT INTO Orders VALUES (?, ?)", [(Decimal(str(p)), Decimal(str(c))) for p, c in rows]
    )
    got = [r[0] for r in connection.execute(f"SELECT {sql} FROM Orders").fetchall()]
    assert got == [Decimal(str(e)) for e in expected]


# The first value is the DECIMAL(18, 4) overflow edge: scaled by 10000 it needs 19 digits, which
# DuckDB's DECIMAL(18) product overflowed. The values from 900719925474.0993 on are above 2^53
# once scaled for some d in 0 to 4; a translation that divides or multiplies in DOUBLE returns a
# neighbouring double for them, so they stay as the boundary.
ROUNDUP_FIXED_VALUES = [
    "10000000000.0001", "-10000000000.0001", "99999999999999.9999", "-99999999999999.9999",
    "0.0001", "-0.0001", "2.5", "-2.5", "1.1", "-1.1", "0", "7",
    "900719925474.0992", "900719925474.0993", "-900719925474.0993",
    "94438549498426.8253", "-94070717424837.8645", "-36380235550547.3134", "-6878961806309.3421",
]


@pytest.mark.parametrize("digits", [0, 1, 2, 3, 4])
def test_roundup_of_a_fixed_decimal_executes_to_python_round_up_on_duckdb(digits):
    duckdb = pytest.importorskip(
        "duckdb", reason="duckdb is not a converter dependency; runs where it is installed"
    )
    sql, reason = translate_column(f"ROUNDUP([Price], {digits})", "Orders", ROUNDUP_COLUMNS)
    assert reason is None, reason
    connection = duckdb.connect()
    connection.execute(
        "CREATE TABLE Orders (id INTEGER, price DECIMAL(18, 4), cost DECIMAL(18, 4))"
    )
    connection.executemany(
        "INSERT INTO Orders VALUES (?, ?, 0)",
        [(i, Decimal(v)) for i, v in enumerate(ROUNDUP_FIXED_VALUES)],
    )
    rows = connection.execute(f"SELECT {sql} FROM Orders ORDER BY id").fetchall()
    quantum = Decimal(1).scaleb(-digits)
    expected = [Decimal(v).quantize(quantum, rounding=ROUND_UP) for v in ROUNDUP_FIXED_VALUES]
    assert [r[0] for r in rows] == expected


# Operands with more places than DAX's four: the old translation cast them to DECIMAL(38, 4)
# first and lost the fifth place (DECIMAL(18, 5) 1.00001 gave 1.00 at two places and 1.0000 at
# four). Each scale gets its own column, DECIMAL(38, s), so the width is the widest a fixed
# decimal has. The values are the smallest step, a step above a whole number, a step above a
# multiple of 10 ** -d, and the overflow edge at a wider scale; each is checked at d = 0 to 4.
ROUNDUP_WIDE_SCALES = [5, 6, 7, 8, 9, 10, 38]


def _roundup_wide_values(scale):
    # Built in a wide context: the largest value of a DECIMAL(38, scale) has 38 digits.
    with localcontext() as ctx:
        ctx.prec = 80
        step = Decimal(1).scaleb(-scale)
        top = Decimal("9" * (38 - scale) + ("." + "9" * scale if scale else ""))
        values = [
            Decimal(0), step, -step, 1 + step, -(1 + step), Decimal("1.0001") + step,
            Decimal("2.5") + step, Decimal("-2.5") - step, Decimal(10**10) + step,
            Decimal(-(10**10)) - step, Decimal("0.00001") * 3, Decimal("-0.00001") * 3,
            top, -top,
        ]
        fits = Decimal(10) ** (38 - scale)
        return [v.quantize(step) for v in values if abs(v) < fits]


@pytest.mark.parametrize("scale", ROUNDUP_WIDE_SCALES)
@pytest.mark.parametrize("digits", [0, 1, 2, 3, 4])
def test_roundup_of_a_wide_scale_executes_to_python_round_up_on_duckdb(scale, digits):
    duckdb = pytest.importorskip(
        "duckdb", reason="duckdb is not a converter dependency; runs where it is installed"
    )
    sql, reason = translate_column(f"ROUNDUP([Price], {digits})", "Orders", ROUNDUP_COLUMNS)
    assert reason is None, reason
    values = _roundup_wide_values(scale)
    connection = duckdb.connect()
    connection.execute(f"CREATE TABLE Orders (id INTEGER, price DECIMAL(38, {scale}))")
    connection.executemany(
        "INSERT INTO Orders VALUES (?, ?)", [(i, v) for i, v in enumerate(values + [None])]
    )
    rows = connection.execute(f"SELECT {sql} FROM Orders ORDER BY id").fetchall()
    with localcontext() as ctx:
        ctx.prec = 80
        quantum = Decimal(1).scaleb(-digits)
        expected = [v.quantize(quantum, rounding=ROUND_UP) for v in values] + [None]
    assert [r[0] for r in rows] == expected


def test_roundup_of_the_decimal_18_4_overflow_edge_executes_on_duckdb():
    # 10000000000.0001 is DECIMAL(18, 4) and needs 19 digits once scaled by 10000: it overflowed
    # the scaled product before the operand was cast, and must stay exact at every place count.
    duckdb = pytest.importorskip(
        "duckdb", reason="duckdb is not a converter dependency; runs where it is installed"
    )
    connection = duckdb.connect()
    connection.execute(
        "CREATE TABLE Orders (id INTEGER, price DECIMAL(18, 4), cost DECIMAL(18, 4))"
    )
    edge = Decimal("10000000000.0001")
    connection.executemany(
        "INSERT INTO Orders VALUES (?, ?, 0)", [(0, edge), (1, -edge)]
    )
    for digits in range(5):
        sql, reason = translate_column(f"ROUNDUP([Price], {digits})", "Orders", ROUNDUP_COLUMNS)
        assert reason is None, reason
        quantum = Decimal(1).scaleb(-digits)
        expected = [edge.quantize(quantum, rounding=ROUND_UP),
                    (-edge).quantize(quantum, rounding=ROUND_UP)]
        rows = connection.execute(f"SELECT {sql} FROM Orders ORDER BY id").fetchall()
        assert [r[0] for r in rows] == expected


_ROUNDUP_FIXED = (
    "ROUNDUP is translated only for a fixed decimal (a decimal column, or an expression typed as "
    "one): the reference does not settle how a double is rounded (x * 100 in binary floating point "
    "gives 110.00000000000001 for 1.1)"
)
_ROUNDUP_DIGITS = (
    "ROUNDUP is translated only with an integer literal number of decimal places from 0 to 4 "
    "(a fixed decimal has four)"
)


@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        # Whole numbers and doubles are refused: the operand must be a fixed decimal.
        ("ROUNDUP([Qty], 0)", _ROUNDUP_FIXED),
        ("ROUNDUP([Weight], 0)", _ROUNDUP_FIXED),
        ("ROUNDUP([Price] / 3, 2)", _ROUNDUP_FIXED),
        ("ROUNDUP(1.1, 0)", _ROUNDUP_FIXED),
        # A text operand is refused by the arithmetic rule the other functions share.
        ("ROUNDUP([Code], 0)", "arithmetic or comparison on a text value is a later tier"),
        # A value that may be BLANK is refused by the rule every math function has.
        (
            "ROUNDUP([Fee], 0)",
            "ROUNDUP of a value that may be BLANK: its BLANK behaviour is not documented (wrap the "
            "argument in COALESCE(x, 0) to translate it)",
        ),
        # The places must be a literal from 0 to 4: a negative, fractional, larger or computed
        # count is refused with the reason that names it.
        ("ROUNDUP([Price], -1)", _ROUNDUP_DIGITS),
        ("ROUNDUP([Price], 0.5)", _ROUNDUP_DIGITS),
        ("ROUNDUP([Price], 5)", _ROUNDUP_DIGITS),
        ("ROUNDUP([Price], [Qty])", _ROUNDUP_DIGITS),
        ("ROUNDUP([Price])", "ROUNDUP takes 2 argument(s)"),
    ],
)
def test_roundup_refusals_carry_a_reason(dax, reason):
    sql, why = translate_column(dax, "Orders", ROUNDUP_COLUMNS)
    assert sql is None
    assert why == reason


def test_roundup_of_an_aggregate_is_refused_in_a_measure():
    # A measure's aggregate carries no declared type here, so it is not a fixed decimal.
    sql, reason = translate_measure("ROUNDUP(COALESCE(SUM('Sales'[Amount]), 0), 0)", resolve)
    assert sql is None
    assert reason == _ROUNDUP_FIXED


def test_roundup_result_is_not_a_fixed_decimal_so_a_decimal_column_refuses_it():
    # ROUNDUP returns a decimal number (a double in DAX), so a column declared decimal would
    # convert it on storing: that conversion is not translated. Undeclared, it is translated.
    declared, reason = translate_column(
        "ROUNDUP([Price], 2)", "Orders", ROUNDUP_COLUMNS, "number", "fixed decimal"
    )
    assert declared is None
    assert reason == (
        "the column is declared as a fixed decimal and its expression is not known to be one: DAX "
        "converts the value to the declared type, which is not translated"
    )
    undeclared, reason = translate_column(
        "ROUNDUP([Price], 2)", "Orders", ROUNDUP_COLUMNS, "number", None
    )
    assert reason is None, reason
    assert undeclared.startswith("CASE WHEN price > TRUNC(price, 2)")
