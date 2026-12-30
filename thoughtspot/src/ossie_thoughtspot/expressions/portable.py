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
"""A portable OSSIE_SQL_2026 expression, lowered to a ThoughtSpot formula.

This replaces matching one outer call by name. `core-spec/grammar/OssieExpression.g4`
defines the dialect -- operator precedence, `CASE`, `CAST`, `EXTRACT`, `POSITION`,
`FILTER`, `WITHIN GROUP`, `OVER`, typed literals -- and sqlglot reads it, so the
shape of an expression is no longer this package's problem. What remains is
deciding which shapes it may lower, and to what.

**sqlglot parses; it does not validate.** It accepts invalid expressions from
`ossie/compliance/expressions/invalid.txt`: `a b` becomes `a AS b`,
`SELECT a FROM t` parses whole, `ARRAY[1, 2]` becomes a constructor. So what is
lowered here is an explicit allowlist of node types, and anything outside it is
refused. An allowlist also fails safe for a node type sqlglot adds later, which
a denylist would silently admit.

A few spellings the specification excludes survive parsing because sqlglot
normalises them into something legal: `x::int` and `CAST(x AS INT)` produce the
same tree. Those are caught before parsing, by `_refuse_on_sight`.

The catalog decides the output. Every construct is looked up in `CATALOG` and
rendered through `emit_direct` or `emit_passthrough`, so this module adds no
second opinion about what ThoughtSpot spells how -- which is what let `nullif`
and `isnotnull` ship. A construct the catalog does not carry is refused, never
guessed.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Callable

import sqlglot
from sqlglot import expressions as exp
from sqlglot import parser as sqlglot_parser
from sqlglot.dialects.dialect import Dialect
from sqlglot.tokens import TokenType

from .. import identifiers
from ..issues import IssueLog, Severity
from ._types import Classification, Construct, Variant
from .catalog import CATALOG
from .emit import emit_direct, emit_passthrough, emit_unmappable

Resolver = Callable[[str], tuple[str, str] | None]

#: Surface spellings the specification excludes that sqlglot silently accepts by
#: rewriting them into a legal tree. Checked against the source text, because
#: after parsing the evidence is gone: `x::int` and `CAST(x AS INT)` are the
#: same `Cast` node. Each is a line of `invalid.txt`.
_REFUSE_ON_SIGHT = (
    (re.compile(r"::"), "the :: cast spelling; write CAST(x AS type)"),
    (re.compile(r"(?<![:\w]):[A-Za-z_]\w*"), "a named parameter placeholder"),
    (re.compile(r"@[A-Za-z_]\w*"), "a session-variable placeholder"),
    (re.compile(r"\?"), "a positional parameter placeholder"),
    (re.compile(r"\bARRAY\s*\["), "an array constructor"),
    (re.compile(r"\{"), "a struct or map literal"),
    (re.compile(r"\bINTERVAL\b", re.IGNORECASE), "an INTERVAL literal"),
    (re.compile(r"\bESCAPE\b", re.IGNORECASE), "a LIKE ... ESCAPE clause"),
    (re.compile(r"\bSELECT\b", re.IGNORECASE), "a SELECT statement, not an expression"),
    # NOT makes a boolean expression, which an arithmetic or concatenation
    # operand does not take unparenthesized. Read from the text because sqlglot
    # drops a unary plus: `+ NOT a` parses as `NOT a`.
    (re.compile(r"(?:[-+*/%]|\|\|)\s*NOT\b", re.IGNORECASE),
     "an unparenthesized NOT as an arithmetic or concatenation operand"),
)

#: sqlglot node -> the catalog key naming the same construct. Operators are
#: catalog rows like any function, so precedence is sqlglot's problem and
#: spelling is the catalog's.
_BINARY_OPS: dict[type, str] = {
    exp.Add: "+",
    exp.Sub: "-",
    exp.Mul: "*",
    exp.Div: "/",
    exp.Mod: "%",
    exp.EQ: "=",
    exp.NEQ: "!=",
    exp.GT: ">",
    exp.GTE: ">=",
    exp.LT: "<",
    exp.LTE: "<=",
}

_NULLARY: dict[type, str] = {
    exp.CurrentDate: "CURRENT_DATE or CURRENT_DATE()",
    exp.CurrentTime: "CURRENT_TIME or CURRENT_TIME()",
    exp.CurrentTimestamp: "CURRENT_TIMESTAMP or CURRENT_TIMESTAMP()",
}


#: The catalog call rows a parsed call may be lowered through. Parsing makes
#: every row reachable by name and arity, and most are not safe to reach that
#: way: dozens of templates are worked examples rather than substitutable
#: templates (`NTILE(4) OVER (...)`, `TO_CHAR({0}, 'YYYY-MM')`,
#: `first_value ( sum ( [m] ) ...`) or prose ("see the table below"), and
#: others differ from SQL on NULL (`SIGN` gives 0 where SQL gives NULL) or on
#: a degenerate input (`LOG` divides with `safe_divide`, so base 1 gives 0).
#: Opening the whole catalog emitted all of those as formulas.
#:
#: So a row is listed here only once its template has been checked to be
#: substitutable and its NULL behaviour to match. The first eighteen are rows
#: the single-call matcher reached before this module existed (YEAR, the
#: nineteenth, is now read with the other date parts in `_lower_function`).
#: The rest:
#:
#: - COALESCE: nested `ifnull` returns the first non-null argument, exactly.
#: - NULLIF(a, b): `if ( a = b ) then null else a`. A NULL on either side makes
#:   the condition not true, so `a` is returned, which is SQL's answer in each
#:   case. The same pattern as NULLIFZERO, and the faithful denominator guard
#:   (`safe_divide` is not: it returns 0).
#: - NVL2: `if ( not ( isnull ( a ) ) ) then b else c`, NULL tested exactly.
_VETTED_CALLS = frozenset({
    "SUM(expr)", "COUNT(expr)", "AVG(expr)", "MIN(expr)", "MAX(expr)",
    "STDDEV(expr)", "STDDEV_POP(expr)", "STDDEV_SAMP(expr)",
    "VARIANCE(expr)", "VAR_POP(expr)", "VAR_SAMP(expr)", "MEDIAN(expr)",
    "APPROX_COUNT_DISTINCT(expr)",
    "LOWER(str)", "UPPER(str)", "ABS(x)",
    "ZEROIFNULL(expr)", "NULLIFZERO(expr)",
    "COALESCE(expr1, expr2, ...)", "NULLIF(expr1, expr2)",
    "NVL2(expr, not_null_result, null_result)",
})

#: Nodes whose rendering is already delimited, so embedding it in an operator
#: or a template cannot regroup it. Everything else is parenthesised as an
#: operand: a catalog template may expand into a conditional or arithmetic
#: (`if ( {0} = 0 ) then null else {0}`), and `and`, `or` and `between` share
#: a keyword, so relying on ThoughtSpot's precedence to agree with SQL's is a
#: guess this module does not make.
_SELF_DELIMITED = (exp.Column, exp.Literal, exp.Null, exp.Boolean, exp.Paren, exp.Case,
                   exp.Agg, exp.Pi, *_NULLARY)

#: PI() at the full precision of a double: these 16 digits read back as the
#: same double the warehouses' own PI() returns. Not a pass-through: BigQuery
#: has no PI(). The same value as the catalog's PI() row.
_PI = "3.141592653589793"


#: sqlglot's names for calls it parses into its own node types, where they
#: differ from the specification's. Without this the call matches no row.
_SPEC_CALL_NAMES = {"VARIANCE_POP": "VAR_POP", "APPROX_DISTINCT": "APPROX_COUNT_DISTINCT"}


def _catalog_key_for_call(name: str, arity: int) -> str | None:
    """The catalog key for a call of `name` with `arity` arguments.

    Keys are written as the specification writes them -- `SUM(expr)`,
    `ROUND(x, d)`, `COALESCE(expr1, expr2, ...)` -- so the name and the declared
    arity come from the key itself rather than a second table that could drift
    from it.
    """
    upper = name.upper()
    for key, construct in CATALOG.items():
        if key not in _VETTED_CALLS:
            continue
        match = re.match(r"^([A-Za-z_]\w*)\s*\((.*)\)\s*$", key)
        if match is None or match.group(1).upper() != upper:
            continue
        inner = match.group(2).strip()
        declared = [] if not inner else [a.strip() for a in inner.split(",")]
        if construct.variadic is not None:
            minimum = len([a for a in declared if a != "..."])
            if arity >= minimum:
                return key
        elif len(declared) == arity:
            return key
    return None


#: For each node type lowered by its own rule, the slots that rule reads.
#: sqlglot keeps an argument the specification does not have in a slot of its
#: own (`FLOOR(x, 2)` in `decimals`, `LEFT(s, 2, 3)`, `BETWEEN SYMMETRIC`), and
#: a rule that reads only `this` would drop it silently. Any other slot that is
#: set refuses the node. An allowlist, so a slot sqlglot adds later is refused
#: rather than dropped.
_READ_SLOTS: dict[type, frozenset[str]] = {
    **{t: frozenset({"this"}) for t in (
        exp.Floor, exp.Ceil, exp.Sqrt, exp.Ln, exp.Length, exp.Lower, exp.Upper,
        exp.Abs, exp.Year, exp.Quarter, exp.Month, exp.Day, exp.DayOfYear, exp.Hour,
        exp.Minute, exp.Second)},
    **{t: frozenset({"this", "expression"}) for t in (
        exp.Pow, exp.Left, exp.Right, exp.Contains, exp.StartsWith, exp.EndsWith,
        exp.Extract)},
    exp.Between: frozenset({"this", "low", "high"}),
    exp.Trim: frozenset({"this", "position", "expression"}),
    exp.Replace: frozenset({"this", "expression", "replacement"}),
    exp.Substring: frozenset({"this", "start", "length"}),
    exp.If: frozenset({"this", "true", "false"}),
    exp.Round: frozenset({"this", "decimals"}),
    exp.Cast: frozenset({"this", "to"}),
    exp.TryCast: frozenset({"this", "to", "safe"}),
    exp.WithinGroup: frozenset({"this", "expression"}),
    exp.PercentileCont: frozenset({"this"}),
    exp.PercentileDisc: frozenset({"this"}),
    exp.StrPosition: frozenset({"this", "substr"}),
    exp.Window: frozenset({"this", "partition_by", "order", "spec", "over"}),
    exp.WindowSpec: frozenset({"kind", "start", "start_side", "end", "end_side"}),
    exp.DateTrunc: frozenset({"this", "unit"}),
    exp.DateDiff: frozenset({"this", "expression", "unit"}),
    exp.DateAdd: frozenset({"this", "expression", "unit"}),
    exp.In: frozenset({"this", "expressions"}),
}

#: Argument slots that are not value expressions and must never be lowered as
#: one. `Cast.to` is a DataType, `Extract.this` is a part name (`YEAR`), and the
#: rest are sqlglot's own rendering flags.
_NON_VALUE_ARGS = frozenset(
    {"to", "truncate", "casts_non_integer_decimals", "negative_decimals_are_zero",
     "is_nvl", "is_null", "format", "safe", "action", "default", "unit"}
)


def _func_operands(node: exp.Func) -> list[exp.Expression]:
    """A function's value operands, in the order the specification writes them.

    sqlglot stores them as named fields rather than one list -- `Round` keeps
    `this` and `decimals`, `Coalesce` keeps `this` and `expressions` -- so a
    reader of `node.expressions` alone sees ROUND as single-argument and matches
    the wrong catalog row. `arg_types` preserves declaration order.
    """
    operands: list[exp.Expression] = []
    for name in type(node).arg_types:
        if name in _NON_VALUE_ARGS:
            continue
        value = node.args.get(name)
        if isinstance(value, list):
            operands.extend(v for v in value if isinstance(v, exp.Expression))
        elif isinstance(value, exp.Expression):
            operands.append(value)
    return operands


class _Refused(Exception):
    """A construct this module will not lower. Carries the reason for the log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Unresolved(Exception):
    """A reference that names nothing in the expression's namespace.

    Distinct from `_Refused`: the construct is supported and the name is the
    problem, so it keeps its own diagnostic code, `TS-EXPR-ANSI-UNRESOLVED`.
    """

    def __init__(self, reference: str) -> None:
        super().__init__(reference)
        self.reference = reference


