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

"""The reverse-direction inventory: ThoughtSpot functions with no counterpart in the
Ossie specification.

`CATALOG` (catalog.py) is the specification's own inventory, Ossie construct -> ThoughtSpot
rendering. This module is the other half of a bidirectional converter: ThoughtSpot's own
native functions that the 146-row `CATALOG` never targets, sourced from the "Reverse
direction (ThoughtSpot -> Ossie)" section of
docs/ossie/ts-ossie-function-mapping.md (thoughtspot-agent-skills repo, not vendored here) —
its three sub-sections (conditional aggregates and arithmetic helpers; window, LOD and
semi-additive functions; runtime, display and calendar concepts).

One governing idea shapes the whole module: prefer composition over the stash. Most of ThoughtSpot's
apparently-proprietary functions are sugar over constructs the specification already has
(`sum_if` -> `SUM(CASE WHEN ...)`, `safe_divide` -> `COALESCE(a / NULLIF(b, 0), 0)`,
`group_sum` over a fixed grain -> `SUM(x) OVER (PARTITION BY attr)`). The stash
(`custom_extensions` + issue) is for what genuinely has no expression — a short
list dominated by *runtime* concepts (parameters, signed-in-user identity, display markup,
fiscal calendars), not by missing mathematics.

Four dispositions, not the forward module's three
------------------------------------------------------------------------------------------
`Classification` (catalog.py's DIRECT/PASSTHROUGH/UNMAPPABLE) does not fit this direction
cleanly, so this module defines its own `ReverseDisposition` rather than bending it (as
instructed): a reverse row can compose fully, compose *partially* (with a real fidelity
loss that still deserves an issue and a preserved verbatim rendering), resolve to
the Ossie `nonportable_dialects[]` mechanism instead of a portable expression at all, or have no
expression whatsoever.

    COMPOSE   a full Ossie expression is produced. May still carry a caveat issue (locale
              dependence, a week-start-day or DAYOFWEEK-base assumption) without being lossy
              in the way PARTIAL is — the composition is exact, the caveat is about the
              *specification's* own portability, not about this construct's translation.
    PARTIAL   defined, and deliberately UNUSED since 2026-11-16. It meant "a real Ossie
              expression, provably incomplete", and the `moving_*`/`cumulative_*` family
              was its only member: the frame and order translated exactly, the partition
              did not. A live probe settled that this is not an approximation but a
              different answer — ThoughtSpot injects the partition from the query, so an
              OVER clause with none means one partition over everything, i.e. a running
              total across every dimension value where ThoughtSpot computes one per
              value. Those rows are STASH now.

              The disposition is kept because the CONCEPT may recur, but adopting it
              again needs an answer to the question that retired it: an Ossie
              `Expression` has exactly two fields, `sql` and `nonportable_dialects`, and no way to
              mark either as approximate — so the caveat stays in our issue log while
              the incomplete SQL travels to the consumer. Emit a partial expression only
              where that asymmetry is acceptable.
    DIALECT   the construct's natural home is the Ossie `nonportable_dialects[]` mechanism, not a
              portable expression — the eleven `sql_*_op` / `sql_*_aggregate_op` names. No
              ANSI_SQL sibling is ever emitted for these (the document is explicit: raw
              warehouse SQL's portability is exactly what is unknown).
    STASH     no Ossie expression exists at all. Always logs an ERROR (mirroring
              `emit_unmappable`'s severity choice for the same "no representation, preserved
              only for roundtrip" shape) and the caller should attach a THOUGHTSPOT
              dialect entry with the verbatim call.

Argument abstraction level
------------------------------------------------------------------------------------------
`translate_thoughtspot(name, args, log, *, object_ref, ...)` takes `args` as already-
extracted operand strings, exactly the abstraction level `emit_direct`/`emit_passthrough`
take in the forward direction (never raw ThoughtSpot formula text with nested calls or
brace/quote syntax to parse) — no expression parser exists yet, so there is nothing to parse
from either direction yet. A caller with a real parsed formula tree supplies the resolved
operand strings positionally.

`translate_thoughtspot` carries `object_ref` as a required keyword-only parameter beyond the
plain `(name, args, log)` shape: `IssueLog.add` requires it, the same shape
`emit_passthrough`/`emit_unmappable` already use for the identical reason. A second keyword-
only parameter, `connection_dialect`, is added for the DIALECT family only (see
`_dispatch_sql_op`) — the document itself says resolving these needs the connection's own
dialect, which is not derivable from a bare function name and argument list.

Two constructs are cross-cutting rather than name-keyed, so they are not `REVERSE` entries
looked up by `name` at all:

- **The fiscal-calendar argument.** The document describes this as "the rest of the fiscal
  family" without enumerating every date function it can decorate, so `translate_thoughtspot`
  checks for a trailing literal `fiscal` argument up front, for any `name` at all, before
  falling through to a normal lookup.
- **The runtime-parameter reference.** A bracketed name (`[Discount Threshold]`) is
  syntactically identical to an ordinary column reference (`[Table::Column]`) — this module
  has no model metadata to tell the two apart, so there is no way to safely auto-detect it in
  `translate_thoughtspot`. `stash_runtime_parameter` is exposed separately; the caller (which
  does have the model's declared parameter list) invokes it directly once it has confirmed
  the name in hand is a declared parameter and not a column.

Two more are shape-dependent rather than purely name-keyed, and use `ReverseConstruct`'s
`dispatch_fn` escape hatch (full control over composing vs. stashing, bypassing the
declarative `template`/`compose_fn` path entirely): `group_aggregate` and its four named
shorthands (`group_sum`, `group_count`, `group_stddev`, `group_variance`), whose disposition
depends on the shape of the grouping and filter arguments (see `_compose_grouped`); and the
eleven `sql_*_op` names, whose disposition depends on whether the caller can supply
`connection_dialect` (see `_dispatch_sql_op`). `concat` is a third, narrower case: plain
`concat` has a spec counterpart already in `CATALOG` and is not this module's concern at all
(returns `None`, no issue) — only the ThoughtSpot hyperlink-markup content pattern inside its
string arguments (`{caption}` / `{/caption}`) is reverse-inventory territory.
"""
import functools
import re
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .catalog import CATALOG
from ..constants import (
    DIALECT,
    GROUP_AGGREGATE_CALL_NAMES,
    GROUP_SHORTHAND_AGGREGATES,
    PORTABLE_DIALECT,
)
from ..issues import IssueLog, Severity


