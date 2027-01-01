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

"""A parser and SQL renderer for Sigma's spreadsheet-style formula language.

Sigma data model column and metric formulas look like ``Sum([Orders/Amount])`` or
``If([Status] = "closed", 1, 0)``. Sigma's formula language is not SQL, so — unlike
converters whose native expressions are already SQL (e.g. NVIDIA Auto Ontology, which
parses straight into sqlglot) — a real tokenizer and recursive-descent parser is needed to
get from formula text to a tree (:class:`FormulaNode`).

From there, though, this module does what the other converters do: it translates into
a **sqlglot expression tree** and lets sqlglot's generator emit the SQL. That means
identifier quoting, string escaping, and operator precedence/parenthesisation are the
library's job rather than hand-rolled string concatenation, and targeting a warehouse
dialect other than ANSI is a ``dialect=`` argument (see :func:`to_sql`) rather than a
second renderer. The reverse direction (:func:`sql_to_sigma_formula`) walks a sqlglot
tree back into formula text, so both directions share one intermediate representation.

Design principle (matching the rest of the Ossie converter ecosystem): never fail. A
formula that cannot be parsed, or that uses a function with no portable SQL
equivalent, is simply not translatable — callers fall back to carrying the original
Sigma formula text verbatim (see ``ossie_sigma.sigma_to_ossie``), rather than raising or
emitting an approximate/lossy translation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional, Union

import sqlglot
from sqlglot import Dialect, expressions as exp
from sqlglot.dialects import BigQuery, MySQL


class FormulaParseError(Exception):
    """Raised internally when a formula cannot be parsed; callers should catch it."""


# --------------------------------------------------------------------------
# AST
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnRef:
    """A ``[Column]`` or ``[Table/Column]`` reference."""

    table: Optional[str]
    column: str


@dataclass(frozen=True)
class Literal:
    """A string, number, or boolean literal."""

    value: Union[str, float, int, bool]
    kind: str  # "string" | "number" | "boolean"


@dataclass(frozen=True)
class FuncCall:
    """A function call, e.g. ``Sum(x)`` or nested ``If(IsNull([A]), 0, Sum([B]))``."""

    name: str
    args: tuple["FormulaNode", ...]


@dataclass(frozen=True)
class BinOp:
    """A binary operator expression, e.g. ``[A] + [B]`` or ``[A] & "x"``."""

    op: str
    left: "FormulaNode"
    right: "FormulaNode"


@dataclass(frozen=True)
class UnaryOp:
    """A unary operator expression, e.g. ``-[A]`` or ``NOT [A]``."""

    op: str
    operand: "FormulaNode"


FormulaNode = Union[ColumnRef, Literal, FuncCall, BinOp, UnaryOp]


# --------------------------------------------------------------------------
# Tokenizer
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
    |(?P<column>\[[^\[\]]+\])
    |(?P<string>"(?:[^"]|"")*")
    |(?P<number>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
    |(?P<le><=)|(?P<ge>>=)|(?P<ne><>)
    |(?P<lparen>\()|(?P<rparen>\))|(?P<comma>,)
    |(?P<op>[+\-*/&=<>^])
    |(?P<ident>[A-Za-z_][A-Za-z0-9_]*)
    """,
    re.VERBOSE,
)

_KEYWORDS = {"and", "or", "not", "true", "false"}


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str


def _tokenize(formula: str) -> list[_Token]:
    pos = 0
    tokens: list[_Token] = []
    while pos < len(formula):
        match = _TOKEN_RE.match(formula, pos)
        if not match or match.end() == pos:
            raise FormulaParseError(f"Unrecognized character at position {pos}: {formula[pos:pos + 20]!r}")
        pos = match.end()
        kind = match.lastgroup
        text = match.group()
        if kind == "ws":
            continue
        if kind == "ident" and text.lower() in _KEYWORDS:
            kind = text.lower()
        tokens.append(_Token(kind, text))
    return tokens


# --------------------------------------------------------------------------
# Recursive-descent / precedence-climbing parser
#
# Precedence (low to high): or -> and -> not -> comparison -> concat (&) ->
# additive (+ -) -> multiplicative (* /) -> power (^) -> unary (- +) -> primary
# --------------------------------------------------------------------------


