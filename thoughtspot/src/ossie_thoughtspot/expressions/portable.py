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

**sqlglot parses; it does not validate.** It accepts 18 of the 25 expressions in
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
#: substitutable and its NULL behaviour to match. The first nineteen are the
#: rows the single-call matcher reached before this module existed. The rest:
#:
#: - COALESCE: nested `ifnull` returns the first non-null argument, exactly.
#: - NULLIF(a, b): `if ( a = b ) then null else a`. A NULL on either side makes
#:   the condition not true, so `a` is returned, which is SQL's answer in each
#:   case. The same pattern as NULLIFZERO, and the faithful denominator guard
#:   (`safe_divide` is not: it returns 0).
#: - YEAR: `year ( x )`, NULL in, NULL out.
_VETTED_CALLS = frozenset({
    "SUM(expr)", "COUNT(expr)", "AVG(expr)", "MIN(expr)", "MAX(expr)",
    "STDDEV(expr)", "STDDEV_POP(expr)", "STDDEV_SAMP(expr)",
    "VARIANCE(expr)", "VAR_POP(expr)", "VAR_SAMP(expr)", "MEDIAN(expr)",
    "APPROX_COUNT_DISTINCT(expr)",
    "LOWER(str)", "UPPER(str)", "ABS(x)",
    "ZEROIFNULL(expr)", "NULLIFZERO(expr)",
    "COALESCE(expr1, expr2, ...)", "NULLIF(expr1, expr2)", "YEAR(date_expr)",
})

#: Nodes whose rendering is already delimited, so embedding it in an operator
#: or a template cannot regroup it. Everything else is parenthesised as an
#: operand: a catalog template may expand into a conditional or arithmetic
#: (`if ( {0} = 0 ) then null else {0}`), and `and`, `or` and `between` share
#: a keyword, so relying on ThoughtSpot's precedence to agree with SQL's is a
#: guess this module does not make.
_SELF_DELIMITED = (exp.Column, exp.Literal, exp.Null, exp.Boolean, exp.Paren, exp.Case,
                   *_NULLARY)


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
    INT64 only: a DOUBLE operand is rejected at import (ts-cli probe record
    section 7). Column types are not visible here, so this follows ts-cli's
    `sql_forms.sqlf_mod`:

    - both operands integer literals: native `mod`;
    - either operand aggregated: native `mod`, because a row-level
      `sql_double_op` cannot wrap an aggregate;
    - otherwise the warehouse's own MOD through `sql_double_op`, exact for any
      numeric type.

    The catalog's `%` and `MOD(x, y)` rows give `mod ( )` unconditionally, so
    they are not used here, as with ROUND.
    """
    left, right = node.this, node.expression
    args = [operand(left), operand(right)]
    if (all(_is_integer_literal(side) for side in (left, right))
            or any(side.find(exp.AggFunc) is not None for side in (left, right))):
        return f"mod ( {args[0]} , {args[1]} )"
    return emit_passthrough(_MOD_PASSTHROUGH, args, log, object_ref=object_ref)


def _lower(node: exp.Expression, resolve: Resolver, log: IssueLog, *, object_ref: str,
           resolve_reference=None) -> str:
    """One node to ThoughtSpot formula text, or `_Refused` / `_Unresolved`."""
    def recur(child):
        return _lower(child, resolve, log, object_ref=object_ref,
                      resolve_reference=resolve_reference)

    def operand(child):
        text = recur(child)
        return text if isinstance(child, _SELF_DELIMITED) else f"({text})"

    def render(key, children):
        return _render(key, [operand(c) for c in children], log, object_ref=object_ref)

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

    if isinstance(node, exp.Count):
        inner = node.this
        if isinstance(inner, exp.Star):
            # The catalog's COUNT(*) note describes using the dataset's
            # `primary_key`, and nothing implements it; the row count is also
            # expressible as `count ( 1 )`, which is what this repository's
            # other translators emit and which needs no declaration to be
            # correct. Picking between them is a semantic decision, not a
            # lowering detail, so it is refused here rather than guessed.
            raise _Refused(
                "COUNT(*) has no agreed ThoughtSpot form: the catalog describes "
                "count over a declared primary_key, which is unimplemented, and "
                "count ( 1 ) is the alternative"
            )
        if isinstance(inner, exp.Distinct):
            operands = inner.expressions
            if len(operands) != 1:
                raise _Refused("COUNT(DISTINCT) needs exactly one operand")
            return render("COUNT(DISTINCT expr)", operands)
        return render("COUNT(expr)", [inner])

    if isinstance(node, exp.Distinct):
        raise _Refused("a DISTINCT modifier outside COUNT")

    if isinstance(node, exp.DPipe):
        return render("str1 || str2", [node.left, node.right])

    if isinstance(node, exp.Between):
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

    if isinstance(node, exp.ILike):
        return render("str ILIKE pattern", [node.this, node.expression])

    if isinstance(node, exp.Like):
        # The catalog's template for LIKE is "per-pattern-shape -- see note":
        # the ThoughtSpot form depends on where the wildcards sit (begins_with,
        # contains, ...), which a template cannot express. Refused rather than
        # rendered from a placeholder that is not a formula.
        raise _Refused("LIKE needs a per-pattern ThoughtSpot form the catalog states in prose")

    if isinstance(node, exp.Round):
        return _lower_round(node, operand, log, object_ref=object_ref)

    if isinstance(node, exp.Func) and not isinstance(node, exp.If):
        # `exp.If` is sqlglot's node for IF() and IIF(), and CASE branches are
        # read above without reaching here; neither function is vetted.
        name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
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


def _refuse_on_sight(expr: str) -> str | None:
    for pattern, reason in _REFUSE_ON_SIGHT:
        if pattern.search(expr):
            return reason
    return None


def lower_portable(
    expr: str, resolve: Resolver, log: IssueLog, *, object_ref: str,
    resolve_reference=None,
) -> str | None:
    """One portable expression as a ThoughtSpot formula, or None with an issue logged."""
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
        tree = sqlglot.parse_one(expr, read=None)
    except Exception:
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
    try:
        return _lower(tree, resolve, log, object_ref=object_ref,
                      resolve_reference=resolve_reference)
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
