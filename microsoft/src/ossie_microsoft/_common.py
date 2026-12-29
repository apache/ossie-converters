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

"""Shared helpers for the Apache Ossie <-> Microsoft Power BI converters.

Cross-cutting concerns live here: version constants, the data type mapping in both
directions, the `nonportable_extensions` stash protocol, and the warning helper used to
report every lossy step.

Design rule for this converter pair: **never emit a plausible-looking expression that
was not authored for the target engine**. Power BI measures are DAX; Apache Ossie field
expressions are usually SQL. The two are not interchangeable, and a partial SQL-to-DAX
rewrite that silently produces invalid or subtly wrong DAX is worse than a refusal.
Where an expression cannot be carried across faithfully, the converter warns and uses
an explicit placeholder rather than guessing, preserving the source expression as
metadata when the target format supports it.
"""

import logging
import re
import warnings
from copy import deepcopy

# Every lossy step is reported twice, on purpose, because the two channels answer
# different questions. A `UserWarning` is the programmatic contract: a caller can raise
# `warnings.simplefilter("error")` and get a hard guarantee the conversion was lossless.
# A log record is the operational channel: it carries the same message to whatever
# handler an embedding application configured, without that application having to
# install a warning filter.
LOGGER = logging.getLogger("ossie_microsoft")
_WARNING_REGISTRY = {}

# Apache Ossie semantic model spec version this converter targets (see core-spec).
#
# NOTE: export warns when the input version differs. This spoke intentionally has no
# `apache-ossie` package dependency, so nothing updates this automatically -- it MUST be
# bumped in lockstep with the `version` in `core-spec/` whenever the spec version moves.
OSSIE_VERSION = "0.3.0.dev0"

# Vendor id used for the `nonportable_extensions` stash.
VENDOR = "POWER_BI"

# Expression dialects this converter understands.
DIALECT_DAX = "DAX"
DIALECT_ANSI = "ANSI_SQL"
DIALECT_OSSIE_SQL = "OSSIE_SQL_2026"
# Key under which dialect_expressions() returns an expression's portable `sql` form; it
# is read as OSSIE_SQL_2026 but kept apart so it can outrank the dialect entries. Any
# non-empty string is a valid dialect name (even "sql"), so the key is the empty string,
# which no dialect entry can use: the schema requires a non-empty dialect and
# dialect_expressions() skips empty ones.
PORTABLE_SQL = ""

# Power BI relationship properties whose meaning is tied to a specific endpoint pair.
# Both converter directions use this set to avoid replaying stale vendor metadata after
# an Ossie relationship's endpoints are edited.
RELATIONSHIP_CARDINALITY_METADATA = frozenset(
    {"fromCardinality", "toCardinality"}
)
RELATIONSHIP_ENDPOINT_METADATA = RELATIONSHIP_CARDINALITY_METADATA | frozenset(
    {"crossFilteringBehavior", "isActive", "relyOnReferentialIntegrity"}
)

# Bump when the vendor-defined structure inside stashed `data` changes.
STASH_VERSION = 2

# Default TMSL compatibility level. 1550 is the baseline that supports calculation
# groups and the modern partition surface.
DEFAULT_COMPATIBILITY_LEVEL = 1550

# Auto-generated date tables Power BI creates behind the scenes for time intelligence;
# they are an implementation detail, not part of the user-authored model.
AUTO_DATE_TABLE_RE = re.compile(r"^(LocalDateTable_|DateTableTemplate_)")

# A bare SQL identifier, e.g. `order_date`. Used to decide whether a TMSL
# `sourceColumn` needs SQL quoting on import and whether an Apache Ossie field
# expression is a plain column reference (which maps to a TMSL `sourceColumn`)
# or a computed expression (which does not).
IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")