class _Parser:
    def __init__(self, tokens: list[_Token]) -> None:
        self._tokens = tokens
        self._pos = 0

    def _peek(self) -> Optional[_Token]:
        return self._tokens[self._pos] if self._pos < len(self._tokens) else None

    def _advance(self) -> _Token:
        token = self._tokens[self._pos]
        self._pos += 1
        return token

    def _expect(self, kind: str) -> _Token:
        token = self._peek()
        if token is None or token.kind != kind:
            raise FormulaParseError(f"Expected {kind!r} at position {self._pos}, got {token!r}")
        return self._advance()

    def parse(self) -> FormulaNode:
        node = self._parse_or()
        if self._peek() is not None:
            raise FormulaParseError(f"Unexpected trailing token {self._peek()!r}")
        return node

    def _parse_or(self) -> FormulaNode:
        node = self._parse_and()
        while (tok := self._peek()) and tok.kind == "or":
            self._advance()
            node = BinOp("OR", node, self._parse_and())
        return node

    def _parse_and(self) -> FormulaNode:
        node = self._parse_not()
        while (tok := self._peek()) and tok.kind == "and":
            self._advance()
            node = BinOp("AND", node, self._parse_not())
        return node

    def _parse_not(self) -> FormulaNode:
        if (tok := self._peek()) and tok.kind == "not":
            self._advance()
            return UnaryOp("NOT", self._parse_not())
        return self._parse_comparison()

    _COMPARISON_OPS = {"=", "<>", "<", "<=", ">", ">="}

    def _parse_comparison(self) -> FormulaNode:
        node = self._parse_concat()
        while (tok := self._peek()) and self._op_text(tok) in self._COMPARISON_OPS:
            op = self._op_text(self._advance())
            node = BinOp(op, node, self._parse_concat())
        return node

    @staticmethod
    def _op_text(tok: _Token) -> Optional[str]:
        if tok.kind in ("op", "le", "ge", "ne"):
            return tok.text
        return None

    def _parse_concat(self) -> FormulaNode:
        node = self._parse_additive()
        while (tok := self._peek()) and tok.kind == "op" and tok.text == "&":
            self._advance()
            node = BinOp("&", node, self._parse_additive())
        return node

    def _parse_additive(self) -> FormulaNode:
        node = self._parse_multiplicative()
        while (tok := self._peek()) and tok.kind == "op" and tok.text in ("+", "-"):
            op = self._advance().text
            node = BinOp(op, node, self._parse_multiplicative())
        return node

    def _parse_multiplicative(self) -> FormulaNode:
        node = self._parse_power()
        while (tok := self._peek()) and tok.kind == "op" and tok.text in ("*", "/"):
            op = self._advance().text
            node = BinOp(op, node, self._parse_power())
        return node

    def _parse_power(self) -> FormulaNode:
        node = self._parse_unary()
        if (tok := self._peek()) and tok.kind == "op" and tok.text == "^":
            self._advance()
            return BinOp("^", node, self._parse_power())
        return node

    def _parse_unary(self) -> FormulaNode:
        if (tok := self._peek()) and tok.kind == "op" and tok.text in ("-", "+"):
            op = self._advance().text
            return UnaryOp(op, self._parse_unary())
        return self._parse_primary()

    def _parse_primary(self) -> FormulaNode:
        tok = self._peek()
        if tok is None:
            raise FormulaParseError("Unexpected end of formula")

        if tok.kind == "column":
            self._advance()
            inner = tok.text[1:-1]
            if "/" in inner:
                table, column = inner.split("/", 1)
                return ColumnRef(table, column)
            return ColumnRef(None, inner)

        if tok.kind == "string":
            self._advance()
            return Literal(tok.text[1:-1].replace('""', '"'), "string")

        if tok.kind == "number":
            self._advance()
            if "e" in tok.text.lower():
                # Pass the original digits to SQLGlot without float rounding.
                return Literal(tok.text, "number")
            value: Union[int, float] = float(tok.text) if "." in tok.text else int(tok.text)
            return Literal(value, "number")

        if tok.kind in ("true", "false"):
            self._advance()
            return Literal(tok.kind == "true", "boolean")

        if tok.kind == "lparen":
            self._advance()
            node = self._parse_or()
            self._expect("rparen")
            return node

        if tok.kind == "ident":
            name = self._advance().text
            self._expect("lparen")
            args: list[FormulaNode] = []
            if not (self._peek() and self._peek().kind == "rparen"):
                args.append(self._parse_or())
                while self._peek() and self._peek().kind == "comma":
                    self._advance()
                    args.append(self._parse_or())
            self._expect("rparen")
            return FuncCall(name, tuple(args))

        raise FormulaParseError(f"Unexpected token {tok!r}")


def parse_formula(formula: str) -> FormulaNode:
    """Parse a Sigma formula string into a :class:`FormulaNode` AST.

    Raises :class:`FormulaParseError` on any formula this parser does not understand
    (e.g. functions/operators outside Sigma's grammar, or malformed input). Callers
    should treat that as "not translatable" rather than a hard failure.
    """
    tokens = _tokenize(formula.strip())
    if not tokens:
        raise FormulaParseError("Empty formula")
    return _Parser(tokens).parse()


def is_plain_column_ref(formula: str) -> Optional[ColumnRef]:
    """Return the :class:`ColumnRef` if *formula* is exactly a single bracket reference."""
    try:
        node = parse_formula(formula)
    except FormulaParseError:
        return None
    return node if isinstance(node, ColumnRef) else None


def column_references(formula: str) -> list[ColumnRef]:
    """Read bracket references without recursively parsing a whole calculation.

    Tokenizing keeps bracket-like text inside string literals out of the result.
    """
    return [reference for token in _tokenize(formula) if token.kind == "column"
            if (reference := is_plain_column_ref(token.text)) is not None]


# --------------------------------------------------------------------------
# SQL rendering (Sigma AST -> sqlglot AST -> SQL text)
# --------------------------------------------------------------------------

# The units of Sigma's DateAdd(), which are also parts of the spec's DATEADD.
_DATE_ADD_UNITS = frozenset({"year", "quarter", "month", "week", "day", "hour", "minute", "second"})


