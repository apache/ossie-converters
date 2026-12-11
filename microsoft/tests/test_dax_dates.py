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

"""Tests for the DAX date functions: extraction, DATE, EDATE and EOMONTH.

A date that may be BLANK is refused (DAX reads BLANK as 30 December 1899, SQL gives
NULL), so every translation here starts from a value that can never be BLANK: a DATE
literal, COALESCE with one, or a column declared not nullable.
"""

import copy
import warnings

import pytest
import sqlglot

from ossie_microsoft._dax_to_sql import RowColumn, translate_column, translate_measure
from ossie_microsoft.ossie_to_semantic_model import convert_ossie_to_semantic_model
from ossie_microsoft.semantic_model_to_ossie import build_ossie_document, dump_yaml


def resolve(table, column):
    model = {
        ("Sales", "OrderDate"): ("Sales", "OrderDate", "Date"),
        ("Sales", "Stamp"): ("Sales", "Stamp", "DateTime"),
        ("Sales", "Zoned"): ("Sales", "Zoned", "DateTimeTz"),
        ("Sales", "Clock"): ("Sales", "Clock", "Time"),
        ("Sales", "Amount"): ("Sales", "Amount", "Decimal"),
    }
    return model.get((table, column))


#: An Orders table: a never-BLANK date, a nullable date, a never-BLANK datetime.
COLUMNS = {
    "Placed": RowColumn("placed_on", None, "date", nullable=False),
    "Shipped": RowColumn("shipped_on", None, "date"),
    "Stamp": RowColumn("created_at", None, "datetime", nullable=False),
    "Qty": RowColumn("qty", None, "number", nullable=False),
}


def column(dax):
    return translate_column(dax, "Orders", COLUMNS)


def _parses_everywhere(sql):
    for dialect in (None, "databricks", "snowflake", "bigquery", "postgres", "duckdb"):
        sqlglot.parse_one(sql, read=dialect)