# Words that cannot stand bare where this converter emits a column or table name.
# Quoting is not free: OssieExpression.g4 compares a quoted identifier verbatim and
# a regular one case-insensitively, so the set is only the words that have to be
# quoted for the expression to mean that name.
#
# `_OSSIE_EXPRESSION_RESERVED` is every keyword in `core-spec/grammar/OssieExpression.g4`
# except the `nonReservedWord` alternatives. Those stay usable as names (`date`,
# `row`, `filter`). `_SQLITE_BARE_IDENTIFIER_RESERVED` is the SQLite keywords outside
# that list which still cannot be a bare column or table name in the SQL we emit:
# `select` and `index` are syntax errors, and `group` is the one grammar
# non-reserved word SQLite rejects. `tests/test_reserved_identifiers.py` parses the
# grammar and re-probes SQLite, so neither half can drift.
_OSSIE_EXPRESSION_RESERVED = frozenset({
    "and", "as", "between", "by", "case", "cast", "current_date", "current_time",
    "current_timestamp", "distinct", "else", "end", "extract", "false", "from",
    "ilike", "in", "is", "like", "not", "null", "or", "order", "then", "true",
    "try_cast", "when", "where",
})
_SQLITE_BARE_IDENTIFIER_RESERVED = frozenset({
    "add", "all", "alter", "autoincrement", "check", "collate", "commit",
    "constraint", "create", "default", "deferrable", "delete", "drop", "escape",
    "except", "exists", "foreign", "group", "having", "index", "insert",
    "intersect", "into", "isnull", "join", "limit", "nothing", "notnull", "on",
    "primary", "raise", "references", "returning", "select", "set", "table", "to",
    "transaction", "union", "unique", "update", "using", "values",
})
_RESERVED_SQL_IDENTIFIERS = _OSSIE_EXPRESSION_RESERVED | _SQLITE_BARE_IDENTIFIER_RESERVED

# SQL dialects whose quoted identifiers use ANSI double quotes ("" escapes ").
# Kept aligned with `_sql_to_dax.READABLE_DIALECTS` so non-SQL dialects (such as
# TABLEAU, SIGMA, MDX, MAQL) and backtick dialects do not misread double-quoted
# string literals as column names.
DOUBLE_QUOTED_IDENTIFIER_DIALECTS = frozenset({DIALECT_ANSI, DIALECT_OSSIE_SQL, "SNOWFLAKE"})
_DOUBLE_QUOTED_IDENTIFIER_RE = re.compile(r'^"(?:[^"]|"")+"\Z')
_DATABRICKS_BACKTICK_IDENTIFIER_RE = re.compile(r"^`(?:[^`]|``)+`\Z")
# BigQuery backticks treat "." as a path separator and escape with backslashes;
# only unambiguous \` and \\ escapes are decoded.
_BIGQUERY_BACKTICK_IDENTIFIER_RE = re.compile(r"^`(?:[^`\\.]|\\[`\\])+`\Z")
_BIGQUERY_BACKTICK_UNESCAPE_RE = re.compile(r"\\([`\\])")

# ---------------------------------------------------------------------------
# Constructs neither model can represent
# ---------------------------------------------------------------------------
#
# Round-trip losslessness (Power BI -> Apache Ossie -> Power BI) is guaranteed by the
# stash, so nothing below is lost when the destination is Power BI again. But an Apache
# Ossie document is meant to be read by tools that are not Power BI, and to those tools
# these constructs are simply absent. Reporting them is the difference between "Apache
# Ossie models this" and "this survived in an opaque vendor blob".
#
# These catalogues list constructs with *semantic* meaning -- security, navigation,
# calculation, localization. `isHidden`, `displayFolder`, a representable
# `summarizeBy`, and the `default_time_granularity` and `desired_direction`
# annotations are mapped to `extended_metadata` instead of being reported.
# `formatString` stays in the stash and is not reported, because a warning on every
# format string would bury the losses that matter.

