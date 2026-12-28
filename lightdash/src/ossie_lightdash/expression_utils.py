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
"""Expression helpers shared by both conversion directions.

Lightdash SQL snippets reference the current model as ``${TABLE}.column``,
sibling fields as ``${column}`` or ``${metric}``, joined models as
``${other_table.column}`` and project parameters or user attributes as
``${lightdash.…}`` or ``${ld.…}``. Ossie expressions reference columns as
``dataset.column``. These helpers translate between the two forms and
recognize the aggregation shapes that map to Lightdash's typed metrics.
"""

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

_SQLGLOT_DIALECTS = {
    "BIGQUERY": "bigquery",
    "SNOWFLAKE": "snowflake",
    "DATABRICKS": "databricks",
}

_POSTGRES_DATE_PARTS = {"DAYOFWEEK": "ISODOW", "DAYOFYEAR": "DOY"}

_REFERENCE_RE = re.compile(r"\$\{([^}]+)\}")
_NON_PORTABLE_REFERENCE_RE = re.compile(r"\$\{(?:lightdash|ld)\.[^}]*\}")
# Lightdash evaluates Liquid tags, and the bare `ld.parameters.x`,
# `ld.query.filters`, and `ld.user.x` references inside them, at query time.
_NON_PORTABLE_SYNTAX_RE = re.compile(
    r"\{%|\{\{|(?<![\w.])(?:lightdash|ld)\.(?:parameters|query|user)\."
)
_COLUMN_REFERENCE_RE = re.compile(r"^[A-Za-z_]\w*(?:\.\w+)?$")
# In a dataset-scoped Ossie metric, the unquoted, case-insensitive `source`
# qualifier denotes a raw column of the dataset's source relation.  It is not
# a semantic-model dataset reference.  `source` inside a longer path is a
# schema/table component.  A column identifier can be quoted, and whitespace
# around the dot is valid SQL.
_COLUMN_TOKEN = r'\w+|"(?:[^"]|"")*"|`(?:[^`]|``)*`'
_SOURCE_COLUMN_REFERENCE_RE = re.compile(
    rf'(?<![\w.])(?i:source)\s*\.\s*(?P<source_column>{_COLUMN_TOKEN})'
)

# Lightdash metric types that the Ossie expression encodes as an aggregation.
# Any other type exports as a `number` metric with raw SQL.
_AGGREGATE_FUNCTIONS = {
    "sum": "SUM",
    "min": "MIN",
    "max": "MAX",
    "average": "AVG",
    "median": "MEDIAN",
    "count": "COUNT",
}
_DISTINCT_AGGREGATE_FUNCTIONS = {
    "count_distinct": "COUNT",
    "sum_distinct": "SUM",
    "average_distinct": "AVG",
}
AGGREGATE_TYPES = frozenset(
    {*_AGGREGATE_FUNCTIONS, *_DISTINCT_AGGREGATE_FUNCTIONS, "percentile"}
)

_FUNCTION_TO_TYPE = {
    "SUM": "sum",
    "MIN": "min",
    "MAX": "max",
    "AVG": "average",
    "AVERAGE": "average",
    "MEDIAN": "median",
    "COUNT": "count",
}
_DISTINCT_FUNCTION_TO_TYPE = {
    "COUNT": "count_distinct",
    "SUM": "sum_distinct",
    "AVG": "average_distinct",
    "AVERAGE": "average_distinct",
}

