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

"""Tests for the DAX information functions: ISEVEN, ISODD and the type tests.

Each type test answers from the kind of its argument. A value that may be BLANK is
translated only where the DAX reference settles the answer for BLANK: ISTEXT and ISNONTEXT
say so explicitly, and ISNUMBER, ISLOGICAL and ISBOOLEAN answer FALSE for any value that is
not of their type. ISEVEN and ISODD are refused for a nullable argument.
"""

import math
import sqlite3

import pytest
import sqlglot

from ossie_microsoft._dax_to_sql import RowColumn, translate_column, translate_measure


def resolve(table, column):
    model = {
        ("Sales", "Amount"): ("Sales", "Amount", "Decimal"),
        ("Sales", "Customer"): ("Sales", "Customer", "String"),
        ("Sales", "Note"): ("Sales", "Note", None),  # the model gives no datatype
    }
    return model.get((table, column))


#: Calculated-column inputs with every nullability and kind the type tests read.
COLUMNS = {
    "Qty": RowColumn("qty", None, "number", nullable=False),
    "Amount": RowColumn("amount", None, "number"),
    "Name": RowColumn("name", None, "text"),
    "Code": RowColumn("code", None, "text", nullable=False),
    "Active": RowColumn("active", None, "boolean", nullable=False),
    "Flag": RowColumn("flag", None, "boolean"),
    "Placed": RowColumn("placed_on", None, "date", nullable=False),
}


def column(dax):
    return translate_column(dax, "Orders", COLUMNS)


def _parses_everywhere(sql):
    for dialect in (None, "databricks", "snowflake", "bigquery", "postgres", "duckdb"):
        sqlglot.parse_one(sql, read=dialect)


# --- golden translations ------------------------------------------------------


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("ISEVEN([Qty])", "MOD(TRUNC(qty, 0), 2) = 0"),
        ("ISODD([Qty])", "MOD(TRUNC(qty, 0), 2) <> 0"),
        ("ISNUMBER([Qty])", "TRUE"),
        ("ISNUMBER([Amount])", "amount IS NOT NULL"),
        ("ISNUMBER([Name])", "FALSE"),
        ("ISNUMBER([Active])", "FALSE"),
        ("ISNUMERIC([Qty])", "TRUE"),
        ("ISTEXT([Code])", "TRUE"),
        ("ISTEXT([Name])", "name IS NOT NULL"),
        ("ISTEXT([Qty])", "FALSE"),
        ("ISSTRING([Name])", "name IS NOT NULL"),
        ("ISNONTEXT([Code])", "FALSE"),
        ("ISNONTEXT([Name])", "name IS NULL"),
        ("ISNONTEXT([Qty])", "TRUE"),
        ("ISLOGICAL([Active])", "TRUE"),
        ("ISLOGICAL([Flag])", "flag IS NOT NULL"),
        ("ISLOGICAL([Qty])", "FALSE"),
        ("ISBOOLEAN([Active])", "TRUE"),
        ("ISLOGICAL([Placed])", "FALSE"),
    ],
)
def test_translates_information_functions_on_columns(dax, sql):
    translated, reason = column(dax)
    assert reason is None
    assert translated == sql
    _parses_everywhere(translated)


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("ISEVEN(4)", "MOD(TRUNC(4, 0), 2) = 0"),
        ("ISODD(-3)", "MOD(TRUNC(-3, 0), 2) <> 0"),
        ("ISEVEN(2 + 3)", "MOD(TRUNC(2 + 3, 0), 2) = 0"),
        ("ISNUMBER(0)", "TRUE"),
        ("ISNUMBER(BLANK())", "FALSE"),  # "TRUE if numeric, otherwise FALSE"
        ("ISLOGICAL(BLANK())", "FALSE"),  # "FALSE if any value other than TRUE or FALSE"
        ('ISTEXT("")', "TRUE"),
        ("ISTEXT(42)", "FALSE"),
    ],
)
def test_translates_information_functions_on_literals(dax, sql):
    translated, reason = translate_measure(dax, resolve)
    assert reason is None
    assert translated == sql


@pytest.mark.parametrize(
    ("alias", "name"),
    [("ISNUMERIC", "ISNUMBER"), ("ISSTRING", "ISTEXT"), ("ISBOOLEAN", "ISLOGICAL")],
)
def test_aliases_translate_to_the_same_sql(alias, name):
    assert translate_measure(f"{alias}(7)", resolve) == translate_measure(f"{name}(7)", resolve)


def test_a_type_test_composes_with_if_and_division_by_a_literal():
    translated, reason = column("IF(ISTEXT([Name]), 1, 0)")
    assert reason is None
    assert translated == "CASE WHEN name IS NOT NULL THEN 1 ELSE 0 END"
    translated, reason = column("IF(ISEVEN([Qty]), [Qty] / 2, 0)")
    assert reason is None
    assert translated == "CASE WHEN MOD(TRUNC(qty, 0), 2) = 0 THEN qty / 2 ELSE 0 END"
    _parses_everywhere(translated)