# Power BI `summarizeBy` -> Ossie `extended_metadata.default_aggregation`.
# `default` and any unknown value are not in this table: they stay in the stash.
SUMMARIZE_BY_TO_DEFAULT_AGGREGATION = {
    "sum": "sum",
    "average": "avg",
    "min": "min",
    "max": "max",
    "count": "count",
    "distinctCount": "count_distinct",
    "none": "none",
}
DEFAULT_AGGREGATION_TO_SUMMARIZE_BY = {
    value: key for key, value in SUMMARIZE_BY_TO_DEFAULT_AGGREGATION.items()
}
# Ossie aggregations the Power BI `summarizeBy` enum cannot express.
UNREPRESENTABLE_DEFAULT_AGGREGATIONS = frozenset({"median", "stddev", "variance"})
# Schema enums for the two extended_metadata keys Power BI stores as annotations.
# The annotation name is the Ossie key.
DEFAULT_TIME_GRANULARITIES = frozenset({"day", "week", "month", "quarter", "year", "auto"})
DESIRED_DIRECTIONS = frozenset({"higher_is_better", "lower_is_better", "neutral"})
TMSL_UNSUPPORTED_MODEL = {
    "roles": "row-level security roles",
    "perspectives": "perspectives",
    "cultures": "translations and linguistic metadata",
    "expressions": "shared Power Query expressions and parameters",
    "dataSources": "data source definitions",
    "queryGroups": "Power Query group folders",
}
TMSL_UNSUPPORTED_TABLE = {
    "hierarchies": "hierarchies",
    "calculationGroup": "a calculation group",
    "refreshPolicy": "an incremental refresh policy",
    "defaultDetailRowsDefinition": "a detail rows definition",
}
TMSL_UNSUPPORTED_COLUMN = {
    "variations": "date table variations",
    "sortByColumn": "a sort-by-column",
}
TMSL_UNSUPPORTED_MEASURE = {
    "kpi": "a KPI",
    "detailRowsDefinition": "a detail rows definition",
}

# Apache Ossie constructs with no Power BI counterpart. Unlike the tables above, these
# genuinely cannot be carried across: a TMSL document has nowhere to put them, so they
# are reported and dropped rather than preserved.
OSSIE_UNSUPPORTED = {
    "label": "a display label",
}

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------
#
# The TMSL `dataType` vocabulary is the TOM DataType enum. Note that it has no
# date-only, time-only or timezone-aware member: Power BI stores every temporal value
# as `dateTime`. The format string and the Desktop annotation distinguish
# date-only and time-only intent.
#
# Precision caveats that converters and consumers should be aware of:
#   * `int64`   -- a 64-bit integer in the model, but Power BI report visuals can only
#                  safely express values up to 2**53 - 1 (9007199254740991).
#   * `decimal` -- "Fixed Decimal Number": 19 digits of significance, exactly 4 digits
#                  to the right of the decimal point. Maps to Ossie `Decimal` (exact).
#   * `double`  -- "Decimal Number": 64-bit floating point, ~15 digits of precision and
#                  approximate. Maps to Ossie `Float`, NOT `Decimal`.
#   * `dateTime` -- model range is years 1900-9999 and time is stored at 1/300 second
#                  (3.33 ms) granularity, so sub-millisecond source data loses fidelity.
TMSL_TO_OSSIE_DATATYPE = {
    "string": "String",
    "int64": "Integer",
    "decimal": "Decimal",
    "double": "Float",
    "boolean": "Boolean",
    "dateTime": "DateTime",
    "binary": "Opaque",
    "variant": "Opaque",
}

# TMSL data types that carry no usable type information. `automatic` and `unknown` mean
# "not yet resolved by the engine", so mapping them to a portable type would invent one.
TMSL_UNTYPED = frozenset({"automatic", "unknown"})

OSSIE_TO_TMSL_DATATYPE = {
    "String": "string",
    "Integer": "int64",
    "Decimal": "decimal",
    "Float": "double",
    "Boolean": "boolean",
    "Date": "dateTime",
    "DateTime": "dateTime",
    "Time": "dateTime",
    "DateTimeTz": "dateTime",
}