class ReverseDisposition(str, Enum):
    """How a ThoughtSpot-only construct reaches an Ossie document. See the module
    docstring's "Four dispositions" section for the full reasoning behind each.
    """

    COMPOSE = "compose"
    PARTIAL = "partial"
    DIALECT = "dialect"
    STASH = "stash"


# A dispatch_fn takes (args, log, object_ref, connection_dialect) and returns the composed
# Ossie expression, or None if it decides — internally, based on argument shape — to stash
# instead. It owns its own issue logging; disposition on such a row is documentation only.
DispatchFn = Callable[[list, IssueLog, str, str | None], str | None]
ComposeFn = Callable[[list], str]


@dataclass(frozen=True)
class ReverseConstruct:
    """One row of the reverse-direction inventory.

    `thoughtspot_name`  the construct as ThoughtSpot spells it, e.g. "sum_if". May be a
                         synthetic, non-callable key for a construct the document describes
                         by content pattern rather than by name (e.g. the hyperlink-markup
                         row) — always documented as such at the registration site.
    `disposition`       see `ReverseDisposition`.
    `template`          for a plain positional COMPOSE/PARTIAL row: the Ossie expression
                         with {0}, {1}, ... placeholders, rendered via `str.format`. Mutually
                         exclusive with `compose_fn` and unused when `dispatch_fn` is set.
    `compose_fn`        for a COMPOSE/PARTIAL row whose composition is not a simple
                         positional substitution (variable arity, a transform on an
                         argument's literal value). Takes precedence over `template`.
    `dispatch_fn`       full override: decides composing vs. stashing itself from argument
                         shape, and does its own issue logging. When set, `disposition`
                         above is documentation only and no other field is validated.
    `issue_code`        `IssueLog.add(code=...)` for this row's issue — never a
                         bare "untranslatable" message.
    `issue_severity`    WARNING for a COMPOSE-with-caveat or PARTIAL row (something usable
                         is still produced); ERROR for STASH (nothing is — mirrors
                         `emit_unmappable`'s choice for the same "no representation" shape).
    `issue_message`     may contain a `{name}` placeholder, filled with the actual
                         ThoughtSpot name/reference at translation time — the same message
                         template serves every case sharing one reason (the five identity
                         functions, the fiscal-calendar family).
    `note`               the row's caveat, traceable to the document, same convention as
                         catalog.py's `Construct.note`.
    """

    thoughtspot_name: str
    disposition: ReverseDisposition
    template: str | None = None
    compose_fn: ComposeFn | None = None
    dispatch_fn: DispatchFn | None = None
    issue_code: str = ""
    issue_severity: Severity = Severity.WARNING
    issue_message: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        if self.dispatch_fn is not None:
            # Full custom control - no further shape validation applies (see class docstring).
            return
        needs_body = self.disposition in (ReverseDisposition.COMPOSE, ReverseDisposition.PARTIAL)
        has_body = self.template is not None or self.compose_fn is not None
        if needs_body and not has_body:
            raise ValueError(
                f"{self.thoughtspot_name}: a {self.disposition.value} row needs a "
                "template or compose_fn"
            )
        if not needs_body and has_body:
            raise ValueError(
                f"{self.thoughtspot_name}: a {self.disposition.value} row must not carry "
                "a template or compose_fn"
            )
        if self.disposition in (ReverseDisposition.PARTIAL, ReverseDisposition.STASH) and not self.issue_message:
            raise ValueError(
                f"{self.thoughtspot_name}: a {self.disposition.value} row must carry an "
                "issue message — never a bare 'untranslatable'"
            )


REVERSE: dict[str, ReverseConstruct] = {}

_PLACEHOLDER_RE = re.compile(r"\{(\d+)\}")


def _placeholder_count(template: str) -> int:
    indices = {int(m) for m in _PLACEHOLDER_RE.findall(template)}
    return max(indices) + 1 if indices else 0


def _render(construct: ReverseConstruct, args: list[str]) -> str:
    if construct.compose_fn is not None:
        return construct.compose_fn(args)
    expected = _placeholder_count(construct.template)
    if len(args) != expected:
        plural = "argument" if expected == 1 else "arguments"
        raise ValueError(f"{construct.thoughtspot_name} expects {expected} {plural}, got {len(args)}")
    return construct.template.format(*args)


def _apply_stash(construct: ReverseConstruct, name: str, log: IssueLog, *, object_ref: str) -> None:
    log.add(
        code=construct.issue_code,
        severity=construct.issue_severity,
        message=construct.issue_message.format(name=name),
        object_ref=object_ref,
    )
    return None


# --------------------------------------------------------------------------
# Conditional aggregates and arithmetic helpers — 28 names, all COMPOSE.
# Source: docs/ossie/ts-ossie-function-mapping.md, "Reverse direction ->
# Conditional aggregates and arithmetic helpers".
# --------------------------------------------------------------------------

for _name, _agg in (
    ("sum_if", "SUM"),
    ("count_if", "COUNT"),
    ("average_if", "AVG"),
    ("min_if", "MIN"),
    ("max_if", "MAX"),
    ("stddev_if", "STDDEV"),
    ("variance_if", "VARIANCE"),
):
    REVERSE[_name] = ReverseConstruct(
        thoughtspot_name=_name,
        disposition=ReverseDisposition.COMPOSE,
        template=f"{_agg}(CASE WHEN {{0}} THEN {{1}} END)",
        note=f"{_name} ( cond , x ) -> {_agg}(CASE WHEN cond THEN x END).",
    )

REVERSE["unique_count_if"] = ReverseConstruct(
    thoughtspot_name="unique_count_if",
    disposition=ReverseDisposition.COMPOSE,
    template="COUNT(DISTINCT CASE WHEN {0} THEN {1} END)",
    note="unique_count_if ( cond , x ) -> COUNT(DISTINCT CASE WHEN cond THEN x END).",
)

REVERSE["unique count"] = ReverseConstruct(
    thoughtspot_name="unique count",
    disposition=ReverseDisposition.COMPOSE,
    template="COUNT(DISTINCT {0})",
    note="ThoughtSpot's own spelling has a space, not an underscore.",
)

