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

"""SQL expressions in OSSIE_SQL_2026 and Databricks SQL.

sqlglot parses and prints both languages. Its printer also rewrites some functions into forms
with another meaning: numeric `TRUNC(x, 2)` becomes a cast to BIGINT for Databricks,
`PERCENTILE_CONT` becomes `PERCENTILE_APPROX`, and a cast to TIME becomes a cast to TIMESTAMP.
So `translate` prints only trees whose every function is in `_PORTABLE`, a set that the table
test in `tests/test_expressions.py` covers row by row, and this module prints the functions
that sqlglot rewrites. For any other tree it raises `Untranslatable`. The caller then keeps the
original text or fails; it never writes a translation that is not verified.
"""

import re
from collections.abc import Callable

import sqlglot
from sqlglot import exp
from sqlglot.dialects.databricks import Databricks
from sqlglot.errors import ParseError, TokenError

OSSIE = "OSSIE_SQL_2026"
DATABRICKS = "DATABRICKS"

# A name that may be written without quotes. A Databricks backtick name is case-insensitive,
# so an unnecessary quote (a backtick name becomes a double-quoted one) forces case-sensitive
# matching in Ossie and stops matching the column; printing a regular identifier bare keeps
# the match. A reserved word still needs its quotes, so it is never dropped. The ANSI and
# Databricks reserved sets are spelled out because sqlglot's keyword table stores multi-word
# phrases ("ORDER BY") and omits many reserved words.
_REGULAR_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_RESERVED = {
    "ALL", "ALTER", "AND", "ANTI", "ANY", "ARRAY", "AS", "ASC", "AUTHORIZATION", "BETWEEN",
    "BOTH", "BY", "CASE", "CAST", "CHECK", "COLLATE", "COLUMN", "CONSTRAINT", "CREATE", "CROSS",
    "CUBE", "CURRENT", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "CURRENT_USER",
    "DELETE", "DESC", "DESCRIBE", "DISTINCT", "DROP", "ELSE", "END", "ESCAPE", "EXCEPT",
    "EXISTS", "FALSE", "FETCH", "FILTER", "FOR", "FOREIGN", "FROM", "FULL", "FUNCTION", "GLOBAL",
    "GRANT", "GROUP", "GROUPING", "HAVING", "IN", "INNER", "INSERT", "INTERSECT", "INTERVAL",
    "INTO", "IS", "JOIN", "LATERAL", "LEADING", "LEFT", "LIKE", "LIMIT", "LOCAL", "NATURAL",
    "NOT", "NULL", "OF", "ON", "ONLY", "OR", "ORDER", "OUTER", "OVERLAPS", "PARTITION",
    "PERCENT", "PRIMARY", "RANGE", "REFERENCES", "RIGHT", "ROLLUP", "ROW", "ROWS", "SELECT",
    "SEMI", "SESSION_USER", "SET", "SOME", "START", "TABLE", "THEN", "TIME", "TO", "TRAILING",
    "TRUE", "TRUNCATE", "UNION", "UNIQUE", "UNKNOWN", "UPDATE", "USER", "USING", "VALUES",
    "WHEN", "WHERE", "WINDOW", "WITH",
}  # fmt: skip
_RESERVED |= {keyword.upper() for keyword in Databricks.Tokenizer.KEYWORDS if " " not in keyword}


class Untranslatable(Exception):
    """The expression has no verified translation."""