# Apache Ossie temporal types, which imply `dimension.is_time` when it is not set.
TEMPORAL_DATATYPES = frozenset({"Date", "Time", "DateTime", "DateTimeTz"})

# Model-level format string applied when exporting an Ossie `Date` field, so the
# date-only intent survives into a model that has no date-only data type.
DATE_ONLY_FORMAT = "yyyy-mm-dd"
TIME_ONLY_FORMAT = "Long Time"
UNDERLYING_DATETIME_TYPE_ANNOTATION = "UnderlyingDateTimeDataType"

# VBA named date/time formats, which are whole-string names rather than token sequences.
# They must be matched before tokenizing: "Short Date" is date-only despite containing an
# `h`, and "Long Date" contains an `n`.
_NAMED_DATE_ONLY_FORMATS = frozenset({"long date", "medium date", "short date"})
_NAMED_TEMPORAL_FORMATS = _NAMED_DATE_ONLY_FORMATS | frozenset(
    {"general date", "long time", "medium time", "short time"}
)

# Time-of-day tokens in a VBA-style (model-level) format string. `n` is minutes and `h`
# is hours; `m` is deliberately absent because in VBA-style formats `m` means *month*
# except when it directly follows an hour token.
_TIME_FORMAT_TOKEN_RE = re.compile(r"[hns]|AM/PM|A/P|am/pm", re.IGNORECASE)
_DATE_FORMAT_TOKEN_RE = re.compile(r"[ymd]")

# Quoted literals and backslash escapes inside a format string are display text, not
# tokens, and must be removed before looking for tokens.
_FORMAT_LITERAL_RE = re.compile(r'"[^"]*"|\\.')


class ConversionError(Exception):
    """Raised when an input cannot be converted."""


def warn(scope, msg):
    """Report a lossy or skipped conversion step.

    Every construct the converter cannot carry across faithfully goes through here, so
    a caller can turn warnings into errors (``warnings.simplefilter("error")``) and get
    a hard guarantee that a conversion was lossless. The same message is also logged to
    the ``ossie_microsoft`` logger for applications that consume a log rather than
    warning filters.

    Args:
        scope: Where the loss happened, e.g. ``table 'Sales'`` -- always specific enough
            to locate the construct in the source model.
        msg: What was lost or changed, and what the converter did instead.
    """
    message = f"[{scope}] {msg}"
    LOGGER.warning(message)
    # A synthetic location keeps notebook warning renderers from appending the
    # converter's internal multi-line `warn(` call as source context.
    warnings.warn_explicit(
        message,
        UserWarning,
        filename="ossie_microsoft",
        lineno=1,
        module="ossie_microsoft",
        registry=_WARNING_REGISTRY,
    )


def warn_unsupported(scope, present, catalogue, counterpart, fate):
    """Report each construct in `present` that this converter cannot represent.

    Args:
        scope: Where the constructs were found.
        present: An iterable of keys actually present on the source object.
        catalogue: Maps a key to a human description of the construct.
        counterpart: The model that has nowhere to put it, e.g. "Apache Ossie".
        fate: What happened to it, e.g. "preserved for round trip but not represented
            in the Apache Ossie document".

    Returns:
        The sorted list of reported keys, for callers that want to record them.
    """
    reported = sorted(set(present) & set(catalogue))
    for key in reported:
        warn(scope, f"{catalogue[key]} ('{key}') has no {counterpart} counterpart; {fate}")
    return reported


def text(value):
    """Normalize a TMSL string property.

    TMSL allows any multi-line string (descriptions, DAX expressions, Power Query) to be
    stored either as a plain string or as an array of lines.
    """
    if isinstance(value, list):
        return "\n".join(str(line) for line in value)
    return str(value)


