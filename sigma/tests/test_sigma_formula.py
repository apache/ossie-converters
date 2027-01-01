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

import sqlite3

import pytest

from ossie_sigma.sigma_formula import (
    ColumnRef,
    FormulaParseError,
    PortableSQL,
    is_plain_column_ref,
    parse_formula,
    sql_to_sigma_formula,
    to_ansi_sql,
    to_sql,
)


@pytest.mark.parametrize(
    ("formula", "dataset_alias", "expected_sql"),
    [
        ("[Amount]", "Orders", '"Amount"'),
        ("[Orders/Amount]", "Orders", '"Amount"'),
        ("[Orders/Amount]", None, '"Orders"."Amount"'),
        ("Sum([Amount])", "Orders", 'SUM("Amount")'),
        ("CountDistinct([Order Id])", "Orders", 'COUNT(DISTINCT "Order Id")'),
        ('If([Status] = "closed", 1, 0)', "Orders", "CASE WHEN \"Status\" = 'closed' THEN 1 ELSE 0 END"),
        ("IfNull([X], 0)", "Orders", 'COALESCE("X", 0)'),
        ("IsNull([X])", "Orders", '"X" IS NULL'),
        ("IsNotNull([X])", "Orders", 'NOT "X" IS NULL'),
        ('[A] & " " & [B]', "T", "\"A\" || ' ' || \"B\""),
        ("Left([Name], 3)", "T", 'SUBSTRING("Name", 1, 3)'),
        ("Right([Name], 3)", "T", 'SUBSTRING("Name", LENGTH("Name") - 3 + 1, 3)'),
        ("Mid([Name], 2, 3)", "T", 'SUBSTRING("Name", 2, 3)'),
        ("Year([Created At])", "T", 'EXTRACT(YEAR FROM "Created At")'),
        ("Upper(Trim([Name]))", "T", 'UPPER(TRIM("Name"))'),
        ("[Qty] * [Price] + 1", "T", '"Qty" * "Price" + 1'),
        ("([Qty] + 1) * [Price]", "T", '("Qty" + 1) * "Price"'),
        ("Median([Amount])", "T", 'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "Amount")'),
        ('SumIf([Amount], [Status] = "won")', "T", "SUM(CASE WHEN \"Status\" = 'won' THEN \"Amount\" END)"),
        (
            'SumIf([Amount], [Status] = "won", [Qty] > 0)',
            "T",
            "SUM(CASE WHEN \"Status\" = 'won' AND \"Qty\" > 0 THEN \"Amount\" END)",
        ),
        ('AvgIf([Amount], [Status] = "won")', "T", "AVG(CASE WHEN \"Status\" = 'won' THEN \"Amount\" END)"),
        (
            'AverageIf([Amount], [Status] = "won")',
            "T",
            "AVG(CASE WHEN \"Status\" = 'won' THEN \"Amount\" END)",
        ),
        (
            'CountDistinctIf([Cust], [Status] = "won")',
            "T",
            "COUNT(DISTINCT CASE WHEN \"Status\" = 'won' THEN \"Cust\" END)",
        ),
        (
            'CountDistinctIf([Cust], [Status] = "won", [Qty] > 0)',
            "T",
            "COUNT(DISTINCT CASE WHEN \"Status\" = 'won' AND \"Qty\" > 0 THEN \"Cust\" END)",
        ),
        ("CountIf([Qty] > 1)", "T", 'COUNT(CASE WHEN "Qty" > 1 THEN 1 END)'),
        (
            'CountIf([Qty] > 1, [Status] = "won")',
            "T",
            "COUNT(CASE WHEN \"Qty\" > 1 AND \"Status\" = 'won' THEN 1 END)",
        ),
        ('Contains([Name], "a")', "T", "\"Name\" LIKE '%' || 'a' || '%'"),
        # Contains(), StartsWith() and EndsWith() match the exact text, so % and _ are escaped.
        ('Contains([Name], "50%")', "T", "\"Name\" LIKE '%50!%%' ESCAPE '!'"),
        ('StartsWith([Name], "a_b!")', "T", "\"Name\" LIKE 'a!_b!!%' ESCAPE '!'"),
        # Without ESCAPE, PostgreSQL would read the backslash as an escape character.
        ('Contains([Name], "a\\b")', "T", "\"Name\" LIKE '%a\\b%' ESCAPE '!'"),
        ('EndsWith([Name], "_x")', "T", "\"Name\" LIKE '%!_x' ESCAPE '!'"),
        ('Not Contains([Name], "_")', "T", "NOT \"Name\" LIKE '%!_%' ESCAPE '!'"),
        ("Concat([A], [B])", "T", '"A" || "B"'),
        ("2 ^ 3", "T", "POWER(2, 3)"),
        ('DateAdd("day", 3, [D])', "T", 'DATEADD(DAY, 3, "D")'),
        ('DateAdd("month", -1, [D])', "T", 'DATEADD(MONTH, -1, "D")'),
        ('Max(DateAdd("hour", 2, [D]))', "T", 'MAX(DATEADD(HOUR, 2, "D"))'),
        ("If([A] = [B], Null(), [A])", "T", 'CASE WHEN "A" = "B" THEN NULL ELSE "A" END'),
        # Sigma's If() returns Null when the else argument is omitted.
        ("If([A] > 0, [B])", "T", 'CASE WHEN "A" > 0 THEN "B" END'),
        # Sigma's If() is variadic: condition/value pairs, then an optional else.
        ("If([A] > 1, 1, [A] > 0, 2)", "T", 'CASE WHEN "A" > 1 THEN 1 WHEN "A" > 0 THEN 2 END'),
        ("If([A] > 1, 1, [A] > 0, 2, 3)", "T", 'CASE WHEN "A" > 1 THEN 1 WHEN "A" > 0 THEN 2 ELSE 3 END'),
        (
            "If([A] > 2, 1, [A] > 1, 2, [A] > 0, 3, 4)",
            "T",
            'CASE WHEN "A" > 2 THEN 1 WHEN "A" > 1 THEN 2 WHEN "A" > 0 THEN 3 ELSE 4 END',
        ),
        ("NullIf([A], 0)", "T", 'NULLIF("A", 0)'),
        ("Text([Employee Number])", "T", 'CAST("Employee Number" AS VARCHAR)'),
        ("Number([A])", "T", 'CAST("A" AS DOUBLE)'),
        # Sigma's Int() rounds down, so it is FLOOR rather than CAST AS INT.
        ("Int([A])", "T", 'FLOOR("A")'),
        (
            "CountDistinctIf(Text([Employee Number]) & [Region], [Hours] > 0)",
            "T",
            'COUNT(DISTINCT CASE WHEN "Hours" > 0 THEN CAST("Employee Number" AS VARCHAR) || "Region" END)',
        ),
        ("Percentile([X], 0.75)", "T", 'PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY "X")'),
        ("StdDev([X])", "T", 'STDDEV_SAMP("X")'),
        ("-[X]", "T", '-"X"'),
        ("NOT [X]", "T", 'NOT "X"'),
        # An embedded quote must be escaped by sqlglot's generator, not by hand.
        ('[He said "hi"]', "T", '"He said ""hi"""'),
        ('If([X] = "it""s", 1, 0)', "T", "CASE WHEN \"X\" = 'it\"s' THEN 1 ELSE 0 END"),
    ],
)
def test_translatable_formulas(formula, dataset_alias, expected_sql):
    node = parse_formula(formula)
    assert to_ansi_sql(node, dataset_alias=dataset_alias) == expected_sql