def _reference_part(identifier: exp.Identifier) -> str:
    """An identifier as the resolvers read it: quoted names keep their quotes.

    The quotes carry meaning. `_identifier_matches` folds an unquoted name to
    upper case and compares a quoted one exactly, so stripping them would let
    `"amount"` resolve to a column named `AMOUNT`.
    """
    name = identifier.name
    if identifier.args.get("quoted"):
        return '"' + name.replace('"', '""') + '"'
    return name


def _string_literal(value: str) -> str:
    """A string literal as ThoughtSpot reads it.

    One holding a single quote is written double-quoted (`"O'Brien"`), as this
    repository's other translators do; one holding both quote kinds or a
    backslash has no probed spelling and is refused.
    """
    if "\\" in value:
        raise _Refused("a string literal holding a backslash has no verified spelling")
    if "'" not in value:
        return f"'{value}'"
    if '"' in value:
        raise _Refused("a string literal holding both quote kinds has no verified spelling")
    return f'"{value}"'


def _number_literal(text: str) -> str:
    """A numeric literal in plain decimal notation.

    The specification admits `1.5e-3`, `.5` and `10.`; ThoughtSpot is not known
    to read the first and last, and plain notation means the same number.
    """
    try:
        rendered = format(Decimal(text), "f")
    except ArithmeticError:
        raise _Refused(f"numeric literal {text!r} is not a number")
    return rendered


def _render(key: str, args: list[str], log: IssueLog, *, object_ref: str) -> str:
    construct = CATALOG[key]
    if construct.classification is Classification.DIRECT:
        try:
            return emit_direct(construct, args)
        except ValueError as mismatch:
            # The catalog declares the arity; a disagreement is a construct this
            # module cannot render, not an internal error to propagate.
            raise _Refused(str(mismatch)) from mismatch
    if construct.classification is Classification.PASSTHROUGH:
        rendered = emit_passthrough(construct, args, log, object_ref=object_ref)
        if rendered is None:
            raise _Refused(f"{key} has no pass-through rendering for these arguments")
        return rendered
    emit_unmappable(construct, log, object_ref=object_ref)
    raise _Refused(f"{key} is unmappable")