REVERSE["safe_divide"] = ReverseConstruct(
    thoughtspot_name="safe_divide",
    disposition=ReverseDisposition.COMPOSE,
    template="COALESCE({0} / NULLIF({1}, 0), 0)",
    note="The zero-not-null result is preserved by the explicit COALESCE.",
)

REVERSE["pow"] = ReverseConstruct(
    thoughtspot_name="pow", disposition=ReverseDisposition.COMPOSE, template="POWER({0}, {1})",
)
REVERSE["log2"] = ReverseConstruct(
    thoughtspot_name="log2", disposition=ReverseDisposition.COMPOSE, template="LOG(2, {0})",
)
REVERSE["strlen"] = ReverseConstruct(
    thoughtspot_name="strlen", disposition=ReverseDisposition.COMPOSE, template="LENGTH({0})",
)
REVERSE["strpos"] = ReverseConstruct(
    thoughtspot_name="strpos",
    disposition=ReverseDisposition.COMPOSE,
    template="POSITION({1} IN {0})",
    note="ThoughtSpot strpos(s, sub) -> Ossie POSITION(sub IN s); operand order reverses.",
)
REVERSE["substr"] = ReverseConstruct(
    thoughtspot_name="substr",
    disposition=ReverseDisposition.COMPOSE,
    template="SUBSTRING({0}, {1} + 1, {2})",
    note="ThoughtSpot's substr is 0-based; the +1 is mandatory going this way.",
)
REVERSE["left"] = ReverseConstruct(
    thoughtspot_name="left", disposition=ReverseDisposition.COMPOSE, template="LEFT({0}, {1})",
)
REVERSE["right"] = ReverseConstruct(
    thoughtspot_name="right", disposition=ReverseDisposition.COMPOSE, template="RIGHT({0}, {1})",
)

for _name in ("sin", "cos", "tan"):
    REVERSE[_name] = ReverseConstruct(
        thoughtspot_name=_name,
        disposition=ReverseDisposition.COMPOSE,
        template=f"{_name.upper()}(RADIANS({{0}}))",
        note="ThoughtSpot trigonometry is in degrees; the conversion reverses.",
    )
for _name in ("asin", "acos", "atan"):
    REVERSE[_name] = ReverseConstruct(
        thoughtspot_name=_name,
        disposition=ReverseDisposition.COMPOSE,
        template=f"DEGREES({_name.upper()}({{0}}))",
        note="ThoughtSpot's inverse trig functions return degrees.",
    )

REVERSE["to_integer"] = ReverseConstruct(
    thoughtspot_name="to_integer", disposition=ReverseDisposition.COMPOSE, template="CAST({0} AS INTEGER)",
)
REVERSE["to_double"] = ReverseConstruct(
    thoughtspot_name="to_double", disposition=ReverseDisposition.COMPOSE, template="CAST({0} AS DOUBLE)",
)
REVERSE["to_string"] = ReverseConstruct(
    thoughtspot_name="to_string", disposition=ReverseDisposition.COMPOSE, template="CAST({0} AS VARCHAR)",
)
REVERSE["to_date"] = ReverseConstruct(
    thoughtspot_name="to_date",
    disposition=ReverseDisposition.COMPOSE,
    template="TO_DATE({0}, {1})",
    issue_code="TS-EXPR-FORMAT-TOKENS-PASSTHROUGH",
    issue_severity=Severity.INFO,
    issue_message=(
        "{name}'s format string is passed through verbatim, not mechanically translated "
        "through the TO_DATE/TO_CHAR format-token table — no expression parser exists yet "
        "to do that translation. TO_DATE(s, format) is EXPERIMENTAL on the Ossie side."
    ),
    note="Judgment call: format-token reversal is deferred until an expression parser exists to do the translation.",
)
REVERSE["if"] = ReverseConstruct(
    thoughtspot_name="if",
    disposition=ReverseDisposition.COMPOSE,
    template="CASE WHEN {0} THEN {1} ELSE {2} END",
    note="if ( c ) then a else b -> CASE WHEN c THEN a ELSE b END, or IF(c, a, b).",
)


# --------------------------------------------------------------------------
# Window, LOD and semi-additive functions.
# Source: "Reverse direction -> Window, LOD and semi-additive functions".
# --------------------------------------------------------------------------

def _direction_keyword(literal: str) -> str:
    bare = literal.strip().strip("'\"").lower()
    if not bare.startswith(("asc", "desc")):
        raise ValueError(f"unrecognised rank direction literal: {literal!r}")
    return "DESC" if bare.startswith("desc") else "ASC"


def _compose_rank(args: list[str]) -> str:
    if len(args) != 2:
        raise ValueError(f"rank expects 2 arguments, got {len(args)}")
    agg, direction = args
    return f"RANK() OVER (ORDER BY {agg} {_direction_keyword(direction)})"


def _compose_rank_percentile(args: list[str]) -> str:
    if len(args) != 2:
        raise ValueError(f"rank_percentile expects 2 arguments, got {len(args)}")
    agg, direction = args
    return f"(1.0 - PERCENT_RANK() OVER (ORDER BY {agg} {_direction_keyword(direction)})) * 100"


REVERSE["rank"] = ReverseConstruct(
    thoughtspot_name="rank", disposition=ReverseDisposition.COMPOSE, compose_fn=_compose_rank,
    note="Global, ORDER-BY-only shape only — rank's arity is fixed at exactly two "
         "(live-confirmed), so there is never a partition to lose in this direction.",
)
REVERSE["rank_percentile"] = ReverseConstruct(
    thoughtspot_name="rank_percentile",
    disposition=ReverseDisposition.COMPOSE,
    compose_fn=_compose_rank_percentile,
    note="Scale (0-100 -> 0-1) and inversion both reverse.",
)


def _frame_start_bound(num_backward: str) -> str:
    """`moving_*`'s second argument -> the frame's START bound.

    It counts rows BACKWARD, so a positive value is `PRECEDING`. Negative is
    legal and means the window opens after the current row -- the live-confirmed
    LEAD idiom, `moving_max(m, -1, 1, ord)`, is exactly one row ahead.
    """
    n = int(num_backward.strip())
    if n > 0:
        return f"{n} PRECEDING"
    if n == 0:
        return "CURRENT ROW"
    return f"{-n} FOLLOWING"