def test_renders_to_a_warehouse_dialect_from_the_same_tree():
    """The sqlglot intermediate tree is what makes non-ANSI targets a one-liner."""
    node = parse_formula('If([Status] = "won", [Amount], 0)')
    assert to_sql(node, "Orders", dialect="snowflake") == (
        "CASE WHEN \"Status\" = 'won' THEN \"Amount\" ELSE 0 END"
    )
    assert to_sql(node, "Orders", dialect="bigquery") == (
        "CASE WHEN `Status` = 'won' THEN `Amount` ELSE 0 END"
    )


@pytest.mark.parametrize(
    ("formula", "expected_sql", "expected_back"),
    [
        (
            "PercentileCont([X], 0.9)",
            'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "X")',
            "PercentileCont([X], 0.9)",
        ),
        (
            "PercentileDisc([X], 0.9)",
            'PERCENTILE_DISC(0.9) WITHIN GROUP (ORDER BY "X")',
            "PercentileDisc([X], 0.9)",
        ),
        (
            "PercentileCont([X], 0.5)",
            'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "X")',
            "PercentileCont([X], 0.5)",
        ),
        (
            "PercentileDisc([X], 0.5)",
            'PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY "X")',
            "PercentileDisc([X], 0.5)",
        ),
        (
            "PercentileCont([T/Order Amount], 0.75)",
            'PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY "Order Amount")',
            "PercentileCont([Order Amount], 0.75)",
        ),
    ],
)
def test_percentile_functions_translate_both_ways(formula, expected_sql, expected_back):
    assert to_ansi_sql(parse_formula(formula), dataset_alias="T") == expected_sql
    back = sql_to_sigma_formula(expected_sql, dataset_alias="T")
    assert back == expected_back
    assert to_ansi_sql(parse_formula(back), dataset_alias="T") == expected_sql


