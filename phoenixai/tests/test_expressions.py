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

"""The translation of OSSIE_SQL_2026 to StarRocks SQL: one row per allow-listed construct.

A construct that is not in the table has no StarRocks translation on the allow-list and is
refused; the refusals are pinned in the second table.
"""

import re

import pytest
import sqlglot

from ossie_phoenixai.expressions import (
    ALLOWED_ARGS,
    ALLOWED_NODES,
    REWRITTEN_ARGS,
    Raw,
    Untranslatable,
    _OssieParse,
    is_aggregate,
    oid,
    read_portable,
    read_starrocks,
)

# Each row is (Ossie, StarRocks[, rule]): a row without a rule pins an allow-listed construct
# (expr.allow-list); a rule names the rewrite of RULES.md the row checks.
TRANSLATIONS = [
    # References, literals, operators.
    ("amount", "`amount`"),
    ('"Order Total"', "`Order Total`"),
    ("orders.amount", "`orders`.`amount`"),
    ("s.orders.amount", "`s`.`orders`.`amount`"),
    ("c.s.orders.amount", "`c`.`s`.`orders`.`amount`"),
    ("'it''s'", "'it''s'"),
    ("1.5", "1.5"),
    ("TRUE", "TRUE"),
    ("NULL", "NULL"),
    ("-x", "-`x`"),
    ("(a + b) * c", "(`a` + `b`) * `c`"),
    ("a - b", "`a` - `b`"),
    # Ossie `/` is true division; so is StarRocks `/`: integer operands are divided as DOUBLE
    # (StarRocks ExpressionAnalyzer, case DIVIDE).
    ("a / b", "`a` / `b`"),
    ("a % b", "`a` % `b`"),
    ("MOD(a, b)", "`a` % `b`"),
    ("a = b", "`a` = `b`"),
    ("a <> b", "`a` <> `b`"),
    ("a != b", "`a` <> `b`"),
    ("a < b", "`a` < `b`"),
    ("a <= b", "`a` <= `b`"),
    ("a > b", "`a` > `b`"),
    ("a >= b", "`a` >= `b`"),
    ("a AND NOT b OR c", "`a` AND NOT `b` OR `c`"),
    ("x BETWEEN 1 AND 2", "`x` BETWEEN 1 AND 2"),
    ("x IN (1, 2)", "`x` IN (1, 2)"),
    ("x NOT IN (1, 2)", "NOT `x` IN (1, 2)"),
    ("x LIKE 'a%'", "`x` LIKE 'a%'"),
    ("x NOT LIKE 'a%'", "`x` NOT LIKE 'a%'"),
    # StarRocks has no ILIKE operator.
    ("x ILIKE 'a%'", "LOWER(`x`) LIKE LOWER('a%')", "expr.rewrite-ilike"),
    ("x NOT ILIKE 'a%'", "LOWER(`x`) NOT LIKE LOWER('a%')", "expr.rewrite-ilike"),
    ("x IS NULL", "`x` IS NULL"),
    ("x IS NOT NULL", "NOT `x` IS NULL"),
    ("a IS NOT DISTINCT FROM b", "`a` <=> `b`", "expr.rewrite-null-safe"),
    ("a IS DISTINCT FROM b", "NOT `a` <=> `b`", "expr.rewrite-null-safe"),
    # Conditionals.
    ("CASE WHEN a > 1 THEN 'x' ELSE 'y' END", "CASE WHEN `a` > 1 THEN 'x' ELSE 'y' END"),
    ("CASE a WHEN 1 THEN 'x' END", "CASE `a` WHEN 1 THEN 'x' END"),
    ("IF(a > 1, 1, 0)", "IF(`a` > 1, 1, 0)"),
    ("IFF(a > 1, 1, 0)", "IF(`a` > 1, 1, 0)", "expr.rewrite-conditionals"),
    ("NULLIF(a, 0)", "NULLIF(`a`, 0)"),
    ("COALESCE(a, b, 0)", "COALESCE(`a`, `b`, 0)"),
    ("IFNULL(a, 0)", "COALESCE(`a`, 0)", "expr.rewrite-conditionals"),
    ("NVL(a, 0)", "COALESCE(`a`, 0)", "expr.rewrite-conditionals"),
    (
        "NVL2(a, b, c)",
        "CASE WHEN NOT `a` IS NULL THEN `b` ELSE `c` END",
        "expr.rewrite-conditionals",
    ),
    ("ZEROIFNULL(a)", "COALESCE(`a`, 0)", "expr.rewrite-conditionals"),
    ("NULLIFZERO(a)", "NULLIF(`a`, 0)", "expr.rewrite-conditionals"),
    # Casts and typed literals.
    ("CAST(a AS VARCHAR)", "CAST(`a` AS VARCHAR)"),
    ("CAST(a AS STRING)", "CAST(`a` AS VARCHAR)", "expr.rewrite-cast-types"),
    ("CAST(a AS INTEGER)", "CAST(`a` AS INT)", "expr.rewrite-cast-types"),
    ("CAST(a AS INT)", "CAST(`a` AS INT)"),
    ("CAST(a AS BIGINT)", "CAST(`a` AS BIGINT)"),
    ("CAST(a AS DECIMAL(10, 2))", "CAST(`a` AS DECIMAL(10, 2))"),
    ("CAST(a AS NUMERIC(10, 2))", "CAST(`a` AS DECIMAL(10, 2))", "expr.rewrite-cast-types"),
    ("CAST(a AS DOUBLE)", "CAST(`a` AS DOUBLE)"),
    ("CAST(a AS FLOAT)", "CAST(`a` AS DOUBLE)", "expr.rewrite-cast-types"),
    ("CAST(a AS BOOLEAN)", "CAST(`a` AS BOOLEAN)"),
    ("CAST(a AS DATE)", "CAST(`a` AS DATE)"),
    ("CAST(a AS TIMESTAMP)", "CAST(`a` AS DATETIME)", "expr.rewrite-cast-types"),
    ("CAST(a AS TIMESTAMP_NTZ)", "CAST(`a` AS DATETIME)", "expr.rewrite-cast-types"),
    ("DATE '2024-01-15'", "CAST('2024-01-15' AS DATE)", "expr.rewrite-cast-types"),
    (
        "TIMESTAMP '2024-01-15 10:30:00'",
        "CAST('2024-01-15 10:30:00' AS DATETIME)",
        "expr.rewrite-cast-types",
    ),
    (
        "TIMESTAMP_NTZ '2024-01-15 10:30:00'",
        "CAST('2024-01-15 10:30:00' AS DATETIME)",
        "expr.rewrite-cast-types",
    ),
    # Strings. StarRocks LENGTH counts bytes and CHAR_LENGTH characters; StarRocks reads ||
    # as OR by default, so it is written as CONCAT, which is NULL when an argument is.
    ("LENGTH(s)", "CHAR_LENGTH(`s`)", "expr.rewrite-char-length"),
    ("a || b", "CONCAT(`a`, `b`)", "expr.rewrite-concat"),
    ("LOWER(s)", "LOWER(`s`)"),
    ("UPPER(s)", "UPPER(`s`)"),
    ("LEFT(s, 2)", "LEFT(`s`, 2)"),
    ("RIGHT(s, 2)", "RIGHT(`s`, 2)"),
    ("SUBSTRING(s, 2, 3)", "SUBSTRING(`s`, 2, 3)"),
    ("REPLACE(s, 'a', 'b')", "REPLACE(`s`, 'a', 'b')"),
    ("STARTSWITH(s, 'a')", "STARTS_WITH(`s`, 'a')"),
    ("ENDSWITH(s, 'a')", "ENDS_WITH(`s`, 'a')"),
    # Numbers. StarRocks ROUND breaks ties half away from zero, as Ossie's does: for DOUBLE
    # with std::round (StarRocks be/src/exprs/math_functions.cpp, MathFunctions::double_round),
    # for DECIMAL with ROUND_HALF_UP, whose carry has the value's sign
    # (MathFunctions::round_up_to_decimal128; be/src/types/decimalv3.h, scale_down_round).
    ("ROUND(x, 2)", "ROUND(`x`, 2)"),
    ("ROUND(x)", "ROUND(`x`)"),
    # TRUNC(x, d) truncates toward zero; so does StarRocks TRUNCATE: FLOOR for a value >= 0 and
    # CEIL below (MathFunctions::double_round; for DECIMAL, ROUND_TRUNCATE).
    ("TRUNC(x, 2)", "TRUNCATE(`x`, 2)", "expr.rewrite-truncate"),
    ("TRUNC(x)", "TRUNCATE(`x`, 0)", "expr.rewrite-truncate"),
    ("TRUNC(x, -1)", "TRUNCATE(`x`, -1)", "expr.rewrite-truncate"),
    ("ABS(x)", "ABS(`x`)"),
    ("FLOOR(x)", "FLOOR(`x`)"),
    ("CEIL(x)", "CEIL(`x`)"),
    ("CEILING(x)", "CEIL(`x`)"),
    ("SIGN(x)", "SIGN(`x`)"),
    ("POWER(x, 2)", "POWER(`x`, 2)"),
    ("SQRT(x)", "SQRT(`x`)"),
    ("EXP(x)", "EXP(`x`)"),
    ("LN(x)", "LN(`x`)"),
    # StarRocks LOG(base, x) is log(x) / log(base) (be/src/exprs/math_functions.cpp, logImpl);
    # its one-argument LOG is LN, so LOG10 is written with its base.
    ("LOG(2, x)", "LOG(2, `x`)"),
    ("LOG10(x)", "LOG(10, `x`)", "expr.rewrite-log"),
    # Dates and times.
    ("YEAR(d)", "YEAR(`d`)"),
    ("QUARTER(d)", "QUARTER(`d`)"),
    ("MONTH(d)", "MONTH(`d`)"),
    ("DAY(d)", "DAY(`d`)"),
    ("DAYOFYEAR(d)", "DAYOFYEAR(`d`)"),
    ("HOUR(t)", "HOUR(`t`)"),
    ("MINUTE(t)", "MINUTE(`t`)"),
    ("SECOND(t)", "SECOND(`t`)"),
    ("EXTRACT(YEAR FROM d)", "YEAR(`d`)", "expr.rewrite-extract"),
    ("EXTRACT(QUARTER FROM d)", "QUARTER(`d`)", "expr.rewrite-extract"),
    ("EXTRACT(MONTH FROM d)", "MONTH(`d`)", "expr.rewrite-extract"),
    ("EXTRACT(DAY FROM d)", "DAY(`d`)", "expr.rewrite-extract"),
    ("EXTRACT(DAYOFYEAR FROM d)", "DAYOFYEAR(`d`)", "expr.rewrite-extract"),
    ("EXTRACT(HOUR FROM t)", "HOUR(`t`)", "expr.rewrite-extract"),
    ("EXTRACT(MINUTE FROM t)", "MINUTE(`t`)", "expr.rewrite-extract"),
    # Ossie lists EXTRACT as another syntax of the extraction functions, whose SECOND is the
    # whole second (0-59), with MILLISECOND a part of its own; StarRocks SECOND is the whole
    # second too (an engine that follows the SQL standard would add the fraction).
    ("EXTRACT(SECOND FROM t)", "SECOND(`t`)", "expr.rewrite-extract"),
    ("DATE_TRUNC('year', d)", "DATE_TRUNC('year', `d`)"),
    ("DATE_TRUNC('quarter', d)", "DATE_TRUNC('quarter', `d`)"),
    ("DATE_TRUNC('month', d)", "DATE_TRUNC('month', `d`)"),
    ("DATE_TRUNC('day', d)", "DATE_TRUNC('day', `d`)"),
    ("DATE_TRUNC('hour', t)", "DATE_TRUNC('hour', `t`)"),
    ("DATE_TRUNC('minute', t)", "DATE_TRUNC('minute', `t`)"),
    ("DATE_TRUNC('second', t)", "DATE_TRUNC('second', `t`)"),
    # The default dialect reads TIMESTAMP_TRUNC(t, part) as the same truncation.
    ("TIMESTAMP_TRUNC(t, DAY)", "DATE_TRUNC('day', `t`)"),
    # StarRocks DATEDIFF(end, start) is the difference of the dates' day numbers
    # (be/src/exprs/time_functions.cpp, date_diffImpl).
    ("DATEDIFF(day, a, b)", "DATEDIFF(`b`, `a`)", "expr.rewrite-datediff"),
    ("CURRENT_DATE", "CURRENT_DATE()"),
    ("CURRENT_TIMESTAMP", "CURRENT_TIMESTAMP()"),
    # Aggregates. StarRocks STDDEV and VARIANCE are the population forms (as in MySQL), so
    # Ossie's sample forms are written by their sample names.
    ("SUM(x)", "SUM(`x`)"),
    ("SUM(DISTINCT x)", "SUM(DISTINCT `x`)"),
    ("COUNT(x)", "COUNT(`x`)"),
    ("COUNT(*)", "COUNT(*)"),
    ("COUNT(DISTINCT x)", "COUNT(DISTINCT `x`)"),
    ("AVG(x)", "AVG(`x`)"),
    ("MIN(x)", "MIN(`x`)"),
    ("MAX(x)", "MAX(`x`)"),
    ("STDDEV(x)", "STDDEV_SAMP(`x`)", "expr.rewrite-sample-statistics"),
    ("STDDEV_SAMP(x)", "STDDEV_SAMP(`x`)"),
    ("STDDEV_POP(x)", "STDDEV_POP(`x`)"),
    ("VARIANCE(x)", "VAR_SAMP(`x`)", "expr.rewrite-sample-statistics"),
    ("VAR_SAMP(x)", "VAR_SAMP(`x`)"),
    ("VAR_POP(x)", "VAR_POP(`x`)"),
    ("APPROX_COUNT_DISTINCT(x)", "APPROX_COUNT_DISTINCT(`x`)"),
    # FILTER (WHERE ...) is in the StarRocks grammar for these aggregates.
    ("SUM(x) FILTER (WHERE s = 'a')", "SUM(`x`) FILTER(WHERE `s` = 'a')"),
    ("COUNT(*) FILTER (WHERE s = 'a')", "COUNT(*) FILTER(WHERE `s` = 'a')"),
    ("AVG(x) FILTER (WHERE s = 'a')", "AVG(`x`) FILTER(WHERE `s` = 'a')"),
    ("MIN(x) FILTER (WHERE s = 'a')", "MIN(`x`) FILTER(WHERE `s` = 'a')"),
    ("MAX(x) FILTER (WHERE s = 'a')", "MAX(`x`) FILTER(WHERE `s` = 'a')"),
    # Windows. An ORDER BY item always says where NULLs go: Ossie sorts NULL as the largest
    # value (NULLS LAST for ASC, NULLS FIRST for DESC); StarRocks sorts it first for ASC.
    (
        "ROW_NUMBER() OVER (ORDER BY d)",
        "ROW_NUMBER() OVER (ORDER BY `d` NULLS LAST)",
        "expr.null-order",
    ),
    (
        "RANK() OVER (ORDER BY d DESC)",
        "RANK() OVER (ORDER BY `d` DESC NULLS FIRST)",
        "expr.null-order",
    ),
    (
        "RANK() OVER (ORDER BY d NULLS FIRST)",
        "RANK() OVER (ORDER BY `d` NULLS FIRST)",
        "expr.null-order",
    ),
    (
        "RANK() OVER (ORDER BY d DESC NULLS LAST)",
        "RANK() OVER (ORDER BY `d` DESC NULLS LAST)",
        "expr.null-order",
    ),
    (
        "DENSE_RANK() OVER (PARTITION BY r ORDER BY d)",
        "DENSE_RANK() OVER (PARTITION BY `r` ORDER BY `d` NULLS LAST)",
        "expr.null-order",
    ),
    ("NTILE(4) OVER (ORDER BY d)", "NTILE(4) OVER (ORDER BY `d` NULLS LAST)", "expr.null-order"),
    (
        "PERCENT_RANK() OVER (ORDER BY d)",
        "PERCENT_RANK() OVER (ORDER BY `d` NULLS LAST)",
        "expr.null-order",
    ),
    (
        "CUME_DIST() OVER (ORDER BY d)",
        "CUME_DIST() OVER (ORDER BY `d` NULLS LAST)",
        "expr.null-order",
    ),
    (
        "LAG(x, 1, 0) OVER (ORDER BY d)",
        "LAG(`x`, 1, 0) OVER (ORDER BY `d` NULLS LAST)",
        "expr.null-order",
    ),
    ("LEAD(x) OVER (ORDER BY d)", "LEAD(`x`) OVER (ORDER BY `d` NULLS LAST)", "expr.null-order"),
    (
        "LEAD(x, 1, 0) OVER (ORDER BY d)",
        "LEAD(`x`, 1, 0) OVER (ORDER BY `d` NULLS LAST)",
        "expr.null-order",
    ),
    (
        "FIRST_VALUE(x) OVER (ORDER BY d)",
        "FIRST_VALUE(`x`) OVER (ORDER BY `d` NULLS LAST)",
        "expr.null-order",
    ),
    (
        "LAST_VALUE(x) OVER (ORDER BY d)",
        "LAST_VALUE(`x`) OVER (ORDER BY `d` NULLS LAST)",
        "expr.null-order",
    ),
    ("SUM(x) OVER ()", "SUM(`x`) OVER ()"),
    (
        "SUM(SUM(x)) OVER (ORDER BY d ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
        "SUM(SUM(`x`)) OVER (ORDER BY `d` NULLS LAST ROWS BETWEEN UNBOUNDED PRECEDING AND "
        "CURRENT ROW)",
    ),
    (
        "AVG(x) OVER (ORDER BY d ROWS BETWEEN 6 PRECEDING AND CURRENT ROW)",
        "AVG(`x`) OVER (ORDER BY `d` NULLS LAST ROWS BETWEEN 6 PRECEDING AND CURRENT ROW)",
    ),
    (
        "AVG(x) OVER (ORDER BY d ROWS BETWEEN 1 FOLLOWING AND 3 FOLLOWING)",
        "AVG(`x`) OVER (ORDER BY `d` NULLS LAST ROWS BETWEEN 1 FOLLOWING AND 3 FOLLOWING)",
    ),
    (
        "AVG(x) OVER (ORDER BY d ROWS BETWEEN 3 PRECEDING AND 1 PRECEDING)",
        "AVG(`x`) OVER (ORDER BY `d` NULLS LAST ROWS BETWEEN 3 PRECEDING AND 1 PRECEDING)",
    ),
    (
        "SUM(x) OVER (ORDER BY d RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
        "SUM(`x`) OVER (ORDER BY `d` NULLS LAST RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
    ),
    # AGG is kept for the converter, which replaces it with the metric it names.
    ("AGG(orders.revenue)", "AGG(`orders`.`revenue`)"),
]