# --- calculated columns: golden translations ----------------------------------


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("YEAR([Placed])", "YEAR(placed_on)"),
        ("QUARTER([Placed])", "QUARTER(placed_on)"),
        ("MONTH('Orders'[Placed])", "MONTH(placed_on)"),
        ("DAY([Placed])", "DAY(placed_on)"),
        ("YEAR([Stamp])", "YEAR(created_at)"),
        ("HOUR([Stamp])", "HOUR(created_at)"),
        ("MINUTE([Stamp])", "MINUTE(created_at)"),
        ("SECOND([Stamp])", "SECOND(created_at)"),
        ("EDATE([Placed], 3)", "DATEADD(month, 3, placed_on)"),
        ("EDATE([Placed], -1)", "DATEADD(month, -1, placed_on)"),
        ("EOMONTH([Placed], 0)",
         "CAST(DATEADD(day, -1, DATEADD(month, 1, DATE_TRUNC('month', placed_on))) AS DATE)"),
        ("EOMONTH([Placed], -2)",
         "CAST(DATEADD(day, -1, DATEADD(month, -1, DATE_TRUNC('month', placed_on))) AS DATE)"),
        ("EOMONTH([Stamp], 1)",
         "CAST(DATEADD(day, -1, DATEADD(month, 2, DATE_TRUNC('month', created_at))) AS DATE)"),
        ("YEAR(COALESCE([Shipped], DATE(2000, 1, 1)))",
         "YEAR(COALESCE(shipped_on, DATE '2000-01-01'))"),
        ("MONTH([Placed]) * 100 + DAY([Placed])",
         "MONTH(placed_on) * 100 + DAY(placed_on)"),
        ('IF(QUARTER([Placed]) = 4, "Q4", "other")',
         "CASE WHEN QUARTER(placed_on) = 4 THEN 'Q4' ELSE 'other' END"),
        # DATEDIFF: DAX and the spec both count the boundaries of the part crossed
        # (apache/ossie#816), and the interval keyword may be written in any case.
        ("DATEDIFF([Placed], DATE(2026, 1, 1), MONTH)",
         "DATEDIFF(month, placed_on, DATE '2026-01-01')"),
        ("DATEDIFF([Placed], [Placed], day)", "DATEDIFF(day, placed_on, placed_on)"),
        ("DATEDIFF(DATE(2015, 12, 31), DATE(2016, 1, 1), YEAR)",
         "DATEDIFF(year, DATE '2015-12-31', DATE '2016-01-01')"),
        ("DATEDIFF(DATE(2026, 1, 1), [Placed], QUARTER)",
         "DATEDIFF(quarter, DATE '2026-01-01', placed_on)"),
        ("DATEDIFF([Stamp], [Stamp], HOUR)", "DATEDIFF(hour, created_at, created_at)"),
        ("DATEDIFF([Stamp], [Stamp], SECOND)", "DATEDIFF(second, created_at, created_at)"),
        ("DATEDIFF([Placed], DATE(2026, 1, 1), MONTH) + 1",
         "DATEDIFF(month, placed_on, DATE '2026-01-01') + 1"),
        # DATEDIFF is a function call, so it is an atom: it composes under *, DIVIDE and
        # the right operand of - without parentheses.
        ("DATEDIFF([Placed], DATE(2026, 1, 1), MONTH) * 2",
         "DATEDIFF(month, placed_on, DATE '2026-01-01') * 2"),
        ("2 * DATEDIFF([Placed], DATE(2026, 1, 1), MONTH)",
         "2 * DATEDIFF(month, placed_on, DATE '2026-01-01')"),
        ("1 - DATEDIFF([Placed], DATE(2026, 1, 1), MONTH)",
         "1 - DATEDIFF(month, placed_on, DATE '2026-01-01')"),
        ("DIVIDE(DATEDIFF([Placed], DATE(2026, 1, 1), DAY), 7)",
         "DATEDIFF(day, placed_on, DATE '2026-01-01') / NULLIF(7, 0)"),
        # WEEKDAY: 1 is Sunday 1 .. Saturday 7, 2 is Monday 1 .. Sunday 7, 3 is Monday 0.
        ("WEEKDAY([Placed])", "MOD(EXTRACT(DAYOFWEEK FROM placed_on), 7) + 1"),
        ("WEEKDAY([Placed], 1)", "MOD(EXTRACT(DAYOFWEEK FROM placed_on), 7) + 1"),
        ("WEEKDAY([Placed], 2)", "EXTRACT(DAYOFWEEK FROM placed_on)"),
        ("WEEKDAY([Placed], 3)", "EXTRACT(DAYOFWEEK FROM placed_on) - 1"),
        ("WEEKDAY([Stamp], 2)", "EXTRACT(DAYOFWEEK FROM created_at)"),
        # A composite return is parenthesised where it binds looser than the operator.
        ("WEEKDAY([Placed], 3) * 2", "(EXTRACT(DAYOFWEEK FROM placed_on) - 1) * 2"),
        ("WEEKDAY([Placed], 1) * 2",
         "(MOD(EXTRACT(DAYOFWEEK FROM placed_on), 7) + 1) * 2"),
        ("WEEKDAY([Placed], 2) * 2", "EXTRACT(DAYOFWEEK FROM placed_on) * 2"),
        ("DIVIDE(10, WEEKDAY([Placed], 3))",
         "10 / NULLIF(EXTRACT(DAYOFWEEK FROM placed_on) - 1, 0)"),
        ("DIVIDE(10, WEEKDAY([Placed], 1))",
         "10 / NULLIF(MOD(EXTRACT(DAYOFWEEK FROM placed_on), 7) + 1, 0)"),
    ],
)
def test_date_functions_in_calculated_columns(dax, sql):
    assert column(dax) == (sql, None)
    _parses_everywhere(sql)