def test_median_round_trips_through_its_portable_sql_form():
    sql = to_ansi_sql(parse_formula("Median([X])"), dataset_alias="T")
    assert sql == 'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "X")'
    back = sql_to_sigma_formula(sql, dataset_alias="T")
    assert back == "PercentileCont([X], 0.5)"
    assert to_ansi_sql(parse_formula(back), dataset_alias="T") == sql


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ('MEDIAN("X")', "Median([X])"),
        ('MEDIAN("T"."X")', "Median([X])"),
        ('PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "T"."X" ASC)', "PercentileCont([X], 0.9)"),
        ('PERCENTILE_DISC(0.9) WITHIN GROUP (ORDER BY "other"."X")', "PercentileDisc([other/X], 0.9)"),
        ('PERCENTILE_CONT(0.7) WITHIN GROUP (ORDER BY "X" + 1)', "PercentileCont(([X] + 1), 0.7)"),
    ],
)
def test_reverse_percentiles_preserve_value_and_dataset_scope(sql, expected):
    result = sql_to_sigma_formula(sql, dataset_alias="T")
    assert result == expected
    assert parse_formula(result) is not None


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ('MEDIAN("T"."X")', "Median([warehouse/X])"),
        (
            'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "T"."X")',
            "PercentileCont([warehouse/X], 0.9)",
        ),
        (
            'PERCENTILE_DISC(0.9) WITHIN GROUP (ORDER BY "source"."X")',
            "PercentileDisc([warehouse/X], 0.9)",
        ),
        (
            'PERCENTILE_DISC(0.9) WITHIN GROUP (ORDER BY "other"."X")',
            "PercentileDisc([other/X], 0.9)",
        ),
    ],
)
def test_reverse_percentiles_preserve_source_alias(sql, expected):
    assert sql_to_sigma_formula(sql, dataset_alias="T", source_alias="warehouse") == expected


def test_legacy_percentile_alias_still_round_trips_as_continuous():
    sql = to_ansi_sql(parse_formula("Percentile([X], 0.9)"), dataset_alias="T")
    assert sql == 'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "X")'
    assert sql_to_sigma_formula(sql, dataset_alias="T") == "PercentileCont([X], 0.9)"


@pytest.mark.parametrize(
    "formula",
    [
        "Median()",
        "Median([X], 0.5)",
        "PercentileCont([X])",
        "PercentileDisc([X], 0.9, 1)",
    ],
)
def test_percentiles_with_unsupported_arity_return_none(formula):
    assert to_ansi_sql(parse_formula(formula)) is None