def _cases(rows, rule):
    """The rows as test cases, each marked with its third element or else with `rule`."""
    return [
        pytest.param(*row[:2], marks=pytest.mark.rule(row[2] if len(row) > 2 else rule))
        for row in rows
    ]


@pytest.mark.parametrize(("ossie", "starrocks"), _cases(TRANSLATIONS, "expr.allow-list"))
def test_translation(ossie, starrocks):
    assert read_portable(ossie).render() == starrocks


# Each row is (Ossie, reason[, rule]); a row without a rule is expr.refuse-unlisted.
REFUSALS = [
    ("DATEADD(day, 7, d)", "DATEADD"),
    ("DATEDIFF(month, a, b)", "DATEDIFF", "expr.refuse-date-part"),
    ("DATE_TRUNC('week', d)", "week", "expr.refuse-date-part"),
    # An argument the allow-list does not declare for a node is refused with the node, so that
    # no translation drops it: a time zone, a GROUPS frame, a precision, a second argument.
    ("DATE_TRUNC('day', ts, 'America/New_York')", "DATE_TRUNC with zone"),
    (
        "SUM(x) OVER (ORDER BY d GROUPS BETWEEN 1 PRECEDING AND CURRENT ROW)",
        "WindowSpec with kind GROUPS",
    ),
    ("CURRENT_TIMESTAMP(3)", "CURRENT_TIMESTAMP with this"),
    ("COUNT(a, b)", "COUNT with expressions"),
    ("EXTRACT(WEEK FROM d)", "WEEK", "expr.refuse-date-part"),
    ("TRY_CAST(a AS INT)", "TRY_CAST", "expr.refuse-cast"),
    ("CAST(a AS DECIMAL)", "DECIMAL without a precision", "expr.refuse-cast"),
    ("CAST(a AS TIME)", "CAST to TIME", "expr.refuse-cast"),
    ("CAST(a AS VARCHAR(10))", "CAST to VARCHAR(10)", "expr.refuse-cast"),
    ("MEDIAN(x)", "MEDIAN"),
    ("PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x)", "PERCENTILE", "expr.refuse-misc"),
    ("APPROX_PERCENTILE(x, 0.5)", "APPROX_PERCENTILE"),
    ("STDDEV(x) FILTER (WHERE s = 'a')", "FILTER", "expr.refuse-aggregate-forms"),
    ("CONCAT(a, b)", "CONCAT"),
    ("TRIM(s)", "TRIM"),
    ("POSITION('a' IN s)", "STR_POSITION"),
    ("SPLIT_PART(s, ',', 1)", "SPLIT_PART"),
    ("CONTAINS(s, 'a')", "CONTAINS"),
    ("REGEXP_LIKE(s, 'a')", "REGEXP_LIKE"),
    # A backslash is an ordinary character of an Ossie pattern and an escape character of a
    # StarRocks one; a pattern that is not a string literal may hold one at run time.
    (r"x LIKE 'a\_b'", "LIKE pattern with a backslash", "expr.refuse-like-pattern"),
    (r"x ILIKE 'a\_b'", "ILIKE pattern with a backslash", "expr.refuse-like-pattern"),
    ("x LIKE y", "LIKE with a pattern that is not a string literal", "expr.refuse-like-pattern"),
    (
        "x ILIKE y || '%'",
        "ILIKE with a pattern that is not a string literal",
        "expr.refuse-like-pattern",
    ),
    ("GREATEST(a, b)", "GREATEST"),
    ("TO_DATE(s)", "TO_DATE"),
    ("TO_CHAR(d, 'YYYY')", "TO_CHAR"),
    ("NTH_VALUE(x, 2) OVER (ORDER BY d)", "NTH_VALUE"),
    ("COUNT(DISTINCT a, b)", "COUNT(DISTINCT) of several arguments", "expr.refuse-aggregate-forms"),
    ("STDDEV(DISTINCT x)", "STDDEV_SAMP(DISTINCT ...)", "expr.refuse-aggregate-forms"),
    ("LOG(x)", "LOG with one argument", "expr.refuse-misc"),
    # TRUNC(d, 'month') truncates a date in some languages; StarRocks TRUNCATE is numeric.
    (
        "TRUNC(d, 'month')",
        "TRUNC whose second argument is not a numeric literal",
        "expr.rewrite-truncate",
    ),
    (
        "TRUNC(x, n)",
        "TRUNC whose second argument is not a numeric literal",
        "expr.rewrite-truncate",
    ),
    ("ROW_NUMBER()", "ROW_NUMBER without OVER", "expr.refuse-misc"),
    # StarRocks bounds a RANGE frame only by UNBOUNDED or CURRENT ROW.
    (
        "SUM(x) OVER (ORDER BY d RANGE BETWEEN 3 PRECEDING AND CURRENT ROW)",
        "RANGE frame with an offset",
        "expr.refuse-range-offset",
    ),
    (
        "SUM(x) OVER (ORDER BY d RANGE BETWEEN CURRENT ROW AND 2 FOLLOWING)",
        "RANGE frame with an offset",
        "expr.refuse-range-offset",
    ),
    # No translation on the allow-list yet.
    (
        "COUNT(DISTINCT x) OVER (PARTITION BY r)",
        "DISTINCT in a window aggregate",
        "expr.refuse-window-distinct",
    ),
    ("SUM(DISTINCT x) OVER ()", "DISTINCT in a window aggregate", "expr.refuse-window-distinct"),
    ("SIN(x)", "SIN"),
    ("my_udf(x)", "MY_UDF"),
    ("x +", "cannot parse", "expr.refuse-misc"),
]


