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

import re
from decimal import Decimal, InvalidOperation
from typing import Optional, Set, Tuple

import sqlglot
import sqlglot.expressions as exp
from sqlglot.tokens import TokenType

from metricflow_semantic_interfaces.type_enums import AggregationType

# expr for "count all rows": MetricFlow wraps a count's expr in CASE WHEN, where a bare * is invalid
ROW_COUNT_EXPR = "1"


def postgres_comparison_sql(sql: str) -> str:
    """Portable GREATEST and LEAST propagate NULL, unlike PostgreSQL."""
    if "greatest" not in sql.lower() and "least" not in sql.lower():
        return sql
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.SqlglotError:
        return sql
    # Only replace the calls we lower. Rendering the whole tree can change
    # quoted function names, date parts or comments elsewhere in the SQL.
    ends = {}
    stack = []
    tokens = sqlglot.tokenize(sql, read="postgres")
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.L_PAREN:
            stack.append(tokens[i - 1].start if i else None)
        elif token.token_type == TokenType.R_PAREN and stack:
            ends[stack.pop()] = token.end + 1
    replacements = {}
    # Visit inner calls first so their NULLs reach the outer comparison.
    for call in reversed(list(tree.find_all(exp.Greatest, exp.Least))):
        start, end = call.meta.get("start"), call.meta.get("end")
        if start is None or start not in ends or end is None or sql[start:end + 1].upper() != call.key.upper():
            continue
        # A guard would evaluate volatile or unknown functions twice.
        if call.find(exp.Rand, exp.Anonymous, exp.Uuid) is not None:
            continue
        # Nested comparisons propagate the same NULLs. Check their inputs
        # once at the outer call instead of duplicating each inner CASE.
        if isinstance(call.parent, (exp.Greatest, exp.Least)):
            continue
        pending = [call]
        checks = []
        while pending:
            arg = pending.pop()
            if isinstance(arg, (exp.Greatest, exp.Least)):
                pending.extend(reversed([arg.this, *arg.expressions]))
            else:
                # IS NULL binds more tightly than NOT in PostgreSQL.
                if not isinstance(arg, (exp.Column, exp.Literal, exp.Boolean, exp.Null, exp.Paren)):
                    arg = exp.paren(arg)
                checks.append(arg.is_(exp.null()))
        guard = exp.or_(*checks)
        guarded = exp.case().when(guard, exp.null()).else_(call)
        replacements[start] = (ends[start], guarded)
        if call is not tree:
            call.replace(guarded)
    parts = []
    cursor = 0
    for start, (end, guarded) in sorted(replacements.items()):
        if start < cursor:
            continue  # An outer guard already includes this call.
        parts.extend((sql[cursor:start], guarded.sql(dialect="postgres")))
        cursor = end
    return "".join([*parts, sql[cursor:]])


def column_span(column: exp.Column) -> tuple[int, int] | None:
    """Return the source interval of a complete column reference when the parser supplies it."""
    parts = column.parts
    start = parts[0].meta.get("start")
    end = parts[-1].meta.get("end")
    if isinstance(start, int) and isinstance(end, int) and 0 <= start <= end:
        return start, end + 1
    return None


def replace_columns_in_sql(sql: str, replacements: dict[tuple[int, int], str]) -> str:
    """Rewrite only column tokens, keeping the original spelling of SQL functions and literals."""
    segments: list[str] = []
    cursor = 0
    for (start, end), name in sorted(replacements.items()):
        if start < cursor or end > len(sql):
            raise ValueError("Overlapping or out-of-range SQL column references")
        segments.extend((sql[cursor:start], name))
        cursor = end
    segments.append(sql[cursor:])
    return "".join(segments)


_POSTGRES_DATE_PARTS = {"DAYOFWEEK": "ISODOW", "DAYOFYEAR": "DOY"}


_POSTGRES_INTERVALS = {
    "YEAR": "1 YEAR", "QUARTER": "3 MONTH", "MONTH": "1 MONTH", "WEEK": "7 DAY",
    "DAY": "1 DAY", "HOUR": "1 HOUR", "MINUTE": "1 MINUTE", "SECOND": "1 SECOND",
}