@pytest.mark.parametrize("aggregate", ["PERCENTILE_CONT", "PERCENTILE_DISC"])
@pytest.mark.parametrize(
    "template",
    [
        '{aggregate}(0.9)',
        '{aggregate}("X", 0.9)',
        '{aggregate}(0.9, 0.1) WITHIN GROUP (ORDER BY "X")',
        '{aggregate}(0.9) WITHIN GROUP (ORDER BY "X" DESC)',
        '{aggregate}(0.9) WITHIN GROUP (ORDER BY "X", "Y")',
        '{aggregate}(0.9) WITHIN GROUP (ORDER BY "X") OVER ()',
        '{aggregate}(0.9) WITHIN GROUP (ORDER BY "X") FILTER (WHERE "X" > 0)',
        '{aggregate}(0.9) WITHIN GROUP (ORDER BY SomeUnknownFunction("X"))',
    ],
)
def test_reverse_percentiles_refuse_shapes_with_no_equivalent(aggregate, template):
    assert sql_to_sigma_formula(template.format(aggregate=aggregate), dataset_alias="T") is None


def test_reverse_median_refuses_distinct_and_window_modifiers():
    assert sql_to_sigma_formula('MEDIAN(DISTINCT "X")') is None
    assert sql_to_sigma_formula('MEDIAN("X") OVER ()') is None


@pytest.mark.parametrize(
    "formula",
    [
        "RunningSum([Amount])",
        "Rank([Amount])",
        "SomeUnknownFunction([X])",
        # Not a unit of Sigma's DateAdd().
        'DateAdd("fortnight", 1, [D])',
        # Sigma's DateAdd() takes the unit first.
        'DateAdd([D], 1, "day")',
        # Sigma truncates a decimal amount; an engine may round it.
        'DateAdd("day", 1.5, [D])',
        'DateAdd("day", [N], [D])',
        # Sigma does not document whether DateDiff() counts boundaries, as DATEDIFF does.
        'DateDiff("month", [Start], [End])',
        # Arities the mapping does not claim to cover.
        "Left([Name])",
        "If([A])",
        # A literal where a condition belongs: not a valid condition/value list.
        "If([A], 1, 2, 3)",
        'If([A] > 0, 1, "x", 2, 3)',
        # Text() of a geography value (e.g. MakePoint) has no SQL mapping yet.
        "Text(MakePoint(179, 90))",
    ],
)
def test_untranslatable_functions_return_none(formula):
    node = parse_formula(formula)
    assert to_ansi_sql(node) is None


@pytest.mark.parametrize(
    "formula",
    [
        "",
        "[Unterminated",
        "Sum([X]",
        "@#$%",
    ],
)
def test_unparseable_formulas_raise(formula):
    with pytest.raises(FormulaParseError):
        parse_formula(formula)


@pytest.mark.parametrize("unit", ["year", "quarter", "month", "week", "day", "hour", "minute", "second"])
def test_dateadd_round_trips_through_portable_sql(unit):
    formula = f'DateAdd("{unit}", -7, [D])'
    sql = to_ansi_sql(parse_formula(formula))
    assert sql == f'DATEADD({unit.upper()}, -7, "D")'
    assert sql_to_sigma_formula(sql) == formula


@pytest.mark.parametrize("amount", ["7", "-007", "0"])
def test_dateadd_rejects_numeric_strings(amount):
    formula = f'DateAdd("day", "{amount}", [d])'
    assert to_ansi_sql(parse_formula(formula)) is None


@pytest.mark.parametrize("dialect", [PortableSQL, "snowflake", "databricks"])
def test_dateadd_does_not_turn_quoted_amounts_into_numbers(dialect):
    sql = "MAX(DATEADD(day, '-007', d))"
    assert sql_to_sigma_formula(sql, dialect=dialect) is None


@pytest.mark.parametrize("amount", ["-7", "0", "7"])
def test_dateadd_round_trips_through_bigquery(amount):
    formula = f'DateAdd("day", {amount}, [d])'
    sql = to_sql(parse_formula(formula), dialect="bigquery")
    assert sql == f"DATE_ADD(`d`, INTERVAL {amount} DAY)"
    assert sql_to_sigma_formula(sql, dialect="bigquery") == formula


@pytest.mark.parametrize(
    "sql",
    [
        "TIMESTAMPADD(DAY, '7', d)",
        "MAX(TIMESTAMPADD(DAY, '-007', d))",
        "DATE_ADD(TIMESTAMPADD(DAY, '0', d), INTERVAL 1 DAY)",
        "TIMESTAMPADD(DAY, '7', DATE_ADD(d, INTERVAL -1 DAY))",
    ],
)
def test_mysql_timestampadd_rejects_text_even_next_to_an_interval(sql):
    assert sql_to_sigma_formula(sql, dialect="mysql") is None