_PORTABLE: frozenset[type[exp.Expression]] = frozenset(
    {
        # Aggregates.
        exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max, exp.Stddev, exp.StddevSamp,
        exp.StddevPop, exp.Variance, exp.VariancePop, exp.Median, exp.ApproxDistinct, exp.Agg,
        exp.PercentileCont, exp.PercentileDisc,
        # Conditionals and casts.
        exp.Case, exp.If, exp.Coalesce, exp.Nullif, exp.Nvl2, exp.Cast, exp.TryCast,
        # Strings.
        exp.Concat, exp.Length, exp.Lower, exp.Upper, exp.Left, exp.Right, exp.Substring,
        exp.Replace, exp.SplitPart, exp.StrPosition, exp.Contains, exp.StartsWith, exp.EndsWith,
        exp.RegexpExtract,
        # Numbers.
        exp.Abs, exp.Round, exp.Floor, exp.Ceil, exp.Sign, exp.Pow, exp.Sqrt, exp.Exp, exp.Ln,
        exp.Log, exp.Sin, exp.Cos, exp.Tan, exp.Asin, exp.Acos, exp.Atan, exp.Atan2,
        exp.Radians, exp.Degrees, exp.Pi, exp.Trunc,
        # Dates and times.
        exp.Year, exp.Quarter, exp.Month, exp.Day, exp.DayOfYear, exp.Hour, exp.Minute,
        exp.Second, exp.Extract, exp.DateTrunc, exp.TimestampTrunc, exp.TimestampAdd, exp.DateDiff,
        exp.TsOrDsAdd, exp.TsOrDsToDate, exp.CurrentDate, exp.CurrentTimestamp, exp.ToChar,
        # Window functions.
        exp.RowNumber, exp.Rank, exp.DenseRank, exp.Ntile, exp.PercentRank, exp.CumeDist,
        exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.NthValue,
    }
)  # fmt: skip

# Calls that sqlglot keeps as plain function calls, spelled the same in both languages.
_PORTABLE_CALLS = frozenset(
    {"MEASURE", "DATE_PART", "IFF", "ZEROIFNULL", "NULLIFZERO", "TO_DATE", "TO_TIMESTAMP"}
)

# Calls of that kind with a verified form from Ossie to Databricks only: the Databricks parser
# reads `approx_percentile` as a typed node, which the Ossie printer would spell differently.
_TO_DATABRICKS_CALLS = frozenset({"APPROX_PERCENTILE"})

# Operators with the same meaning in both languages. An operator outside this set (a
# Databricks bitwise `^`/`&`/`|`/`~`/`<<`/`>>`, which other engines read as exponentiation
# or something else) has no verified Ossie form and is left untranslated with a warning.
_PORTABLE_OPERATORS: frozenset[type[exp.Expression]] = frozenset(
    {
        exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.IntDiv, exp.Neg, exp.Paren,
        exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ,
        exp.And, exp.Or, exp.Not, exp.Is, exp.In, exp.Between, exp.Like, exp.ILike, exp.Escape,
        exp.DPipe,
    }
)  # fmt: skip

# The date parts of EXTRACT and DATE_PART with one meaning in both languages, in the Ossie
# spelling. Ossie also lists WEEK, DAYOFWEEK, SECOND and MILLISECOND. It does not define the
# first week of a year, the number of the first day of a week, or whether SECOND has a
# fraction, and Databricks has no MILLISECOND part.
_DATE_PARTS = frozenset({"YEAR", "QUARTER", "MONTH", "DAY", "HOUR", "MINUTE"})
# The day of the year, which only EXTRACT translates: Ossie and Databricks spell it differently.
_DAY_OF_YEAR = {OSSIE: "DAYOFYEAR", DATABRICKS: "DOY"}

# The units of DATE_TRUNC in the Ossie specification. Databricks has each of them, with the
# same meaning: a week starts on Monday in both.
_TRUNC_UNITS = frozenset({"YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND"})

# Ossie datetime format tokens and their Databricks patterns, longest token first.
# EXPERIMENTAL in the Ossie specification; Databricks to Ossie is not translated.
_FORMAT_TOKENS = (
    ("MONTH", "MMMM"), ("HH24", "HH"), ("HH12", "hh"), ("YYYY", "yyyy"), ("MON", "MMM"),
    ("DAY", "EEEE"), ("YY", "yy"), ("MM", "MM"), ("DD", "dd"), ("DY", "EEE"), ("HH", "hh"),
    ("MI", "mm"), ("SS", "ss"), ("AM", "a"), ("PM", "a"),
)  # fmt: skip
_FORMAT_LITERALS = frozenset(" -/:.,")