def _frame_end_bound(num_forward: str) -> str:
    """`moving_*`'s third argument -> the frame's END bound.

    It counts rows FORWARD, so the sign means the OPPOSITE of the start bound's:
    a positive value is `FOLLOWING`. Both bounds shared one function until now,
    and every window with a non-zero forward count came out wrong --
    `moving_average(m, 2, 3, ord)` emitted `BETWEEN 2 PRECEDING AND 3 PRECEDING`,
    which is valid SQL over the wrong five rows rather than a loud failure, and
    `(m, 0, 5, ord)` emitted `BETWEEN CURRENT ROW AND 5 PRECEDING`, which no
    engine will run. Only a forward count of 0 was unaffected, which is why the
    pinned test case did not show it.
    """
    n = int(num_forward.strip())
    if n > 0:
        return f"{n} FOLLOWING"
    if n == 0:
        return "CURRENT ROW"
    return f"{-n} PRECEDING"


_DYNAMIC_PARTITION_ISSUE = (
    "{name} has no portable expression: ThoughtSpot injects the PARTITION BY from the "
    "query's own dimensions, minus the order columns, so the same formula means a "
    "different thing in every search. Live-probed on a cluster 2026-11-16 -- one "
    "`moving_sum(m, 1, 0, ts)` compiled to `partition by CATEGORY` when the query "
    "grouped by Category and `partition by BRAND` when it grouped by Brand. "
    "Preserved verbatim for roundtrip."
)


# The frame convention `moving_*` uses, kept as a record rather than as code.
#
# Nothing renders these frames any more (see the STASH registration below: the
# partition is the query's, so the whole clause is refused), but the convention
# cost a real bug to establish and the next implementer should not have to
# rediscover it.
#
# **The two offsets count in OPPOSITE directions.** `moving_average(measure,
# num_backward, num_forward, order...)` -- argument 2 counts rows BACKWARD, so a
# positive value is PRECEDING; argument 3 counts rows FORWARD, so a positive
# value is FOLLOWING. The argument names are the whole argument: a positive
# value cannot mean PRECEDING in both.
#
# Until 2026-09 both bounds shared one "positive means PRECEDING" rule, which
# made every window with a non-zero forward count read the wrong rows -- valid
# SQL, wrong answer, and the test of the day asserted the misreading as fact.
#
# Worked examples under the corrected rule:
#
#     moving_average(m, 1, -1, ord) -> ROWS BETWEEN 1 PRECEDING AND 1 PRECEDING
#     moving_average(m, 3,  0, d)   -> ROWS BETWEEN 3 PRECEDING AND CURRENT ROW
#     moving_average(m, 2,  3, d)   -> ROWS BETWEEN 2 PRECEDING AND 3 FOLLOWING
#     moving_max(m, -1, 1, ord)     -> ROWS BETWEEN 1 FOLLOWING AND 1 FOLLOWING
#     moving_min(m, 0, 0, ord)      -> ROWS BETWEEN CURRENT ROW AND CURRENT ROW


def _make_cumulative_dispatch(agg: str, source_name: str):
    """`cumulative_*` splits into an exact form and a refused one.

    With NO order columns the window is `OVER ()` -- the whole result set, no
    partition and no order -- which has one meaning and translates exactly.
    Live-probed 2026-11-16: `cumulative_sum(m)` compiled to `sum(...) over ()`
    whether the query grouped by Category alone or by Category and Date.

    With order columns ThoughtSpot still injects the partition from the query,
    so the composed expression would be a different number rather than an
    approximate one. See `_DYNAMIC_PARTITION_ISSUE`.
    """
    def _dispatch(
        args: list[str], log: IssueLog, object_ref: str, connection_dialect: str | None
    ) -> str | None:
        if not args:
            raise ValueError(f"{source_name} expects at least 1 argument (m), got 0")
        if len(args) == 1:
            return f"{agg}({args[0]}) OVER ()"
        log.add(
            code="TS-EXPR-DYNAMIC-PARTITION",
            severity=Severity.ERROR,
            message=_DYNAMIC_PARTITION_ISSUE.format(name=source_name),
            object_ref=object_ref,
        )
        return None
    return _dispatch


for _agg in ("SUM", "AVERAGE", "MAX", "MIN"):
    _ansi_agg = "AVG" if _agg == "AVERAGE" else _agg
    # Refused, not approximated. Emitting the frame without the partition is
    # not a partial answer, it is a different one: no PARTITION BY means one
    # partition over the whole result, i.e. a running total across every
    # dimension value where ThoughtSpot computes one per value. An Ossie
    # `Expression` has exactly two fields, `sql` and `nonportable_dialects`, with no way
    # to mark either as approximate -- so a warning stays in our log while
    # the wrong SQL travels to the consumer.
    REVERSE[f"moving_{_agg.lower()}"] = ReverseConstruct(
        thoughtspot_name=f"moving_{_agg.lower()}",
        disposition=ReverseDisposition.STASH,
        issue_code="TS-EXPR-DYNAMIC-PARTITION",
        issue_severity=Severity.ERROR,
        issue_message=_DYNAMIC_PARTITION_ISSUE,
        note=(
            "The frame and order translate exactly; the partition is the query's "
            "and cannot be known here. Live-probed 2026-11-16."
        ),
    )
    REVERSE[f"cumulative_{_agg.lower()}"] = ReverseConstruct(
        thoughtspot_name=f"cumulative_{_agg.lower()}",
        disposition=ReverseDisposition.COMPOSE,
        dispatch_fn=_make_cumulative_dispatch(_ansi_agg, f"cumulative_{_agg.lower()}"),
        note=(
            "Measure-only form composes exactly (`OVER ()`, live-probed 2026-11-16, "
            "unchanged across two different query grains). Any form carrying order "
            "columns is refused for the same reason as moving_*."
        ),
    )