def test_mysql_timestampadd_preserves_an_integer_next_to_an_interval():
    sql = "TIMESTAMPADD(DAY, 7, DATE_ADD(d, INTERVAL -1 DAY))"
    assert sql_to_sigma_formula(sql, dialect="mysql") == 'DateAdd("day", 7, DateAdd("day", -1, [d]))'


def test_bigquery_timestamp_add_preserves_a_nested_interval():
    sql = "MAX(TIMESTAMP_ADD(d, INTERVAL -7 DAY))"
    assert sql_to_sigma_formula(sql, dialect="bigquery") == 'Max(DateAdd("day", -7, [d]))'


@pytest.mark.parametrize("dialect", ["bigquery", "mysql"])
def test_nested_dateadd_keeps_a_negative_interval(dialect):
    sql = "MAX(DATE_ADD(d, INTERVAL -7 DAY))"
    assert sql_to_sigma_formula(sql, dialect=dialect) == 'Max(DateAdd("day", -7, [d]))'


@pytest.mark.parametrize("amount", ["-1.5", "'--7'", "-'-7'", "'-'", "-n", "(1 - 8)"])
def test_unsupported_bigquery_dateadd_amount_is_not_translated(amount):
    assert sql_to_sigma_formula(f"DATE_ADD(d, INTERVAL {amount} DAY)", dialect="bigquery") is None


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("DATEADD(day, 7, d)", "snowflake"),
        ("DATEADD(day, 7, d)", "databricks"),
        ("DATE_ADD(d, INTERVAL 7 DAY)", "bigquery"),
    ],
)
def test_warehouse_dateadd_becomes_sigma_dateadd(sql, dialect):
    assert sql_to_sigma_formula(sql, dialect=dialect) == 'DateAdd("day", 7, [d])'


@pytest.mark.parametrize(
    "sql",
    [
        "DATEADD(day, n, d)",
        "DATEADD(day, 1.5, d)",
        "DATEADD(fortnight, 1, d)",
        'DATEADD("day", 1, d)',
        "DATEADD(t.day, 1, d)",
        "DATEADD(day, 1)",
    ],
)
def test_dateadd_without_a_sigma_equivalent_is_not_translated(sql):
    assert sql_to_sigma_formula(sql) is None


def test_is_plain_column_ref():
    assert is_plain_column_ref("[Orders/Amount]") == ColumnRef("Orders", "Amount")
    assert is_plain_column_ref("[Amount]") == ColumnRef(None, "Amount")
    assert is_plain_column_ref("Sum([Amount])") is None
    assert is_plain_column_ref("not a formula @@@") is None