def _date_add(self: sqlglot.Generator, node: exp.Expression) -> str:
    unit = exp.var(node.text("unit").upper() or "DAY")
    return self.func("DATEADD", unit, node.expression, node.this)


def _date_trunc(self: sqlglot.Generator, node: exp.Expression) -> str:
    return self.func("DATE_TRUNC", exp.Literal.string(node.text("unit").upper()), node.this)


def _ossie_date_trunc(self: sqlglot.Generator, node: exp.Expression) -> str:
    # The unit in the lower case the Ossie specification writes it in, so an authored
    # DATE_TRUNC('month', d) comes back as written.
    return self.func("DATE_TRUNC", exp.Literal.string(node.text("unit").lower()), node.this)


def _ossie_date_diff(self: sqlglot.Generator, node: exp.Expression) -> str:
    return self.func("DATEDIFF", exp.var(node.text("unit").lower()), node.expression, node.this)


def _ossie_datediff(args: list[exp.Expression]) -> exp.Expression:
    # The default parser reads DATEDIFF(day, start, end) end-first, with the part as a
    # column; Ossie writes the part first.
    if len(args) != 3:
        return exp.Anonymous(this="DATEDIFF", expressions=args)
    unit, start, end = args
    return exp.DateDiff(this=end, expression=start, unit=exp.var(unit.name.upper()))


def _within_group(self: sqlglot.Generator, node: exp.Expression) -> str:
    # The Databricks printer of sqlglot rewrites PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY x)
    # into PERCENTILE_APPROX(x, p), an approximate function. Both languages have the exact one.
    return sqlglot.Generator.withingroup_sql(self, node)


class _DatabricksSql(Databricks):
    class Generator(Databricks.Generator):
        TRANSFORMS = {
            **Databricks.Generator.TRANSFORMS,
            exp.DateTrunc: _date_trunc,
            exp.TimestampTrunc: _date_trunc,
            exp.TimestampAdd: _date_add,
            exp.TsOrDsAdd: _date_add,
            # A bare CURRENT_DATE resolves to a column of that name when one exists.
            exp.CurrentDate: lambda self, node: "CURRENT_DATE()",
            exp.WithinGroup: _within_group,
        }


class _OssieParse(sqlglot.Dialect):
    """Default spelling for reading OSSIE_SQL_2026, with Ossie's NULL ordering.

    Ossie orders NULLs last for ASC and first for DESC (the ANSI default), the reverse of
    the sqlglot default. Reading with it records a bare ORDER BY item's implied placement
    with Ossie's meaning, so a translation keeps it instead of flipping it.
    """

    NULL_ORDERING = "nulls_are_large"

    class Parser(sqlglot.Parser):
        FUNCTIONS = {**sqlglot.Parser.FUNCTIONS, "DATEDIFF": _ossie_datediff}


class _OssieSql(Databricks):
    """Databricks spelling, which Ossie shares for its functions, with ANSI quoting."""

    # Match _OssieParse so the printer omits only the placements Ossie also defaults to,
    # and spells out the rest (a Databricks ASC NULLS FIRST becomes an explicit clause).
    NULL_ORDERING = "nulls_are_large"

    class Tokenizer(Databricks.Tokenizer):
        IDENTIFIERS = ['"']
        QUOTES = ["'"]
        STRING_ESCAPES = ["'"]

    class Generator(Databricks.Generator):
        TRANSFORMS = {
            **Databricks.Generator.TRANSFORMS,
            exp.DateTrunc: _ossie_date_trunc,
            exp.TimestampTrunc: _ossie_date_trunc,
            exp.DateDiff: _ossie_date_diff,
            exp.TimestampAdd: _date_add,
            exp.TsOrDsAdd: _date_add,
            exp.CurrentDate: lambda self, node: "CURRENT_DATE",
            exp.WithinGroup: _within_group,
            exp.StrPosition: lambda self, node: (
                f"POSITION({self.sql(node, 'substr')} IN {self.sql(node, 'this')})"
            ),
            # Databricks integer division; Ossie writes it as TRUNC(x / y, 0). A generator
            # transform (not a tree transform) so the operands are still rendered.
            exp.IntDiv: lambda self, node: (
                f"TRUNC({self.sql(node, 'this')} / {self.sql(node, 'expression')}, 0)"
            ),
        }


