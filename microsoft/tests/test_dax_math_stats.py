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


@pytest.mark.parametrize("name", ["ASINH", "ACOSH", "ATANH"])
def test_inverse_hyperbolic_functions_are_refused_with_the_spec_reason(name):
    sql, reason = translate_measure(f"{name}(1)", resolve)
    assert sql is None
    assert reason.startswith(name + " ")
    assert "inverse hyperbolic" in reason
    assert "T622" in reason
    assert "overflows" in reason


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("SINH(2)", "SINH(2)"),
        ("COSH(-1.5)", "COSH(-1.5)"),
        ("TANH(0.5)", "TANH(0.5)"),
        # Overflow is not refused: DAX documents no overflow result (as for EXP), and the
        # spec leaves it unspecified, so the translation is the same function.
        ("COSH(1000)", "COSH(1000)"),
        ("SINH(COALESCE(SUM('Sales'[Qty]), 0))", "SINH(COALESCE(SUM(Sales.Qty), 0))"),
        ("TANH(COALESCE(SUM('Sales'[Qty]), 0)) * 2", "TANH(COALESCE(SUM(Sales.Qty), 0)) * 2"),
    ],
)
def test_hyperbolic_functions_translate_to_the_spec_function_in_measures(dax, sql):
    translated, reason = translate_measure(dax, resolve)
    assert reason is None
    assert translated == sql
    _parses_everywhere(translated)


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("SINH([Qty])", "SINH(qty)"),
        ("COSH([Qty] / 100)", "COSH(qty / 100)"),
        ("TANH([Qty] * -1)", "TANH(qty * -1)"),
    ],
)
def test_hyperbolic_functions_translate_in_calculated_columns(dax, sql):
    translated, reason = translate_column(dax, "Orders", COLUMNS)
    assert reason is None
    assert translated == sql
    _parses_everywhere(translated)


@pytest.mark.parametrize("name", ["SINH", "COSH", "TANH"])
def test_hyperbolic_function_of_a_nullable_column_is_refused(name):
    # A nullable column may be BLANK, and Microsoft does not document what the function
    # returns for BLANK, so the translation would be a guess.
    sql, reason = translate_column(f"{name}([Amount])", "Orders", COLUMNS)
    assert sql is None
    assert "may be BLANK" in reason


@pytest.mark.parametrize("name", ["SINH", "COSH", "TANH"])
def test_hyperbolic_function_of_an_aggregate_that_may_be_blank_is_refused(name):
    sql, reason = translate_measure(f"{name}(SUM('Sales'[Qty]))", resolve)
    assert sql is None
    assert "may be BLANK" in reason


@pytest.mark.parametrize("name", ["SINH", "COSH", "TANH"])
def test_hyperbolic_function_of_a_bare_measure_column_is_refused(name):
    sql, reason = translate_measure(f"{name}('Sales'[Qty])", resolve)
    assert sql is None
    assert reason


@pytest.mark.parametrize("name", ["SINH", "COSH", "TANH"])
def test_hyperbolic_function_of_blank_is_refused(name):
    sql, reason = translate_measure(f"{name}(BLANK())", resolve)
    assert sql is None
    assert "may be BLANK" in reason


@pytest.mark.parametrize("name", ["SINH", "COSH", "TANH"])
def test_hyperbolic_function_of_text_is_refused(name):
    sql, reason = translate_measure(f'{name}("1")', resolve)
    assert sql is None
    assert reason


@pytest.mark.parametrize("name", ["SINH", "COSH", "TANH"])
def test_hyperbolic_function_takes_exactly_one_argument(name):
    sql, reason = translate_measure(f"{name}(1, 2)", resolve)
    assert sql is None
    assert reason == f"{name} takes 1 argument(s)"


def _sqlite_has_math_functions():
    try:
        sqlite3.connect(":memory:").execute("SELECT sinh(0)")
    except sqlite3.OperationalError:
        return False
    return True


HYPERBOLIC_INPUTS = [-20.0, -2.5, -1.0, -1e-10, -1e-300, 0.0, 1e-300, 1e-10, 0.5, 1.0, 2.5, 20.0]


@pytest.mark.skipif(not _sqlite_has_math_functions(), reason="SQLite built without math functions")
@pytest.mark.parametrize("name", ["SINH", "COSH", "TANH"])
def test_hyperbolic_functions_execute_to_python_math(name):
    # Native functions, so the value matches math.* to floating-point precision on every
    # input, including the small ones where the exponential form loses digits.
    sql, reason = translate_column(f"{name}([Qty])", "Orders", COLUMNS)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Orders (qty REAL)")
    connection.executemany("INSERT INTO Orders VALUES (?)", [(v,) for v in HYPERBOLIC_INPUTS])
    got = [r[0] for r in connection.execute(f"SELECT {sql} FROM Orders")]
    expected = [getattr(math, name.lower())(v) for v in HYPERBOLIC_INPUTS]
    assert got == pytest.approx(expected, rel=1e-12, abs=1e-300)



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