def _build_portable_dateadd(args: list[exp.Expression]) -> exp.Expression:
    part = args[0] if len(args) == 3 else None
    if (
        isinstance(part, exp.Column)
        and len(part.parts) == 1
        and not part.this.args.get("quoted")
        and part.name.lower() in _DATE_ADD_UNITS
    ):
        return exp.DateAdd(this=args[2], expression=args[1], unit=exp.var(part.name.upper()))
    return exp.Anonymous(this="DATEADD", expressions=args)


class PortableSQL(Dialect):
    """SQLGlot's generic grammar with the spec's ``DATEADD(part, amount, date)``.

    The generic reader leaves DATEADD unparsed, and the generic writer emits
    ``DATE_ADD(date, amount, 'PART')``.
    """

    class Parser(sqlglot.Parser):
        FUNCTIONS = {**sqlglot.Parser.FUNCTIONS, "DATEADD": _build_portable_dateadd}

    class Generator(sqlglot.Generator):
        TRANSFORMS = {
            **sqlglot.Generator.TRANSFORMS,
            exp.DateAdd: lambda self, e: self.func("DATEADD", e.args.get("unit"), e.expression, e.this),
        }


class _NotTranslatable(Exception):
    pass


# Functions that map 1:1 onto a SQL function/aggregate of the same arity, keyed by
# lowercase Sigma name -> SQL name. ``exp.func`` resolves each name to sqlglot's typed
# node where one exists, so the generator can render it per target dialect.
_DIRECT_FUNCTIONS = {
    "sum": "SUM",
    "avg": "AVG",
    "average": "AVG",
    "min": "MIN",
    "max": "MAX",
    "count": "COUNT",
    "upper": "UPPER",
    "lower": "LOWER",
    "trim": "TRIM",
    "abs": "ABS",
    "round": "ROUND",
    "ceiling": "CEIL",
    "floor": "FLOOR",
    "sqrt": "SQRT",
    "length": "LENGTH",
    "power": "POWER",
    "mod": "MOD",
    "coalesce": "COALESCE",
}

_EXTRACT_PARTS = {
    "year": "YEAR",
    "month": "MONTH",
    "day": "DAY",
    "hour": "HOUR",
    "minute": "MINUTE",
    "second": "SECOND",
    "quarter": "QUARTER",
    "week": "WEEK",
    "dayofweek": "DOW",
}


_BINOP_NODES = {
    "+": exp.Add,
    "-": exp.Sub,
    "*": exp.Mul,
    "/": exp.Div,
    "&": exp.DPipe,
    "^": exp.Pow,
    "=": exp.EQ,
    "<>": exp.NEQ,
    "<": exp.LT,
    "<=": exp.LTE,
    ">": exp.GT,
    ">=": exp.GTE,
    "AND": exp.And,
    "OR": exp.Or,
}


# sqlglot's generator prints the tree it is given verbatim — it does not re-insert
# parentheses that the tree's shape implies — so a manually built tree has to carry
# its own ``exp.Paren`` nodes. Binding power per node type, lowest first; anything
# absent (function calls, CASE, literals, columns) is self-delimiting and never needs
# wrapping. Non-associative operators additionally parenthesise an equal-precedence
# right operand, so ``a - (b - c)`` does not collapse into ``a - b - c``.
_PRECEDENCE: tuple[tuple[tuple[type, ...], int], ...] = (
    ((exp.Or,), 1),
    ((exp.And,), 2),
    ((exp.Not,), 3),
    ((exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Is, exp.Like, exp.Escape, exp.In), 4),
    ((exp.DPipe,), 5),
    ((exp.Add, exp.Sub), 6),
    ((exp.Mul, exp.Div, exp.Mod), 7),
)
_NON_ASSOCIATIVE = (exp.Sub, exp.Div, exp.Mod, exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)


def _binding_power(node: exp.Expression) -> int:
    for types, power in _PRECEDENCE:
        if isinstance(node, types):
            return power
    return 100


def _maybe_paren(child: exp.Expression, parent_power: int, tighter: bool) -> exp.Expression:
    """Wrap *child* in parentheses when the parent operator binds at least as tightly.

    *tighter* asks for the strict comparison used on the right operand of a
    non-associative operator, where equal precedence still needs the parentheses.
    """
    power = _binding_power(child)
    if power < parent_power or (tighter and power == parent_power):
        return exp.Paren(this=child)
    return child


def _concat(*parts: exp.Expression) -> exp.Expression:
    node = parts[0]
    for part in parts[1:]:
        node = exp.DPipe(this=node, expression=part)
    return node


def _case(cond: exp.Expression, then: exp.Expression, otherwise: Optional[exp.Expression]) -> exp.Case:
    return exp.Case(ifs=[exp.If(this=cond, true=then)], default=otherwise)


_LIKE_ESCAPE = "!"