def _compose_grouped(
    agg_call: str,
    grouping_arg: str,
    filter_arg: str,
    log: IssueLog,
    *,
    object_ref: str,
    source_name: str,
) -> str | None:
    """Shared shape dispatch for `group_aggregate` and its named shorthands.

    `group_aggregate` is a LEVEL-OF-DETAIL definition, not a window function. ThoughtSpot
    compiles it to a nested GROUP BY — a derived table at the finer grain with an outer
    re-aggregation — and never to an OVER clause (live-probed 2026-11-16; no window
    function appeared in the SQL for any form of it). The two shapes do not return the
    same thing either: a derived table returns one row per group, while
    `OVER (PARTITION BY ...)` returns one row per input row with the group total attached.

    Ossie has no level-of-detail construct to target, so only one shape composes:

    - `query_groups ( )` alone, with a `query_filters ( )` filter, is the query's OWN
      grain — and an aggregate at the query's grain is what a bare aggregate already
      means. Exact, and exact *because* it is dynamic: it always means whatever the
      query means. (An earlier version of this docstring had the reason backwards,
      claiming the partition was "declared in the formula". `query_groups ( )` is
      explicitly the dynamic one.)
    - a fixed `{ ... }` grouping names a grain other than the query's. That is the
      level-of-detail case, it has no Ossie expression, and the `OVER (PARTITION BY ...)`
      this used to emit was the wrong construct rather than a lossy version of the right
      one.
    - a `query_groups ( ) ± { attr }` grouping is a level-of-detail relative to the
      query's grain — same answer, same reason.
    - any filter argument other than `query_filters ( )` has no expression either (filter
      scoping is excluded from Ossie expressions).
    """
    grouping = grouping_arg.strip()
    filt = filter_arg.strip()
    if filt != "query_filters ( )":
        log.add(
            code="TS-EXPR-GROUP-FILTER-SCOPE",
            severity=Severity.ERROR,
            message=(
                f"{source_name}'s filter argument ({filter_arg!r}) scopes the aggregate to "
                "a filtered subset of the query; the specification excludes filter scoping "
                "from expressions. Preserved verbatim for roundtrip."
            ),
            object_ref=object_ref,
        )
        return None
    if grouping == "query_groups ( )":
        # The query's own grain. A bare aggregate already means exactly this.
        return agg_call
    if grouping.startswith("{") and grouping.endswith("}") or "query_groups ( )" in grouping:
        log.add(
            code="TS-EXPR-LEVEL-OF-DETAIL",
            severity=Severity.ERROR,
            message=(
                f"{source_name}'s grouping argument ({grouping_arg!r}) defines a level "
                "of detail — an aggregate at a grain other than the query's. "
                "ThoughtSpot computes it as a nested GROUP BY, not a window function "
                "(live-probed 2026-11-16), and the specification has no "
                "level-of-detail construct to carry it. Preserved verbatim for "
                "roundtrip."
            ),
            object_ref=object_ref,
        )
        return None
    raise ValueError(f"{source_name}: unrecognised grouping argument shape {grouping_arg!r}")


def _dispatch_group_aggregate(
    args: list[str], log: IssueLog, object_ref: str, connection_dialect: str | None
) -> str | None:
    if len(args) != 3:
        raise ValueError(f"group_aggregate expects 3 arguments (agg, grouping, filter), got {len(args)}")
    agg_call, grouping_arg, filter_arg = args
    return _compose_grouped(agg_call, grouping_arg, filter_arg, log, object_ref=object_ref, source_name="group_aggregate")


REVERSE["group_aggregate"] = ReverseConstruct(
    thoughtspot_name="group_aggregate",
    disposition=ReverseDisposition.COMPOSE,
    dispatch_fn=_dispatch_group_aggregate,
    note=(
        "Composes for ONE shape only: `query_groups ( )` with `query_filters ( )`, "
        "the query's own grain, which a bare aggregate already means. Any other "
        "grouping is a level of detail — ThoughtSpot computes it as a nested "
        "GROUP BY, not a window (live-probed 2026-11-16), and the specification "
        "has no level-of-detail construct — so it stashes."
    ),
)

_GROUP_SHORTHAND_AGGREGATES = GROUP_SHORTHAND_AGGREGATES


def _make_group_shorthand_dispatch(agg: str, source_name: str) -> DispatchFn:
    def _dispatch(args: list[str], log: IssueLog, object_ref: str, connection_dialect: str | None) -> str | None:
        if len(args) != 3:
            raise ValueError(f"{source_name} expects 3 arguments (m, grouping, filter), got {len(args)}")
        m, grouping_arg, filter_arg = args
        return _compose_grouped(f"{agg}({m})", grouping_arg, filter_arg, log, object_ref=object_ref, source_name=source_name)
    return _dispatch


for _name, _agg in _GROUP_SHORTHAND_AGGREGATES.items():
    REVERSE[_name] = ReverseConstruct(
        thoughtspot_name=_name,
        disposition=ReverseDisposition.COMPOSE,
        dispatch_fn=_make_group_shorthand_dispatch(_agg, _name),
        note=(
            f"Shorthand for group_aggregate({_agg.lower()}(m), ...) — same shape dispatch, so "
            "it composes only for the query-grain shape and stashes every level-of-detail "
            "one. Judgment call: the (m, grouping, filter) 3-argument shape is assumed by "
            "analogy with group_aggregate's live-confirmed form; the shorthand family's own "
            "arity was not independently live-tested."
        ),
    )



_SEMI_ADDITIVE_ISSUE = (
    "{name} declares a genuine partition and order axis, and that window clause round-trips "
    "faithfully — but semi-additivity is a roll-up declaration (do not re-sum this measure "
    "across the axis), not an expression, and the specification has no such declaration. "
    "Preserved verbatim for roundtrip."
)
for _name in ("last_value", "first_value", "last_value_in_period", "first_value_in_period"):
    REVERSE[_name] = ReverseConstruct(
        thoughtspot_name=_name,
        disposition=ReverseDisposition.STASH,
        issue_code="TS-EXPR-SEMI-ADDITIVE",
        issue_severity=Severity.ERROR,
        issue_message=_SEMI_ADDITIVE_ISSUE,
        note="The window clause itself round-trips; only the roll-up declaration is lost.",
    )