# --- measures -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("DATE(2024, 3, 15)", "DATE '2024-03-15'"),
        ("YEAR(DATE(2024, 3, 15))", "YEAR(DATE '2024-03-15')"),
        ("YEAR(COALESCE(MAX('Sales'[OrderDate]), DATE(1900, 1, 1)))",
         "YEAR(COALESCE(MAX(Sales.OrderDate), DATE '1900-01-01'))"),
        ("EOMONTH(DATE(2024, 1, 31), 1)",
         "CAST(DATEADD(day, -1, DATEADD(month, 2, DATE_TRUNC('month', DATE '2024-01-31'))) "
         "AS DATE)"),
        # A date and a datetime combine as a datetime, so HOUR can read the result.
        ("HOUR(COALESCE(MAX('Sales'[Stamp]), DATE(2000, 1, 1)))",
         "HOUR(COALESCE(MAX(Sales.Stamp), DATE '2000-01-01'))"),
        ("DATEDIFF(COALESCE(MIN('Sales'[OrderDate]), DATE(2000, 1, 1)), "
         "COALESCE(MAX('Sales'[OrderDate]), DATE(2000, 1, 1)), DAY)",
         "DATEDIFF(day, COALESCE(MIN(Sales.OrderDate), DATE '2000-01-01'), "
         "COALESCE(MAX(Sales.OrderDate), DATE '2000-01-01'))"),
        # Composition: the boundary count in a product, and under DIVIDE.
        ("DATEDIFF(COALESCE(MIN('Sales'[OrderDate]), DATE(2000, 1, 1)), "
         "COALESCE(MAX('Sales'[OrderDate]), DATE(2000, 1, 1)), DAY) * 2",
         "DATEDIFF(day, COALESCE(MIN(Sales.OrderDate), DATE '2000-01-01'), "
         "COALESCE(MAX(Sales.OrderDate), DATE '2000-01-01')) * 2"),
        ("DIVIDE(DATEDIFF(COALESCE(MIN('Sales'[OrderDate]), DATE(2000, 1, 1)), "
         "COALESCE(MAX('Sales'[OrderDate]), DATE(2000, 1, 1)), DAY), 7)",
         "DATEDIFF(day, COALESCE(MIN(Sales.OrderDate), DATE '2000-01-01'), "
         "COALESCE(MAX(Sales.OrderDate), DATE '2000-01-01')) / NULLIF(7, 0)"),
        ("WEEKDAY(DATE(2024, 3, 15), 2)", "EXTRACT(DAYOFWEEK FROM DATE '2024-03-15')"),
        ("WEEKDAY(COALESCE(MAX('Sales'[OrderDate]), DATE(1900, 1, 1)))",
         "MOD(EXTRACT(DAYOFWEEK FROM COALESCE(MAX(Sales.OrderDate), DATE '1900-01-01')), 7) + 1"),
        ("DIVIDE(10, WEEKDAY(DATE(2024, 3, 15), 3))",
         "10 / NULLIF(EXTRACT(DAYOFWEEK FROM DATE '2024-03-15') - 1, 0)"),
    ],
)
def test_date_functions_in_measures(dax, sql):
    assert translate_measure(dax, resolve) == (sql, None)
    _parses_everywhere(sql)