@pytest.mark.parametrize(
    ("sql", "dataset_alias", "expected"),
    [
        ('"Amount"', "Orders", "[Amount]"),
        ('"Orders"."Amount"', None, "[Orders/Amount]"),
        ("SUM(ss_ext_sales_price)", "store_sales", "Sum([ss_ext_sales_price])"),
        ("COUNT(DISTINCT customer_id)", "customer", "CountDistinct([customer_id])"),
        ("CASE WHEN status = 'won' THEN 1 ELSE 0 END", "deals", 'If((["status"] = "won"), 1, 0)'.replace('["status"]', "[status]")),
        ('-"X"', None, "-[X]"),
        ('-"T"."X"', "T", "-[X]"),
        ("-1", None, "-1"),
        ('-(NOT "A")', "T", "-(NOT ([A]))"),
        ('-(- "A")', "T", "-(-[A])"),
        ('-("A" || "B")', "T", "-([A] & [B])"),
        ('-("A" + "B")', "T", "-(([A] + [B]))"),
        ("NULL", "T", "Null()"),
        ('CASE WHEN "A" > 0 THEN "B" END', "T", "If(([A] > 0), [B])"),
        ('CASE WHEN "A" > 0 THEN "B" ELSE NULL END', "T", "If(([A] > 0), [B], Null())"),
        ('CASE WHEN "A" > 1 THEN 1 WHEN "A" > 0 THEN 2 END', "T", "If(([A] > 1), 1, ([A] > 0), 2)"),
        ('CASE WHEN "A" > 1 THEN 1 WHEN "A" > 0 THEN 2 ELSE 3 END', "T", "If(([A] > 1), 1, ([A] > 0), 2, 3)"),
        ('NULLIF("A", 0)', "T", "NullIf([A], 0)"),
        ('SUM("A") / NULLIF(SUM("B"), 0)', "T", "(Sum([A]) / NullIf(Sum([B]), 0))"),
        ('CAST("A" AS VARCHAR)', "T", "Text([A])"),
        ('CAST("A" AS TEXT)', "T", "Text([A])"),
        ('CAST("A" AS DOUBLE)', "T", "Number([A])"),
        ('CAST("A" AS FLOAT)', "T", "Number([A])"),
        ('CAST("A" AS REAL)', "T", "Number([A])"),
        ('CAST("A" AS VARCHAR) || "B"', "T", "Text([A]) & [B]"),
        ('CAST("A" AS VARCHAR) || CAST("B" AS VARCHAR)', "T", "Text([A]) & Text([B])"),
        # `x IS TRUE` / `x IS FALSE`: a boolean operand is itself the predicate.
        ('"A" IS TRUE', "T", "[A]"),
        ('"A" IS FALSE', "T", "NOT ([A])"),
        ('CASE WHEN "A" IS TRUE THEN "B" END', "T", "If([A], [B])"),
        ('CASE WHEN "A" IS FALSE THEN "B" ELSE 0 END', "T", "If(NOT ([A]), [B], 0)"),
        ('SUM(CASE WHEN "A" IS TRUE THEN "B" END)', "T", "Sum(If([A], [B]))"),
        # A bare IF(...) parses to exp.If rather than exp.Case.
        ('IF("A" > 0, "B", "C")', "T", "If(([A] > 0), [B], [C])"),
        ('IF("A" > 0, "B", NULL)', "T", "If(([A] > 0), [B], Null())"),
        ('SUM(IF("A" > 0, "B", 0))', "T", "Sum(If(([A] > 0), [B], 0))"),
        # SAFE_DIVIDE returns NULL on a zero denominator, as Sigma division does.
        ('SAFE_DIVIDE("A", "B")', "T", "([A] / [B])"),
        ('SAFE_DIVIDE(SUM("A"), SUM("B"))', "T", "(Sum([A]) / Sum([B]))"),
    ],
)
def test_reverse_translation_basic(sql, dataset_alias, expected):
    result = sql_to_sigma_formula(sql, dataset_alias=dataset_alias)
    assert result == expected
    assert parse_formula(result) is not None


@pytest.mark.parametrize(
    "formula",
    [
        "Null()",
        "If([A] > 0, [B])",
        "If([A] > 0, [B], Null())",
        "If([A] = 0, Null(), [A])",
        "If([A] > 1, 1, [A] > 0, 2)",
        "If([A] > 1, 1, [A] > 0, Null(), 3)",
        "NullIf([A], 0)",
        "CountIf([A] > 0)",
    ],
)
def test_null_returning_formulas_round_trip(formula):
    # Every SQL form the forward direction emits must translate back to Sigma.
    sql = to_ansi_sql(parse_formula(formula), dataset_alias="T")
    back = sql_to_sigma_formula(sql, dataset_alias="T")
    assert back is not None
    assert to_ansi_sql(parse_formula(back), dataset_alias="T") == sql


def test_reverse_translation_gives_up_on_simple_case():
    # CASE <expr> WHEN <value> compares against an operand; Sigma's If() has no such form.
    assert sql_to_sigma_formula('CASE "A" WHEN 1 THEN 2 END', dataset_alias="T") is None


def test_text_round_trips():
    sql = to_ansi_sql(parse_formula("Text([A]) & [B]"), dataset_alias="T")
    back = sql_to_sigma_formula(sql, dataset_alias="T")
    assert back == "Text([A]) & [B]"


