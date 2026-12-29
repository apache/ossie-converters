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

"""Build a ThoughtSpot Table or SQL View TML document from one Ossie dataset.

An Ossie semantic model becomes 1+N TML documents: one Model document plus one
Table (or SQL View) document per dataset. The Model references each table by
name, so the tables have to exist first — this module builds the "N" half.
Building the Model document itself (formulas, surfaced columns, joins) is a
separate module, because deciding which of a dataset's fields become a
physical column here versus a Model formula there needs the same test either
way: a field whose expression is a single, unqualified column reference is
physical; anything else — a function call, an operator, several references —
is computed and has no physical column to hold it. Only the first kind is
handled here.

Two things are unrecoverable *from the field's own expression alone*, and
both are handled by falling back to a documented default rather than
guessing, with the fallback always reported:

* **The warehouse column's own physical name, for a field that came from a
  real ThoughtSpot table.** A round-tripped field's bracketed reference
  (e.g. ``[ORDERS::Order Date]``) carries the table column's *display* name
  only, not its own `db_column_name` — a Model's `column_id` is matched by
  display name, never by warehouse name. When the two genuinely differed,
  the forward direction now stashes the true warehouse name separately
  (`FIELD_STASH_DB_COLUMN_NAME`, Table-backed columns only), and that value
  is used whenever present. Only when it is genuinely absent — a
  hand-authored bracket, or a document produced before this key existed —
  does this fall back to assuming the display name and the warehouse name
  agree, which is correct in the common case and is reported as an
  assumption otherwise, because a wrong guess here names a column the
  warehouse may not have. A hand-authored field instead carries a bare,
  unqualified SQL identifier for its own physical column (e.g.
  ``order_date``), which genuinely *is* its warehouse name, not a stand-in
  for one, so no assumption or issue is needed there. Either way,
  ``db_column_name`` is written — always, even when it is identical to the
  column's display name, because some ThoughtSpot instances reject an import
  that omits it.
* **Whether an Ossie `Time` field's underlying warehouse column is really a
  full timestamp.** The datatype map gives `Time` a conditional mapping —
  `VARCHAR` normally, `DATE_TIME` when the column is timestamp-backed — but
  that condition needs a fact this module has no way to observe. A `Time`
  value can only ever reach this function from a hand-authored document in
  the first place: the forward direction never emits `Time` at all (nothing
  round-trips into it), so there is never a stashed ThoughtSpot column behind
  it to inspect, and an Ossie `Field` carries no storage-format signal
  besides `datatype` itself. There is nothing here to condition on, so the
  unconditional default (`VARCHAR`) is what gets written, and the datatype's
  declared loss is still reported so the choice is visible rather than silent.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from . import datatypes, formula, identifiers, stash
from .constants import (
    EXTENSIONS_FIELD,
    EXTENSIONS_FIELD_RENAMED,
    FIELD_STASH_FORMULA_ID,
    FIELD_STASH_FORMULA_NAME,
    MODEL_STASH_OBJ_ID,
    DATASET_STASH_ALIAS,
    DATASET_STASH_CONNECTION_NAME,
    DATASET_STASH_SOURCE_PARTS,
    DATASET_STASH_SOURCE_PARTS_DB,
    DATASET_STASH_SOURCE_PARTS_DB_TABLE,
    DATASET_STASH_SOURCE_PARTS_SCHEMA,
    DATASET_STASH_SQL_OUTPUT_COLUMNS,
    DATASET_STASH_TABLE_NAME,
    DATASET_STASH_TABLE_PROPERTIES,
    DATASET_STASH_TML_OBJECT,
    DATASET_STASH_TML_OBJECT_WITNESS,
    DATASET_STASH_UNSURFACED_COLUMNS,
    DIALECT,
    FIELD_STASH_COLUMN_PROPERTIES,
    FIELD_STASH_DATA_TYPE,
    FIELD_STASH_DATA_TYPE_WITNESS,
    FIELD_STASH_DB_COLUMN_NAME,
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
    PORTABLE_DIALECTS_ACCEPTED,
    PORTABLE_SQL_DIALECT,
    VENDOR_KEY,
    RELATIONSHIP_STASH_CARDINALITY,
    RELATIONSHIP_STASH_CARDINALITY_WITNESS,
    RELATIONSHIP_STASH_ENDPOINTS_SWAPPED,
    RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS,
    RELATIONSHIP_STASH_JOIN_SHAPE,
    RELATIONSHIP_STASH_ON_EXPRESSION,
    RELATIONSHIP_STASH_ON_EXPRESSION_WITNESS,
    RELATIONSHIP_STASH_REFERENCING_JOIN,
    RELATIONSHIP_STASH_TYPE,
    ASSUMED_JOIN_TYPE,
    ASSUMED_JOIN_TYPE_BY_CARDINALITY,
    WRITABLE_CARDINALITIES,
    STASH_TML_NAME,
)
from .errors import ConversionError
from .expressions import CATALOG, Classification, emit_direct, emit_passthrough, emit_unmappable
from .expressions import portable
from .issues import IssueLog, Severity
from .tml import DocumentSet, TmlDocument, block_scalar

#: A plain ANSI SQL regular identifier (unquoted) or a double-quoted one, per
#: the specification's own identifier grammar — up to 128 characters, and a
#: quoted identifier's content is the literal column name with the quotes
#: stripped. This is what a hand-authored field's own physical-column
#: expression looks like: no dataset qualifier (a field's expression runs
#: against its own dataset's source), no operators, no function calls.
#:
#: The quoted alternative admits a **doubled** double quote, because that is
#: how a literal one is spelled inside a quoted identifier and it is what the
#: forward direction writes: `_sql_identifier` in `tml_to_ossie` emits a
#: ThoughtSpot column displayed as `Size (")` as `"Size ("")"`. Matching only
#: `[^"]` here rejected exactly the strings this converter itself produces, so
#: such a field was not recognised as physical at all on the way back and was
#: dropped as untranslatable.
_BARE_IDENTIFIER_RE = re.compile(
    r'^(?:[A-Za-z_][A-Za-z0-9_]{0,127}|"(?:[^"]|""){1,128}")$'
)

#: Any source string containing whitespace outside of a quoted identifier
#: reads as a query rather than a `db.schema.table` reference — a real
#: three-part identifier never contains one there, and any genuine SQL query
#: does (at minimum a `SELECT` and a target). Whitespace *inside* a quoted
#: identifier (`SALES.PUBLIC."ORDER TABLE"`) is a legitimate table name and
#: must not trip this — see `_split_three_part_identifier`, which is always
#: tried first for exactly that reason.
_WHITESPACE_RE = re.compile(r"\s")

#: A plain, unquoted ANSI SQL identifier segment.
_PLAIN_IDENTIFIER_SEGMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _check_dataset_sources(datasets: object) -> None:
    """Refuse a document whose datasets are not mappings, or whose `source`
    is not a non-empty string, before anything tries to parse one.

    `source` is `{"type": "string", "minLength": 1}` and required, so every
    shape rejected here is a document the specification already disallows.
    What made this worth a guard is how the three readers below fail on one:
    `_split_three_part_identifier` indexes and measures `source` directly, so
    a mapping raises `KeyError: 0`, a list and an int raise `TypeError`, and
    all three escape `cli.py` as a bare traceback -- it catches
    `ConversionError`, `OSError` and `UnicodeDecodeError`, none of which
    those are. `stash.py` describes an identical past bug as "breaking this
    module's own never-a-bare-traceback contract"; the same discipline had
    simply never been applied to `source`.

    The two silent shapes matter more than the loud ones. An empty mapping
    and a missing key are both falsy, so `dataset.get("source") or ""` turned
    them into an empty string and emitted a Table with `db`, `schema` and
    `db_table` all blank -- a document that cannot import, reported as a
    success.

    Raised rather than logged: there is no degraded output worth producing
    for a dataset with no usable source, and `convert()` already refuses a
    document with no datasets on the same reasoning.

    A non-string `source` is also exactly what a reader would meet if the
    structured form proposed on dev@ (`kind`/`identifier`) is adopted, so a
    clear refusal is the right answer until this converter implements it.
    """
    if not isinstance(datasets, list):
        raise ConversionError(
            f"the Ossie document's `datasets` must be a list, not {type(datasets).__name__}"
        )
    for index, dataset in enumerate(datasets):
        if not isinstance(dataset, dict):
            raise ConversionError(
                f"datasets[{index}] must be a mapping, not {type(dataset).__name__}"
            )
        _dataset_source(dataset, index=index)


def _dataset_source(dataset: dict, *, index: int | None = None) -> str:
    """`dataset["source"]`, validated, or `ConversionError`.

    THE accessor for a dataset's source: `_decide_kind`, `_source_parts` and
    `_build_sql_view_body` all go through it rather than reading
    `dataset.get("source") or ""` for themselves. Raised by @jbonofre
    reviewing this PR -- checking only in `convert()` leaves `build_table()`
    unguarded, and the table tests import that directly, so a library caller
    could still reach the crashes this is here to stop.
    """
    name = dataset.get("name")
    where = (
        f"dataset {name!r}" if isinstance(name, str) and name
        else f"datasets[{index}]" if index is not None
        else "a dataset"
    )
    source = dataset.get("source")
    if source is None:
        raise ConversionError(
            f"{where} has no `source`; it is required, and names the table, "
            f"view or query the dataset reads from"
        )
    if not isinstance(source, str):
        raise ConversionError(
            f"{where} has a `source` of type {type(source).__name__}; it must "
            f"be a string naming a table, view or query. A structured source "
            f"(a mapping with `kind`/`identifier`) is proposed upstream but "
            f"not part of the specification, and this converter does not read it"
        )
    if not source.strip():
        raise ConversionError(f"{where} has an empty `source`")
    return source


def _split_three_part_identifier(source: str) -> list[str] | None:
    """`source` split on top-level `.` into its parts, or `None` when it does
    not parse as a dotted identifier sequence at all.

    Each part is either a plain unquoted identifier or a double-quoted one —
    which may itself contain a `.`, whitespace, or any other character
    except a literal quote, e.g. `"ORDER TABLE"`. Detecting the three-part
    shape this way, before ever asking whether `source` merely *contains*
    whitespace, is what keeps a quoted identifier with a space in it
    (`SALES.PUBLIC."ORDER TABLE"`) from being misread as a query: the
    quoted part's own whitespace is never inspected outside the quotes that
    scope it. A genuine query fails this parse almost immediately -- its
    first keyword is followed by a space, not a `.` or the end of the
    string -- and falls through to the whitespace check instead.
    """
    parts: list[str] = []
    i, n = 0, len(source)
    if n == 0:
        return None
    while True:
        if i >= n:
            return None  # a trailing '.' with nothing after it
        if source[i] == '"':
            end = source.find('"', i + 1)
            if end == -1 or end == i + 1:
                return None  # unterminated or empty quoted identifier
            parts.append(source[i + 1:end])
            i = end + 1
        else:
            match = _PLAIN_IDENTIFIER_SEGMENT_RE.match(source, i)
            if match is None:
                return None
            parts.append(match.group(0))
            i = match.end()
        if i == n:
            return parts
        if source[i] != ".":
            return None
        i += 1


def _bare_sql_identifier(expression: str) -> str | None:
    """The plain column name `expression` names, or `None` if it is not one
    single unqualified identifier."""
    text = expression.strip()
    if _BARE_IDENTIFIER_RE.match(text) is None:
        return None
    if text.startswith('"') and text.endswith('"'):
        # Undouble: `""` inside a quoted identifier is one literal `"`, so the
        # column ThoughtSpot displays as `Size (")` arrives as `"Size ("")"`.
        # Stripping the outer quotes alone would name a column no warehouse has.
        return text[1:-1].replace('""', '"')
    return text


def portable_expression_entries(expression: Any) -> list[dict]:
    """The dialect entries to read from one Ossie `expression`, with a
    top-level `expression.sql` folded in as the entry it already is.

    apache/ossie#617 moved the portable expression to a top-level `sql`
    field, which is `OSSIE_SQL_2026` by definition; `expression.nonportable_dialects[]`
    keeps carrying portable expressions too, tagged, so a document may use
    either location or both. apache/ossie-converters#79 tracks teaching every
    converter to read both, readers first, "preferring expression.sql when
    both are present". The schema is narrower than that wording: `sql`'s own
    description makes it authoritative only against an `OSSIE_SQL_2026`
    entry. Preferring it over a tagged `ANSI_SQL` entry too follows #79 and
    the merged databricks reader, not a requirement of the schema.

    A usable `sql` therefore SUPERSEDES every other entry except THOUGHTSPOT,
    and the list it returns is `[THOUGHTSPOT entry (if any), sql]`.

    Superseding rather than joining is the whole point, and it has to cover
    EVERY other dialect, not just the portable ones. Three readers consume
    this list and they ask different questions of it: one picks by dialect
    name, two scan for the first entry that is a bare column identifier, in
    list order, from any dialect at all. Leave a losing entry in the list and
    those two will read it -- so a `DATABRICKS` entry naming `legacy_amt`
    beside `sql: amount` produced a Table column reading the WRONG warehouse
    column, and beside `sql: SUM(orders.qty)` produced a physical column
    where the authoritative expression is an aggregate. Both silently, with
    no issue raised. Dropping the superseded entries here states the
    precedence once, where all three readers inherit it, instead of leaving
    each to re-derive it.

    THOUGHTSPOT survives because it outranks `sql`, and that is round-trip
    fidelity rather than preference: it is the verbatim text a prior
    `TML -> Ossie` trip preserved, already naming this document's own tables
    and columns. Keeping it also keeps `_physical_identity`'s existing
    short-circuit intact -- a THOUGHTSPOT entry that is not a bare reference
    still means "computed", and no other entry is consulted.

    Nothing legitimate is lost by dropping the rest: no reader in this module
    consults a foreign vendor dialect except through the bare-identifier scan
    this is correcting, and no stash key preserves foreign dialect entries,
    so the `Ossie -> TML` direction never needed them.

    **A superseded sibling is not a fallback.** When `sql` is present but
    this converter cannot translate it, the field or metric is reported and
    dropped; it does NOT quietly convert through the tagged entry instead.
    Converting through the loser would emit a model built on an expression
    the document itself marks as not authoritative -- silent wrong output in
    place of a declared loss, which is the trade this converter refuses
    everywhere else. `test_expression_sql.py` pins it.

    An unusable `sql` -- absent, not a string, or blank -- supersedes
    nothing, so a document carrying `sql: ""` beside a real tagged entry
    still converts through the tagged one.
    """
    if not isinstance(expression, dict):
        return []

    entries = [e for e in (expression.get("nonportable_dialects") or []) if isinstance(e, dict)]

    sql = expression.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        return entries

    return [e for e in entries if e.get("dialect") == DIALECT] + [
        {"dialect": PORTABLE_SQL_DIALECT, "expression": sql}
    ]


def _physical_identity(field: dict, log: IssueLog, *, object_ref: str) -> tuple[str, str] | None:
    """`(display name, warehouse identifier)` for a physical field, or `None`
    when the field is computed and has no single physical column to become.

    A THOUGHTSPOT-dialect entry, when present, is authoritative and is
    checked first: it is the verbatim expression a prior TML -> Ossie trip
    preserved, so a bare `[TABLE::Column]` reference names the table's own
    column exactly, and anything else in that dialect is unambiguously a
    formula — no other dialect is worth consulting once a THOUGHTSPOT entry
    says "computed". Only when there is no THOUGHTSPOT entry at all (a
    hand-authored document) does a bare, unqualified SQL identifier in any
    other dialect count as a physical reference instead.
    """
    dialects = portable_expression_entries(field.get("expression"))
    if not dialects:
        log.add(
            code="TS-FIELD-NO-EXPRESSION",
            severity=Severity.WARNING,
            message="field has no expression dialects; it cannot become a table column",
            object_ref=object_ref,
        )
        return None

    ts_entry = next((d for d in dialects if d.get("dialect") == DIALECT), None)
    if ts_entry is not None:
        ts_expr = ts_entry.get("expression", "")
        try:
            bare = formula.is_bare_column_ref(ts_expr)
        except ValueError as exc:
            # split_column_ref raises for two distinct reasons -- the
            # bracket's table or column part itself contains "::", making the
            # delimiter genuinely ambiguous, or the text inside the brackets
            # never matched the [TABLE::Column] shape at all (e.g. an empty
            # table part) -- and correctly refuses to guess in either case
            # rather than silently mis-splitting. That refusal must not
            # propagate as an uncaught exception out of a document
            # conversion: it is reported and the field is treated the same
            # as any other THOUGHTSPOT expression that is not a single
            # column reference (see the `bare is None` case just below).
            log.add(
                code="TS-FIELD-COLUMN-REF-MALFORMED",
                severity=Severity.ERROR,
                message=(
                    f"expression {ts_expr!r} is not a usable ThoughtSpot column "
                    f"reference ({exc}); it cannot become a table column and is "
                    f"instead carried into the model as a formula, verbatim, "
                    f"which will fail to import until it is fixed"
                ),
                object_ref=object_ref,
            )
            return None
        if bare is None:
            # A THOUGHTSPOT expression that is not a single column reference
            # is a formula -- computed fields are the Model document's
            # concern, not the table's.
            return None
        _table, column = bare
        # The bracket's own column part is the table's *display* name (what
        # a Model column_id must match), not necessarily its warehouse
        # db_column_name -- a physical column is matched by display name
        # only. When the forward direction saw the two differ, it stashes
        # the true warehouse name on the field, witnessed against the
        # display name it was recorded for: trustworthy only when the
        # field still names the same physical column, since a user
        # retargeting the bracket reference to a different column leaves a
        # stash that now names the WRONG column's warehouse name -- one
        # that would otherwise be silently applied to this one.
        field_stash = stash.read_stash(field)
        was_stashed = FIELD_STASH_DB_COLUMN_NAME in field_stash
        stashed_db_column_name = stash.restore(
            field_stash, FIELD_STASH_DB_COLUMN_NAME, None,
            witness=column, witness_key=FIELD_STASH_DB_COLUMN_NAME_WITNESS,
        )
        if isinstance(stashed_db_column_name, str) and stashed_db_column_name:
            return column, stashed_db_column_name
        raw_stashed = field_stash.get(FIELD_STASH_DB_COLUMN_NAME)
        if was_stashed and not (isinstance(raw_stashed, str) and raw_stashed):
            # The stash is unusable, but NOT because the field was
            # retargeted -- the value simply is not a warehouse column name.
            # A hand-written object-form payload gets its scalars typed by
            # the YAML loader, so an unquoted `2024` arrives as an int. The
            # stale message below would tell the user their field had been
            # repointed, which is a wrong diagnosis of a real problem and
            # worse than no message.
            log.add(
                code="TS-FIELD-DB-COLUMN-NAME-MALFORMED",
                severity=Severity.WARNING,
                message=(
                    f"the stashed warehouse column name for this field is "
                    f"{type(raw_stashed).__name__}, not a non-empty string, "
                    f"so it is dropped and db_column_name is set equal to "
                    f"the display name {column!r} instead"
                ),
                object_ref=object_ref,
            )
            return column, column
        if was_stashed:
            log.add(
                code="TS-FIELD-DB-COLUMN-NAME-STALE",
                severity=Severity.WARNING,
                message=(
                    f"a stashed warehouse column name was recorded for a "
                    f"different physical column than this field's current "
                    f"{column!r}; the field was retargeted since the stash "
                    f"was written, so the stash is dropped and "
                    f"db_column_name is set equal to the display name "
                    f"instead, which will name a column the warehouse does "
                    f"not have if the two differ"
                ),
                object_ref=object_ref,
            )
            return column, column
        # No `db_column_name` stashed. For a field this converter itself
        # produced that is a RECORDED FACT, not a guess: the forward direction
        # stashes the key ONLY when the warehouse name differs from the display
        # name, so its absence means they agreed. Reporting it said "assumed"
        # about something the document actually establishes -- and it fired 593
        # times across 30 real models, on the ordinary case, which is precisely
        # how an issue log stops being read.
        #
        # It IS a genuine assumption for a field with no THOUGHTSPOT stash at
        # all -- hand-authored Ossie, or another vendor's -- because nothing
        # there ever recorded the relationship. That case still reports.
        if not stash.read_stash(field):
            log.add(
                code="TS-FIELD-DB-COLUMN-NAME-ASSUMED",
                severity=Severity.WARNING,
                message=(
                    f"field {column!r} carries no ThoughtSpot stash, so no "
                    f"warehouse column name was ever recorded for it; "
                    f"db_column_name is set equal to the display name, which "
                    f"will name a column the warehouse does not have if the two "
                    f"differ"
                ),
                object_ref=object_ref,
            )
        return column, column

    display_name = field.get("label") or field.get("name")
    for entry in dialects:
        identifier = _bare_sql_identifier(entry.get("expression", ""))
        if identifier is None:
            continue
        if not display_name:
            log.add(
                code="TS-FIELD-NO-NAME",
                severity=Severity.WARNING,
                message="field has neither a label nor a name; it cannot become a table column",
                object_ref=object_ref,
            )
            return None
        return display_name, identifier
    return None


def _field_datatype(field: dict, log: IssueLog, *, object_ref: str) -> str:
    """The `db_column_properties.data_type` for one physical field.

    A field with no declared `datatype` still gets one: ThoughtSpot treats
    the whole `db_column_properties` block as compulsory, so an absent value
    is inferred (`datatypes.to_tml(None)`) rather than the key being omitted.
    """
    datatype = field.get("datatype")
    if datatype is not None:
        loss = datatypes.declared_loss(datatype)
        if loss is not None:
            log.add(
                code="TS-FIELD-DATATYPE-DECLARED-LOSS",
                severity=Severity.WARNING,
                message=f"datatype {datatype!r} does not round-trip exactly: {loss}",
                object_ref=object_ref,
            )

    field_stash = stash.read_stash(field)
    was_stashed = FIELD_STASH_DATA_TYPE in field_stash
    # The exact ThoughtSpot spelling a prior TML -> Ossie trip recorded
    # (BOOL vs BOOLEAN, FLOAT vs DOUBLE) wins over a freshly derived one only
    # when the witness -- the Ossie datatype it was recorded against --
    # still matches this field's current `datatype`. A field whose declared
    # type was edited since (Boolean -> String, say) makes the stashed
    # spelling stale: "BOOL" names a warehouse type for the datatype that
    # *was* there, not the one that is there now.
    stashed_spelling = stash.restore(
        field_stash, FIELD_STASH_DATA_TYPE, None,
        witness=datatype, witness_key=FIELD_STASH_DATA_TYPE_WITNESS,
    )
    if isinstance(stashed_spelling, str) and stashed_spelling:
        return stashed_spelling
    if was_stashed:
        log.add(
            code="TS-FIELD-DATA-TYPE-STASH-STALE",
            severity=Severity.WARNING,
            message=(
                f"a warehouse spelling was stashed for a different datatype "
                f"than this field's current {datatype!r}; the field was "
                f"edited since the stash was written, so the stash is "
                f"dropped and the canonical spelling is derived instead"
            ),
            object_ref=object_ref,
        )

    try:
        return datatypes.to_tml(datatype)
    except ValueError:
        log.add(
            code="TS-FIELD-DATATYPE-UNKNOWN",
            severity=Severity.WARNING,
            message=(
                f"datatype {datatype!r} is not a recognised Ossie datatype; "
                f"INT64 is inferred instead"
            ),
            object_ref=object_ref,
        )
        return datatypes.to_tml(None)


def _field_object_ref(field: dict) -> str:
    return f"field:{field.get('label') or field.get('name') or '<unnamed>'}"


def _physical_table_column(field: dict, log: IssueLog) -> dict | None:
    """One Table `columns[]` entry for `field`, or `None` when it is computed.

    `description` is deliberately never copied here. Every field that
    reaches this function is, by construction, also surfaced as a Model
    `columns[]` ATTRIBUTE entry (`_build_field`, which writes the same
    description there) -- a Table-only physical column never becomes a
    `field` at all; it survives verbatim through
    `DATASET_STASH_UNSURFACED_COLUMNS` instead. So the Model entry is the
    only correct home for a Model-surfaced field's description; writing it
    here too would assert something on the Table document its own source
    never carried.
    """
    object_ref = _field_object_ref(field)
    identity = _physical_identity(field, log, object_ref=object_ref)
    if identity is None:
        return None
    name, db_column_name = identity
    return {
        "name": name,
        # Always present, even equal to `name` -- some ThoughtSpot instances
        # reject an import that omits it.
        "db_column_name": db_column_name,
        "db_column_properties": {"data_type": _field_datatype(field, log, object_ref=object_ref)},
    }


def _physical_sql_view_column(field: dict, output_aliases: dict, log: IssueLog) -> dict | None:
    """One SQL View `sql_view_columns[]` entry for `field`, or `None` when it
    is computed.

    `output_aliases` is the dataset's stashed `field name -> sql_output_column`
    map. It wins when present, because a query output alias is not something
    the field's own expression can be relied on to reconstruct; the bare
    identifier `_physical_identity` finds is only a fallback for a
    hand-authored field with no such record.
    """
    object_ref = _field_object_ref(field)
    identity = _physical_identity(field, log, object_ref=object_ref)
    if identity is None:
        return None
    name, fallback_identifier = identity
    sql_output_column = output_aliases.get(field.get("name")) or fallback_identifier
    # `description` is never copied here -- see the matching note on
    # _physical_table_column just above; the same reasoning applies
    # unchanged to a SQL View's own physical column.
    return {
        "name": name,
        "sql_output_column": sql_output_column,
        "db_column_properties": {"data_type": _field_datatype(field, log, object_ref=object_ref)},
    }


def _derive_kind(source: str) -> tuple[str, bool]:
    """`(kind, malformed)` guessed from `source` alone.

    A genuine three-part dotted identifier — quoted parts included, so a
    quoted identifier's own internal whitespace is never mistaken for a
    query — reads as a table reference. Failing that, whitespace anywhere
    else in `source` reads as a query: a real `db.schema.table` reference
    never contains any outside a quoted part, and a real SQL query always
    does. Anything else is neither shape clearly enough to guess, so it is
    reported malformed and a table is still produced -- `_source_parts` is
    what actually raises the issue for it, so the same root cause is never
    reported twice.
    """
    parts = _split_three_part_identifier(source)
    if parts is not None and len(parts) == 3 and all(parts):
        return "table", False
    if _WHITESPACE_RE.search(source):
        return "sql_view", False
    return "table", True


def _decide_kind(dataset: dict, payload: dict, log: IssueLog, *, object_ref: str) -> str:
    """Whether `dataset` becomes a `table:` or `sql_view:` document.

    A stashed `tml_object` (written whenever this dataset came from a prior
    TML -> Ossie trip) is authoritative -- it also determines which shape
    `unsurfaced_columns` was captured in, so trusting it keeps that list
    valid -- but only when its witness (the `source` it was stashed
    alongside) still matches this dataset's CURRENT `source`. A user who
    rewrites `source` from a table reference to a query (or back) since the
    stash was written leaves a `tml_object` that now describes the wrong
    shape; using it anyway would misread `source` under the old rules (a
    query parsed as db/schema/table, or vice versa). A hand-authored dataset
    has no stash at all, and falls through to `_derive_kind` either way.
    """
    source = _dataset_source(dataset)
    was_stashed = DATASET_STASH_TML_OBJECT in payload
    stashed_kind = stash.restore(
        payload, DATASET_STASH_TML_OBJECT, None,
        witness=source, witness_key=DATASET_STASH_TML_OBJECT_WITNESS,
    )
    if stashed_kind in ("table", "sql_view"):
        return stashed_kind
    if was_stashed:
        log.add(
            code="TS-DATASET-TML-OBJECT-STALE",
            severity=Severity.WARNING,
            message=(
                "a stashed document kind (table/sql_view) no longer matches "
                "this dataset's current source; the source was rewritten "
                "since the stash was written, so the stash is dropped and "
                "the kind is re-derived from the current source instead"
            ),
            object_ref=object_ref,
        )
    kind, _malformed = _derive_kind(source)
    return kind


def _source_parts(dataset: dict, payload: dict, log: IssueLog, *, object_ref: str) -> tuple[str, str, str]:
    """`(db, schema, db_table)` for a Table document.

    A stashed `source_parts` entry is used only when it still reconstructs
    the dataset's current `source` exactly -- the dataset may have been
    hand-edited since the stash was written, and a plain split of the live
    `source` is the correct behaviour once that has happened, not a stale
    three-way split nobody asked for any more.
    """
    source = _dataset_source(dataset)
    stashed = payload.get(DATASET_STASH_SOURCE_PARTS)
    if isinstance(stashed, dict):
        db, schema, db_table = (
            stashed.get(DATASET_STASH_SOURCE_PARTS_DB, ""),
            stashed.get(DATASET_STASH_SOURCE_PARTS_SCHEMA, ""),
            stashed.get(DATASET_STASH_SOURCE_PARTS_DB_TABLE, ""),
        )
        if not all(isinstance(part, str) for part in (db, schema, db_table)):
            # Not stale -- malformed. A hand-written object-form payload gets
            # its scalars typed by the YAML loader, so an unquoted schema
            # named `2024` arrives as an int and `".".join` below raises a
            # bare TypeError the CLI does not catch. Reported under its own
            # code rather than the stale one, because "the dataset was edited
            # since the stash was written" is a different thing to tell a
            # user than "this payload is not the shape we wrote".
            log.add(
                code="TS-DATASET-SOURCE-PARTS-MALFORMED",
                severity=Severity.WARNING,
                message=(
                    "the stashed source_parts are not all strings, so they "
                    "cannot name a db/schema/table; the source is re-split "
                    "instead"
                ),
                object_ref=object_ref,
            )
        elif ".".join((db, schema, db_table)) == source:
            return db, schema, db_table
        else:
            log.add(
                code="TS-DATASET-SOURCE-PARTS-STALE",
                severity=Severity.WARNING,
                message=(
                    "the stashed source_parts no longer reconstruct this "
                    "dataset's current source; the source is re-split instead"
                ),
                object_ref=object_ref,
            )

    parts = _split_three_part_identifier(source)
    if parts is not None and len(parts) == 3 and all(parts):
        return parts[0], parts[1], parts[2]

    log.add(
        code="TS-DATASET-SOURCE-MALFORMED",
        severity=Severity.WARNING,
        message=(
            f"source {source!r} does not split into three non-empty db/schema/table "
            f"parts; it is kept verbatim as db_table with db and schema left blank"
        ),
        object_ref=object_ref,
    )
    return "", "", source


def _connection_name(
    payload: dict, connection_name: str | None, log: IssueLog, *, object_ref: str
) -> str | None:
    name = payload.get(DATASET_STASH_CONNECTION_NAME) or connection_name
    if name:
        return name
    log.add(
        code="TS-DATASET-CONNECTION-MISSING",
        severity=Severity.WARNING,
        message=(
            "no connection name is available for this table -- none was stashed "
            "and none was supplied by the caller; the connection is omitted from "
            "the document and the import will fail until one is added"
        ),
        object_ref=object_ref,
        remedy="Set the Table document's connection.name to a valid Connection display name before import.",
    )
    return None


def _table_name(dataset: dict, payload: dict) -> str:
    return (
        payload.get(STASH_TML_NAME)
        or payload.get(DATASET_STASH_TABLE_NAME)
        or dataset.get("name")
        or "<unnamed>"
    )


def _shared_body(dataset: dict, payload: dict, connection: str | None) -> dict:
    body: dict = {}
    if connection:
        body["connection"] = {"name": connection}
    description = dataset.get("description")
    if description:
        body["description"] = description
    table_properties = payload.get(DATASET_STASH_TABLE_PROPERTIES)
    if table_properties:
        body["properties"] = table_properties
    return body


def _unsurfaced_columns_still_unsurfaced(
    unsurfaced: list[dict] | None, live_column_names: set[str]
) -> list[dict]:
    """`unsurfaced` (the verbatim DATASET_STASH_UNSURFACED_COLUMNS entries),
    with any entry now covered by a live field dropped.

    DATASET_STASH_UNSURFACED_COLUMNS is INFORMATION_ONLY in its per-entry
    *content* -- a physical column's own db_column_name/data_type has no
    Ossie counterpart to check it against -- but its *membership* is a
    different question with a different answer: whether a given entry is
    still unsurfaced is exactly the complement of what the live document's
    fields now cover, and that complement can change. A field added (or
    retargeted onto) a column that was unsurfaced when the stash was
    written makes that column surfaced now; blindly re-appending it here
    would emit it a second time under the field-derived entry's own name --
    a duplicate Table/SQL-View column name, which does not import. Filtering
    here is silent by design: nothing was lost (the column is still present,
    once, under the live field's own build), so there is nothing to name in
    an issue -- see STASH_KEYS_WITH_DERIVABLE_MEMBERSHIP for why this is a
    distinct question from the value-classification table above it.
    """
    if not unsurfaced:
        return []
    return [c for c in unsurfaced if c.get("name") not in live_column_names]


def _build_table_body(
    dataset: dict, payload: dict, connection: str | None, log: IssueLog, *, object_ref: str
) -> dict:
    db, schema, db_table = _source_parts(dataset, payload, log, object_ref=object_ref)
    body: dict = {"name": _table_name(dataset, payload), "db": db, "schema": schema, "db_table": db_table}
    body.update(_shared_body(dataset, payload, connection))

    columns: list[dict] = []
    for field in dataset.get("fields") or []:
        column = _physical_table_column(field, log)
        if column is not None:
            _merge_physical_column(columns, column, log, object_ref=object_ref)
    unsurfaced = payload.get(DATASET_STASH_UNSURFACED_COLUMNS)
    columns.extend(
        _unsurfaced_columns_still_unsurfaced(unsurfaced, {c["name"] for c in columns})
    )
    body["columns"] = columns
    return body


def _merge_physical_column(
    columns: list[dict], column: dict, log: IssueLog, *, object_ref: str,
    authoritative: dict[str, set] | None = None,
) -> None:
    """Append `column`, or fold it into the entry already naming that column.

    One warehouse column surfaced by TWO Ossie fields -- the same date shown as
    "Order Date" and, with a format pattern, as "Order Day" -- is ordinary
    modelling, but it is still ONE physical column. Appending per field emitted
    a duplicate entry, and for a SQL View it was worse: the two entries
    disagreed about `sql_output_column`, because only one field carried the
    stashed alias and the other had its alias guessed from a display name. The
    guessed one lowercased it, so it bound to nothing on a case-sensitive
    warehouse.

    Where both carry the same key, the first wins and nothing is reported --
    they are the same column. Where they genuinely disagree the difference is
    reported rather than resolved by position.
    """
    name = column.get("name")
    existing = next((c for c in columns if c.get("name") == name), None)
    if existing is None:
        columns.append(column)
        return
    trusted = authoritative or {}
    for key, value in column.items():
        if key not in existing or existing[key] == value:
            existing.setdefault(key, value)
            continue
        # A value the SOURCE document recorded beats one this converter
        # guessed. Without this, "first wins" handed a SQL View the alias
        # derived from a display name (`d`) over the stashed one (`D`) --
        # lowercased, and so bound to nothing on a case-sensitive warehouse.
        if value in trusted.get(key, ()) and existing[key] not in trusted.get(key, ()):
            existing[key] = value
            continue
        if existing[key] in trusted.get(key, ()):
            continue
        log.add(
            code="TS-DATASET-COLUMN-DISAGREEMENT",
            severity=Severity.WARNING,
            message=(
                f"two fields surface warehouse column {name!r} but disagree on "
                f"{key!r} ({existing[key]!r} vs {value!r}); the first is emitted"
            ),
            object_ref=object_ref,
        )


def _build_sql_view_body(
    dataset: dict, payload: dict, connection: str | None, log: IssueLog, *, object_ref: str
) -> dict:
    body: dict = {"name": _table_name(dataset, payload), "sql_query": _dataset_source(dataset)}
    body.update(_shared_body(dataset, payload, connection))

    output_aliases = payload.get(DATASET_STASH_SQL_OUTPUT_COLUMNS) or {}
    columns: list[dict] = []
    for field in dataset.get("fields") or []:
        column = _physical_sql_view_column(field, output_aliases, log)
        if column is not None:
            _merge_physical_column(
                columns, column, log, object_ref=object_ref,
                authoritative={"sql_output_column": set(output_aliases.values())},
            )
    unsurfaced = payload.get(DATASET_STASH_UNSURFACED_COLUMNS)
    columns.extend(
        _unsurfaced_columns_still_unsurfaced(unsurfaced, {c["name"] for c in columns})
    )
    body["sql_view_columns"] = columns
    return body


def _pre_aggregated_source_measure(metric: dict) -> str | None:
    """The source measure a metric composes with `AGG(source.measure)`, or
    `None` when it is any other expression.

    Core-spec Metric Scoping rule 7: a dataset-scoped metric MAY evaluate a
    measure of its `source` this way when the `source` is a measure
    relation, and the argument MUST be a single `source.measure` reference.
    Rule 9 adds that the document does not say which source columns are
    measures, so the call itself is the author's assertion and the only
    thing to check is its form.

    A composite such as `AGG(source.total_revenue) / COUNT(DISTINCT id)` is
    legal Ossie and is deliberately NOT matched here: ThoughtSpot carries a
    pre-aggregated measure as a COLUMN, and a composite is not one.
    """
    for entry in portable_expression_entries(metric.get("expression")):
        column = _agg_source_column(entry.get("expression"))
        if column is not None:
            return column
    return None


def _agg_source_column(expression: Any) -> str | None:
    """`x` when `expression` is exactly `AGG(source.x)`, else `None`."""
    call = formula.split_call((expression or "").strip() if isinstance(expression, str) else "")
    if call is None:
        return None
    name, args = call
    if name.upper() != "AGG" or len(args) != 1:
        return None
    qualifier, _, column = args[0].strip().partition(".")
    if qualifier.casefold() == _SOURCE_QUALIFIER and column:
        return column
    return None


def _portable_says_agg_source(metric: dict, column: str) -> bool:
    """Whether the metric's portable expression is itself `AGG(source.column)`.

    `_pre_aggregated_source_measure` reads every dialect entry, so a
    vendor-only `AGG(source.x)` beside a portable `SUM(amount)` still makes a
    pre-aggregated column. `AGG(dataset.metric)` means the portable
    expression, so it reads that column only when every portable entry agrees.
    """
    portable = [
        e for e in portable_expression_entries(metric.get("expression"))
        if e.get("dialect") in PORTABLE_DIALECTS_ACCEPTED
    ]
    return bool(portable) and all(
        _agg_source_column(e.get("expression")) == column for e in portable
    )


def _is_pre_aggregated(column: dict) -> bool:
    """Whether a built physical column is a pre-aggregated measure column.

    `properties` is restored verbatim from a stashed `unsurfaced_columns[]`
    entry, so in a hand-edited document it can be a string or a list. Both
    readers of this flag went through `column.get("properties") or {}`,
    which raises `AttributeError` on either and takes the whole document
    down. One spelling, in one place, so the guard cannot go missing from
    one of them again.
    """
    properties = column.get("properties")
    return bool(
        isinstance(properties, dict)
        and properties.get("is_pre_aggregated_measure")
    )


def _pre_aggregated_data_type(metric: dict) -> tuple[str | None, str | None]:
    """The TML `data_type` for this metric's pre-aggregated measure column.

    Returns `(data_type, None)` when the metric's own `datatype` resolves,
    and `(None, reason)` when it does not -- `"absent"` or `"unknown"`.

    The metric's own `datatype` is the only place the document states the
    measure's type, so it is the only thing that may decide it. A sibling
    metric AGGing the same measure must never supply it: that is how a
    metric declaring `Double` ended up with a column typed INT64 from a
    sibling's `Integer`, which is the exact failure
    `_mint_pre_aggregated_measures`'s docstring exists to prevent.
    """
    datatype = metric.get("datatype")
    if datatype is None:
        return None, "absent"
    try:
        return datatypes.to_tml(datatype), None
    except ValueError:
        return None, "unknown"


def _mint_pre_aggregated_measures(
    dataset: dict, body: dict, kind: str, log: IssueLog, *, object_ref: str,
) -> None:
    """Add a table column for every measure this dataset's metrics compose
    with `AGG(source.x)`.

    A source measure is NOT a field. "A field is never a measure"
    (core-spec, Datasets), so the measure a metric AGGs has no field
    declaring it and no column was built for it. One is added here.

    The datatype comes from the metric's own `datatype`, which is the only
    place the document states it. A metric that declares none is left alone
    and refused where it is built: nothing here invents a type, because a
    column silently typed INT64 over a DECIMAL measure is the failure this
    converter exists to prevent.

    ThoughtSpot carries such a column with four properties, verified against
    a live Semantic-View-backed Table. Without
    `is_pre_aggregated_measure` a newer build plans the column as an
    ATTRIBUTE and refuses `AGG()` on it outright -- which is what makes
    ThoughtSpot a conforming consumer of Metric Scoping rule 9, rather than
    one that quietly substitutes an ordinary aggregate.
    """
    columns = body.get(_column_key_for(kind))
    if columns is None:
        return
    existing = {
        (column.get("db_column_name")
         or column.get("sql_output_column")
         or column.get("name"))
        for column in columns
    }
    for metric in dataset.get("metrics") or []:
        source_measure = _pre_aggregated_source_measure(metric)
        if source_measure is None or source_measure in existing:
            # Already a column means a field declares it, which the spec
            # forbids for a measure. Refused where the metric is built; not
            # silently overwritten here.
            continue
        data_type, _reason = _pre_aggregated_data_type(metric)
        if data_type is None:
            # Nothing here invents a type, and nothing here reports: the
            # refusal belongs where the metric is built, which decides it
            # from the metric's own datatype rather than from whether a
            # column happens to exist. Skipping quietly keeps the two in
            # step whichever order the metrics are declared in.
            continue
        column = {
            "name": source_measure,
            "properties": {
                "column_type": "MEASURE",
                "aggregation": "AGGREGATE",
                "index_type": "DONT_INDEX",
                "is_pre_aggregated_measure": True,
            },
            "db_column_properties": {"data_type": data_type},
        }
        if kind == "sql_view":
            column["sql_output_column"] = source_measure
        else:
            column["db_column_name"] = source_measure
        columns.append(column)
        existing.add(source_measure)


def _pre_aggregated_measure_columns(
    table_doc_by_prefix: dict[str, TmlDocument | None],
) -> dict[str, str]:
    """`"dataset.source_measure" -> display name`, for columns actually
    carrying `is_pre_aggregated_measure`.

    Narrower than `_build_source_column_index` on purpose. A model column
    at `aggregation: AGGREGATE` must sit on a table column that is AGGREGATE
    too, so the model side asks this rather than the general source index,
    and refuses when the answer is no.
    """
    index: dict[str, str] = {}
    for prefix, table_doc in table_doc_by_prefix.items():
        if table_doc is None or not prefix:
            continue
        for column in _physical_columns_of(table_doc):
            if not _is_pre_aggregated(column):
                continue
            display_name = column.get("name")
            source_name = (
                column.get("db_column_name")
                or column.get("sql_output_column")
                or display_name
            )
            if display_name and source_name:
                index[f"{prefix}.{source_name}"] = display_name
    return index


def build_table(dataset: dict, log: IssueLog, *, connection_name: str | None = None) -> TmlDocument:
    """One Ossie dataset -> one ThoughtSpot `table:`/`sql_view:` TML document.

    `connection_name` is the fallback used when the dataset carries no
    stashed `connection_name` of its own -- Ossie has no connection concept,
    so a hand-authored dataset has nowhere else to record which warehouse
    Connection the table belongs to. When neither is available the
    connection is omitted and an issue names the gap, rather than a
    connection name being invented.

    A `source` that is a query becomes a `sql_view:` document, its columns
    under `sql_view_columns[]`; anything that at least looks like a
    `db.schema.table` reference becomes a `table:` document. Only a field
    whose own expression is a single physical column reference becomes a
    column here -- a computed field has no single warehouse column to name,
    and is left for the Model document to turn into a formula instead.
    """
    name = dataset.get("name") or "<unnamed>"
    object_ref = f"dataset:{name}"
    payload = stash.read_stash(dataset)
    connection = _connection_name(payload, connection_name, log, object_ref=object_ref)

    if dataset.get("ai_context"):
        # Neither a Table nor a SQL View document has any synonym or
        # instruction field at all -- there is nowhere in TML for this to
        # go, in either direction, so the loss is unconditional rather than
        # a fallback that might be avoided with more information.
        log.add(
            code="TS-DATASET-AI-CONTEXT-UNSUPPORTED",
            severity=Severity.WARNING,
            message=(
                "dataset ai_context has no home in a Table or SQL View "
                "document; it is not carried into the table"
            ),
            object_ref=object_ref,
        )

    if _decide_kind(dataset, payload, log, object_ref=object_ref) == "sql_view":
        body = _build_sql_view_body(dataset, payload, connection, log, object_ref=object_ref)
        _mint_pre_aggregated_measures(dataset, body, "sql_view", log, object_ref=object_ref)
        return TmlDocument(kind="sql_view", body=body, guid=None)

    body = _build_table_body(dataset, payload, connection, log, object_ref=object_ref)
    _mint_pre_aggregated_measures(dataset, body, "table", log, object_ref=object_ref)
    return TmlDocument(kind="table", body=body, guid=None)


# ---------------------------------------------------------------------------
# build_model: the Model TML document.
#
# Everything below builds `model:` from one Ossie semantic model -- the
# document root -- plus the Table/SQL-View documents `build_table` produced for its
# datasets. Order of business: name/description/ai_context, then a resolver
# any computed field or metric's portable (ANSI_SQL) expression needs
# (`resolve_field`, built once from every dataset's physical fields), then
# fields and metrics (which allocate model-wide unique display names),
# then unattributed formulas, then relationships/unrepresentable
# joins folded into each dataset's inline `joins[]`, then model-scope stash.
# ---------------------------------------------------------------------------


class _DisplayNameAllocator:
    """Assigns unique TML display names across `columns[]` and `formulas[]`
    combined, preserving each candidate's own text exactly whenever
    it is not colliding with one already assigned.

    `identifiers.Allocator` is not reused directly here: it folds every
    candidate to a normalised (lowercase, underscore-joined) identifier even
    on its very first use, which is correct for an *Ossie* identifier
    (TML -> Ossie's own `field.name`) but wrong for a TML display name --
    `Ossie -> TML` must use a field's `label` (or a metric's own `name`, when
    there is no `label`) verbatim in the ordinary, non-colliding case.

    The fold is a plain CASEFOLD, not `identifiers.normalise`. What is being
    allocated here is a ThoughtSpot display name, so the question is which
    names ThoughtSpot considers the same -- and it is only case that it
    ignores. Folding punctuation and non-ASCII as well, which is Ossie's
    identifier rule, invented collisions between names that are perfectly
    distinct in ThoughtSpot: `Order Amount` and `Order-Amount` both folded to
    `order_amount`, as did `Cafe` and `Cafe\u0301`, and any two non-Latin names
    whose only ASCII residue matched -- so one of each pair was renamed, with
    an issue asserting a uniqueness requirement that does not exist. Borrowing
    the other side's rule to make this side's decision is the mistake; the
    suffix is still appended to the ORIGINAL text, never the folded one.
    """

    def __init__(self) -> None:
        self._taken: set[str] = set()

    def allocate(self, display_name: str, log: IssueLog, *, object_ref: str) -> str:
        fold_base = display_name.strip().casefold() or "field"
        fold, candidate, suffix = fold_base, display_name, 1
        while fold in self._taken:
            suffix += 1
            candidate = f"{display_name}_{suffix}"
            fold = f"{fold_base}_{suffix}"
        self._taken.add(fold)
        if candidate != display_name:
            # The rename is correct -- uniqueness is required -- but
            # it changes text the user chose and will see in the product, and
            # silence here is exactly the kind of quiet difference this
            # package otherwise always reports.
            log.add(
                code="TS-MODEL-DISPLAY-NAME-COLLISION",
                severity=Severity.WARNING,
                message=(
                    f"display name {display_name!r} collides with one already "
                    f"assigned in this model; it is emitted as {candidate!r} "
                    f"instead to satisfy ThoughtSpot's uniqueness requirement"
                ),
                object_ref=object_ref,
            )
        return candidate


def _normalise_or_self(text: str) -> str:
    """`identifiers.normalise(text)`, or `text` itself when it has no ASCII
    alphanumerics for `normalise` to fold onto.

    Shared with `_formula_id_from` and `_rewrite_formula_references`, so the
    id-minting side and the reference-matching side cannot drift onto two
    different rules. NOT shared with `_DisplayNameAllocator`, which folds on a
    plain `display_name.strip().casefold()` and never calls `normalise` at all --
    a deliberately narrower rule, because normalising made this converter invent
    collisions between names ThoughtSpot treats as distinct ("Net Amount" and
    "Net-Amount" both normalise to `net_amount`; ThoughtSpot keeps them apart).
    The two folds genuinely differ and are meant to."""
    try:
        return identifiers.normalise(text)
    except ValueError:
        return text


#: `_resolve_name_collision` appends `_2`, `_3`, ... to the later of two display
#: names that fold to one identifier, and it does so after the exact display name
#: has already been stashed. The witness below therefore has to accept the fold
#: plus one such suffix, or every collided column reports its own suffix as a
#: rename and comes back under the generated identifier.
_COLLISION_SUFFIX_RE = re.compile(r"^(?P<base>.+)_(?P<suffix>[2-9]|[1-9][0-9]+)$")


def _fold_matches_identifier(fold: str, live_identifier: str) -> bool:
    """Whether `fold` is this object's identifier -- ours or the modeller's.

    Equal, as the plain witness requires; or equal to the identifier with one
    `_N` collision suffix removed, because that suffix is this converter's own
    doing and not a rename.

    What cannot be told apart is a modeller who renamed the Ossie identifier to
    exactly `<fold>_<N>` themselves: that reads as our suffix, and the stashed
    display name is restored. Restoring is the better error -- renaming a column
    nobody asked to rename changes what users see and what the model's saved
    questions reference, while a missed rename only keeps a name that was already
    reported as a collision on the forward trip.
    """
    if fold == live_identifier:
        return True
    match = _COLLISION_SUFFIX_RE.match(live_identifier)
    return match is not None and match.group("base") == fold


def _restore_tml_name(
    payload: dict, live_identifier: str, log: IssueLog, *, object_ref: str
) -> str:
    """The witness check for STASH_TML_NAME (metric and model scope): the exact ThoughtSpot
    display name a prior TML -> Ossie trip stashed when identifier normalisation
    changed it, restored only when it is still current.

    Self-verifying rather than a separately stored witness (the same shape
    `_source_parts` already uses for DATASET_STASH_SOURCE_PARTS): the
    stashed name's own normalised form IS the check, since that is exactly
    the fold the forward direction applied to produce `live_identifier` in
    the first place. If they still agree, nobody has renamed the Ossie
    identifier since the stash was written, and the exact display name is
    restored; if they disagree, the identifier was renamed and the stash
    describes a name that no longer belongs to this object, so it is
    dropped and the live identifier is used instead.

    "Still agree" counts a `_N` collision suffix this converter added after the
    stash was written, which `_fold_matches_identifier` spells out; without it a
    collided column was declared stale, lost its display name, and the reported
    reason -- that it was renamed -- was false.
    """
    stashed = payload.get(STASH_TML_NAME)
    if not isinstance(stashed, str) or not stashed:
        return live_identifier
    if _fold_matches_identifier(_normalise_or_self(stashed), live_identifier):
        return stashed
    log.add(
        code="TS-STASH-TML-NAME-STALE",
        severity=Severity.WARNING,
        message=(
            f"a stashed display name {stashed!r} no longer matches this "
            f"object's current identifier {live_identifier!r}; it was "
            f"renamed since the stash was written, so the stashed name is "
            f"dropped and the current identifier is used instead"
        ),
        object_ref=object_ref,
    )
    return live_identifier


def _formula_id_from(display_name: str) -> str:
    """`formulas[].id` for a formula surfaced under `display_name`.

    Real ThoughtSpot display names carry spaces and mixed case
    (``"Net Amount"``); ids do not (``formula_net_amount``). Deriving the id
    from the *normalised* form of the display name rather than embedding the
    display name verbatim is what lets a THOUGHTSPOT-verbatim cross-reference
    elsewhere in the model (`[formula_net_amount]`) resolve
    against a formula this converter itself is generating: the reference was
    written against ThoughtSpot's own slug-shaped id convention, and a
    verbatim, unnormalised id (``formula_Net Amount``) would silently break
    it while still importing (a stray space in an id is otherwise legal).
    Calls `_normalise_or_self` rather than repeating its try/except, so the
    id-minting side and `_rewrite_formula_references`'s reference-matching
    side cannot independently drift onto two different fold rules.
    """
    return f"{formula.FORMULA_REFERENCE_PREFIX}{_normalise_or_self(display_name)}"


#: TML aggregation enum value -> the catalog `spec_name` whose DIRECT template
#: is ThoughtSpot's own native rendering of it. Mirrors tml_to_ossie.py's own
#: `_AGGREGATION_CATALOG_SPEC` (kept local rather than imported across modules
#: for a private name) -- both derive `_CALL_NAME_TO_AGGREGATION` below from
#: the same catalog rows, so "what native call names an aggregate" cannot
#: silently drift between the read and write directions.
_METRIC_AGGREGATION_CATALOG_SPEC = {
    "SUM": "SUM(expr)", "COUNT": "COUNT(expr)", "AVERAGE": "AVG(expr)",
    "MIN": "MIN(expr)", "MAX": "MAX(expr)", "COUNT_DISTINCT": "COUNT(DISTINCT expr)",
    "STD_DEVIATION": "STDDEV(expr)", "VARIANCE": "VARIANCE(expr)",
}

#: The inverse: ThoughtSpot's own native aggregate call name (as rendered by
#: `emit_direct`) -> the TML `aggregation` enum value it corresponds to.
#: Derived, not hand-typed, for the same reason tml_to_ossie.py derives
#: `_AGGREGATE_CALL_NAMES` from the catalog rather than listing native names
#: by hand.
_CALL_NAME_TO_AGGREGATION: dict[str, str] = {
    formula.split_call(emit_direct(CATALOG[_spec], ["x"]))[0].lower(): _agg
    for _agg, _spec in _METRIC_AGGREGATION_CATALOG_SPEC.items()
}


def _outer_aggregation_of(ts_expr: str) -> str | None:
    """The TML `aggregation` enum value matching `ts_expr`'s own outer call,
    or `None` when there is no outer call or it is not a recognised native
    aggregate.

    Used two ways: to decompose a `scalar_formula_plus_aggregation`-shaped
    metric's composed expression back into its scalar inner expression plus
    the aggregation that wraps it, and — for every other shape — to set the
    surfacing column's `aggregation` as the documented convention the worked
    shape shows (inert at query time when the formula's own expr already
    aggregates, but present on real ThoughtSpot-authored documents).
    """
    call = formula.split_call(ts_expr)
    if call is None:
        return None
    name, args = call
    if len(args) != 1:
        return None
    return _CALL_NAME_TO_AGGREGATION.get(name.lower())


def _decompose_scalar_aggregate(ts_expr: str) -> tuple[str, str] | None:
    """`(aggregation, inner scalar expr)` for a composed aggregate call, or
    `None` when `ts_expr`'s outer call is not a recognised native aggregate
    over a single argument.

    The scalar-formula-plus-aggregation pattern (`scalar_formula_plus_aggregation`): the Ossie metric's
    THOUGHTSPOT-dialect entry already holds the *composed* text (e.g.
    ``average ( [A::x] - [A::y] )``, built by tml_to_ossie's own
    `_compose_aggregate_entries`) — this is the inverse, recovering the bare
    scalar `[A::x] - [A::y]` and the `AVERAGE` that wraps it.
    """
    call = formula.split_call(ts_expr)
    if call is None:
        return None
    name, args = call
    if len(args) != 1:
        return None
    aggregation = _CALL_NAME_TO_AGGREGATION.get(name.lower())
    if aggregation is None:
        return None
    return aggregation, args[0]


def _maybe_block_scalar(expr: str) -> str:
    """Wrap `expr` for `>-` emission whenever it contains a brace,
    otherwise return it untouched."""
    if "{" in expr or "}" in expr:
        return block_scalar(expr)
    return expr


def _rewrite_formula_references(
    expr: str,
    formula_id_by_normalised_name: dict[str, str],
    emitted_formula_ids: frozenset[str],
    log: IssueLog,
    *,
    object_ref: str,
) -> str:
    """Rewrite every bare `[formula_X]` cross-reference in `expr` to the id
    this build actually assigned the referenced formula.

    `_formula_id_from` regenerates every formula's id from the *normalised*
    form of its own display name -- real ThoughtSpot ids are slug-shaped,
    display names are not. A cross-reference embedded in a verbatim
    THOUGHTSPOT-dialect expression was written against the *source*
    document's own id text, which need not match the id this build just
    minted for the same formula (the source id could use different casing,
    punctuation, or spacing than this converter's own convention) -- and
    ThoughtSpot does not fail an unresolvable bracket reference at parse
    time, it parses it as search tokens instead, so a stale reference is a
    guaranteed import failure discovered only later, not a warning.

    `formula_id_by_normalised_name` must be keyed by `_normalise_or_self`
    applied to each formula's own final display name -- the exact same fold
    `_formula_id_from` uses to mint the id in the first place, passed in by
    the caller rather than recomputed here, so the two can never
    independently drift the way two separately-typed normalisation steps
    could (this package just finished centralising stash-key spellings for
    the identical reason).

    A reference matching nothing being built in this model is left in the
    text untouched -- there is nothing safe to substitute -- and logged as
    an ERROR: the emitted document will fail to import on this reference
    until it is fixed, and that has to be visible, not silently shipped.
    """
    out: list[str] = []
    cursor = 0
    for start, end, body in formula._bracketed_spans(expr):
        if "::" in body or not formula.is_formula_reference(body):
            continue
        referenced_name = body[len(formula.FORMULA_REFERENCE_PREFIX):]
        # An exact match against an id this build actually emits is already
        # correct and must win: falling through to the name map is what
        # rebound a reference to a different formula whose display name
        # happened to normalise to the referenced id's tail.
        if body in emitted_formula_ids:
            continue
        target_id = formula_id_by_normalised_name.get(_normalise_or_self(referenced_name))
        out.append(expr[cursor:start])
        if target_id is None:
            log.add(
                code="TS-MODEL-FORMULA-REFERENCE-UNRESOLVED",
                severity=Severity.ERROR,
                message=(
                    f"expression references {body!r}, which does not match any "
                    f"formula this model emits; the reference is left as written "
                    f"and the resulting document will fail to import (ThoughtSpot "
                    f"parses an unresolvable bracket reference as search tokens, "
                    f"not a parse error) until it is fixed"
                ),
                object_ref=object_ref,
            )
            out.append(expr[start:end])
        else:
            out.append(f"[{target_id}]")
        cursor = end
    out.append(expr[cursor:])
    return "".join(out)


# Portable references are one or two SQL identifiers. Their meaning is supplied
# by the enclosing field/metric scope; native ThoughtSpot text bypasses this path.
_SQL_IDENTIFIER = r'(?:[A-Za-z_][A-Za-z0-9_]*|"(?:[^"\n]|"")+")'
_SQL_REFERENCE_RE = re.compile(
    rf"^\s*({_SQL_IDENTIFIER})(?:\s*\.\s*({_SQL_IDENTIFIER}))?\s*$"
)
_ReferenceResolver = Callable[[tuple[str, ...]], str | None]


def _declared_name(obj: dict) -> str | None:
    """`obj["name"]` when it is a non-empty string, else `None`.

    The schema requires a name on every dataset and field, and every Table
    column has one. A hand-edited document, or an `unsurfaced_columns` entry
    restored verbatim from the stash, can still lack it. Such an object cannot
    be referenced by name, so it is left out of reference resolution rather
    than aborting the whole conversion.
    """
    name = obj.get("name")
    return name if isinstance(name, str) and name else None


def _identifier_matches(written: str, actual: str) -> bool:
    actual_key = (
        actual.upper() if _PLAIN_IDENTIFIER_SEGMENT_RE.fullmatch(actual) else actual
    )
    written_key = (
        _bare_sql_identifier(written) if written.startswith('"') else written.upper()
    )
    return written_key == actual_key


def _scoped_reference_resolver(
    dataset: dict | None,
    field_bindings: dict[tuple[str, str], str],
    table_doc: TmlDocument | None = None,
    *,
    field_expression: bool = False,
    on_undeclared_source_column: Callable[[str], None] | None = None,
) -> _ReferenceResolver:
    """Resolve source-first field inputs and emitted metric operands."""
    # The same prefix `build_model` gives the dataset's Table and its columns.
    dataset_prefix = (dataset.get("name") or "<unnamed>") if dataset is not None else None

    def physical_name(column: dict) -> str | None:
        name = (
            column.get("db_column_name")
            or column.get("sql_output_column")
            or column.get("name")
        )
        return name if isinstance(name, str) else None

    def source_matches(written: str) -> list[dict]:
        # Physical warehouse names retain their exact spelling; unlike declared
        # Ossie field identifiers they must not be normalized before a quoted read.
        def matches_source(actual: str) -> bool:
            if written.startswith('"'):
                return _bare_sql_identifier(written) == actual
            return written.casefold() == actual.casefold()

        return [
            column
            for column in _physical_columns_of(table_doc)
            # A column without a name cannot be referenced (`_declared_name`).
            if _declared_name(column) is not None
            and not _is_pre_aggregated(column)
            and (actual := physical_name(column)) is not None
            and matches_source(actual)
        ]
    def source_column(written: str) -> str | None:
        matches = source_matches(written)
        physical_names = {physical_name(column) for column in matches}
        # Two exposed aliases of the same physical column are interchangeable.
        # Different exact warehouse names matched by an unquoted read are not.
        if len(physical_names) != 1:
            return None
        return identifiers.format_column_ref(dataset_prefix, matches[0]["name"])

    def resolve(parts: tuple[str, ...]) -> str | None:
        if field_expression:
            # Keep main's source-first lookup and legacy declared-field fallback.
            if len(parts) == 1:
                physical = source_column(parts[0])
                if physical is not None:
                    return physical
                if source_matches(parts[0]):
                    return None  # An ambiguous source read must not become a field read.
            elif len(parts) == 2:
                candidates = [value for (owner, name), value in field_bindings.items()
                              if _identifier_matches(parts[0], owner)
                              and _identifier_matches(parts[1], name)]
                return candidates[0] if len(candidates) == 1 else None
        if dataset is not None:
            if len(parts) == 2:
                # The reserved source namespace is unavailable when a local field
                # is named source (core-spec, Metric Scoping rule 3).
                if _identifier_matches(parts[0], "source") and not any(
                    (_declared_name(f) or "").casefold() == "source"
                    for f in dataset.get("fields") or []
                ):
                    reference = source_column(parts[1])
                    # Several case-variant columns matching an unquoted read
                    # are declared, just ambiguous: only a read that matches
                    # nothing is undeclared.
                    if (
                        reference is None
                        and on_undeclared_source_column is not None
                        and not source_matches(parts[1])
                    ):
                        # `_bare_sql_identifier` rejects names over 128
                        # characters, which `_SQL_IDENTIFIER` still accepts.
                        on_undeclared_source_column(
                            _bare_sql_identifier(parts[1]) or parts[1]
                        )
                    return reference
                return None
            candidates = [
                value
                for (owner, name), value in field_bindings.items()
                if owner == dataset_prefix and _identifier_matches(parts[0], name)
            ]
        else:
            if len(parts) != 2:
                return None
            candidates = [
                value
                for (owner, name), value in field_bindings.items()
                if _identifier_matches(parts[0], owner)
                and _identifier_matches(parts[1], name)
            ]
        return candidates[0] if len(candidates) == 1 else None

    return resolve


def _match_ansi_call(name: str, args: list[str]) -> tuple[str, list[str]] | None:
    """The CATALOG key and (possibly rewritten) argument list matching a
    single ANSI_SQL call `name(args)`, or `None` when nothing in the catalog
    matches this call structurally.

    Deliberately narrow: single-argument aggregate and scalar catalog entries
    (`SUM(expr)` and the `COUNT(DISTINCT expr)` special case) are matched.
    ZEROIFNULL and NULLIFZERO retain their existing null-handling mappings;
    ABS, LOWER and UPPER also provide simple scalar field expressions. Other
    catalog rows need separate shape and NULL-semantics checks; namespace
    support must not enable the entire scalar catalog implicitly.
    """
    upper = name.upper()
    if upper == "COUNT" and len(args) == 1 and args[0].strip().upper().startswith("DISTINCT "):
        inner = args[0].strip()[len("DISTINCT "):].strip()
        if "COUNT(DISTINCT expr)" in CATALOG:
            return "COUNT(DISTINCT expr)", [inner]
        return None
    if len(args) == 1:
        key = f"{upper}(expr)"
        if key in CATALOG:
            return key, args
        scalar_key = {"ABS": "ABS(x)", "LOWER": "LOWER(str)", "UPPER": "UPPER(str)"}.get(upper)
        if scalar_key in CATALOG:
            return scalar_key, args
    return None


def _translate_ansi_sql(
    expr: str,
    resolve_field: Callable[[str], tuple[str, str] | None],
    log: IssueLog,
    *,
    object_ref: str,
    resolve_reference: _ReferenceResolver | None = None,
    resolve_metric: _ReferenceResolver | None = None,
) -> str | None:
    """One portable expression -> a ThoughtSpot formula string, or `None`.

    Delegates to `expressions.portable`, which parses the expression with
    sqlglot and lowers an explicit allowlist of node types through the catalog.
    This used to match a bare reference or one outer single-argument call and
    refuse everything else, which reached 20 of the catalog's 146 rows.
    Unsupported shapes and unresolved names are still reported rather than
    approximated.
    """
    return portable.lower_portable(
        expr, resolve_field, log, object_ref=object_ref,
        resolve_reference=resolve_reference, resolve_metric=resolve_metric,
    )

def to_thoughtspot_expression(
    expression: Any,
    resolve_field: Callable[[str], tuple[str, str] | None],
    log: IssueLog,
    *,
    object_ref: str,
    resolve_reference: _ReferenceResolver | None = None,
    resolve_metric: _ReferenceResolver | None = None,
) -> str | None:
    """One Ossie `expression` -> a ThoughtSpot formula string, or `None`.

    Takes the whole `expression` mapping, not one of its keys, because a
    portable expression lives in either of two places -- the top-level `sql`
    field (apache/ossie#617) or a tagged `nonportable_dialects[]` entry -- and choosing
    between them is this function's job. `portable_expression_entries` folds
    the two into one list, with `sql` superseding every entry but
    THOUGHTSPOT; the selection below is unchanged from when `nonportable_dialects[]` was
    the only location. Honeydew (apache/ossie-converters#182) takes the same
    mapping for the same reason.

    Mirrors the reference converters' own `pick_expression`, and the same
    dialect-selection order `tml_to_ossie.py`'s own `expression_entries` uses
    in reverse: the THOUGHTSPOT entry, when present, is
    authoritative and is returned **verbatim** — it is the exact `expr` text a
    prior `TML -> Ossie` trip preserved untouched (tml_to_ossie.py's own
    `expression_entries`), and every reference inside it already names this
    document's own table/alias (a dataset's Ossie `name` is the
    `model_tables[]` name-or-alias verbatim, so it round-trips unchanged) and
    this document's own physical column display names (a Table document's
    column `name` is copied from that same bracket text by `build_table`).
    So nothing inside it needs rewriting for a document this converter
    produced to return exactly, and none is attempted — `resolve_field` is
    simply unused on this path.

    Only when there is no THOUGHTSPOT entry at all — a hand-authored document,
    or the worked-shape example in the construct-mapping document, both of
    which carry only an ANSI_SQL sibling — does this fall through to
    `_translate_ansi_sql`, which parses the expression and lowers it node by
    node (`expressions/portable.py`): operators, CASE, references, and the
    functions that module has vetted or ported. `resolve_reference` supplies
    the explicit source-column, dataset-metric or model-metric namespace;
    callers without it retain the model-level `resolve_field` interface. A
    construct it does not lower raises an issue and returns `None` (the
    caller stashes rather than guessing); one dialect is never re-rendered
    into another.
    """
    entries = portable_expression_entries(expression)
    by_dialect = {e.get("dialect"): e.get("expression") for e in entries}

    ts_expr = by_dialect.get(DIALECT)
    if isinstance(ts_expr, str) and ts_expr:
        return ts_expr

    # Any accepted portable dialect, in preference order -- see
    # PORTABLE_DIALECTS_ACCEPTED for why this is wider than what is emitted.
    ansi_expr = next(
        (by_dialect[d] for d in PORTABLE_DIALECTS_ACCEPTED
         if isinstance(by_dialect.get(d), str) and by_dialect[d]),
        None,
    )
    if ansi_expr is None:
        log.add(
            code="TS-EXPR-NO-USABLE-DIALECT",
            severity=Severity.ERROR,
            message=(
                "expression carries no THOUGHTSPOT entry and none of "
                f"{', '.join(PORTABLE_DIALECTS_ACCEPTED)} that this converter can "
                "translate; no ThoughtSpot expression can be produced for it"
            ),
            object_ref=object_ref,
        )
        return None

    return _translate_ansi_sql(
        ansi_expr, resolve_field, log, object_ref=object_ref, resolve_reference=resolve_reference,
        resolve_metric=resolve_metric,
    )


def _field_physical_display_name(field: dict) -> str | None:
    """The physical Table column's own display name `field` maps to, or
    `None` when `field` is computed.

    Mirrors `_physical_identity`'s own classification (THOUGHTSPOT-entry
    priority, else any dialect's bare SQL identifier) without its logging or
    its `db_column_name` lookup: this module's job here is only to classify
    physical-vs-computed and to name the display column, and `build_table`
    (called separately, on the same field, from the same log) already reports
    any db_column_name assumption -- calling `_physical_identity` again here
    would double-report the same finding under a second `object_ref`.

    An ambiguous bracket (the table or column part itself contains "::") is
    treated the same as "not a bare column reference" rather than left to
    raise: `_physical_identity`, called on this same field from `build_table`
    before this function ever runs, already reports the ambiguity once --
    reporting it again here would be the same double report this function's
    own docstring already rules out for db_column_name.
    """
    dialects = portable_expression_entries(field.get("expression"))
    ts_entry = next((d for d in dialects if d.get("dialect") == DIALECT), None)
    if ts_entry is not None:
        try:
            bare = formula.is_bare_column_ref(ts_entry.get("expression", ""))
        except ValueError:
            return None
        return bare[1] if bare is not None else None

    display_name = field.get("label") or field.get("name")
    for entry in dialects:
        if _bare_sql_identifier(entry.get("expression", "")) is not None:
            return display_name
    return None


#: The shared fallback `_table_name` returns when a dataset has no usable
#: name. Two documents carrying it are not evidence of one warehouse object.
_UNNAMED_TABLE = "<unnamed>"

#: The keys that decide WHICH warehouse column an entry reads. Only a
#: disagreement on one of these is a conflict; comparing whole entries flagged
#: an ordinary self-join, because a Table's `columns[]` mixes field-derived
#: entries (name / db_column_name / db_column_properties) with verbatim
#: `unsurfaced_columns` stash entries carrying raw TML keys, and a column
#: surfaced through one alias and unsurfaced through the other compared unequal
#: -- an ERROR, and a non-zero exit, on a document that was fine.
_COLUMN_BINDING_KEYS = ("db_column_name", "sql_output_column", "db_column_properties")

#: Every body key that can hold columns, for callers that must ignore all of them.
_COLUMN_KEYS = frozenset({"columns", "sql_view_columns"})


def _column_key_for(kind: str) -> str:
    """Which body key holds a document's columns.

    A SQL View stores them under `sql_view_columns`, a Table under `columns`.
    Named once because reading the wrong one is this converter's most repeated
    mistake: it has now caused three separate silent failures, most recently in
    `_deduplicate_table_documents`, which merged only `columns` and so dropped
    every field of a second dataset sharing one SQL View.
    """
    return "sql_view_columns" if kind == "sql_view" else "columns"


def _physical_columns_of(table_doc: TmlDocument | None) -> list[dict]:
    if table_doc is None:
        return []
    return table_doc.body.get(_column_key_for(table_doc.kind)) or []


def _restore_ai_context(properties: dict, ai_context: object, log: IssueLog, *, object_ref: str) -> None:
    """Fold an Ossie `ai_context` value (string or `{synonyms, instructions,
    examples}`) into `properties`, mutating it in place (`synonyms` and
    `synonym_type` live under `properties`, never at the column root).

    `examples` has no TML equivalent and raises an issue rather than
    being dropped silently.
    """
    if ai_context is None:
        return
    if isinstance(ai_context, str):
        if ai_context:
            properties["ai_context"] = ai_context
        return
    if not isinstance(ai_context, dict):
        return

    synonyms = ai_context.get("synonyms")
    if synonyms:
        properties["synonyms"] = list(synonyms)
        # Only when the source did not state one. This runs AFTER the stashed
        # column_properties are merged in, so an unconditional assignment
        # overwrote a faithfully round-tripped `AUTO_GENERATED` with
        # `USER_DEFINED` and logged nothing -- changing a column's synonym
        # provenance, which the never-a-silent-loss contract forbids.
        properties.setdefault("synonym_type", "USER_DEFINED")
    instructions = ai_context.get("instructions")
    if instructions:
        properties["ai_context"] = instructions
    if ai_context.get("examples"):
        log.add(
            code="TS-AI-CONTEXT-EXAMPLES-UNSUPPORTED",
            severity=Severity.WARNING,
            message=(
                "ai_context.examples has no ThoughtSpot TML equivalent; it is "
                "not carried into the model"
            ),
            object_ref=object_ref,
        )


#: Properties this converter must never write as `true` into a
#: generated model, even when the stash carries the value verbatim. The
#: stash is the Ossie document's own record of what the source TML held and
#: is untouched by this filter (a forward conversion must still be able to
#: recover the flag); only the *emitted* TML side ever drops it. A message
#: per key, not one generic message, because the reasoning differs for
#: each: a hidden column cannot be surfaced again without a manual edit on
#: the target instance, and re-asserting was_auto_generated on a column this
#: build did not itself generate would misrepresent its provenance.
_NEVER_EMIT_TRUE_PROPERTY_MESSAGES = {
    "is_hidden": (
        "the source column had is_hidden=true, but a generated model must never "
        "set it -- a hidden column cannot be surfaced again without a manual edit "
        "on the target instance, so silently regenerating one would lock it there "
        "again; it is dropped from the emitted column rather than written"
    ),
    "was_auto_generated": (
        "the source column had was_auto_generated=true, but this build did not "
        "auto-generate the regenerated column -- re-asserting the flag would "
        "misrepresent its provenance; it is dropped from the emitted column "
        "rather than written"
    ),
}


def _drop_never_emit_true_properties(
    extra_properties: dict, log: IssueLog, *, object_ref: str
) -> dict:
    """`extra_properties` (a restored `column_properties` stash) with
    `is_hidden`/`was_auto_generated` removed before it is merged into the
    emitted `properties` dict.

    Only a `true` value is dropped-and-logged: it is the one value this
    converter forbids the *generated* TML from carrying, and a generated model
    silently losing a column's visibility (or misreporting its provenance)
    is a real, actionable difference the model owner needs to see, not a
    stylistic omission -- hence WARNING, matching this module's other
    declared-loss codes (TS-MODEL-FIELD-DATATYPE-UNWRITABLE,
    TS-MODEL-DATASET-KEY-UNUSED), rather than the INFO severity reserved for
    a benign structural note. A stashed `false` is simply omitted, logging
    nothing: `false` (or absent) is ThoughtSpot's own default for both
    properties, so leaving the key out of the emitted document loses no
    information at all.
    """
    filtered = dict(extra_properties)
    for key, message in _NEVER_EMIT_TRUE_PROPERTY_MESSAGES.items():
        if key not in filtered:
            continue
        value = filtered.pop(key)
        if value is True:
            log.add(
                code="TS-MODEL-PROPERTY-NEVER-EMITTED",
                severity=Severity.WARNING,
                message=message,
                object_ref=object_ref,
            )
    return filtered


def _build_field(
    field: dict,
    dataset_prefix: str,
    table_doc: TmlDocument | None,
    allocator: _DisplayNameAllocator,
    resolve_field: Callable[[str], tuple[str, str] | None],
    log: IssueLog,
    *,
    resolve_reference: _ReferenceResolver | None = None,
) -> tuple[dict, dict | None] | None:
    """One Ossie field -> `(columns[] entry, formulas[] entry or None)`, or
    `None` when the field cannot be surfaced at all.

    A physical field becomes a `column_id` entry, validated against the
    dataset's own already-built Table document so a broken reference is
    caught here rather than shipped as an import-time 404. A computed field
    becomes a `formulas[]` + `formula_id` pair, never a bare `column_id`.
    """
    payload = stash.read_stash(field)
    display_name = field.get("label") or field.get("name") or "<unnamed>"
    object_ref = f"field:{display_name}"
    name = allocator.allocate(display_name, log, object_ref=object_ref)

    dimension = field.get("dimension") or {}
    if "is_time" in dimension:
        # What is lost is not `is_time`, it is any DISAGREEMENT between it and
        # the datatype. The spec defaults the flag FROM the datatype -- true
        # for Date/Time/DateTime/DateTimeTz, false otherwise -- and ThoughtSpot
        # derives exactly that same default from the column's own type, with no
        # flag to override it. So a flag that agrees with its datatype costs
        # nothing and reporting it would name a loss that did not happen, while
        # one that disagrees cannot be carried in either direction: `is_time:
        # true` on an integer year grain, and equally `is_time: false` on an
        # audit timestamp the author wants off the time axis.
        wanted = bool(dimension.get("is_time"))
        implied = field.get("datatype") in datatypes.TEMPORAL_DATATYPES
        if wanted != implied:
            log.add(
                code="TS-FIELD-IS-TIME-DROPPED",
                severity=Severity.INFO,
                message=(
                    f"field {display_name!r} sets `dimension.is_time` to "
                    f"{wanted!r}, which disagrees with the role ThoughtSpot "
                    f"will derive from its datatype "
                    f"({field.get('datatype') or 'undeclared'}); ThoughtSpot "
                    f"has no separate temporal-role flag, so the field is "
                    f"treated as {'a time dimension' if implied else 'a regular dimension'} "
                    f"regardless"
                ),
                object_ref=object_ref,
            )

    properties: dict = {"column_type": "ATTRIBUTE"}
    formulas_entry: dict | None = None

    physical_column_name = _field_physical_display_name(field)
    if physical_column_name is not None:
        exists = any(
            c.get("name") == physical_column_name for c in _physical_columns_of(table_doc)
        )
        if not exists:
            log.add(
                code="TS-MODEL-COLUMN-ID-MISSING",
                severity=Severity.ERROR,
                message=(
                    f"field {display_name!r} maps to physical column "
                    f"{physical_column_name!r} on dataset {dataset_prefix!r}, but no "
                    f"such column exists on its Table document; the field is not "
                    f"surfaced in the model rather than referencing a column that "
                    f"does not exist"
                ),
                object_ref=object_ref,
            )
            return None
        columns_entry = {
            "name": name,
            "column_id": f"{dataset_prefix}::{physical_column_name}",
            "properties": properties,
        }
    else:
        expr = to_thoughtspot_expression(
            field.get("expression"), resolve_field, log, object_ref=object_ref,
            resolve_reference=resolve_reference,
        )
        if expr is None:
            log.add(
                code="TS-MODEL-FIELD-UNTRANSLATABLE",
                severity=Severity.ERROR,
                message=(
                    f"field {display_name!r}'s expression could not be translated "
                    f"into any ThoughtSpot-importable form; it is not included in "
                    f"the model"
                ),
                object_ref=object_ref,
            )
            return None
        # The SOURCE id where one was preserved. TML's `formulas[].id` and
        # `.name` are independent, so re-deriving the id from the display
        # name silently rebound any `[formula_X]` reference written against
        # the original id to whichever formula now normalises to X.
        formula_id = payload.get(FIELD_STASH_FORMULA_ID) or _formula_id_from(name)
        # `expr` is stored raw here -- not yet rewritten for cross-references
        # to other formulas, and not yet block-scalar-wrapped. Both happen
        # once, uniformly, in build_model's own final pass over the fully
        # assembled formulas[] list, which is the earliest point every
        # formula's final id is known (see _rewrite_formula_references).
        formulas_entry = {"id": formula_id, "name": name, "expr": expr}
        columns_entry = {"name": name, "formula_id": formula_id, "properties": properties}
        if field.get("datatype") is not None:
            log.add(
                code="TS-MODEL-FIELD-DATATYPE-UNWRITABLE",
                severity=Severity.WARNING,
                message=(
                    f"field {display_name!r} is formula-backed and declares a "
                    f"datatype, but Model TML has no data_type key on a "
                    f"formula-backed columns[] entry; it is not carried into the "
                    f"model"
                ),
                object_ref=object_ref,
            )

    extra_properties = payload.get(FIELD_STASH_COLUMN_PROPERTIES) or {}
    properties.update(_drop_never_emit_true_properties(extra_properties, log, object_ref=object_ref))
    _restore_ai_context(properties, field.get("ai_context"), log, object_ref=object_ref)

    description = field.get("description")
    if description:
        columns_entry["description"] = description

    return columns_entry, formulas_entry


#: Every `shape` value METRIC_STASH_SHAPE's own vocabulary defines (see
#: constants.py) -- checked against, not enumerated a second time, so a
#: future fourth shape only needs adding there for this set to pick it up.
_KNOWN_METRIC_SHAPES = frozenset(
    {METRIC_SHAPE_COLUMN_AGGREGATION, METRIC_SHAPE_SCALAR_FORMULA_PLUS_AGGREGATION, METRIC_SHAPE_FORMULA}
)


def _formula_carries_its_aggregate(metric: dict) -> bool:
    """Whether `_build_metric` emits this metric's aggregate inside its formula.

    Not so for `scalar_formula_plus_aggregation`, which moves the outer
    aggregate onto the column, nor when the stash sets the column's
    aggregation separately (a preserved aggregation, or NONE): the formula
    alone may then be a row-level expression.
    """
    payload = stash.read_stash(metric)
    shape = payload.get(METRIC_STASH_SHAPE, METRIC_SHAPE_FORMULA)
    return (
        shape in (METRIC_SHAPE_FORMULA, METRIC_SHAPE_COLUMN_AGGREGATION)
        and not payload.get(METRIC_STASH_COLUMN_AGGREGATION)
        and not payload.get(METRIC_STASH_AGGREGATION_NONE)
    )


def _build_metric(
    metric: dict,
    allocator: _DisplayNameAllocator,
    resolve_field: Callable[[str], tuple[str, str] | None],
    log: IssueLog,
    *,
    resolve_reference: _ReferenceResolver | None = None,
    resolve_metric: _ReferenceResolver | None = None,
    dataset_name: str | None = None,
) -> tuple[dict, dict] | None:
    """One Ossie metric -> `(formulas[] entry, columns[] entry)`, or `None`
    when it cannot be translated at all.

    Always a formula, never `column_id` + `aggregation` -- Ossie's own
    Metric schema has no `column_id` field regardless, so this is the only
    shape available. The stash's `shape` (default METRIC_SHAPE_FORMULA, the
    documented contract for an absent key) selects only between the two
    formula-based emissions: `scalar_formula_plus_aggregation`
    decomposes the composed expression back into a scalar `expr` plus a
    load-bearing `properties.aggregation`; every other shape — the default,
    and `column_aggregation`, whose Ossie-side THOUGHTSPOT text is *already*
    the same aggregate-in-expr shape the default is — is emitted as-is, with
    `properties.aggregation` set only as the inert convention real
    ThoughtSpot-authored documents carry (see the worked shape example).
    """
    payload = stash.read_stash(metric)
    live_name = metric.get("name") or "<unnamed>"
    display_name = _restore_tml_name(payload, live_name, log, object_ref=f"metric:{live_name}")
    object_ref = f"metric:{dataset_name}.{display_name}" if dataset_name else f"metric:{display_name}"
    name = allocator.allocate(display_name, log, object_ref=object_ref)
    # As in `_build_field`: the preserved source id wins over a re-derived one.
    formula_id = stash.read_stash(metric).get(FIELD_STASH_FORMULA_ID) or _formula_id_from(name)

    ts_expr = to_thoughtspot_expression(
        metric.get("expression"), resolve_field, log, object_ref=object_ref,
        resolve_reference=resolve_reference, resolve_metric=resolve_metric,
    )
    if ts_expr is None:
        log.add(
            code="TS-MODEL-METRIC-UNTRANSLATABLE",
            severity=Severity.ERROR,
            message=(
                f"metric {display_name!r}'s expression could not be translated "
                f"into any ThoughtSpot-importable form; it is not included in the "
                f"model"
            ),
            object_ref=object_ref,
        )
        return None

    shape = payload.get(METRIC_STASH_SHAPE, METRIC_SHAPE_FORMULA)
    if shape not in _KNOWN_METRIC_SHAPES:
        log.add(
            code="TS-MODEL-METRIC-SHAPE-UNKNOWN",
            severity=Severity.WARNING,
            message=(
                f"metric {display_name!r} is stashed with shape {shape!r}, which is "
                f"not one of the shapes this converter recognises "
                f"({sorted(_KNOWN_METRIC_SHAPES)!r}); treated as the default "
                f"({METRIC_SHAPE_FORMULA!r}) rather than silently misapplied"
            ),
            object_ref=object_ref,
        )
        shape = METRIC_SHAPE_FORMULA
    properties: dict = {"column_type": "MEASURE"}
    formula_expr = ts_expr

    if shape == METRIC_SHAPE_SCALAR_FORMULA_PLUS_AGGREGATION:
        decomposed = _decompose_scalar_aggregate(ts_expr)
        if decomposed is None:
            log.add(
                code="TS-MODEL-METRIC-SHAPE-MISMATCH",
                severity=Severity.WARNING,
                message=(
                    f"metric {display_name!r} is stashed as "
                    f"scalar_formula_plus_aggregation but its composed expression "
                    f"{ts_expr!r} has no recognised single-argument outer aggregate "
                    f"call; it is emitted as a plain formula instead"
                ),
                object_ref=object_ref,
            )
        else:
            properties["aggregation"], formula_expr = decomposed

    # A LOAD-BEARING aggregation, preserved verbatim because the metric's
    # expression had nowhere to carry it: a bare `group_aggregate ( ... )`
    # takes its column's aggregation the way a raw column does, unlike every
    # other already-aggregating shape. Restored before the conventional path
    # below, which would otherwise not set one at all for this shape.
    preserved_aggregation = payload.get(METRIC_STASH_COLUMN_AGGREGATION)
    if preserved_aggregation and "aggregation" not in properties:
        properties["aggregation"] = preserved_aggregation

    # An EXPLICIT `aggregation: NONE`, restored before the conventional path.
    # Dropping it is not a cosmetic loss: ThoughtSpot applies its own default to
    # an absent key, so a metric the author declared un-aggregated came back as
    # one ThoughtSpot rolls up -- a per-row ratio returned as a sum of ratios.
    if payload.get(METRIC_STASH_AGGREGATION_NONE) and "aggregation" not in properties:
        properties["aggregation"] = "NONE"

    if "aggregation" not in properties:
        conventional = _outer_aggregation_of(ts_expr)
        if conventional is not None:
            properties["aggregation"] = conventional
            # Ossie's own Metric object has nowhere to record whether the
            # *source* TML's surfacing column carried this property or
            # omitted it -- both collapse identically on the way in, so this
            # converter cannot tell them apart and always re-derives it. The
            # value is a documented no-op here (the expr already aggregates,
            # per the worked shape example and the domain-review note this
            # module's docstrings already cite), so it changes no number --
            # but it is still a difference a byte-for-byte reader would see,
            # and a round trip whose whole point is fidelity should not make
            # that judgment silently on the reader's behalf. INFO, not
            # WARNING: nothing is wrong, this is FYI only, matching the
            # severity expression_entries already uses for an equally benign
            # structural note (TS-EXPR-THOUGHTSPOT-ONLY).
            log.add(
                code="TS-MODEL-METRIC-AGGREGATION-CONVENTION",
                severity=Severity.INFO,
                message=(
                    f"metric {display_name!r}'s formula already aggregates "
                    f"({conventional}); the surfacing column's aggregation is set "
                    f"to match, as the convention real ThoughtSpot-authored "
                    f"documents carry -- this is a no-op over an already-aggregate "
                    f"expression, not a change to the result, and Ossie has no way "
                    f"to record whether the source document set this property or "
                    f"omitted it"
                ),
                object_ref=object_ref,
            )

    if metric.get("datatype") is not None:
        log.add(
            code="TS-MODEL-METRIC-DATATYPE-UNWRITABLE",
            severity=Severity.WARNING,
            message=(
                f"metric {display_name!r} declares a datatype, but Model TML has "
                f"no data_type key anywhere for a formula-backed metric; it is not "
                f"carried into the model"
            ),
            object_ref=object_ref,
        )

    extra_properties = payload.get(FIELD_STASH_COLUMN_PROPERTIES) or {}
    properties.update(_drop_never_emit_true_properties(extra_properties, log, object_ref=object_ref))
    _restore_ai_context(properties, metric.get("ai_context"), log, object_ref=object_ref)

    # Raw, unwrapped `formula_expr` here -- see the matching comment in
    # _build_field; both the cross-reference rewrite and the block-scalar
    # wrap happen once, uniformly, in build_model's final pass.
    formulas_entry = {"id": formula_id, "name": name, "expr": formula_expr}
    columns_entry = {"name": name, "formula_id": formula_id, "properties": properties}
    description = metric.get("description")
    if description:
        columns_entry["description"] = description

    return formulas_entry, columns_entry


def _build_field_index(
    datasets: list[dict],
) -> dict[str, tuple[str, str]]:
    """`"dataset.field" -> (TABLE, physical column display name)`, for every
    physical field in every dataset -- the data `resolve_field` (the
    `to_thoughtspot_expression` parameter) is built from.

    Deliberately not named `resolve` (see the module's Model-building
    section and the task interfaces): `resolve` (tml_to_ossie.py) maps
    `(TABLE, Column) -> "dataset.field"`; this is its inverse, same arity,
    keyed the other way around, so a mixed-up argument would type-check and
    produce silently wrong references.
    """
    index: dict[str, tuple[str, str]] = {}
    for dataset in datasets:
        dataset_prefix = dataset.get("name")
        if not dataset_prefix:
            continue
        for field in dataset.get("fields") or []:
            field_name = field.get("name")
            if not field_name:
                continue
            physical_column_name = _field_physical_display_name(field)
            if physical_column_name is None:
                continue
            index[f"{dataset_prefix}.{field_name}"] = (dataset_prefix, physical_column_name)
    return index


#: How a dataset-scoped metric qualifies a column of its own `source`, as
#: opposed to one of its declared fields (core-spec Metric Scoping, rule 2).
#: Case insensitive there, so `SOURCE.quantity` and `source.quantity` name the
#: same column.
_SOURCE_QUALIFIER = "source"


def _build_source_column_index(
    table_doc_by_prefix: dict[str, TmlDocument | None],
) -> dict[str, tuple[str, str]]:
    """`"dataset.source_column" -> (TABLE, display name)`, for every physical
    column of every built Table or SQL View.

    The third namespace of apache/ossie#486, and the one `_build_field_index`
    cannot serve. A field expression's identifiers name columns of the
    dataset's `source`, and a dataset-scoped metric may name one as
    `source.column`. Neither is a field: a dataset may declare the field
    `cust` over the source column `customer_name`, and then the two
    namespaces disagree about every key.

    Built from the already-built documents rather than re-derived from the
    fields, for the reason `_field_physical_display_name` gives for not
    calling `_physical_identity` a second time -- `build_table` has already
    classified each of these fields against the real log, so a second pass
    would either repeat its findings or need a throwaway log that swallows
    them. The built column states the answer outright, as `db_column_name`
    for a Table and `sql_output_column` for a SQL View.
    """
    index: dict[str, tuple[str, str]] = {}
    for prefix, table_doc in table_doc_by_prefix.items():
        if table_doc is None or not prefix:
            continue
        for column in _physical_columns_of(table_doc):
            display_name = column.get("name")
            if not display_name:
                continue
            if _is_pre_aggregated(column):
                # Minted by `_mint_pre_aggregated_measures`, which runs
                # before this index is built. It is a measure of the source,
                # not a column of it, and a measure is not in this
                # namespace: Metric Scoping rule 9 says a consumer MUST
                # reject a reference to a source measure outside `AGG()`,
                # and MUST NOT replace `AGG` with an ordinary aggregate.
                # Indexing it did both -- `SUM(source.x)`, refused on its
                # own, resolved here as soon as a sibling metric AGGed the
                # same measure, and built an ordinary `sum()` over a column
                # ThoughtSpot holds AGGREGATE.
                continue
            source_column = (
                column.get("db_column_name")
                or column.get("sql_output_column")
                or display_name
            )
            index[f"{prefix}.{source_column}"] = (prefix, display_name)
    return index


def _field_expression_resolver(
    source_index: dict[str, tuple[str, str]],
    field_index: dict[str, tuple[str, str]],
    dataset_prefix: str,
) -> Callable[[str], tuple[str, str] | None]:
    """`resolve_field` for a field's own expression, inside `dataset_prefix`.

    A field expression's identifiers refer to columns of the dataset's
    `source`, not to other fields (core-spec, Name Resolution), so the source
    namespace is tried first and is the only correct one.

    A declared field of the same dataset is accepted after it, and a
    model-scoped `dataset.field` after that. Neither is what the
    specification says a field expression contains, and both are kept only
    because this converter resolved the second of them for every field
    expression before the source namespace existed here. Narrowing to the
    correct namespace alone would reject documents that convert today, which
    is a separate decision from closing the gap.
    """
    def resolve(key: str) -> tuple[str, str] | None:
        if "." not in key:
            scoped = f"{dataset_prefix}.{key}"
            return source_index.get(scoped) or field_index.get(scoped)
        return field_index.get(key)

    return resolve


def _dataset_scoped_resolver(
    field_index: dict[str, tuple[str, str]],
    dataset_prefix: str,
    source_index: dict[str, tuple[str, str]] | None = None,
    on_undeclared_source_column: Callable[[str], None] | None = None,
) -> Callable[[str], tuple[str, str] | None]:
    """`resolve_field` for an expression written inside `dataset_prefix`.

    A dataset-scoped metric names its operands by single-part field name,
    within its own dataset (core-spec Metric Scoping, rule 1). That is a
    narrower namespace than the model-scoped `dataset.field` one, not a
    different index: `_build_field_index` is already keyed `dataset.field`,
    so scoping is a prefix.

    A dotted key resolves to nothing here, deliberately, and the two reasons
    are both ones the caller should hear about rather than have silently
    rewritten:

    * `other_dataset.field` is invalid in a dataset-scoped metric (rule 1); a
      metric that must reach another dataset is model-scoped and belongs in
      the model-root `metrics`.
    `source.column` is the one dotted key that does resolve, through
    `source_index`: rule 2 says a column of the dataset's own `source` is
    qualified that way, case insensitively. Rule 3 makes that conditional --
    a dataset that declares a field named `source` has no way left to name a
    source column, and the qualifier is not read as one.
    """
    def resolve(key: str) -> tuple[str, str] | None:
        if "." not in key:
            return field_index.get(f"{dataset_prefix}.{key}")
        qualifier, _, column = key.partition(".")
        if qualifier.casefold() != _SOURCE_QUALIFIER or source_index is None:
            return None
        if f"{dataset_prefix}.{_SOURCE_QUALIFIER}" in field_index:
            # Rule 3: `source` is not reserved. A dataset that declares a
            # field called `source` has no way left to name a source column,
            # and the qualifier must not be read as one here either.
            return None
        resolved = source_index.get(f"{dataset_prefix}.{column}")
        if resolved is None and on_undeclared_source_column is not None:
            # The caller can say what the generic "does not resolve" cannot:
            # this names a source column the dataset never declared as a
            # field, so no Table column was built for it and none can be,
            # its datatype being unknowable from the document.
            on_undeclared_source_column(column)
        return resolved

    return resolve


#: The two spellings a source join `type` can arrive as for what
#: ThoughtSpot calls `OUTER` (its own full outer join). Matched
#: case/whitespace-insensitively: the stash carries whatever spelling the
#: source TML happened to use, and neither variant -- nor any casing of
#: either -- is privileged.
_FULL_OUTER_SPELLING = "FULL_OUTER"


def _normalise_join_type(value: str) -> str:
    """A source `FULL OUTER` / `FULL_OUTER` becomes `OUTER`, in every
    context TML accepts a join `type` at all. ThoughtSpot accepts only
    `INNER`, `LEFT_OUTER`, `RIGHT_OUTER`, `OUTER` and rejects both `FULL_OUTER`
    spellings identically; `OUTER` *is* ThoughtSpot's own full outer join, so
    this is a semantics-preserving rename, never a loss -- nothing is logged
    for it, unlike every other rewrite in this module. Every other value
    (already one of the four TML accepts, since it came from a real TML
    export) passes through unchanged.
    """
    if value.strip().upper().replace(" ", "_") == _FULL_OUTER_SPELLING:
        return "OUTER"
    return value


def _join_type_for(
    stashed: object, cardinality: str, log: IssueLog, *, name: object, object_ref: str
) -> str:
    """The join type to write for one relationship.

    A stashed type is recovered fact -- the author's own choice, carried out of
    a ThoughtSpot export and back in -- so it is used as it stands (modulo the
    `FULL OUTER` rename `_normalise_join_type` performs) and nothing is logged.

    Absent one, nothing in the document declares a join type, because an Ossie
    relationship has no field for it. See `ASSUMED_JOIN_TYPE` for why the
    assumption is the row-preserving one. It is logged at WARNING, not INFO:
    the chosen type decides which rows reach every measure in the model, and an
    author who knows their source joined differently has to be told to change
    it. Nothing else in the conversion will fail on their behalf.
    """
    if stashed:
        return _normalise_join_type(str(stashed))
    assumed = ASSUMED_JOIN_TYPE_BY_CARDINALITY.get(cardinality, ASSUMED_JOIN_TYPE)
    if cardinality == "ONE_TO_ONE":
        # Neither side is the many side, so there is none to name.
        kept = (
            f"with cardinality ONE_TO_ONE neither side is the many side, and "
            f"{assumed} keeps every `from` row where INNER would drop those "
            f"that match nothing on `to`"
        )
    else:
        many_side = "to" if assumed == "RIGHT_OUTER" else "from"
        kept = (
            f"with cardinality {cardinality} the many side is `{many_side}`, "
            f"and {assumed} keeps every row of it where INNER would drop those "
            f"that match nothing on the one side and lower every measure "
            f"computed over them without saying so"
        )
    log.add(
        code="TS-JOIN-TYPE-ASSUMED",
        severity=Severity.WARNING,
        message=(
            f"relationship {name!r} declares no join type -- an Ossie "
            f"relationship has no field for one -- but ThoughtSpot requires "
            f"`type` on every join, so {assumed} is assumed; {kept}"
        ),
        object_ref=object_ref,
        remedy=(
            f"If the source joined these tables more narrowly, set `type` on "
            f"this join in the generated Model TML (one of INNER, LEFT_OUTER, "
            f"RIGHT_OUTER, OUTER)."
        ),
    )
    return assumed


def _restore_relationship_condition(
    from_prefix: str, to_prefix: str, from_columns: list[str], to_columns: list[str]
) -> str:
    """The equality-only `on:` condition for a relationship with no stashed
    `on_expression` -- reconstructed from `from_columns`/`to_columns` alone,
    which is all a hand-authored relationship (no stash) has to go on."""
    from_columns = from_columns or []
    to_columns = to_columns or []
    # `zip` truncates to the shorter list, so a relationship whose two arrays
    # disagree emitted a condition covering only the shorter one -- the extra
    # predicates vanished with nothing logged, and the imported join then
    # matched MORE rows than the Ossie document declared. Every other arity
    # mismatch in this package raises rather than truncating; upstream
    # apache/ossie#375 made equal arity a validation rule, so a document
    # reaching here unequal is malformed.
    if len(from_columns) != len(to_columns):
        raise ConversionError(
            f"relationship {from_prefix!r} -> {to_prefix!r} has "
            f"{len(from_columns)} from_columns and {len(to_columns)} to_columns; "
            f"they must have equal arity to form a join condition"
        )
    pairs = zip(from_columns, to_columns)
    return " and ".join(
        f"{identifiers.format_column_ref(from_prefix, fc)} = "
        f"{identifiers.format_column_ref(to_prefix, tc)}"
        for fc, tc in pairs
    )


def _join_entry_for_relationship(
    rel: dict, log: IssueLog, physical_by_prefix: Mapping[str, str] | None = None,
) -> tuple[str, dict | None, dict | None]:
    """One Ossie relationship -> `(from_prefix, model join entry,
    Table joins_with[] entry or None)`.

    A `"referencing"`- or `"referencing_with_inline_attrs"`-shaped join is
    restored as such -- a `referencing_join` pointer on the Model entry plus
    a matching `joins_with[]` entry for the caller to attach to the *Table*
    document -- whenever the stashed `referencing_join` name still matches
    this relationship's own current `name`. TML's inline join syntax has no
    name field at all, so a relationship that instead falls through to the
    inline branch below gets a fresh one synthesized from its own from/to
    dataset names on the next TML -> Ossie pass; restoring the referencing
    shape here is what avoids that rename. When the two names disagree --
    the relationship was renamed since the stash was written -- the stash
    is stale: it is dropped, an issue records it, and the join is emitted
    inline instead, exactly as a hand-authored relationship with no stash
    at all would be. The same is true when there is no stashed
    `referencing_join` to begin with.

    The witness-copy pattern governs `on_expression` here, named by example
    elsewhere in this converter as the "verbatim on_expression" case. A plain
    stash-if-present read would silently keep
    serving the *old* condition (residual predicates included) after a user
    retargets the relationship's `from_columns`/`to_columns` -- so the stash
    is only trusted when the witness (a snapshot of those two arrays, taken
    the moment the stash was written) still matches the live ones. A mismatch
    means the relationship was edited since; the stash -- on_expression and
    whatever residual narrowing it carried -- is dropped, an issue records
    it, and the condition is re-derived from the current from_columns/
    to_columns alone, exactly as a hand-authored relationship with no stash
    at all would be.

    The same witness pattern governs whether this relationship's endpoints
    get un-swapped before any of the above runs. `TML -> Ossie` swaps a
    `ONE_TO_MANY` join's `from`/`to`/`from_columns`/`to_columns` so the
    emitted relationship uses the historical many-side/one-side
    convention (see `tml_to_ossie._relationship_from_join`) -- which means
    recovering TML's own declared join direction here means undoing that
    swap first, before `from_prefix`/`to_prefix`/`from_columns`/`to_columns`
    are used for anything else in this function (the condition fallback, the
    `with`/`destination` target, and the `from_prefix` the caller nests the
    join under). The swap is undone only while
    `RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS` still matches the
    relationship's live from/to/from_columns/to_columns -- agreement means
    nobody retargeted the relationship since the stash was written;
    disagreement means it was, so the swap is left alone (the live shape is
    trusted as-is, exactly as a hand-authored relationship with no stash at
    all would be) and an issue records it.
    """
    payload = stash.read_stash(rel)
    if rel.get("ai_context"):
        # The one `ai_context` scope with no issue of its own. A ThoughtSpot
        # join -- inline or `joins_with[]` -- carries no description,
        # synonyms or instructions in any spelling, so there is nowhere for
        # this to go. Reported before the self-join guard below, which
        # returns early: the context is lost either way.
        log.add(
            code="TS-JOIN-AI-CONTEXT-UNSUPPORTED",
            severity=Severity.WARNING,
            message=(
                f"relationship {rel.get('name')!r} carries ai_context; a "
                f"ThoughtSpot join has no description, synonym or instruction "
                f"field in any form, so it is not carried into the model"
            ),
            object_ref=f"relationship:{rel.get('name')}",
        )
    live_from = rel.get("from") or ""
    live_to = rel.get("to") or ""
    live_from_columns = rel.get("from_columns") or []
    live_to_columns = rel.get("to_columns") or []

    had_stashed_swap = RELATIONSHIP_STASH_ENDPOINTS_SWAPPED in payload
    endpoints_swapped = stash.restore(
        payload, RELATIONSHIP_STASH_ENDPOINTS_SWAPPED, False,
        witness=[live_from, live_to, live_from_columns, live_to_columns],
        witness_key=RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS,
    )
    if had_stashed_swap and not endpoints_swapped:
        log.add(
            code="TS-JOIN-ENDPOINTS-SWAP-STALE",
            severity=Severity.WARNING,
            message=(
                f"relationship {rel.get('name')!r} has a stashed endpoint swap, "
                f"but its from/to/from_columns/to_columns no longer match what "
                f"that swap was recorded against -- the relationship was "
                f"retargeted since the stash was written, so the swap is not "
                f"undone; the join is emitted from this relationship's current "
                f"from/to exactly as a hand-authored relationship with no stash "
                f"at all would be"
            ),
            object_ref=f"relationship:{rel.get('name')}",
        )

    if endpoints_swapped:
        from_prefix, to_prefix = live_to, live_from
        from_columns, to_columns = live_to_columns, live_from_columns
    else:
        from_prefix, to_prefix = live_from, live_to
        from_columns, to_columns = live_from_columns, live_to_columns

    # The MODEL namespace (the dataset names above) is what `model_tables[]`
    # and `joins[].with` use. The PHYSICAL namespace is the table each
    # dataset sits on, and it is what a Table's `joins_with[]` uses -- its
    # `destination`, and every prefix inside its `on`. They differ exactly
    # when the model aliases a table, and ThoughtSpot refuses an alias name
    # in either place ("Invalid srcTable or destTable in join expression" --
    # see tests/test_alias_joins.py for exactly how far that probe reaches).
    physical = physical_by_prefix or {}
    from_physical = physical.get(from_prefix, from_prefix)
    to_physical = physical.get(to_prefix, to_prefix)

    had_stashed_on_expression = RELATIONSHIP_STASH_ON_EXPRESSION in payload
    on_expression = stash.restore(
        payload, RELATIONSHIP_STASH_ON_EXPRESSION, None,
        # Compared against the relationship's live from_columns/to_columns,
        # never the un-swapped ones above: the stashed witness was written
        # (tml_to_ossie.py) from the emitted -- i.e. already-swapped --
        # from_columns/to_columns, which is exactly what "live" means here.
        witness=[live_from_columns, live_to_columns],
        witness_key=RELATIONSHIP_STASH_ON_EXPRESSION_WITNESS,
    )
    if not on_expression:
        if had_stashed_on_expression:
            log.add(
                code="TS-JOIN-ON-EXPRESSION-STALE",
                severity=Severity.WARNING,
                message=(
                    f"relationship {rel.get('name')!r} has a stashed on_expression, "
                    f"but its from_columns/to_columns no longer match what that "
                    f"condition was derived from -- the relationship was retargeted "
                    f"since the stash was written, so the stashed condition (and any "
                    f"residual predicates it narrowed) is dropped; the plain equality "
                    f"condition is re-derived from the current from_columns/to_columns "
                    f"instead"
                ),
                object_ref=f"relationship:{rel.get('name')}",
            )
        on_expression = _restore_relationship_condition(
            from_physical, to_physical, from_columns, to_columns
        )
    # Legacy imports normalize ONE_TO_MANY to an equivalent ManyToOne
    # relationship and stash the original orientation. When the witness is
    # stale the swap above is deliberately not undone and the orientation is
    # taken live -- and a stashed `ONE_TO_MANY` read alongside that live
    # orientation declares the join backwards, which ThoughtSpot uses for
    # fan-out, so the model returns multiplied rows.
    #
    # The stale-swap issue already promises the join is emitted "exactly as a
    # hand-authored relationship with no stash at all would be". A hand-authored
    # one gets the MANY_TO_ONE default; reading the stash here broke that promise.
    # Gated on the stale-swap condition itself, not on the witness directly: a
    # relationship that never carried a swap stash (hand-authored, never round
    # -tripped) has a cardinality that stands on its own, and there is nothing
    # stale about it. Only a swap that WAS stashed and has since gone stale
    # invalidates it.
    stashed_swap_is_stale = had_stashed_swap and not endpoints_swapped
    # The stash only matters when the relationship declares no cardinality of
    # its own (an explicit one wins below). Its witness is the portable value
    # the import wrote beside it, so a deleted `cardinality: OneToOne` -- which
    # reads as ManyToOne -- no longer matches, and the stashed ONE_TO_ONE is
    # dropped instead of overriding what the live document now says.
    stashed_cardinality = stash.restore(
        payload, RELATIONSHIP_STASH_CARDINALITY, None,
        witness=rel.get("cardinality"),
        witness_key=RELATIONSHIP_STASH_CARDINALITY_WITNESS,
    )
    cardinality = (
        "MANY_TO_ONE" if stashed_swap_is_stale
        else (stashed_cardinality or "MANY_TO_ONE")
    )
    if (
        "cardinality" not in rel
        and not stashed_swap_is_stale
        and stashed_cardinality is None
        and payload.get(RELATIONSHIP_STASH_CARDINALITY)
    ):
        log.add(
            code="TS-JOIN-CARDINALITY-STALE",
            severity=Severity.INFO,
            message=(
                f"relationship {rel.get('name')!r} has a stashed cardinality "
                f"{payload.get(RELATIONSHIP_STASH_CARDINALITY)!r}, but the "
                f"cardinality it was imported with "
                f"({payload.get(RELATIONSHIP_STASH_CARDINALITY_WITNESS)!r}) has "
                f"since been removed, which means ManyToOne; the stashed value "
                f"is dropped and MANY_TO_ONE is written"
            ),
            object_ref=f"relationship:{rel.get('name')}",
        )

    if "cardinality" in rel:
        portable_cardinality = rel["cardinality"]
        portable_to_native = {
            "ManyToOne": "MANY_TO_ONE", "OneToMany": "ONE_TO_MANY", "OneToOne": "ONE_TO_ONE",
        }
        if not isinstance(portable_cardinality, str) or portable_cardinality not in portable_to_native:
            log.add(
                code="TS-JOIN-CARDINALITY-INVALID",
                severity=Severity.ERROR,
                message=(f"relationship {rel.get('name')!r} has invalid Ossie cardinality "
                         f"{portable_cardinality!r}; expected ManyToOne, OneToMany, or OneToOne; "
                         "no join is written for it"),
                object_ref=f"relationship:{rel.get('name')}",
            )
            return from_prefix, None, None
        cardinality = portable_to_native[portable_cardinality]
        if endpoints_swapped:
            # Cardinality is relative to the live Ossie endpoints. Restoring
            # legacy TML direction also reverses the portable constraint.
            cardinality = {
                "MANY_TO_ONE": "ONE_TO_MANY", "ONE_TO_MANY": "MANY_TO_ONE", "ONE_TO_ONE": "ONE_TO_ONE",
            }[cardinality]

    if from_physical == to_physical:
        # ONE table on both ends. Ossie allows it; ThoughtSpot has no
        # self-join in any spelling (13125 for a table against an alias of
        # itself, 14565 for a table against itself), so there is no TML to
        # write. Emitting it anyway produced a Model the target platform
        # refuses to import, with nothing said here about why.
        #
        # Not conditioned on the two DATASETS differing, which is how this
        # guard was first written. That excluded the plainest case of all --
        # a dataset related to itself, `from` and `to` the same name -- which
        # then sailed through and emitted `[EMPLOYEE::MGR_ID] =
        # [EMPLOYEE::ID]`, the 14565 refusal exactly. One physical table on
        # both ends is the whole cause; how many datasets sit over it is not
        # part of it.
        log.add(
            code="TS-JOIN-SELF-UNWRITABLE",
            severity=Severity.ERROR,
            message=(
                f"relationship {rel.get('name')!r} runs "
                + (f"from dataset {from_prefix!r} to itself"
                   if from_prefix == to_prefix
                   else f"between datasets {from_prefix!r} and {to_prefix!r}, "
                        f"which share the table {from_physical!r}")
                + f"; ThoughtSpot does not support a self-join in any form, so "
                  f"no join is written for it"
            ),
            object_ref=f"relationship:{rel.get('name')}",
            remedy=(
                "Model the hierarchy with one table per level, each joined to a "
                "distinct table, or keep the relationship outside ThoughtSpot. "
                "Both datasets are still emitted as model tables; without this "
                "join nothing connects them."
            ),
        )
        return from_prefix, None, None

    if cardinality not in WRITABLE_CARDINALITIES:
        # Not a join type question. ThoughtSpot refuses the CARDINALITY
        # itself (see WRITABLE_CARDINALITIES for the probe), so there is no
        # join to give a type to, and any type chosen writes a Model the
        # platform will not import. Same shape as the self-join guard above.
        log.add(
            code="TS-JOIN-CARDINALITY-UNWRITABLE",
            severity=Severity.ERROR,
            message=(
                f"relationship {rel.get('name')!r} declares cardinality "
                f"{cardinality!r}, which ThoughtSpot does not accept on a join "
                f"(it allows only {', '.join(sorted(WRITABLE_CARDINALITIES))}); "
                f"no join is written for it"
            ),
            object_ref=f"relationship:{rel.get('name')}",
            remedy=(
                "Model the many-to-many through a bridge table, joined to each "
                "side many-to-one, or keep the relationship outside ThoughtSpot."
            ),
        )
        return from_prefix, None, None

    # Below the guards above, deliberately. An assumption reported for a join
    # that is then not written is noise carrying a false remedy -- it told
    # the author to set `type` on a join that is not in the output.
    join_type = _join_type_for(
        payload.get(RELATIONSHIP_STASH_TYPE), cardinality, log,
        name=rel.get("name"), object_ref=f"relationship:{rel.get('name')}",
    )

    live_name = rel.get("name")
    stashed_referencing_join = payload.get(RELATIONSHIP_STASH_REFERENCING_JOIN)
    if stashed_referencing_join and stashed_referencing_join != live_name:
        log.add(
            code="TS-JOIN-REFERENCING-JOIN-STALE",
            severity=Severity.WARNING,
            message=(
                f"relationship {live_name!r} has a stashed referencing_join "
                f"{stashed_referencing_join!r}, but that no longer matches the "
                f"relationship's own current name -- it was renamed since the "
                f"stash was written, so the stashed Table joins_with[] reference "
                f"is dropped; an inline join is emitted instead, named on the "
                f"next TML -> Ossie pass from its from/to datasets like a "
                f"hand-authored relationship would be"
            ),
            object_ref=f"relationship:{live_name}",
        )
        stashed_referencing_join = None

    if stashed_referencing_join:
        # `with` is COMPULSORY on every `model_tables[].joins[]` entry, including
        # a referencing one -- the `referencing_join` pointer names the Table's
        # `joins_with[]` entry, it does not replace the target. Omitting it
        # produced a document that passes the Ossie schema, passes upstream's
        # `validation/validate.py`, and is REFUSED by ThoughtSpot itself:
        #   Compulsory Field worksheet->model_tables(2nd)->joins(1st)->with
        #   is not populated.
        # Found by importing a converted real model, which is the only check
        # that exercises the actual target platform.
        model_join_entry: dict = {
            "with": to_prefix, "referencing_join": stashed_referencing_join,
        }
        if payload.get(RELATIONSHIP_STASH_JOIN_SHAPE) == "referencing_with_inline_attrs":
            model_join_entry["type"] = join_type
            model_join_entry["cardinality"] = cardinality
        joins_with_entry = {
            "name": stashed_referencing_join,
            # PHYSICAL, not the dataset name. A `joins_with[]` entry lives on
            # the Table, which has no knowledge of the aliases a model gives
            # it; naming an alias here is rejected by ThoughtSpot.
            "destination": {"name": to_physical},
            "on": on_expression,
            "type": join_type,
            "cardinality": cardinality,
        }
        return from_prefix, model_join_entry, joins_with_entry

    return from_prefix, {
        "with": to_prefix, "on": on_expression, "type": join_type, "cardinality": cardinality,
    }, None


def _join_entry_for_unrepresentable(entry: dict, log: IssueLog) -> tuple[str, dict]:
    """One `unrepresentable_joins[]` stash entry -> `(from_prefix, inline join
    entry)` -- these carry the verbatim `on_expression` unconditionally (they
    exist only because their condition has no equality pair at all), so the
    join is restored exactly rather than approximated."""
    from_prefix = entry.get("from") or ""
    to_prefix = entry.get("to") or ""
    on_expression = entry.get(RELATIONSHIP_STASH_ON_EXPRESSION) or ""
    cardinality = entry.get(RELATIONSHIP_STASH_CARDINALITY) or "MANY_TO_ONE"
    join_type = _join_type_for(
        entry.get(RELATIONSHIP_STASH_TYPE), cardinality, log,
        name=f"{from_prefix} -> {to_prefix}",
        # Distinct from a real relationship's `relationship:<name>`, which is
        # auto-named `<from>_to_<to>` by exactly this pattern -- an
        # unrepresentable join and a real one for the same pair would
        # otherwise share an object_ref and read as one object.
        object_ref=f"unrepresentable_join:{from_prefix}_to_{to_prefix}",
    )
    return from_prefix, {
        "with": to_prefix, "on": on_expression, "type": join_type, "cardinality": cardinality,
    }


def build_model(semantic_model: dict, tables: Sequence[TmlDocument], log: IssueLog) -> TmlDocument:
    """One Ossie semantic model -> one ThoughtSpot `model:` TML document.

    `semantic_model` is the Ossie document root itself (apache/ossie#383): its
    extra `version` key is simply never read here.

    `tables` are the already-built Table/SQL-View documents for this model's
    datasets (`build_table`, called once per dataset) -- consulted here, by
    name, rather than re-derived, so a physical field's `column_id` always
    references a column that genuinely exists on the document a Model import
    would actually load (tables are emitted, and known, before the
    model that references them).
    """
    model_payload = stash.read_stash(semantic_model)
    live_model_name = semantic_model.get("name") or "<unnamed>"
    model_name = _restore_tml_name(
        model_payload, live_model_name, log, object_ref=f"model:{live_model_name}"
    )
    object_ref = f"model:{model_name}"
    body: dict = {"name": model_name}

    description = semantic_model.get("description")
    if description:
        body["description"] = description

    if semantic_model.get("ai_context") is not None:
        log.add(
            code="TS-MODEL-AI-CONTEXT-UNSUPPORTED",
            severity=Severity.WARNING,
            message=(
                "model-scope ai_context has no home in Model TML -- ThoughtSpot's "
                "model-scope Spotter instructions are configured outside the TML "
                "document; it is not carried into the model"
            ),
            object_ref=object_ref,
        )

    datasets = semantic_model.get("datasets") or []
    tables_by_name = {t.body.get("name"): t for t in tables}

    model_tables: list[dict] = []
    #: Every `formulas[].id` handed out, across all FOUR sources: preserved from
    #: a field or metric stash, preserved from the model-scope unsurfaced-formula
    #: stash, minted from a display name, and minted for an unattributed formula.
    #: Every PRESERVED id is reserved FIRST, below, so that a minted one can
    #: never take an id a source cross-reference already names.
    #:
    #: The unsurfaced ids belong here and were missing: they are preserved, so
    #: `_allocate_formula_id` returns early for them and never reserves them,
    #: and their loop runs AFTER the minting loops. An Ossie document that gained
    #: a field by hand -- the point of a portable format -- whose display name
    #: normalises onto a hidden helper's id (a field "Revenue" against a stashed
    #: `formula_revenue`) emitted TWO `formulas[]` entries with one id, silently:
    #: no issue, exit 0, and every `[formula_revenue]` reference in the model
    #: thereafter ambiguous. ThoughtSpot resolves an ambiguous bracket reference
    #: as search tokens rather than failing, so it imports and means something
    #: else.
    taken_formula_ids: set[str] = {
        preserved_id
        for holder in (
            [f for d in datasets for f in d.get("fields") or []]
            + [m for d in datasets for m in d.get("metrics") or []]
            + list(semantic_model.get("metrics") or [])
        )
        for preserved_id in [stash.read_stash(holder).get(FIELD_STASH_FORMULA_ID)]
        if preserved_id
    } | {
        entry["id"]
        for entry in model_payload.get(MODEL_STASH_UNSURFACED_FORMULAS) or []
        if isinstance(entry, dict) and entry.get("id")
    }
    model_tables_by_prefix: dict[str, dict] = {}
    table_doc_by_prefix: dict[str, TmlDocument | None] = {}

    for dataset in datasets:
        dataset_prefix = dataset.get("name") or "<unnamed>"
        ds_payload = stash.read_stash(dataset)
        table_ref = _table_name(dataset, ds_payload)
        # SELF-VERIFYING, not stash-if-present. `tml_to_ossie._build_dataset`
        # writes the Ossie dataset's `name` FROM this alias, so the two agree
        # unless the document has been edited since -- which makes
        # `stashed == dataset["name"]` the currency check, the same shape
        # `RELATIONSHIP_STASH_REFERENCING_JOIN` already uses.
        #
        # Without it, renaming a dataset emitted a model whose model_tables[]
        # carried the OLD alias while every `column_id` and join target was
        # built from the NEW name: the references dangled, and nothing said so.
        # (`DATASET_STASH_ALIAS` was classified INFORMATION_ONLY -- "no Ossie
        # counterpart to diverge from" -- which is what let this through.)
        alias = ds_payload.get(DATASET_STASH_ALIAS)
        if alias is not None and alias != dataset.get("name"):
            log.add(
                code="TS-DATASET-ALIAS-STALE",
                severity=Severity.WARNING,
                message=(
                    f"dataset {dataset_prefix!r} has a stashed alias {alias!r} that "
                    f"no longer matches its own name; it was renamed since the "
                    f"stash was written, so the live name is used as the "
                    f"model_tables[] alias instead -- keeping the stale one would "
                    f"leave every reference to this dataset pointing at nothing"
                ),
                object_ref=f"dataset:{dataset_prefix}",
            )
            alias = dataset.get("name")
        table_doc = tables_by_name.get(table_ref)
        table_doc_by_prefix[dataset_prefix] = table_doc
        if table_doc is None:
            log.add(
                code="TS-MODEL-TABLE-MISSING",
                severity=Severity.ERROR,
                message=(
                    f"dataset {dataset_prefix!r} references table {table_ref!r}, "
                    f"but no matching document was supplied in `tables`; the "
                    f"model_tables[] entry is still emitted by name, but none of "
                    f"this dataset's fields can be validated or surfaced"
                ),
                object_ref=f"dataset:{dataset_prefix}",
            )

        table_entry: dict = {"name": table_ref}
        if alias:
            table_entry["alias"] = alias
        # Two entries naming one table must be told apart by their aliases --
        # `model_tables[].joins[].with` and every `[PREFIX::Column]` reference
        # resolve by alias-or-name, so an undistinguished pair is ambiguous on
        # import. Found while fixing the duplicate-Table-document defect: the
        # aliased case is the normal self-join and is fine; this is the case
        # where the aliases did not survive.
        clash = next(
            (e for e in model_tables
             if e["name"] == table_entry["name"]
             and e.get("alias") == table_entry.get("alias")),
            None,
        )
        if clash is not None:
            log.add(
                code="TS-MODEL-TABLE-ENTRY-AMBIGUOUS",
                severity=Severity.ERROR,
                message=(
                    f"datasets {dataset_prefix!r} and an earlier one both resolve "
                    f"to table {table_ref!r} with the same alias "
                    f"({table_entry.get('alias')!r}); model_tables[] entries are "
                    f"referenced by alias-or-name, so the two are indistinguishable "
                    f"and every reference to either is ambiguous on import"
                ),
                object_ref=f"dataset:{dataset_prefix}",
                remedy=(
                    "Give the datasets distinct aliases, or a distinct source "
                    "table each if they are not a self-join."
                ),
            )
        model_tables.append(table_entry)
        model_tables_by_prefix[dataset_prefix] = table_entry

    field_index = _build_field_index(datasets)
    source_index = _build_source_column_index(table_doc_by_prefix)
    pre_aggregated = _pre_aggregated_measure_columns(table_doc_by_prefix)
    resolve_field = field_index.get
    # A field expression refers to source columns, not to other fields
    # (core-spec, Name Resolution). Declared physical fields stay a legacy
    # fallback (see `_field_expression_resolver`), so field expressions see
    # these bindings, which are complete before any field is built. Computed
    # fields are added only to `field_bindings`, for metrics: adding them to
    # what field expressions see, as each field was built, let a field
    # resolve a computed field declared before it but not one declared after.
    physical_bindings: dict[tuple[str, str], str] = {}
    for ds in datasets:
        ds_name = _declared_name(ds)
        for field in ds.get("fields") or []:
            field_name = _declared_name(field)
            if ds_name is None or field_name is None:
                continue
            binding = field_index.get(f"{ds_name}.{field_name}")
            if binding is not None:
                physical_bindings[(ds_name, field_name)] = (
                    identifiers.format_column_ref(*binding))
    field_bindings = dict(physical_bindings)
    metric_bindings: dict[tuple[str, str], str] = {}

    allocator = _DisplayNameAllocator()
    columns: list[dict] = []
    formulas: list[dict] = []

    for dataset in datasets:
        dataset_prefix = dataset.get("name") or "<unnamed>"
        dataset_name = _declared_name(dataset)
        table_doc = table_doc_by_prefix.get(dataset_prefix)
        for field in dataset.get("fields") or []:
            built = _build_field(
                field, dataset_prefix, table_doc, allocator,
                _field_expression_resolver(source_index, field_index, dataset_prefix),
                log, resolve_reference=_scoped_reference_resolver(
                    dataset, physical_bindings, table_doc, field_expression=True),
            )
            if built is None:
                continue
            columns_entry, formulas_entry = built
            columns.append(columns_entry)
            if formulas_entry is not None:
                _allocate_formula_id(
                    formulas_entry, columns_entry, taken_formula_ids, log,
                    preserved=formulas_entry["id"] in taken_formula_ids
                    and stash.read_stash(field).get(FIELD_STASH_FORMULA_ID) == formulas_entry["id"],
                )
                formulas.append(formulas_entry)
            field_name = _declared_name(field)
            if dataset_name is None or field_name is None:
                continue
            if formulas_entry is not None:
                field_bindings[(dataset_name, field_name)] = f"[{formulas_entry['id']}]"
            else:
                field_bindings[(dataset_name, field_name)] = f"[{columns_entry['column_id']}]"

    for dataset in datasets:
        dataset_metrics = dataset.get("metrics") or []
        if not dataset_metrics:
            continue
        # A dataset-scoped metric is built exactly as a model-scoped one is,
        # against a resolver scoped to its own dataset. Until
        # apache/ossie-converters#101 these were dropped wholesale, before
        # any expression was looked at, so a metric that resolves perfectly
        # well went the same way as one that cannot be built at all. Each
        # metric now reports its own outcome.
        dataset_prefix = dataset.get("name") or "<unnamed>"
        for metric in dataset_metrics:
            metric_ref = f"metric:{metric.get('name') or '<unnamed>'}"

            def _report_undeclared(column: str, _ref: str = metric_ref) -> None:
                log.add(
                    code="TS-METRIC-SOURCE-COLUMN-UNDECLARED",
                    severity=Severity.ERROR,
                    message=(
                        f"source column {column!r} is referenced but dataset "
                        f"{dataset_prefix!r} does not declare it as a field, so no "
                        f"table column was built for it. One cannot be built here "
                        f"either: the document states no datatype for a column it "
                        f"never declares, and this converter does not invent one. "
                        f"Declare it as a field to include this metric"
                    ),
                    object_ref=_ref,
                )

            source_measure = _pre_aggregated_source_measure(metric)
            if source_measure is not None:
                # A pre-aggregated measure is a COLUMN in ThoughtSpot, never
                # a formula: there is no formula syntax for "hand this to the
                # platform's own measure function". `_build_metric`'s "always
                # a formula" rule is the one shape that cannot express this
                # one, so the column is built here instead.
                # The metric's own datatype decides this, and it is checked
                # before the index is consulted. Asking the index first let a
                # metric ride a column minted for a SIBLING metric that AGGs
                # the same measure, taking that sibling's type -- so the same
                # document refused or accepted the metric depending on the
                # order the metrics were declared in.
                _data_type, reason = _pre_aggregated_data_type(metric)
                metric_ref = f"metric:{metric.get('name') or '<unnamed>'}"
                if reason == "unknown":
                    log.add(
                        code="TS-METRIC-DATATYPE-UNKNOWN",
                        severity=Severity.ERROR,
                        message=(
                            f"metric declares datatype "
                            f"{metric.get('datatype')!r}, which is not a "
                            f"recognised Ossie datatype. It composes source "
                            f"measure {source_measure!r} with AGG(), which "
                            f"ThoughtSpot carries as a pre-aggregated measure "
                            f"column, and that column's type can come only "
                            f"from this metric. The metric is refused rather "
                            f"than typed by guesswork. Give it a datatype "
                            f"Ossie recognises"
                        ),
                        object_ref=metric_ref,
                    )
                    continue
                column_display = pre_aggregated.get(
                    f"{dataset_prefix}.{source_measure}")
                if reason == "absent" or column_display is None:
                    log.add(
                        code="TS-METRIC-SOURCE-MEASURE-UNTYPED",
                        severity=Severity.ERROR,
                        message=(
                            f"metric composes source measure {source_measure!r} "
                            f"with AGG(), which ThoughtSpot carries as a "
                            f"pre-aggregated measure column. No such column "
                            f"could be built for this metric: it declares no "
                            f"datatype, and the document states one nowhere "
                            f"else, or dataset {dataset_prefix!r} declares "
                            f"{source_measure!r} as a field, which a source "
                            f"measure may not be. Give the metric a datatype"
                        ),
                        object_ref=metric_ref,
                    )
                    continue
                table_name = dataset_prefix
                payload = stash.read_stash(metric)
                live_name = metric.get("name") or "<unnamed>"
                display_name = _restore_tml_name(
                    payload, live_name, log, object_ref=f"metric:{live_name}",
                )
                metric_object_ref = f"metric:{display_name}"
                entry = {
                    "name": allocator.allocate(
                        display_name, log, object_ref=metric_object_ref,
                    ),
                    "column_id": f"{table_name}::{column_display}",
                    "properties": {
                        "column_type": "MEASURE",
                        # A model column at AGGREGATE must sit on a table
                        # column that is AGGREGATE too, which
                        # `_mint_pre_aggregated_measures` has just made it.
                        "aggregation": "AGGREGATE",
                        "index_type": "DONT_INDEX",
                    },
                }
                description = metric.get("description")
                if description:
                    entry["description"] = description
                columns.append(entry)
                # A model-scoped AGG of this metric reads the column. A formula
                # over a pre-aggregated column compiles to AGG(column) in the
                # consuming query (live-probed on a cluster against a Snowflake
                # semantic view), which is what AGG(dataset.metric) means.
                if (isinstance(metric.get("name"), str) and _declared_name(dataset)
                        and _portable_says_agg_source(metric, source_measure)):
                    metric_bindings[(_declared_name(dataset), metric["name"])] = (
                        f"[{entry['column_id']}]"
                    )
                continue

            resolve_in_dataset = _dataset_scoped_resolver(
                field_index, dataset_prefix, source_index, _report_undeclared,
            )
            built = _build_metric(
                metric, allocator, resolve_in_dataset, log,
                resolve_reference=_scoped_reference_resolver(
                    dataset, field_bindings, table_doc_by_prefix.get(dataset_prefix),
                    on_undeclared_source_column=_report_undeclared),
                dataset_name=dataset_prefix,
            )
            if built is None:
                continue
            formulas_entry, columns_entry = built
            _allocate_formula_id(
                formulas_entry, columns_entry, taken_formula_ids, log,
                preserved=stash.read_stash(metric).get(FIELD_STASH_FORMULA_ID)
                == formulas_entry["id"],
            )
            formulas.append(formulas_entry)
            columns.append(columns_entry)
            # What a model-scoped AGG(dataset.metric) names: read after the
            # id is allocated, since allocation may rename it. Only a formula
            # that carries its own aggregate: a reference reads the formula's
            # expression, never its column's aggregation, so a metric whose
            # aggregate was split onto the column would be read row by row.
            if (isinstance(metric.get("name"), str) and _declared_name(dataset)
                    and _formula_carries_its_aggregate(metric)):
                metric_bindings[(_declared_name(dataset), metric["name"])] = (
                    f"[{formulas_entry['id']}]"
                )

    def resolve_metric(parts: tuple[str, ...]) -> str | None:
        """`AGG(dataset.metric)`: a dataset-scoped metric built as a formula.

        A dataset metric built as a formula that carries its own aggregate
        binds to the formula, and one carried as a pre-aggregated column
        (`AGG(source.measure)`) to that column. Any other metric, or one that
        failed to build, has no binding, so the reference is unresolved
        rather than read row by row.
        """
        if len(parts) != 2:
            return None
        # Counted over every declared metric, not only those bound: a binding
        # is stored by exact name, so a second metric of the same name
        # overwrites the first, and which one wins depends on order.
        declared = [
            (owner, metric.get("name"))
            for dataset in semantic_model.get("datasets") or []
            if isinstance(dataset, dict) and (owner := _declared_name(dataset))
            for metric in dataset.get("metrics") or []
            if isinstance(metric, dict) and isinstance(metric.get("name"), str)
        ]
        if sum(
            1 for owner, name in declared
            if _identifier_matches(parts[0], owner) and _identifier_matches(parts[1], name)
        ) > 1:
            return None
        candidates = [
            value for (owner, name), value in metric_bindings.items()
            if _identifier_matches(parts[0], owner) and _identifier_matches(parts[1], name)
        ]
        return candidates[0] if len(candidates) == 1 else None

    for metric in semantic_model.get("metrics") or []:
        built = _build_metric(
            metric, allocator, resolve_field, log,
            resolve_reference=_scoped_reference_resolver(None, field_bindings),
            resolve_metric=resolve_metric,
        )
        if built is None:
            continue
        formulas_entry, columns_entry = built
        _allocate_formula_id(
            formulas_entry, columns_entry, taken_formula_ids, log,
            preserved=stash.read_stash(metric).get(FIELD_STASH_FORMULA_ID) == formulas_entry["id"],
        )
        formulas.append(formulas_entry)
        columns.append(columns_entry)

    for entry in model_payload.get(MODEL_STASH_UNSURFACED_FORMULAS) or []:
        # Re-emitted with NO surfacing columns[] entry, because that is what
        # they were: internal helpers other formulas reference. Giving them one
        # -- as the unattributed-formula path deliberately does -- would make a
        # formula the source kept private visible to users.
        #
        # The id is preserved rather than re-minted: it is what the surviving
        # references name, and re-minting it from the display name is exactly
        # how `[formula__startDate]` came back pointing at nothing.
        unsurfaced_entry = {
            "id": entry.get("id") or _formula_id_from(entry.get("name") or "formula"),
            "name": entry.get("name") or "",
            "expr": entry.get("expr") or "",
        }
        _allocate_formula_id(unsurfaced_entry, None, taken_formula_ids, log, preserved=True)
        formulas.append(unsurfaced_entry)

    for entry in model_payload.get(MODEL_STASH_UNATTRIBUTED_FORMULAS) or []:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("name", ""), str)
            or not isinstance(entry.get("expr") or "", str)
            or not isinstance(entry.get(FIELD_STASH_FORMULA_NAME) or "", str)
        ):
            # `_formula_id_from` normalises the display name and raises a bare
            # TypeError on anything that is not a string. A hand-written
            # object-form payload gets its scalars typed by the YAML loader,
            # so an unquoted name like `2024` arrives as an int. Report and
            # skip rather than abort the whole model for one entry.
            #
            # All three texts, not just the name: each reaches a string-only
            # operation further down this loop, and each was measured doing it
            # bare (christianeu-db's review on PR #137). `expr` ends in
            # `TypeError: 'int' object is not iterable` and the stashed
            # formula name in `AttributeError: 'int' object has no attribute
            # 'strip'` -- both escape the CLI's handler and print a traceback,
            # which is the one thing this reader promises not to do.
            log.add(
                code="TS-MODEL-UNATTRIBUTED-FORMULA-MALFORMED",
                severity=Severity.WARNING,
                message=(
                    "a stashed unattributed formula is not a mapping whose "
                    "name, expression and stashed formula name are all text, "
                    "so it is skipped; the formula it described is not restored"
                ),
                object_ref=object_ref,
            )
            continue
        # A formula spanning two or more Ossie datasets has no single
        # dataset to belong to, which is exactly why the forward direction
        # could not turn it into an ordinary Ossie field -- but a TML
        # formula's surfacing columns[] entry was never tied to a dataset
        # in the first place (`formula_id` + `properties`, no
        # `column_id`), so nothing here actually stops the formula from
        # being surfaced normally. An earlier revision re-emitted only the
        # bare formulas[] entry with no surfacing columns[] entry at all --
        # which, by ThoughtSpot's own visibility rule (a formulas[] entry
        # with no columns[] entry referencing it is not surfaced), silently
        # made a formula that WAS visible in the source unreachable in the
        # rebuilt model, while the issue it raised said only that column
        # properties were lost -- a materially smaller claim than what
        # actually happened. Restoring the surfacing entry (using the
        # stashed properties verbatim, filtered the same way every other
        # surfaced field's properties are) fixes the cause rather than
        # rewording the symptom, and needs no issue at all: nothing is lost
        # once the formula is surfaced.
        raw_name = entry.get("name") or "<unnamed>"
        object_ref = f"formula:{raw_name}"
        column_name = allocator.allocate(raw_name, log, object_ref=object_ref)
        # The formula's OWN name, independent of the column's display name
        # (see FIELD_STASH_FORMULA_NAME): what a SIBLING formula's
        # `[formula_X]` cross-reference is matched against on the
        # name-fallback path in `_rewrite_formula_references`. Minting the
        # id from `column_name` instead (as an earlier revision did) fixed
        # the column's own display but silently broke that reference: this
        # formula stopped being findable under the name any other formula
        # in the source document actually referenced it by.
        #
        # Allocated separately from `column_name` only when the two texts
        # differ. When they agree (the common case, and every stash
        # payload written before FIELD_STASH_FORMULA_NAME existed, where
        # this falls back to `raw_name` itself), the first allocation
        # already reserved that text in `_DisplayNameAllocator`'s one pool
        # shared by columns[] and formulas[] combined; allocating it a
        # second time would read as a self-collision against itself and
        # rename it with a spurious suffix and a spurious
        # TS-MODEL-DISPLAY-NAME-COLLISION issue.
        formula_name_raw = entry.get(FIELD_STASH_FORMULA_NAME) or raw_name
        if formula_name_raw.strip().casefold() == raw_name.strip().casefold():
            formula_name = column_name
        else:
            # object_ref names the FORMULA this allocation is for, not the
            # column: `raw_name` is the column's display name by this
            # point (jbonofre's review on PR #475), and a
            # TS-MODEL-DISPLAY-NAME-COLLISION logged against it would point
            # a maintainer at the wrong object when `formula_name_raw`
            # collides with something the column's own name does not.
            formula_name = allocator.allocate(
                formula_name_raw, log, object_ref=f"formula:{formula_name_raw}"
            )
        # `or ""`, not `.get("expr", "")`: an explicit `expr: null` is a
        # present key, so the two-argument default never fires and None would
        # reach the same non-iterable failure an int does.
        expr = entry.get("expr") or ""
        formula_id = _formula_id_from(formula_name)
        # Raw, unwrapped `expr` -- see the matching comment in _build_field.
        unattributed_entry = {"id": formula_id, "name": formula_name, "expr": expr}
        # The THIRD source of ids. It minted and appended directly, so a pure
        # round trip of a valid document could still emit duplicates -- the
        # unattributed stash keeps only name and expr, dropping the original id.
        _allocate_formula_id(unattributed_entry, None, taken_formula_ids, log)
        formulas.append(unattributed_entry)
        stashed_properties = entry.get(FIELD_STASH_COLUMN_PROPERTIES) or {}
        properties = _drop_never_emit_true_properties(
            dict(stashed_properties), log, object_ref=object_ref
        )
        properties.setdefault("column_type", "ATTRIBUTE")
        # unattributed_entry["id"], not the pre-allocation `formula_id` local:
        # `_allocate_formula_id` just above mutates `unattributed_entry["id"]`
        # in place on a collision, and was called with `columns_entry=None`
        # because this columns[] entry does not exist yet to hand it, so its
        # own `formula_id in sync` half never ran. Reading the stale local
        # here (jbonofre's review on PR #475) pointed the surfacing column at
        # whichever OTHER formula's id it collided with, instead of at its own
        # renamed one.
        columns.append(
            {"name": column_name, "formula_id": unattributed_entry["id"], "properties": properties}
        )

    # Every formula's final id is only fully known once every field, metric
    # and unattributed formula above has been assigned one -- a formula
    # earlier in this list can be cross-referenced by one built later (or
    # vice versa; declaration order inside model.formulas[] carries no
    # ordering guarantee for this converter's own consumers). So the
    # cross-reference rewrite and the block-scalar wrap
    # both happen here, once, over the now-complete list, rather than
    # per-formula while it was being built above.
    formula_id_by_normalised_name = {
        _normalise_or_self(entry["name"]): entry["id"] for entry in formulas
    }
    for entry in formulas:
        rewritten = _rewrite_formula_references(
            entry["expr"], formula_id_by_normalised_name,
            frozenset(e["id"] for e in formulas), log,
            object_ref=f"formula:{entry['name']}",
        )
        entry["expr"] = _maybe_block_scalar(rewritten)

    covered_columns_by_dataset: dict[str, list[set]] = {}
    # Dataset name -> the table it sits on. They differ only where the model
    # aliases a table; `table_doc_by_prefix` already holds one Table document
    # per PHYSICAL table, shared by every alias of it.
    physical_by_prefix = {
        prefix: (doc.body.get("name") or prefix)
        for prefix, doc in table_doc_by_prefix.items()
        if doc is not None
    }

    for rel in semantic_model.get("relationships") or []:
        from_prefix, join_entry, joins_with_entry = _join_entry_for_relationship(
            rel, log, physical_by_prefix,
        )
        if join_entry is None:
            continue
        target = model_tables_by_prefix.get(from_prefix)
        if target is None:
            log.add(
                code="TS-MODEL-RELATIONSHIP-UNKNOWN-FROM",
                severity=Severity.ERROR,
                message=(
                    f"relationship {rel.get('name')!r} names `from` dataset "
                    f"{from_prefix!r}, which is not one of this model's datasets; "
                    f"the join is dropped"
                ),
                object_ref=f"relationship:{rel.get('name')}",
            )
            continue
        target.setdefault("joins", []).append(join_entry)
        if joins_with_entry is not None:
            # `table_doc_by_prefix` holds the same TmlDocument objects the
            # caller's own `tables` sequence does -- `TmlDocument` is frozen,
            # but its `body` dict is not, so appending here is visible in
            # the final DocumentSet without build_model needing to return
            # anything beyond the Model document it already does.
            from_table_doc = table_doc_by_prefix.get(from_prefix)
            if from_table_doc is not None:
                from_table_doc.body.setdefault("joins_with", []).append(joins_with_entry)
        # Read the cardinality actually emitted, including native metadata
        # fallbacks. A witnessed legacy swap reverses the arrays as well as
        # the endpoints, so attach each key to its emitted one side.
        native_join = joins_with_entry or join_entry
        cardinality = native_join["cardinality"]
        swapped = from_prefix != rel.get("from")
        source_columns = rel.get("to_columns" if swapped else "from_columns")
        target_columns = rel.get("from_columns" if swapped else "to_columns")
        if cardinality in ("ONE_TO_MANY", "ONE_TO_ONE") and source_columns:
            covered_columns_by_dataset.setdefault(from_prefix, []).append(set(source_columns))
        if cardinality in ("MANY_TO_ONE", "ONE_TO_ONE") and target_columns:
            covered_columns_by_dataset.setdefault(join_entry["with"], []).append(set(target_columns))

    for entry in model_payload.get(MODEL_STASH_UNREPRESENTABLE_JOINS) or []:
        from_prefix, join_entry = _join_entry_for_unrepresentable(entry, log)
        target = model_tables_by_prefix.get(from_prefix)
        if target is None:
            log.add(
                code="TS-MODEL-RELATIONSHIP-UNKNOWN-FROM",
                severity=Severity.ERROR,
                message=(
                    f"an unrepresentable join names `from` dataset {from_prefix!r}, "
                    f"which is not one of this model's datasets; the join is dropped"
                ),
                object_ref=f"dataset:{from_prefix}",
            )
            continue
        target.setdefault("joins", []).append(join_entry)

    # Dataset-level mapping's `primary_key`/`unique_keys` rows: TML has no key
    # declaration anywhere (neither Table nor Model), so a declared key's only
    # possible home on the way back is a relationship whose one-side columns
    # cover it -- see the construct-mapping document's own worked example,
    # where a single-dataset model's unused `primary_key` is exactly this
    # loss. A key a relationship *does* cover needs no issue: the
    # relationship (already restored above) carries the same fact.
    for dataset in datasets:
        dataset_prefix = dataset.get("name") or "<unnamed>"
        covered = covered_columns_by_dataset.get(dataset_prefix, [])
        declared_keys: list[tuple[str, list[str]]] = []
        primary_key = dataset.get("primary_key")
        if primary_key:
            declared_keys.append(("primary_key", list(primary_key)))
        for index, unique_key in enumerate(dataset.get("unique_keys") or []):
            if unique_key:
                declared_keys.append((f"unique_keys[{index}]", list(unique_key)))
        for key_label, key_columns in declared_keys:
            key_set = set(key_columns)
            if any(key_set <= c for c in covered):
                continue
            log.add(
                code="TS-MODEL-DATASET-KEY-UNUSED",
                severity=Severity.WARNING,
                message=(
                    f"dataset {dataset_prefix!r} declares {key_label} "
                    f"{key_columns!r}, but no emitted relationship's one-side join columns cover it; "
                    f"TML has no key declaration anywhere, so this key has nowhere "
                    f"to go and is dropped"
                ),
                object_ref=f"dataset:{dataset_prefix}",
            )

    body["model_tables"] = model_tables
    if columns:
        body["columns"] = columns
    if formulas:
        body["formulas"] = formulas

    model_properties = model_payload.get(MODEL_STASH_MODEL_PROPERTIES)
    if model_properties:
        body["properties"] = dict(model_properties)

    for stash_key in (
        MODEL_STASH_PARAMETERS, MODEL_STASH_FILTERS, MODEL_STASH_COLUMN_GROUPS,
        MODEL_STASH_LESSON_PLANS, MODEL_STASH_ACTION_OBJECT_ASSOCIATIONS, MODEL_STASH_CONSTRAINTS,
    ):
        value = model_payload.get(stash_key)
        if value:
            body[stash_key] = value

    model_joins_with = model_payload.get(MODEL_STASH_MODEL_JOINS_WITH)
    if model_joins_with:
        # Restored under the bare TML key `joins_with` -- `model_` in the
        # stash key only disambiguates it from a *Table* document's own,
        # differently-scoped `joins_with[]` inside the same payload namespace.
        body["joins_with"] = model_joins_with

    # `guid` is never restored -- it is raw cluster identity. `obj_id` is, and
    # the difference is the point: it is the handle ThoughtSpot uses to
    # recognise this as the SAME object on re-import, including in another
    # environment, so keeping it is what makes the round trip an update
    # rather than a duplicate.
    return TmlDocument(
        kind="model", body=body, guid=None,
        obj_id=model_payload.get(MODEL_STASH_OBJ_ID),
    )


# ---------------------------------------------------------------------------
# convert: the public Ossie -> TML entry point.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TmlConversion:
    """The result of one Ossie -> TML conversion.

    `documents` is the full TML document set -- one Model document plus one
    Table/SQL-View document per dataset, ready to serialise via
    `tml.dump_document_set`. `issues` is every declared loss and degradation
    raised while building it, mirroring `tml_to_ossie.OssieConversion`'s own
    shape in reverse.
    """

    documents: DocumentSet
    issues: IssueLog


def _allocate_formula_id(
    formulas_entry: dict, columns_entry: dict, taken: set[str], log: IssueLog,
    *, preserved: bool = False,
) -> None:
    """Give this formula an id no other formula in the model holds.

    `formulas[].id` comes from two places that share one namespace and neither
    of which checks the other: a PRESERVED source id (the stash), and one MINTED
    from the display name. Two ways for them to collide, both silent until now:

    - two display names folding to one minted id. `_DisplayNameAllocator` used
      to mask this by renaming one of the display names first, so narrowing its
      fold to what ThoughtSpot actually treats as equal -- correct in itself --
      exposed it;
    - a hand-authored metric whose minted id happens to equal a preserved one.

    A duplicate id makes every `[formula_X]` reference to it ambiguous, and
    ThoughtSpot resolves an ambiguous bracket reference by parsing it as search
    tokens rather than failing, so the import succeeds and the model is wrong.
    The surfacing column's `formula_id` is rewritten in lockstep, which is why
    this runs where both halves are in hand.
    """
    original = formulas_entry["id"]
    if preserved:
        # A preserved id must never be renamed: it is the identity a source
        # cross-reference was written against, and renaming it is what sends that
        # reference to whichever formula minted the same string. Resolving this by
        # processing order instead meant the FIELD loop, which runs first, could
        # hand a preserved metric's id to a newly added field.
        #
        # Not reserved here: the caller's opening sweep has already put EVERY
        # preserved id in `taken`, from all three preserved sources, before any
        # minting begins -- and doing it before minting is the part that matters,
        # which a reservation made at this point could not provide. That sweep is
        # the invariant this branch depends on, so it is where a fourth preserved
        # source has to be added; the unsurfaced-formula source was missing from
        # it, and adding a `taken.add` here would have masked that rather than
        # fixed it.
        return
    candidate, suffix = original, 1
    while candidate in taken:
        suffix += 1
        candidate = f"{original}_{suffix}"
    taken.add(candidate)
    if candidate == original:
        return
    log.add(
        code="TS-MODEL-FORMULA-ID-COLLISION",
        severity=Severity.WARNING,
        message=(
            f"formula {formulas_entry.get('name')!r} would take id {original!r}, "
            f"which another formula in this model already holds; it is emitted as "
            f"{candidate!r} instead, because a duplicate id makes every reference "
            f"to it ambiguous"
        ),
        object_ref=f"formula:{formulas_entry.get('name')}",
        remedy=(
            "Rename one of the colliding formulas if the generated id matters to "
            "a cross-reference written by hand."
        ),
    )
    formulas_entry["id"] = candidate
    if columns_entry is not None and columns_entry.get("formula_id") == original:
        columns_entry["formula_id"] = candidate


def _deduplicate_table_documents(
    tables: list[TmlDocument], log: IssueLog
) -> list[TmlDocument]:
    """One Table document per distinct table name, not one per dataset.

    An aliased self-join is N Ossie datasets over ONE warehouse table. Building
    a document per dataset emitted N documents of the same name, which
    `dump_document_set` then gave distinct FILEnames -- hiding the collision
    rather than surfacing it, and creating duplicate ThoughtSpot objects on
    import. The model side is already correct: `model_tables[]` carries one
    entry per dataset, each with its own alias, all naming the one table.

    Three things this deliberately refuses to merge, each of which the first
    version of this function got wrong and each of which silently corrupted the
    output rather than failing:

    - DIFFERENT KINDS. A Table and a SQL View are two different ThoughtSpot
      objects; merging them wrote `sql_view_columns` into a `table:` document,
      which is not valid TML. Two kinds under one name is a modelling error in
      the source document, so it is an ERROR and neither is merged away.
    - A CONFLICTING COLUMN. Columns are unioned by name because two aliases may
      surface different subsets of one table -- but a same-named column with a
      DIFFERENT body is not a subset difference, it is a contradiction. Taking
      the first silently bound the second dataset's field to the wrong
      warehouse column.
    - UNNAMED DOCUMENTS. Keying on a missing name merged every nameless
      document into one, because they all share the `<unnamed>` fallback.
    """
    by_name: dict[str, TmlDocument] = {}
    order: list[str] = []
    for table in tables:
        name = table.body.get("name")
        first = by_name.get(name)
        if first is None or not name or name == _UNNAMED_TABLE:
            # An unnamed document is never a merge candidate: `_table_name`'s
            # fallback is a shared literal, so two of them are not evidence of
            # one warehouse object. Keyed uniquely so both survive.
            key = name if (first is None and name and name != _UNNAMED_TABLE) else f"{name}\x00{len(order)}"
            by_name[key] = table
            order.append(key)
            continue

        if first.kind != table.kind:
            log.add(
                code="TS-TABLE-KIND-CONFLICT",
                severity=Severity.ERROR,
                message=(
                    f"two datasets resolve to {name!r} but one is a {first.kind} "
                    f"and the other a {table.kind}; these are different "
                    f"ThoughtSpot objects and cannot be one document, so both "
                    f"are emitted under the same name and the set will not import"
                ),
                object_ref=f"table:{name}",
                remedy=(
                    "Give the datasets distinct source tables, or make both the "
                    "same kind."
                ),
            )
            key = f"{name}\x00{len(order)}"
            by_name[key] = table
            order.append(key)
            continue

        column_key = _column_key_for(first.kind)
        existing = {c.get("name"): c for c in first.body.get(column_key) or []}
        for column in table.body.get(column_key) or []:
            column_name = column.get("name")
            previous = existing.get(column_name)
            if previous is None:
                first.body.setdefault(column_key, []).append(column)
                existing[column_name] = column
            elif any(
                previous.get(key) != column.get(key)
                and key in previous and key in column
                for key in _COLUMN_BINDING_KEYS
            ):
                log.add(
                    code="TS-TABLE-COLUMN-CONFLICT",
                    severity=Severity.ERROR,
                    message=(
                        f"two datasets resolve to {name!r} and both define column "
                        f"{column_name!r}, but differently; the first definition "
                        f"is emitted, so the second dataset's field reads the "
                        f"wrong warehouse column"
                    ),
                    object_ref=f"table:{name}",
                    remedy=(
                        "Make the two datasets agree on the column, or give them "
                        "distinct source tables."
                    ),
                )

        ignoring_columns = (
            {k: v for k, v in first.body.items() if k not in _COLUMN_KEYS},
            {k: v for k, v in table.body.items() if k not in _COLUMN_KEYS},
        )
        if ignoring_columns[0] != ignoring_columns[1]:
            differing = sorted(
                k for k in set(ignoring_columns[0]) | set(ignoring_columns[1])
                if ignoring_columns[0].get(k) != ignoring_columns[1].get(k)
            )
            log.add(
                code="TS-TABLE-ALIAS-BODY-DIVERGENT",
                severity=Severity.WARNING,
                message=(
                    f"two datasets resolve to {name!r} but describe it "
                    f"differently ({', '.join(differing)}); the first "
                    f"description is emitted and the second's is discarded "
                    f"(its columns are still merged in)"
                ),
                object_ref=f"table:{name}",
                remedy=(
                    "Make the aliased datasets agree, or give them distinct "
                    "source tables if they are genuinely different tables."
                ),
            )
    return [by_name[key] for key in order]


def _report_foreign_extensions(ossie_document: dict, log: IssueLog) -> None:
    """Report every vendor, other than this one, whose extensions are lost.

    The forward leg deliberately keeps other vendors' entries alongside its
    own (`stash.write_stash` splices rather than replaces), so a document
    that passed through here still carries whatever the converter before it
    stashed. The return leg has nowhere to put them: a TML document has no
    vendor-extension field in any spelling, so they end at this boundary.

    Reported once per vendor for the whole document, not once per object. A
    foreign converter typically stashes on every field it writes, and one
    issue per field would bury the rest of the log in a restatement of a
    single fact. The vendor name is what an author needs -- it says which
    tool's information will not survive the next hop.
    """
    vendors: dict[str, None] = {}

    # Iterative, with a visited set. Plain recursion made this reporting pass
    # the thing that FAILED the conversion: a document carrying a cycle (a
    # YAML alias produces one, and the safe loader really does build it) or
    # merely nested deeply raised RecursionError, which `cli.py` does not
    # catch -- so a document that converted before arrived as a bare
    # traceback. A pass that only reports must never do that.
    stack: list[object] = [ossie_document]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            for field in (EXTENSIONS_FIELD, EXTENSIONS_FIELD_RENAMED):
                extensions = node.get(field)
                if not isinstance(extensions, list):
                    continue
                for entry in extensions:
                    if not isinstance(entry, dict):
                        continue
                    vendor = entry.get("vendor_name")
                    if isinstance(vendor, str) and vendor != VENDOR_KEY:
                        vendors[vendor] = None
            for key, value in node.items():
                # Skipping the extensions list is an optimisation, not a
                # rule: `data` is vendor state, so an extensions field nested
                # under it is not one this document declares.
                if key not in (EXTENSIONS_FIELD, EXTENSIONS_FIELD_RENAMED) and isinstance(
                    value, (dict, list)
                ):
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(item for item in node if isinstance(item, (dict, list)))

    if not vendors:
        return
    log.add(
        code="TS-VENDOR-EXTENSIONS-DROPPED",
        severity=Severity.INFO,
        message=(
            f"the document carries custom_extensions owned by "
            f"{', '.join(sorted(vendors))}; ThoughtSpot TML has no vendor "
            f"extension field, so those entries are not carried into the "
            f"model and will not survive a conversion back to Ossie"
        ),
        object_ref=f"model:{ossie_document.get('name') or '<unnamed>'}",
    )


def convert(ossie_document: dict) -> TmlConversion:
    """Convert one Ossie document into one ThoughtSpot TML document set.

    An Ossie document carries exactly one semantic model, its fields at the
    document root (apache/ossie#383) -- which matches this converter's own
    opening rule, "One Ossie semantic model corresponds to 1 + N TML
    documents", with nothing left to choose between.

    A document still carrying the pre-#383 `semantic_model` wrapper is
    rejected by name rather than unwrapped. Reading its first entry would
    convert silently and quietly discard any later one, and a document old
    enough to have the wrapper is old enough that the rest of it may have
    moved too; saying so is more useful than a best-effort guess.

    Tables are built before the model (`build_table`, one per dataset) so
    `build_model` can validate every physical field's `column_id` against a
    Table document that genuinely exists -- the same ordering the model
    document itself enforces on its output (tables emitted, and known,
    before the model that references them).

    There is no separate `connection_name` parameter, unlike `build_table`
    directly: a dataset with no stashed connection name and no way to supply
    one here gets the same `TS-DATASET-CONNECTION-MISSING` issue `build_table`
    already raises for that case, naming the gap rather than inventing a
    connection.
    """
    # The mapping check comes first so `in` is a key test: on a str it would
    # be a substring match, and "semantic_model: ..." read as raw text would
    # raise the wrapper error instead of saying what is actually wrong. The
    # CLI already rejects a non-mapping before calling this, so this guard is
    # for library callers.
    if not isinstance(ossie_document, dict):
        raise ConversionError(
            f"the Ossie document must be a mapping, not "
            f"{type(ossie_document).__name__}"
        )
    if "semantic_model" in ossie_document:
        raise ConversionError(
            "the Ossie document uses the removed `semantic_model` wrapper; "
            "a document now carries one semantic model at its root "
            "(`version`, `name`, `datasets`, ...). Re-export it, or lift the "
            "single wrapper entry to the root, and convert again"
        )
    semantic_model = ossie_document
    if not semantic_model.get("datasets"):
        raise ConversionError("the Ossie document has no datasets to convert")
    _check_dataset_sources(semantic_model["datasets"])

    log = IssueLog()
    _report_foreign_extensions(semantic_model, log)
    tables = _deduplicate_table_documents(
        [build_table(dataset, log) for dataset in semantic_model.get("datasets") or []], log
    )
    model = build_model(semantic_model, tables, log)
    return TmlConversion(documents=DocumentSet(model=model, tables=tuple(tables)), issues=log)