def _dispatch_sql_op(
    args: list[str], log: IssueLog, object_ref: str, connection_dialect: str | None
) -> str | None:
    """The eleven `sql_*_op` / `sql_*_aggregate_op` names -- one MORE than the ten
    `Variant` members, because `sql_date_op` is reachable in this direction and no
    catalog row emits it. `args[0]` is the unquoted template
    body (this module's argument abstraction level — see the module docstring), `args[1:]`
    are the already-resolved column expressions the template's `{0}`, `{1}`, ... refer to.

    Without a known `connection_dialect` there is nothing to build a `nonportable_dialects[]` entry
    for, and — per the document — the converter must not guess a dialect label, so this
    stashes (ERROR) exactly like any other total loss. With one, the body is rendered as
    static SQL for that dialect's entry and logged as a WARNING (a pass-through is always
    reviewable raw SQL) — never paired with an ANSI_SQL sibling, since the document is
    explicit that this template's portability is exactly what is unknown.
    """
    if not args:
        raise ValueError("a sql_*_op call needs at least its template-body argument")
    body_template, *cols = args
    if connection_dialect is None:
        log.add(
            code="TS-EXPR-DIALECT-UNKNOWN",
            severity=Severity.ERROR,
            message=(
                "sql_*_op resolves to a nonportable_dialects[] entry for the connection's own dialect, "
                "which could not be derived from TML here; the converter must not guess a "
                "dialect label. Preserved verbatim for roundtrip."
            ),
            object_ref=object_ref,
        )
        return None
    try:
        body = body_template.format(*cols)
    except (IndexError, KeyError) as exc:
        raise ValueError(
            f"sql_*_op template {body_template!r} does not match {len(cols)} argument(s)"
        ) from exc
    log.add(
        code="TS-EXPR-DIALECT-PASSTHROUGH",
        severity=Severity.WARNING,
        message=(
            f"Raw {connection_dialect} SQL, emitted as a nonportable_dialects[] entry for that dialect; "
            "opaque to any consumer that does not implement it. No ANSI_SQL sibling is "
            "emitted — this template's portability is exactly what is unknown. Review "
            "before use."
        ),
        object_ref=object_ref,
    )
    return body


# `sql_number_op` and `sql_number_aggregate_op` do not exist in ThoughtSpot
# (live-probed se-thoughtspot 2026-10-06) and are no longer emitted. They stay
# registered here because this is the READING side: a document an earlier
# version of this converter wrote can still carry them, and refusing to read
# our own past output would be a regression. The writer is strict; the reader
# is tolerant.
for _name in (
    "sql_string_op", "sql_int_op", "sql_number_op", "sql_double_op", "sql_bool_op",
    "sql_date_op", "sql_date_time_op", "sql_string_aggregate_op",
    "sql_int_aggregate_op", "sql_number_aggregate_op", "sql_double_aggregate_op",
    "sql_date_time_aggregate_op",
):
    REVERSE[_name] = ReverseConstruct(
        thoughtspot_name=_name,
        disposition=ReverseDisposition.DIALECT,
        dispatch_fn=_dispatch_sql_op,
        note="Resolves to the Ossie nonportable_dialects[] mechanism for the connection's own dialect, "
             "not a portable expression — the right home for raw warehouse SQL.",
    )


# --------------------------------------------------------------------------
# Runtime, display and calendar concepts.
# Source: "Reverse direction -> Runtime, display and calendar concepts".
# --------------------------------------------------------------------------

REVERSE["<runtime parameter reference>"] = ReverseConstruct(
    thoughtspot_name="<runtime parameter reference>",
    disposition=ReverseDisposition.STASH,
    issue_code="TS-EXPR-RUNTIME-PARAMETER",
    issue_severity=Severity.ERROR,
    issue_message=(
        "Runtime parameter reference {name} is resolved per-query from user input; the "
        "definitions are stashed at model level (owned by the construct-mapping document). "
        "The expression itself stops being portable once it references a parameter. "
        "Preserved verbatim for roundtrip."
    ),
    note="Synthetic key — not a callable name. See stash_runtime_parameter().",
)


def stash_runtime_parameter(parameter_name: str, log: IssueLog, *, object_ref: str) -> None:
    """The 'Runtime parameter reference' reverse-direction row.

    Not auto-detected inside `translate_thoughtspot`: a bracketed name
    (`[Discount Threshold]`) is syntactically identical to an ordinary column reference
    (`[Table::Column]`), and this module has no model metadata to distinguish the two. The
    caller — which does have the model's declared parameter list — invokes this directly
    once it has confirmed `parameter_name` names a declared parameter, not a column.
    """
    return _apply_stash(REVERSE["<runtime parameter reference>"], parameter_name, log, object_ref=object_ref)


_RUNTIME_IDENTITY_ISSUE = (
    "{name} resolves signed-in-user identity at query time; an interchange document that "
    "carried it would describe an access-control decision, not semantics. "
    "Preserved verbatim for roundtrip."
)
for _name in ("ts_username", "ts_groups", "ts_groups_int", "ts_org", "ts_email_domain", "ts_var"):
    REVERSE[_name] = ReverseConstruct(
        thoughtspot_name=_name,
        disposition=ReverseDisposition.STASH,
        issue_code="TS-EXPR-RUNTIME-IDENTITY",
        issue_severity=Severity.ERROR,
        issue_message=_RUNTIME_IDENTITY_ISSUE,
    )

_HYPERLINK_MARKUP_TOKENS = ("{caption}", "{/caption}")


def _has_hyperlink_markup(args: list[str]) -> bool:
    return any(token in a for a in args for token in _HYPERLINK_MARKUP_TOKENS)


REVERSE["concat (hyperlink markup)"] = ReverseConstruct(
    thoughtspot_name="concat (hyperlink markup)",
    disposition=ReverseDisposition.STASH,
    issue_code="TS-EXPR-HYPERLINK-MARKUP",
    issue_severity=Severity.ERROR,
    issue_message=(
        "{name}'s string arguments carry ThoughtSpot's {{caption}}/{{/caption}} hyperlink "
        "display markup; concat itself maps (it has a spec counterpart, CONCAT), but a "
        "consumer that rendered the tags literally would show them to users. Preserved "
        "verbatim for roundtrip."
    ),
    note="Synthetic key, reached only via the content-pattern check in translate_thoughtspot "
         "-- plain concat (no markup) is out of this module's scope entirely.",
)

_FISCAL_MARKERS = {"fiscal", "'fiscal'"}