def is_date_only_format(format_string):
    """Return True if a model-level format string renders a date with no time-of-day.

    This is the fallback when Power BI has no explicit logical type annotation.
    """
    if not format_string:
        return False
    normalized = text(format_string).strip()
    if normalized.lower() in _NAMED_TEMPORAL_FORMATS:
        return normalized.lower() in _NAMED_DATE_ONLY_FORMATS
    stripped = _FORMAT_LITERAL_RE.sub("", normalized)
    if not _DATE_FORMAT_TOKEN_RE.search(stripped):
        return False
    return not _TIME_FORMAT_TOKEN_RE.search(stripped)


def underlying_datetime_type(obj):
    """Read Desktop's explicit logical type without inferring one from display formatting."""
    annotations = obj.get("annotations")
    if isinstance(annotations, list):
        for annotation in annotations:
            if (
                isinstance(annotation, dict)
                and annotation.get("name") == UNDERLYING_DATETIME_TYPE_ANNOTATION
            ):
                value = annotation.get("value")
                return value if value in ("Date", "Time") else None
    return None


def read_stash(obj):
    """Return a detached POWER_BI `nonportable_extensions` payload, or {}."""
    if "custom_extensions" in (obj or {}):
        raise ConversionError(
            "Legacy 'custom_extensions' are not supported; "
            "use 'nonportable_extensions' with object-valued data"
        )
    for ext in (obj or {}).get("nonportable_extensions") or []:
        if not isinstance(ext, dict) or ext.get("vendor_name") != VENDOR:
            continue
        data = ext.get("data")
        if not isinstance(data, dict):
            raise ConversionError(
                f"{VENDOR} nonportable_extensions data must be an object")
        data = deepcopy(data)
        version = data.pop("_v", STASH_VERSION)
        if not isinstance(version, int) or isinstance(version, bool):
            raise ConversionError(
                f"{VENDOR} nonportable_extensions data has a non-integer version "
                f"'_v': {version!r}")
        if version > STASH_VERSION:
            # Replaying a payload written by a newer converter could silently
            # mean something different, so refuse rather than guess.
            raise ConversionError(
                f"{VENDOR} nonportable_extensions data was written by a newer "
                f"converter (format version {version}, this converter "
                f"understands {STASH_VERSION}); upgrade ossie-microsoft")
        return data
    return {}


def set_annotation(target, name, value):
    """Set a TMSL annotation, replacing an existing one with the same name.

    Annotation values are strings. This is the same write the export uses for
    ``OssieAIContext`` and expression annotations, so TOM emits
    ``annotation <name> = <value>`` in TMDL.
    """
    annotations = target.setdefault("annotations", [])
    text_value = str(value)
    for annotation in annotations:
        if isinstance(annotation, dict) and annotation.get("name") == name:
            annotation["value"] = text_value
            return
    annotations.append({"name": name, "value": text_value})


def _clear_annotation(target, name):
    """Drop a named annotation so an invalid extended_metadata value is not replayed."""
    annotations = target.get("annotations")
    if not isinstance(annotations, list):
        return
    remaining = [
        annotation
        for annotation in annotations
        if not (isinstance(annotation, dict) and annotation.get("name") == name)
    ]
    if remaining:
        target["annotations"] = remaining
    else:
        target.pop("annotations", None)


def _lift_enum_annotation(stash, name, allowed, kind, scope):
    """Move one annotation into extended_metadata when its value is in ``allowed``.

    A value outside the schema enum stays in the stash and is reported. A lifted
    annotation is removed so export does not write it twice.
    """
    annotations = stash.get("annotations")
    if not isinstance(annotations, list):
        return None
    for index, annotation in enumerate(annotations):
        if not isinstance(annotation, dict) or annotation.get("name") != name:
            continue
        value = annotation.get("value")
        if isinstance(value, str) and value in allowed:
            del annotations[index]
            if annotations:
                stash["annotations"] = annotations
            else:
                stash.pop("annotations", None)
            return value
        warn(
            scope,
            f"{name} {value!r} is not an Ossie {kind}; kept in nonportable_extensions",
        )
        return None
    return None