def _databricks_datediff(args: list[exp.Expression]) -> exp.Expression:
    # With two arguments, the function counts the days between two dates, as the Ossie
    # function does. With a unit, it counts the whole units between two timestamps: for a
    # day, whole 24-hour periods. Ossie has no function with that meaning, and the stock
    # parser reads both as one node, so the second form stays a plain call without a
    # translation.
    if len(args) != 2:
        return exp.Anonymous(this="DATEDIFF", expressions=args)
    end, start = args
    return exp.DateDiff(this=end, expression=start, unit=exp.var("DAY"))


class _DatabricksParse(Databricks):
    class Parser(Databricks.Parser):
        FUNCTIONS = {
            **Databricks.Parser.FUNCTIONS,
            "DATEDIFF": _databricks_datediff,
            "DATE_DIFF": _databricks_datediff,
        }


def parse(text: str, dialect: str) -> exp.Expression:
    """Parse `text`, which is in OSSIE_SQL_2026 or in Databricks SQL."""
    try:
        tree = sqlglot.parse_one(
            text, read=_DatabricksParse if dialect == DATABRICKS else _OssieParse
        )
    except (ParseError, TokenError) as error:
        raise Untranslatable(f"cannot parse {text!r} as {dialect}") from error
    tree = tree.transform(_normalize_dateadd)
    if dialect == DATABRICKS:
        tree = tree.transform(_drop_implied_to_date)
        # Databricks identifiers are case-insensitive, so a backtick quote on a regular name
        # is unnecessary; drop it so the name stays case-insensitive after translation. An
        # OSSIE_SQL_2026 quote is case-sensitive and intentional, so it is left alone.
        for identifier_node in tree.find_all(exp.Identifier):
            _drop_unneeded_quotes(identifier_node)
    return tree


def _drop_implied_to_date(node: exp.Expression) -> exp.Expression:
    # The Databricks parser wraps the argument of YEAR(x), MONTH(x), DAY(x) and DAYOFYEAR(x)
    # in a TO_DATE that was not written; a written TO_DATE is a second one inside it.
    if isinstance(node, (exp.Year, exp.Month, exp.Day, exp.DayOfYear)):
        inner = node.this
        if isinstance(inner, exp.TsOrDsToDate) and not inner.args.get("format"):
            node.set("this", inner.this)
    return node


def _normalize_dateadd(node: exp.Expression) -> exp.Expression:
    # The default dialect reads the unit of DATEADD(day, 3, x) as a column named `day`.
    if _call_name(node) == "DATEADD" and len(node.expressions) == 3:
        unit, amount, value = node.expressions
        return exp.TimestampAdd(this=value, expression=amount, unit=exp.var(unit.name.upper()))
    return node


def _call_name(node: exp.Expression) -> str | None:
    return node.name.upper() if isinstance(node, exp.Anonymous) else None


def _is_ordered_set(node: exp.Expression) -> bool:
    """Whether a percentile is `F(p) WITHIN GROUP (ORDER BY x)`, with one sort key."""
    group = node.parent
    if not isinstance(group, exp.WithinGroup) or node.arg_key != "this" or node.expression:
        return False
    order = group.expression
    return isinstance(order, exp.Order) and len(order.expressions) == 1


def _date_part(node: exp.Expression) -> str | None:
    """The part of an EXTRACT or a DATE_PART call in upper case, or None for another node."""
    if isinstance(node, exp.Extract):
        return node.name.upper()
    if _call_name(node) == "DATE_PART" and len(node.expressions) == 2:
        part = node.expressions[0]
        # A part that is not a string literal cannot be checked.
        return part.name.upper() if isinstance(part, exp.Literal) and part.is_string else ""
    return None