#: Every call name a FORWARD catalog template BEGINS with, where that name is
#: all lowercase letters and underscores -- read off the templates themselves so
#: the two halves cannot drift. Deliberately not "every name the catalog
#: renders": the regex is anchored at the template start and excludes digits, so
#: it does not see a name behind a leading operator or paren (`rank_percentile`
#: in `1 - rank_percentile (...)`, `asin`/`acos`/`atan` in `( asin ( {0} ) ...)`),
#: a name with a digit in it (`log10`), or any nested call (`sum` inside
#: `rank ( sum ( [m] ) , 'desc' )`). 50 names today. That is sufficient for its
#: one consumer, `_fiscal_capable_functions`, since no missing name is
#: date-shaped -- but a second consumer wanting the true set needs a real parse,
#: not this. A function, not a module-level constant, for the same
#: evaluation-order reason as the fiscal set below.
@functools.lru_cache(maxsize=1)
def _forward_call_names() -> frozenset[str]:
    return frozenset(
        match.group(1)
        for construct in CATALOG.values()
        if construct.template
        for match in [re.match(r"\s*([a-z_]+)\s*\(", construct.template)]
        if match
    )


#: Word-shaped date tokens. `min(?:ute)?` with no boundaries matched the
#: AGGREGATE `min` -- and `min_if`, `cumulative_min`, `moving_min` with it --
#: all classed fiscal-capable, which is the very over-inclusion this gate
#: exists to prevent. `time` likewise matched inside "run-time".
_DATE_NAME_TOKENS = re.compile(
    r"(?:^|_)(?:year|quarter|month|week|weekend|day|date|time|hour|minute|second)(?:$|_)"
)

#: The `diff_*`/`add_*` families take a fiscal argument but appear in neither
#: inventory under a date-shaped name.
_FISCAL_EXTRA_FUNCTIONS = frozenset(
    f"{verb}_{unit}"
    for verb in ("diff", "add")
    for unit in ("years", "quarters", "months", "weeks", "days", "hours", "minutes", "seconds")
)


@functools.lru_cache(maxsize=1)
def _fiscal_capable_functions() -> frozenset[str]:
    """Names whose trailing `fiscal` argument really selects the fiscal calendar.

    Computed ON FIRST CALL, not at import. The previous version was a
    module-level constant evaluated partway down this file while `REVERSE` kept
    growing below it, so twelve date functions registered later were silently
    excluded -- and a fiscal call on one of them raised an uncaught `ValueError`
    where it had previously reported a declared loss. Deriving the set was the
    right instinct; deriving it before its source existed was the bug.
    """
    # `start_of_*` / `end_of_*` are date functions whatever unit they name --
    # `start_of_min` abbreviates "minute" to `min`, which cannot be a token here
    # without re-admitting the AGGREGATE `min`.
    return frozenset(
        name for name in (set(REVERSE) | _forward_call_names())
        if _DATE_NAME_TOKENS.search(name)
        or name.startswith(("start_of_", "end_of_"))
    ) | _FISCAL_EXTRA_FUNCTIONS


def _is_fiscal_variant(name: str, args: list[str]) -> bool:
    return (
        name.strip().lower() in _fiscal_capable_functions()
        and bool(args)
        and args[-1].strip().lower() in _FISCAL_MARKERS
    )


_FISCAL_ISSUE_MESSAGE = (
    "{name}'s trailing 'fiscal' argument has no expression: the specification has no "
    "fiscal-calendar concept, and the fiscal year's start month is model-level metadata no "
    "per-expression rewrite can recover. Emitting the calendar-year composition "
    "instead would be silently wrong for any organisation whose year does not start in "
    "January. Preserved verbatim for roundtrip."
)


def _stash_fiscal_variant(name: str, log: IssueLog, *, object_ref: str) -> None:
    log.add(
        code="TS-EXPR-FISCAL-CALENDAR",
        severity=Severity.ERROR,
        message=_FISCAL_ISSUE_MESSAGE.format(name=name),
        object_ref=object_ref,
    )
    return None


_LOCALE_ISSUE_MESSAGE = (
    "{name} composes via TO_CHAR, which is EXPERIMENTAL on the Ossie side, and its name "
    "tokens are locale-dependent by the specification's own admission. Review the target "
    "locale before relying on this column."
)
for _name, _fmt in (("month", "MONTH"), ("year_name", "YYYY"), ("day_of_week", "DAY")):
    REVERSE[_name] = ReverseConstruct(
        thoughtspot_name=_name,
        disposition=ReverseDisposition.COMPOSE,
        template=f"TO_CHAR({{0}}, '{_fmt}')",
        issue_code="TS-EXPR-LOCALE-DEPENDENT",
        issue_severity=Severity.WARNING,
        issue_message=_LOCALE_ISSUE_MESSAGE,
        note="Name-returning form, distinct from month_number/year/day_number_of_week.",
    )

REVERSE["month_number_of_quarter"] = ReverseConstruct(
    thoughtspot_name="month_number_of_quarter",
    disposition=ReverseDisposition.COMPOSE,
    template="MOD(MONTH({0}) - 1, 3) + 1",
)
REVERSE["day_number_of_quarter"] = ReverseConstruct(
    thoughtspot_name="day_number_of_quarter",
    disposition=ReverseDisposition.COMPOSE,
    template="DATEDIFF(day, DATE_TRUNC('quarter', {0}), {0}) + 1",
)

_WEEK_START_ISSUE = (
    "{name} is correct only if the target engine's week start agrees with the "
    "specification's fixed Monday start; ThoughtSpot's week start is an instance setting. "
    "Verify alignment before relying on this column."
)
REVERSE["week_number_of_month"] = ReverseConstruct(
    thoughtspot_name="week_number_of_month",
    disposition=ReverseDisposition.COMPOSE,
    template="DATEDIFF(week, DATE_TRUNC('month', {0}), {0}) + 1",
    issue_code="TS-EXPR-WEEK-START-ASSUMED",
    issue_severity=Severity.WARNING,
    issue_message=_WEEK_START_ISSUE,
)
REVERSE["week_number_of_quarter"] = ReverseConstruct(
    thoughtspot_name="week_number_of_quarter",
    disposition=ReverseDisposition.COMPOSE,
    template="DATEDIFF(week, DATE_TRUNC('quarter', {0}), {0}) + 1",
    issue_code="TS-EXPR-WEEK-START-ASSUMED",
    issue_severity=Severity.WARNING,
    issue_message=_WEEK_START_ISSUE,
)
REVERSE["is_weekend"] = ReverseConstruct(
    thoughtspot_name="is_weekend",
    disposition=ReverseDisposition.COMPOSE,
    template="DATE_PART('dayofweek', {0}) IN (6, 7)",
    issue_code="TS-EXPR-DAYOFWEEK-BASE",
    issue_severity=Severity.WARNING,
    issue_message=(
        "{name}'s member list (6, 7) uses ThoughtSpot's own DAYOFWEEK base (1 = Monday); "
        "the specification does not fix a base and engines disagree — confirm "
        "the target engine's base agrees before relying on this column."
    ),
)
REVERSE["start_of_hour"] = ReverseConstruct(
    thoughtspot_name="start_of_hour", disposition=ReverseDisposition.COMPOSE,
    template="DATE_TRUNC('hour', {0})",
)
REVERSE["start_of_min"] = ReverseConstruct(
    thoughtspot_name="start_of_min", disposition=ReverseDisposition.COMPOSE,
    template="DATE_TRUNC('minute', {0})",
)
REVERSE["date"] = ReverseConstruct(
    thoughtspot_name="date", disposition=ReverseDisposition.COMPOSE,
    template="DATE_TRUNC('day', {0})",
)
REVERSE["time"] = ReverseConstruct(
    thoughtspot_name="time", disposition=ReverseDisposition.COMPOSE,
    template="CAST({0} AS TIME)",
)