# --- refusals ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        # BLANK is 30 December 1899 in DAX, NULL in SQL.
        ("YEAR([Shipped])", "date that may be BLANK"),
        ("EOMONTH([Shipped], 0)", "date that may be BLANK"),
        # HOUR of a date-only value is 0 in DAX; the spec's HOUR takes a timestamp.
        ("HOUR([Placed])", "needs a datetime value"),
        # Whether EDATE keeps the time of day is not documented.
        ("EDATE([Stamp], 1)", "needs a date value"),
        ("YEAR([Qty])", "YEAR of a number value"),
        ("EDATE([Placed], [Qty])", "integer literal number of months"),
        ("EDATE([Placed], 1.5)", "integer literal number of months"),
        ("EOMONTH([Placed])", "EOMONTH takes 2 arguments"),
        ("YEAR([Placed], 1)", "YEAR takes 1 argument"),
        # The spec's weeks start on Monday; DAX does not document DATEDIFF's week start.
        ("DATEDIFF([Placed], [Placed], WEEK)", "week start"),
        ("DATEDIFF([Placed], [Shipped], DAY)", "date that may be BLANK"),
        ("DATEDIFF([Placed], [Stamp], DAY)", "a date and a datetime"),
        # Hours between date-only values: HOUR is translated only for a datetime.
        ("DATEDIFF([Placed], [Placed], HOUR)", "needs a datetime value"),
        ("DATEDIFF([Placed], [Placed], 1)", "interval keyword"),
        ("DATEDIFF([Placed], [Placed], FORTNIGHT)", "is not one of"),
        ("VAR MONTH = 1 RETURN DATEDIFF([Placed], [Placed], MONTH)", "interval keyword"),
        ("DATEDIFF([Placed], [Placed])", "DATEDIFF takes 3 arguments"),
        ("[Placed] + 1", "later tier"),
        # WEEKDAY of a date that may be BLANK reads 30 December 1899, as the other parts do.
        ("WEEKDAY([Shipped])", "date that may be BLANK"),
        ("WEEKDAY([Qty])", "WEEKDAY of a number value"),
        ("WEEKDAY([Placed], [Qty])", "literal return_type"),
        ("WEEKDAY([Placed], -1)", "literal return_type"),
        ("WEEKDAY([Placed], 4)", "return_type 4 is not translated"),
        # 11 to 17 number the days from another first day; not translated yet.
        ("WEEKDAY([Placed], 11)", "later tier"),
        ("WEEKDAY([Placed], 1, 2)", "WEEKDAY takes 1 or 2 arguments"),
    ],
)
def test_date_refusals_in_calculated_columns(dax, reason):
    sql, why = column(dax)
    assert sql is None
    assert reason in why, why


@pytest.mark.parametrize(
    ("dax", "reason"),
    [
        # MAX over a date is BLANK on an empty set.
        ("YEAR(MAX('Sales'[OrderDate]))", "date that may be BLANK"),
        ("WEEKDAY(MAX('Sales'[OrderDate]), 2)", "date that may be BLANK"),
        ("YEAR(COALESCE(MAX('Sales'[Zoned]), DATE(2000, 1, 1)))", "results of different types"),
        ("MONTH(COALESCE(MAX('Sales'[Clock]), DATE(2000, 1, 1)))", "results of different types"),
        ("YEAR(COALESCE(MAX('Sales'[Amount]), 0))", "YEAR of a number value"),
        # DAX shifts years before 1900 and rolls out-of-range parts over.
        ("DATE(99, 1, 1)", "from year 1900 on"),
        ("DATE(2024, 13, 1)", "valid date"),
        ("DATE(2023, 2, 29)", "valid date"),
        ("DATE(YEAR(DATE(2024, 1, 1)), 1, 1)", "integer literals"),
        ("DATE(2024, 1)", "DATE takes 3 arguments"),
        ("DATEDIFF(MIN('Sales'[OrderDate]), MAX('Sales'[OrderDate]), DAY)",
         "date that may be BLANK"),
    ],
)
def test_date_refusals_in_measures(dax, reason):
    sql, why = translate_measure(dax, resolve)
    assert sql is None
    assert reason in why, why


# --- import -----------------------------------------------------------------------


def _with_columns(bim, *columns):
    model = copy.deepcopy(bim)
    sales = next(t for t in model["model"]["tables"] if t["name"] == "Sales")
    sales["columns"] = list(sales["columns"]) + list(columns)
    return model


def _dialects(element):
    return {d["dialect"]: d["expression"] for d in element["expression"]["nonportable_dialects"]}


def _field(document, name):
    sales = next(d for d in document["datasets"] if d["name"] == "Sales")
    return next(f for f in sales["fields"] if f["name"] == name)


