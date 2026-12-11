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

"""Expressions: reading an Ossie expression and writing it as StarRocks SQL.

Two kinds of text reach the DDL:

* A `STARROCKS` entry of `nonportable_dialects` is StarRocks SQL already. It is parsed only to
  find its references and aggregate calls, and the DDL keeps the author's text, with just those
  nodes replaced (located by their positions in the text, never by searching it).
* A portable `OSSIE_SQL_2026` expression is translated. sqlglot reads it as the Ossie validator
  does, then `translate` rewrites it into StarRocks forms and refuses anything outside an
  allow-list of node types and of the arguments each may carry (`ALLOWED_ARGS`,
  `REWRITTEN_ARGS`), each entry of which `tests/test_expressions.py` pins. sqlglot's
  StarRocks printer is not used for function spellings: every function that is not printed
  the same in both languages is rewritten here first, where a test pins it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import count

import sqlglot
from sqlglot import exp
from sqlglot.dialects.starrocks import StarRocks
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import TokenType

OSSIE = "OSSIE_SQL_2026"
ANSI = "ANSI_SQL"
STARROCKS = "STARROCKS"


class Untranslatable(Exception):
    """The expression has no StarRocks translation on the allow-list."""


class Raw(exp.Expression):
    """SQL text that is already StarRocks, put in place of a node of a translated tree."""

    arg_types = {"this": True}


def _ossie_datediff(args: list[exp.Expression]) -> exp.Expression:
    # Ossie writes DATEDIFF(part, start, end); the default parser reads it end-first with the
    # part as a column. Only the day count is translated: StarRocks DATEDIFF(end, start) is the
    # difference of the two dates' day numbers, which is the number of day boundaries crossed.
    # Whether Ossie counts boundaries or whole parts elapsed is not specified, and the two agree
    # only for days of two dates.
    if len(args) == 3 and isinstance(args[0], exp.Column) and args[0].name.upper() == "DAY":
        return _call("DATEDIFF", args[2], args[1])
    return exp.Anonymous(this="DATEDIFF", expressions=args)


class _OssieParse(sqlglot.Dialect):
    """The default sqlglot dialect, which the validator reads OSSIE_SQL_2026 with, plus
    Ossie's NULL placement: NULL sorts as the largest value, so a bare window ORDER BY item
    is read as NULLS LAST for ASC and NULLS FIRST for DESC."""

    NULL_ORDERING = "nulls_are_large"

    class Parser(sqlglot.Parser):
        FUNCTIONS = {**sqlglot.Parser.FUNCTIONS, "DATEDIFF": _ossie_datediff}


def _ordered(self: sqlglot.Generator, node: exp.Ordered) -> str:
    # Every window ORDER BY item says where NULLs go, so the StarRocks default (NULLs first
    # for ASC) never applies.
    direction = " DESC" if node.args.get("desc") else ""
    nulls = " NULLS FIRST" if node.args.get("nulls_first") else " NULLS LAST"
    return f"{self.sql(node, 'this')}{direction}{nulls}"


class _StarRocksSql(StarRocks):
    class Generator(StarRocks.Generator):
        TRANSFORMS = {
            **StarRocks.Generator.TRANSFORMS,
            Raw: lambda self, node: node.this,
            exp.Ordered: _ordered,
        }


# Aggregates of the allow-list, spelled the same in StarRocks.
_SAME_AGGREGATES = (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)
# Aggregates whose StarRocks name differs from what sqlglot prints, or whose StarRocks
# default differs (StarRocks STDDEV and VARIANCE are the population forms, as in MySQL).
_RENAMED_AGGREGATES = {
    exp.Stddev: "STDDEV_SAMP",
    exp.StddevSamp: "STDDEV_SAMP",
    exp.StddevPop: "STDDEV_POP",
    exp.Variance: "VAR_SAMP",
    exp.VariancePop: "VAR_POP",
    exp.ApproxDistinct: "APPROX_COUNT_DISTINCT",
}
# The aggregates a FILTER (WHERE ...) clause may follow in the StarRocks grammar.
_FILTERABLE = _SAME_AGGREGATES

# Window functions, spelled the same in both languages.
_WINDOW_FUNCTIONS = (
    exp.RowNumber, exp.Rank, exp.DenseRank, exp.Ntile, exp.PercentRank, exp.CumeDist,
    exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue,
)  # fmt: skip

# The allow-list: the nodes that are written as they are (those spelled and defined the same
# in both languages, as sqlglot prints them, and what `_rewrite` writes), with the arguments
# each may carry, and, for an argument whose values are not all on the list, the values it may
# take (compared upper-cased). A node that carries any other argument is refused: an argument
# the list does not name can change the meaning (a NOT, a time zone, a GROUPS frame), and a
# rewrite that built a new node without it would drop it silently.
_Args = dict[str, frozenset[str] | None]
_THIS: _Args = {"this": None}
_BINARY: _Args = {"this": None, "expression": None}
_SIDES = frozenset({"PRECEDING", "FOLLOWING"})
# Scalar functions of one argument, spelled and defined the same in both languages.
_ONE_ARGUMENT_SCALARS = (
    exp.Abs, exp.Floor, exp.Ceil, exp.Sign, exp.Sqrt, exp.Exp, exp.Ln, exp.Lower, exp.Upper,
    exp.Year, exp.Quarter, exp.Month, exp.Day, exp.DayOfYear, exp.Hour, exp.Minute, exp.Second,
)  # fmt: skip
_BINARY_OPERATORS = (
    exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT,
    exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ, exp.And, exp.Or, exp.Is,
)  # fmt: skip

ALLOWED_ARGS: dict[type[exp.Expression], _Args] = {
    exp.Sum: _THIS,
    # big_int: the parser's mark that COUNT returns a BIGINT, as StarRocks COUNT does.
    exp.Count: {"this": None, "big_int": None},
    exp.Avg: _THIS,
    exp.Min: _THIS,
    exp.Max: _THIS,
    exp.RowNumber: {},
    exp.Rank: {},
    exp.DenseRank: {},
    exp.Ntile: _THIS,
    exp.PercentRank: {},
    exp.CumeDist: {},
    exp.Lag: {"this": None, "offset": None, "default": None},
    exp.Lead: {"this": None, "offset": None, "default": None},
    exp.FirstValue: _THIS,
    exp.LastValue: _THIS,
    **dict.fromkeys(_ONE_ARGUMENT_SCALARS, _THIS),
    exp.Pow: _BINARY,
    exp.Round: {"this": None, "decimals": None},
    exp.Substring: {"this": None, "start": None, "length": None},
    exp.Replace: {"this": None, "expression": None, "replacement": None},
    exp.Left: _BINARY,
    exp.Right: _BINARY,
    exp.Coalesce: {"this": None, "expressions": None},
    exp.Nullif: _BINARY,
    exp.If: {"this": None, "true": None, "false": None},
    exp.Case: {"this": None, "ifs": None, "default": None},
    exp.Column: {"this": None, "table": None, "db": None, "catalog": None},
    exp.Identifier: {"this": None, "quoted": None},
    exp.Literal: {"this": None, "is_string": None},
    exp.Boolean: _THIS,
    exp.Null: {},
    exp.Star: {},
    exp.Paren: _THIS,
    exp.Neg: _THIS,
    **dict.fromkeys(_BINARY_OPERATORS, _BINARY),
    exp.Not: _THIS,
    exp.In: {"this": None, "expressions": None},
    exp.Between: {"this": None, "low": None, "high": None},
    exp.Like: {"this": None, "expression": None, "negate": None},
    exp.Distinct: {"expressions": None},
    exp.Window: {
        "this": None,
        "partition_by": None,
        "order": None,
        "spec": None,
        "over": frozenset({"OVER"}),
    },
    exp.WindowSpec: {
        "kind": frozenset({"ROWS", "RANGE"}),
        "start": None,
        "start_side": _SIDES,
        "end": None,
        "end_side": _SIDES,
    },
    exp.Order: {"expressions": None},
    exp.Ordered: {"this": None, "desc": None, "nulls_first": None},
    exp.Filter: _BINARY,
    exp.Where: _THIS,
    exp.Cast: {"this": None, "to": None},
    exp.DataType: {"this": None, "expressions": None},
    exp.DataTypeParam: _THIS,
    exp.Agg: _THIS,
    exp.Anonymous: {"this": None, "expressions": None},
    Raw: _THIS,
}

# The nodes `_rewrite` replaces, and the arguments the rewrite reads; it refuses a node with
# any other argument rather than drop it.
REWRITTEN_ARGS: dict[type[exp.Expression], _Args] = {
    exp.ILike: {"this": None, "expression": None, "negate": None},
    exp.DateTrunc: {"unit": None, "this": None},
    exp.TimestampTrunc: {"unit": None, "this": None},
    exp.Trunc: {"this": None, "decimals": None},
    exp.Log: _BINARY,
    exp.Extract: _BINARY,
    exp.Length: _THIS,
    # safe: the default parser's mark on every ||, about coercing operands to strings, not
    # about NULLs; CONCAT is NULL when an operand is, as || is.
    exp.DPipe: {"this": None, "expression": None, "safe": None},
    exp.CurrentDate: {},
    exp.CurrentTimestamp: {},
    exp.Nvl2: {"this": None, "true": None, "false": None},
    exp.StartsWith: _BINARY,
    exp.EndsWith: _BINARY,
    **dict.fromkeys(
        (exp.Stddev, exp.StddevSamp, exp.StddevPop, exp.Variance, exp.VariancePop),
        _THIS,
    ),
    exp.ApproxDistinct: _THIS,
    exp.Cast: {"this": None, "to": None},
}

ALLOWED_NODES: tuple[type[exp.Expression], ...] = tuple(ALLOWED_ARGS)


def _declared(node: exp.Expression, table: dict[type[exp.Expression], _Args]) -> _Args | None:
    """The arguments `table` declares for `node`'s type, or None when it has no entry."""
    for kind in type(node).__mro__:
        if kind in table:
            return table[kind]
    return None


