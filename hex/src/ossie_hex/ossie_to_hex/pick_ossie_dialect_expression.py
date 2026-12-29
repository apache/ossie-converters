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

from ossie import OssieDialectExpression, OssieExpression

from ..ossie import (
    LEGACY_PORTABLE_OSSIE_DIALECT,
    OSSIE_SQL_DIALECTS,
    PORTABLE_OSSIE_DIALECT,
)
from .context import ExportContext


def dialect_expressions_of(
    expression: OssieExpression,
) -> list[OssieDialectExpression] | None:
    """Exclude opaque entries before synthesizing the reader for top-level SQL."""
    entries = expression.nonportable_dialects or []
    eligible = [entry for entry in entries if not is_opaque_entry(entry)]
    if not eligible and expression.sql is None:
        return None
    if len(eligible) != len(entries):
        expression = expression.model_copy(
            update={"nonportable_dialects": eligible or None}
        )
    return _with_portable_sql(expression)


def _with_portable_sql(
    ossie_expression: OssieExpression,
) -> list[OssieDialectExpression] | None:
    """Return an Ossie expression's dialect entries.

    The top-level ``sql`` is OSSIE_SQL_2026 by definition, and it is authoritative
    over an OSSIE_SQL_2026 entry. So it is synthesized as the portable entry and
    replaces any such entry, letting the rest of the exporter treat every
    expression uniformly, including one that carries only ``sql``.
    """
    entries = list(ossie_expression.nonportable_dialects or [])
    if ossie_expression.sql is not None:
        entries = [
            OssieDialectExpression(
                dialect=PORTABLE_OSSIE_DIALECT, expression=ossie_expression.sql
            ),
            *(entry for entry in entries if entry.dialect != PORTABLE_OSSIE_DIALECT),
        ]
    return entries or None


def pick_ossie_dialect_expression(
    ossie_dialect_expressions: list[OssieDialectExpression] | None,
    *,
    ctx: ExportContext,
) -> OssieDialectExpression | None:
    """Pick an Ossie dialect expression from a list of Ossie dialect expressions.

    Prefers to pick the current dialect, then falls back to a portable dialect,
    then the first in the list.

    Returns a dialect expression, or None if there are no dialect expressions.
    """
    if not ossie_dialect_expressions:
        if ctx.current_phase_name == "load":
            ctx.error("No dialect expression found")
        return None
    fallback = ossie_dialect_expressions[0]
    for entry in ossie_dialect_expressions:
        if (
            ctx.ossie_dialect is not None
            # case-insensitive for well-known dialects
            and entry.dialect.upper() == ctx.ossie_dialect.upper()
        ):
            return entry
        # fallback preference: (1) portable dialect, (2) first in the list
        elif entry.dialect == PORTABLE_OSSIE_DIALECT or (
            entry.dialect == LEGACY_PORTABLE_OSSIE_DIALECT
            and fallback.dialect != PORTABLE_OSSIE_DIALECT
        ):
            fallback = entry
    if ctx.current_phase_name == "load":
        if ctx.ossie_dialect is not None and (
            fallback.dialect
            not in (PORTABLE_OSSIE_DIALECT, LEGACY_PORTABLE_OSSIE_DIALECT)
            # the portable dialects map to different Hex dialects
            or (
                fallback.dialect == PORTABLE_OSSIE_DIALECT
                and ctx.ossie_dialect.upper() == LEGACY_PORTABLE_OSSIE_DIALECT
            )
        ):
            # explicit preference is missing and fallback is incompatible
            using = (
                "the top-level sql"
                if is_top_level_sql(fallback)
                else f"fallback dialect {fallback.dialect}"
            )
            ctx.warn(
                f"Preferred dialect {ctx.ossie_dialect} not found for expression; using {using}"
            )
        if fallback.dialect not in OSSIE_SQL_DIALECTS:
            ctx.warn(
                f"Chosen dialect {fallback.dialect} is not a recognized SQL dialect and may not be supported by Hex"
            )
    return fallback


def is_opaque_entry(entry: OssieDialectExpression) -> bool:
    """Whether a ``nonportable_dialects`` entry is an OSSIE_SQL_2026 entry.

    Such an entry is opaque: the top-level ``sql`` is the only portable form.
    Dialect names are matched case-insensitively everywhere else in the
    exporter, so any letter case counts.
    """
    return entry.dialect.upper() == PORTABLE_OSSIE_DIALECT


def is_top_level_sql(entry: OssieDialectExpression) -> bool:
    """Whether a candidate from ``dialect_expressions_of`` is the top-level sql.

    ``dialect_expressions_of`` drops every entry that carries the internal
    reader label, so only the candidate built from ``sql`` carries it.
    """
    return entry.dialect == PORTABLE_OSSIE_DIALECT


def has_only_opaque_entries(expression: OssieExpression) -> bool:
    """Whether every expression of a member is an opaque OSSIE_SQL_2026 entry."""
    entries = expression.nonportable_dialects or []
    return (
        expression.sql is None
        and bool(entries)
        and all(is_opaque_entry(entry) for entry in entries)
    )


OPAQUE_ONLY_MESSAGE = (
    "No usable expression: an OSSIE_SQL_2026 entry in nonportable_dialects is"
    " opaque, so the portable form must be the top-level sql"
)