@pytest.mark.parametrize(("ossie", "reason"), _cases(REFUSALS, "expr.refuse-unlisted"))
def test_refusal(ossie, reason):
    with pytest.raises(Untranslatable, match=re.escape(reason)):
        read_portable(ossie)


@pytest.mark.rule("expr.allow-list")
def test_every_allowed_construct_has_a_translation_row():
    seen = {type(node) for ossie, *_ in TRANSLATIONS for node in read_portable(ossie).nodes()}
    # Raw holds text the converter puts in place of a node; no input is read as one.
    assert [c.__name__ for c in ALLOWED_NODES if c not in seen and c is not Raw] == []


def _arguments(trees):
    """(node type, argument, value) for every argument a node of `trees` carries; the value is
    upper-cased text for a str argument, None for any other."""
    found = set()
    for tree in trees:
        for node in tree.walk():
            for name, value in node.args.items():
                if value is None or value is False or value == [] or value == "":
                    continue
                text = value.upper() if isinstance(value, str) else None
                found.add((type(node), name, text))
    return found


@pytest.mark.rule("expr.allow-list")
def test_every_allowed_argument_has_a_translation_row():
    # Every argument the allow-list declares for a node, and every value it allows where it
    # lists them, appears in a row: of a translated tree, or for the nodes a rewrite replaces,
    # of the tree as parsed.
    translated = _arguments(read_portable(ossie).tree for ossie, *_ in TRANSLATIONS)
    parsed = _arguments(sqlglot.parse_one(ossie, read=_OssieParse) for ossie, *_ in TRANSLATIONS)
    missing = []
    for table, found in ((ALLOWED_ARGS, translated), (REWRITTEN_ARGS, parsed)):
        for kind, arguments in table.items():
            if kind is Raw:
                continue
            for name, values in arguments.items():
                for value in sorted(values) if values else [None]:
                    hit = any(
                        k is kind and n == name and (value is None or v == value)
                        for k, n, v in found
                    )
                    if not hit:
                        missing.append((kind.__name__, name, value))
    assert missing == [], missing