def _undeclared_argument(node: exp.Expression, declared: _Args) -> str | None:
    """The first argument `node` carries that `declared` does not allow, described."""
    for name, value in node.args.items():
        if value is None or value is False or value == [] or value == "":
            continue
        label = node.sql_name() if isinstance(node, exp.Func) else type(node).__name__
        if name not in declared:
            return f"{label} with {name}"
        values = declared[name]
        if values is not None and str(value).upper() not in values:
            return f"{label} with {name} {value}"
    return None


# Calls that `_rewrite` writes, which are therefore allowed as Anonymous nodes. A call the
# author wrote that sqlglot does not know is Anonymous too, and is refused.
_MADE = "phoenixai_made"

_CAST_TYPES = {
    exp.DataType.Type.VARCHAR: "VARCHAR",
    exp.DataType.Type.TEXT: "VARCHAR",
    exp.DataType.Type.INT: "INT",
    exp.DataType.Type.BIGINT: "BIGINT",
    exp.DataType.Type.DOUBLE: "DOUBLE",
    exp.DataType.Type.FLOAT: "DOUBLE",
    exp.DataType.Type.BOOLEAN: "BOOLEAN",
    exp.DataType.Type.DATE: "DATE",
    exp.DataType.Type.TIMESTAMP: "DATETIME",
    exp.DataType.Type.TIMESTAMPNTZ: "DATETIME",
    exp.DataType.Type.DATETIME: "DATETIME",
}