def _compose_variadic(fn: str) -> ComposeFn:
    def _compose(args: list[str]) -> str:
        if not args:
            raise ValueError(f"{fn} expects at least one argument")
        return f"{fn}({', '.join(args)})"
    return _compose


REVERSE["greatest"] = ReverseConstruct(
    thoughtspot_name="greatest",
    disposition=ReverseDisposition.COMPOSE,
    compose_fn=_compose_variadic("GREATEST"),
    note="Never MAX — that would turn a row-wise attribute into an aggregate measure.",
)
REVERSE["least"] = ReverseConstruct(
    thoughtspot_name="least",
    disposition=ReverseDisposition.COMPOSE,
    compose_fn=_compose_variadic("LEAST"),
    note="Never MIN, for the same reason.",
)


# --------------------------------------------------------------------------
# The dispatcher.
# --------------------------------------------------------------------------

def translate_thoughtspot(
    name: str,
    args: list[str],
    log: IssueLog,
    *,
    object_ref: str,
    connection_dialect: str | None = None,
) -> str | None:
    """Translate one ThoughtSpot-only construct call into an Ossie expression, or stash it.

    Returns the composed Ossie expression string, or `None` when the construct stashes (an
    issue is always logged in that case) or when `name` has no entry in this
    module's reverse inventory at all (nothing is logged — that name is either a plain
    column/measure reference or a construct with a spec counterpart already covered by the
    forward `CATALOG`, neither of which is this module's concern).

    See the module docstring for the two cross-cutting checks below (fiscal-calendar
    argument, concat hyperlink markup) and for why `object_ref` and `connection_dialect` are
    keyword-only additions beyond the plain `(name, args, log)` signature.
    """
    if _is_fiscal_variant(name, args):
        _stash_fiscal_variant(name, log, object_ref=object_ref)
        return None

    if name == "concat" and _has_hyperlink_markup(args):
        return _apply_stash(REVERSE["concat (hyperlink markup)"], name, log, object_ref=object_ref)

    construct = REVERSE.get(name)
    if construct is None:
        return None

    if construct.dispatch_fn is not None:
        return construct.dispatch_fn(args, log, object_ref, connection_dialect)

    if construct.disposition is ReverseDisposition.STASH:
        return _apply_stash(construct, name, log, object_ref=object_ref)

    expression = _render(construct, args)
    if construct.issue_message:
        log.add(
            code=construct.issue_code,
            severity=construct.issue_severity,
            message=construct.issue_message.format(name=name),
            object_ref=object_ref,
        )
    return expression


# --------------------------------------------------------------------------
# Dialect-entry and custom_extensions helpers.
#
# translate_thoughtspot's own return type is `str | None`, so it cannot itself hand back a
# nonportable_dialects[] entry or a custom_extensions payload — those are object-level document
# concerns, one level above a single expression. These three helpers are what a caller
# operating at the object level combines with translate_thoughtspot's result to guarantee
# a lossless roundtrip.
# --------------------------------------------------------------------------

def thoughtspot_dialect_entry(name: str, args: list[str]) -> dict[str, str]:
    """The verbatim ThoughtSpot call, reconstructed textually (this module never
    has the original formula's exact whitespace, only the parsed name/args) so a PARTIAL or
    STASH construct still round-trips losslessly through a THOUGHTSPOT dialect entry even
    where no full — or no — portable Ossie expression exists.
    """
    inner = f" {' , '.join(args)} " if args else " "
    return {"dialect": DIALECT, "expression": f"{name} ({inner})"}


def portable_dialect_entry(expression: str) -> dict[str, str]:
    """Pair the THOUGHTSPOT dialect entry with a PORTABLE_DIALECT (ANSI_SQL) sibling
    wherever the expression alongside it is itself portable, so a consumer that does not
    implement the THOUGHTSPOT dialect still gets something it can execute. Applies to
    any COMPOSE row — never to a pure STASH (there is no portable expression to pair)
    and never to the `sql_*_op` DIALECT family (the document is explicit: no ANSI_SQL
    sibling is emitted there, because that template's portability is exactly what is
    unknown).
    """
    return {"dialect": PORTABLE_DIALECT, "expression": expression}


def custom_extensions_fragment(column: str, name: str, args: list[str]) -> dict[str, dict[str, str]]:
    """The payload fragment this module contributes toward an object's
    `custom_extensions[VENDOR_KEY]` entry (`stash.write_stash`) for one construct
    this module could not fully compose.

    `write_stash(obj, payload)` treats `payload` as the *contents* of the object's
    THOUGHTSPOT entry, not as `{VENDOR_KEY: contents}` — `write_stash` already owns the
    vendor-key wrapping. So this fragment must be keyed by `column`, the caller's
    Ossie metric/column name, not by `VENDOR_KEY`: this module operates at the
    single-expression level and has no access to the enclosing object, so the caller merges
    fragments across an object's columns — `{**fragment_for_col_a, **fragment_for_col_b}` —
    before calling `stash.write_stash` once per object. Keying by `VENDOR_KEY` instead would
    make that merge lossy (`{**f1, **f2}` collapses to whichever fragment merged last) and
    would nest the vendor key inside its own entry when passed to `write_stash` directly.
    """
    inner = f" {' , '.join(args)} " if args else " "
    return {column: {"reverse_thoughtspot_call": f"{name} ({inner})"}}