def _apply_enum_annotation(target, metadata, key, allowed, kind, scope):
    """Write one extended_metadata enum as an annotation, only when the key is present."""
    if key not in metadata:
        return
    value = metadata[key]
    if isinstance(value, str) and value in allowed:
        set_annotation(target, key, value)
        return
    _clear_annotation(target, key)
    warn(
        scope,
        f"extended_metadata.{key} {value!r} is not an Ossie {kind}; annotation omitted",
    )


def lift_extended_metadata(stash, *, include_aggregation, scope):
    """Move portable presentation properties from a POWER_BI stash onto extended_metadata.

    Mapped keys are removed from ``stash`` so the same fact is not stored twice.
    ``summarizeBy`` values Ossie cannot represent stay in the stash and are reported.

    A Power BI ``displayFolder`` separates multiple folders with ``;``. Each folder
    becomes one ``group_labels`` entry. A backslash stays inside that entry: Ossie
    group labels are not a hierarchy, so a nested folder is one label, not a path.
    Joining the labels with ``;`` reproduces the original folder string.

    ``default_time_granularity`` (columns) and ``desired_direction`` (measures) are
    annotations. A value in the schema enum is lifted; any other value stays in the
    stash and is reported.
    """
    metadata = {}
    if "isHidden" in stash:
        raw = stash["isHidden"]
        if isinstance(raw, bool):
            metadata["hidden"] = raw
            del stash["isHidden"]
        else:
            warn(scope, f"isHidden {raw!r} is not a boolean; kept in nonportable_extensions")
    if "displayFolder" in stash:
        raw = stash["displayFolder"]
        if isinstance(raw, str):
            if raw:
                metadata["group_labels"] = raw.split(";")
            del stash["displayFolder"]
        else:
            warn(
                scope,
                f"displayFolder {raw!r} is not a string; kept in nonportable_extensions",
            )
    if include_aggregation and "summarizeBy" in stash:
        raw = stash["summarizeBy"]
        # A list or object is unhashable; looking it up would abort the import.
        mapped = (
            SUMMARIZE_BY_TO_DEFAULT_AGGREGATION.get(raw) if isinstance(raw, str) else None
        )
        if mapped is not None:
            metadata["default_aggregation"] = mapped
            del stash["summarizeBy"]
        elif raw == "default":
            warn(
                scope,
                "summarizeBy 'default' is the Power BI engine default, not an Ossie "
                "aggregation; default_aggregation omitted and the value kept in "
                "nonportable_extensions",
            )
        else:
            warn(
                scope,
                f"summarizeBy {raw!r} is not an Ossie default_aggregation; omitted and "
                "kept in nonportable_extensions",
            )
    if include_aggregation:
        granularity = _lift_enum_annotation(
            stash,
            "default_time_granularity",
            DEFAULT_TIME_GRANULARITIES,
            "time granularity",
            scope,
        )
        if granularity is not None:
            metadata["default_time_granularity"] = granularity
    else:
        direction = _lift_enum_annotation(
            stash,
            "desired_direction",
            DESIRED_DIRECTIONS,
            "desired direction",
            scope,
        )
        if direction is not None:
            metadata["desired_direction"] = direction
    return metadata or None