def _text_search(
    text: exp.Expression, search: exp.Expression, *, prefix: str = "", suffix: str = ""
) -> exp.Expression:
    """Build ``text LIKE prefix || search || suffix`` with *search* matched literally.

    Sigma's Contains(), StartsWith(), and EndsWith() look for the exact text, and only
    its Like() reads ``%`` and ``_`` as wildcards, so both are escaped here. A literal
    with a backslash also needs the ESCAPE clause, because some engines (PostgreSQL)
    otherwise escape with a backslash. Other literals need no ESCAPE clause. A column
    is escaped when the SQL runs.
    """
    if isinstance(search, exp.Literal):
        value = search.this
        if any(char in value for char in ("%", "_", "\\")):
            for char in (_LIKE_ESCAPE, "%", "_"):
                value = value.replace(char, _LIKE_ESCAPE + char)
            # One literal, so that sqlglot can also render it for BigQuery, which has no ESCAPE.
            like = exp.Like(this=text, expression=exp.Literal.string(prefix + value + suffix))
            return exp.Escape(this=like, expression=exp.Literal.string(_LIKE_ESCAPE))
        escaped = False
    else:
        for char in (_LIKE_ESCAPE, "%", "_"):
            search = exp.func(
                "REPLACE", search, exp.Literal.string(char), exp.Literal.string(_LIKE_ESCAPE + char)
            )
        escaped = True
    parts = [exp.Literal.string(prefix)] if prefix else []
    parts.append(search)
    if suffix:
        parts.append(exp.Literal.string(suffix))
    like = exp.Like(this=text, expression=_concat(*parts))
    return exp.Escape(this=like, expression=exp.Literal.string(_LIKE_ESCAPE)) if escaped else like


def _within_group(
    percentile: exp.Expression, value: exp.Expression, *, discrete: bool = False
) -> exp.Expression:
    aggregate = exp.PercentileDisc if discrete else exp.PercentileCont
    return exp.WithinGroup(
        this=aggregate(this=percentile),
        expression=exp.Order(expressions=[value]),
    )


def _build_node(node: FormulaNode, dataset_alias: Optional[str]) -> exp.Expression:
    """Translate a Sigma AST node into an equivalent sqlglot expression node."""
    if isinstance(node, ColumnRef):
        column = exp.to_identifier(node.column, quoted=True)
        if node.table is not None and node.table != dataset_alias:
            return exp.column(column, exp.to_identifier(node.table, quoted=True))
        return exp.column(column)

    if isinstance(node, Literal):
        if node.kind == "string":
            return exp.Literal.string(str(node.value))
        if node.kind == "boolean":
            return exp.true() if node.value else exp.false()
        return exp.Literal.number(node.value)

    if isinstance(node, UnaryOp):
        inner = _build_node(node.operand, dataset_alias)
        if node.op == "NOT":
            return exp.Not(this=_maybe_paren(inner, _binding_power(exp.Not()), tighter=False))
        if node.op == "-":
            return exp.Neg(this=_maybe_paren(inner, 100, tighter=False))
        return inner  # unary plus is a no-op

    if isinstance(node, BinOp):
        builder = _BINOP_NODES.get(node.op)
        if builder is None:
            raise _NotTranslatable(f"No SQL mapping for operator {node.op!r}")
        # ``^`` and the boolean operators render as POWER(...)/AND/OR, which are either
        # self-delimiting or handled by the precedence table like any other operator.
        left = _build_node(node.left, dataset_alias)
        right = _build_node(node.right, dataset_alias)
        if builder is exp.Pow:
            return builder(this=left, expression=right)
        power = _binding_power(builder())
        return builder(
            this=_maybe_paren(left, power, tighter=False),
            expression=_maybe_paren(right, power, tighter=issubclass(builder, _NON_ASSOCIATIVE)),
        )

    if isinstance(node, FuncCall):
        return _build_call(node, dataset_alias)

    raise _NotTranslatable(f"Unknown node type: {node!r}")


def _build_string_slice(
    name: str, args: tuple[FormulaNode, ...], dataset_alias: Optional[str]
) -> exp.Expression:
    text = _build_node(args[0], dataset_alias)
    if name == "left" and len(args) == 2:
        return exp.Substring(this=text, start=exp.Literal.number(1), length=_build_node(args[1], dataset_alias))
    if name == "right" and len(args) == 2:
        length = _build_node(args[1], dataset_alias)
        start = exp.Add(
            this=exp.Sub(this=exp.func("LENGTH", text.copy()), expression=length.copy()),
            expression=exp.Literal.number(1),
        )
        return exp.Substring(this=text, start=start, length=length)
    if name in ("mid", "substring") and len(args) == 3:
        return exp.Substring(
            this=text,
            start=_build_node(args[1], dataset_alias),
            length=_build_node(args[2], dataset_alias),
        )
    if name in ("mid", "substring") and len(args) == 2:
        return exp.Substring(this=text, start=_build_node(args[1], dataset_alias))
    raise _NotTranslatable(f"Unsupported arity for {name}: {len(args)} args")


def _is_whole_number(node: exp.Expression) -> bool:
    """Whether *node* is an integer literal, optionally negated.

    Sigma truncates a decimal DateAdd() amount, while engines may round it, so
    an amount whose value is not known here is not translated.
    """
    negated = isinstance(node, exp.Neg)
    if negated:
        node = node.this
    if not isinstance(node, exp.Literal):
        return False
    digits = node.this
    if node.is_string:
        if negated or not node.meta.get("sigma_interval_amount"):
            return False
        digits = digits.removeprefix("-")
    return digits.isascii() and digits.isdigit()