def _unsupported(tree: exp.Expression, target: str) -> list[str]:
    """Functions and operators with no verified translation to `target`."""
    calls = _PORTABLE_CALLS | _TO_DATABRICKS_CALLS if target == DATABRICKS else _PORTABLE_CALLS
    source = OSSIE if target == DATABRICKS else DATABRICKS
    functions = {
        _call_name(node) or node.sql_name()
        for node in tree.find_all(exp.Func)
        # sqlglot models AND and OR as functions.
        if not isinstance(node, exp.Connector)
        and type(node) not in _PORTABLE
        and _call_name(node) not in calls
    }
    # Ossie does not say whether DATEDIFF counts part boundaries crossed or whole parts
    # elapsed (Databricks), so only the day count of two dates, where both agree, is kept.
    functions |= {
        f"DATEDIFF({node.text('unit').upper()})"
        for node in tree.find_all(exp.DateDiff)
        if node.text("unit").upper() != "DAY"
    }
    for node in tree.walk():
        part = _date_part(node)
        day_of_year = isinstance(node, exp.Extract) and part == _DAY_OF_YEAR[source]
        if part is not None and part not in _DATE_PARTS and not day_of_year:
            functions.add(f"the date part {part or 'that is not a string literal'}")
    functions |= {
        f"DATE_TRUNC to {node.text('unit')}"
        for node in tree.find_all(exp.DateTrunc, exp.TimestampTrunc)
        if node.text("unit").upper() not in _TRUNC_UNITS
    }
    # Ossie has no INTERVAL: date arithmetic is DATEADD.
    functions |= {"INTERVAL" for _ in tree.find_all(exp.Interval)}
    # The package does not translate the TIME type. The Databricks printer of sqlglot writes
    # it as TIMESTAMP.
    if any(node.is_type(exp.DataType.Type.TIME) for node in tree.find_all(exp.DataType)):
        functions.add("the TIME type")
    functions |= {
        f"{node.sql_name()} without WITHIN GROUP (ORDER BY x)"
        for node in tree.find_all(exp.PercentileCont, exp.PercentileDisc)
        if not _is_ordered_set(node)
    }
    operators = {
        type(node).__name__
        for node in tree.walk()
        if isinstance(node, (exp.Binary, exp.Unary))
        and not isinstance(node, exp.Func)
        and type(node) not in _PORTABLE_OPERATORS
    }
    return sorted(functions | operators)


def translate(tree: exp.Expression, target: str) -> str:
    """Print `tree` in `target`, OSSIE_SQL_2026 or DATABRICKS."""
    if target == DATABRICKS:
        return databricks_sql(databricks_tree(tree))
    _check_verified(tree, target)
    return _rewrite(tree, _to_ossie).sql(dialect=_OssieSql)


def _check_verified(tree: exp.Expression, target: str) -> None:
    unsupported = _unsupported(tree, target)
    if unsupported:
        raise Untranslatable(f"no verified translation for {', '.join(unsupported)}")


def databricks_tree(tree: exp.Expression) -> exp.Expression:
    """A copy of `tree` in its Databricks form, to print with `databricks_sql`.

    A caller that puts an expression into a larger statement keeps the tree. The stock
    Databricks printer of sqlglot is not a substitute for `databricks_sql`: it prints
    `CURRENT_DATE()` as `CURRENT_DATE`, and an exact percentile as `PERCENTILE_APPROX`.
    """
    _check_verified(tree, DATABRICKS)
    return _rewrite(tree, _to_databricks)


def _rewrite(
    tree: exp.Expression, rewrite: Callable[[exp.Expression], exp.Expression]
) -> exp.Expression:
    """A copy of `tree` with `rewrite` applied to each node, the arguments of a node first.

    `Expression.transform` visits a node before its arguments and does not descend into a
    node that the function replaced, so the arguments of a rewritten call would keep their
    original form: a datetime format inside DATEDIFF, for example.
    """
    root = tree.copy()
    for node in reversed(list(root.dfs())):
        new = rewrite(node)
        if new is node:
            continue
        if node is root:
            root = new
        else:
            node.replace(new)
    return root