# --- refusals -------------------------------------------------------------------


@pytest.mark.parametrize(
    "dax",
    [
        "ISEVEN(SUM('Sales'[Amount]))",   # an aggregate may be BLANK
        "ISODD(SUM('Sales'[Amount]))",
        "ISEVEN(BLANK())",
        "ISEVEN('Sales'[Customer])",      # text is not a number
        "ISTEXT(MAX('Sales'[Note]))",     # a column whose type the model does not give
        "ISERROR(1)",                    # there are no DAX error values to test
        "ISINTEGER(1)",                   # the integer subtype is not typed
        "ISDOUBLE(1)",
        "ISDECIMAL(1)",
        "ISCURRENCY(1)",
        "ISINT64(1)",
        "ISDATETIME(1)",
    ],
)
def test_refuses_type_tests_the_reference_does_not_settle(dax):
    sql, reason = translate_measure(dax, resolve)
    assert sql is None
    assert reason


def test_a_date_argument_is_refused_for_the_number_test():
    _, reason = column("ISNUMBER([Placed])")
    assert reason is not None
    assert "of a date value is not translated" in reason


def test_iserror_refusal_says_why():
    _, reason = translate_measure("ISERROR(1)", resolve)
    assert reason.startswith("ISERROR tests for a DAX error value")


@pytest.mark.parametrize(
    "name", ["ISCURRENCY", "ISDECIMAL", "ISDOUBLE", "ISINT64", "ISINTEGER", "ISDATETIME"]
)
def test_subtype_refusals_name_the_function(name):
    _, reason = translate_measure(f"{name}(1)", resolve)
    assert reason.startswith(name + " ")


def test_untyped_column_refusal_names_the_missing_type():
    _, reason = translate_measure("ISTEXT(MAX('Sales'[Note]))", resolve)
    assert "whose type the model does not give" in reason


def test_nullable_argument_refusal_says_blank_is_undocumented():
    _, reason = translate_measure("ISEVEN(SUM('Sales'[Amount]))", resolve)
    assert "may be BLANK" in reason
    assert "COALESCE" in reason


# --- execution ------------------------------------------------------------------


def _register_trunc(connection):
    # SQLite's TRUNC takes one argument; the spec's TRUNC(x, d) is registered for the test.
    def trunc(value, places):
        if value is None:
            return None
        factor = 10**places
        return math.trunc(value * factor) / factor

    connection.create_function("TRUNC", 2, trunc)


@pytest.mark.parametrize(
    ("dax", "expected"),
    [("ISEVEN(0)", True), ("ISODD(0)", False), ("ISEVEN(-3)", False), ("ISODD(-3)", True)],
)
def test_parity_of_a_literal_executes_to_the_dax_value(dax, expected):
    sql, reason = translate_measure(dax, resolve)
    assert reason is None
    connection = sqlite3.connect(":memory:")
    _register_trunc(connection)
    assert bool(connection.execute(f"SELECT {sql}").fetchone()[0]) is expected


def test_parity_truncates_a_non_integer_first_as_dax_does():
    # DAX truncates before testing: 2.5 and -2.5 are even (2 and -2), -3 is odd.
    values = [-3, -2.5, -2, 0, 1, 2, 2.5, 3]
    expected_even = [False, True, True, True, False, True, True, False]
    connection = sqlite3.connect(":memory:")
    _register_trunc(connection)
    connection.execute("CREATE TABLE Orders (qty NUMERIC)")
    connection.executemany("INSERT INTO Orders VALUES (?)", [(v,) for v in values])
    even_sql, reason = column("ISEVEN([Qty])")
    assert reason is None
    got_even = [bool(r[0]) for r in connection.execute(f"SELECT {even_sql} FROM Orders")]
    assert got_even == expected_even
    odd_sql, _ = column("ISODD([Qty])")
    got_odd = [bool(r[0]) for r in connection.execute(f"SELECT {odd_sql} FROM Orders")]
    assert got_odd == [not e for e in expected_even]


def test_text_tests_on_a_nullable_column_follow_the_documented_blank_answer():
    # ISTEXT(BLANK) is FALSE and the empty string is text; ISNONTEXT is the reverse.
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE Orders (name TEXT)")
    connection.executemany("INSERT INTO Orders VALUES (?)", [("ann",), ("",), (None,)])
    is_text, _ = column("ISTEXT([Name])")
    is_nontext, _ = column("ISNONTEXT([Name])")
    got_text = [bool(r[0]) for r in connection.execute(f"SELECT {is_text} FROM Orders")]
    got_nontext = [bool(r[0]) for r in connection.execute(f"SELECT {is_nontext} FROM Orders")]
    assert got_text == [True, True, False]
    assert got_nontext == [False, False, True]
