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

"""Convert a ThoughtSpot Model column into an Ossie field.

A ThoughtSpot Model `columns[]` entry becomes an Ossie field when it declares
`column_type: ATTRIBUTE`. A `MEASURE` column belongs to a metric instead, converted
elsewhere — this module returns `None` for one rather than building a field that would
duplicate the metric conversion.

Four properties of the mapping are easy to get subtly wrong, because getting them wrong
still produces a document that imports and looks plausible.

The formula string carried in the THOUGHTSPOT dialect entry is the exact `expr` text from
the source document, untouched — never rebuilt from a parsed name/arguments shape. The
reverse direction reads this entry, and the two are compared by exact string equality, so
any reformatting here — even whitespace-only — breaks that comparison on the way back,
regardless of how well the rest of the conversion went.

A portable ANSI_SQL sibling is only ever added next to that verbatim entry, and only when
it can be produced with certainty rather than a guess: a bare column reference is the one
shape handled here. Anything else — a function call, an expression combining several
references, a reference this document's resolver cannot place — is left as
THOUGHTSPOT-only, with an issue recording why, rather than emitting a translation nobody
checked.

A field's identifier and its display label are two different values. `name` is a
normalised, portable identifier derived from the ThoughtSpot column's display name;
`label` carries that display name exactly as written. Writing the display name into
`name`, or the normalised form into `label`, silently breaks both. When the display
name has no ASCII form at all for `identifiers.normalise` to fold onto (a CJK-only,
Cyrillic-only, or Greek-only name), `name` falls back to a different, still-usable
identifier instead of raising — see `_field_or_metric_identifier` — while `label`
still carries the exact original, unaffected either way.

Finally, a computed column is model-scoped in ThoughtSpot but has to live inside exactly
one dataset in Ossie. It is attributed to the dataset every one of its column references
resolves to. When those references disagree — two or more different datasets, one that
cannot be resolved at all, or none at all to go on — no dataset is obviously correct, so
none is guessed: the attribution fails, an issue records why, and the field is not built.
Preserving the formula for a caller's model-level stash is that caller's job from there —
this module only sees one column at a time and has no access to the enclosing document.

A `MEASURE` column becomes a metric instead of a field, built by `convert_metric` below.
Its one genuinely tricky rule is easy to get backwards in a way that still imports cleanly
and produces wrong numbers: the surfacing column's `aggregation` is load-bearing on a
`column_id` metric and on a *scalar*-formula metric (the two compose — `AGG(<scalar
expr>)`, never the bare scalar) but a no-op on a formula whose own outer call already
aggregates (`sum ( ... )`, `group_aggregate ( ... )`, ...) — a common, correct shape
ThoughtSpot's UI produces routinely, so discarding a redundant column aggregation there
is silent by design. Composing when the rule says no-op, or leaving bare when the rule
says compose, silently changes the grain the metric evaluates at while the model still
imports. There is a third, rarer case an outer-call check alone cannot see: an aggregate
*nested inside* a still-scalar outer call, as in `round ( sum ( ... ) , 2 )` — `round` is
not itself an aggregate, but the expression as a whole already is one. That case is the
one worth a warning, because it is the one shape where a reader might reasonably expect
composition and not get it. `_outer_call_is_aggregate` decides the first two cases;
`_contains_aggregate_call` — checked only once the outer call is not itself an aggregate —
decides the third. Both read ThoughtSpot's aggregate call names off the same expression
catalog `_compose_aggregate_entries` uses to build the composed rendering — one source for
every one of these jobs, so they cannot silently drift apart the way independently
hand-typed lists
could. And unlike a field, a metric has no `label`: when identifier normalisation changes the
identifier, the exact display name has nowhere to go but the `custom_extensions` stash.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Mapping

from . import datatypes, formula, identifiers, keys, stash
from .constants import (
    GROUP_AGGREGATE_CALL_NAMES,
    DATASET_STASH_ALIAS,
    DATASET_STASH_CONNECTION_NAME,
    DATASET_STASH_SOURCE_PARTS,
    DATASET_STASH_SOURCE_PARTS_DB,
    DATASET_STASH_SOURCE_PARTS_DB_TABLE,
    DATASET_STASH_SOURCE_PARTS_SCHEMA,
    DATASET_STASH_SQL_OUTPUT_COLUMNS,
    DATASET_STASH_TABLE_NAME,
    DATASET_STASH_TML_OBJECT,
    DATASET_STASH_TML_OBJECT_WITNESS,
    DATASET_STASH_UNSURFACED_COLUMNS,
    DIALECT,
    DOCUMENT_VERSION,
    FIELD_STASH_COLUMN_PROPERTIES,
    FIELD_STASH_DATA_TYPE,
    FIELD_STASH_DATA_TYPE_WITNESS,
    FIELD_STASH_DB_COLUMN_NAME,
    FIELD_STASH_FORMULA_ID,
    FIELD_STASH_FORMULA_NAME,
    FIELD_STASH_DB_COLUMN_NAME_WITNESS,
    METRIC_STASH_AGGREGATION_NONE,
    METRIC_STASH_COLUMN_AGGREGATION,
    METRIC_SHAPE_COLUMN_AGGREGATION,
    METRIC_SHAPE_FORMULA,
    METRIC_SHAPE_SCALAR_FORMULA_PLUS_AGGREGATION,
    METRIC_STASH_SHAPE,
    MODEL_STASH_ACTION_OBJECT_ASSOCIATIONS,
    MODEL_STASH_COLUMN_GROUPS,
    MODEL_STASH_CONSTRAINTS,
    MODEL_STASH_FILTERS,
    MODEL_STASH_LESSON_PLANS,
    MODEL_STASH_MODEL_JOINS_WITH,
    MODEL_STASH_MODEL_PROPERTIES,
    MODEL_STASH_PARAMETERS,
    MODEL_STASH_UNSURFACED_FORMULAS,
    MODEL_STASH_UNATTRIBUTED_FORMULAS,
    MODEL_STASH_UNREPRESENTABLE_JOINS,
    PORTABLE_DIALECT,
    RELATIONSHIP_STASH_CARDINALITY,
    RELATIONSHIP_STASH_CARDINALITY_WITNESS,
    RELATIONSHIP_STASH_ENDPOINTS_SWAPPED,
    RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS,
    RELATIONSHIP_STASH_JOIN_SHAPE,
    RELATIONSHIP_STASH_ON_EXPRESSION,
    RELATIONSHIP_STASH_ON_EXPRESSION_WITNESS,
    RELATIONSHIP_STASH_REFERENCING_JOIN,
    RELATIONSHIP_STASH_TYPE,
    MODEL_STASH_OBJ_ID,
    STASH_TML_NAME,
)
from .errors import ConversionError
from .expressions import CATALOG, Variant, emit_direct
from .issues import IssueLog, Severity
from .tml import DocumentSet



#: A regular ANSI SQL identifier: letter or underscore, then letters, digits or
#: underscores. Anything else has to be double-quoted to survive a SQL parser.
_REGULAR_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Words a bare column reference cannot be, however regular its spelling.
#:
#: Three sources, because each covers the others' blind spots and no one of
#: them is enough:
#:
#: * The words **sqlglot rejects** as a bare column reference. That is the
#:   parser `validation/validate.py` runs, so one of these left unquoted does
#:   not merely read oddly -- it fails the project's own validator. `ON` is
#:   real: TPC-DS `store` has a column of that name and it emitted
#:   `expression: on`, which makes `SELECT on`. These are the 16 words no
#:   standards list would have caught, among them `ALTER`, `GRANT`, `LATERAL`,
#:   `QUALIFY` and `RETURNING`.
#: * The **ANSI SQL reserved words sqlglot happens to tolerate**. `SELECT order`
#:   parses under sqlglot and is rejected by Snowflake and PostgreSQL alike, so
#:   the validator passing says nothing about whether a warehouse will run it.
#:   These are the 25 the parser alone would have missed, among them `ORDER`,
#:   `GROUP`, `TABLE`, `USER` and `NULL`.
#: * The **niladic functions**, which parse perfectly well and mean something
#:   else. `SELECT CURRENT_DATE` is valid SQL in every engine and returns
#:   today's date, not the column of that name, so a ThoughtSpot column called
#:   `CURRENT_DATE` silently reports the wrong value rather than failing. This
#:   is the worst of the three classes precisely because nothing complains:
#:   the other two are caught by a parser, this one is only caught by reading
#:   the answer. Raised by @jbonofre reviewing apache/ossie#463.
#:
#: `tests/test_tml_to_ossie_fields.py` re-derives the first and third sources
#: from the installed sqlglot and asserts this set still covers them, so an
#: upgrade that reserves a new word, or teaches sqlglot a new niladic
#: function, fails loudly rather than quietly emitting a bad expression.
#:
#: The oracle that test uses is "does `SELECT <word>` parse **as a column**",
#: not "does it parse". That distinction is the whole of the third bullet:
#: the first version of this guard asked only whether parsing succeeded, so
#: every niladic function passed it while being exactly the bug.
#:
#: Deliberately NOT the whole ANSI:2016 reserved list (~450 words). That would
#: quote `YEAR`, `MONTH` and `VALUE` -- ordinary ThoughtSpot column names --
#: and quoting is not free: the spec makes a quoted identifier match verbatim
#: where a regular one is case-insensitive, so a needlessly quoted `"Amount"`
#: stops matching a warehouse column stored as `AMOUNT`.
_SQL_RESERVED = frozenset({
    "ALL", "ALTER", "AND", "ANY", "AS", "ASC", "BETWEEN", "BY", "CASE", "CHECK",
    "CREATE", "CROSS", "DEFAULT", "DESC", "DISTINCT", "DROP", "ELSE", "END",
    "EXCEPT", "EXISTS", "FALSE", "FETCH", "FOR", "FROM", "FULL", "GLOB",
    "GRANT", "GROUP", "HAVING", "ILIKE", "IN", "INNER", "INSERT", "INTERSECT",
    "INTO", "IS", "JOIN", "LATERAL", "LEFT", "LIKE", "LIMIT", "NOT", "NOTNULL",
    "NULL", "OFFSET", "ON", "OR", "ORDER", "OUTER", "PARTITIONED_BY",
    "PRIMARY", "QUALIFY", "REGEXP", "RETURNING", "REVOKE", "RIGHT", "RLIKE",
    "ROLLBACK", "SELECT", "SOME", "STRAIGHT_JOIN", "TABLE", "TABLESAMPLE",
    "THEN", "TRUE", "UNCACHE", "UNION", "UNIQUE", "USER", "USING", "WHEN",
    "WHERE", "WITH", "XOR",
    # Niladic functions -- see the third bullet above. These parse as a
    # function call, not a column, so they are a wrong answer rather than an
    # error. `CURRENT_DATE` needs no parentheses in any major engine.
    "CURRENT_CATALOG", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP",
    "CURRENT_USER", "LOCALTIME", "LOCALTIMESTAMP", "SESSION_USER",
})


def _sql_identifier(name: str) -> str:
    """`name` as an ANSI SQL identifier, quoted only when it has to be.

    ThoughtSpot column and table names are display names: they carry spaces,
    colons, percent signs and parentheses freely. Emitted raw into a portable
    expression they do not merely look wrong, they do not parse --
    `SUM(cargo.Custom Clearance Time (min))` and `SUM(HV: STORES.LATITUDE)`
    are both rejected by sqlglot, which is the parser Apache's own validator
    uses.

    The specification is explicit that identifiers follow ANSI SQL naming and
    that the Ossie dialect's quote character is the double quote
    (`core-spec/expression_language.md`), so a name that is not a regular
    identifier is double-quoted, with any embedded double quote doubled.
    A name that IS regular is left bare -- the spec notes regular identifiers
    are case-insensitive while quoted ones are compared verbatim, so quoting
    unnecessarily would change how a consumer matches it.

    Regular *spelling* is not sufficient on its own: a reserved word is a
    regular identifier by shape and still cannot stand bare where a column is
    expected (`SELECT on`). `_SQL_RESERVED` carries that second test, and the
    comparison is case-insensitive because reserved words are.
    """
    if _REGULAR_IDENTIFIER.match(name) and name.upper() not in _SQL_RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'

def _single_aggregate_portable(
    expr: str,
    resolve: Callable[[str, str], tuple[str, str] | None],
    log: IssueLog,
    *,
    object_ref: str,
) -> str | None:
    """The portable expression for `AGG( <one declared column> )`, or `None`.

    The narrowest shape worth translating, and the one that was being lost in
    bulk. A metric built from a COLUMN plus an `aggregation` property already
    composed a portable sibling via `_compose_aggregate_entries`; a metric built
    from a FORMULA did not, because the only shape `expression_entries` made
    portable was a BARE column reference and a formula is a call. So
    `sum ( [T::x] )` -- one catalog aggregate over a column the document already
    declares as a field -- came out THOUGHTSPOT-only alongside the genuinely
    untranslatable ones (apache/ossie-converters#30).

    Nothing is parsed that `formula.split_call` cannot already split: one outer
    call, one argument. A nested call, a second argument, a compound expression
    or a non-aggregate name all return `None` and fall through to the issue the
    caller already raises. The operand is resolved by the SAME recursive
    `expression_entries` call a bare reference uses, so a column the Model does
    not surface stays unresolvable here exactly as it does there.

    Issues from the operand are deliberately NOT logged twice. This runs before
    the caller's own non-portability issue and only reports through it, so a
    failure here is reported once, by the caller, as "no portable sibling".
    """
    call = formula.split_call(expr)
    if call is None:
        return None
    name, args = call
    aggregation = _AGGREGATION_BY_CALL_NAME.get(name.strip().lower())
    if aggregation is None or len(args) != 1:
        return None
    # A throwaway log: the operand's own diagnosis is the caller's to report.
    inner_entries = expression_entries(
        args[0], resolve, IssueLog(), object_ref=object_ref, kind="metric"
    )
    inner = next(
        (e["expression"] for e in inner_entries if e["dialect"] == PORTABLE_DIALECT), None
    )
    if inner is None:
        return None
    if aggregation == "COUNT_DISTINCT":
        return f"COUNT(DISTINCT {inner})"
    return f"{_AGGREGATION[aggregation]}({inner})"


def expression_entries(
    expr: str,
    resolve: Callable[[str, str], tuple[str, str] | None],
    log: IssueLog,
    *,
    object_ref: str,
    kind: str = "field",
) -> list[dict[str, str]]:
    """The dialect entries for one ThoughtSpot expression.

    The THOUGHTSPOT entry always comes first and always carries `expr` unmodified —
    whatever else this function decides, that entry is what makes the expression
    recoverable later, character for character. A second, ANSI_SQL entry is appended
    only when the whole expression is a bare column reference the resolver can place in
    a dataset. Every other shape — a runtime parameter, a formula cross-reference, an
    unresolvable reference, a function call, a compound expression — gets an issue
    instead of a guessed translation, and only the verbatim entry is returned.

    A runtime parameter and a formula cross-reference are the same textual shape (a
    bracketed name with no `::` qualifier) but different constructs, and are reported
    under different codes for it: `formula.find_formula_refs`/`find_parameter_refs`
    share one definition of which is which (`formula.FORMULA_REFERENCE_PREFIX`) so this
    function and the Ossie -> TML model builder — which mints exactly this prefix and
    rewrites references that carry it — cannot silently disagree about the convention.
    Both are logged when both are present in the same expression, each under its own
    code, rather than one masking the other.

    `kind` names the Ossie object this expression belongs to ("field" or "metric").
    It decides whether the portable reference is dataset-qualified (a metric's is,
    a field's is not), and it keeps the issue text in agreement with `object_ref`,
    so a metric's non-portability issue reads "...evaluate this metric" rather than
    the field-shaped default. What the reference names is the resolver's call: a
    field's resolver returns the warehouse column, a metric's the field identifier.
    """
    entries: list[dict[str, str]] = [{"dialect": DIALECT, "expression": expr}]

    # `dict.fromkeys` dedupes while preserving first-seen order -- a
    # parameter or cross-reference used twice in one expression (a
    # discount applied on both sides of a ratio, say) is one fact worth
    # reporting once, not a message that reads as two distinct unresolved
    # names when only one name repeats.
    formula_refs = list(dict.fromkeys(formula.find_formula_refs(expr)))
    parameters = list(dict.fromkeys(formula.find_parameter_refs(expr)))
    if formula_refs or parameters:
        if formula_refs:
            log.add(
                code="TS-EXPR-FORMULA-REFERENCE",
                severity=Severity.INFO,
                message=(
                    f"expression references the formula(s) {', '.join(formula_refs)} "
                    f"by cross-reference; a portable sibling would require inlining "
                    f"the referenced formula's own expression, which this converter "
                    f"does not attempt, so only the THOUGHTSPOT dialect entry is "
                    f"emitted"
                ),
                object_ref=object_ref,
            )
        if parameters:
            log.add(
                code="TS-EXPR-PARAM",
                severity=Severity.WARNING,
                message=(
                    f"expression references the ThoughtSpot runtime parameter(s) "
                    f"{', '.join(parameters)}, which have no Ossie equivalent; no "
                    f"portable expression is emitted"
                ),
                object_ref=object_ref,
            )
        return entries

    bare = formula.is_bare_column_ref(expr)
    if bare is not None:
        target = resolve(*bare)
        if target is None:
            # INFO, not WARNING. A formula may reference any column of a
            # joined table, including one the model does not surface as a
            # column of its own -- ordinary modelling, and there is then no
            # Ossie field for a portable expression to name. Nothing is lost:
            # the THOUGHTSPOT dialect entry carries the expression verbatim.
            #
            # This is the same fact `TS-EXPR-THOUGHTSPOT-ONLY` already records
            # at INFO -- "not portable", not "something is wrong" -- so a
            # WARNING here was inconsistent as well as noisy: it fired 346
            # times across 30 real models.
            log.add(
                code="TS-EXPR-UNRESOLVED",
                severity=Severity.INFO,
                message=(
                    f"reference {identifiers.format_column_ref(*bare)} names no "
                    f"field this model surfaces, so no portable ANSI_SQL sibling "
                    f"is emitted; the THOUGHTSPOT expression carries it verbatim"
                ),
                object_ref=object_ref,
            )
            return entries
        # A FIELD's expression is the bare warehouse column; a METRIC's keeps the
        # dataset qualifier. The asymmetry is scope, and every sibling converter
        # shows it: a field belongs to exactly one dataset, so its own `source`
        # already says which warehouse table the column sits in and a qualifier
        # adds nothing (databricks emits `l_linenumber` for a field named
        # `line_number`, nvidia emits `name` for `customer_name`). A metric is
        # model-scoped and may reference any dataset, so `SUM(amount)` would be
        # ambiguous the moment two datasets both have an `amount`; nvidia
        # qualifies for exactly this reason (`SUM(orders.subtotal)`).
        #
        # Qualifying a FIELD was not merely redundant, it was unresolvable. The
        # qualifier is the OSSIE DATASET name -- ThoughtSpot's Table-object name,
        # which need not be the warehouse table (44 of 164 datasets across 31
        # real models differ) -- while the column half is the warehouse column.
        # `Dim_Customer.Customer_Name` is therefore neither runnable SQL (no such
        # table) nor a resolvable logical reference (no such field). 211 of 612
        # emitted references were in that state, every one of them on a field.
        #
        # A METRIC's second half is therefore the FIELD, not the column: a
        # model-scoped metric references `dataset.field` and cannot reference
        # source columns. `convert_metric` is handed a resolver that returns
        # the field identifier (`resolve_field` in `convert()`), so `target`
        # carries whichever half this expression's scope refers to.
        dataset_name, reference = target
        reference_sql = _sql_identifier(reference)
        portable = (
            reference_sql if kind == "field"
            else f"{_sql_identifier(dataset_name)}.{reference_sql}"
        )
        entries.append({"dialect": PORTABLE_DIALECT, "expression": portable})
        return entries

    # Anything else is a function call or a multi-reference expression. Producing a
    # portable sibling for one would need an expression tree this converter does not
    # build — see the module docstring — so the non-portability is recorded instead
    # of guessed at.
    # Only from the metric path. An aggregate is a metric's shape: a field is a
    # row-level attribute (core-spec/spec.md), so `sum(...)` has no honest field
    # expression. The qualified form resolves to nothing -- the qualifier is the
    # Ossie dataset name and the column half is the warehouse column -- and the
    # bare form claims a row-level value the column does not have. ThoughtSpot
    # itself runs such a column as a measure (live: no GROUP BY). So the field
    # path falls through to the THOUGHTSPOT-only issue below, as it does for
    # window and level-of-detail constructs. Raised by @christianeu-db reviewing
    # apache/ossie-converters#209.
    if kind != "field":
        portable = _single_aggregate_portable(expr, resolve, log, object_ref=object_ref)
        if portable is not None:
            entries.append({"dialect": PORTABLE_DIALECT, "expression": portable})
            return entries

    log.add(
        code="TS-EXPR-THOUGHTSPOT-ONLY",
        severity=Severity.INFO,
        message=(
            "expression is emitted in the THOUGHTSPOT dialect only; a consumer that "
            f"does not implement it will not be able to evaluate this {kind}"
        ),
        object_ref=object_ref,
    )
    return entries


def expression_object(entries: list[dict[str, str]]) -> dict:
    """One Ossie `expression` built from its dialect entries.

    The portable entry is written TWICE: once as `nonportable_dialects[ANSI_SQL]`, where
    it has always been, and once as the top-level `sql`, which apache/ossie#617
    made the specification's PRIMARY portable form. Both locations may stand
    alone, so a consumer that reads only `sql` -- which the spec invites --
    previously saw nothing portable from this converter at all.

    Additive, deliberately. Not every reader in this repository reads `sql`
    yet -- snowflake skips an expression that has only `sql` and no dialect
    entries -- so moving the expression out of `nonportable_dialects[ANSI_SQL]` rather
    than copying it would lose it there. Why that entry is tagged `ANSI_SQL`
    and not `OSSIE_SQL_2026` is a separate question, answered at
    `PORTABLE_DIALECT`. The one string is valid in both places --
    apache/ossie#450 established the two dialects parse identically, which is
    also what lets a `sql` field (OSSIE_SQL_2026 by definition) carry text
    composed as ANSI.

    `sql` is omitted entirely when there is no portable entry. An absent
    `sql` says "no portable form exists", which is true and which
    `expression_entries` has already reported, under whichever of
    `TS-EXPR-THOUGHTSPOT-ONLY`, `TS-EXPR-UNRESOLVED`, `TS-EXPR-PARAM` or
    `TS-EXPR-FORMULA-REFERENCE` applies; an empty one would be a claim about
    the expression rather than an admission about it.

    The THOUGHTSPOT entry is untouched and still outranks `sql` on the way
    back in (`ossie_to_thoughtspot.portable_expression_entries` returns
    `[THOUGHTSPOT, sql]`), so our own round trip is unchanged by this.
    """
    expression: dict = {}
    portable = next(
        (e["expression"] for e in entries if e["dialect"] == PORTABLE_DIALECT), None
    )
    if portable is not None:
        expression["sql"] = portable
    expression["nonportable_dialects"] = entries
    return expression


def attribute_dataset(
    expr: str,
    resolve: Callable[[str, str], tuple[str, str] | None],
    log: IssueLog,
    *,
    object_ref: str,
) -> str | None:
    """The single dataset every column reference in `expr` resolves to, or `None`.

    A computed column has to be placed inside exactly one Ossie dataset. That is safe
    only when every reference in the expression agrees on the same one: no references
    at all is no evidence to place it by, a reference the resolver cannot place is
    missing evidence, and references landing in two or more datasets is contradictory
    evidence. Each of those returns `None` and logs why, rather than falling back to
    the first candidate found or any other default — a wrong guess here would silently
    move a field into the wrong dataset, or invent a home for one that references
    nothing at all.

    Runtime parameter references carry no dataset and take no part in this decision;
    an expression can be fully attributed while still not being portable, and
    `expression_entries` is what reports the latter.
    """
    refs = formula.find_column_refs(expr)
    if not refs:
        log.add(
            code="TS-FIELD-NO-REFERENCES",
            severity=Severity.WARNING,
            message=(
                "expression contains no column references, so it cannot be "
                "attributed to a dataset"
            ),
            object_ref=object_ref,
        )
        return None

    datasets: list[str] = []
    unresolved: list[str] = []
    for table, column in refs:
        target = resolve(table, column)
        if target is None:
            unresolved.append(identifiers.format_column_ref(table, column))
            continue
        dataset = target[0]
        if dataset not in datasets:
            datasets.append(dataset)

    if unresolved:
        log.add(
            code="TS-FIELD-UNRESOLVED-REFERENCE",
            severity=Severity.WARNING,
            message=(
                f"reference(s) {', '.join(unresolved)} resolve to no dataset field; "
                f"the expression cannot be attributed with confidence"
            ),
            object_ref=object_ref,
        )
        return None

    if len(datasets) > 1:
        log.add(
            code="TS-FIELD-UNATTRIBUTED",
            severity=Severity.WARNING,
            message=(
                f"references resolve to {len(datasets)} different datasets "
                f"({', '.join(datasets)}); a computed field spanning more than one "
                f"dataset cannot be attributed, and should be preserved as an "
                f"unattributed formula rather than emitted as a field"
            ),
            object_ref=object_ref,
        )
        return None

    return datasets[0]


def _physical_datatype(
    table_name: str,
    column_name: str,
    table_lookup: Callable[[str], dict | None],
    log: IssueLog,
    *,
    object_ref: str,
    kind: str = "field",
) -> str | None:
    """The Ossie datatype for a physical column, or `None` when it cannot be found.

    Matched by the physical column's own display name — what a Model `column_id`
    suffix names — not by its warehouse column name.

    `None` covers two different situations, and only one of them is a loss worth
    logging. A column with no `data_type` at all has nothing to drop — `datatype`
    is optional in Ossie, and `datatypes.to_ossie` documents omission as a
    legitimate answer, so this stays silent. A column whose `data_type` *is*
    present but unrecognised by `datatypes.to_ossie` is different: the warehouse
    told us the type and it is about to be dropped on the floor, so that case
    logs an issue naming the type before returning `None`.

    `kind` ("field" or "metric") names the Ossie object being built, both in the
    issue code (`TS-FIELD-...` vs `TS-METRIC-...`) and in the message text, so a
    metric calling this does not raise a `TS-FIELD-*` code or say "field" about
    itself — `object_ref` already says `metric:...`, and the code and message
    need to agree with it.
    """
    code_prefix = f"TS-{kind.upper()}"
    table = table_lookup(table_name)
    physical = None
    if table is not None:
        for candidate in table.get("columns", []):
            if candidate.get("name") == column_name:
                physical = candidate
                break
    if physical is None:
        log.add(
            code=f"{code_prefix}-PHYSICAL-COLUMN-MISSING",
            severity=Severity.WARNING,
            message=(
                f"physical column {column_name!r} was not found on table "
                f"{table_name!r}; no datatype is emitted for this {kind}"
            ),
            object_ref=object_ref,
        )
        return None
    data_type = (physical.get("db_column_properties") or {}).get("data_type")
    if data_type is None:
        return None
    if not isinstance(data_type, str):
        # A non-string data_type (e.g. a list in a hand-edited document) has no
        # Ossie equivalent and would crash datatypes.to_ossie on an unhashable
        # value; report it like an unmapped type and emit no datatype.
        log.add(
            code=f"{code_prefix}-DATATYPE-UNMAPPED",
            severity=Severity.WARNING,
            message=(
                f"physical column {column_name!r} on table {table_name!r} has "
                f"non-string data_type {data_type!r}, which has no Ossie "
                f"equivalent; no datatype is emitted for this {kind}"
            ),
            object_ref=object_ref,
        )
        return None
    ossie_type = datatypes.to_ossie(data_type)
    if ossie_type is None:
        log.add(
            code=f"{code_prefix}-DATATYPE-UNMAPPED",
            severity=Severity.WARNING,
            message=(
                f"physical column {column_name!r} on table {table_name!r} has "
                f"warehouse data_type {data_type!r}, which has no Ossie "
                f"equivalent; no datatype is emitted for this {kind}"
            ),
            object_ref=object_ref,
        )
    return ossie_type


def _ai_context(properties: dict) -> dict | str | None:
    """Fold synonyms and free-text AI context into one Ossie `ai_context` value.

    Synonyms need the object form to have somewhere to live; free-text context on its
    own stays a bare string, the simpler of the two shapes Ossie accepts.
    """
    synonyms = properties.get("synonyms")
    instructions = properties.get("ai_context")
    if synonyms and instructions:
        return {"synonyms": list(synonyms), "instructions": instructions}
    if synonyms:
        return {"synonyms": list(synonyms)}
    if instructions:
        return instructions
    return None


def _physical_db_column_name(
    table_name: str, column_name: str, table_lookup: Callable[[str], dict | None]
) -> str | None:
    """The warehouse `db_column_name` of the physical column matching
    `column_name` (its own display name — what a Model `column_id` suffix
    names) on `table_name`, or `None` when the table, the column, or a
    `db_column_name` on it can't be found.

    Used only as a fallback identifier basis — see
    `_field_or_metric_identifier` — for a column whose *display* name has no
    ASCII form: the underlying warehouse column name is almost always ASCII
    even then, and unique within its table by construction, so it survives
    where the display name doesn't.
    """
    table = table_lookup(table_name)
    if table is None:
        return None
    physical = next(
        (p for p in table.get("columns", []) if p.get("name") == column_name), None
    )
    if physical is None:
        return None
    return physical.get("db_column_name")


def _resolve_name_collision(
    built: dict,
    siblings: list[dict],
    log: IssueLog,
    *,
    kind: str,
    display_name: str,
    scope: str,
) -> dict:
    """Give `built` a name no sibling already holds, reporting if it had to.

    Identifier normalisation is many-to-one -- `"Order Date"`, `"Order-Date"`
    and `"order date"` all fold to `order_date` -- so two distinct TML columns
    can arrive here wanting one Ossie identifier. Emitting both produces a
    document with two same-named objects in one scope: `validation/validate.py`
    rejects exact-string duplicates, but the deeper problem is that every
    reference to that name is now ambiguous, and nothing said so.

    Comparison folds case, matching `identifiers.Allocator` and for the same
    reason: Ossie resolves regular identifiers case-insensitively
    (`core-spec/expression_language.md:77`), so `Amount` and `amount` are one
    name to a consumer even though upstream validation only catches the exact
    match.

    The first arrival keeps the plain name; later ones take `_2`, `_3`, ... The
    rename is reported at WARNING rather than applied quietly -- a renamed field
    is a field whose identifier no longer matches what the modeller typed, and
    the author is the only one who can decide whether that matters.
    """
    taken = {sibling["name"].casefold() for sibling in siblings}
    name = built["name"]
    if name.casefold() not in taken:
        return built

    suffix = 1
    candidate = name
    while candidate.casefold() in taken:
        suffix += 1
        candidate = f"{name}_{suffix}"

    log.add(
        code=f"TS-{kind.upper()}-NAME-COLLISION",
        severity=Severity.WARNING,
        message=(
            f"{kind} {display_name!r} normalises to identifier {name!r}, which "
            f"another {kind} in {scope} already holds; it is emitted as "
            f"{candidate!r} instead"
        ),
        object_ref=f"{kind}:{display_name}",
        remedy=(
            f"Rename one of the colliding ThoughtSpot columns if the generated "
            f"identifier matters to downstream consumers."
        ),
    )
    # `name` already exists as a key, so this preserves its position in the
    # mapping and therefore the emitted YAML's key order.
    return {**built, "name": candidate}


def _column_display_name(column: dict, log: IssueLog, *, kind: str) -> str | None:
    """The `name` a `columns[]` entry must carry to become a field or metric,
    or `None` if it cannot.

    `column["name"]` used to be read directly in `convert_field`/
    `convert_metric`, so a `columns[]` entry with no `name` key raised a bare
    `KeyError`, and one whose `name` was present but not a string (an int,
    `null`, or a bool) propagated as a bare `TypeError` out of
    `identifiers.normalise` two calls later, inside
    `_field_or_metric_identifier`, both breaking stash.py's own
    "never a bare traceback" contract. Both are now reported and the column
    skipped, the same graceful degradation every other `TS-{KIND}-*` gap in
    `convert_field`/`convert_metric` already gets, rather than aborting the
    whole model over one malformed column.
    """
    if "name" not in column:
        log.add(
            code=f"TS-{kind.upper()}-NO-NAME",
            severity=Severity.WARNING,
            message=f"a column has no 'name'; it cannot become a {kind}",
            object_ref=f"{kind}:<unnamed>",
        )
        return None
    name = column["name"]
    if not isinstance(name, str):
        log.add(
            code=f"TS-{kind.upper()}-NAME-INVALID",
            severity=Severity.WARNING,
            message=f"column name {name!r} is not a string; it cannot become a {kind}",
            object_ref=f"{kind}:{name!r}",
        )
        return None
    return name


def _field_or_metric_identifier(
    display_name: str,
    physical_hint: str | None,
    allocator: identifiers.Allocator,
    log: IssueLog,
    *,
    kind: str,
    object_ref: str,
) -> str:
    """The Ossie identifier for a field or metric's ThoughtSpot display name.

    The common case is `identifiers.normalise(display_name)`, unchanged. The
    exceptional case — `display_name` has no ASCII alphanumerics for
    `normalise` to fold onto (a CJK-only, Cyrillic-only, Greek-only, or
    punctuation-only name) — used to propagate as `ValueError` out of
    `convert_field`/`convert_metric` entirely, caught by `convert()`'s own
    try/except and misreported as a malformed *column reference* (the
    exception is the same type `identifiers.split_column_ref` raises for a
    genuinely ambiguous reference, and `convert()` could not tell the two
    apart from outside). That also meant the column was dropped rather than
    converted — the same graceful-degradation gap `TS-MODEL-NAME-UNNORMALISABLE`
    already closed at Model scope, here extended to Field/Metric scope, and
    reported under its own code so the two failures are never conflated again.

    The fallback identifier, in preference order:

    1. `physical_hint` — normally the underlying warehouse column's own
       `db_column_name` (see `_physical_db_column_name`), for a
       column_id-backed column. A warehouse identifier is almost always
       ASCII even when the display name labelling it is not, and it is
       unique within its own table by construction (two columns cannot
       share one warehouse name) — so no collision-avoidance is needed for
       this branch; it is naturally distinct the same way an ordinary,
       successfully-normalised identifier is (this converter does not
       collision-check those either, a pre-existing and separate gap — see
       `_index_attribute_columns`).
    2. A fixed placeholder — `kind` itself, i.e. `"field"` or `"metric"` —
       allocated through `allocator`. Reached only when there is no
       `physical_hint` at all (a formula-backed column with no physical
       grounding) or the hint itself also has no ASCII form. `allocator` is
       shared by the caller across every column that can reach this branch,
       so two columns that would otherwise both become `"field"` instead
       become `"field"` and `"field_2"` — distinct, per the `Allocator`
       collision-suffix contract in `identifiers.py`.

    Either fallback always differs from `display_name`, so a caller that
    already stashes the original display name whenever the identifier
    differs from it (metrics do; fields carry it in `label` instead, which
    is populated independently of this call and needs no stash) picks this
    case up for free — nothing here writes a stash entry itself, only logs
    the WARNING naming what happened.
    """
    try:
        return identifiers.normalise(display_name)
    except ValueError:
        pass

    fallback: str | None = None
    if physical_hint:
        try:
            fallback = identifiers.normalise(physical_hint)
        except ValueError:
            fallback = None
    source = "the underlying warehouse column name" if fallback is not None else "a placeholder"
    if fallback is None:
        fallback = allocator.allocate(kind)

    log.add(
        code=f"TS-{kind.upper()}-NAME-UNNORMALISABLE",
        severity=Severity.WARNING,
        message=(
            f"{kind} name {display_name!r} has no ASCII alphanumerics for "
            f"normalise() to fold onto; {source} is used as its identifier "
            f"instead: {fallback!r}"
        ),
        object_ref=object_ref,
    )
    return fallback


def convert_field(
    column: dict,
    formulas: dict[str, dict],
    table_lookup: Callable[[str], dict | None],
    resolve: Callable[[str, str], tuple[str, str] | None],
    log: IssueLog,
    allocator: identifiers.Allocator | None = None,
) -> dict | None:
    """Convert one Model `columns[]` entry into an Ossie field, or `None`.

    `column` is a ThoughtSpot Model `columns[]` entry. A physical column carries
    `column_id` (`TABLE::Column Name`); a computed column carries `formula_id`
    instead, naming an entry in the model's `formulas[]` list. `formulas` is that
    list reshaped into a lookup keyed by each entry's `id`, value the whole entry,
    so `formulas[column["formula_id"]]["expr"]` is the expression text — this
    function reads the expression from there, never from the column itself. A
    `formula_id` absent from `formulas`, a column with neither key, or a
    `column_type` that is not `ATTRIBUTE`, produces no field.

    `allocator` scopes fallback-identifier collision avoidance when this
    column's display name has no ASCII form — see
    `_field_or_metric_identifier`. The caller (`convert()`) shares one
    `Allocator` across every field in the model so two colliding fallbacks
    never collide with each other; a caller that omits it (every existing
    single-column test in this suite) gets a fresh, private one, which is
    exactly as correct for a call that only ever converts one column at a
    time.
    """
    properties = _tml_mapping(column.get("properties"), "column `properties`")
    if properties.get("column_type") != "ATTRIBUTE":
        return None
    if allocator is None:
        allocator = identifiers.Allocator()

    display_name = _column_display_name(column, log, kind="field")
    if display_name is None:
        return None
    object_ref = f"field:{display_name}"

    if "column_id" in column:
        table_name, column_name = identifiers.split_column_ref(f"[{column['column_id']}]")
        field_name = _field_or_metric_identifier(
            display_name,
            _physical_db_column_name(table_name, column_name, table_lookup),
            allocator, log, kind="field", object_ref=object_ref,
        )
        field: dict = {"name": field_name, "label": display_name}
        expr = identifiers.format_column_ref(table_name, column_name)
        field["expression"] = expression_object(
            expression_entries(expr, resolve, log, object_ref=object_ref)
        )
        datatype = _physical_datatype(
            table_name, column_name, table_lookup, log, object_ref=object_ref
        )
        if datatype is not None:
            field["datatype"] = datatype
    elif "formula_id" in column:
        formula_id = column["formula_id"]
        formula_entry = formulas.get(formula_id)
        if formula_entry is None:
            log.add(
                code="TS-FIELD-FORMULA-MISSING",
                severity=Severity.WARNING,
                message=(
                    f"column {display_name!r} has formula_id {formula_id!r}, which "
                    f"matches no formulas[] entry; no field can be built"
                ),
                object_ref=object_ref,
            )
            return None
        if "expr" not in formula_entry:
            log.add(
                code="TS-FIELD-FORMULA-MISSING",
                severity=Severity.WARNING,
                message=(
                    f"column {display_name!r} has formula_id {formula_id!r}, whose "
                    f"formulas[] entry has no expr; no field can be built"
                ),
                object_ref=object_ref,
            )
            return None
        expr = formula_entry["expr"]
        dataset = attribute_dataset(expr, resolve, log, object_ref=object_ref)
        if dataset is None:
            return None
        field_name = _field_or_metric_identifier(
            display_name, None, allocator, log, kind="field", object_ref=object_ref,
        )
        field: dict = {"name": field_name, "label": display_name}
        field["expression"] = expression_object(
            expression_entries(expr, resolve, log, object_ref=object_ref)
        )
    else:
        log.add(
            code="TS-FIELD-NO-SOURCE",
            severity=Severity.WARNING,
            message=(
                "column has neither a physical column_id nor a formula_id; "
                "no field can be built"
            ),
            object_ref=object_ref,
        )
        return None

    description = column.get("description")
    if description:
        field["description"] = description

    ai_context = _ai_context(properties)
    if ai_context is not None:
        field["ai_context"] = ai_context

    return field


#: TML column aggregation -> the Ossie aggregate applied to the column expression.
#: `NONE` means the column carries no aggregate at all, which is distinct from absent.
_AGGREGATION = {
    "SUM": "SUM", "COUNT": "COUNT", "AVERAGE": "AVG", "MIN": "MIN", "MAX": "MAX",
    "COUNT_DISTINCT": "COUNT_DISTINCT", "STD_DEVIATION": "STDDEV", "VARIANCE": "VARIANCE",
    "NONE": None,
}

#: Aggregations that always report themselves as Integer, regardless of the underlying
#: physical column's own warehouse type — a COUNT of DOUBLEs is still a whole number
#: of rows.
_COUNT_AGGREGATIONS = frozenset({"COUNT", "COUNT_DISTINCT"})

#: The Ossie datatypes `SUM` is meaningful over. Used only to decide whether
#: ThoughtSpot's *implicit* SUM default may be applied to a MEASURE column that
#: declares no `aggregation` -- never to second-guess an aggregation the
#: document actually states, which is the author's instruction and is emitted
#: whatever its column's type.
#:
#: `Boolean` is excluded deliberately. Some warehouses will sum it as 0/1, but
#: ThoughtSpot does not model it as numeric and the result of guessing wrong is
#: a number nobody asked for.
_SUMMABLE_DATATYPES = frozenset({"Integer", "Decimal", "Float"})

#: The three TML shapes a metric can arrive as (the stash's `shape` key), so a
#: return trip can reproduce the source shape instead of collapsing every metric
#: into the same one. The values themselves live in constants.py
#: (METRIC_SHAPE_*) — shared with ossie_to_thoughtspot.py, the reader.
#: `METRIC_SHAPE_FORMULA` is also what a document with no stash at all defaults
#: to on the way back — a plain formulas[] entry, aggregate already baked into
#: its expr — so it is the one value never worth writing to the stash: writing
#: it or omitting it produces the same reconstruction either way.

#: TML column aggregation -> the catalog `spec_name` whose DIRECT template is
#: ThoughtSpot's own native rendering of that aggregate (`"sum ( {0} )"`,
#: `"unique count ( {0} )"`, ...). Reused for two different jobs: composing the
#: THOUGHTSPOT dialect entry for a load-bearing aggregation (`_compose_aggregate_entries`)
#: and — via `_AGGREGATE_CALL_NAMES` below — recognising when a formula's own outer call
#: is *already* one of these. Both jobs read the same catalog rows, so "what do we
#: render" and "is this already rendered" cannot silently disagree the way two
#: independently hand-typed lists could.
_AGGREGATION_CATALOG_SPEC = {
    "SUM": "SUM(expr)", "COUNT": "COUNT(expr)", "AVERAGE": "AVG(expr)",
    "MIN": "MIN(expr)", "MAX": "MAX(expr)", "COUNT_DISTINCT": "COUNT(DISTINCT expr)",
    "STD_DEVIATION": "STDDEV(expr)", "VARIANCE": "VARIANCE(expr)",
}

#: MEDIAN(expr) has no TML `aggregation` enum counterpart at all, but `median ( ... )`
#: is a genuine native ThoughtSpot aggregate and must still be recognised as one when
#: it appears in an expression — see `_contains_aggregate_call`.
_NATIVE_AGGREGATE_SPECS = (*_AGGREGATION_CATALOG_SPEC.values(), "MEDIAN(expr)")

#: ThoughtSpot's grouped/windowed aggregations — the *performant* pattern the
#: catalog's window-function rows prefer over a raw `sql_*_aggregate_op`
#: pass-through. None is the target of any TML `aggregation` enum value, so they
#: cannot come from `_AGGREGATION_CATALOG_SPEC`.
#:
#: Imported from the reverse inventory rather than named here. This constant
#: previously read `"group_aggregate"` alone, above a comment asserting "there is
#: exactly one such construct" — while the same package's reverse inventory
#: registered four more (`group_sum`, `group_count`, `group_stddev`,
#: `group_variance`). A MEASURE column carrying `group_sum ( ... )` was therefore
#: classified as a scalar formula and had its own `aggregation` composed on top,
#: emitting `sum ( group_sum ( ... ) )` with no issue raised.
_GROUP_AGGREGATE_CALLS = GROUP_AGGREGATE_CALL_NAMES

#: Every `Variant` that denotes an *aggregate* `sql_*_op` pass-through wrapper,
#: derived by filtering the enum on its own `_aggregate_op` naming convention
#: rather than listing `sql_int_aggregate_op` / `sql_double_aggregate_op` by hand,
#: so a future aggregate variant is covered the moment it is added to `_types.py`
#: without a second edit here.
_SQL_AGGREGATE_OP_CALLS = frozenset(
    variant.value for variant in Variant if variant.value.endswith("_aggregate_op")
)

#: Every ThoughtSpot call name that already aggregates: the native DIRECT catalog
#: templates (derived from the catalog itself, never retyped by hand, via the same
#: `emit_direct` the rest of this package uses to render them — see the task report
#: for why), plus all NINE `group_*` names (`group_aggregate` and the eight
#: shorthands `group_sum`/`group_count`/`group_stddev`/`group_variance`/`group_max`/
#: `group_min`/`group_average`/`group_unique_count`), and the `sql_*_aggregate_op`
#: pass-through family.
#: This set alone is not the whole safety story — see `_contains_aggregate_call`,
#: which also scans for these names at *any* nesting depth, not only as an
#: expression's own outer call, because the catalog will always hold aggregate
#: constructs beyond whatever a fixed enumeration lists.
#: ThoughtSpot call name -> the TML `aggregation` enum value that renders it.
#:
#: The INVERSE of `_AGGREGATION_CATALOG_SPEC`, derived from the same catalog rows
#: rather than hand-typed, for the reason given above it: "what do we render" and
#: "what did we just read" cannot silently disagree when both read one source.
#: Two-word names (`unique count`) come out whole, because `formula.split_call`
#: returns the call name as one unit.
_AGGREGATION_BY_CALL_NAME = {
    formula.split_call(emit_direct(CATALOG[spec], ["x"]))[0].strip().lower(): aggregation
    for aggregation, spec in _AGGREGATION_CATALOG_SPEC.items()
}


_AGGREGATE_CALL_NAMES = (
    frozenset(
        formula.split_call(emit_direct(CATALOG[spec], ["x"]))[0].lower()
        for spec in _NATIVE_AGGREGATE_SPECS
    )
    | _GROUP_AGGREGATE_CALLS
    | _SQL_AGGREGATE_OP_CALLS
)


def _is_bare_group_aggregate(expr: str) -> bool:
    """Whether `expr`'s outer call is `group_aggregate` itself.

    The distinction that matters: a bare `group_aggregate ( ... )` takes its
    surfacing column's `aggregation` the way a raw column does, while
    `sum ( group_aggregate ( ... ) )` -- wrapped -- does not, and neither do the
    `group_sum`/`group_average` shorthands, which behave like ordinary
    formulas.
    """
    call = formula.split_call(expr)
    return call is not None and call[0].strip().lower() == "group_aggregate"


def _outer_call_is_aggregate(expr: str) -> bool:
    """Whether `expr`'s own outer call (not something nested inside it) is a
    native ThoughtSpot aggregate.

    `formula.split_call` returning `None` — not a single outer call, as in
    `[A::x] - [B::y]` — means there is no outer call for it to be one. Matching
    is case-insensitive (ThoughtSpot's formula functions are not case-sensitive)
    and compares the whole call name as one unit, so a two-word name like
    `unique count` is matched by both words together, never by either alone.

    This is the *documented no-op* case: `sum ( [T::x] )` with a column
    aggregation of `SUM`, `AVERAGE`, or anything else is a real, common shape —
    ThoughtSpot's UI sets an aggregation on a formula column routinely, whether
    or not the formula's own expression already aggregates — and discarding a
    redundant one here is expected behaviour, not a loss. See `convert_metric`
    for why this case stays silent while `_contains_aggregate_call` below (an
    aggregate *nested inside*, not as the outer call) is reported.
    """
    call = formula.split_call(expr)
    if call is None:
        return False
    name, _args = call
    return name.lower() in _AGGREGATE_CALL_NAMES


def _contains_aggregate_call(expr: str) -> bool:
    """Whether an aggregate call appears anywhere in `expr`, at any nesting depth.

    Checking only `expr`'s own outer call (`_outer_call_is_aggregate`) is not
    enough: an aggregate can be buried inside a scalar wrapper the outer call
    does not name at all — `round ( sum ( [T::x] ) , 2 )` has `round` as its
    outer call, not `sum`, but the expression as a whole still aggregates.
    `formula.find_call_names` finds every call at every depth, so this checks
    the whole expression rather than the single outer position. Matching is
    case-insensitive and compares each call's whole name, exactly as
    `_outer_call_is_aggregate` does.

    Used only for the case `_outer_call_is_aggregate` already says `False` for:
    see `convert_metric`, where an aggregate nested here (but not as the outer
    call) is the one shape worth a warning — the outer-call case is silent by
    design, and warning there too would fire on the common, correct case and
    train readers to ignore the issue log.
    """
    return any(name.lower() in _AGGREGATE_CALL_NAMES for name in formula.find_call_names(expr))


def _compose_aggregate_entries(
    inner_expr: str,
    aggregation_raw: str,
    resolve: Callable[[str, str], tuple[str, str] | None],
    log: IssueLog,
    *,
    object_ref: str,
) -> list[dict[str, str]]:
    """Dialect entries for a load-bearing column aggregation wrapping `inner_expr`.

    `inner_expr` is `[TABLE::Column]` for a physical column, or the verbatim scalar
    `formulas[].expr` text for a formula-backed one — in both cases the text the
    column-level `aggregation` rolls up. There is no single TML string that already
    represents "this column plus its aggregation": TML records the two as separate
    values (the Metric-level `aggregation` row in the construct-mapping document), so
    — unlike `expression_entries` — building the THOUGHTSPOT entry here is a genuine
    construction, not a reconstruction of something that already existed as one
    string. `inner_expr` itself still travels through untouched, inside the wrapper
    `emit_direct` builds around it.

    The portable ANSI_SQL sibling is composed the same way, but only when
    `inner_expr` itself produces one via `expression_entries` — wrapping a guess
    around a non-portable inner expression would be exactly the kind of invented
    translation this converter otherwise refuses to emit, and `expression_entries`
    already logs why it can't when that happens.
    """
    construct = CATALOG[_AGGREGATION_CATALOG_SPEC[aggregation_raw]]
    ts_expr = emit_direct(construct, [inner_expr])
    entries: list[dict[str, str]] = [{"dialect": DIALECT, "expression": ts_expr}]

    # This helper only ever composes a metric's aggregation (never a field's), so
    # "metric" is hardcoded here rather than threaded through as a parameter.
    inner_entries = expression_entries(
        inner_expr, resolve, log, object_ref=object_ref, kind="metric"
    )
    inner_ansi = next(
        (e["expression"] for e in inner_entries if e["dialect"] == PORTABLE_DIALECT), None
    )
    if inner_ansi is not None:
        if aggregation_raw == "COUNT_DISTINCT":
            ansi_expr = f"COUNT(DISTINCT {inner_ansi})"
        else:
            ansi_expr = f"{_AGGREGATION[aggregation_raw]}({inner_ansi})"
        entries.append({"dialect": PORTABLE_DIALECT, "expression": ansi_expr})
    return entries


def _metric_datatype(
    table_name: str,
    column_name: str,
    aggregation_raw: str,
    table_lookup: Callable[[str], dict | None],
    log: IssueLog,
    *,
    object_ref: str,
) -> str | None:
    """The Ossie datatype for a bare-aggregate-over-physical-column metric, or `None`.

    `COUNT` and `COUNT(DISTINCT ...)` always report `Integer`, regardless of the
    underlying column's own warehouse type — counting DOUBLEs still counts whole
    rows. Every other aggregation (including `NONE`, a bare unaggregated column)
    reports the physical column's own mapped type, via the same `_physical_datatype`
    a field uses, so the absent-vs-unmapped distinction it already makes (nothing to
    log for a column with no declared type; an issue for one whose declared type has
    no Ossie mapping) applies here unchanged.
    """
    if aggregation_raw in _COUNT_AGGREGATIONS:
        return "Integer"
    return _physical_datatype(
        table_name, column_name, table_lookup, log, object_ref=object_ref, kind="metric"
    )


def convert_metric(
    column: dict,
    formulas: dict[str, dict],
    table_lookup: Callable[[str], dict | None],
    resolve: Callable[[str, str], tuple[str, str] | None],
    log: IssueLog,
    allocator: identifiers.Allocator | None = None,
) -> dict | None:
    """Convert one Model `columns[]` entry into an Ossie metric, or `None`.

    `column` is a ThoughtSpot Model `columns[]` entry; only `column_type: MEASURE`
    becomes a metric — an `ATTRIBUTE` column belongs to `convert_field` instead, and
    building a metric for one here would produce two competing Ossie objects
    surfacing the same TML column.

    As with `convert_field`, a physical column carries `column_id` (`TABLE::Column
    Name`) and a computed one carries `formula_id`, resolved against `formulas`
    (keyed by each entry's `id`) exactly the same way. Either shape composes with
    `properties.aggregation` per the Metric-level `aggregation` row: load-bearing on
    a `column_id` metric and on a *scalar* formula (the two compose into
    `AGG(<scalar expr>)`). Two different shapes are a no-op instead, and only one
    of them is reported:

    - The formula's own outer call already aggregates (`sum ( ... )`,
      `group_aggregate ( ... )`, ...). This is the documented, common case —
      ThoughtSpot's UI sets a column aggregation on a formula column routinely,
      redundant or not — so the column-level value is discarded silently, without
      logging anything. A warning here would fire on a large fraction of ordinary,
      correct metrics and teach readers to stop reading the issue log.
    - An aggregate is *nested* inside a still-scalar outer call
      (`round ( sum ( ... ) , 2 )` — `round` is scalar, `sum` is buried one level
      in). Composing here would silently double-aggregate an already-reduced
      value, exactly as the first case would, but this is the one shape where a
      reader might reasonably expect composition and not get it — so it is
      reported.

    See `_outer_call_is_aggregate` and `_contains_aggregate_call` for how the two
    are told apart, and the module docstring for why detection and composition
    share one source.

    An unrecognised `aggregation` value (not one of TML's documented enum members)
    is treated as `NONE` and logged — the value was present and could not be
    understood, which is a loss worth reporting, unlike an absent `aggregation` key,
    which defaults to `NONE` silently.

    Metrics have no `label` field (unlike fields): when identifier normalisation changes
    the identifier, the exact ThoughtSpot display name is stashed as `tml_name`
    rather than carried in a dedicated field.

    Which of the three TML shapes produced this metric — `column_aggregation`,
    `scalar_formula_plus_aggregation`, or `formula` — is stashed as `shape`, so a
    return trip can reproduce the source shape instead of collapsing all three
    into one. `formula` is omitted rather than written: it is also what a
    document with no stash defaults to on the way back, so writing it would
    change nothing about the reconstruction while making the payload heavier.

    `allocator` is `convert_field`'s own parameter, mirrored here — see its
    docstring. Metrics are model-scoped in Ossie (unlike fields, scoped per
    dataset), so `convert()` shares a *different* `Allocator` across metrics
    than it does across fields; a caller that omits it gets a fresh, private
    one, correct for a call that only ever converts one column.
    """
    properties = _tml_mapping(column.get("properties"), "column `properties`")
    if properties.get("column_type") != "MEASURE":
        return None
    if allocator is None:
        allocator = identifiers.Allocator()

    display_name = _column_display_name(column, log, kind="metric")
    if display_name is None:
        return None
    object_ref = f"metric:{display_name}"

    # ThoughtSpot's default for a MEASURE column with no `aggregation` key is
    # SUM, not "no aggregation" (confirmed by ThoughtSpot). Reading absent as
    # NONE emitted a metric with no aggregate at all, so a column the product
    # sums came across as a raw per-row value: a different number, silently.
    #
    # But the default may only be APPLIED where this converter can see that
    # nothing already aggregates. It cannot see through a formula
    # cross-reference: `[formula_total_profit] / [formula_total_sales]` is a
    # ratio of two aggregates and looks scalar, so composing the default around
    # it yields `sum ( [formula_a] / [formula_b] )` -- double aggregation, which
    # is the silent-wrong-number class this converter exists to avoid. Where the
    # default cannot be applied safely it is left off and an issue says so,
    # which is a loud loss rather than a quiet wrong answer.
    #
    # `explicit_none` below still distinguishes a key that SAYS NONE, which is a
    # real instruction rather than an absence, and which must round-trip.
    aggregation_is_default = "aggregation" not in properties
    aggregation_raw = properties.get("aggregation", "SUM")
    # A non-string aggregation (a list or dict in a hand-edited document) would
    # make the `not in _AGGREGATION` membership test raise on an unhashable
    # value; treat it as unrecognised and fall back to NONE like any other
    # unknown aggregation rather than letting a bare TypeError escape.
    if not isinstance(aggregation_raw, str) or aggregation_raw not in _AGGREGATION:
        log.add(
            code="TS-METRIC-AGGREGATION-UNKNOWN",
            severity=Severity.WARNING,
            message=(
                f"column {display_name!r} has aggregation {aggregation_raw!r}, which "
                f"is not one of the TML aggregation values this converter recognises; "
                f"treated as NONE"
            ),
            object_ref=object_ref,
        )
        aggregation_raw = "NONE"
    aggregation = _AGGREGATION[aggregation_raw]
    load_bearing_aggregation: str | None = None
    #: The key was PRESENT and said NONE, as opposed to being absent. Read from
    #: `properties` directly because `aggregation_raw` cannot tell the two apart
    #: -- `.get("aggregation", "NONE")` yields "NONE" for both, which is the
    #: collapse that lost this value in the first place.
    explicit_none = properties.get("aggregation") == "NONE"
    #: ...and worth recording only where the aggregation would otherwise DO
    #: something: a raw column, or a scalar formula. Where the expression
    #: already aggregates, the column property is a documented no-op, so NONE
    #: and absent genuinely mean the same thing and stashing it would put a
    #: payload on a document that needs none.
    explicit_none_is_load_bearing = False

    if "column_id" in column:
        # A raw column aggregates by its property alone, so NONE is load-bearing.
        explicit_none_is_load_bearing = explicit_none
        metric_shape = METRIC_SHAPE_COLUMN_AGGREGATION
        table_name, column_name = identifiers.split_column_ref(f"[{column['column_id']}]")
        metric_name = _field_or_metric_identifier(
            display_name,
            _physical_db_column_name(table_name, column_name, table_lookup),
            allocator, log, kind="metric", object_ref=object_ref,
        )
        metric: dict = {"name": metric_name}
        field_ref = identifiers.format_column_ref(table_name, column_name)
        # The implicit SUM default is only safe over a column SUM means
        # something for. A VARCHAR or DATE column marked MEASURE with no
        # `aggregation` key would otherwise come out as `sum ( [t::col] )`,
        # which is not a valid metric -- raised by @jbonofre reviewing
        # apache/ossie#463 as the cost of the default this converter now
        # applies.
        #
        # Only a *declared, known, non-summable* type declines it. An absent
        # or unmapped type leaves the default in place: the point of the
        # default is that ThoughtSpot applies SUM when nothing says otherwise,
        # and withholding it on a column whose type we merely cannot read
        # would reintroduce the raw-per-row bug the default exists to fix.
        #
        # An aggregation the document STATES is never second-guessed here,
        # whatever the column's type -- that is the author's instruction, and
        # `count ( [t::name] )` over a VARCHAR is perfectly ordinary.
        if aggregation is not None and aggregation_is_default:
            declared = _physical_datatype(
                table_name, column_name, table_lookup, IssueLog(),
                object_ref=object_ref, kind="metric",
            )
            if declared is not None and declared not in _SUMMABLE_DATATYPES:
                log.add(
                    code="TS-METRIC-AGGREGATION-DEFAULT-NOT-SUMMABLE",
                    severity=Severity.WARNING,
                    message=(
                        f"column {display_name!r} is a MEASURE with no "
                        f"aggregation, but its type is {declared}, which SUM "
                        f"is not meaningful over; ThoughtSpot's implicit SUM "
                        f"default is not applied and the metric is emitted "
                        f"unaggregated. Set an explicit aggregation on the "
                        f"column if one is intended"
                    ),
                    object_ref=object_ref,
                )
                aggregation, aggregation_raw = None, "NONE"
                # Declining is only half the job. The source column carries no
                # `aggregation` key, and absent means SUM to ThoughtSpot -- so
                # emitting the metric unaggregated and saying nothing else puts
                # the SUM straight back on the return trip, and the document in
                # between disagrees with both ends of it. Recording the decline
                # as a load-bearing NONE makes the returned TML say `NONE`
                # explicitly, which is the one spelling all three agree on.
                #
                # This deliberately does NOT reproduce the source byte-for-byte:
                # the source had no key and the return has `aggregation: NONE`.
                # That is a repair, not a drift -- a MEASURE column ThoughtSpot
                # would SUM over a VARCHAR is not a model that works, and the
                # alternative is to hand back the same broken one. Raised by
                # @jbonofre reviewing apache/ossie-converters#18.
                explicit_none_is_load_bearing = True
        if aggregation is None:
            dialects = expression_entries(
                field_ref, resolve, log, object_ref=object_ref, kind="metric"
            )
        else:
            dialects = _compose_aggregate_entries(
                field_ref, aggregation_raw, resolve, log, object_ref=object_ref
            )
        metric["expression"] = expression_object(dialects)
        datatype = _metric_datatype(
            table_name, column_name, aggregation_raw, table_lookup, log, object_ref=object_ref
        )
        if datatype is not None:
            metric["datatype"] = datatype
    elif "formula_id" in column:
        formula_id = column["formula_id"]
        formula_entry = formulas.get(formula_id)
        if formula_entry is None:
            log.add(
                code="TS-METRIC-FORMULA-MISSING",
                severity=Severity.WARNING,
                message=(
                    f"column {display_name!r} has formula_id {formula_id!r}, which "
                    f"matches no formulas[] entry; no metric can be built"
                ),
                object_ref=object_ref,
            )
            return None
        if "expr" not in formula_entry:
            log.add(
                code="TS-METRIC-FORMULA-MISSING",
                severity=Severity.WARNING,
                message=(
                    f"column {display_name!r} has formula_id {formula_id!r}, whose "
                    f"formulas[] entry has no expr; no metric can be built"
                ),
                object_ref=object_ref,
            )
            return None
        expr = formula_entry["expr"]
        metric_name = _field_or_metric_identifier(
            display_name, None, allocator, log, kind="metric", object_ref=object_ref,
        )
        metric: dict = {"name": metric_name}
        if aggregation is None:
            # Nothing to compose: the verbatim expr, untouched, is the whole metric.
            # An EXPLICIT NONE reaches here too, because `_AGGREGATION["NONE"]`
            # is `None` -- so this is where it has to be recognised, not in the
            # scalar branch below, which it never reaches. It is load-bearing
            # exactly when the expression does not already aggregate.
            explicit_none_is_load_bearing = explicit_none and not (
                _outer_call_is_aggregate(expr) or _contains_aggregate_call(expr)
            )
            metric_shape = METRIC_SHAPE_FORMULA
            dialects = expression_entries(
                expr, resolve, log, object_ref=object_ref, kind="metric"
            )
        elif _outer_call_is_aggregate(expr):
            # Mostly the documented no-op: the expression's own call already
            # aggregates, and ThoughtSpot's UI sets a column aggregation on a
            # formula column like this routinely whether or not it is
            # redundant. Discarding it is expected, not a loss, so nothing is
            # logged -- warning on this common, correct shape would train
            # readers to ignore the issue log entirely. Confirmed on a live
            # cluster: a model carrying `sum([SALES])` WITH `aggregation: SUM`
            # returns the same numbers as the source.
            #
            # ONE EXCEPTION, and it changes the answer. A BARE
            # `group_aggregate ( ... )` -- not itself wrapped in an aggregate --
            # behaves like a raw column: ThoughtSpot may APPLY the column's
            # aggregation to it. (`sum ( group_aggregate ( ... ) )` is wrapped,
            # so there the property is inert again, as are the
            # `group_sum`/`group_average` shorthands, which behave like any
            # other formula.) This comment used to name `group_aggregate` among
            # the no-ops, and the value was dropped with the rest -- silently,
            # since nothing is logged on this path.
            #
            # Ossie's metric expression has nowhere to put it, so it is
            # preserved verbatim in the stash rather than discarded or folded
            # into the expression, which would change what the formula means.
            if _is_bare_group_aggregate(expr) and not aggregation_is_default:
                # Only an EXPLICIT value is preserved. A defaulted one is not
                # information the source document carried, and re-emitting it
                # would add an `aggregation` key where the author wrote none --
                # a byte the round trip should not invent. Absent still means
                # SUM to ThoughtSpot on the way back, so nothing is lost by
                # leaving it absent, and fidelity is kept.
                load_bearing_aggregation = aggregation_raw
            metric_shape = METRIC_SHAPE_FORMULA
            dialects = expression_entries(
                expr, resolve, log, object_ref=object_ref, kind="metric"
            )
        elif _contains_aggregate_call(expr):
            # Not the outer call, but an aggregate is nested somewhere inside
            # (round ( sum ( ... ) , 2 ), or a sql_*_aggregate_op pass-through
            # buried in a larger expression). This is the one shape where a
            # reader might reasonably expect composition and not get it, so
            # it is the one shape worth telling them about: composing here
            # would silently double-aggregate an already-reduced value.
            log.add(
                code="TS-METRIC-AGGREGATION-ALREADY-AGGREGATED",
                severity=Severity.WARNING,
                message=(
                    f"column {display_name!r}'s expression already contains an "
                    f"aggregate; "
                    + (
                        f"ThoughtSpot's default aggregation is not applied"
                        if aggregation_is_default
                        else f"the column-level aggregation {aggregation_raw!r} was ignored"
                    )
                    + " to avoid double-aggregating"
                ),
                object_ref=object_ref,
            )
            metric_shape = METRIC_SHAPE_FORMULA
            dialects = expression_entries(
                expr, resolve, log, object_ref=object_ref, kind="metric"
            )
        elif aggregation_is_default and formula.find_formula_refs(expr):
            # Scalar-looking, but it references other formulas whose own
            # expressions may aggregate. ThoughtSpot's default would resolve
            # against the real definitions; this converter cannot, so it
            # declines rather than guessing a wrapper around them.
            log.add(
                code="TS-METRIC-AGGREGATION-DEFAULT-UNRESOLVED",
                severity=Severity.WARNING,
                message=(
                    f"column {display_name!r} has no explicit aggregation, and its "
                    f"expression references the formula(s) "
                    f"{', '.join(formula.find_formula_refs(expr))}, whose own "
                    f"aggregation this converter cannot resolve; ThoughtSpot's "
                    f"default aggregation is not applied, because composing one "
                    f"around an expression that already aggregates would "
                    f"double-aggregate"
                ),
                object_ref=object_ref,
            )
            metric_shape = METRIC_SHAPE_FORMULA
            dialects = expression_entries(
                expr, resolve, log, object_ref=object_ref, kind="metric"
            )
        else:
            # A genuinely scalar expr: the column aggregation is load-bearing, so
            # compose it.
            #
            # When that aggregation is the IMPLICIT default rather than a stated
            # one, this is the one place the summability guard above cannot
            # follow. A formula declares no type anywhere in TML -- neither
            # `columns[]` nor `formulas[]` has a `data_type` key -- so there is
            # nothing to read, and nothing in this package can supply it: the
            # forward catalog's `variant` types 37 of 146 constructs and
            # describes the pass-through SQL op kind rather than a return type,
            # and `expressions/reverse.py` carries no return types at all.
            # So `sum ( concat ( [t::a] , [t::b] ) )` is composable here and
            # cannot be ruled out the way a VARCHAR column can.
            #
            # Declining instead would be worse: a formula NEVER has a declared
            # type, so "decline when untyped" means never defaulting any scalar
            # formula, which contradicts the rule the default exists to serve.
            # So it composes, and says that it did so without being able to
            # check. Measured across 31 real models: all 128 formula-backed
            # MEASURE columns carry an explicit aggregation, so this reports on
            # nothing in that corpus -- it is a hole being closed honestly
            # rather than a common case being made noisy. Raised by @jbonofre
            # reviewing apache/ossie-converters#18.
            if aggregation_is_default:
                log.add(
                    code="TS-METRIC-AGGREGATION-DEFAULT-UNTYPED-FORMULA",
                    severity=Severity.WARNING,
                    message=(
                        f"column {display_name!r} has no explicit aggregation, so "
                        f"ThoughtSpot's implicit SUM default is composed around "
                        f"its formula; a formula declares no datatype in TML, so "
                        f"unlike a physical column this cannot be checked for "
                        f"summability. If the expression does not return a "
                        f"number, set an explicit aggregation on the column"
                    ),
                    object_ref=object_ref,
                )
            metric_shape = METRIC_SHAPE_SCALAR_FORMULA_PLUS_AGGREGATION
            dialects = _compose_aggregate_entries(
                expr, aggregation_raw, resolve, log, object_ref=object_ref
            )
        metric["expression"] = expression_object(dialects)
        # A formula carries no declared type anywhere in TML — neither columns[] nor
        # formulas[] has a data_type key — so datatype is always omitted
        # here, and never logged: there was never a value here to lose.
    else:
        log.add(
            code="TS-METRIC-NO-SOURCE",
            severity=Severity.WARNING,
            message=(
                "column has neither a physical column_id nor a formula_id; "
                "no metric can be built"
            ),
            object_ref=object_ref,
        )
        return None

    stash_payload: dict = {}
    if metric_name != display_name:
        stash_payload[STASH_TML_NAME] = display_name
    if metric_shape != METRIC_SHAPE_FORMULA:
        stash_payload[METRIC_STASH_SHAPE] = metric_shape
    if load_bearing_aggregation is not None:
        stash_payload[METRIC_STASH_COLUMN_AGGREGATION] = load_bearing_aggregation
    if explicit_none_is_load_bearing:
        # Recorded because Ossie cannot: see METRIC_STASH_AGGREGATION_NONE.
        stash_payload[METRIC_STASH_AGGREGATION_NONE] = True
    metric = _write_stash_safely(metric, stash_payload, log, object_ref)

    description = column.get("description")
    if description:
        metric["description"] = description

    ai_context = _ai_context(properties)
    if ai_context is not None:
        metric["ai_context"] = ai_context

    return metric


# ---------------------------------------------------------------------------
# Assembly: datasets, the cross-model resolver, relationships, and convert()
# ---------------------------------------------------------------------------
#
# Everything above converts one column at a time and takes `resolve` as a
# given. Nothing above can build `resolve` itself -- it maps a raw TML
# reference to "dataset.field", and that mapping cannot exist until every
# dataset in the model is known. That is the one job only this section can
# do, and everything else here exists to support it: datasets have to be
# built first (so their names -- the model_tables[] alias-or-name, never
# normalised -- are known), then `resolve` is a closure over that, then
# fields and metrics are converted through it, then joins become
# relationships, then keys are derived from the relationships that qualify.
#
# A malformed reference anywhere in a TML document (an ambiguous `column_id`
# or join condition -- `identifiers.split_column_ref` raising on purpose
# rather than mis-splitting) is caught per object: the object is skipped, an
# issue names it, and the rest of the model still converts. Nothing here lets
# one bad reference abort the whole conversion.


def _index_attribute_columns(
    columns: list[dict], log: IssueLog
) -> set[tuple[str, str]]:
    """`{(TABLE, physical column display name)}`, for every ATTRIBUTE
    `columns[]` entry bound to a valid physical `column_id`.

    This is the set `resolve()` gates cross-references against: a bare
    `[TABLE::Column]` reference is portable only when it names a column the
    model actually surfaces as a field. MEASURE-only columns are deliberately
    excluded -- Name Resolution in core-spec/spec.md says metrics refer to
    dataset fields, not source columns, so a metric over a MEASURE with no
    ATTRIBUTE sibling stays THOUGHTSPOT-only (`TS-EXPR-UNRESOLVED`) rather
    than emitting an ANSI_SQL sibling that names an unsurfaced warehouse
    column. It has to be built ahead of Phase 3 (fields and metrics) because
    a formula processed early in that phase can reference a column defined
    later in the same `columns[]` list -- the gate needs to already know
    about every ATTRIBUTE column, not just the ones converted so far.

    Membership only -- no identifier value. An earlier revision stored
    `identifiers.normalise(column["name"])` as the value here, on the theory
    that `resolve()`'s caller needed to know the field's actual identifier
    up front. It didn't: every real consumer of the value only ever tested
    membership (see `resolve()` in `convert()`), and the one place that did
    read the *value* (Phase 3.5's `sql_output_columns` stash) now reads
    `built_field_names`, populated from the field `convert_field` actually
    built, in `convert()`'s Phase 3 -- the one place that identifier is
    truly known, rather than a second, independent recomputation of it here
    that had to somehow stay in exact sync. That sync was already fragile
    (see the note on `convert_field`'s own `allocator` parameter) and it
    silently broke the moment a column's display name failed to normalise:
    this index used to drop such a column from the gate entirely, on the
    theory that `convert_field` would drop the field too -- true before
    `convert_field` grew a fallback identifier, and a real correctness bug
    once it did, because a cross-reference to that column then resolved to
    nothing even though the field genuinely exists, and the column's own
    physical entry was reported as unsurfaced despite having a real field.
    Tracking membership only, independent of how the identifier is derived,
    closes both without needing the two call sites to agree on anything.

    A malformed `column_id` is caught here, per column, rather than aborting
    the whole model: the column is left out of the index -- any expression
    that references it resolves to nothing, which every caller already
    treats as an ordinary unresolved reference -- and an issue names it.
    """
    index: set[tuple[str, str]] = set()
    for column in columns:
        properties = _tml_mapping(column.get("properties"), "column `properties`")
        if properties.get("column_type") != "ATTRIBUTE":
            continue
        column_id = column.get("column_id")
        if not column_id:
            continue
        try:
            table_name, physical_name = identifiers.split_column_ref(f"[{column_id}]")
        except ValueError as exc:
            log.add(
                code="TS-COLUMN-ID-MALFORMED",
                severity=Severity.WARNING,
                message=(
                    f"column {column.get('name', '<unnamed>')!r} has a malformed "
                    f"column_id {column_id!r} ({exc}); it cannot be resolved by any "
                    f"expression that references it"
                ),
                object_ref=f"field:{column.get('name', '<unnamed>')}",
            )
            continue
        index.add((table_name, physical_name))
    return index


def _tml_list(value, what: str) -> list:
    """A TML collection read from a hand-edited document.

    Issue #469: the converter contracts never to surface a bare traceback. A
    value of the wrong Python type does -- iterating a string `columns:` yields
    characters, and the first `.get()` on one raises `AttributeError` naming
    neither the document nor the key. A wrongly-typed *container* leaves nothing
    to salvage: with no column list there is no field, no metric and no dataset,
    so it fails like the other structural problems in `tml.load_document`, as a
    `ConversionError` that says which key held what type.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConversionError(f"{what} must be a list, not {type(value).__name__}")
    for entry in value:
        if not isinstance(entry, dict):
            raise ConversionError(
                f"{what} entries must be mappings, not {type(entry).__name__}"
            )
    return value


def _tml_mapping(value, what: str) -> dict:
    """A TML sub-object, or a `ConversionError` naming the key and the type."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConversionError(f"{what} must be a mapping, not {type(value).__name__}")
    return value


def _raw_physical_columns(body: dict, kind: str) -> list[dict]:
    """The verbatim physical-column list for a Table or SQL View document --
    `columns[]` for a `table:`, `sql_view_columns[]` for a `sql_view:`.

    Per the mapping document's SQL View row, a SQL View's columns live under
    a different key entirely, not merely a differently-shaped entry under
    the same one -- reading `.get("columns")` unconditionally finds nothing
    on a SQL View document and every one of its columns silently vanishes
    (no datatype, no unsurfaced_columns entry, nothing). This is the single
    place that knows which key each kind uses; every reader of "this
    dataset's physical columns" goes through here or through
    `_normalized_physical_columns` below, never `body.get("columns")` directly.
    """
    key = "sql_view_columns" if kind == "sql_view" else "columns"
    return _tml_list(body.get(key), f"{kind} {key}")


def _normalize_physical_column(entry: dict, kind: str) -> dict:
    """One physical column entry, reshaped so datatype lookup
    (`_physical_datatype` in the field/metric converters) can read `name` /
    `db_column_name` / `db_column_properties` the same way regardless of
    which document kind it came from.

    A Table column already has exactly this shape. A SQL View column binds
    its physical reference via `sql_output_column` instead of
    `db_column_name` -- "each bound to a query output alias via
    sql_output_column", per the mapping document -- but is otherwise
    documented as playing the same role, so `name` and
    `db_column_properties` carry over unchanged.
    """
    if kind != "sql_view":
        return entry
    return {
        "name": entry.get("name"),
        "db_column_name": entry.get("sql_output_column"),
        "db_column_properties": entry.get("db_column_properties"),
    }


def _normalized_physical_columns(body: dict, kind: str) -> list[dict]:
    """`_raw_physical_columns`, each entry passed through
    `_normalize_physical_column` -- the shape `table_lookup` hands to
    `_physical_datatype`."""
    return [_normalize_physical_column(entry, kind) for entry in _raw_physical_columns(body, kind)]


def _physical_columns_with_valid_db_names(
    columns: list[dict], prefix: str, log: IssueLog
) -> list[dict]:
    """`columns` with any non-string `db_column_name` dropped to `None`.

    Every consumer of a physical column -- the ANSI_SQL resolver, the field
    stash, and `_physical_db_column_name` -- reads `db_column_name` from
    `physical_columns_by_prefix`. A wrongly-typed value (an int, a list, or a
    YAML-parsed date in a hand-edited document) left in place emits a nonsense
    warehouse reference like `ORDERS.42`, or raises a bare error in to-tml's
    json.dumps. Dropping it to `None` here, once, sends every consumer down its
    existing "no warehouse name" path, and the loss is reported rather than
    silently emitted.
    """
    sanitized = []
    for column in columns:
        db_column_name = column.get("db_column_name")
        if db_column_name is not None and not isinstance(db_column_name, str):
            log.add(
                code="TS-COLUMN-DB-NAME-INVALID",
                severity=Severity.WARNING,
                message=(
                    f"physical column {column.get('name')!r} on dataset {prefix!r} "
                    f"has a non-string db_column_name {db_column_name!r}; it is "
                    f"ignored and no warehouse column name is used for it"
                ),
                object_ref=f"dataset:{prefix}",
            )
            column = {**column, "db_column_name": None}
        sanitized.append(column)
    return sanitized


#: The TML `db_column_properties.data_type` spelling `datatypes.to_tml` would
#: emit by default for each Ossie datatype whose TML source has more than one
#: valid spelling (the datatype map's Boolean and Float rows). Stashing the
#: canonical spelling itself would be noise -- the reverse direction's own
#: default already produces it; only the non-canonical spelling (`BOOL`,
#: `FLOAT`) is worth recording.
_CANONICAL_TML_SPELLING = {"Boolean": "BOOLEAN", "Float": "DOUBLE"}


def _physical_column_stash(
    column_id: str,
    ossie_datatype: str | None,
    physical_columns_by_prefix: dict[str, list[dict]],
    dataset_stashes: dict[str, dict],
) -> dict:
    """Field/metric-level stash additions a physical column needs that
    nothing else in this module records:

    * `data_type` -- the exact warehouse spelling, only when it is not the
      canonical one `datatypes.to_tml` would emit by default for
      `ossie_datatype` (see `_CANONICAL_TML_SPELLING`). Documented in the
      datatype map's Boolean row: "the connection's spelling is recorded in
      the field stash's data_type key so the return trip re-emits the same
      one" -- the same reasoning applies to Float's DOUBLE/FLOAT pair.

    * `db_column_name` -- the exact warehouse column name, only when it
      differs from the column's own display name. The forward direction
      matches a physical column by display name only, so a round-tripped
      bracket reference (`[TABLE::Column]`) carries the display name, never
      the warehouse name, and the reverse direction has no other way to
      recover it -- today it defaults to assuming the two are equal and
      logs that assumption. This key is not in the pinned payload schema;
      it closes a gap the schema itself does not yet cover. Only ever
      stashed for a Table-backed column: a SQL View's own physical binding
      (`sql_output_column`) already has its own dataset-level stash key
      (`sql_output_columns`), so recording the same fact again here under a
      different name would be redundant.
    """
    try:
        table_name, physical_name = identifiers.split_column_ref(f"[{column_id}]")
    except ValueError:
        return {}
    physical = next(
        (p for p in physical_columns_by_prefix.get(table_name, []) if p.get("name") == physical_name),
        None,
    )
    if physical is None:
        return {}

    payload: dict = {}
    is_table = dataset_stashes.get(table_name, {}).get(DATASET_STASH_TML_OBJECT) != "sql_view"
    db_column_name = physical.get("db_column_name")
    if is_table and db_column_name is not None and db_column_name != physical_name:
        payload[FIELD_STASH_DB_COLUMN_NAME] = db_column_name
        # The witness: the column's own display name (the bracket's column
        # part) this warehouse name was recorded against, so the reverse
        # direction can tell whether the field still names the same
        # physical column before trusting a warehouse name that may
        # describe a different one now.
        payload[FIELD_STASH_DB_COLUMN_NAME_WITNESS] = physical_name

    raw_data_type = (physical.get("db_column_properties") or {}).get("data_type")
    canonical = _CANONICAL_TML_SPELLING.get(ossie_datatype) if ossie_datatype else None
    if raw_data_type is not None and canonical is not None and raw_data_type != canonical:
        payload[FIELD_STASH_DATA_TYPE] = raw_data_type
        # The witness: the Ossie datatype this spelling was derived from, so
        # the reverse direction can tell a genuine edit (the field now
        # declares a different datatype) from an unedited round trip before
        # trusting a warehouse-specific spelling for a type it may no longer
        # describe.
        payload[FIELD_STASH_DATA_TYPE_WITNESS] = ossie_datatype

    return payload


#: Every `properties` key `convert_field` reads on the ATTRIBUTE path.
#: Anything else in a column's `properties` dict is unconsumed and, per the
#: fail-closed rule `_unconsumed_properties` implements, is stashed rather
#: than silently dropped.
_FIELD_CONSUMED_PROPERTIES = frozenset({"column_type", "synonyms", "ai_context"})

#: Same, for `convert_metric`'s MEASURE path -- one key more than the field
#: set: `aggregation` is load-bearing only for a metric.
_METRIC_CONSUMED_PROPERTIES = _FIELD_CONSUMED_PROPERTIES | {"aggregation"}


#: Identity-shaped keys that must never reach the portable document at any
#: depth -- broader than `stash._FORBIDDEN_KEYS` (`guid`/`obj_id`/
#: `fqn`, which `stash.write_stash` scans every payload for regardless of
#: caller). `_unconsumed_properties` is the one place in this module that
#: copies a property's *value* wholesale rather than rebuilding it field by
#: field, so it is also the one place the two further identity keys this
#: converter also tracks -- `dataset_id`, and `geo_config.
#: custom_file_guid` naming a custom map -- are worth checking for
#: specifically, ahead of `write_stash`'s own narrower check: the scan is
#: `stash.find_forbidden_key`'s, shared rather than reimplemented here, only
#: the wider vocabulary to check it against is local to this one call site.
_DEEP_IDENTITY_KEYS = stash._FORBIDDEN_KEYS | {"dataset_id", "custom_file_guid"}


def _unconsumed_properties(
    properties: dict, consumed: frozenset[str], log: IssueLog, object_ref: str
) -> dict:
    """Every key in a column's `properties` dict that the converter did not
    read, minus anything carrying instance-local identity at any
    depth.

    Deliberately the complement of `consumed`, not an enumeration of the
    ThoughtSpot-only property names this module happens to know about today
    (`index_type`, `value_casing`, ...): an enumeration silently drops the
    next property ThoughtSpot adds, where the complement preserves it and is
    correct by construction. `consumed` is what `convert_field`/
    `convert_metric` actually read, reused here rather than duplicated, so
    the two lists cannot drift apart the way two independently maintained
    ones could.

    A property whose value contains a forbidden key anywhere inside it is
    dropped here -- with a WARNING logged naming it, so a per-column loss
    stays a survivable one rather than the hard `ConversionError`
    `stash.write_stash` would otherwise raise for it -- rather than
    aborting the whole column's conversion over one contaminated property.
    `write_stash` still re-checks (against its own narrower vocabulary)
    whatever reaches it, so this is a caller earning its place with a softer
    landing for a known case, not the only thing standing between identity
    content and the output.
    """
    remainder: dict = {}
    for key, value in properties.items():
        if key in consumed:
            continue
        # Wrapping `{key: value}` rather than scanning `value` alone catches
        # both shapes in one call: the property's own name being forbidden
        # (a scalar `properties: {"guid": "..."}`, unlikely but not ruled
        # out) and a forbidden key nested inside its value.
        if stash.find_forbidden_key({key: value}, _DEEP_IDENTITY_KEYS) is not None:
            log.add(
                code="TS-PROPERTY-IDENTITY-DROPPED",
                severity=Severity.WARNING,
                message=(
                    f"property {key!r} contains instance-local identity "
                    f"content; it is dropped rather than carried into the "
                    f"portable document"
                ),
                object_ref=object_ref,
            )
            continue
        remainder[key] = value
    return remainder


def _write_stash_safely(obj: dict, payload: dict, log: IssueLog, object_ref: str) -> dict:
    """`stash.write_stash(obj, payload)`, catching its identity guard and turning a
    would-be hard failure into a survivable, logged drop.

    The payload content this module stashes is TML data read out of a
    source file, not something the converter itself constructed -- an
    identity key surfacing somewhere inside it is expected input, not a
    programming error, and expected input must not abort the whole
    conversion the way every other loss in this module does not. The guard
    itself still lives at `stash.write_stash`, and still raises: that is
    what makes it impossible to bypass, present caller or future one. This
    is the one place that catches the raise and keeps going, generalising
    the same choice `_unconsumed_properties` already makes for column
    properties to every other stash site, rather than repeating a bespoke
    pre-filter at each one.

    A payload can have more than one contaminated top-level key, so this
    retries after removing one at a time rather than assuming a single
    pass suffices. If `stash.write_stash` ever raises for a reason other
    than a forbidden key found in `payload` itself (a malformed *existing*
    stash entry on `obj`, surfaced via its internal `read_stash` call, is
    the one other case it can raise for) there is no payload key to blame,
    and the exception is left to propagate rather than being swallowed.

    Every call to `stash.write_stash` in this module goes through this
    function -- including `convert_metric`'s own `tml_name`/`shape` payload,
    which is hardcoded scalars today and so never actually exercises the
    catch, but a future change that puts TML-derived content into it would
    otherwise silently reinstate the abort-the-whole-conversion behaviour
    this function exists to remove. A new call to `stash.write_stash`
    added anywhere in this module should be a call to this function instead,
    not a second bespoke exception.
    """
    cleaned = dict(payload)
    while True:
        try:
            return stash.write_stash(obj, cleaned)
        except ConversionError:
            offender = next(
                (
                    key for key, value in cleaned.items()
                    if stash.find_forbidden_key({key: value}) is not None
                ),
                None,
            )
            if offender is not None:
                code = "TS-STASH-IDENTITY-DROPPED"
                message = (
                    f"stash field {offender!r} contains instance-local identity "
                    f"content; it is dropped rather than carried into the "
                    f"portable document"
                )
            else:
                # The writer's second refusal: a value with no JSON form, such
                # as a YAML `.nan` or an unquoted date. Dropped and logged for
                # the same reason an identity key is -- it is content read out
                # of a source file, so it is expected input rather than a
                # programming error, and expected input must not abort the
                # conversion. Without this branch the guard would turn a
                # silently malformed document into a dead one.
                offender = stash.find_unserialisable_key(cleaned)
                if offender is None:
                    raise
                code = "TS-STASH-UNSERIALISABLE-DROPPED"
                message = (
                    f"stash field {offender!r} has no JSON form, so it cannot "
                    f"be carried into the portable document; it is dropped"
                )
            log.add(
                code=code,
                severity=Severity.WARNING,
                message=message,
                object_ref=object_ref,
            )
            del cleaned[offender]


def _field_owner_dataset(
    column: dict, formulas: dict[str, dict],
    resolve: Callable[[str, str], tuple[str, str] | None],
) -> str | None:
    """Which dataset a *successfully built* field belongs in.

    Only ever called after `convert_field` has already returned a non-`None`
    field for this exact column, which makes every path here provably safe:
    the physical branch re-parses the same `column_id` `convert_field` just
    parsed without raising, and the formula branch re-runs `attribute_dataset`
    on the same expression `convert_field` just attributed successfully --
    and `attribute_dataset`'s success path never logs (only its failure paths
    do), so repeating it here adds nothing to the issue log.
    """
    if "column_id" in column:
        table_name, _column_name = identifiers.split_column_ref(f"[{column['column_id']}]")
        return table_name
    formula_entry = formulas.get(column.get("formula_id"))
    if formula_entry is None or "expr" not in formula_entry:
        return None
    return attribute_dataset(formula_entry["expr"], resolve, IssueLog(), object_ref="")


def _build_dataset(prefix: str, entry: dict, table_doc, log: IssueLog) -> tuple[dict, dict]:
    """One `model_tables[]` entry, paired with its Table/SQL-View document,
    into `(base Ossie dataset dict, its custom_extensions[THOUGHTSPOT] payload)`.

    The base dict carries `name`/`source`/`description` only -- no `fields`
    key yet. The caller fills that in once every dataset (and therefore the
    resolver) exists, and calls `stash.write_stash` with the returned payload
    once fields are attached, so key order in the final dict reads naturally
    even though this function runs long before fields are known.

    `prefix` becomes the dataset's Ossie `name` verbatim: `entry["alias"]`
    when present, else `entry["name"]`, never run through
    `identifiers.normalise` -- the Dataset-level mapping requires it to match
    the model_tables[] reference name exactly, case-sensitive, since that is
    also the prefix every `column_id`/join reference in this dataset uses.
    """
    body = table_doc.body
    table_ref = entry.get("name")
    alias = entry.get("alias")
    kind = table_doc.kind

    ds_stash: dict = {DATASET_STASH_TML_OBJECT: kind}
    if alias:
        ds_stash[DATASET_STASH_ALIAS] = alias
        ds_stash[DATASET_STASH_TABLE_NAME] = table_ref

    connection_name = (body.get("connection") or {}).get("name")
    if connection_name:
        ds_stash[DATASET_STASH_CONNECTION_NAME] = connection_name

    if kind == "sql_view":
        # Not separately stashed: `source` (below, the dataset's own live
        # field) already carries this same query text, so a stash entry
        # here would be a pure duplicate nothing ever reads back.
        raw_query = body.get("sql_query")
        if raw_query is not None and not isinstance(raw_query, str):
            # `.strip()` below raises a bare AttributeError on anything that
            # is not a string, and TML is YAML: an unquoted `sql_query: 12345`
            # arrives as an int. Before this, main wrote `source: 12345` and
            # exited 0 -- a document this converter's own to-tml leg now
            # refuses, which is the same two-legs-disagreeing defect the
            # no-query case below was opened for. Raised by @christianeu-db
            # reviewing apache/ossie-converters#102.
            #
            # Reported, and the source left empty rather than carrying the
            # value through: it is not a query, and writing it would only move
            # the failure to the return leg. Same severity and same shape as
            # the no-query case, because it is the same defect -- a SQL View
            # with nothing usable to be the source.
            source = ""
            log.add(
                code="TS-SQL-VIEW-QUERY-MALFORMED",
                severity=Severity.ERROR,
                message=(
                    f"SQL View {table_ref!r} has a sql_query that is "
                    f"{type(raw_query).__name__}, not text; a SQL View is "
                    f"defined by its query, so the dataset has no source to "
                    f"write and the emitted document will not convert back"
                ),
                object_ref=f"dataset:{prefix}",
                remedy=(
                    "Quote the query in the TML if it was written unquoted "
                    "(`sql_query: \"12345\"`), or re-export the SQL View "
                    "from ThoughtSpot."
                ),
            )
        else:
            source = raw_query or ""
            if not source.strip():
                # A SQL View IS its query, so without one there is no source to
                # write and the dataset's `source` would go out empty -- which
                # `minLength: 1` disallows, and which this converter's own
                # to-tml leg now refuses. Emitting it silently meant to-ossie
                # produced a document to-tml would not read back; raised by
                # @jbonofre reviewing apache/ossie-converters#102.
                #
                # ERROR, not a raised ConversionError: the module reports a
                # semantic defect in one object as an issue and keeps
                # converting the rest (TS-DATASET-RLS-RULES is the precedent),
                # and ERROR already makes the CLI exit non-zero. One malformed
                # view should not abort a whole model's conversion.
                log.add(
                    code="TS-SQL-VIEW-NO-QUERY",
                    severity=Severity.ERROR,
                    message=(
                        f"SQL View {table_ref!r} has no sql_query; a SQL View is "
                        f"defined by its query, so the dataset has no source to "
                        f"write and the emitted document will not convert back"
                    ),
                    object_ref=f"dataset:{prefix}",
                    remedy=(
                        "Re-export the SQL View from ThoughtSpot, or add its "
                        "sql_query to the TML before converting."
                    ),
                )
    else:
        db = body.get("db") or ""
        schema = body.get("schema") or ""
        db_table = body.get("db_table") or table_ref or ""
        if any("." in part for part in (db, schema, db_table)):
            # A dotted source string would be ambiguous -- keep the parts too.
            ds_stash[DATASET_STASH_SOURCE_PARTS] = {
                DATASET_STASH_SOURCE_PARTS_DB: db,
                DATASET_STASH_SOURCE_PARTS_SCHEMA: schema,
                DATASET_STASH_SOURCE_PARTS_DB_TABLE: db_table,
            }
        source = ".".join((db, schema, db_table))

    # The witness for DATASET_STASH_TML_OBJECT: the same `source` about to
    # be written onto the dataset itself. Ossie -> TML compares its own
    # current `source` against this snapshot before trusting the stashed
    # kind -- a `source` rewritten from a query to a table reference (or
    # back) since this was written makes the stashed kind stale.
    ds_stash[DATASET_STASH_TML_OBJECT_WITNESS] = source

    dataset: dict = {"name": prefix, "source": source}
    description = body.get("description")
    if description:
        dataset["description"] = description

    if body.get("rls_rules"):
        # Row-level security policy is instance-local (it names groups
        # that only exist on the source instance) and is never carried into
        # the portable document. Per ThoughtSpot domain review this is now
        # the primary RLS mechanism customers are migrating onto, so this is
        # an ERROR-severity issue naming the table, not a quiet declared loss.
        log.add(
            code="TS-DATASET-RLS-RULES",
            severity=Severity.ERROR,
            message=(
                f"table {table_ref!r} has row-level security rules (rls_rules); "
                f"these reference instance-local groups and are not carried into "
                f"the portable document -- data that was previously restricted is "
                f"unrestricted until row-level security is reapplied on the "
                f"target instance"
            ),
            object_ref=f"dataset:{prefix}",
            remedy=(
                "Reapply the table's row-level security rules manually on the "
                "target instance after import."
            ),
        )

    return dataset, ds_stash


#: One equality pair, and nothing but: two bracketed references either side of
#: a bare `=`. Anything else -- `>=`/`>`/`<`/`<=`, a literal on either side, or
#: a genuine `=` between something that isn't two whole `[TABLE::Column]`
#: references -- does not match, and is therefore a residual predicate.
_EQUALITY_PAIR_RE = re.compile(r"^\s*(\[[^\]]+\])\s*=\s*(\[[^\]]+\])\s*$")
_AND_RE = re.compile(r"\band\b", re.IGNORECASE)


def _split_top_level_and(text: str) -> list[str]:
    """Split a join condition on its top-level ` and ` operators.

    Reuses `formula._scan` -- the same quote/bracket-depth tracker every
    other reference-aware split in this package is built on -- so a literal
    "and" inside a quoted literal, or inside a `[TABLE::Column]` body (a
    table or column display name can genuinely contain the word, e.g.
    `[Research and Development::Col]`), is never mistaken for the boolean
    operator. An empty or whitespace-only `text` yields no parts.
    """
    if not text or not text.strip():
        return []
    context = {i: (depth, in_quote) for i, _ch, depth, in_quote in formula._scan(text)}
    parts: list[str] = []
    start = 0
    for match in _AND_RE.finditer(text):
        depth, in_quote = context.get(match.start(), (0, False))
        if depth == 0 and not in_quote:
            parts.append(text[start : match.start()].strip())
            start = match.end()
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def _strip_wrapping_parens(text: str) -> str:
    """`( x )` -> `x`, repeatedly, but only when the parens truly wrap the whole.

    `(a) and (b)` is left alone: its first `(` closes before the end, so the
    outer pair is not a wrapper. Depth comes from `formula._scan`, the same
    tracker the rest of this module splits on, so a paren inside a quoted
    literal or a `[TABLE::Column]` body never counts.
    """
    stripped = text.strip()
    while stripped.startswith("(") and stripped.endswith(")"):
        # `_scan` reports depth 0 AT the opening paren and again AT its match,
        # so the wrapper test is whether depth returns to 0 strictly between
        # them -- index 0 and the final index are both 0 for a true wrapper.
        depth_reaches_zero_early = any(
            depth == 0 and 0 < index < len(stripped) - 1
            for index, _ch, depth, _in_quote in formula._scan(stripped)
        )
        if depth_reaches_zero_early:
            return stripped
        inner = stripped[1:-1].strip()
        if not inner:
            return stripped
        stripped = inner
    return stripped


def _parse_join_condition(
    on_expression: str,
    from_physical: str,
    to_physical: str,
    from_prefix: str | None = None,
    to_prefix: str | None = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Split a join condition into equality pairs and residual predicates.

    Per the mapping document's *Non-equality joins* section: the condition is
    split on its top-level `and`s; a part that is exactly `[FROM::a] = [TO::x]`
    (in either orientation -- the equality is symmetric in TML, so the pair is
    reoriented to `(from_col, to_col)` regardless of which side of `=` each
    reference was written on) becomes one pair. Everything else -- `>=`, `>`,
    `<`, `<=`, a comparison against a literal, or an equality naming some
    table other than `from_prefix`/`to_prefix` -- is a residual predicate,
    kept verbatim.

    Raises `ValueError` (via `identifiers.split_column_ref`) on an ambiguous
    column reference. The caller (`_relationship_from_join`) catches this per
    relationship rather than letting it abort the whole conversion.
    """
    equality_pairs: list[tuple[str, str]] = []
    residuals: list[str] = []
    # Redundant wrapping parentheses are stripped before the split and again per
    # part. `formula._scan` tracks paren depth -- correct for a general
    # expression, and exactly wrong here: a condition written
    # `( [A::x] = [B::y] and [A::p] = [B::q] )`, an ordinary TML spelling, puts
    # every `and` at depth 1, so nothing split, no equality pair matched, and the
    # whole relationship was demoted to an unrepresentable-join stash entry --
    # leaving the Ossie datasets disconnected and `derive_keys` with no candidate.
    for part in _split_top_level_and(_strip_wrapping_parens(on_expression)):
        part = _strip_wrapping_parens(part)
        match = _EQUALITY_PAIR_RE.match(part)
        if match is None:
            residuals.append(part)
            continue
        left_table, left_column = identifiers.split_column_ref(match.group(1))
        right_table, right_column = identifiers.split_column_ref(match.group(2))
        # EITHER namespace names an endpoint here: strict in what we send,
        # liberal in what we accept.
        #
        # The write leg emits PHYSICAL names, because a Table's joins_with[]
        # lives on the table, which has no knowledge of the aliases a model
        # gives it -- structural, not a probe result. This is the read leg,
        # and it must not mirror that strictness. An inline `joins[]` entry
        # lives on the MODEL, where every other reference -- `with`, every
        # `column_id` prefix -- is in the alias namespace, and real documents
        # write its `on` that way too.
        #
        # Matching one namespace alone does not fix the class, it moves it.
        # Before this function took physical names it matched the model ones,
        # so an alias-spelled condition parsed and a physical-spelled one was
        # demoted to an unrepresentable stash entry; matching only physical
        # names simply swapped which half broke. Neither failure is visible
        # to a round trip -- the verbatim condition is stashed and replayed,
        # so the TML returns byte-identical -- and both cost the Ossie
        # document its relationship, which is what every other converter
        # reads.
        #
        # The two spellings cannot collide: a prefix is either an endpoint's
        # physical name or its model name, and `with` already had to name a
        # model_tables entry for this join to be parsed at all. Where nothing
        # is aliased they coincide and this is the comparison it always was.
        from_names = {from_physical, from_prefix or from_physical}
        to_names = {to_physical, to_prefix or to_physical}
        if left_table in from_names and right_table in to_names:
            equality_pairs.append((left_column, right_column))
        elif left_table in to_names and right_table in from_names:
            equality_pairs.append((right_column, left_column))
        else:
            # An equality pair, but not one naming both sides of *this* join --
            # cannot be expressed as one of its from_columns/to_columns.
            residuals.append(part)
    return equality_pairs, residuals


def _unrepresentable_entry(
    from_prefix: str,
    to_prefix: str,
    on_expression: str,
    join_type: str | None,
    cardinality: str | None,
    join_shape: str,
    referencing_join: str | None,
) -> dict:
    """One `unrepresentable_joins[]` entry -- everything schema-required, plus
    whatever else about the join is known, verbatim."""
    entry: dict = {
        "from": from_prefix,
        "to": to_prefix,
        RELATIONSHIP_STASH_ON_EXPRESSION: on_expression,
        RELATIONSHIP_STASH_JOIN_SHAPE: join_shape,
    }
    if join_type:
        entry[RELATIONSHIP_STASH_TYPE] = join_type
    if cardinality:
        entry[RELATIONSHIP_STASH_CARDINALITY] = cardinality
    if referencing_join:
        entry[RELATIONSHIP_STASH_REFERENCING_JOIN] = referencing_join
    return entry


def _resolved_join_column(
    table: str,
    column: str,
    table_lookup: Callable[[str], dict | None],
    log: IssueLog,
    object_ref: str,
) -> str:
    """The warehouse `db_column_name` a join-condition column reference
    names, or the raw TML text (logged) when it cannot be resolved.

    A join condition's `[TABLE::Column]` operands carry the same kind of
    reference `convert_field`/`convert_metric` resolve via
    `_physical_db_column_name`. Reusing it here is what keeps
    `from_columns`/`to_columns` (and, downstream, `derive_keys`'s
    `primary_key`/`unique_keys`) naming an actual warehouse column instead
    of the ThoughtSpot display name embedded in the condition text.
    """
    resolved = _physical_db_column_name(table, column, table_lookup)
    if resolved is not None:
        return resolved
    log.add(
        code="TS-JOIN-COLUMN-UNRESOLVED",
        severity=Severity.WARNING,
        message=(
            f"join condition references {table}::{column!r}, which matches no "
            f"physical column on {table!r}; the ThoughtSpot display name is used "
            f"verbatim in the emitted relationship instead of a resolved warehouse "
            f"column name"
        ),
        object_ref=object_ref,
    )
    return column


def _relationship_from_join(
    *,
    name: str,
    from_prefix: str,
    to_prefix: str,
    from_physical: str,
    to_physical: str,
    on_expression: str | None,
    join_type: str | None,
    cardinality: str | None,
    join_shape: str,
    referencing_join: str | None,
    table_lookup: Callable[[str], dict | None],
    log: IssueLog,
) -> tuple[dict | None, dict | None, bool]:
    """One join -> `(relationship, unrepresentable_entry, has_residual_predicates)`.

    Exactly one of `relationship`/`unrepresentable_entry` is non-`None` (or
    both `None` when there is no condition to report, or the condition is not a
    representable string and the join is dropped). Implements the
    *Non-equality joins* table: at least one equality pair emits a
    `Relationship`, with any residual predicates riding along in its own
    `custom_extensions` rather than withholding the relationship; zero
    equality pairs -- including when the condition could not be parsed at all
    -- emits nothing, because Ossie's schema requires `from_columns`/
    `to_columns` non-empty, and the condition goes to the model-scope
    `unrepresentable_joins` stash instead.

    A `ONE_TO_MANY` join additionally has its endpoints swapped once a
    `Relationship` is built -- see the comment at the swap site for why. An
    `unrepresentable_entry` is never swapped: it carries no live Ossie
    Relationship object of its own for the spec's from/to convention to
    apply to, so `from`/`to` there stay exactly TML's own, unswapped.
    """
    object_ref = f"relationship:{name}"
    if on_expression and not isinstance(on_expression, str):
        # A truthy non-string `on` (a list or int in a hand-edited document)
        # would raise a bare AttributeError on the .strip() below. It is not a
        # representable condition, so the join is dropped -- not preserved in
        # `unrepresentable_joins`, whose stash stores `on` verbatim and would
        # then carry the non-string value on into to-tml. A distinct code, not
        # TS-JOIN-MALFORMED, because that one preserves the join. A falsy
        # non-string (`[]`, `{}`, `0`, `False`) keeps its prior "no condition"
        # meaning and falls through to the check below.
        log.add(
            code="TS-JOIN-CONDITION-INVALID",
            severity=Severity.WARNING,
            message=(
                f"join {name!r} from {from_prefix!r} to {to_prefix!r} has a "
                f"non-string condition {on_expression!r}; it cannot be represented "
                f"as a relationship and is dropped"
            ),
            object_ref=object_ref,
        )
        return None, None, False
    if not on_expression or not on_expression.strip():
        log.add(
            code="TS-JOIN-NO-CONDITION",
            severity=Severity.WARNING,
            message=(
                f"join {name!r} from {from_prefix!r} to {to_prefix!r} has no "
                f"condition; it cannot be represented as a relationship"
            ),
            object_ref=object_ref,
        )
        return None, None, False

    try:
        equality_pairs, residuals = _parse_join_condition(
            on_expression, from_physical, to_physical, from_prefix, to_prefix
        )
    except ValueError as exc:
        log.add(
            code="TS-JOIN-MALFORMED",
            severity=Severity.WARNING,
            message=(
                f"join {name!r} condition {on_expression!r} could not be parsed "
                f"({exc}); it is preserved verbatim as an unrepresentable join "
                f"rather than as a relationship"
            ),
            object_ref=object_ref,
        )
        entry = _unrepresentable_entry(
            from_prefix, to_prefix, on_expression, join_type, cardinality,
            join_shape, referencing_join,
        )
        return None, entry, False

    if not equality_pairs:
        log.add(
            code="TS-JOIN-UNREPRESENTABLE",
            severity=Severity.WARNING,
            message=(
                f"join {name!r} from {from_prefix!r} to {to_prefix!r} has no "
                f"equality pair in its condition ({on_expression!r}); Ossie requires "
                f"from_columns/to_columns to be non-empty, so no relationship is "
                f"emitted for it"
            ),
            object_ref=object_ref,
        )
        entry = _unrepresentable_entry(
            from_prefix, to_prefix, on_expression, join_type, cardinality,
            join_shape, referencing_join,
        )
        return None, entry, False

    resolved_from_columns = [
        _resolved_join_column(from_prefix, pair[0], table_lookup, log, object_ref)
        for pair in equality_pairs
    ]
    resolved_to_columns = [
        _resolved_join_column(to_prefix, pair[1], table_lookup, log, object_ref)
        for pair in equality_pairs
    ]
    # Whether resolution changed anything: if so, the original on_expression
    # must be stashed too (alongside the residual-predicate case below) so
    # the reverse direction can still recover byte-identical TML.
    columns_were_resolved = (
        resolved_from_columns != [pair[0] for pair in equality_pairs]
        or resolved_to_columns != [pair[1] for pair in equality_pairs]
    )

    relationship: dict = {
        "name": name,
        "from": from_prefix,
        "to": to_prefix,
        "from_columns": resolved_from_columns,
        "to_columns": resolved_to_columns,
    }

    # Keep the established many-to-one normalization for ONE_TO_MANY input.
    # TML's own `from`/`to` -- the model_tables[]
    # entry a join is declared under, and its `with`/`destination` target --
    # do not themselves encode which side is which; `cardinality` does, and
    # ONE_TO_MANY is the one value where TML's `from` names the one side and
    # `to` names the many side: the reverse of this canonical orientation. So a
    # ONE_TO_MANY join's endpoints are swapped here to compensate; MANY_TO_ONE
    # and ONE_TO_ONE are already oriented correctly and are left alone.
    endpoints_swapped = cardinality == "ONE_TO_MANY"
    if endpoints_swapped:
        relationship["from"], relationship["to"] = relationship["to"], relationship["from"]
        relationship["from_columns"], relationship["to_columns"] = (
            relationship["to_columns"], relationship["from_columns"]
        )
        if join_shape == "inline":
            # An inline join's name is synthesized (TML's inline syntax has
            # no name field), so it is re-derived from the swapped from/to --
            # reading the same self-describing "{many}_to_{one}" way every
            # other relationship's derived name already does. A `referencing`
            # (or hybrid) shape's name is the Table joins_with[] entry's own
            # identifier, unrelated to from/to naming, and is left as-is.
            relationship["name"] = f"{relationship['from']}_to_{relationship['to']}"
        name = relationship["name"]
        object_ref = f"relationship:{name}"

    if cardinality == "ONE_TO_ONE":
        relationship["cardinality"] = "OneToOne"

    rel_stash: dict = {RELATIONSHIP_STASH_JOIN_SHAPE: join_shape}
    if join_type:
        rel_stash[RELATIONSHIP_STASH_TYPE] = join_type
    if cardinality:
        rel_stash[RELATIONSHIP_STASH_CARDINALITY] = cardinality
    if "cardinality" in relationship:
        # The witness: the portable value written beside the stashed one, so
        # the reverse direction can tell a deleted `cardinality` from one that
        # was never written (see RELATIONSHIP_STASH_CARDINALITY_WITNESS).
        rel_stash[RELATIONSHIP_STASH_CARDINALITY_WITNESS] = relationship["cardinality"]
    if referencing_join:
        rel_stash[RELATIONSHIP_STASH_REFERENCING_JOIN] = referencing_join
    if endpoints_swapped:
        rel_stash[RELATIONSHIP_STASH_ENDPOINTS_SWAPPED] = True
        # The witness: from/to/from_columns/to_columns exactly as emitted
        # above (i.e. already swapped), so the reverse direction can tell
        # whether the relationship has been retargeted since this stash was
        # written before undoing the swap to recover TML's original from/to.
        rel_stash[RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS] = [
            relationship["from"], relationship["to"],
            relationship["from_columns"], relationship["to_columns"],
        ]
    has_residuals = bool(residuals)
    if has_residuals or columns_were_resolved:
        # The residual predicates themselves are not stashed separately: they
        # are already fully contained in the verbatim on_expression stashed
        # below, and nothing reads them back on the way to TML.
        rel_stash[RELATIONSHIP_STASH_ON_EXPRESSION] = on_expression
        # The witness: from_columns/to_columns exactly as emitted above, so
        # the reverse direction can tell whether the relationship has been
        # retargeted since this stash was written before trusting the
        # verbatim on_expression (and the residual narrowing riding with it).
        rel_stash[RELATIONSHIP_STASH_ON_EXPRESSION_WITNESS] = [
            relationship["from_columns"], relationship["to_columns"],
        ]
    if has_residuals:
        log.add(
            code="TS-JOIN-RESIDUAL-PREDICATES",
            severity=Severity.WARNING,
            message=(
                f"relationship {name!r} carries residual predicate(s) beyond its "
                f"equality pairs; a consumer that reads only from_columns/"
                f"to_columns will join more rows than ThoughtSpot does"
            ),
            object_ref=object_ref,
        )
    relationship = _write_stash_safely(relationship, rel_stash, log, object_ref)
    return relationship, None, has_residuals


def _convert_join(
    from_prefix: str, join: dict, from_table_body: dict, known_datasets: frozenset[str],
    table_lookup: Callable[[str], dict | None], log: IssueLog,
    physical_by_prefix: Mapping[str, str] | None = None,
) -> tuple[dict | None, dict | None, keys.Relationship | None]:
    """One `model_tables[].joins[]` entry -> `(relationship,
    unrepresentable_entry, key_candidate)`.

    Handles both TML join shapes: `inline` (fully defined here -- `with`/
    `on`/`type`/`cardinality`) and `referencing` (`referencing_join` names an
    entry in the *Table*'s own `joins_with[]`, which supplies `destination`/
    `on`/`type`/`cardinality`; a `type`/`cardinality` also present on this
    entry overrides the Table's and marks the shape
    `referencing_with_inline_attrs`, the real hybrid the 2026-07-30 census
    found on 12 of 493 joins).

    `known_datasets` is checked against the resolved target the same way the
    caller already checks the source before calling this at all: a target
    naming a dataset this model never built -- a table document missing, a
    duplicate alias, or simply a typo -- is dropped with a WARNING rather
    than emitted. Upstream's own validator hard-fails a document with a
    relationship pointing at an unknown dataset (`exit 1`, not a warning),
    so emitting one anyway would make the *whole* document unusable by any
    downstream tool that runs it; dropping the one broken relationship keeps
    everything else in the model valid and usable, which is the more useful
    failure of the two.

    The cardinality-orientation rule itself is applied inside
    `_relationship_from_join`, not here: a `ONE_TO_MANY` join's endpoints are
    swapped there so the *emitted* relationship's `from`/`to` always lands on
    the many-side/one-side arrangement of Ossie's default `ManyToOne`,
    regardless of which side TML happened to declare the join from. Because
    that swap already happened by the time `relationship` comes back here,
    the key candidate handed to `keys.derive_keys` is read directly off the
    (possibly-swapped) `relationship["to"]`/`relationship["to_columns"]` --
    for a swapped `ONE_TO_MANY` join this is TML's original FROM side (now
    the relationship's `to`), which is exactly the side a key belongs to;
    for every other cardinality it is unchanged from before, since nothing
    swapped. Only the cardinality label itself still needs translating:
    `keys._qualifies` recognises `MANY_TO_ONE`/`ONE_TO_ONE`, never the TML
    spelling `ONE_TO_MANY` a swapped relationship is still stashed under, so
    `ONE_TO_MANY` is relabelled `MANY_TO_ONE` for the candidate. `MANY_TO_MANY`
    needs no such handling -- it is excluded by `keys._qualifies` on either
    side, which is already correct.
    """
    referencing_join = join.get("referencing_join")
    if referencing_join:
        candidates = from_table_body.get("joins_with") or []
        matched = next((jw for jw in candidates if jw.get("name") == referencing_join), None)
        if matched is None:
            log.add(
                code="TS-JOIN-REFERENCING-MISSING",
                severity=Severity.WARNING,
                message=(
                    f"model_tables[] entry {from_prefix!r} references joins_with "
                    f"{referencing_join!r}, which is not defined on its table; the "
                    f"join is skipped"
                ),
                object_ref=f"relationship:{referencing_join}",
            )
            return None, None, None
        destination = matched.get("destination")
        if destination is not None and not isinstance(destination, dict):
            # A `destination` of the wrong type would raise AttributeError on the
            # `.get("name")` below (issue #469). One unlocatable target dataset
            # costs one relationship, so this skips like a missing
            # `referencing_join` does rather than failing the whole model.
            log.add(
                code="TS-JOIN-DESTINATION-INVALID",
                severity=Severity.WARNING,
                message=(
                    f"joins_with entry {referencing_join!r} has destination "
                    f"{destination!r}, which is not a mapping; the join is skipped"
                ),
                object_ref=f"relationship:{referencing_join}",
            )
            return None, None, None
        # `with` names the model_tables[] entry, so it is the MODEL namespace
        # and the only thing that can name a dataset. `destination.name` is
        # the table's own name -- the PHYSICAL namespace -- which is what the
        # condition is written in and is no dataset at all once the target is
        # aliased. Reading the target from `destination` dropped every
        # relationship in an aliased model. It is kept as the physical name,
        # with `with` falling back to it for TML that omits `with`.
        to_prefix = join.get("with") or (destination or {}).get("name")
        to_physical = (destination or {}).get("name") or to_prefix
        on_expression = matched.get("on")
        join_type = join.get("type", matched.get("type"))
        cardinality = join.get("cardinality", matched.get("cardinality"))
        join_shape = (
            "referencing_with_inline_attrs"
            if ("type" in join or "cardinality" in join)
            else "referencing"
        )
        name = referencing_join
    else:
        to_prefix = join.get("with")
        to_physical = (physical_by_prefix or {}).get(to_prefix, to_prefix)
        on_expression = join.get("on")
        join_type = join.get("type")
        cardinality = join.get("cardinality")
        join_shape = "inline"
        name = f"{from_prefix}_to_{to_prefix}" if to_prefix else f"{from_prefix}_to_<unknown>"

    if not to_prefix:
        log.add(
            code="TS-JOIN-NO-TARGET",
            severity=Severity.WARNING,
            message=f"join {name!r} from {from_prefix!r} names no target dataset; it is skipped",
            object_ref=f"relationship:{name}",
        )
        return None, None, None

    from_physical = from_table_body.get("name") or from_prefix

    if from_physical == to_physical:
        # ONE table on both ends -- two aliases of it, or one entry joined to
        # itself. Either way a condition written in
        # physical names says the same word on both sides and cannot say
        # which end is which. ThoughtSpot never produces this -- every
        # self-join is rejected (13125, and 14565 for a table against
        # itself) -- so it reaches us only from hand-written TML. Guessing an
        # orientation there would silently reverse a join, which is worse
        # than declining to convert it.
        log.add(
            code="TS-JOIN-AMBIGUOUS-PREFIX",
            severity=Severity.WARNING,
            message=(
                f"join {name!r} runs "
                + (f"from {from_prefix!r} to itself over table {from_physical!r}"
                   if from_prefix == to_prefix
                   else f"between {from_prefix!r} and {to_prefix!r}, which are "
                        f"both aliases of table {from_physical!r}")
                + f"; its condition names that table on both sides, so which end "
                  f"each column belongs to cannot be determined and the "
                  f"relationship is dropped"
            ),
            object_ref=f"relationship:{name}",
            remedy=(
                "ThoughtSpot does not support a self-join; a hierarchy needs one "
                "alias per level, each joined to a distinct table."
            ),
        )
        return None, None, None

    if to_prefix not in known_datasets:
        log.add(
            code="TS-JOIN-UNKNOWN-TARGET",
            severity=Severity.WARNING,
            message=(
                f"join {name!r} from {from_prefix!r} targets {to_prefix!r}, which "
                f"is not one of this model's datasets; the relationship is "
                f"dropped rather than emitted pointing at a dataset that does not "
                f"exist"
            ),
            object_ref=f"relationship:{name}",
        )
        return None, None, None

    relationship, unrepresentable, has_residuals = _relationship_from_join(
        name=name,
        from_prefix=from_prefix,
        to_prefix=to_prefix,
        from_physical=from_physical,
        to_physical=to_physical,
        on_expression=on_expression,
        join_type=join_type,
        cardinality=cardinality,
        join_shape=join_shape,
        referencing_join=referencing_join,
        table_lookup=table_lookup,
        log=log,
    )

    candidate = None
    if relationship is not None:
        candidate_cardinality = "MANY_TO_ONE" if cardinality == "ONE_TO_MANY" else (cardinality or "")
        candidate = keys.Relationship(
            name=relationship["name"],
            to_dataset=relationship["to"],
            to_columns=relationship["to_columns"],
            cardinality=candidate_cardinality,
            has_residual_predicates=has_residuals,
        )
    return relationship, unrepresentable, candidate


@dataclass(frozen=True)
class OssieConversion:
    """The result of one TML -> Ossie conversion.

    `model` is the full Ossie document -- `{"version": ..., "name": ...,
    "datasets": [...], ...}`, one semantic model per document with no wrapper
    -- ready to dump as YAML. `issues` is every declared loss and degradation
    raised while building it: nothing in `model` is missing something TML held
    without a matching entry here.
    """

    model: dict
    issues: IssueLog


def convert(document_set: DocumentSet) -> OssieConversion:
    """Convert one ThoughtSpot TML document set into one Ossie semantic model.

    Order matters and mirrors the module docstring above: datasets first (so
    their names -- the model_tables[] alias-or-name, verbatim -- exist),
    then the cross-model resolver (needs every dataset's name, and which
    physical columns the model surfaces as ATTRIBUTE fields -- membership only,
    no identifier value), then fields and metrics (need `resolve`),
    then relationships (need nothing new, but key derivation needs every
    relationship gathered first), then keys.

    A malformed reference anywhere -- an ambiguous `column_id`, an ambiguous
    reference inside a join condition -- is caught per object: that object is
    skipped, an issue names it and why, and every other object still
    converts. A field that could not be attributed to a dataset is either
    entirely omitted (a physical column, or a formula-produced field with no
    attribution -- there is nothing else to build) or, when it is a
    formula-backed ATTRIBUTE column whose formula genuinely exists, preserved
    verbatim in the model-scope `unattributed_formulas` stash rather than
    dropped outright.
    """
    log = IssueLog()
    model_body = document_set.model.body

    # Fail on a wrongly-typed container before anything reads through it: these
    # three keys are what every dataset, field, metric and the model stash are
    # built from, so a string or int here would otherwise reach a `.get()` or a
    # `for` loop and raise AttributeError/TypeError from inside the conversion
    # (issue #469).
    _tml_mapping(model_body.get("properties"), "model `properties`")
    _tml_list(model_body.get("model_tables"), "model `model_tables`")
    model_columns = _tml_list(model_body.get("columns"), "model `columns`")
    for column in model_columns:
        _tml_mapping(column.get("properties"), "model column `properties`")

    model_name_raw = model_body.get("name")
    if "name" in model_body and not isinstance(model_name_raw, str):
        # Same malformed-type hazard as a column `name` (see
        # `_column_display_name`): the model has no field to skip, so it
        # falls back the same way an empty name already does, just with a
        # WARNING naming what was dropped. Checked before the `or ""`
        # coercion below so a falsy-but-present value (`0`, `False`, `None`)
        # is reported the same as a truthy one (`42`, `True`): both are an
        # explicit non-string value, not a missing key.
        log.add(
            code="TS-MODEL-NAME-INVALID",
            severity=Severity.WARNING,
            message=(
                f"model name {model_name_raw!r} is not a string; the "
                f"semantic model is named 'model' instead"
            ),
            object_ref=f"model:{model_name_raw!r}",
        )
        model_display_name = ""
    else:
        model_display_name = model_name_raw or ""
    if not model_display_name:
        semantic_model_name = "model"
    else:
        try:
            semantic_model_name = identifiers.normalise(model_display_name)
        except ValueError:
            # A model name with no ASCII alphanumerics at all (a CJK-only
            # name, one that is punctuation-only) has nothing for `normalise`
            # to fold onto. Falling back to a fixed placeholder identifier,
            # reported, keeps the document convertible instead of aborting
            # the whole model over one unfoldable name -- the exact text is
            # still recovered via the STASH_TML_NAME stash just below, since
            # the placeholder never equals the original display name.
            semantic_model_name = "model"
            log.add(
                code="TS-MODEL-NAME-UNNORMALISABLE",
                severity=Severity.WARNING,
                message=(
                    f"model name {model_display_name!r} has no ASCII "
                    f"alphanumerics for normalise() to fold onto; the "
                    f"semantic model is named 'model' instead"
                ),
                object_ref=f"model:{model_display_name}",
            )
    semantic_model: dict = {"name": semantic_model_name, "datasets": []}
    model_stash: dict = {}
    # ThoughtSpot's portable object handle, so a re-import updates the model
    # it came from rather than creating a duplicate beside it.
    if document_set.model.obj_id:
        model_stash[MODEL_STASH_OBJ_ID] = document_set.model.obj_id
    if semantic_model_name != model_display_name:
        model_stash[STASH_TML_NAME] = model_display_name

    description = model_body.get("description")
    if description:
        semantic_model["description"] = description

    # -- Phase 1: datasets --------------------------------------------------
    dataset_order: list[str] = []
    dataset_bodies: dict[str, dict] = {}
    dataset_stashes: dict[str, dict] = {}
    table_docs: dict[str, dict] = {}
    physical_columns_by_prefix: dict[str, list[dict]] = {}
    fields_by_dataset: dict[str, list] = {}
    seen_prefixes: set[str] = set()

    model_tables = model_body.get("model_tables") or []
    for entry in model_tables:
        table_ref = entry.get("name")
        prefix = entry.get("alias") or table_ref
        if not prefix:
            log.add(
                code="TS-DATASET-NO-NAME",
                severity=Severity.WARNING,
                message="a model_tables[] entry has no name and no alias; it cannot become a dataset",
                object_ref="dataset:<unnamed>",
            )
            continue
        object_ref = f"dataset:{prefix}"
        if prefix in seen_prefixes:
            log.add(
                code="TS-DATASET-DUPLICATE-PREFIX",
                severity=Severity.WARNING,
                message=(
                    f"more than one model_tables[] entry resolves to the reference "
                    f"name {prefix!r}; only the first is converted"
                ),
                object_ref=object_ref,
            )
            continue
        table_doc = document_set.table_by_name(table_ref) if table_ref else None
        if table_doc is None:
            log.add(
                code="TS-DATASET-TABLE-MISSING",
                severity=Severity.WARNING,
                message=(
                    f"model_tables[] entry {prefix!r} references table {table_ref!r}, "
                    f"which has no matching table/sql_view document; the dataset is "
                    f"skipped"
                ),
                object_ref=object_ref,
            )
            continue

        dataset_dict, ds_stash = _build_dataset(prefix, entry, table_doc, log)
        seen_prefixes.add(prefix)
        dataset_order.append(prefix)
        dataset_bodies[prefix] = dataset_dict
        dataset_stashes[prefix] = ds_stash
        table_docs[prefix] = table_doc.body
        physical_columns_by_prefix[prefix] = _physical_columns_with_valid_db_names(
            _normalized_physical_columns(table_doc.body, table_doc.kind), prefix, log
        )
        fields_by_dataset[prefix] = []

    def table_lookup(name: str) -> dict | None:
        columns = physical_columns_by_prefix.get(name)
        if columns is None:
            return None
        return {"columns": columns}

    # -- Phase 2: the cross-model resolver -----------------------------------
    # `model_columns` is the validated list from the top of convert().
    attribute_index = _index_attribute_columns(model_columns, log)

    def resolve(table: str, column: str) -> tuple[str, str] | None:
        """`(dataset name, warehouse column)` for a `[TABLE::Column]` reference.

        Two callers want two different halves, which is why this returns the
        pair rather than a joined string: `expression_entries` emits the
        warehouse column as a field's portable expression, and `attribute_dataset`
        uses the dataset name to decide which dataset a formula belongs to.
        Returning `"dataset.column"` meant the second caller re-parsed a string
        the first one then emitted whole -- and emitting it whole was the
        defect, because the two halves come from different namespaces.

        The mapping document is explicit for a bare-identifier field: "the
        identifier is the *physical* column; the display name comes from
        label/name." So the portable sibling carries the actual warehouse
        column (db_column_name, or a SQL View's sql_output_column), never the
        Ossie field's display-derived identifier, which is not a column on the
        underlying table at all. `attribute_index` still gates whether the
        reference is one the model surfaces as a field (ATTRIBUTE only;
        MEASURE-only columns stay out -- see `_index_attribute_columns`).
        A follow-up can have metric references emit the field identifier
        while field expressions keep the warehouse column.
        """
        if table not in dataset_bodies:
            return None
        if (table, column) not in attribute_index:
            return None
        physical = next(
            (p for p in physical_columns_by_prefix.get(table, []) if p.get("name") == column),
            None,
        )
        if physical is None:
            return None
        warehouse_reference = physical.get("db_column_name")
        if warehouse_reference is None:
            return None
        return table, warehouse_reference

    # -- Phase 3: fields and metrics ------------------------------------------
    # A non-string formula expr (an int, a list, or a YAML-parsed date in a
    # hand-edited document) reaches every reader below -- convert_field,
    # convert_metric, and both the unattributed and unsurfaced stash paths --
    # and would raise a bare TypeError in to-ossie or in to-tml's json.dumps.
    # Report it once here and drop the key, so each reader takes its existing
    # "entry has no expr" path instead.
    formulas: dict[str, dict] = {}
    for f in model_body.get("formulas") or []:
        formula_id = f.get("id")
        if not formula_id:
            continue
        if "expr" in f and not isinstance(f["expr"], str):
            log.add(
                code="TS-FORMULA-EXPR-INVALID",
                severity=Severity.WARNING,
                message=(
                    f"formula {formula_id!r} has a non-string expr {f['expr']!r}; "
                    f"it is ignored and no expression is emitted or preserved for it"
                ),
                object_ref=f"formula:{formula_id}",
            )
            f = {k: v for k, v in f.items() if k != "expr"}
        formulas[formula_id] = f
    metrics: list[dict] = []
    # Field identifiers are scoped per dataset in Ossie (Field.name is unique
    # "within the dataset"); metrics are scoped to the whole model (Metric.name
    # is unique across `metrics[]`, which is a single flat list here, not one
    # per dataset). One allocator per scope, shared by every fallback
    # identifier `convert_field`/`convert_metric` allocate in this model, so
    # two columns that would otherwise both fall back to the same placeholder
    # (e.g. two formula-backed, non-Latin-named fields with no physical
    # grounding to fall back on) get distinct identifiers instead of
    # colliding. Sharing one field allocator across every dataset rather than
    # one per dataset is a stricter guarantee than the schema requires, not a
    # looser one -- a model-wide-unique fallback name is trivially also
    # dataset-unique -- and it avoids threading a per-dataset registry through
    # a call site that does not otherwise need to know which dataset it is in
    # until after the identifier is already computed.
    field_name_allocator = identifiers.Allocator()
    metric_name_allocator = identifiers.Allocator()
    # `(TABLE, physical column display name) -> the Ossie field identifier
    # convert_field actually assigned it`, populated below as fields are
    # built. Phase 3.5 needs this for the SQL View `sql_output_columns` stash
    # -- see `_index_attribute_columns` for why it is no longer read from
    # `attribute_index` itself.
    built_field_names: dict[tuple[str, str], str] = {}
    # Columns that built no field, converted as metrics once every field
    # exists -- see `resolve_field` below for why metrics cannot go first.
    pending_metric_columns: list[tuple[dict, str, dict]] = []

    for column in model_columns:
        display_name = column.get("name", "<unnamed>")
        properties = _tml_mapping(column.get("properties"), "column `properties`")
        try:
            field = convert_field(
                column, formulas, table_lookup, resolve, log, field_name_allocator
            )
        except ValueError as exc:
            log.add(
                code="TS-COLUMN-REF-MALFORMED",
                severity=Severity.WARNING,
                message=f"column {display_name!r} could not be converted: {exc}",
                object_ref=f"field:{display_name}",
            )
            continue

        if field is not None:
            # Resolved here, before anything downstream records the name, because
            # this is the first point at which the OWNING DATASET is known -- and
            # `Field.name` is unique per dataset, so that is the only scope in
            # which two fields genuinely collide.
            #
            # Deliberately not done inside `_field_or_metric_identifier`: its
            # allocator is model-wide, which is the right scope for the fallback
            # placeholders it exists to hand out but the wrong one for the common
            # case. Routing every field through it would rename `orders.amount`
            # and `customers.amount` -- legitimately distinct fields in different
            # datasets -- to `amount` and `amount_2`.
            owner = _field_owner_dataset(column, formulas, resolve)
            if owner is not None and owner in fields_by_dataset:
                field = _resolve_name_collision(
                    field, fields_by_dataset[owner], log,
                    kind="field", display_name=display_name, scope=f"dataset {owner!r}",
                )
            if "column_id" in column:
                # Safe to re-parse without a try/except: convert_field just
                # parsed this same column_id successfully (that's how `field`
                # came to exist at all), so it cannot raise here.
                field_table, field_column = identifiers.split_column_ref(
                    f"[{column['column_id']}]"
                )
                built_field_names[(field_table, field_column)] = field["name"]
            extra_properties = _unconsumed_properties(
                properties, _FIELD_CONSUMED_PROPERTIES, log, f"field:{display_name}"
            )
            field_stash_payload: dict = {}
            # The source formula id, so a `[formula_X]` cross-reference can be
            # rebound to the SAME formula on the way back rather than to
            # whichever one's display name happens to normalise to X.
            if "formula_id" in column:
                field_stash_payload[FIELD_STASH_FORMULA_ID] = column["formula_id"]
            if extra_properties:
                field_stash_payload[FIELD_STASH_COLUMN_PROPERTIES] = extra_properties
            if "column_id" in column:
                field_stash_payload.update(_physical_column_stash(
                    column["column_id"], field.get("datatype"),
                    physical_columns_by_prefix, dataset_stashes,
                ))
            if field_stash_payload:
                field = _write_stash_safely(field, field_stash_payload, log, f"field:{display_name}")
            if owner is not None and owner in fields_by_dataset:
                fields_by_dataset[owner].append(field)
            else:
                log.add(
                    code="TS-FIELD-DATASET-MISSING",
                    severity=Severity.WARNING,
                    message=(
                        f"field {display_name!r} resolves to dataset {owner!r}, "
                        f"which was not built; the field is dropped"
                    ),
                    object_ref=f"field:{display_name}",
                )
            continue

        pending_metric_columns.append((column, display_name, properties))

    def resolve_field(table: str, column: str) -> tuple[str, str] | None:
        """`(dataset name, field name)` for a metric's `[TABLE::Column]` reference.

        A model-scoped metric references fields as `dataset.field` and cannot
        reference source columns (core-spec "Metric Scoping", rule 5), so a
        metric's portable expression names the field the model surfaces the
        column as -- not the warehouse column `resolve` returns for a field's
        own expression. The two differ whenever a column's display name does
        not normalise to its `db_column_name` (`revenue` over `REV_AMT`), and
        `SUM(ORDERS.REV_AMT)` then resolved to nothing, here or anywhere else.

        The name is read from `built_field_names`, the identifier the field
        was actually built under after collision handling, which is why every
        field is built before the first metric: a metric listed ahead of the
        field that surfaces its column would otherwise find no name yet.
        """
        if resolve(table, column) is None:
            return None
        field_name = built_field_names.get((table, column))
        if field_name is None:
            return None
        return table, field_name

    for column, display_name, properties in pending_metric_columns:
        try:
            metric = convert_metric(
                column, formulas, table_lookup, resolve_field, log, metric_name_allocator
            )
        except ValueError as exc:
            log.add(
                code="TS-COLUMN-REF-MALFORMED",
                severity=Severity.WARNING,
                message=f"column {display_name!r} could not be converted: {exc}",
                object_ref=f"field:{display_name}",
            )
            continue

        if metric is not None:
            extra_properties = _unconsumed_properties(
                properties, _METRIC_CONSUMED_PROPERTIES, log, f"metric:{display_name}"
            )
            metric_stash_payload: dict = {}
            # The source formula id, so a `[formula_X]` cross-reference can be
            # rebound to the SAME formula on the way back rather than to
            # whichever one's display name happens to normalise to X.
            if "formula_id" in column:
                metric_stash_payload[FIELD_STASH_FORMULA_ID] = column["formula_id"]
            if extra_properties:
                metric_stash_payload[FIELD_STASH_COLUMN_PROPERTIES] = extra_properties
            if "column_id" in column:
                metric_stash_payload.update(_physical_column_stash(
                    column["column_id"], metric.get("datatype"),
                    physical_columns_by_prefix, dataset_stashes,
                ))
            if metric_stash_payload:
                metric = _write_stash_safely(metric, metric_stash_payload, log, f"metric:{display_name}")
            # `Metric.name` is unique across the model's single flat `metrics[]`,
            # so the sibling list IS the scope -- there is no owner to establish
            # first, as there is for a field.
            metric = _resolve_name_collision(
                metric, metrics, log,
                kind="metric", display_name=display_name, scope="the model",
            )
            metrics.append(metric)
            continue

        # Neither a field nor a metric was built.
        column_type = properties.get("column_type")
        if column_type not in ("ATTRIBUTE", "MEASURE"):
            # A column_type this converter does not recognise at all (TML
            # requires one of the two) is a malformed column, not a case
            # convert_field/convert_metric already explained -- name it
            # rather than silently skipping it.
            log.add(
                code="TS-COLUMN-TYPE-UNKNOWN",
                severity=Severity.WARNING,
                message=(
                    f"column {display_name!r} has column_type {column_type!r}, "
                    f"which is neither ATTRIBUTE nor MEASURE; it is not converted"
                ),
                object_ref=f"field:{display_name}",
            )
            continue

        # The one case worth preserving: an ATTRIBUTE formula that genuinely
        # exists (has an expr) but could not be attributed to a single
        # dataset -- convert_field already logged why via attribute_dataset.
        if column_type == "ATTRIBUTE" and "formula_id" in column:
            formula_entry = formulas.get(column["formula_id"])
            if formula_entry is not None and "expr" in formula_entry:
                # Two names, stashed for two different consumers on the
                # return leg. `name` is the column's display_name: what a
                # user sees, and what the surfacing columns[] entry must
                # come back under; the two can differ. `formula_name` is the
                # formula's own TML name: what a SIBLING formula's
                # `[formula_X]` cross-reference resolves against by the
                # name-fallback path, independent of the column that
                # happens to surface it. Stashing only `name` fixed the
                # column but silently broke that cross-reference (see
                # kayemkim's review on PR #475).
                unattributed: dict = {
                    "name": display_name,
                    FIELD_STASH_FORMULA_NAME: formula_entry.get("name") or display_name,
                    "expr": formula_entry["expr"],
                }
                if properties:
                    unattributed[FIELD_STASH_COLUMN_PROPERTIES] = properties
                model_stash.setdefault(MODEL_STASH_UNATTRIBUTED_FORMULAS, []).append(unattributed)

    # Formulas no columns[] entry surfaces. The loop above walks columns[], so
    # these were never visited and were dropped outright -- and the references
    # to them, from formulas that ARE surfaced, then dangled. Preserved with
    # their ids, which is what those references name.
    surfaced_formula_ids = {
        column["formula_id"] for column in model_columns if column.get("formula_id")
    }
    for formula_id, formula_entry in formulas.items():
        if formula_id in surfaced_formula_ids or "expr" not in formula_entry:
            continue
        model_stash.setdefault(MODEL_STASH_UNSURFACED_FORMULAS, []).append({
            "id": formula_id,
            "name": formula_entry.get("name") or formula_id,
            "expr": formula_entry["expr"],
        })

    # -- Phase 3.5: unsurfaced physical columns, and SQL View output aliases --
    # A Table/SQL-View column with no Ossie FIELD of its own is not part of
    # the semantic model *as a field*, but has to be preserved verbatim
    # (Dataset-level mapping, "fields" row) so the source document can be
    # regenerated exactly on the way back. `_raw_physical_columns` reads
    # whichever key this dataset's document kind actually uses (`columns[]`
    # or `sql_view_columns[]`) -- the RAW entries, not the datatype-lookup
    # shape `_normalized_physical_column` builds, since regenerating a SQL
    # View column needs its own `sql_output_column` key back, not a
    # `db_column_name` this converter invented for lookup purposes.
    #
    # This is deliberately keyed on `attribute_index` -- which physical
    # columns became an ATTRIBUTE *field* -- and not on every column_id any
    # Model `columns[]` entry names (ATTRIBUTE and MEASURE alike). An
    # earlier revision used the broader set, reasoning that a
    # `column_aggregation`-shape metric surfaces its physical column just as
    # much as an ATTRIBUTE field does. That is true as far as it goes, but
    # nothing else preserves that column's definition: a metric has no
    # `column_id` field in Ossie at all -- it carries only the composed
    # THOUGHTSPOT-dialect expression, verbatim, with the bracket reference
    # inside it -- so the physical column it names was silently dropped from
    # both `fields` and `unsurfaced_columns`. `build_table` on the way back
    # then regenerated a Table with no such column, while `build_model`
    # still emitted a metric formula referencing it: a dangling
    # `[TABLE::Column]` reference in an otherwise-valid document, the same
    # "portable expression naming a column that does not exist" failure
    # mode a plain round trip is the only way to catch. A physical column
    # referenced only by a metric is therefore captured here exactly like
    # one referenced by nothing at all -- redundant with the metric's own
    # verbatim expression, but redundancy is what makes the Table document
    # regenerable independently of which metrics happen to reference it.
    #
    # The SQL View alias lookup just below reads `built_field_names`, not
    # `attribute_index`, for the *value* half of the same fact (which Ossie
    # field identifier a physical column became) -- see
    # `_index_attribute_columns` for why the two are no longer the same
    # object.
    referenced_columns = set(attribute_index)
    for prefix in dataset_order:
        kind = "sql_view" if dataset_stashes[prefix].get(DATASET_STASH_TML_OBJECT) == "sql_view" else "table"
        raw_columns = _raw_physical_columns(table_docs.get(prefix) or {}, kind)
        unsurfaced = [
            column for column in raw_columns
            if (prefix, column.get("name")) not in referenced_columns
        ]
        if unsurfaced:
            dataset_stashes[prefix][DATASET_STASH_UNSURFACED_COLUMNS] = unsurfaced

        if kind == "sql_view":
            # Every SURFACED field on a SQL View needs its own
            # sql_output_column recorded (DatasetLevel schema's
            # sql_output_columns key: "field name -> sql_output_column
            # alias") -- there is no safe way to re-derive a query output
            # alias from an Ossie field's own identifier the way a Table's
            # db_column_name might be guessed at, so this is always
            # necessary, not just when the alias happens to differ from the
            # field's name.
            output_aliases = {}
            for column in raw_columns:
                field_name = built_field_names.get((prefix, column.get("name")))
                if field_name is not None and column.get("sql_output_column") is not None:
                    output_aliases[field_name] = column["sql_output_column"]
            if output_aliases:
                dataset_stashes[prefix][DATASET_STASH_SQL_OUTPUT_COLUMNS] = output_aliases

    # -- Phase 4: relationships ------------------------------------------------
    relationships: list[dict] = []
    key_candidates: list[keys.Relationship] = []
    known_datasets = frozenset(dataset_bodies)
    # Model namespace -> physical table name, for the inline join form, whose
    # `on` is also written in physical names but which carries no
    # `destination` to read one from.
    physical_by_prefix = {
        prefix: (body.get("name") or prefix) for prefix, body in table_docs.items()
    }

    for entry in model_tables:
        table_ref = entry.get("name")
        from_prefix = entry.get("alias") or table_ref
        if from_prefix not in dataset_bodies:
            continue  # the dataset itself failed to build; already logged
        for join in entry.get("joins") or []:
            relationship, unrepresentable, candidate = _convert_join(
                from_prefix, join, table_docs.get(from_prefix) or {}, known_datasets,
                table_lookup, log, physical_by_prefix,
            )
            if relationship is not None:
                # `Relationship.name` is unique across the model's flat
                # `relationships[]`, and an inline join's name is SYNTHESISED as
                # `<from>_to_<to>` -- TML joins carry no name of their own. Two
                # joins between one pair of tables therefore produced two
                # relationships of one name: a document upstream's own
                # `validation/validate.py` rejects ("Duplicate relationship
                # name"), emitted with exit 0 and nothing logged. Fields and
                # metrics were already de-collided here; relationships were the
                # one scope left without a guard.
                relationship = _resolve_name_collision(
                    relationship, relationships, log,
                    kind="relationship", display_name=relationship["name"],
                    scope="the model",
                )
                relationships.append(relationship)
            if unrepresentable is not None:
                model_stash.setdefault(MODEL_STASH_UNREPRESENTABLE_JOINS, []).append(unrepresentable)
            if candidate is not None:
                key_candidates.append(candidate)
                if relationship is not None and relationship.get("cardinality") == "OneToOne":
                    # A wholly equi 1:1 proves keys on both datasets. Reuse
                    # the residual flag so a narrowed join cannot manufacture
                    # an unconditional source-side uniqueness constraint.
                    key_candidates.append(keys.Relationship(
                        name=relationship["name"],
                        to_dataset=relationship["from"],
                        to_columns=relationship["from_columns"],
                        cardinality="ONE_TO_ONE",
                        has_residual_predicates=candidate.has_residual_predicates,
                    ))

    # -- Phase 5: keys -----------------------------------------------------
    for prefix in dataset_order:
        primary_key, unique_keys = keys.derive_keys(prefix, key_candidates, log)
        if primary_key:
            dataset_bodies[prefix]["primary_key"] = primary_key
        if unique_keys:
            dataset_bodies[prefix]["unique_keys"] = unique_keys

    # -- Phase 6: assemble datasets ------------------------------------------
    datasets_out: list[dict] = []
    for prefix in dataset_order:
        dataset_dict = dataset_bodies[prefix]
        if fields_by_dataset[prefix]:
            dataset_dict["fields"] = fields_by_dataset[prefix]
        dataset_dict = _write_stash_safely(dataset_dict, dataset_stashes[prefix], log, f"dataset:{prefix}")
        datasets_out.append(dataset_dict)
    semantic_model["datasets"] = datasets_out

    if not datasets_out:
        # `datasets` is `minItems: 1` in ossie-schema.json, so a model whose
        # every model_tables[] entry was unusable (or which declared none)
        # produces a document that does not validate -- and that this
        # converter's own to-tml leg then refuses. Reporting it at ERROR keeps
        # the two legs agreeing about what a convertible document is and makes
        # the CLI exit non-zero, rather than handing back an empty document
        # that only fails later, somewhere else.
        log.add(
            code="TS-MODEL-NO-DATASETS",
            severity=Severity.ERROR,
            message=(
                f"model {model_display_name!r} yielded no datasets; an Ossie "
                f"document requires at least one, so the emitted document is "
                f"not valid against the Ossie schema"
            ),
            object_ref=f"model:{semantic_model_name}",
            remedy=(
                "Check that the model's model_tables[] entries name Table or "
                "SQL View documents that were supplied alongside it."
            ),
        )

    if relationships:
        semantic_model["relationships"] = relationships
    if metrics:
        semantic_model["metrics"] = metrics

    # -- Phase 7: model-scope stash -------------------------------------------
    raw_properties = model_body.get("properties") or {}
    model_properties: dict = {}
    for key_name in ("is_bypass_rls", "join_progressive"):
        if key_name in raw_properties:
            model_properties[key_name] = raw_properties[key_name]
    spotter = raw_properties.get("spotter_config")
    if isinstance(spotter, dict) and "is_spotter_enabled" in spotter:
        model_properties["spotter_config"] = {
            "is_spotter_enabled": spotter["is_spotter_enabled"]
        }
    if model_properties:
        model_stash[MODEL_STASH_MODEL_PROPERTIES] = model_properties

    for key_name in (
        MODEL_STASH_PARAMETERS, MODEL_STASH_FILTERS, MODEL_STASH_COLUMN_GROUPS,
        MODEL_STASH_LESSON_PLANS, MODEL_STASH_ACTION_OBJECT_ASSOCIATIONS,
    ):
        value = model_body.get(key_name)
        if value:
            model_stash[key_name] = value
    constraints = model_body.get(MODEL_STASH_CONSTRAINTS)
    if constraints:
        model_stash[MODEL_STASH_CONSTRAINTS] = constraints
    model_joins_with = model_body.get("joins_with")
    if model_joins_with:
        model_stash[MODEL_STASH_MODEL_JOINS_WITH] = model_joins_with

    if model_body.get("aggregated_models"):
        # Aggregate-model routing associations are GUIDs of other Model
        # objects -- instance-local, so they are never stashed. Stripping
        # them silently disables the routing with no error, so the issue is
        # the only signal a reader gets.
        log.add(
            code="TS-MODEL-AGGREGATED-MODELS",
            severity=Severity.WARNING,
            message=(
                "model has aggregated_models query-routing associations, which "
                "reference instance-local Model GUIDs; they are not carried into "
                "the portable document, so aggregate-aware routing will not be "
                "active after import"
            ),
            object_ref=f"model:{semantic_model_name}",
            remedy="Reconfigure aggregate-model routing manually on the target instance after import.",
        )

    semantic_model = _write_stash_safely(semantic_model, model_stash, log, f"model:{semantic_model_name}")

    # One semantic model per document, its fields at the root beside `version`
    # -- no wrapper (apache/ossie#383). The spread cannot clobber `version`:
    # `semantic_model` only ever holds name/description/datasets/relationships/
    # metrics plus the `custom_extensions` the stash writes, and nothing on
    # that path emits a `version` key. Key order is the order those were
    # assembled in, which is not the order the schema lists them in -- YAML
    # mappings are unordered and the schema does not care, so this is a
    # readability detail, not a correctness one.
    document = {"version": DOCUMENT_VERSION, **semantic_model}
    return OssieConversion(model=document, issues=log)