@pytest.mark.rule("expr.starrocks-verbatim")
def test_a_starrocks_text_is_kept_as_written_around_its_replaced_nodes():
    expression = read_starrocks("sum(o.a  *  b) / count(*) + max(c) filter (where d > 1)")
    columns = [n for n in expression.nodes() if n.key == "column"]
    assert (
        expression.render(replacements={oid(c): "X" for c in columns})
        == "sum(X  *  X) / count(*) + max(X) filter (where X > 1)"
    )
    leaves = [n for n in expression.nodes() if is_aggregate(n)]
    filtered = leaves[-1].parent
    replacements = {oid(leaves[0]): "H1", oid(leaves[1]): "H2", oid(filtered): "H3"}
    assert expression.render(replacements=replacements) == "H1 / H2 + H3"
    assert expression.written(filtered) == "max(c) filter (where d > 1)"


@pytest.mark.rule("expr.starrocks-verbatim")
def test_a_starrocks_text_keeps_its_own_functions():
    # STDDEV in StarRocks is the population form; a STARROCKS text is not re-spelled.
    expression = read_starrocks("stddev(x)")
    assert expression.render() == "stddev(x)"


@pytest.mark.parametrize(
    "text",
    ["max_by(a, b) / count(c)", "string_agg(d, ',') || 'x'", "1 + group_concat(d SEPARATOR ',')"],
)
@pytest.mark.rule("expr.starrocks-verbatim")
def test_a_starrocks_text_with_an_aggregate_it_cannot_locate_is_not_read(text):
    # sqlglot builds MAX_BY, STRING_AGG and GROUP_CONCAT without a position in the text.
    with pytest.raises(Untranslatable, match="cannot locate"):
        read_starrocks(text)