def _build_call(node: FuncCall, dataset_alias: Optional[str]) -> exp.Expression:
    name = node.name.lower()
    args = node.args
    built = [_build_node(a, dataset_alias) for a in args]

    if name == "countdistinct" and len(args) == 1:
        return exp.Count(this=exp.Distinct(expressions=[built[0]]))
    if name == "median" and len(args) == 1:
        return _within_group(exp.Literal.number(0.5), built[0])
    if name in ("percentile", "percentilecont", "percentiledisc") and len(args) == 2:
        return _within_group(built[1], built[0], discrete=name == "percentiledisc")
    if name in ("variance", "var") and len(args) == 1:
        return exp.func("VAR_SAMP", built[0])
    if name in ("stddev", "standarddeviation") and len(args) == 1:
        return exp.func("STDDEV_SAMP", built[0])

    if name == "if" and len(args) >= 2:
        # Sigma's If() is variadic: If(c1, v1, c2, v2, ..., [else]). An odd
        # argument count means the last argument is the else value.
        has_else = len(built) % 2 == 1
        pairs = built[:-1] if has_else else built
        # A number or string in a condition position means the call is not a
        # valid condition/value list, e.g. If([A], 1, 2, 3); emitting
        # CASE WHEN 2 THEN 3 would be invalid SQL, so leave it untranslated.
        for cond in args[0 : len(pairs) : 2]:
            if isinstance(cond, Literal) and cond.kind != "boolean":
                raise _NotTranslatable(f"If() condition is a {cond.kind} literal")
        return exp.Case(
            ifs=[exp.If(this=pairs[i], true=pairs[i + 1]) for i in range(0, len(pairs), 2)],
            default=built[-1] if has_else else None,
        )
    if name == "nullif" and len(args) == 2:
        return exp.Nullif(this=built[0], expression=built[1])
    if name == "ifnull" and len(args) == 2:
        return exp.Coalesce(this=built[0], expressions=[built[1]])
    if name == "text" and len(args) == 1:
        # The value is the same, but the text can differ: Sigma's Text() and the
        # engine's CAST may format numbers and dates differently.
        return exp.Cast(this=built[0], to=exp.DataType.build("VARCHAR"))
    if name == "in" and len(args) >= 2:
        # Only a list of non-null literals: a NULL candidate makes SQL IN return
        # NULL on a miss where Sigma's In() returns False.
        if not all(
            isinstance(a, Literal)
            or (isinstance(a, UnaryOp) and a.op == "-" and isinstance(a.operand, Literal) and a.operand.kind == "number")
            for a in args[1:]
        ):
            raise _NotTranslatable("In() candidates must be literals")
        # IN binds like a comparison, so `[A] Or [B]` must keep its parentheses.
        this = _maybe_paren(built[0], _binding_power(exp.In()), tighter=True)
        return exp.In(this=this, expressions=built[1:])
    if name == "number" and len(args) == 1:
        return exp.Cast(this=built[0], to=exp.DataType.build("DOUBLE"))
    if name == "int" and len(args) == 1:
        # Sigma's Int() rounds down (Int(-3.2) = -4), which is FLOOR, not CAST AS INT.
        return exp.Floor(this=built[0])
    if name == "isnull" and len(args) == 1:
        return exp.Is(this=built[0], expression=exp.Null())
    if name == "isnotnull" and len(args) == 1:
        return exp.Not(this=exp.Is(this=built[0], expression=exp.Null()))

    if name == "sumif" and len(args) >= 2:
        # No ELSE: a group with no matching row sums to NULL, not 0.
        return exp.Sum(this=_case(exp.and_(*built[1:]), built[0], None))
    if name == "countif" and len(args) >= 1:
        return exp.Count(this=_case(exp.and_(*built), exp.Literal.number(1), None))
    if name == "countdistinctif" and len(args) >= 2:
        return exp.Count(
            this=exp.Distinct(expressions=[_case(exp.and_(*built[1:]), built[0], None)])
        )
    if name in ("avgif", "averageif") and len(args) >= 2:
        return exp.Avg(this=_case(exp.and_(*built[1:]), built[0], None))

    if name in ("left", "right", "mid", "substring") and args:
        return _build_string_slice(name, args, dataset_alias)

    if name == "concat" and built:
        return _concat(*built)

    if name == "contains" and len(args) == 2:
        return _text_search(built[0], built[1], prefix="%", suffix="%")
    if name == "startswith" and len(args) == 2:
        return _text_search(built[0], built[1], suffix="%")
    if name == "endswith" and len(args) == 2:
        return _text_search(built[0], built[1], prefix="%")
    if name == "replace" and len(args) == 3:
        return exp.func("REPLACE", *built)

    if name == "today" and not args:
        return exp.CurrentDate()
    if name == "now" and not args:
        return exp.CurrentTimestamp()
    if name == "null" and not args:
        return exp.Null()
    if name in _EXTRACT_PARTS and len(args) == 1:
        return exp.Extract(this=exp.var(_EXTRACT_PARTS[name]), expression=built[0])

    if name == "dateadd" and len(args) == 3:
        # DateAdd("day", 7, [Date]): the unit is a string literal and comes first.
        unit = args[0]
        if not (
            isinstance(unit, Literal)
            and unit.kind == "string"
            and str(unit.value).lower() in _DATE_ADD_UNITS
        ):
            raise _NotTranslatable(f"Unsupported DateAdd() unit: {unit!r}")
        if not _is_whole_number(built[1]):
            raise _NotTranslatable("DateAdd() amount must be a whole-number literal")
        return exp.DateAdd(this=built[2], expression=built[1], unit=exp.var(str(unit.value).upper()))

    if name in _DIRECT_FUNCTIONS:
        return exp.func(_DIRECT_FUNCTIONS[name], *built)

    raise _NotTranslatable(f"No SQL mapping for Sigma function {node.name!r}")