_CALL_RE = re.compile(r"^\s*(?P<func>[A-Za-z_]+)\s*\((?P<body>.*)\)\s*$", re.DOTALL)
_DISTINCT_RE = re.compile(r"^DISTINCT\s+(?P<inner>.+)$", re.IGNORECASE | re.DOTALL)
_PERCENTILE_RE = re.compile(
    r"^\s*PERCENTILE_CONT\s*\(\s*(?P<fraction>[0-9]*\.?[0-9]+)\s*\)\s*"
    r"WITHIN\s+GROUP\s*\(\s*ORDER\s+BY\s+(?P<inner>.+?)\s*\)\s*$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class ParsedAggregation:
    lightdash_type: str
    inner: str
    percentile: Optional[float] = None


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
    edits = []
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
            edits.append((call.start, amount, "CAST(((" if cast else "(("))
            edits.append((tokens[second].start, source, f") * INTERVAL '{_POSTGRES_INTERVALS[part]}' + ("))
            edits.append((token.start, token.end + 1, ")) AS DATE)" if cast else "))"))

    parts = []
    cursor = 0
    for start, end, replacement in sorted(edits):
        parts.extend((sql[cursor:start], replacement))
        cursor = end
    parts.append(sql[cursor:])
    return "".join(parts)


def postgres_date_part_sql(sql: str) -> str:
    """Translate portable date parts without reformatting the surrounding SQL."""
    if "(" not in sql:
        return sql
    try:
        tokens = sqlglot.tokenize(sql)
    except sqlglot.errors.TokenError:
        return sql
    edits = _extraction_call_edits(sql, tokens)
    for i in range(len(tokens) - 3):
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
        edits[i + 2] = replacement

    if not edits:
        return sql
    parts = []
    start = 0
    for i in sorted(edits):
        token = tokens[i]
        parts.extend((sql[start:token.start], edits[i]))
        start = token.end + 1
    parts.append(sql[start:])
    return "".join(parts)


_POSTGRES_EXTRACTION_CALLS = {"YEAR", "QUARTER", "MONTH", "DAY", "DAYOFYEAR", "HOUR", "MINUTE", "SECOND"}


def _extraction_call_edits(sql, tokens):
    """Collect replacements by token index, leaving quoted and qualified names alone."""
    # Match parentheses so a comma inside COALESCE, for example, belongs
    # to that call rather than the surrounding YEAR.
    stack = []
    edits = {}
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.L_PAREN:
            stack.append(i)
        elif token.token_type == TokenType.COMMA and stack:
            stack[-1] = None
        elif token.token_type == TokenType.R_PAREN and stack:
            left = stack.pop()
            if left is None or left == 0 or i == left + 1:
                continue
            if left >= 2 and tokens[left - 2].token_type == TokenType.DOT:
                continue
            call = tokens[left - 1]
            name = sql[call.start:call.end + 1].upper()
            if name not in _POSTGRES_EXTRACTION_CALLS:
                continue
            part = "DOY" if name == "DAYOFYEAR" else name
            edits[left - 1] = "EXTRACT"
            edits[left] = f"({part} FROM "
            if name == "SECOND":
                # PostgreSQL includes fractional seconds. An integer cast would round.
                edits[left - 1] = "FLOOR(EXTRACT"
                edits[i] = "))"
    return edits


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


def _is_single_call_body(body: str) -> bool:
    """Checks whether the parentheses in ``body`` are balanced, that is,
    whether the parentheses around it belong to one function call."""
    depth = 0
    for char in body:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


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


def parse_aggregation(expression: str) -> Optional[ParsedAggregation]:
    """Parses an expression that is exactly one aggregation over an operand.

    ``SUM(x)``, ``COUNT(DISTINCT x)``, ``SUM(DISTINCT x)``, and
    ``PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY x)`` map to Lightdash's typed
    metrics. The operand can be a bare column reference or any expression.

    Returns:
        The parsed aggregation, or None for any other shape (``COUNT(*)``,
        arithmetic between aggregations, unknown functions).
    """
    # The regex is anchored by the closing parenthesis of `WITHIN GROUP (...)`,
    # so `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY x) + PERCENTILE_CONT(q)
    # WITHIN GROUP (ORDER BY y)` also matches, with everything between the
    # first `ORDER BY` and the last `)` as the operand. The same balance check
    # the other aggregations use rejects that operand.
    percentile_match = _PERCENTILE_RE.match(expression)
    if percentile_match and _is_single_call_body(percentile_match.group("inner")):
        # Rounding absorbs float noise, as in 0.07 * 100 == 7.000000000000001.
        percentile = round(float(percentile_match.group("fraction")) * 100, 6)
        if percentile.is_integer():
            percentile = int(percentile)
        return ParsedAggregation(
            "percentile", percentile_match.group("inner").strip(), percentile
        )

    match = _CALL_RE.match(expression)
    if match is None or not _is_single_call_body(match.group("body")):
        return None
    function = match.group("func").upper()
    inner = match.group("body").strip()
    distinct = _DISTINCT_RE.match(inner)
    if distinct:
        lightdash_type = _DISTINCT_FUNCTION_TO_TYPE.get(function)
        inner = distinct.group("inner").strip()
    else:
        lightdash_type = _FUNCTION_TO_TYPE.get(function)
    if lightdash_type is None or not inner or inner == "*":
        return None
    return ParsedAggregation(lightdash_type, inner)


def build_aggregation(
    lightdash_type: str, inner: str, percentile: Optional[float] = None
) -> Optional[str]:
    """Builds the Ossie expression for a typed Lightdash metric over ``inner``.

    Returns:
        The expression, or None for a metric type that is not an aggregation
        (``number``, ``string``, ``boolean``, and so on).
    """
    if lightdash_type == "percentile":
        fraction = (50 if percentile is None else percentile) / 100
        return f"PERCENTILE_CONT({fraction:g}) WITHIN GROUP (ORDER BY {inner})"
    if lightdash_type in _DISTINCT_AGGREGATE_FUNCTIONS:
        return f"{_DISTINCT_AGGREGATE_FUNCTIONS[lightdash_type]}(DISTINCT {inner})"
    function = _AGGREGATE_FUNCTIONS.get(lightdash_type)
    if function is None:
        return None
    return f"{function}({inner})"


def is_column_reference(expression: str) -> bool:
    """Checks whether ``expression`` is a bare ``column`` or ``qualifier.column`` reference."""
    return _COLUMN_REFERENCE_RE.match(expression) is not None


def strip_qualifier(column_ref: str) -> str:
    """Gets the bare column name of a ``column`` or ``qualifier.column`` reference."""
    return column_ref.rsplit(".", 1)[-1]


def qualifier_of(column_ref: str) -> Optional[str]:
    """Gets the qualifier of a ``qualifier.column`` reference, or None."""
    if "." in column_ref:
        return column_ref.rsplit(".", 1)[0]
    return None


# A single-quoted SQL string literal, a double-quoted segment (a string
# literal in BigQuery or an identifier elsewhere), or a PostgreSQL
# dollar-quoted literal. A doubled quote is an escaped quote. None holds a
# dataset reference. Dollar tags must have matching opening and closing tags.
_QUOTED_RE = re.compile(
    r"'(?:[^']|'')*'"
    r'|"(?:[^\"]|\"\")*"'
    r"|\$\$.*?\$\$"
    r"|\$(?P<dollar_tag>[A-Za-z_][A-Za-z0-9_]*)\$.*?\$(?P=dollar_tag)\$",
    re.DOTALL,
)
_LITERAL_OR_COMMENT = rf"(?P<literal>{_QUOTED_RE.pattern}|`(?:[^`]|``)*`|--[^\n]*|/\*.*?\*/)"
_SOURCE_COLUMN_OR_LITERAL_RE = re.compile(
    rf"{_LITERAL_OR_COMMENT}|{_SOURCE_COLUMN_REFERENCE_RE.pattern}",
    re.DOTALL,
)
_TABLE_COLUMN_OR_LITERAL_RE = re.compile(
    _LITERAL_OR_COMMENT + rf'|\$\{{(?i:TABLE)\}}\s*\.\s*(?P<column>{_COLUMN_TOKEN})',
    re.DOTALL,
)


def has_source_column(sql: str) -> bool:
    """Check for an explicit raw column outside literals and comments."""
    return any(m.group("source_column") for m in _SOURCE_COLUMN_OR_LITERAL_RE.finditer(sql))


def source_metric_sql(sql: str, calculated: set[str], dialect: str) -> Optional[str]:
    """Return dataset SQL only when a raw column shadows a calculated field.

    All column references must belong to the same source. Preserve the original
    operations and spelling instead of re-rendering the warehouse expression.
    """
    if not calculated or "${TABLE}" not in sql.upper():
        return None
    columns = []

    def replace(match: "re.Match[str]") -> str:
        token = match.group("column")
        if token is None:
            return match.group(0)
        name = token
        if token[0] in ('"', "`"):
            name = token[1:-1].replace(token[0] * 2, token[0])
        columns.append(name.casefold())
        return f"source.{token}"

    expression = _TABLE_COLUMN_OR_LITERAL_RE.sub(replace, sql)
    if calculated.isdisjoint(columns):
        return None
    statements = sqlglot.parse(expression, read=_SQLGLOT_DIALECTS.get(dialect))
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("Expected one source expression")
    tree = statements[0]
    refs = list(tree.find_all(exp.Column))
    if (
        tree.find(exp.Query, exp.Window) is not None
        or len(refs) != len(columns)
        or any(ref.table != "source" or ref.db for ref in refs)
        or _REFERENCE_RE.search(_TABLE_COLUMN_OR_LITERAL_RE.sub("", sql))
    ):
        raise ValueError("Cannot bind the expression to a single source")
    aggregation = parse_aggregation(expression)
    if (
        aggregation is not None
        and aggregation.lightdash_type == "sum"
        and _SOURCE_COLUMN_REFERENCE_RE.fullmatch(aggregation.inner)
    ):
        return f"SUM({aggregation.inner})"
    return expression


def _reference_pattern(dataset_names) -> "re.Pattern[str]":
    """Compiles the pattern of a ``dataset.column`` reference to one of
    ``dataset_names``.

    The lookbehind keeps ``orders`` in ``warehouse.orders.id`` from matching:
    there it is a schema, not a dataset. There is no lookahead, because
    ``orders.address.city`` is a column followed by a struct field and must
    match.
    """
    alternatives = "|".join(re.escape(name) for name in dataset_names)
    return re.compile(rf"(?<![\w.])({alternatives})\.(\w+)")


def _sub_outside_literals(
    pattern: "re.Pattern[str]", replace: Callable[["re.Match[str]"], str], expression: str
) -> str:
    """Applies ``pattern.sub(replace, …)`` to the parts of ``expression``
    that are not quoted, and copies the quoted parts verbatim."""
    parts: List[str] = []
    position = 0
    for quoted in _QUOTED_RE.finditer(expression):
        parts.append(pattern.sub(replace, expression[position : quoted.start()]))
        parts.append(quoted.group(0))
        position = quoted.end()
    parts.append(pattern.sub(replace, expression[position:]))
    return "".join(parts)


def _sub_source_column_references(expression: str) -> str:
    """Rewrites source columns while retaining SQL literals and quoted identifiers.

    The alternation consumes literals before their contents can be considered
    source references. A quoted source column, such as ``source."amount"``,
    is instead consumed by the source-reference branch as one replacement.
    """
    def replace(match: "re.Match[str]") -> str:
        if match.group("literal") is not None:
            return match.group(0)
        return f"${{TABLE}}.{match.group('source_column')}"

    return _SOURCE_COLUMN_OR_LITERAL_RE.sub(replace, expression)


def ossie_sql_to_lightdash(
    expression: str,
    dataset: str,
    references: Optional[Dict[str, str]] = None,
    *,
    source_columns: bool = False,
) -> str:
    """Rewrites Ossie column references into Lightdash references.

    ``dataset.column`` becomes ``${TABLE}.column``. A dataset in
    ``references`` (joined from ``dataset``) becomes
    ``${<join reference>.column}``, where the join reference is the joined
    model's name or its alias. When ``source_columns`` is true,
    case-insensitive ``source.column`` is a raw column of a dataset-scoped
    metric's source relation and becomes ``${TABLE}.column``. Text inside
    string literals and a dataset name that is part of a longer path
    (``warehouse.orders.id``) are left as they are.
    """
    if source_columns:
        expression = _sub_source_column_references(expression)

    # The dataset's own mapping is applied last, so a join reference can't
    # override it. In a self-join (`employees` joined as `manager`), the
    # model's own columns stay `${TABLE}.col`.
    names = {**(references or {}), dataset: None}

    def replace(match: "re.Match[str]") -> str:
        name, column = match.group(1), match.group(2)
        reference = names[name]
        if reference is None:
            return f"${{TABLE}}.{column}"
        return f"${{{reference}.{column}}}"

    return _sub_outside_literals(_reference_pattern(names), replace, expression)


def has_non_portable_reference(sql: str) -> bool:
    """Checks whether the SQL depends on Lightdash query-time evaluation:
    project parameters, user attributes, or Liquid templating."""
    return (
        _NON_PORTABLE_REFERENCE_RE.search(sql) is not None
        or _NON_PORTABLE_SYNTAX_RE.search(sql) is not None
    )


@dataclass
class RewriteResult:
    expression: str
    inlined_metrics: List[str] = field(default_factory=list)
    flattened_aliases: List[str] = field(default_factory=list)


def lightdash_sql_to_ossie(
    sql: str,
    dataset: str,
    *,
    aliases: Optional[Dict[str, str]] = None,
    resolve_metric: Optional[Callable[[str], Optional[str]]] = None,
) -> RewriteResult:
    """Rewrites Lightdash references into Ossie ``dataset.column`` references.

    ``${TABLE}.column`` and bare ``${column}`` refer to the current model.
    ``${other_table.column}`` refers to a joined model and becomes a
    cross-dataset reference. ``${alias.column}`` is rewritten to the joined
    model. ``${metric}`` is replaced by that metric's expression when
    ``resolve_metric`` returns one. Parameter and user-attribute references
    are left unchanged; call ``has_non_portable_reference`` first.
    """
    alias_map = aliases or {}
    result = RewriteResult(expression="")

    def replace(match: "re.Match[str]") -> str:
        reference = match.group(1)
        if _NON_PORTABLE_REFERENCE_RE.match(match.group(0)):
            return match.group(0)
        if reference == "TABLE":
            return dataset
        if reference.startswith("TABLE."):
            return f"{dataset}.{reference[len('TABLE.'):]}"
        if "." in reference:
            table, column = reference.split(".", 1)
            if table in alias_map:
                result.flattened_aliases.append(table)
                return f"{alias_map[table]}.{column}"
            return reference
        if resolve_metric is not None:
            resolved = resolve_metric(reference)
            if resolved is not None:
                result.inlined_metrics.append(reference)
                return f"({resolved})"
        return f"{dataset}.{reference}"

    result.expression = _REFERENCE_RE.sub(replace, sql)
    return result


def references_omitted_field(
    sql: str, dataset: str, is_omitted: Callable[[str, str], bool], dialect: str, *, source_columns: bool
) -> bool:
    """Avoid silently rebinding a missing dimension to a physical column."""
    try:
        tree = sqlglot.parse_one(sql, read=_SQLGLOT_DIALECTS.get(dialect))
    except sqlglot.errors.SqlglotError:
        # Preserve the existing pass-through for unfamiliar warehouse syntax.
        return False
    for column in tree.find_all(exp.Column):
        if column.db or column.find_ancestor(exp.Query):
            continue
        if source_columns and column.table.casefold() == "source":
            continue
        if is_omitted(column.table or dataset, column.name):
            return True
    return False


def qualify_bare_columns(sql: str, dataset: str, columns, *, dialect: str = "ANSI_SQL") -> str:
    """Prefixes bare references to the model's own columns with the dataset name.

    Lightdash SQL can name a column of the current model without ``${TABLE}``
    (``SUM(budget_use)``). Ossie consumers need ``dataset.column``. The parser
    distinguishes column references from types, date parts, and qualified
    paths. The prefix is inserted at the original identifier offset rather
    than by rendering the syntax tree, so dialect syntax, comments, and
    whitespace are preserved.

    Raises:
        ValueError: If the SQL is not a single expression or an identifier
            has no source position. sqlglot raises its own error for syntax
            it can't parse. The caller reports either instead of guessing.
    """
    lookup = {column.lower() for column in columns}
    if not lookup:
        return sql
    statements = sqlglot.parse(sql, read=_SQLGLOT_DIALECTS.get(dialect))
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("Expected a single SQL expression")
    offsets = set()
    for column in statements[0].find_all(exp.Column):
        if column.table or column.name.lower() not in lookup:
            continue
        # A nested query has its own column scope. Don't bind its names to the
        # enclosing Lightdash model.
        if column.find_ancestor(exp.Query):
            continue
        start = column.this.meta.get("start")
        if start is None:
            raise ValueError("Column source position is unavailable")
        offsets.add(start)
    for start in sorted(offsets, reverse=True):
        sql = sql[:start] + dataset + "." + sql[start:]
    return sql


def referenced_datasets(expression: str, dataset_names: set) -> set:
    """Gets the subset of ``dataset_names`` that ``expression`` references.

    A dataset named only inside a string literal, or as part of a longer
    path (``warehouse.orders.id``), is not referenced.
    """
    if not dataset_names:
        return set()
    found = set()

    def record(match: "re.Match[str]") -> str:
        found.add(match.group(1))
        return match.group(0)

    _sub_outside_literals(_reference_pattern(dataset_names), record, expression)
    return found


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