def databricks_sql(tree: exp.Expression, pretty: bool = False) -> str:
    """Print a Databricks tree, or a statement that holds Databricks trees."""
    return tree.sql(dialect=_DatabricksSql, pretty=pretty)


def canonical_databricks(text: str, dialect: str) -> str:
    """The Databricks meaning of `text`, in a form that compares equal for equal meanings.

    Both sides of a comparison go through the same path: `text` is read in `dialect` and put in
    its Databricks form with `databricks_tree`, then printed. Layout is normalised by the
    printer. Databricks names are case-insensitive, so each identifier is lower-cased and a
    quote that Databricks does not need is dropped. String literals keep their case.
    Raises `Untranslatable` when `text` has no verified Databricks form.
    """
    tree = databricks_tree(parse(text, dialect))
    for identifier_node in tree.find_all(exp.Identifier):
        identifier_node.set("this", identifier_node.this.lower())
        _drop_unneeded_quotes(identifier_node)
    return databricks_sql(tree)


def _drop_unneeded_quotes(node: exp.Identifier) -> None:
    if (
        node.quoted
        and _REGULAR_IDENTIFIER.fullmatch(node.this)
        and node.this.upper() not in _RESERVED
    ):
        node.set("quoted", False)


def _default_null_placement(node: exp.Expression, nulls_first_ascending: bool) -> None:
    # A percentile ignores NULLs, so the NULL placement of its sort key has no effect. With
    # the default placement of the target language, the printer leaves the placement off.
    if isinstance(node, exp.WithinGroup) and isinstance(
        node.this, (exp.PercentileCont, exp.PercentileDisc)
    ):
        for key in node.find_all(exp.Ordered):
            descending = bool(key.args.get("desc"))
            key.set("nulls_first", nulls_first_ascending != descending)


def _to_databricks(node: exp.Expression) -> exp.Expression:
    _default_null_placement(node, nulls_first_ascending=True)
    if isinstance(node, exp.Agg):
        return exp.Anonymous(this="MEASURE", expressions=[node.this])
    if isinstance(node, exp.Trunc):
        # Databricks TRUNC truncates dates; numbers truncate toward zero through FLOOR/CEIL.
        value, digits = node.this, node.args.get("decimals") or exp.Literal.number(0)
        return exp.Case(
            ifs=[
                exp.If(
                    this=exp.LT(this=value.copy(), expression=exp.Literal.number(0)),
                    true=exp.Ceil(this=value.copy(), decimals=digits.copy()),
                )
            ],
            default=exp.Floor(this=value.copy(), decimals=digits.copy()),
        )
    if isinstance(node, exp.DateDiff):
        # Ossie defines DATEDIFF(day, a, b) for two dates. With two arguments, the Databricks
        # function counts the days between two dates. With three, it counts the whole 24-hour
        # periods between two timestamps, which is fewer when an argument has a time of day.
        start, end = (
            exp.cast(date, exp.DataType.Type.DATE) for date in (node.expression, node.this)
        )
        return exp.Anonymous(this="DATEDIFF", expressions=[end, start])
    if isinstance(node, exp.Extract) and node.name.upper() == "DAYOFYEAR":
        return exp.Extract(this=exp.var("DOY"), expression=node.expression)
    if isinstance(node, exp.RegexpExtract) and node.args.get("group") is None:
        # Ossie returns the whole match; Databricks defaults to group 1.
        return exp.RegexpExtract(
            this=node.this, expression=node.expression, group=exp.Literal.number(0)
        )
    if isinstance(node, exp.ToChar):
        pattern = _databricks_format(node.args["format"])
        return exp.Anonymous(this="DATE_FORMAT", expressions=[node.this, pattern])
    if _call_name(node) in ("TO_DATE", "TO_TIMESTAMP") and len(node.expressions) == 2:
        value, pattern = node.expressions
        return exp.Anonymous(this=node.name, expressions=[value, _databricks_format(pattern)])
    return node