def postgres_date_key(sql: str) -> str:
    """Fold simple unquoted PostgreSQL names only. Preserve string literals and quoted case."""
    sql = sql.strip()
    parts = sql.split(".")
    if all(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*|"[a-z_][a-z0-9_$]*"', part) for part in parts):
        return ".".join(part.strip('"').lower() for part in parts)
    return sql


def postgres_dateadd_sql(sql: str, date_inputs: frozenset[str] = frozenset()) -> str:
    """Rewrite portable DATEADD without rendering unrelated SQL through another dialect."""
    if "dateadd" not in sql.lower():
        return sql
    try:
        tokens = sqlglot.tokenize(sql)
    except sqlglot.errors.TokenError:
        return sql

    stack: list[list[int]] = []
    edits = {}
    date_calls: set[tuple[int, int]] = set()
    closing: dict[int, int] = {}
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.L_PAREN:
            stack.append([i])
        elif token.token_type == TokenType.COMMA and stack:
            stack[-1].append(i)
        elif token.token_type == TokenType.R_PAREN and stack:
            args = stack.pop()
            closing[args[0]] = i
            if len(args) != 3:
                continue
            left, first, second = args
            if not left or first != left + 2 or second == first + 1:
                continue
            call, unit = tokens[left - 1], tokens[left + 1]
            if sql[call.start:call.end + 1].upper() != "DATEADD":
                continue
            if left >= 2 and tokens[left - 2].token_type == TokenType.DOT:
                continue
            part = sql[unit.start:unit.end + 1].upper()
            if part not in _POSTGRES_INTERVALS:
                continue

            # Strip only matching parentheses that enclose the entire date operand.
            lo, hi = second + 1, i - 1
            while closing.get(lo) == hi:
                lo += 1
                hi -= 1
            if lo > hi:
                continue
            start = tokens[lo].start
            end = tokens[hi].end + 1
            operand = sql[start:end]
            calendar_unit = part not in {"HOUR", "MINUTE", "SECOND"}
            is_date = (start, end) in date_calls or postgres_date_key(operand) in date_inputs
            if calendar_unit and not is_date:
                # A typed literal or an explicit cast is also unambiguous.
                try:
                    value = sqlglot.parse_one(operand)
                except sqlglot.errors.SqlglotError:
                    continue
                is_date = (
                    isinstance(value, exp.Cast) and value.to.is_type("date")
                    or isinstance(value, exp.CurrentDate)
                )
            cast = calendar_unit and is_date
            if cast:
                date_calls.add((call.start, token.end + 1))

            # Edit delimiters only, so nested calls and comments in either operand survive.
            amount = tokens[first].end + 1
            source = tokens[second].end + 1
            if not sql[amount:tokens[first + 1].start].strip():
                amount = tokens[first + 1].start
            if not sql[source:tokens[second + 1].start].strip():
                source = tokens[second + 1].start
            edits[call.start, amount] = "CAST(((" if cast else "(("
            edits[tokens[second].start, source] = f") * INTERVAL '{_POSTGRES_INTERVALS[part]}' + ("
            edits[token.start, token.end + 1] = ")) AS DATE)" if cast else "))"

    return replace_columns_in_sql(sql, edits)


def postgres_date_part_sql(sql: str) -> str:
    """Translate portable date parts, including in portable date arithmetic."""
    if "dayof" not in sql.lower():
        return sql
    try:
        tokens = sqlglot.tokenize(sql)
    except sqlglot.errors.TokenError:
        return sql
    # Work backwards so that replacing a later part preserves earlier source positions.
    for i in reversed(range(len(tokens) - 3)):
        call, left, part, separator = tokens[i : i + 4]
        if left.token_type != TokenType.L_PAREN:
            continue
        unit = _POSTGRES_DATE_PARTS.get(part.text.upper())
        if unit is None:
            continue
        if i and tokens[i - 1].token_type == TokenType.DOT:
            continue
        name = sql[call.start : call.end + 1].upper()
        if name == "EXTRACT" and part.token_type == TokenType.VAR and separator.token_type == TokenType.FROM:
            replacement = unit
        elif name == "DATE_PART" and part.token_type == TokenType.STRING and separator.token_type == TokenType.COMMA:
            replacement = f"'{unit.lower()}'"
        else:
            continue
        sql = sql[:part.start] + replacement + sql[part.end + 1:]
    return sql


_POSTGRES_EXTRACTION_CALLS = {"YEAR", "QUARTER", "MONTH", "DAY", "DAYOFYEAR", "HOUR", "MINUTE", "SECOND"}


def postgres_extraction_sql(sql: str, original: str) -> str:
    """Translate unqualified, single-argument extraction calls in portable SQL."""
    if "(" not in sql:
        return sql
    try:
        tokens = sqlglot.tokenize(sql)
    except sqlglot.errors.TokenError:
        return sql

    # A comma in a nested call such as YEAR(COALESCE(d, fallback)) belongs
    # to the inner call. Keep the original spelling outside the edited tokens.
    stack: list[int | None] = []
    edits = {}
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.L_PAREN:
            stack.append(i)
        elif token.token_type == TokenType.COMMA and stack:
            stack[-1] = None
        elif token.token_type == TokenType.R_PAREN and stack:
            left = stack.pop()
            if not left or i == left + 1:
                continue
            if left >= 2 and tokens[left - 2].token_type == TokenType.DOT:
                continue
            call = tokens[left - 1]
            name = sql[call.start:call.end + 1].upper()
            if name not in _POSTGRES_EXTRACTION_CALLS:
                continue
            part = "DOY" if name == "DAYOFYEAR" else name
            edits[call.start, call.end + 1] = "EXTRACT"
            edits[tokens[left].start, tokens[left].end + 1] = f"({part} FROM "
            if name == "SECOND":
                # EXTRACT includes the fraction. An integer cast would round up.
                edits[call.start, call.end + 1] = "FLOOR(EXTRACT"
                edits[token.start, token.end + 1] = "))"

    # Render unit-first arithmetic only after both date parts and direct
    # calls are translated. Rendering first can turn DAYOFYEAR into DAY_OF_YEAR.
    if not edits and sql == original:
        return sql
    rewritten = replace_columns_in_sql(sql, edits)
    if any(
        sql[sql_token.start:sql_token.end + 1].upper() in ("DATEADD", "DATEDIFF") and next_token.token_type == TokenType.L_PAREN
        for sql_token, next_token in zip(tokens, tokens[1:])
    ):
        # Parse unit-first date arithmetic with the portable reader before
        # the metric is read as PostgreSQL, where the unit looks like a column.
        try:
            tree = sqlglot.parse_one(rewritten, read="snowflake")
            for diff in reversed(list(tree.find_all(exp.DateDiff))):
                replacement = _postgres_calendar_diff(diff)
                if replacement is not diff:
                    if tree is diff:
                        tree = replacement
                    else:
                        diff.replace(replacement)
            return tree.sql(dialect="postgres")
        except sqlglot.errors.SqlglotError:
            return original
    return rewritten


def _postgres_calendar_diff(diff: exp.DateDiff) -> exp.Expression:
    """Count calendar boundaries without elapsed weeks or PostgreSQL AGE calls."""
    unit = diff.text("unit").upper()
    if unit == "WEEK":
        # The PostgreSQL generator divides elapsed days by seven. Align both
        # dates to Monday first so that a Sunday to Monday counts as one.
        for key in ("this", "expression"):
            diff.set(key, exp.TimestampTrunc(this=diff.args[key], unit=exp.Var(this="WEEK")))
    if unit not in ("YEAR", "QUARTER", "MONTH"):
        return diff

    # AGE is not in the converter's scalar allowlist. Subtract the calendar
    # indices instead, including the year when counting quarters or months.
    def index(date: exp.Expression) -> exp.Expression:
        year = exp.Extract(this=exp.Var(this="YEAR"), expression=date.copy())
        if unit == "YEAR":
            return year
        part = exp.Extract(this=exp.Var(this=unit), expression=date.copy())
        return year * (4 if unit == "QUARTER" else 12) + part

    return exp.cast(index(diff.this) - index(diff.expression), "BIGINT")


def postgres_round_sql(sql: str) -> str:
    """Target PostgreSQL ROUND(numeric, integer) for portable two-argument calls."""
    if "round" not in sql.lower():
        return sql
    try:
        tokens = sqlglot.tokenize(sql)
    except sqlglot.errors.TokenError:
        return sql

    # Track commas at each level so a nested function can have its own arguments.
    stack: list[list[int]] = []
    edits = []
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.L_PAREN:
            stack.append([i])
        elif token.token_type == TokenType.COMMA and stack:
            stack[-1].append(i)
        elif token.token_type == TokenType.R_PAREN and stack:
            args = stack.pop()
            if len(args) != 2:
                continue
            left, comma = args
            if not left or comma == left + 1 or comma + 1 == i:
                continue
            name = tokens[left - 1]
            if sql[name.start:name.end + 1].upper() != "ROUND":
                continue
            if left >= 2 and tokens[left - 2].token_type == TokenType.DOT:
                continue
            edits.append((tokens[left + 1].start, "CAST("))
            edits.append((tokens[comma - 1].end + 1, " AS NUMERIC)"))

            # PostgreSQL infers integer for in-range literals. A column or
            # expression may be bigint, which has no matching ROUND overload.
            start, end = tokens[comma + 1].start, tokens[i - 1].end + 1
            scale = sql[start:end]
            if re.fullmatch(r"[+-]?[0-9]{1,10}", scale) and -(2**31) <= int(scale) < 2**31:
                continue
            edits.append((start, "CAST("))
            edits.append((end, " AS INTEGER)"))

    # Insert around the original operands, preserving spelling, comments and nesting.
    for offset, text in sorted(edits, reverse=True):
        sql = sql[:offset] + text + sql[offset:]
    return sql


def _strip_qualifier(col: str) -> str:
    """Strip a leading dataset qualifier, e.g. 'orders.amount' → 'amount'."""
    return col.rsplit(".", 1)[-1] if "." in col else col


def _unqualify_column(node: exp.Expression) -> exp.Expression:
    """Drop the table/schema/database parts of a column reference; other nodes pass through."""
    return exp.Column(this=node.this) if isinstance(node, exp.Column) else node


def _col_name(node: exp.Expression, dialect: str = "") -> str:
    """Return an aggregate argument with the dataset qualifier stripped from every column reference.

    MSI evaluates a metric's ``expr`` inside its own semantic model, so column
    references must be unqualified: ``orders.amount`` → ``amount`` and
    ``orders.gross - orders.tax`` → ``gross - tax``.
    """
    return node.transform(_unqualify_column).sql(dialect=dialect)


# Scalar categories from core-spec/expression_language.md; never admit Func wholesale.
# Import and export extend this shared set with the nodes they support.
_SHARED_SCALAR_NODE_TYPES = {
    exp.Add,
    exp.And,
    exp.Between,
    exp.Boolean,
    exp.Case,
    exp.Coalesce,
    exp.Column,
    exp.DateAdd,
    exp.DateDiff,
    exp.EQ,
    exp.GT,
    exp.GTE,
    exp.ILike,
    exp.Identifier,
    exp.If,
    exp.In,
    exp.Is,
    exp.LT,
    exp.LTE,
    exp.Like,
    exp.Literal,
    exp.Mod,
    exp.Mul,
    exp.NEQ,
    exp.Neg,
    exp.Not,
    exp.Null,
    exp.Nullif,
    exp.Or,
    exp.Paren,
    exp.Sub,
    exp.Var,
}

_SAFE_SCALAR_NODE_TYPES = _SHARED_SCALAR_NODE_TYPES | {
    exp.Abs,
    exp.Cast,
    exp.Ceil,
    exp.Concat,
    exp.Contains,
    exp.CurrentDate,
    exp.CurrentTime,
    exp.CurrentTimestamp,
    exp.DPipe,
    exp.DataType,
    exp.DataTypeParam,
    exp.DateSub,
    exp.DateTrunc,
    exp.Day,
    exp.DayOfWeek,
    exp.DayOfYear,
    exp.Div,
    exp.EndsWith,
    exp.Exp,
    exp.Extract,
    exp.Floor,
    exp.Greatest,
    exp.Hour,
    exp.Interval,
    exp.Least,
    exp.Left,
    exp.Length,
    exp.Ln,
    exp.Localtime,
    exp.Log,
    exp.Lower,
    exp.Minute,
    exp.Month,
    exp.Nvl2,
    exp.Pow,
    exp.Quarter,
    exp.RegexpLike,
    exp.Replace,
    exp.Right,
    exp.Round,
    exp.Second,
    exp.Sign,
    exp.SplitPart,
    exp.Sqrt,
    exp.StartsWith,
    exp.StrPosition,
    exp.Substring,
    exp.TimestampAdd,
    exp.TimestampDiff,
    exp.TimestampTrunc,
    exp.Trim,
    exp.Trunc,
    exp.TryCast,
    exp.Tuple,
    exp.Upper,
    exp.Year,
}

# Scalar functions the expression language requires, admitted where the source warehouse's own
# function means the same; _has_unportable_arguments limits some of them to the forms where it
# does. Left out because a warehouse gives a different result: CONCAT (PostgreSQL ignores NULL
# arguments), GREATEST and LEAST (PostgreSQL ignores NULLs), ROUND (PostgreSQL usually breaks
# ties to even on doubles) and LOG (BigQuery puts the base second). EXTRACT, CAST and DATE_TRUNC
# parse to node types not listed here; spellings the reader rewrites, such as CEILING or MOD,
# fail the token comparison in is_portable_sql.
_PORTABLE_SCALAR_FUNCTION_TYPES = {
    # String manipulation and search
    exp.DPipe,
    exp.Lower,
    exp.Upper,
    exp.Length,
    exp.Trim,
    exp.Left,
    exp.Right,
    exp.Substring,
    exp.Replace,
    exp.SplitPart,
    exp.StrPosition,
    exp.Contains,
    exp.StartsWith,
    exp.EndsWith,
    # Current date and date parts
    exp.CurrentDate,
    exp.Year,
    exp.Quarter,
    exp.Month,
    exp.Day,
    exp.DayOfYear,
    exp.Hour,
    exp.Minute,
    exp.Second,
    # Math
    exp.Abs,
    exp.Ceil,
    exp.Floor,
    exp.Sign,
    exp.Pow,
    exp.Sqrt,
    exp.Exp,
    exp.Ln,
    # Conditional
    exp.Nvl2,
}

_PORTABLE_NODE_TYPES = _SHARED_SCALAR_NODE_TYPES | _PORTABLE_SCALAR_FUNCTION_TYPES | {
    exp.Avg,
    exp.Count,
    exp.Distinct,
    exp.Max,
    exp.Min,
    exp.Order,
    exp.Ordered,
    exp.PercentileCont,
    exp.PercentileDisc,
    exp.Star,
    exp.Sum,
    exp.WithinGroup,
}


def _is_scalar_expression(node: exp.Expression) -> bool:
    """Return whether every AST node is explicitly safe beneath a MetricFlow aggregation.

    Unknown functions are deliberately excluded: sqlglot represents both custom
    scalar functions and custom aggregate functions as ``Anonymous``, so accepting
    one would risk recreating the nested-aggregation bug this guard prevents.
    Query nodes are also absent, excluding scalar subqueries.
    """
    return all(type(child) in _SAFE_SCALAR_NODE_TYPES for child in node.walk())


# SQLGlot's Snowflake reader understands Ossie's unit-first DATEADD and DATEDIFF.
PORTABLE_SQL_READER = "snowflake"


def postgres_datediff_sql(sql: str) -> str:
    """Render portable DATEDIFF before the PostgreSQL reader can treat its unit as a column."""
    if "datediff" not in sql.lower():
        return sql
    try:
        tokens = sqlglot.tokenize(sql, read=PORTABLE_SQL_READER)
    except sqlglot.errors.TokenError:
        return sql

    # Rewrite just the calls. Re-rendering the entire expression also changes
    # surrounding divisions, quoted function names and unrelated date parts.
    stack: list[list[int]] = []
    spans = []
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.L_PAREN:
            stack.append([i])
        elif token.token_type == TokenType.COMMA and stack:
            stack[-1].append(i)
        elif token.token_type == TokenType.R_PAREN and stack:
            args = stack.pop()
            if len(args) != 3:
                continue
            left, comma, _ = args
            if not left or comma != left + 2 or (left >= 2 and tokens[left - 2].token_type == TokenType.DOT):
                continue
            name, unit = tokens[left - 1], tokens[left + 1]
            if sql[name.start:name.end + 1].upper() != "DATEDIFF":
                continue
            if sql[unit.start:unit.end + 1].upper() not in {
                "YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND"
            }:
                continue
            spans.append((name.start, token.end + 1))

    # An outer call includes its nested calls. Render it once, inside out.
    replacements = {}
    cursor = 0
    for start, end in sorted(spans):
        if start < cursor:
            continue
        try:
            tree = sqlglot.parse_one(sql[start:end], read=PORTABLE_SQL_READER)
        except sqlglot.errors.SqlglotError:
            continue
        if not isinstance(tree, exp.DateDiff):
            continue
        for diff in reversed(list(tree.find_all(exp.DateDiff))):
            if diff is not tree:
                diff.replace(_postgres_calendar_diff(diff))
        replacements[start, end] = _postgres_calendar_diff(tree).sql(dialect="postgres")
        cursor = end
    return replace_columns_in_sql(sql, replacements)


def _portable_tokens(sql: str) -> list[tuple[TokenType, str]]:
    tokens = sqlglot.tokenize(sql, read=PORTABLE_SQL_READER)
    parts = []
    for index, token in enumerate(tokens):
        if (
            token.token_type == TokenType.NOT
            and index > 0
            and index + 1 < len(tokens)
            and tokens[index - 1].token_type == TokenType.IS
            and tokens[index + 1].token_type == TokenType.NULL
        ):
            continue
        spelling = sql[token.start : token.end + 1]
        if token.token_type not in (TokenType.STRING, TokenType.IDENTIFIER):
            spelling = spelling.upper()
        if token.token_type == TokenType.NEQ and spelling == "!=":
            spelling = "<>"
        parts.append((token.token_type, spelling))
    return parts


def _is_positive_integer(node: Optional[exp.Expression]) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and node.this.isdigit() and int(node.this) > 0


def _has_unportable_arguments(node: exp.Expression) -> bool:
    """Return whether an admitted function call takes a form the language does not define, or an
    argument on which warehouses disagree: a negative LEFT count, for example, returns the string
    minus its last characters on PostgreSQL, an empty string on Snowflake and an error on BigQuery.
    """
    if isinstance(node, exp.Trim):
        # TRIM(str); LTRIM and RTRIM parse to Trim with a position.
        return node.args.get("expression") is not None
    if isinstance(node, exp.StrPosition):
        return node.args.get("position") is not None or node.args.get("occurrence") is not None
    if isinstance(node, exp.Substring):
        return not (_is_positive_integer(node.args.get("start")) and _is_positive_integer(node.args.get("length")))
    if isinstance(node, (exp.Ceil, exp.Floor)):
        return node.args.get("decimals") is not None
    if isinstance(node, exp.Nvl2):
        return node.args.get("false") is None
    if isinstance(node, (exp.Left, exp.Right)):
        return not _is_positive_integer(node.expression)
    if isinstance(node, exp.SplitPart):
        delimiter = node.args.get("delimiter")
        has_delimiter = isinstance(delimiter, exp.Literal) and delimiter.is_string and delimiter.this != ""
        return not (has_delimiter and _is_positive_integer(node.args.get("part_index")))
    return False


def is_portable_sql(sql: str, *, generated_ratio: bool = False) -> bool:
    """Recognize supported forms without promoting vendor syntax normalized by the parser."""
    try:
        statements = sqlglot.parse(sql, read=PORTABLE_SQL_READER)
        if len(statements) != 1 or statements[0] is None:
            return False
        tree = statements[0]
        # MetricFlow defines ratios as fractional division. An authored division
        # may instead be integer division in the source warehouse.
        ratio_division = tree if generated_ratio and isinstance(tree, exp.Div) else None
        if any(type(node) not in _PORTABLE_NODE_TYPES for node in tree.walk() if node is not ratio_division):
            return False
        if any(_has_unportable_arguments(node) for node in tree.walk()):
            return False
        # Ossie supports COUNT(DISTINCT expr) with a single expression.
        if any(
            isinstance(count.this, exp.Distinct) and len(count.this.expressions) != 1
            for count in tree.find_all(exp.Count)
        ):
            return False
        # For example, the reader normalizes Snowflake NVL into COALESCE. Compare
        # the token spellings so we only promote SQL already written in the portable form.
        # SQLGlot renders IS NOT NULL as NOT ... IS NULL. Normalize that
        # equivalent form for comparison, while retaining the original SQL.
        normalized = tree.transform(
            lambda node: node.this
            if isinstance(node, exp.Not) and isinstance(node.this, exp.Is) and isinstance(node.this.expression, exp.Null)
            else node,
            copy=True,
        )
        return _portable_tokens(sql) == _portable_tokens(normalized.sql(dialect=PORTABLE_SQL_READER))
    except sqlglot.errors.SqlglotError:
        return False


def _is_row_count_argument(node: exp.Expression) -> bool:
    """Return True for ``*`` (bare or qualified) and for any non-null constant.

    None of these can ever be NULL, so ``COUNT()`` of one counts every row. A string literal is left
    alone, since ``COUNT('x')`` is not a row-count idiom anyone writes on purpose.
    """
    if isinstance(node, exp.Star) or (isinstance(node, exp.Column) and isinstance(node.this, exp.Star)):
        return True
    if isinstance(node, exp.Boolean):
        return True
    if isinstance(node, exp.Literal) and not node.is_string:
        return True
    return False


def _is_constant_expr(expr: str) -> bool:
    """Return True when ``expr`` is a non-null constant such as ``1``, ``2`` or ``TRUE``, not a column."""
    try:
        node = sqlglot.parse_one(expr)
    except sqlglot.errors.SqlglotError:
        return False
    return isinstance(node, exp.Boolean) or (isinstance(node, exp.Literal) and not node.is_string)


def _contains_distinct_row_count(expression: str, dialect: str = "") -> bool:
    """Return True if ``expression`` contains ``COUNT(DISTINCT <row-count argument>)`` anywhere in its tree.

    ``COUNT(DISTINCT *)`` / ``COUNT(DISTINCT 1)`` and friends parse and run as SQL, but counting distinct
    values of ``*`` or a constant is not a sensible aggregation for a semantic layer: it answers whether
    any row exists (0 or 1), not a meaningful total. The caller should drop the metric with an issue
    rather than fall back to a raw expression, which would wrap this inside another aggregate
    (``SUM(COUNT(DISTINCT ...))``, not valid for MetricFlow to run) and guess a dataset the way a row
    count must not.

    Searches the whole tree, not just the top node, so a wrapped or combined form such as
    ``(COUNT(DISTINCT *))``, ``COUNT(DISTINCT *) * 100`` or ``COALESCE(COUNT(DISTINCT 1), 0)`` is still
    caught, not only a bare ``COUNT(DISTINCT *)`` as the entire expression. The DISTINCT operand is
    unnested before the check, so ``COUNT(DISTINCT (*))`` is caught the same way as ``COUNT(DISTINCT *)``.
    """
    try:
        tree = sqlglot.parse_one(expression.strip(), read=dialect)
    except sqlglot.errors.SqlglotError:
        return False
    for count in tree.find_all(exp.Count):
        argument = count.this
        if count.args.get("expressions") or not isinstance(argument, exp.Distinct):
            continue
        operands = argument.expressions
        if len(operands) == 1 and _is_row_count_argument(operands[0].unnest()):
            return True
    return False


def _extract_agg_info(
    expression: str, dialect: str = ""
) -> Optional[Tuple[AggregationType, str, Optional[float], bool]]:
    """Parse a SQL aggregation expression using sqlglot.

    Returns ``(agg_type, expr, percentile, use_discrete_percentile)`` for recognised patterns,
    ``None`` otherwise. ``percentile`` is only set for ``PERCENTILE`` aggregations; it is ``None``
    for all others. ``use_discrete_percentile`` is ``True`` only for ``PERCENTILE_DISC``.
    ``expr`` is the aggregate argument with the dataset qualifier stripped from every column
    reference (a bare column name in the common case). ``COUNT`` of ``*`` or of any non-null constant
    (``COUNT(1)``, ``COUNT(TRUE)``, ...) returns ``ROW_COUNT_EXPR`` instead of a column name;
    ``SUM`` of a constant returns the constant itself (``SUM(2)`` → ``'2'``). ``COUNT(DISTINCT ...)`` of a
    row-count argument, and multi-argument ``COUNT``, return ``None``.
    """
    try:
        tree = sqlglot.parse_one(expression.strip(), read=dialect)
    except sqlglot.errors.SqlglotError:
        return None

    # A three-argument vendor DATEDIFF is ambiguous. Rendering PostgreSQL
    # would silently use the end column as the unit and drop it from the SQL.
    if dialect == "postgres" and any(diff.args.get("unit") is not None for diff in tree.find_all(exp.DateDiff)):
        return None

    if isinstance(tree, exp.Count):
        # COUNT(a, b) has no single-column equivalent
        if tree.args.get("expressions"):
            return None
        argument, distinct = tree.this, False
        if isinstance(argument, exp.Distinct):
            operands = argument.expressions
            if len(operands) != 1:
                return None
            argument, distinct = operands[0], True
        if _is_row_count_argument(argument.unnest()):
            # COUNT(*), COUNT(1), COUNT(TRUE), ... → count all rows; COUNT(DISTINCT ...) of one is not valid SQL.
            # Unnested so a redundant paren, e.g. COUNT(DISTINCT (*)), is still recognised.
            return None if distinct else (AggregationType.COUNT, ROW_COUNT_EXPR, None, False)
        if not _is_scalar_expression(argument):
            return None
        return (
            AggregationType.COUNT_DISTINCT if distinct else AggregationType.COUNT
        ), _col_name(argument, dialect), None, False

    # SUM(CASE WHEN col THEN 1 ELSE 0 END) → SUM_BOOLEAN
    if isinstance(tree, exp.Sum) and isinstance(tree.this, exp.Case):
        case = tree.this
        ifs = case.args.get("ifs", [])
        default = case.args.get("default")
        if (
            case.this is None
            and len(ifs) == 1
            and isinstance(default, exp.Literal)
            and default.name == "0"
            and isinstance(ifs[0].args.get("true"), exp.Literal)
            and ifs[0].args["true"].name == "1"
            and _is_scalar_expression(case)
        ):
            return AggregationType.SUM_BOOLEAN, _col_name(ifs[0].this, dialect), None, False

    # SUM(col), or SUM(<constant>). A constant keeps its own value (SUM(2) is twice the row count,
    # not SUM(1)); the caller uses _is_constant_expr to send it through the same dataset check as
    # COUNT(*), since a constant has no column to place it in a dataset.
    if isinstance(tree, exp.Sum):
        argument = tree.this.unnest()
        if _is_constant_expr(argument.sql()):
            return AggregationType.SUM, argument.sql(), None, False
        if not _is_scalar_expression(tree.this):
            return None
        return AggregationType.SUM, _col_name(tree.this, dialect), None, False

    if isinstance(tree, exp.Avg) and _is_scalar_expression(tree.this):
        return AggregationType.AVERAGE, _col_name(tree.this, dialect), None, False

    if isinstance(tree, exp.Min) and _is_scalar_expression(tree.this):
        return AggregationType.MIN, _col_name(tree.this, dialect), None, False

    if isinstance(tree, exp.Max) and _is_scalar_expression(tree.this):
        return AggregationType.MAX, _col_name(tree.this, dialect), None, False

    # PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY col)
    # sqlglot parses this as WithinGroup(this=PercentileCont(...), expression=Order(...))
    if isinstance(tree, exp.WithinGroup):
        inner = tree.this
        order = tree.args.get("expression")
        if (
            isinstance(inner, (exp.PercentileCont, exp.PercentileDisc))
            and isinstance(order, exp.Order)
            and len(order.expressions) == 1
        ):
            ordered = order.expressions[0]
            col_node = ordered.this if isinstance(ordered, exp.Ordered) else ordered
            if not _is_scalar_expression(col_node):
                return None
            col = _col_name(col_node, dialect)
            try:
                p = Decimal(inner.this.name)
            except (AttributeError, InvalidOperation):
                return None
            if not p.is_finite():
                return None
            if p == Decimal("0.5") and isinstance(inner, exp.PercentileCont):
                return AggregationType.MEDIAN, col, None, False
            # MetricFlow orders percentiles ascending. Only a continuous median
            # is unchanged by reversing the order.
            if isinstance(ordered, exp.Ordered) and ordered.args.get("desc"):
                return None
            return AggregationType.PERCENTILE, col, float(p), isinstance(inner, exp.PercentileDisc)

    return None


def _try_parse_ratio(expr_str: str, dialect: str = "") -> Optional[Tuple[str, str]]:
    """Try to parse ``(expr_a) / (expr_b)`` using sqlglot, returning ``(num_expr, den_expr)`` or None.

    A denominator wrapped as ``NULLIF(expr_b, 0)`` is unwrapped: a MetricFlow RATIO adds that NULLIF itself.
    """
    try:
        tree = sqlglot.parse_one(expr_str.strip(), read=dialect)
    except sqlglot.errors.SqlglotError:
        return None

    if not isinstance(tree, exp.Div):
        return None

    num = tree.this
    den = tree.expression

    # Unwrap outer parentheses if present
    if isinstance(num, exp.Paren):
        num = num.this
    if isinstance(den, exp.Paren):
        den = den.this
    if _is_nullif_zero(den):
        den = den.this
        if isinstance(den, exp.Paren):
            den = den.this

    return num.sql(dialect=dialect), den.sql(dialect=dialect)


def _is_nullif_zero(node: exp.Expression) -> bool:
    zero = node.expression if isinstance(node, exp.Nullif) else None
    return isinstance(zero, exp.Literal) and not zero.is_string and zero.this == "0"


def _get_dataset_qualifier(expression: str, dialect: str = "") -> Optional[str]:
    """Return the sole dataset qualifier referenced by an expression, if present."""
    qualifiers = _get_dataset_qualifiers(expression, dialect)
    return qualifiers.pop() if len(qualifiers) == 1 else None


def _get_dataset_qualifiers(expression: str, dialect: str = "") -> Set[str]:
    """Return all dataset qualifiers referenced by an expression."""
    try:
        tree = sqlglot.parse_one(expression.strip(), read=dialect)
    except sqlglot.errors.SqlglotError:
        return set()

    return {
        ".".join(part.sql() for part in column.parts[:-1])
        for column in tree.find_all(exp.Column)
        if len(column.parts) > 1
    }


def postgres_division_sql(sql: str) -> str:
    """Promote the left operand of / to exact numeric arithmetic on PostgreSQL."""
    if "/" not in sql:
        return sql
    try:
        tokens = sqlglot.tokenize(sql)
    except sqlglot.errors.TokenError:
        return sql
    # Multiplication and division associate left to right. The numeric identity
    # preserves the scale of decimals and avoids a lossy cast to double.
    parts = []
    cursor = 0
    for token in tokens:
        if token.token_type == TokenType.SLASH:
            space = "" if sql[token.start - 1:token.start].isspace() else " "
            parts.extend((sql[cursor:token.start], space, "* CAST(1 AS NUMERIC) /"))
            cursor = token.end + 1
    return "".join([*parts, sql[cursor:]])