_DATE_COLUMNS = (
    {"name": "Booked", "dataType": "dateTime", "formatString": "yyyy-mm-dd",
     "sourceColumn": "booked_on", "isNullable": False},
    {"name": "Logged", "dataType": "dateTime", "formatString": "yyyy-mm-dd hh:nn:ss",
     "sourceColumn": "logged_at", "isNullable": False},
    {"name": "BookedYear", "type": "calculated", "dataType": "double",
     "expression": "YEAR([Booked])"},
    {"name": "LoggedHour", "type": "calculated", "dataType": "double",
     "expression": "HOUR([Logged])"},
    {"name": "BookedHour", "type": "calculated", "dataType": "double",
     "expression": "HOUR([Booked])"},
    # A date part is a whole number, so it is translated in an int64 column too.
    {"name": "BookedYearWhole", "type": "calculated", "dataType": "int64",
     "expression": "YEAR([Booked])"},
    # DATEDIFF is a whole number too.
    {"name": "BookedDaysWhole", "type": "calculated", "dataType": "int64",
     "expression": "DATEDIFF([Booked], DATE(2026, 1, 1), DAY)"},
    # WEEKDAY is a whole number for each return type.
    {"name": "BookedWeekdayWhole", "type": "calculated", "dataType": "int64",
     "expression": "WEEKDAY([Booked], 2)"},
    {"name": "BookedWeekdayType1Whole", "type": "calculated", "dataType": "int64",
     "expression": "WEEKDAY([Booked])"},
    {"name": "BookedWeekdayType3Whole", "type": "calculated", "dataType": "int64",
     "expression": "WEEKDAY([Booked], 3)"},
    {"name": "BookedWeekdayDecimal", "type": "calculated", "dataType": "decimal",
     "expression": "WEEKDAY([Booked], 2)"},
)


def test_import_reads_date_and_datetime_columns_from_the_format_string(bim):
    # A dateTime with a date-only format string is a date, as on import.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        document = build_ossie_document(_with_columns(bim, *_DATE_COLUMNS), translate_dax=True)
    assert _dialects(_field(document, "BookedYear"))["OSSIE_SQL_2026"] == "YEAR(booked_on)"
    assert _dialects(_field(document, "LoggedHour"))["OSSIE_SQL_2026"] == "HOUR(logged_at)"
    assert list(_dialects(_field(document, "BookedHour"))) == ["DAX"]
    whole = _dialects(_field(document, "BookedYearWhole"))
    assert whole["OSSIE_SQL_2026"] == "YEAR(booked_on)"
    days = _dialects(_field(document, "BookedDaysWhole"))
    assert days["OSSIE_SQL_2026"] == "DATEDIFF(day, booked_on, DATE '2026-01-01')"
    # WEEKDAY in an int64 column, for each return type, and in a decimal column.
    assert _dialects(_field(document, "BookedWeekdayWhole"))["OSSIE_SQL_2026"] == (
        "EXTRACT(DAYOFWEEK FROM booked_on)")
    assert _dialects(_field(document, "BookedWeekdayType1Whole"))["OSSIE_SQL_2026"] == (
        "MOD(EXTRACT(DAYOFWEEK FROM booked_on), 7) + 1")
    assert _dialects(_field(document, "BookedWeekdayType3Whole"))["OSSIE_SQL_2026"] == (
        "EXTRACT(DAYOFWEEK FROM booked_on) - 1")
    assert _dialects(_field(document, "BookedWeekdayDecimal"))["OSSIE_SQL_2026"] == (
        "EXTRACT(DAYOFWEEK FROM booked_on)")