def _to_ossie(node: exp.Expression) -> exp.Expression:
    _default_null_placement(node, nulls_first_ascending=False)
    if _call_name(node) == "MEASURE":
        return exp.Agg(this=node.expressions[0])
    if isinstance(node, exp.Extract) and node.name.upper() == "DOY":
        return exp.Extract(this=exp.var("DAYOFYEAR"), expression=node.expression)
    if isinstance(node, exp.TsOrDsAdd):
        # DATE_ADD(x, n) and DATE_SUB(x, n) add days to the date of x. The Ossie function
        # keeps the time of a timestamp, so the date of x is written.
        if not _is_date_cast(node.this):
            node.set("this", exp.cast(node.this, exp.DataType.Type.DATE))
        return node
    if isinstance(node, exp.DateDiff):
        # The arguments of the Ossie function are dates, so a cast to DATE is implied. This
        # is the inverse of the Databricks form.
        for key in ("this", "expression"):
            date = node.args[key]
            if _is_date_cast(date):
                node.set(key, date.this)
        return node
    if isinstance(node, exp.RegexpExtract):
        group = node.args.get("group")
        if group is None or group.name != "0":
            raise Untranslatable("REGEXP_EXTRACT with a capture group has no Ossie form")
        return exp.RegexpExtract(this=node.this, expression=node.expression)
    if isinstance(node, exp.TsOrDsToDate):
        if node.args.get("format"):
            raise Untranslatable("Databricks datetime patterns are not translated to Ossie")
        return exp.Anonymous(this="TO_DATE", expressions=[node.this])
    return node


def _is_date_cast(node: exp.Expression) -> bool:
    return type(node) is exp.Cast and node.to.is_type(exp.DataType.Type.DATE)


def _databricks_format(pattern: exp.Expression) -> exp.Expression:
    if not (isinstance(pattern, exp.Literal) and pattern.is_string):
        raise Untranslatable("a datetime format must be a string literal")
    text, position, out = pattern.name, 0, []
    while position < len(text):
        if text[position] in _FORMAT_LITERALS:
            out.append(text[position])
            position += 1
            continue
        token = next(
            (pair for pair in _FORMAT_TOKENS if text.upper().startswith(pair[0], position)), None
        )
        if token is None:
            raise Untranslatable(f"unknown datetime format text {text[position:]!r}")
        out.append(token[1])
        position += len(token[0])
    return exp.Literal.string("".join(out))


def columns(tree: exp.Expression) -> list[exp.Column]:
    return list(tree.find_all(exp.Column))


def measure_names(tree: exp.Expression) -> set[str]:
    """Names inside `MEASURE(...)` and `AGG(...)`."""
    names = set()
    for node in tree.find_all(exp.Anonymous, exp.Agg):
        if isinstance(node, exp.Agg) or _call_name(node) == "MEASURE":
            argument = node.this if isinstance(node, exp.Agg) else node.expressions[0]
            names.add(argument.name)
    return names


def has_window(tree: exp.Expression) -> bool:
    return tree.find(exp.Window) is not None


def measure_reference(name: str, target: str) -> str:
    """`MEASURE(source.<name>)` in Databricks, `AGG(<name>)` in Ossie."""
    if target == DATABRICKS:
        call = exp.Anonymous(this="MEASURE", expressions=[exp.column(name, "source")])
        return call.sql(dialect=_DatabricksSql)
    return exp.Agg(this=exp.column(name)).sql(dialect=_OssieSql)


def name_identifier(name: str) -> exp.Identifier:
    """A name of the model as a Databricks identifier, in quotes when Databricks needs them."""
    regular = _REGULAR_IDENTIFIER.fullmatch(name) and name.upper() not in _RESERVED
    return exp.Identifier(this=name, quoted=not regular)


def identifier(name: str, target: str) -> str:
    dialect = _DatabricksSql if target == DATABRICKS else _OssieSql
    return exp.column(name).sql(dialect=dialect)