def apply_extended_metadata(target, source, *, include_aggregation, scope):
    """Write Power BI presentation properties from ``extended_metadata``.

    A property that is present replaces a stashed copy already copied onto
    ``target``. A value Power BI cannot represent is omitted, including a stashed
    ``summarizeBy`` that would contradict it. Absent properties leave the stash
    alone, so a document written before this mapping still round-trips.

    ``default_time_granularity`` and ``desired_direction`` are written as
    annotations, and only when present. A value outside the schema enum omits
    the annotation, including a stashed copy of the same name.
    """
    metadata = source.get("extended_metadata")
    if metadata is None:
        return
    if not isinstance(metadata, dict):
        warn(scope, "extended_metadata is not an object; ignored")
        return
    if "hidden" in metadata:
        hidden = metadata["hidden"]
        if isinstance(hidden, bool):
            target["isHidden"] = hidden
        else:
            target.pop("isHidden", None)
            warn(scope, "extended_metadata.hidden must be a boolean; isHidden omitted")
    if "group_labels" in metadata:
        labels = metadata["group_labels"]
        if isinstance(labels, list) and all(isinstance(label, str) for label in labels):
            if any(";" in label for label in labels):
                warn(
                    scope,
                    "a group label contains ';', which Power BI uses to separate "
                    "display folders; displayFolder may be ambiguous",
                )
            if labels:
                target["displayFolder"] = ";".join(labels)
            else:
                target.pop("displayFolder", None)
        else:
            target.pop("displayFolder", None)
            warn(
                scope,
                "extended_metadata.group_labels must be a list of strings; "
                "displayFolder omitted",
            )
    if include_aggregation and "default_aggregation" in metadata:
        value = metadata["default_aggregation"]
        # A list or object is unhashable. Skip the lookup and the set test so
        # export warns and omits the value instead of aborting.
        if isinstance(value, str):
            summarize = DEFAULT_AGGREGATION_TO_SUMMARIZE_BY.get(value)
        else:
            summarize = None
        if summarize is not None:
            target["summarizeBy"] = summarize
        else:
            target.pop("summarizeBy", None)
            if isinstance(value, str) and value in UNREPRESENTABLE_DEFAULT_AGGREGATIONS:
                warn(
                    scope,
                    f"default_aggregation {value!r} has no Power BI summarizeBy; "
                    "summarizeBy omitted",
                )
            else:
                warn(
                    scope,
                    f"default_aggregation {value!r} is not an Ossie aggregation; "
                    "summarizeBy omitted",
                )
    if include_aggregation:
        _apply_enum_annotation(
            target,
            metadata,
            "default_time_granularity",
            DEFAULT_TIME_GRANULARITIES,
            "time granularity",
            scope,
        )
    else:
        _apply_enum_annotation(
            target,
            metadata,
            "desired_direction",
            DESIRED_DIRECTIONS,
            "desired direction",
            scope,
        )


def write_stash(obj, data):
    """Attach a POWER_BI `nonportable_extensions` entry holding `data` (a dict).

    No-op when `data` is empty, so a model that uses no Power BI-specific features
    converts to clean, vendor-neutral Apache Ossie. Merges into an existing POWER_BI
    entry if one is already present.
    """
    if not data:
        return
    payload = {"_v": STASH_VERSION}
    payload.update(deepcopy(data))
    exts = obj.setdefault("nonportable_extensions", [])
    for ext in exts:
        if ext.get("vendor_name") == VENDOR:
            ext["data"] = payload
            return
    exts.append({"vendor_name": VENDOR, "data": payload})


def foreign_vendor_extensions(obj):
    """Return non-POWER_BI nonportable_extensions (dropped on export, with a warning)."""
    return [
        ext
        for ext in (obj or {}).get("nonportable_extensions") or []
        if isinstance(ext, dict) and ext.get("vendor_name") != VENDOR
    ]