_REVERSE_AGG_FUNCTIONS = {
    "SUM": "Sum",
    "AVG": "Avg",
    "MIN": "Min",
    "MAX": "Max",
    "UPPER": "Upper",
    "LOWER": "Lower",
    "TRIM": "Trim",
    "ABS": "Abs",
    "ROUND": "Round",
    "CEIL": "Ceiling",
    "FLOOR": "Floor",
    "SQRT": "Sqrt",
    "POWER": "Power",
}

_REVERSE_EXTRACT_PARTS = {v: k.capitalize() for k, v in _EXTRACT_PARTS.items()}


def sql_to_sigma_formula(
    sql: str, dataset_alias: Optional[str] = None, *, dialect: str | type[Dialect] | None = PortableSQL,
    source_alias: Optional[str] = None,
    modeled_fields: Optional[set[str]] = None,
    modeled_dependencies: Optional[set[str]] = None,
    metric_field: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    """Best-effort translation from the given SQL dialect into Sigma formula syntax.

    Used only for fields/metrics that did not originate in Sigma (i.e. carry no
    ``SIGMA``-dialect expression to reuse verbatim). Returns ``None`` if *sql* cannot
    be parsed, or uses a SQL construct with no Sigma formula-language equivalent —
    callers should treat that as "not translatable", not fail the conversion.
    """
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001 - sqlglot raises several internal error types
        return None

    # SQLGlot represents INTERVAL -7 DAY as a string literal in these dialects.
    # Keep that exception local to interval syntax, including nested calls.
    # MySQL TIMESTAMPADD takes a plain amount, not an INTERVAL.
    reader = Dialect.get_or_raise(dialect)
    if isinstance(reader, (BigQuery, MySQL)):
        interval_calls = (exp.DateAdd, exp.TimestampAdd) if isinstance(reader, BigQuery) else (exp.DateAdd,)
        for call in tree.find_all(*interval_calls):
            if isinstance(call.expression, exp.Literal) and call.expression.is_string:
                call.expression.meta["sigma_interval_amount"] = True

    if metric_field is not None:
        # Only metric operands name declared fields. A field's own SQL
        # reads physical columns, and quoted names keep their spelling.
        for column in tree.find_all(exp.Column):
            if column.db or (column.table and column.table != dataset_alias):
                continue
            if isinstance(column.this, exp.Identifier) and not column.this.quoted:
                resolved = metric_field(column.name)
                if resolved is not None:
                    column.meta["sigma_modeled_field"] = resolved

    if source_alias and modeled_fields:
        # Explicit dataset.field dependencies name modeled siblings. Bare field
        # expressions remain source-column reads per Ossie's namespace contract.
        for column in list(tree.find_all(exp.Column)):
            if (len(column.parts) != 2 or column.table != dataset_alias
                    or column.table.casefold() == "source"):
                continue
            identifier = column.this
            matches = [name for name in modeled_fields if (
                name == identifier.name if identifier.args.get("quoted")
                else name.casefold() == identifier.name.casefold()
            )]
            if len(matches) == 1:
                column.meta["sigma_modeled_field"] = matches[0]
                if modeled_dependencies is not None:
                    modeled_dependencies.add(matches[0])
    try:
        return _render_sql_node(tree, dataset_alias, source_alias)
    except _NotTranslatable:
        return None


def _render_sql_node(
    node: exp.Expression, dataset_alias: Optional[str], source_alias: Optional[str] = None,
) -> str:
    if isinstance(node, exp.Column):
        if modeled_name := node.meta.get("sigma_modeled_field"):
            return f"[{modeled_name}]"
        parts = [p.name for p in node.parts]
        if len(parts) == 2:
            table, column = parts
            if table == dataset_alias or (source_alias and table.casefold() == "source"):
                return f"[{source_alias}/{column}]" if source_alias else f"[{column}]"
            return f"[{table}/{column}]"
        return f"[{source_alias}/{parts[-1]}]" if source_alias else f"[{parts[-1]}]"

    if isinstance(node, exp.Paren):
        return _render_sql_node(node.this, dataset_alias, source_alias)

    if isinstance(node, exp.Literal):
        if node.is_string:
            return '"' + node.this.replace('"', '""') + '"'
        return node.this

    if isinstance(node, exp.Boolean):
        return "TRUE" if node.this else "FALSE"

    if isinstance(node, exp.Null):
        return "Null()"

    if isinstance(node, exp.Median):
        if node.this is None or any(value is not None for key, value in node.args.items() if key != "this"):
            raise _NotTranslatable("MEDIAN requires a single value expression")
        return f"Median({_render_sql_node(node.this, dataset_alias, source_alias)})"

    if isinstance(node, exp.WithinGroup):
        aggregate, order = node.this, node.expression
        if not isinstance(aggregate, (exp.PercentileCont, exp.PercentileDisc)) or any(
            value is not None for key, value in aggregate.args.items() if key != "this"
        ):
            raise _NotTranslatable("Only single-argument ordered-set percentiles are mapped")
        if not isinstance(order, exp.Order) or len(order.expressions) != 1:
            raise _NotTranslatable("A percentile requires exactly one ordering expression")
        ordered = order.expressions[0]
        # Sigma's percentile functions always order ascending. Dropping DESC
        # would change the result, especially for discrete percentiles.
        if not isinstance(ordered, exp.Ordered) or ordered.args.get("desc"):
            raise _NotTranslatable("Descending percentile ordering has no Sigma equivalent")
        name = "PercentileDisc" if isinstance(aggregate, exp.PercentileDisc) else "PercentileCont"
        value = _render_sql_node(ordered.this, dataset_alias, source_alias)
        percentile = _render_sql_node(aggregate.this, dataset_alias, source_alias)
        return f"{name}({value}, {percentile})"

    if isinstance(node, exp.Count):
        inner = node.this
        if isinstance(inner, exp.Distinct) and len(inner.expressions) == 1:
            return f"CountDistinct({_render_sql_node(inner.expressions[0], dataset_alias, source_alias)})"
        if isinstance(inner, exp.Star):
            raise _NotTranslatable("COUNT(*) has no unambiguous Sigma column-based equivalent")
        return f"Count({_render_sql_node(inner, dataset_alias, source_alias)})"

    if isinstance(node, exp.Div):
        left = _render_sql_node(node.this, dataset_alias, source_alias)
        right = _render_sql_node(node.expression, dataset_alias, source_alias)
        return f"({left} / {right})"
    if isinstance(node, exp.Mul):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} * {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.Add):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} + {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.Sub):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} - {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.DPipe) or isinstance(node, exp.Concat):
        parts = node.flatten() if hasattr(node, "flatten") else [node.this, node.expression]
        return " & ".join(_render_sql_node(p, dataset_alias, source_alias) for p in parts)

    if isinstance(node, exp.EQ):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} = {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.NEQ):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} <> {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.GT):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} > {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.GTE):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} >= {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.LT):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} < {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.LTE):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} <= {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.And):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} AND {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.Or):
        return f"({_render_sql_node(node.this, dataset_alias, source_alias)} OR {_render_sql_node(node.expression, dataset_alias, source_alias)})"
    if isinstance(node, exp.Neg):
        inner = _render_sql_node(node.this, dataset_alias, source_alias)
        if isinstance(node.this, (exp.Column, exp.Literal)):
            return f"-{inner}"
        return f"-({inner})"
    if isinstance(node, exp.Not):
        return f"NOT ({_render_sql_node(node.this, dataset_alias, source_alias)})"

    if isinstance(node, exp.In):
        candidates = node.expressions
        if node.args.get("query") or node.args.get("unnest") or node.args.get("field") or not candidates:
            raise _NotTranslatable("IN over a subquery has no Sigma equivalent")
        # sqlglot keeps TRUE/FALSE as exp.Boolean and -1 as exp.Neg(Literal).
        if not all(
            isinstance(c, (exp.Literal, exp.Boolean))
            or (isinstance(c, exp.Neg) and isinstance(c.this, exp.Literal) and not c.this.is_string)
            for c in candidates
        ):
            raise _NotTranslatable("IN candidates other than non-null literals are not mapped")
        rendered = [_render_sql_node(c, dataset_alias, source_alias) for c in [node.this, *candidates]]
        return f"In({', '.join(rendered)})"

    if isinstance(node, exp.Is):
        inner = _render_sql_node(node.this, dataset_alias, source_alias)
        if isinstance(node.expression, exp.Null):
            return f"IsNull({inner})"
        # `x IS TRUE` / `x IS FALSE`: Sigma has no IS operator, but a boolean
        # operand is itself the predicate. This is how MetricFlow renders a
        # boolean dimension filter, so it is common in dbt-sourced documents.
        if isinstance(node.expression, exp.Boolean):
            return inner if node.expression.this else f"NOT ({inner})"
        raise _NotTranslatable("IS <non-null> has no Sigma equivalent")

    if isinstance(node, exp.Case):
        ifs = node.args.get("ifs", [])
        default = node.args.get("default")
        if node.args.get("this") is not None:
            raise _NotTranslatable("Simple CASE <expr> WHEN ... has no Sigma If() equivalent")
        if not ifs:
            raise _NotTranslatable("CASE with no WHEN branches")
        parts = []
        for branch in ifs:
            parts.append(_render_sql_node(branch.this, dataset_alias, source_alias))
            parts.append(_render_sql_node(branch.args["true"], dataset_alias, source_alias))
        # Sigma's If() is variadic and returns Null when the else argument is
        # omitted, matching CASE without ELSE.
        if default is not None:
            parts.append(_render_sql_node(default, dataset_alias, source_alias))
        return f"If({', '.join(parts)})"

    if isinstance(node, exp.If):
        # A bare `IF(cond, then, else)` -- BigQuery, Databricks, Spark, MySQL --
        # parses to exp.If rather than exp.Case. Sigma's If() is variadic and
        # returns Null when the else argument is omitted.
        parts = [
            _render_sql_node(node.this, dataset_alias, source_alias),
            _render_sql_node(node.args["true"], dataset_alias, source_alias),
        ]
        false_branch = node.args.get("false")
        if false_branch is not None:
            parts.append(_render_sql_node(false_branch, dataset_alias, source_alias))
        return f"If({', '.join(parts)})"

    if isinstance(node, exp.SafeDivide):
        # BigQuery SAFE_DIVIDE returns NULL on a zero or null denominator, which
        # is also what Sigma's division operator does.
        left = _render_sql_node(node.this, dataset_alias, source_alias)
        right = _render_sql_node(node.expression, dataset_alias, source_alias)
        return f"({left} / {right})"

    if isinstance(node, exp.Nullif):
        # Sigma has a native NullIf(), which evaluates its first argument once.
        return f"NullIf({_render_sql_node(node.this, dataset_alias, source_alias)}, {_render_sql_node(node.expression, dataset_alias, source_alias)})"

    if isinstance(node, exp.Coalesce) and len(node.expressions) == 1:
        return f"IfNull({_render_sql_node(node.this, dataset_alias, source_alias)}, {_render_sql_node(node.expressions[0], dataset_alias, source_alias)})"

    if isinstance(node, exp.Cast) and not isinstance(node, exp.TryCast):
        # Only a cast to an unsized text type has a Sigma equivalent (Text()). A
        # length such as CHAR(1) truncates, which Text() would not; that and other
        # target types fall through to the not-translatable error below.
        if node.to.is_type(*exp.DataType.TEXT_TYPES) and not node.to.expressions:
            return f"Text({_render_sql_node(node.this, dataset_alias, source_alias)})"
        # An unsized floating-point cast is Number(). Integer and DECIMAL/NUMBER casts
        # round to a scale (DECIMAL and NUMBER default to scale 0), so they are not.
        if node.to.is_type(*exp.DataType.FLOAT_TYPES) and not node.to.expressions:
            return f"Number({_render_sql_node(node.this, dataset_alias, source_alias)})"

    # Databricks DATEADD is parsed as exp.TimestampAdd.
    if isinstance(node, (exp.DateAdd, exp.TimestampAdd)):
        unit, amount = node.args.get("unit"), node.expression
        if not isinstance(unit, exp.Var) or unit.name.lower() not in _DATE_ADD_UNITS:
            raise _NotTranslatable("Unsupported DATEADD part")
        if not _is_whole_number(amount):
            raise _NotTranslatable("DATEADD amount must be a whole-number literal")
        count = f"-{amount.this.this}" if isinstance(amount, exp.Neg) else amount.this
        return f'DateAdd("{unit.name.lower()}", {count}, {_render_sql_node(node.this, dataset_alias, source_alias)})'

    if isinstance(node, exp.CurrentDate):
        return "Today()"
    if isinstance(node, exp.CurrentTimestamp):
        return "Now()"

    if isinstance(node, exp.Extract):
        part = node.this.name.upper() if hasattr(node.this, "name") else str(node.this).upper()
        sigma_part = _REVERSE_EXTRACT_PARTS.get(part)
        if sigma_part is not None:
            return f"{sigma_part}({_render_sql_node(node.expression, dataset_alias, source_alias)})"
        raise _NotTranslatable(f"Unsupported EXTRACT part: {part}")

    func_name = node.__class__.__name__.upper()
    if func_name in _REVERSE_AGG_FUNCTIONS and hasattr(node, "this"):
        if any(value is not None for key, value in node.args.items()
               if key not in ("this", "expressions")):
            raise _NotTranslatable(f"Unsupported SQL arguments for {func_name}")
        sigma_name = _REVERSE_AGG_FUNCTIONS[func_name]
        args = [node.this] + list(getattr(node, "expressions", []) or [])
        rendered = [_render_sql_node(a, dataset_alias, source_alias) for a in args if a is not None]
        return f"{sigma_name}({', '.join(rendered)})"

    raise _NotTranslatable(f"No Sigma formula equivalent for SQL node {node.__class__.__name__}")