_EXTRACT_PARTS = {
    "YEAR": exp.Year,
    "QUARTER": exp.Quarter,
    "MONTH": exp.Month,
    "DAY": exp.Day,
    "DAYOFYEAR": exp.DayOfYear,
    "HOUR": exp.Hour,
    "MINUTE": exp.Minute,
    "SECOND": exp.Second,
}
# DATE_TRUNC units whose StarRocks truncation is the Ossie one. 'week' is left out: Ossie
# truncates to Monday, and this version does not translate it.
_DATE_TRUNC_UNITS = {"YEAR", "QUARTER", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND"}


def _call(name: str, *args: exp.Expression) -> exp.Anonymous:
    node = exp.Anonymous(this=name, expressions=list(args))
    node.meta[_MADE] = True
    return node


def _call_name(node: exp.Expression) -> str | None:
    return node.name.upper() if isinstance(node, exp.Anonymous) else None


def _rewrite(node: exp.Expression) -> exp.Expression:
    """One OSSIE_SQL_2026 node in a StarRocks form with the same meaning, where they differ."""
    name = _call_name(node)
    if name == "IFF" and len(node.expressions) == 3:
        return exp.If(this=node.expressions[0], true=node.expressions[1], false=node.expressions[2])
    if name == "ZEROIFNULL" and len(node.expressions) == 1:
        return exp.Coalesce(this=node.expressions[0], expressions=[exp.Literal.number(0)])
    if name == "NULLIFZERO" and len(node.expressions) == 1:
        return exp.Nullif(this=node.expressions[0], expression=exp.Literal.number(0))
    if type(node) in _RENAMED_AGGREGATES:
        return _aggregate(_RENAMED_AGGREGATES[type(node)], node)
    if isinstance(node, (exp.Like, exp.ILike)):
        _check_like_pattern(node)
    if isinstance(node, exp.ILike):
        # StarRocks has no ILIKE operator. NOT ILIKE is NOT LIKE of the lower-cased operands.
        return exp.Like(
            this=exp.Lower(this=node.this),
            expression=exp.Lower(this=node.expression),
            negate=node.args.get("negate"),
        )
    if isinstance(node, exp.Length):
        # StarRocks LENGTH counts bytes; CHAR_LENGTH counts characters, as Ossie's LENGTH.
        return _call("CHAR_LENGTH", node.this)
    if isinstance(node, exp.DPipe):
        # StarRocks reads || as OR by default; CONCAT is NULL when an argument is NULL.
        return _call("CONCAT", node.this, node.expression)
    if isinstance(node, exp.Nvl2):
        return exp.Case(
            ifs=[
                exp.If(
                    this=exp.Not(this=exp.Is(this=node.this, expression=exp.Null())),
                    true=node.args["true"],
                )
            ],
            default=node.args.get("false"),
        )
    if isinstance(node, exp.Log):
        # sqlglot reads LOG10(x) as LOG(10, x) too.
        if node.expression is None:
            raise Untranslatable("LOG with one argument")
        return _call("LOG", node.this, node.expression)
    if isinstance(node, exp.Trunc):
        decimals = node.args.get("decimals")
        if decimals is not None and not _numeric_literal(decimals):
            # TRUNC(d, 'month') truncates a date in some SQL dialects; StarRocks TRUNCATE is
            # numeric, and a number of digits that is not a literal is not on the allow-list.
            raise Untranslatable("TRUNC whose second argument is not a numeric literal")
        return _call("TRUNCATE", node.this, decimals or exp.Literal.number(0))
    if isinstance(node, exp.StartsWith):
        return _call("STARTS_WITH", node.this, node.expression)
    if isinstance(node, exp.EndsWith):
        return _call("ENDS_WITH", node.this, node.expression)
    if isinstance(node, exp.Extract):
        part = node.name.upper()
        if part not in _EXTRACT_PARTS:
            raise Untranslatable(f"EXTRACT({part} FROM ...)")
        return _EXTRACT_PARTS[part](this=node.expression)
    if isinstance(node, (exp.DateTrunc, exp.TimestampTrunc)):
        unit = node.text("unit").upper()
        if unit not in _DATE_TRUNC_UNITS:
            raise Untranslatable(f"DATE_TRUNC('{unit.lower()}', ...)")
        return _call("DATE_TRUNC", exp.Literal.string(unit.lower()), node.this)
    if isinstance(node, exp.CurrentDate):
        return _call("CURRENT_DATE")
    if isinstance(node, exp.CurrentTimestamp):
        return _call("CURRENT_TIMESTAMP")
    if isinstance(node, exp.Cast) and not isinstance(node, exp.TryCast):
        return exp.Cast(this=node.this, to=_cast_type(node.to))
    return node


def _numeric_literal(node: exp.Expression) -> bool:
    """A number written as a literal, such as 2 or -1."""
    if isinstance(node, exp.Neg):
        node = node.this
    return isinstance(node, exp.Literal) and not node.is_string


def _check_like_pattern(node: exp.Like | exp.ILike) -> None:
    """Refuse a pattern whose StarRocks meaning may differ from the Ossie one.

    Ossie defines only the `%` and `_` wildcards, so a backslash in a pattern is an ordinary
    character; StarRocks LIKE reads a backslash as an escape character. A string literal
    without a backslash means the same in both. Any other pattern (a column or an expression)
    may hold a backslash at run time, so its meaning is not guaranteed.
    """
    operator = "ILIKE" if isinstance(node, exp.ILike) else "LIKE"
    pattern = node.expression
    if not (isinstance(pattern, exp.Literal) and pattern.is_string):
        raise Untranslatable(
            f"{operator} with a pattern that is not a string literal: StarRocks reads a "
            "backslash in the pattern as an escape character, Ossie as an ordinary one"
        )
    if "\\" in pattern.this:
        raise Untranslatable(
            f"{operator} pattern with a backslash: StarRocks reads it as an escape "
            "character, Ossie as an ordinary one"
        )


def _rewrite_tree(tree: exp.Expression) -> exp.Expression:
    """`_rewrite` on every node, children first, so a rewrite sees rewritten arguments."""
    root = tree
    for node in reversed(list(tree.dfs())):
        declared = _declared(node, REWRITTEN_ARGS)
        problem = None if declared is None else _undeclared_argument(node, declared)
        if problem:
            raise Untranslatable(f"no StarRocks translation on the allow-list for {problem}")
        new = _rewrite(node)
        if new is not node:
            if node is root:
                root = new
            else:
                node.replace(new)
    return root


def _aggregate(name: str, node: exp.Expression) -> exp.Anonymous:
    argument = node.this
    if isinstance(argument, exp.Distinct):
        raise Untranslatable(f"{name}(DISTINCT ...)")
    call = _call(name, argument)
    call.meta["aggregate"] = True
    return call


def _cast_type(to: exp.DataType) -> exp.DataType:
    kind = to.this
    if kind == exp.DataType.Type.DECIMAL:
        if len(to.expressions) != 2:
            # Ossie leaves the precision of a bare DECIMAL unspecified; StarRocks fixes one.
            raise Untranslatable("CAST to DECIMAL without a precision and a scale")
        return to
    if kind not in _CAST_TYPES or to.expressions:
        raise Untranslatable(f"CAST to {to.sql()}")
    return exp.DataType.build(_CAST_TYPES[kind], dialect="starrocks")


def _outside_window(node: exp.Expression) -> bool:
    """An ORDER BY that is not a window's, such as WITHIN GROUP (ORDER BY ...)."""
    if isinstance(node, exp.Ordered):
        return not isinstance(node.parent, exp.Order)
    return isinstance(node, exp.Order) and not isinstance(node.parent, exp.Window)


def _range_with_offset(node: exp.Expression) -> bool:
    """A RANGE frame with a value offset, such as RANGE BETWEEN 3 PRECEDING AND CURRENT ROW,
    which StarRocks rejects: only UNBOUNDED and CURRENT ROW bound its RANGE frames."""
    if not isinstance(node, exp.WindowSpec) or str(node.args.get("kind")).upper() != "RANGE":
        return False
    bounds = (node.args.get("start"), node.args.get("end"))
    return any(
        bound is not None and str(bound).upper() not in ("UNBOUNDED", "CURRENT ROW")
        for bound in bounds
    )


def _distinct_window(node: exp.Expression) -> bool:
    """An aggregate over DISTINCT values computed as a window, such as
    COUNT(DISTINCT x) OVER (...), which this version does not translate."""
    if not isinstance(node, exp.Window):
        return False
    function = node.this.this if isinstance(node.this, exp.Filter) else node.this
    return isinstance(function.args.get("this"), exp.Distinct)


def _check(tree: exp.Expression) -> None:
    unsupported = set()
    for node in tree.walk():
        if isinstance(node, exp.Anonymous) and not node.meta.get(_MADE):
            unsupported.add(node.name.upper())
        elif isinstance(node, exp.TryCast):
            unsupported.add("TRY_CAST")
        elif not isinstance(node, ALLOWED_NODES):
            unsupported.add(node.sql_name() if isinstance(node, exp.Func) else type(node).__name__)
        elif problem := _undeclared_argument(node, _declared(node, ALLOWED_ARGS)):
            unsupported.add(problem)
        elif isinstance(node, exp.Filter) and not isinstance(node.this, _FILTERABLE):
            unsupported.add("FILTER on an aggregate other than SUM, COUNT, AVG, MIN, MAX")
        elif _outside_window(node):
            unsupported.add("ORDER BY outside a window")
        elif (
            isinstance(node, exp.Count)
            and isinstance(node.this, exp.Distinct)
            and len(node.this.expressions) != 1
        ):
            unsupported.add("COUNT(DISTINCT) of several arguments")
        elif isinstance(node, _WINDOW_FUNCTIONS) and not isinstance(node.parent, exp.Window):
            unsupported.add(f"{node.sql_name()} without OVER")
        elif _range_with_offset(node):
            unsupported.add("RANGE frame with an offset")
        elif _distinct_window(node):
            unsupported.add("DISTINCT in a window aggregate")
    if unsupported:
        raise Untranslatable(
            "no StarRocks translation on the allow-list for " + ", ".join(sorted(unsupported))
        )


@dataclass
class Expression:
    """One parsed expression: the text it came from, its dialect, and its tree.

    Every node of the tree carries a number (`oid`) that a rendering names it by; `render`
    replaces those nodes with given StarRocks text.
    """

    text: str
    dialect: str
    tree: exp.Expression
    _tokens: list = field(default_factory=list, repr=False)

    @property
    def verbatim(self) -> bool:
        return self.dialect == STARROCKS

    def nodes(self):
        return self.tree.walk()

    def render(
        self,
        node: exp.Expression | None = None,
        replacements: dict[int, str] | None = None,
        identify: bool = True,
    ) -> str:
        """`node` (the whole tree by default) as StarRocks SQL, with the nodes numbered in
        `replacements` replaced by their text."""
        node = self.tree if node is None else node
        replacements = replacements or {}
        if self.verbatim:
            return self._splice(node, replacements)
        copy = node.copy()
        if replacements:
            copy = copy.transform(
                lambda n: Raw(this=replacements[oid(n)]) if oid(n) in replacements else n,
                copy=False,
            )
        return copy.sql(dialect=_StarRocksSql, identify=identify)

    def written(self, node: exp.Expression) -> str:
        """`node` as the author wrote it, for descriptions."""
        if self.verbatim:
            start, end = self._span(node)
            return self.text[start:end]
        return self.render(node, identify=False)

    # -- spans of a verbatim STARROCKS text -------------------------------------------------

    def _splice(self, node: exp.Expression, replacements: dict[int, str]) -> str:
        start, end = self._span(node)
        inside = []
        for candidate in node.walk():
            if oid(candidate) in replacements:
                inside.append((*self._span(candidate), replacements[oid(candidate)]))
        inside.sort()
        out, cursor = [], start
        for begin, finish, text in inside:
            if begin < cursor:
                continue  # inside a node that is already replaced
            out.append(self.text[cursor:begin])
            out.append(text)
            cursor = finish
        out.append(self.text[cursor:end])
        return "".join(out)

    def _span(self, node: exp.Expression) -> tuple[int, int]:
        if node is self.tree:
            return 0, len(self.text)
        if isinstance(node, exp.Column):
            parts = [part for part in node.parts if "start" in part.meta]
            if len(parts) != len(node.parts):
                raise Untranslatable(f"cannot locate '{node.sql()}' in the text")
            return parts[0].meta["start"], parts[-1].meta["end"] + 1
        if isinstance(node, exp.Filter):
            # The aggregate and its FILTER (WHERE ...) clause.
            start, end = self._span(node.this)
            return start, self._closing_paren(end)
        if "start" in node.meta:
            start = node.meta["start"]
            return start, self._closing_paren(start)
        raise Untranslatable(f"cannot locate '{node.sql()}' in the text")

    def _closing_paren(self, start: int) -> int:
        """The end of the first parenthesized group that opens at or after `start`."""
        depth = 0
        for token in self._tokens:
            if token.start < start:
                continue
            if token.token_type == TokenType.L_PAREN:
                depth += 1
            elif token.token_type == TokenType.R_PAREN:
                depth -= 1
                if depth == 0:
                    return token.end + 1
        raise Untranslatable("unbalanced parentheses")


_COUNTER = count()


def oid(node: exp.Expression) -> int:
    return node.meta.get("oid", -1)


def _number(tree: exp.Expression) -> exp.Expression:
    for node in tree.walk():
        node.meta["oid"] = next(_COUNTER)
    return tree


def _parse_one(text: str, read) -> exp.Expression:
    try:
        tree = sqlglot.parse_one(text, read=read)
    except (ParseError, TokenError) as error:
        raise Untranslatable(f"cannot parse {text!r}: {error}") from error
    if tree is None or isinstance(tree, (exp.Alias, exp.Query, exp.Command)):
        raise Untranslatable(f"{text!r} is not one expression")
    return tree


def read_portable(text: str, dialect: str = OSSIE) -> Expression:
    """Read an OSSIE_SQL_2026 (or ANSI_SQL) text and translate it into StarRocks forms."""
    tree = _rewrite_tree(_parse_one(text, _OssieParse))
    _check(tree)
    return Expression(text=text, dialect=dialect, tree=_number(tree))


def read_starrocks(text: str) -> Expression:
    """Read a STARROCKS text, which the DDL keeps as written."""
    tree = _parse_one(text, "starrocks")
    tokens = StarRocks().tokenize(text)
    if any(token.token_type == TokenType.SEMICOLON for token in tokens):
        # Embedded in a SELECT item, a statement separator would end the generated statement.
        raise Untranslatable("it contains a statement separator (;)")
    if tokens and text[tokens[-1].end + 1 :].strip():
        # A trailing line comment would swallow what the DDL writes after the expression (its
        # alias, a closing parenthesis): end the text with a newline, which ends the comment.
        text += "\n"
    expression = Expression(text=text, dialect=STARROCKS, tree=_number(tree), _tokens=tokens)
    # The converter splices or quotes a STARROCKS text only at its column references, its
    # aggregates (with their FILTER clauses) and its AGG calls, never at a window, which it
    # keeps whole. sqlglot builds some calls without a text position (MAX_BY as ArgMax,
    # STRING_AGG and GROUP_CONCAT as GroupConcat); such a text cannot be kept as written, so it
    # is not read, and the next form of the expression is used.
    for node in tree.walk():
        if node is not tree and (
            isinstance(node, (exp.Column, exp.Agg, exp.Filter)) or is_aggregate(node)
        ):
            expression._span(node)
    return expression


# -- the shape of an expression, as the binder reads it ---------------------------------------

_STARROCKS_AGGREGATES = frozenset(
    {
        "ANY_VALUE", "APPROX_COUNT_DISTINCT", "APPROX_TOP_K", "ARRAY_AGG", "AVG",
        "BITMAP_AGG", "BITMAP_UNION", "BITMAP_UNION_COUNT", "BITMAP_UNION_INT", "BOOL_OR",
        "CORR", "COUNT", "COUNT_IF", "COVAR_POP", "COVAR_SAMP", "GROUP_CONCAT",
        "HLL_RAW_AGG", "HLL_UNION", "HLL_UNION_AGG", "MAX", "MAX_BY", "MIN", "MIN_BY",
        "MULTI_DISTINCT_COUNT", "MULTI_DISTINCT_SUM", "NDV", "PERCENTILE_APPROX",
        "PERCENTILE_CONT", "PERCENTILE_DISC", "PERCENTILE_UNION", "RETENTION", "STD",
        "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "STRING_AGG", "SUM", "VAR_POP", "VAR_SAMP",
        "VARIANCE", "VARIANCE_POP", "VARIANCE_SAMP", "WINDOW_FUNNEL",
    }
)  # fmt: skip


def is_aggregate(node: exp.Expression) -> bool:
    """An aggregate call: a leaf that a metric evaluates over the rows of one dataset.

    AGG is not one: it evaluates a measure that is defined elsewhere.
    """
    if isinstance(node, exp.Agg):
        return False
    if isinstance(node, exp.Anonymous):
        return bool(node.meta.get("aggregate")) or (
            not node.meta.get(_MADE) and node.name.upper() in _STARROCKS_AGGREGATES
        )
    return isinstance(node, exp.AggFunc)