def dialect_expressions(expression):
    """Return an Apache Ossie expression's {dialect: expression} mapping.

    The portable ``sql`` form is returned under ``PORTABLE_SQL``, apart from the
    ``nonportable_dialects`` entries, so the caller can rank it as the primary form.
    An ``OSSIE_SQL_2026`` entry is opaque (apache/ossie#868), so it is never returned:
    only the top-level ``sql`` is the portable OSSIE_SQL_2026 form (apache/ossie#872).
    """
    result = {}
    for entry in (expression or {}).get("nonportable_dialects") or []:
        if not isinstance(entry, dict):
            continue
        dialect, expr = entry.get("dialect"), entry.get("expression")
        if expr is not None and not isinstance(expr, str):
            raise ConversionError(
                f"expression must be a string, got {type(expr).__name__}")
        if dialect and expr and dialect != DIALECT_OSSIE_SQL:
            result[dialect] = expr
    sql = (expression or {}).get("sql")
    if sql is not None and not isinstance(sql, str):
        raise ConversionError(f"sql must be a string, got {type(sql).__name__}")
    if sql:
        result[PORTABLE_SQL] = sql
    return result


def opaque_expression(expression):
    """Return the text of an expression's ``OSSIE_SQL_2026`` entry, or None.

    Such an entry is opaque (apache/ossie#868) and is never read as SQL. The text is
    returned only so a caller with no readable form can keep it as metadata.
    """
    for entry in (expression or {}).get("nonportable_dialects") or []:
        if not isinstance(entry, dict) or entry.get("dialect") != DIALECT_OSSIE_SQL:
            continue
        text = entry.get("expression")
        if isinstance(text, str) and text:
            return text
    return None


def make_expression(expression, dialect):
    """Build an Apache Ossie single-dialect expression object."""
    return {"nonportable_dialects": [{"dialect": dialect, "expression": expression}]}


def sql_identifier(name):
    """Format a model name as an ANSI SQL identifier, quoting it when needed."""
    if IDENTIFIER_RE.match(name) and name.lower() not in _RESERVED_SQL_IDENTIFIERS:
        return name
    return '"' + name.replace('"', '""') + '"'


def sql_identifier_name(expression, dialect=DIALECT_ANSI):
    """Return the unquoted column name of a single SQL identifier, or None.

    Accepts a bare identifier or a single non-empty quoted identifier for a
    supported SQL dialect: double quotes for ``ANSI_SQL``, ``OSSIE_SQL_2026``,
    and ``SNOWFLAKE`` (``""`` escapes ``"``); backticks for ``DATABRICKS``
    (doubled backtick escapes) and ``BIGQUERY`` (``\\``` and ``\\\\`` escapes,
    rejecting dotted paths). Empty quotes, string literals, multi-part
    references, unsupported dialects, and computed expressions return None.
    """
    stripped = expression.strip()
    if IDENTIFIER_RE.match(stripped):
        return stripped
    if dialect in DOUBLE_QUOTED_IDENTIFIER_DIALECTS:
        if _DOUBLE_QUOTED_IDENTIFIER_RE.match(stripped):
            return stripped[1:-1].replace('""', '"')
        return None
    if dialect == "DATABRICKS":
        if _DATABRICKS_BACKTICK_IDENTIFIER_RE.match(stripped):
            return stripped[1:-1].replace("``", "`")
        return None
    if dialect == "BIGQUERY" and _BIGQUERY_BACKTICK_IDENTIFIER_RE.match(stripped):
        return _BIGQUERY_BACKTICK_UNESCAPE_RE.sub(r"\1", stripped[1:-1])
    return None


def make_translated_expression(sql, dax_expression):
    """Build the expression of a translated DAX body.

    The translation is the portable form, so it goes into the top-level ``sql``, which
    is the only place where the specification defines expression semantics. The original
    DAX stays as a ``nonportable_dialects`` entry, so a reader that trusts only DAX still
    has it and the round trip back to Power BI keeps the source text.
    """
    return {
        "sql": sql,
        "nonportable_dialects": [{"dialect": DIALECT_DAX, "expression": dax_expression}],
    }


def prune(mapping):
    """Drop keys whose value is None or an empty string/list/dict.

    Keeps generated TMSL free of empty properties without hiding legitimately falsy
    values such as ``0`` or ``False``.
    """
    return {
        key: value
        for key, value in mapping.items()
        if value is not None and value != "" and value != [] and value != {}
    }