def to_sqlglot(node: FormulaNode, dataset_alias: Optional[str] = None) -> Optional[exp.Expression]:
    """Translate *node* into a sqlglot expression tree, or ``None`` if untranslatable."""
    try:
        return _build_node(node, dataset_alias)
    except _NotTranslatable:
        return None


def to_sql(
    node: FormulaNode, dataset_alias: Optional[str] = None, dialect: str | type[Dialect] = PortableSQL
) -> Optional[str]:
    """Render *node* as SQL in *dialect* (:class:`PortableSQL` by default),
    or return ``None`` if it uses a construct with no portable SQL equivalent (e.g. a
    table-calculation function like ``RunningSum`` that depends on UI-configured
    partition/order context Sigma does not pass as formula arguments).

    *dataset_alias* is the name of the dataset the expression is being rendered for;
    column references qualified with that same table name are rendered unqualified
    (since the expression lives inside that dataset's own scope), while references
    to any other table are rendered as ``"other_table"."column"``.
    """
    tree = to_sqlglot(node, dataset_alias)
    return None if tree is None else tree.sql(dialect=dialect)


def to_ansi_sql(node: FormulaNode, dataset_alias: Optional[str] = None) -> Optional[str]:
    """Render *node* as ANSI SQL. See :func:`to_sql`."""
    return to_sql(node, dataset_alias=dataset_alias)