def test_reverse_translation_gives_up_on_non_text_casts():
    # Date and boolean casts are not mapped.
    assert sql_to_sigma_formula('TRY_CAST("A" AS DOUBLE)', dialect="snowflake") is None
    assert sql_to_sigma_formula('CAST("A" AS DATE)') is None
    assert sql_to_sigma_formula('CAST("A" AS BOOLEAN)') is None
    # Integer and DECIMAL/NUMBER casts round to a scale, which Number() does not.
    assert sql_to_sigma_formula('CAST("A" AS INT)') is None
    assert sql_to_sigma_formula('CAST("A" AS DECIMAL)') is None
    assert sql_to_sigma_formula('CAST("A" AS NUMBER(10, 2))') is None
    assert sql_to_sigma_formula('CAST("A" AS FLOAT(10))') is None
    # A sized text type truncates, which Text() does not.
    assert sql_to_sigma_formula('CAST("A" AS CHAR(1))') is None
    assert sql_to_sigma_formula('CAST("A" AS VARCHAR(10))') is None


@pytest.mark.parametrize(
    ("formula", "sql"),
    [
        ('In([A], "a", "b")', "\"A\" IN ('a', 'b')"),
        ("In([A], 1, 2, 3)", '"A" IN (1, 2, 3)'),
        ('In([A], "a")', "\"A\" IN ('a')"),
        ("Not In([A], 1, 2)", 'NOT "A" IN (1, 2)'),
        ("In([A], -1, 0)", '"A" IN (-1, 0)'),
        ("In([A], True, False)", '"A" IN (TRUE, FALSE)'),
        ("In([A] Or [B], False)", '("A" OR "B") IN (FALSE)'),
        ("In([A] = [B], True)", '("A" = "B") IN (TRUE)'),
        ("In([A] + 1, 2)", '"A" + 1 IN (2)'),
    ],
)
def test_in_translates_both_ways(formula, sql):
    assert to_ansi_sql(parse_formula(formula), dataset_alias="T") == sql
    back = sql_to_sigma_formula(sql, dataset_alias="T")
    assert back is not None
    assert to_ansi_sql(parse_formula(back), dataset_alias="T") == sql


def test_reverse_translation_of_not_in():
    assert sql_to_sigma_formula('"A" NOT IN (1, 2)', dataset_alias="T") == "NOT (In([A], 1, 2))"


def test_in_gives_up_outside_a_literal_list():
    # A NULL candidate makes SQL IN return NULL instead of FALSE on a miss, and a
    # column candidate can be NULL at run time; Sigma's In() is documented as
    # returning True or False, so only non-null literal lists are mapped.
    assert to_ansi_sql(parse_formula("In([A], [B])")) is None
    assert to_ansi_sql(parse_formula("In([A], 1, Null())")) is None
    assert to_ansi_sql(parse_formula("In([A])")) is None
    assert to_ansi_sql(parse_formula('In([A], -"x")')) is None
    assert sql_to_sigma_formula('"A" IN ("B", "C")') is None
    assert sql_to_sigma_formula('"A" IN (1, NULL)') is None
    assert sql_to_sigma_formula('"A" IN (SELECT 1)') is None


def test_number_round_trips():
    sql = to_ansi_sql(parse_formula("Number([A]) * 2"), dataset_alias="T")
    assert sql_to_sigma_formula(sql, dataset_alias="T") == "(Number([A]) * 2)"


def test_reverse_translation_gives_up_on_count_star():
    assert sql_to_sigma_formula("COUNT(*)") is None


def test_reverse_translation_gives_up_on_unparseable():
    assert sql_to_sigma_formula("not valid sql {{{") is None


def test_sumif_with_no_matching_row_is_null():
    sql = to_ansi_sql(parse_formula('SumIf([Amount], [Status] = "won")'), dataset_alias="T")
    connection = sqlite3.connect(":memory:")
    connection.execute('CREATE TABLE t ("Status" TEXT, "Amount" INTEGER)')
    connection.executemany("INSERT INTO t VALUES (?, ?)", [("lost", 5), ("lost", 7)])
    assert connection.execute(f"SELECT {sql} FROM t").fetchone() == (None,)

    connection.execute("INSERT INTO t VALUES ('won', 3)")
    assert connection.execute(f"SELECT {sql} FROM t").fetchone() == (3,)