def test_an_annotated_time_column_does_not_translate_year(bim):
    # The annotation wins over the format, as on import. Clock is portable Time,
    # which has no year, so YEAR stays DAX instead of becoming YEAR(clock).
    # A Date annotation likewise wins over a time-bearing format: YEAR still
    # translates, and HOUR does not.
    columns = (
        {"name": "Clock", "dataType": "dateTime", "formatString": "Long Time",
         "sourceColumn": "clock", "isNullable": False,
         "annotations": [{"name": "UnderlyingDateTimeDataType", "value": "Time"}]},
        {"name": "ClockYear", "type": "calculated", "dataType": "int64",
         "expression": "YEAR([Clock])"},
        {"name": "Opened", "dataType": "dateTime", "formatString": "Long Time",
         "sourceColumn": "opened_on", "isNullable": False,
         "annotations": [{"name": "UnderlyingDateTimeDataType", "value": "Date"}]},
        {"name": "OpenedYear", "type": "calculated", "dataType": "int64",
         "expression": "YEAR([Opened])"},
        {"name": "OpenedHour", "type": "calculated", "dataType": "int64",
         "expression": "HOUR([Opened])"},
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        document = build_ossie_document(_with_columns(bim, *columns), translate_dax=True)
    assert _field(document, "Clock")["datatype"] == "Time"
    assert _field(document, "Opened")["datatype"] == "Date"
    assert _dialects(_field(document, "ClockYear")) == {"DAX": "YEAR([Clock])"}
    assert _dialects(_field(document, "OpenedYear"))["OSSIE_SQL_2026"] == "YEAR(opened_on)"
    assert _dialects(_field(document, "OpenedHour")) == {"DAX": "HOUR([Opened])"}


def test_count_of_an_annotated_time_column_translates(bim):
    # kind "time" is a non-boolean column, so COUNT and DISTINCTCOUNT follow the
    # same rule as text, date and datetime. MIN and MAX already did.
    model = _with_columns(
        bim,
        {"name": "Clock", "dataType": "dateTime", "formatString": "Long Time",
         "sourceColumn": "clock",
         "annotations": [{"name": "UnderlyingDateTimeDataType", "value": "Time"}]},
    )
    sales = next(table for table in model["model"]["tables"] if table["name"] == "Sales")
    sales["measures"] = list(sales.get("measures") or []) + [
        {"name": "Clock Count", "expression": "COUNT(Sales[Clock])"},
        {"name": "Clock Distinct", "expression": "DISTINCTCOUNT(Sales[Clock])"},
        {"name": "Clock Min", "expression": "MIN(Sales[Clock])"},
        {"name": "Clock Max", "expression": "MAX(Sales[Clock])"},
    ]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        document = build_ossie_document(model, translate_dax=True)

    def metric(name):
        # Measures that read only Sales are dataset-scoped metrics of Sales.
        sales = next(d for d in document["datasets"] if d["name"] == "Sales")
        return next(item for item in sales["metrics"] if item["name"] == name)

    assert _field(document, "Clock")["datatype"] == "Time"
    assert _dialects(metric("Clock Count"))["OSSIE_SQL_2026"] == "COUNT(Clock)"
    assert _dialects(metric("Clock Distinct"))["OSSIE_SQL_2026"] == (
        "(COUNT(DISTINCT Clock) + MAX(CASE WHEN Clock IS NULL THEN 1 ELSE 0 END))"
    )
    assert _dialects(metric("Clock Min"))["OSSIE_SQL_2026"] == "MIN(Clock)"
    assert _dialects(metric("Clock Max"))["OSSIE_SQL_2026"] == "MAX(Clock)"


# A calculated column stores its value converted to its declared type, so a date in a
# column declared as a datetime (a dateTime without a date-only format string) stays DAX.
@pytest.mark.parametrize(
    ("dax", "declared", "translated"),
    [
        ("EDATE([Placed], 1)", "date", True),
        ("EDATE([Placed], 1)", "datetime", False),
        ("[Stamp]", "datetime", True),
        ("[Stamp]", "date", False),
        ("YEAR([Placed])", "number", True),
        ("YEAR([Placed])", "date", False),
    ],
)
def test_a_date_column_is_translated_only_as_its_declared_type(dax, declared, translated):
    sql, reason = translate_column(dax, "Orders", COLUMNS, declared)
    assert (sql is not None) == translated, reason
    if not translated:
        assert f"the column is declared as {declared}" in reason


def test_round_trip_with_date_translations_is_unchanged(bim):
    # Export prefers DAX, so a translated column goes back as the same calculated column.
    model = _with_columns(bim, *_DATE_COLUMNS)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        plain = convert_ossie_to_semantic_model(dump_yaml(build_ossie_document(model)))
        translated = convert_ossie_to_semantic_model(
            dump_yaml(build_ossie_document(model, translate_dax=True))
        )
    assert translated == plain