def _lower_round(node, recur, log: IssueLog, *, object_ref: str) -> str:
    """`ROUND(x, d)` -> `round ( x , 10^-d )`, never `round ( x , d )`.

    ThoughtSpot's second argument is a rounding INCREMENT, not a count of
    decimal places. The two spellings differ silently and badly: on 1234.5678,
    `round ( x , 0.01 )` is 1234.57 while `round ( x , 2 )` is 1234, the nearest
    multiple of two, and `round ( x , 0 )` is NULL. Live-probed se-thoughtspot
    2026-10-06.

    The catalog row carries `round ( {0} , {1} )`, which copies the count
    across. A template cannot compute `10^-d`, so the conversion happens here
    and the row is not used for the two-argument form. A non-literal `d` cannot
    be converted at all and is refused rather than passed through.
    """
    value = recur(node.this)
    decimals = node.args.get("decimals")
    if decimals is None:
        # One-argument ROUND is round-to-integer in both languages, and
        # ThoughtSpot's `round ( x )` does exactly that. The catalog carries
        # only the two-argument row, so this is rendered directly.
        return f"round ( {value} )"
    # A negative count parses as Neg(Literal), not a Literal: ROUND(x, -2)
    # rounds to hundreds, which is increment 100.
    sign = 1
    if isinstance(decimals, exp.Neg):
        sign, decimals = -1, decimals.this
    if not (isinstance(decimals, exp.Literal) and not decimals.is_string):
        raise _Refused(
            "ROUND with a non-literal digit count cannot be converted to a "
            "ThoughtSpot rounding increment"
        )
    try:
        digits = sign * int(decimals.this)
    except (TypeError, ValueError):
        raise _Refused(f"ROUND digit count {decimals.this!r} is not an integer")
    increment = Decimal(10) ** -digits
    rendered = format(increment, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return f"round ( {value} , {rendered} )"


#: `x % y` over operands that may be non-integer: the warehouse's own MOD.
_MOD_PASSTHROUGH = Construct(
    "MOD(x, y) over a non-integer operand", Classification.PASSTHROUGH,
    template="MOD({0}, {1})", variant=Variant.DOUBLE,
)


def _is_integer_literal(node: exp.Expression) -> bool:
    if isinstance(node, exp.Neg):
        node = node.this
    return isinstance(node, exp.Literal) and not node.is_string and node.this.isdigit()


def _lower_mod(node, operand, log: IssueLog, *, object_ref: str) -> str:
    """`x % y` and `MOD(x, y)`: native `mod ( )` only where it is safe.

    ThoughtSpot's `mod` takes the dividend's sign, as SQL does, but accepts
    INT64 only: a DOUBLE operand is rejected at import (live-probed on a
    cluster). Column types are not visible here, so:

    - both operands integer literals: native `mod`;
    - either operand aggregated: native `mod`, because a row-level
      `sql_double_op` cannot wrap an aggregate;
    - otherwise the warehouse's own MOD through `sql_double_op`, exact for an
      integer or decimal operand. BigQuery's MOD has no floating-point form, so
      a floating-point operand fails there at query time rather than give a
      number.

    The catalog's `%` and `MOD(x, y)` rows give `mod ( )` unconditionally, so
    they are not used here, as with ROUND.
    """
    left, right = node.this, node.expression
    args = [operand(left), operand(right)]
    if (all(_is_integer_literal(side) for side in (left, right))
            or any(side.find(exp.AggFunc) is not None for side in (left, right))):
        return f"mod ( {args[0]} , {args[1]} )"
    return emit_passthrough(_MOD_PASSTHROUGH, args, log, object_ref=object_ref)


def _part_name(node: exp.Expression) -> str | None:
    """A date part written as a bare word (`day`) or a string (`'day'`)."""
    if isinstance(node, exp.Column) and len(node.parts) == 1 and not node.this.args.get("quoted"):
        return node.name.upper()
    if isinstance(node, exp.Literal) and node.is_string:
        return node.this.upper()
    if isinstance(node, exp.Var):
        return node.name.upper()
    return None


#: The date parts the specification names. A part is read only in full:
#: sqlglot expands `m` to MINUTE and `y` to YEAR, which SQL Server reads as
#: month and day of year.
_SPEC_PARTS = frozenset({
    "YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "DAYOFWEEK", "DAYOFYEAR",
    "HOUR", "MINUTE", "SECOND", "MILLISECOND",
})


def _part_first(node_type: type, name: str):
    """A builder for `NAME(part, x, y)`, the specification's argument order.

    sqlglot's default reader builds DATEDIFF and DATEADD in another order: it
    reads `DATEDIFF(day, d, e)` with `day` as a column and the end date as the
    unit, upper-casing its name. Lowered as parsed, the dates would swap
    silently. Its Snowflake reader gets the order right but also decodes
    backslash escapes in strings, which the specification's ANSI strings do
    not have, so only these functions, and DATE_TRUNC (`_build_date_trunc`),
    are read differently.
    """
    def build(args):
        if len(args) == 3:
            part = _part_name(args[0])
            if part in _SPEC_PARTS:
                return node_type(this=args[2], expression=args[1], unit=exp.var(part))
        return exp.Anonymous(this=name, expressions=args)
    return build


def _parse_between_predicate(parser, this):
    # Parse a value first. SQLGlot otherwise consumes the column in
    # "BETWEEN asymmetric + 1 AND 5" as a modifier and drops the reference.
    low = parser._parse_bitwise()
    symmetric = None
    if (isinstance(low, exp.Column) and not low.table and not low.this.quoted
            and low.name.upper() in {"SYMMETRIC", "ASYMMETRIC"}
            and parser._curr.token_type != TokenType.AND):
        # Preserve an actual modifier for the unsupported-argument diagnostic.
        symmetric = low.name.upper() == "SYMMETRIC"
        low = parser._parse_bitwise()
    # SQLGlot can supply a missing AND. Require it at the bound itself.
    if not parser._match(TokenType.AND):
        raise sqlglot.errors.ParseError("BETWEEN needs AND between its bounds")
    return parser.expression(exp.Between(
        this=this, low=low, high=parser._parse_bitwise(), symmetric=symmetric,
    ))


def _build_date_trunc(args):
    """`DATE_TRUNC(part, d)`, the part named in full and written first.

    sqlglot's builder reads `DATE_TRUNC(d, 'month')` as a truncation of the
    string to the part `d`, and expands `'y'` to YEAR. Anything but the
    specification's form is left unparsed, and so refused.
    """
    if len(args) == 2 and _part_name(args[0]) in _SPEC_PARTS:
        return exp.DateTrunc(this=args[1], unit=exp.Literal.string(_part_name(args[0])))
    return exp.Anonymous(this="DATE_TRUNC", expressions=args)


def _check_decimal_parameters(tokens, i: int) -> None:
    """Check NUMBER (COMMA NUMBER)? before SQLGlot can discard a second number."""
    for parameter in range(2):
        # SQLGlot splits .5 into DOT and NUMBER, but .5.3 into DOT and NUMBER("5.3").
        if i + 1 < len(tokens) and tokens[i].token_type == TokenType.DOT:
            if tokens[i].end + 1 != tokens[i + 1].start or "." in tokens[i + 1].text:
                raise sqlglot.errors.ParseError("invalid fractional type parameter")
            i += 1
        if i >= len(tokens) or tokens[i].token_type != TokenType.NUMBER:
            raise sqlglot.errors.ParseError("expected a numeric type parameter")
        i += 1
        if i < len(tokens) and tokens[i].token_type == TokenType.R_PAREN:
            return
        if parameter or i >= len(tokens) or tokens[i].token_type != TokenType.COMMA:
            raise sqlglot.errors.ParseError("expected a comma or closing parenthesis")
        i += 1


def _check_source_tokens(tokens) -> None:
    """Reject missing syntax that SQLGlot fills in or drops from the tree."""
    depth = 0
    # Each nested CASE tracks whether its current WHEN still needs THEN.
    pending_then: list[bool] = []
    for i, token in enumerate(tokens):
        kind = token.token_type
        if kind == TokenType.L_PAREN:
            depth += 1
            if i >= 2 and tokens[i - 2].token_type == TokenType.ALIAS:
                # Use the same aliases for bare and quoted type names.
                type_name = tokens[i - 1].text.upper()
                if _OssieSql.tokenizer_class.KEYWORDS.get(type_name) == TokenType.DECIMAL:
                    _check_decimal_parameters(tokens, i + 1)
        elif kind == TokenType.R_PAREN:
            depth -= 1
            if depth < 0:
                raise sqlglot.errors.ParseError("unexpected closing parenthesis")
        elif kind == TokenType.CASE:
            pending_then.append(False)
        elif pending_then and kind in (TokenType.WHEN, TokenType.END, TokenType.ELSE):
            if pending_then[-1]:
                raise sqlglot.errors.ParseError("WHEN needs THEN")
            if kind == TokenType.END:
                pending_then.pop()
            elif kind == TokenType.WHEN:
                pending_then[-1] = True
        elif pending_then and kind == TokenType.THEN:
            pending_then[-1] = False
        elif kind == TokenType.FILTER and i and i + 2 < len(tokens):
            # A postfix FILTER follows the aggregate's closing parenthesis.
            if (
                tokens[i - 1].token_type == TokenType.R_PAREN
                and tokens[i + 1].token_type == TokenType.L_PAREN
                and tokens[i + 2].token_type != TokenType.WHERE
            ):
                raise sqlglot.errors.ParseError("FILTER needs WHERE")
    if depth:
        raise sqlglot.errors.ParseError("missing closing parenthesis")


class _OssieSql(Dialect):
    """sqlglot's default reader, with DATEDIFF, DATEADD and DATE_TRUNC read in
    the specification's order, and BigQuery's part-last DATE_DIFF and DATE_ADD
    left unparsed."""

    # NULL sorts as the largest value, as the specification says: last for ASC
    # and first for DESC unless NULLS FIRST or NULLS LAST says otherwise.
    NULL_ORDERING = "nulls_are_large"

    class Parser(sqlglot_parser.Parser):
        def _parse_window_spec(self):
            # SQLGlot calls this once per bound. Its AST loses the distinction
            # between a single bound and a BETWEEN with a missing end.
            between = self._prev.token_type == TokenType.BETWEEN
            if self._curr.token_type == TokenType.BETWEEN:
                raise _Refused("unexpected BETWEEN before a bound")
            bound = super()._parse_window_spec()
            if bound["value"] is None:
                raise _Refused("expected a bound")
            if between != (self._curr.token_type == TokenType.AND):
                raise _Refused("BETWEEN and AND must appear together")
            return bound

        def _parse_paren(self) -> exp.Expression | None:
            # SQLGlot also inserts Paren nodes around IS predicates.
            # Only parentheses present in the input allow another comparison.
            node = super()._parse_paren()
            if isinstance(node, exp.Paren):
                node.meta["explicit_parentheses"] = True
            return node

        def _parse_partition_by(self):
            # An absent clause is valid. SQLGlot also returns [] for an empty one.
            present = self._curr.token_type == TokenType.PARTITION_BY
            keys = super()._parse_partition_by()
            if present and not keys:
                raise sqlglot.errors.ParseError("PARTITION BY needs a key")
            return keys

        FUNCTIONS = {
            **sqlglot_parser.Parser.FUNCTIONS,
            "DATEDIFF": _part_first(exp.DateDiff, "DATEDIFF"),
            "DATEADD": _part_first(exp.DateAdd, "DATEADD"),
            "DATE_TRUNC": _build_date_trunc,
            # Not the specification's functions, and part-last: BigQuery's
            # DATE_DIFF(d, e, WEEK) counts Sunday weeks. Left unparsed.
            "DATE_DIFF": lambda args: exp.Anonymous(this="DATE_DIFF", expressions=args),
            "DATE_ADD": lambda args: exp.Anonymous(this="DATE_ADD", expressions=args),
        }
        RANGE_PARSERS = {
            **sqlglot_parser.Parser.RANGE_PARSERS,
            TokenType.BETWEEN: _parse_between_predicate,
        }

        def parse(self, raw_tokens, sql):
            _check_source_tokens(raw_tokens)
            return super().parse(raw_tokens, sql)


def _check_predicate_operands(tree: exp.Expression) -> None:
    """The grammar requires a valueExpr on each side and in each IN list slot."""
    for predicate in tree.find_all(exp.Predicate):
        for value in predicate.iter_expressions():
            if isinstance(value, exp.Paren) and not value.meta.get("explicit_parentheses"):
                value = value.this
            if isinstance(value, (exp.Predicate, exp.Not, exp.Connector)):
                raise _Refused("parenthesize a boolean expression used as a predicate operand")


def _row_level(*nodes: exp.Expression | None) -> None:
    """Refuse an aggregate inside a row-level pass-through.

    `sql_*_op` evaluates per row, so it cannot wrap an aggregate; the
    aggregate pass-throughs take the aggregate in their own template.
    """
    if any(n is not None and n.find(exp.AggFunc) is not None for n in nodes):
        raise _Refused("an aggregate inside a row-level warehouse pass-through")


def _passthrough(template: str, variant: Variant, args: list[str], log: IssueLog, *,
                 object_ref: str, exemplars: tuple[str, ...] = ()) -> str:
    construct = Construct(template, Classification.PASSTHROUGH, template=template,
                          variant=variant, exemplar_literals=exemplars)
    return emit_passthrough(construct, args, log, object_ref=object_ref)


#: A date part read with EXTRACT, DATE_PART or its own function, and the native
#: function for it. DAYOFWEEK is the ISO day number in the specification, Monday 1
#: to Sunday 7, which `day_number_of_week` is on every warehouse: it compiles
#: to fixed arithmetic, not to the warehouse's week setting. Only the part is
#: read so: a bare DAYOFWEEK() function is not in the specification, and
#: Snowflake's numbers Sunday 0. WEEK is absent: the specification does not
#: yet say how weeks are numbered.
_DATE_PART_FUNCTIONS = {
    "YEAR": "year", "QUARTER": "quarter_number", "MONTH": "month_number",
    "DAY": "day", "DAYOFYEAR": "day_number_of_year", "HOUR": "hour_of_day",
    "DAYOFWEEK": "day_number_of_week",
}
#: Parts with no native function, read through the warehouse in the ANSI
#: spelling, which BigQuery accepts as well (it has no MINUTE()). SECOND is
#: absent: warehouses disagree on whether it keeps the fraction of a second,
#: and the specification has not yet settled it.
_DATE_PART_PASSTHROUGH = ("MINUTE",)

_DATE_PART_NODES = {
    cls: part for cls, part in (
        (getattr(exp, "Year", None), "YEAR"), (getattr(exp, "Quarter", None), "QUARTER"),
        (getattr(exp, "Month", None), "MONTH"), (getattr(exp, "Day", None), "DAY"),
        (getattr(exp, "DayOfYear", None), "DAYOFYEAR"), (getattr(exp, "Hour", None), "HOUR"),
        (getattr(exp, "Minute", None), "MINUTE"), (getattr(exp, "Second", None), "SECOND"),
    ) if cls is not None
}

#: DATE_TRUNC parts. Parts below a day need a pass-through whose spelling is
#: not portable (BigQuery has TIMESTAMP_TRUNC).
_TRUNC_FUNCTIONS = {
    "DAY": "date", "MONTH": "start_of_month",
    "QUARTER": "start_of_quarter", "YEAR": "start_of_year",
}


def _week_start(value: str) -> str:
    """DATE_TRUNC('week', d): the Monday on or before d.

    Not `start_of_week`, which compiles to the warehouse's own week truncation
    and so follows its session week start (Snowflake's WEEK_START). The
    specification's week starts on Monday whatever the session says, and
    `day_number_of_week` is Monday 1 on every warehouse.
    """
    return f"add_days ( date ( {value} ) , 0 - ( day_number_of_week ( {value} ) - 1 ) )"

#: DATEDIFF parts. The specification counts the boundaries of the part crossed,
#: weeks starting on Monday, and each of these functions counts exactly that:
#: `diff_weeks` with a fixed Monday start, `diff_minutes` from a fixed epoch.
#: ThoughtSpot takes the end date first. HOUR is refused: `diff_hours` counts
#: hours in UTC, so on a timestamp with a half-hour offset it differs from the
#: local boundaries. SECOND is refused: `diff_time` compiles to TIMESTAMPDIFF,
#: which counts whole seconds elapsed on Databricks.
_DIFF_FUNCTIONS = {
    "DAY": "diff_days", "WEEK": "diff_weeks", "MONTH": "diff_months",
    "QUARTER": "diff_quarters", "YEAR": "diff_years", "MINUTE": "diff_minutes",
}

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _date_part(part: str, value: str, log: IssueLog, *, object_ref: str,
               source: exp.Expression | None = None) -> str:
    if part in _DATE_PART_FUNCTIONS:
        return f"{_DATE_PART_FUNCTIONS[part]} ( {value} )"
    if part in _DATE_PART_PASSTHROUGH:
        _row_level(source)
        return _passthrough(f"EXTRACT({part} FROM {{0}})", Variant.INT, [value], log,
                            object_ref=object_ref)
    raise _Refused(f"date part {part} has no agreed ThoughtSpot form")


def _lower_like(node: exp.Like | exp.ILike, negate: bool, operand, log: IssueLog, *,
                object_ref: str) -> str:
    """LIKE and ILIKE through the warehouse's own operator.

    ThoughtSpot's native string matching ignores case and the specification's
    LIKE does not, so a pass-through is the exact form. The pattern must be a
    literal, and is bound as an argument, spelled as `_string_literal` spells
    any ThoughtSpot string (double-quoted when it holds a single quote).
    """
    pattern = node.expression
    if not (isinstance(pattern, exp.Literal) and pattern.is_string):
        raise _Refused("LIKE needs a string-literal pattern")
    if any(c in pattern.this for c in "{}"):
        raise _Refused("a LIKE pattern holding a brace, which a pass-through template reads")
    _row_level(node.this)
    keyword = "ILIKE" if isinstance(node, exp.ILike) else "LIKE"
    if negate:
        keyword = f"NOT {keyword}"
    return _passthrough(f"{{0}} {keyword} {{1}}", Variant.BOOL,
                        [operand(node.this), _string_literal(pattern.this)], log,
                        object_ref=object_ref)


def _lower_cast(node: exp.Cast, operand, log: IssueLog, *, object_ref: str) -> str:
    """CAST, per target type.

    `to_integer`, `to_double`, `to_date` and `to_bool` compile to the
    warehouse's own cast, so they round or truncate as the source would on
    that warehouse. BIGINT is a pass-through because `to_integer` is 32-bit on
    Databricks. A string or timestamp target is refused: Snowflake and
    Databricks render dates, decimals and time zones differently.
    """
    kind = node.to.this
    T = exp.DataType.Type
    value = node.this
    if kind == T.INT:
        return f"to_integer ( {operand(value)} )"
    if kind == T.DOUBLE:
        return f"to_double ( {operand(value)} )"
    if kind == T.BOOLEAN:
        return f"to_bool ( {operand(value)} )"
    if kind == T.DATE:
        if isinstance(value, exp.Literal) and value.is_string:
            if not _ISO_DATE.fullmatch(value.this):
                raise _Refused("CAST of a string to DATE needs an ISO date")
            # strftime elements, which ThoughtSpot translates per warehouse;
            # 'yyyy-MM-dd' reaches the warehouse verbatim and only Snowflake
            # reads it.
            return f"to_date ( '{value.this}' , '%Y-%m-%d' )"
        return f"to_date ( {operand(value)} )"
    if kind == T.BIGINT:
        _row_level(value)
        return _passthrough("CAST({0} AS BIGINT)", Variant.INT, [operand(value)], log,
                            object_ref=object_ref)
    if kind == T.DECIMAL:
        if not node.to.expressions:
            # The default precision and scale differ: (38, 0) on Snowflake,
            # (10, 0) on Databricks, (38, 9) on BigQuery.
            raise _Refused("CAST to DECIMAL with no precision and scale")
        _row_level(value)
        type_text = node.to.sql()
        if any(c in type_text for c in '{}"'):
            raise _Refused(f"CAST to {type_text}")
        return _passthrough(f"CAST({{0}} AS {type_text})", Variant.DOUBLE, [operand(value)],
                            log, object_ref=object_ref, exemplars=("precision", "scale"))
    if kind == T.TIMESTAMPNTZ and isinstance(value, exp.Literal) and value.is_string:
        # A wall-clock timestamp literal. to_date drops the time, so there is no
        # native form. Only a literal: a column cast to TIMESTAMP_NTZ from a
        # zoned timestamp keeps the wall clock on Snowflake and converts through
        # the session zone on Databricks. The type is spelled out because a
        # plain TIMESTAMP is zoned on Databricks.
        if not _ISO_TIMESTAMP.fullmatch(value.this):
            raise _Refused("a TIMESTAMP_NTZ literal needs an ISO timestamp")
        return _passthrough("CAST({0} AS TIMESTAMP_NTZ)", Variant.DATE_TIME, [operand(value)],
                            log, object_ref=object_ref)
    raise _Refused(f"CAST to {node.to.sql()} has no agreed ThoughtSpot form")


#: TRY_CAST targets and the pass-through each returns, spelled as Snowflake and
#: Databricks both read them. Not to_integer and the like: ThoughtSpot's
#: conversions fail the query on a bad value rather than returning NULL
#: (to_double ( 'abc' ), live 2026-10-06). A string, date or timestamp target
#: is refused, as for CAST; a date also has no pass-through variant here.
_TRY_CAST_TARGETS = {
    exp.DataType.Type.INT: ("INTEGER", Variant.INT),
    exp.DataType.Type.BIGINT: ("BIGINT", Variant.INT),
    exp.DataType.Type.DOUBLE: ("DOUBLE", Variant.DOUBLE),
    exp.DataType.Type.BOOLEAN: ("BOOLEAN", Variant.BOOL),
}

_ISO_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?")


def _lower_try_cast(node: exp.TryCast, operand, log: IssueLog, *, object_ref: str) -> str:
    """TRY_CAST through the warehouse, which returns NULL on a bad value as the
    specification requires. Where a warehouse limits TRY_CAST's operand type
    (Snowflake documents string operands), the query fails loudly rather than
    returning a wrong value."""
    kind = node.to.this
    if kind == exp.DataType.Type.DECIMAL:
        if not node.to.expressions:
            raise _Refused("TRY_CAST to DECIMAL with no precision and scale")
        type_text, variant = node.to.sql(), Variant.DOUBLE
        if any(c in type_text for c in '{}"'):
            raise _Refused(f"TRY_CAST to {type_text}")
        exemplars = ("precision", "scale")
    elif kind in _TRY_CAST_TARGETS:
        type_text, variant = _TRY_CAST_TARGETS[kind]
        exemplars = ()
    else:
        raise _Refused(f"TRY_CAST to {node.to.sql()} has no agreed ThoughtSpot form")
    _row_level(node.this)
    return _passthrough(f"TRY_CAST({{0}} AS {type_text})", variant, [operand(node.this)],
                        log, object_ref=object_ref, exemplars=exemplars)


def _lower_percentile(node: exp.WithinGroup, operand, log: IssueLog, *,
                      object_ref: str) -> str:
    """PERCENTILE_CONT through the warehouse; PERCENTILE_DISC is refused.

    PERCENTILE_DISC returns a value of the ORDER BY key's own type, but a
    pass-through fixes its type, and the key's type is not visible here: over a
    date key, sql_double_aggregate_op would type a date as a number.

    Not median ( ), even for PERCENTILE_CONT(0.5): median's interpolation is
    unverified. p is written into the
    template, so it must be a literal from 0 to 1. A percentile ignores NULLs,
    so NULLS FIRST/LAST cannot change it and is not carried; DESC is.
    """
    fn = node.this
    if isinstance(fn, exp.PercentileDisc):
        raise _Refused("PERCENTILE_DISC returns the ORDER BY key's own type, which "
                       "is not known here, so no pass-through type can be chosen")
    if not isinstance(fn, exp.PercentileCont):
        raise _Refused(f"WITHIN GROUP over {type(fn).__name__}")
    p = fn.this
    if not (isinstance(p, exp.Literal) and not p.is_string and 0 <= float(p.this) <= 1):
        raise _Refused("a percentile needs a literal fraction from 0 to 1")
    order = node.expression
    keys = order.expressions if isinstance(order, exp.Order) else []
    if len(keys) != 1 or not isinstance(keys[0], exp.Ordered):
        raise _Refused("a percentile needs exactly one ORDER BY key")
    value = keys[0].this
    _row_level(value)
    name = "PERCENTILE_CONT"
    direction = " DESC" if keys[0].args.get("desc") else ""
    return _passthrough(f"{name}({p.this}) WITHIN GROUP (ORDER BY {{0}}{direction})",
                        Variant.DOUBLE_AGGREGATE, [operand(value)], log,
                        object_ref=object_ref, exemplars=("p",))


def _lower_position(node: exp.StrPosition, operand, log: IssueLog, *, object_ref: str) -> str:
    """POSITION(s IN str) through the warehouse. Not strpos: ThoughtSpot
    lowercases both sides, so strpos ( 'Ab' , 'a' ) is 1 where POSITION is 0."""
    _row_level(node.args["substr"], node.this)
    return _passthrough("POSITION({0} IN {1})", Variant.INT,
                        [operand(node.args["substr"]), operand(node.this)], log,
                        object_ref=object_ref)


def _lower_substring(node: exp.Substring, operand, log: IssueLog, *, object_ref: str) -> str:
    """SUBSTRING(str, start[, length]): ThoughtSpot's `substr` counts from 0.

    A literal start is shifted; any other start goes through the warehouse.
    A start below 1 or a negative length means different things
    on different warehouses and is refused.
    """
    start, length = node.args.get("start"), node.args.get("length")
    subject = operand(node.this)
    if start is None:
        raise _Refused("SUBSTRING without a start")
    if isinstance(length, exp.Neg):
        raise _Refused("SUBSTRING with a negative length")
    if isinstance(start, exp.Literal) and not start.is_string and start.this.isdigit():
        if int(start.this) < 1:
            raise _Refused("SUBSTRING with a start below 1")
        size = operand(length) if length is not None else f"strlen ( {subject} )"
        return f"substr ( {subject} , {int(start.this) - 1} , {size} )"
    if isinstance(start, exp.Neg):
        raise _Refused("SUBSTRING with a start below 1")
    _row_level(node.this, start, length)
    args = [subject, operand(start)] + ([operand(length)] if length is not None else [])
    template = "SUBSTRING({0}, {1}, {2})" if length is not None else "SUBSTRING({0}, {1})"
    return _passthrough(template, Variant.STRING, args, log, object_ref=object_ref)


#: Aggregates that ignore NULL inputs. For these the specification states
#: `F(x) FILTER (WHERE p)` equals `F(CASE WHEN p THEN x END)`.
_NULL_IGNORING_AGGREGATES = tuple(
    cls for cls in (getattr(exp, n, None) for n in (
        "Sum", "Count", "Avg", "Min", "Max", "Stddev", "StddevPop", "StddevSamp",
        "Variance", "VariancePop", "Median", "ApproxDistinct"))
    if cls is not None
)


#: Aggregates a window may wrap, as ThoughtSpot names them. The ordered family
#: is sum, average, max and min only: ThoughtSpot has no cumulative or moving
#: count (rejected live, 2026-07-30).
_ORDERED_WINDOW = {exp.Sum: "sum", exp.Avg: "average", exp.Max: "max", exp.Min: "min"}
_PARTITION_WINDOW = (exp.Sum, exp.Avg, exp.Max, exp.Min, exp.Count)


def _frame_offset(bound, side) -> float:
    """A frame bound as a row offset from the current row: preceding is negative."""
    if bound in (None, "CURRENT ROW"):
        return 0
    side = side.upper() if side else side
    if side not in ("PRECEDING", "FOLLOWING"):
        # sqlglot reads `ROWS BETWEEN 1 PRECEDING AND 2` and `ROWS UNBOUNDED`
        # without a side; the grammar requires one after an offset.
        raise _Refused("a window frame offset without PRECEDING or FOLLOWING")
    if bound == "UNBOUNDED":
        return float("-inf") if side == "PRECEDING" else float("inf")
    if not (isinstance(bound, exp.Literal) and not bound.is_string
            and bound.this.isdigit()):
        raise _Refused("a window frame bound that is not a whole number of rows")
    return -int(bound.this) if side == "PRECEDING" else int(bound.this)


def _lower_window(node: exp.Window, recur, log: IssueLog, *, object_ref: str) -> str:
    """A window aggregation, by the rules the ThoughtSpot agent skills use.

    With no ORDER BY, the window is a fixed partition total, which
    group_aggregate computes exactly. With an ORDER BY it is cumulative_* or
    moving_*, which differ from SQL twice: the search's columns partition them,
    and their frames count the query's result rows. So an ordered window is
    translated only with no PARTITION BY, and with a warning. Anything else is
    refused.
    """
    agg = node.this
    # A window inside an aggregate or another window is refused before this,
    # with every other aggregate nested in an aggregate.
    partition = node.args.get("partition_by") or []
    if any(not isinstance(p, exp.Column) for p in partition):
        raise _Refused("PARTITION BY an expression; group_aggregate groups by columns")
    order = node.args.get("order")
    keys = order.expressions if order is not None else []

    if not keys:
        if node.args.get("spec") is not None:
            raise _Refused("a window frame without an ORDER BY")
        if not isinstance(agg, _PARTITION_WINDOW):
            raise _Refused(f"{type(agg).__name__} OVER a partition has no ThoughtSpot form")
        groups = " , ".join(recur(p) for p in partition)
        return (f"group_aggregate ( {recur(agg)} , {{{f' {groups} ' if groups else ''}}} , "
                f"query_filters ( ) )")

    if partition:
        raise _Refused("an ordered window with a PARTITION BY; moving_* and cumulative_* "
                       "take their partition from the search")
    if type(agg) not in _ORDERED_WINDOW:
        raise _Refused(f"{type(agg).__name__} OVER an ORDER BY has no cumulative or moving form")
    if not isinstance(agg.this, exp.Column):
        raise _Refused("an ordered window over an expression; moving_* and cumulative_* "
                       "take a column")
    for key in keys:
        if not isinstance(key.this, exp.Column):
            raise _Refused("a window ordered by an expression")
        if key.args.get("desc"):
            raise _Refused("a window ordered DESC; moving_* and cumulative_* order ascending")
        if key.args.get("nulls_first"):
            raise _Refused("a window ordered NULLS FIRST")
    columns = " , ".join(recur(k.this) for k in keys)
    name = _ORDERED_WINDOW[type(agg)]

    spec = node.args.get("spec")
    if spec is None:
        start, end, kind = float("-inf"), 0, "RANGE"
    else:
        if spec.args.get("exclude") is not None:
            raise _Refused("a window frame EXCLUDE clause; a portable frame ends at its "
                           "last bound")
        kind = spec.text("kind").upper()
        start = _frame_offset(spec.args.get("start"), spec.args.get("start_side"))
        end = _frame_offset(spec.args.get("end"), spec.args.get("end_side"))
    if start == float("-inf") and end == 0:
        formula = f"cumulative_{name} ( {recur(agg.this)} , {columns} )"
    elif kind != "ROWS":
        raise _Refused("a RANGE frame other than UNBOUNDED PRECEDING to CURRENT ROW; "
                       "a RANGE offset is an interval, not a row count")
    elif not (float("-inf") < start <= 0 <= end < float("inf")):
        raise _Refused("a window frame that leaves out the current row or is unbounded")
    else:
        formula = (f"moving_{name} ( {recur(agg.this)} , {int(-start)} , {int(end)} , "
                   f"{columns} )")
    log.add(
        code="TS-EXPR-WINDOW-APPROXIMATE",
        severity=Severity.WARNING,
        message=(
            f"{node.sql()} becomes {formula.split(' (')[0]}, which ThoughtSpot "
            f"partitions by the search's other columns and frames by the query's "
            f"result rows; it matches SQL only when the search groups by the ORDER BY "
            f"columns alone, with one row per value"
        ),
        object_ref=object_ref,
    )
    return formula


def _filter_as_case(node: exp.Filter) -> exp.Expression:
    """`F(x) FILTER (WHERE p)` as `F(CASE WHEN p THEN x END)`.

    The specification's own rewrite, exact for an aggregate that ignores NULL
    inputs. `COUNT(*)` counts the rows where `p` holds, as `COUNT(CASE WHEN p
    THEN 1 END)`. Any other aggregate, or a filter on a non-aggregate, is
    refused.
    """
    agg, where = node.this, node.expression
    if not isinstance(agg, _NULL_IGNORING_AGGREGATES) or not isinstance(where, exp.Where):
        raise _Refused("FILTER on something other than an aggregate that ignores NULL")
    predicate = where.this
    if predicate.find(exp.AggFunc) is not None:
        raise _Refused("a FILTER predicate holding an aggregate")
    # The predicate must reference only the aggregate's own dataset.
    qualifiers = {c.table.casefold() for c in node.find_all(exp.Column) if c.table}
    if len(qualifiers) > 1:
        raise _Refused("a FILTER predicate on a dataset other than the aggregate's")
    agg = agg.copy()

    def guarded(value: exp.Expression) -> exp.Expression:
        return exp.Case(ifs=[exp.If(this=predicate.copy(), true=value.copy())])

    inner = agg.this
    if isinstance(inner, exp.Star):
        if not isinstance(agg, exp.Count):
            raise _Refused(f"{agg.sql_name()}(*) is not an aggregate of a value")
        agg.set("this", guarded(exp.Literal.number(1)))
    elif isinstance(inner, exp.Distinct):
        if len(inner.expressions) != 1:
            raise _Refused("COUNT(DISTINCT) needs exactly one operand")
        inner.set("expressions", [guarded(inner.expressions[0])])
    elif inner is None or agg.expressions:
        raise _Refused("FILTER on an aggregate of other than one argument")
    else:
        agg.set("this", guarded(inner))
    return agg


def _lower_function(node: exp.Expression, operand, log: IssueLog, *,
                    object_ref: str) -> str | None:
    """The specification's functions with an exact ThoughtSpot form, or None.

    A construct is refused where the warehouses disagree and the specification
    does not settle which reading is meant (string casts, DATEDIFF in hours).
    """
    def one(fn):
        return f"{fn} ( {operand(node.this)} )"

    def two(fn):
        return f"{fn} ( {operand(node.this)} , {operand(node.expression)} )"

    simple = {exp.Length: "strlen", exp.Floor: "floor", exp.Ceil: "ceil",
              exp.Sqrt: "sqrt", exp.Ln: "ln"}
    for cls, fn in simple.items():
        if type(node) is cls:
            if cls in (exp.Floor, exp.Ceil) and node.args.get("decimals") is not None:
                raise _Refused(f"{fn.upper()} with a scale")
            return one(fn)
    if type(node) is exp.Pow:
        return two("pow")
    if type(node) is exp.Left:
        return two("left")
    if type(node) is exp.Right:
        return two("right")
    if type(node) is exp.Contains:
        # Case-insensitive in ThoughtSpot, as `=` on strings is.
        return two("contains")
    if type(node) is exp.StartsWith:
        # `strpos` is case-insensitive too, so this matches as `=` does.
        return f"( strpos ( {operand(node.this)} , {operand(node.expression)} ) = 1 )"
    if type(node) is exp.EndsWith:
        s, x = operand(node.this), operand(node.expression)
        return f"( substr ( {s} , strlen ( {s} ) - strlen ( {x} ) , strlen ( {x} ) ) = {x} )"
    if type(node) is exp.Concat:
        parts = node.expressions
        if len(parts) < 2:
            raise _Refused("CONCAT with fewer than two arguments")
        return f"concat ( {' , '.join(operand(p) for p in parts)} )"
    if type(node) is exp.Trim:
        if node.args.get("expression") is not None:
            raise _Refused("TRIM of characters other than whitespace")
        name = {"LEADING": "LTRIM", "TRAILING": "RTRIM"}.get(
            str(node.args.get("position") or "").upper(), "TRIM")
        _row_level(node.this)
        return _passthrough(f"{name}({{0}})", Variant.STRING, [operand(node.this)], log,
                            object_ref=object_ref)
    if type(node) is exp.Replace:
        replacement = node.args.get("replacement")
        if replacement is None:
            raise _Refused("REPLACE without a replacement")
        _row_level(node.this, node.expression, replacement)
        return _passthrough("REPLACE({0}, {1}, {2})", Variant.STRING,
                            [operand(node.this), operand(node.expression), operand(replacement)],
                            log, object_ref=object_ref)
    if type(node) is exp.Substring:
        return _lower_substring(node, operand, log, object_ref=object_ref)
    if type(node) is exp.Cast:  # not TryCast, a subclass
        return _lower_cast(node, operand, log, object_ref=object_ref)
    if type(node) is exp.If:
        if node.args.get("false") is None:
            raise _Refused("IF without an else result")
        return (f"( if ( {operand(node.this)} ) then {operand(node.args['true'])} "
                f"else {operand(node.args['false'])} )")
    if isinstance(node, exp.Anonymous) and node.name.upper() == "IFF":
        if len(node.expressions) != 3:
            raise _Refused("IFF needs three arguments")
        c, a, b = (operand(e) for e in node.expressions)
        return f"( if ( {c} ) then {a} else {b} )"
    if type(node) in _DATE_PART_NODES:
        return _date_part(_DATE_PART_NODES[type(node)], operand(node.this), log,
                          source=node.this,
                          object_ref=object_ref)
    if type(node) is exp.Extract:
        part = _part_name(node.this)
        if part is None:
            raise _Refused("EXTRACT of an unnamed part")
        return _date_part(part, operand(node.expression), log, object_ref=object_ref,
                          source=node.expression)
    if isinstance(node, exp.Anonymous) and node.name.upper() == "DATE_PART":
        if len(node.expressions) != 2 or _part_name(node.expressions[0]) is None:
            raise _Refused("DATE_PART needs a part and a value")
        return _date_part(_part_name(node.expressions[0]), operand(node.expressions[1]), log,
                          source=node.expressions[1],
                          object_ref=object_ref)
    if type(node) is exp.DateTrunc:
        part = _part_name(node.args["unit"]) if node.args.get("unit") is not None else None
        if part == "WEEK":
            return _week_start(operand(node.this))
        if part not in _TRUNC_FUNCTIONS:
            raise _Refused(f"DATE_TRUNC to {part} has no portable ThoughtSpot form")
        return f"{_TRUNC_FUNCTIONS[part]} ( {operand(node.this)} )"
    if type(node) is exp.DateDiff:
        part = _part_name(node.args["unit"]) if node.args.get("unit") is not None else None
        if part not in _DIFF_FUNCTIONS:
            raise _Refused(f"DATEDIFF in {part} units has no agreed ThoughtSpot form")
        return f"{_DIFF_FUNCTIONS[part]} ( {operand(node.this)} , {operand(node.expression)} )"
    if type(node) is exp.DateAdd:
        part = _part_name(node.args["unit"]) if node.args.get("unit") is not None else None
        date, amount = operand(node.this), operand(node.expression)
        forms = {"DAY": f"add_days ( {date} , {amount} )",
                 "WEEK": f"add_days ( {date} , ( {amount} * 7 ) )",
                 "MONTH": f"add_months ( {date} , {amount} )",
                 "YEAR": f"add_months ( {date} , ( {amount} * 12 ) )"}
        if part not in forms:
            raise _Refused(f"DATEADD in {part} units has no agreed ThoughtSpot form")
        return forms[part]
    if type(node) in (exp.Greatest, exp.Least):
        # NULL if any argument is NULL, the SQL standard's rule and the one
        # agreed for the specification. ThoughtSpot's `greatest` follows the
        # warehouse's, and Databricks skips a NULL, so the guard is explicit.
        nodes = [node.this, *node.expressions]
        args = [operand(a) for a in nodes]
        fn = "greatest" if type(node) is exp.Greatest else "least"
        call = f"{fn} ( {' , '.join(args)} )"
        # A literal other than NULL cannot be NULL, so it needs no test.
        nullable = [a for n, a in zip(nodes, args)
                    if not (isinstance(n, exp.Literal) or isinstance(n, exp.Neg)
                            and isinstance(n.this, exp.Literal))]
        if not nullable:
            return call
        guard = " or ".join(f"isnull ( {a} )" for a in nullable)
        return f"( if ( {guard} ) then null else {call} )"
    return None


def _lower(node: exp.Expression, resolve: Resolver, log: IssueLog, *, object_ref: str,
           resolve_reference=None, resolve_metric=None) -> str:
    """One node to ThoughtSpot formula text, or `_Refused` / `_Unresolved`."""
    def recur(child):
        return _lower(child, resolve, log, object_ref=object_ref,
                      resolve_reference=resolve_reference,
                      resolve_metric=resolve_metric)

    def operand(child):
        text = recur(child)
        return text if isinstance(child, _SELF_DELIMITED) else f"({text})"

    def render(key, children):
        construct = CATALOG[key]
        if (construct.classification is Classification.PASSTHROUGH
                and not construct.variant.name.endswith("_AGGREGATE")):
            _row_level(*children)
        return _render(key, [operand(c) for c in children], log, object_ref=object_ref)

    # An argument a lowering never reads is refused, not dropped: ROUND's third
    # argument, CAST's FORMAT or DEFAULT, FLOOR(ts TO DAY), LEFT(s, 2, 3).
    read = _READ_SLOTS.get(type(node))
    if read is not None:
        unread = sorted(k for k, v in node.args.items()
                        if v not in (None, False, []) and k not in read)
        if unread:
            raise _Refused(f"{type(node).__name__} with an argument it does not read "
                           f"({', '.join(unread)})")

    if isinstance(node, exp.Paren):
        return f"( {recur(node.this)} )"

    if isinstance(node, exp.Column):
        if any(isinstance(p, exp.Star) for p in node.parts):
            raise _Refused("a qualified star is not a column reference")
        parts = [_reference_part(p) for p in node.parts]
        if len(parts) > 2:
            # A reference is a field, or a dataset-qualified field. A third
            # part names a schema, which no resolver here reads.
            raise _Refused(f"reference {'.'.join(parts)!r} has more than two parts")
        if resolve_reference is not None:
            rendered = resolve_reference(tuple(parts))
            if rendered is None:
                raise _Unresolved(".".join(parts))
            return rendered
        placed = resolve(".".join(parts))
        if placed is None:
            raise _Unresolved(".".join(parts))
        return identifiers.format_column_ref(*placed)

    if isinstance(node, exp.Agg):
        # AGG(dataset.metric): the dataset-scoped metric's own formula, which
        # ThoughtSpot evaluates in the consuming query's context, as AGG is
        # defined to. Only a model-scoped metric is given a resolver; AGG
        # anywhere else, AGG(source.measure) included, is not this form.
        target = node.this
        if (resolve_metric is None or node.expressions
                or not isinstance(target, exp.Column) or len(target.parts) != 2):
            raise _Refused("AGG other than AGG(dataset.metric) in a model-scoped metric "
                           "or a dataset metric that is exactly AGG(source.measure)")
        parts = tuple(_reference_part(p) for p in target.parts)
        rendered = resolve_metric(parts)
        if rendered is None:
            raise _Unresolved(".".join(parts))
        return rendered

    if isinstance(node, exp.Pi):
        return _PI

    if isinstance(node, exp.Literal):
        return _string_literal(node.this) if node.is_string else _number_literal(node.this)

    if isinstance(node, exp.Null):
        return "null"

    if isinstance(node, exp.Boolean):
        return "true" if node.this else "false"

    if type(node) in _NULLARY:
        return _render(_NULLARY[type(node)], [], log, object_ref=object_ref)

    if isinstance(node, exp.Mod):
        return _lower_mod(node, operand, log, object_ref=object_ref)

    if type(node) in _BINARY_OPS:
        return render(_BINARY_OPS[type(node)], [node.left, node.right])

    if isinstance(node, exp.Neg):
        return f"- {operand(node.this)}"

    if isinstance(node, exp.And):
        return f"{operand(node.left)} and {operand(node.right)}"
    if isinstance(node, exp.Or):
        return f"{operand(node.left)} or {operand(node.right)}"
    if isinstance(node, exp.Not):
        if isinstance(node.this, exp.Is) and isinstance(node.this.expression, exp.Null):
            return render("IS NOT NULL", [node.this.this])
        if type(node.this) in (exp.Like, exp.ILike):
            # NOT over [NOT] LIKE: the two negations cancel.
            return _lower_like(node.this, not node.this.args.get("negate"), operand, log,
                               object_ref=object_ref)
        return f"not ( {recur(node.this)} )"

    if isinstance(node, exp.Case):
        branches = node.args.get("ifs") or []
        if not branches:
            raise _Refused("a CASE with no WHEN branch")
        subject = node.this
        out = ""
        for branch in branches:
            if subject is None:
                condition = recur(branch.this)
            else:
                # The simple form, CASE x WHEN v THEN ...: each branch tests
                # x = v. A NULL subject or value matches no branch in SQL,
                # and an equality with null is not true here either.
                condition = render("=", [subject, branch.this])
            out += f"if ( {condition} ) then {operand(branch.args['true'])} else "
        default = node.args.get("default")
        out += operand(default) if default is not None else "null"
        return f"( {out} )"

    if isinstance(node, exp.Filter):
        return recur(_filter_as_case(node))

    if isinstance(node, exp.Count):
        inner = node.this
        if isinstance(inner, exp.Star) or (
            isinstance(inner, exp.Literal) and not inner.is_string
        ):
            # The row count, for both spellings. It needs no declaration to be
            # correct; the catalog's alternative, a count over a declared
            # primary_key, is unimplemented.
            return "count ( 1 )"
        if node.expressions:
            # COUNT(x, y) counts rows where every argument is non-NULL.
            raise _Refused("COUNT of more than one argument")
        if isinstance(inner, exp.Distinct):
            operands = inner.expressions
            if len(operands) != 1:
                raise _Refused("COUNT(DISTINCT) needs exactly one operand")
            return render("COUNT(DISTINCT expr)", operands)
        return render("COUNT(expr)", [inner])

    if isinstance(node, exp.Sum) and isinstance(node.this, exp.Distinct):
        # No native distinct sum; the catalog's pass-through, which every
        # warehouse reads the same way.
        operands = node.this.expressions
        if len(operands) != 1:
            raise _Refused("SUM(DISTINCT) needs exactly one operand")
        return render("DISTINCT aggregate modifier", operands)

    if isinstance(node, exp.Distinct):
        raise _Refused("a DISTINCT modifier outside COUNT or SUM")

    if isinstance(node, exp.DPipe):
        return render("str1 || str2", [node.left, node.right])

    if isinstance(node, exp.Between):
        # ASYMMETRIC is stored as False, which the generic argument check skips.
        if node.args.get("symmetric") is not None:
            raise _Refused("BETWEEN modifiers are outside the portable grammar")
        return render("BETWEEN", [node.this, node.args["low"], node.args["high"]])

    if isinstance(node, exp.In):
        items = node.args.get("expressions") or []
        if not items or node.args.get("query") is not None:
            raise _Refused("an IN without a literal member list")
        return render("IN", [node.this, *items])

    if isinstance(node, exp.Is):
        if isinstance(node.expression, exp.Null):
            return render("IS NULL", [node.this])
        raise _Refused("IS applied to something other than NULL")

    if isinstance(node, exp.NullSafeEQ):
        return render("IS NOT DISTINCT FROM", [node.left, node.right])
    if isinstance(node, exp.NullSafeNEQ):
        return render("IS DISTINCT FROM", [node.left, node.right])

    if isinstance(node, (exp.Like, exp.ILike)):
        return _lower_like(node, bool(node.args.get("negate")), operand, log,
                           object_ref=object_ref)

    if isinstance(node, exp.Round):
        return _lower_round(node, operand, log, object_ref=object_ref)

    if isinstance(node, exp.TryCast):
        return _lower_try_cast(node, operand, log, object_ref=object_ref)
    if isinstance(node, exp.WithinGroup):
        return _lower_percentile(node, operand, log, object_ref=object_ref)
    if isinstance(node, exp.StrPosition):
        return _lower_position(node, operand, log, object_ref=object_ref)
    if isinstance(node, exp.Window):
        return _lower_window(node, recur, log, object_ref=object_ref)

    ported = _lower_function(node, operand, log, object_ref=object_ref)
    if ported is not None:
        return ported

    if isinstance(node, exp.Func) and not isinstance(node, exp.If):
        # IF() is lowered above. Anything else reaching here goes through the
        # vetted catalog rows.
        name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
        name = _SPEC_CALL_NAMES.get(name.upper(), name)
        args = _func_operands(node)
        if not args:
            raise _Refused(f"{name} with no operand")
        if any(isinstance(a, (exp.Distinct, exp.Star)) for a in args):
            raise _Refused(f"{name} with a DISTINCT or * operand")
        key = _catalog_key_for_call(name, len(args))
        if key is None:
            raise _Refused(f"{name}({len(args)} argument(s)) has no vetted catalog construct")
        return render(key, args)

    raise _Refused(f"{type(node).__name__} is not a construct this converter lowers")


#: A string literal, a quoted identifier or a comment, matched left to right so
#: a quote inside a comment does not open a string and a comment marker inside
#: a string does not open a comment.
_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|--[^\n]*|/\*.*?\*/", re.DOTALL)


def _blank(match: re.Match) -> str:
    text = match.group(0)
    return " " if text.startswith(("--", "/*")) else "''"


def _refuse_on_sight(expr: str) -> str | None:
    """A reason to refuse before parsing, or None.

    The patterns read the expression with its string literals, quoted
    identifiers and comments blanked, so `'%@example.com%'` or `'Why?'` is not
    taken for a placeholder. The brace check reads the text as written: a brace
    is refused wherever it appears.
    """
    if "," in expr:
        # SQLGlot drops empty list items while parsing. Check the original
        # tokens so commas inside comments, strings and quoted names are inert.
        try:
            tokens = _OssieSql().tokenize(expr)
        except sqlglot.errors.TokenError:
            # Leave malformed quoting to the normal parse diagnostic.
            tokens = []
        for i, token in enumerate(tokens):
            if token.token_type != TokenType.COMMA or i == 0:
                continue
            prior = tokens[i - 1].token_type
            if prior in (TokenType.L_PAREN, TokenType.COMMA, TokenType.PARTITION_BY, TokenType.ORDER_BY):
                return "an empty list item before a comma"
            if prior == TokenType.DISTINCT and i >= 2 and tokens[i - 2].token_type == TokenType.L_PAREN:
                return "an empty list item before a comma"
    unquoted = _QUOTED.sub(_blank, expr)
    for pattern, reason in _REFUSE_ON_SIGHT:
        text = expr if pattern.pattern == r"\{" else unquoted
        if pattern.search(text):
            return reason
    return None


def lower_portable(
    expr: str, resolve: Resolver, log: IssueLog, *, object_ref: str,
    resolve_reference=None, resolve_metric=None,
) -> str | None:
    """One portable expression as a ThoughtSpot formula, or None with an issue logged.

    `resolve_metric` maps `(dataset, metric)` to a dataset-scoped metric's
    formula reference; given only for a model-scoped metric, where
    `AGG(dataset.metric)` is allowed.
    """
    forbidden = _refuse_on_sight(expr)
    if forbidden is not None:
        log.add(
            code="TS-EXPR-ANSI-UNSTRUCTURED",
            severity=Severity.WARNING,
            message=(
                f"portable expression {expr!r} uses {forbidden}, which the "
                f"specification's expression language excludes; it is not "
                f"re-rendered rather than guessed"
            ),
            object_ref=object_ref,
        )
        return None
    try:
        tree = sqlglot.parse_one(expr, read=_OssieSql)
    except _Refused as refused:
        log.add(
            code="TS-EXPR-ANSI-UNSTRUCTURED",
            severity=Severity.WARNING,
            message=f"portable expression {expr!r} has an incomplete window frame ({refused.reason})",
            object_ref=object_ref,
        )
        return None
    except Exception:
        tree = None
    if tree is not None and any(not i.name for i in tree.find_all(exp.Identifier)):
        # sqlglot reads `""` as a column with an empty name; an ANSI quoted
        # identifier is non-empty.
        tree = None
    if tree is None or isinstance(tree, exp.Star):
        log.add(
            code="TS-EXPR-ANSI-UNSTRUCTURED",
            severity=Severity.WARNING,
            message=(
                f"portable expression {expr!r} does not parse as an "
                f"OSSIE_SQL_2026 expression; it is not re-rendered rather "
                f"than guessed"
            ),
            object_ref=object_ref,
        )
        return None
    for agg in tree.find_all(exp.AggFunc):
        if any(inner is not agg for inner in agg.find_all(exp.AggFunc)):
            # An aggregate of an aggregate, AGG included: no form the
            # specification defines without a window, and ThoughtSpot rejects
            # sum ( ) over an aggregated argument at import. A pass-through
            # around one is invalid SQL at query time.
            log.add(
                code="TS-EXPR-ANSI-UNMATCHED",
                severity=Severity.WARNING,
                message=(
                    f"portable expression {expr!r} nests one aggregate inside "
                    f"another, which is not a form the specification defines"
                ),
                object_ref=object_ref,
            )
            return None
    try:
        _check_predicate_operands(tree)
        return _lower(tree, resolve, log, object_ref=object_ref,
                      resolve_reference=resolve_reference,
                      resolve_metric=resolve_metric)
    except _Unresolved as unresolved:
        log.add(
            code="TS-EXPR-ANSI-UNRESOLVED",
            severity=Severity.WARNING,
            message=(f"reference {unresolved.reference!r} in {expr!r} does not resolve "
                     "in this expression's namespace to an emitted field or source "
                     "column; no ThoughtSpot expression is produced"),
            object_ref=object_ref,
        )
        return None
    except _Refused as refused:
        log.add(
            code="TS-EXPR-ANSI-UNMATCHED",
            severity=Severity.WARNING,
            message=(
                f"portable expression {expr!r} is not lowered: {refused.reason}; "
                f"it is not re-rendered rather than guessed"
            ),
            object_ref=object_ref,
        )
        return None
