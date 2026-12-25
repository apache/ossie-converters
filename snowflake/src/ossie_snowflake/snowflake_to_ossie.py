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

"""
Converts a Snowflake Cortex Analyst semantic model YAML to an Ossie YAML
semantic model. Pure offline conversion -- no Snowflake connection required.

This is the inverse of :mod:`ossie_snowflake.ossie_to_snowflake`. Snowflake properties
fall into three groups:

- mapped onto an Ossie construct (``data_type`` -> ``datatype``, ``synonyms``
  and ``custom_instructions`` -> ``ai_context``, a column's ``unique`` flag ->
  the dataset's ``unique_keys``);
- stashed in ``nonportable_extensions`` -- a short, explicit allowlist of Snowflake
  content with no Ossie home that is worth carrying (``_*_STASH_KEYS`` below).
  Every stashed entry is one the next converter in the hub has to warn about
  and drop, so the list stays small by design;
- dropped with a warning, matching how the export direction reports the Ossie
  constructs that Snowflake has no place for.

Usage:
    python3 -m ossie_snowflake.cli snowflake-to-ossie -i snowflake.yaml -o ossie.yaml
"""

import warnings

import yaml
from sqlglot import exp, parse_one, tokenize
from sqlglot.errors import ParseError, TokenError

from ._common import (
    DIALECT_ANSI,
    DIALECT_SNOWFLAKE,
    OSSIE_VERSION,
    TIME_DATATYPES,
    is_portable_sql,
    is_reserved_word,
    parse_snowflake_datatype,
    require_list,
    require_mappings,
    write_stash,
)


class SnowflakeConversionError(Exception):
    """Raised when a Snowflake YAML cannot be converted to Ossie format."""


def _is_blank(value):
    """True for a name that is missing, empty, or whitespace-only."""
    return not value or (isinstance(value, str) and not value.strip())


# Snowflake content with no Ossie home, carried through in `nonportable_extensions` so
# it is kept in the Ossie document rather than dropped -- `ossie-to-snowflake`
# does not read it back out yet. Kept deliberately short: see the module docstring.
_MODEL_STASH_KEYS = ("verified_queries", "module_custom_instructions")
_TABLE_STASH_KEYS = ("filters",)
_FIELD_STASH_KEYS = ("sample_values", "cortex_search_service", "is_enum")

# Recognized Snowflake properties that are neither mapped nor stashed. Naming them
# lets the converter tell "this model uses a Snowflake feature Ossie drops" apart
# from "this model has a key this converter has never heard of".
_MODEL_DROPPED_KEYS = ()
_TABLE_DROPPED_KEYS = ("tags",)
_FIELD_DROPPED_KEYS = ("tags", "labels", "access_modifier")
# An Ossie relationship carries the join columns, not how the join is performed,
# so these are reported as a known gap rather than as something unrecognized.
_RELATIONSHIP_DROPPED_KEYS = ("join_type", "relationship_type")

_MODEL_MAPPED_KEYS = (
    "name", "description", "tables", "relationships", "metrics",
    "custom_instructions",
)
_TABLE_MAPPED_KEYS = (
    "name", "base_table", "primary_key", "unique_keys", "description",
    "synonyms", "dimensions", "time_dimensions", "facts", "metrics",
)
_FIELD_MAPPED_KEYS = ("name", "expr", "description", "synonyms", "data_type", "unique")
_RELATIONSHIP_MAPPED_KEYS = (
    "name", "left_table", "right_table", "relationship_columns",
)


def convert_snowflake_to_ossie(snowflake_yaml_str):
    """Top-level entry point. Parses Snowflake YAML, converts, returns Ossie YAML.

    Args:
        snowflake_yaml_str: Snowflake Cortex Analyst semantic model YAML string.

    Returns:
        Ossie semantic model YAML string.

    Raises:
        SnowflakeConversionError: If the input cannot be converted.
    """
    try:
        root = yaml.safe_load(snowflake_yaml_str)
    except yaml.YAMLError as err:
        raise SnowflakeConversionError(f"Invalid Snowflake YAML: {err}") from err
    if not isinstance(root, dict):
        raise SnowflakeConversionError(
            "Invalid Snowflake YAML: expected a mapping at the root"
        )

    # `version` is Ossie document metadata that the Snowflake side does not carry,
    # so it is supplied here rather than read from the input.
    ossie = {"version": OSSIE_VERSION}
    ossie.update(_convert_model(root))

    return yaml.dump(
        ossie,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )


def _mappings(value, context):
    """Applies ``require_mappings`` with this direction's error type."""
    return require_mappings(value, context, SnowflakeConversionError)


def _convert_model(snowflake):
    """Converts a Snowflake semantic model dict to an Ossie semantic model dict."""
    name = snowflake.get("name")
    if _is_blank(name):
        raise SnowflakeConversionError(
            "Missing required 'name' field in semantic model"
        )

    result = {"name": name}

    description = snowflake.get("description")
    if description:
        result["description"] = description

    ai_context = _ai_context(
        instructions=snowflake.get("custom_instructions"), synonyms=None
    )
    if ai_context:
        result["ai_context"] = ai_context

    tables = _mappings(snowflake.get("tables"), "'tables'")
    if not tables:
        raise SnowflakeConversionError(
            "Snowflake model has no 'tables'; an Ossie model requires at least "
            "one dataset"
        )

    metrics = [
        _convert_named_expr(m, "metric")
        for m in _mappings(snowflake.get("metrics"), "'metrics'")
    ]
    # Seeds the collision check below: a table-level metric lifted to the model is
    # renamed when its name is already taken, rather than merely warned about, so
    # it still reaches the output.
    used_metric_names = {m["name"] for m in metrics}

    datasets = []
    lifted_metrics = []
    for table in tables:
        dataset, table_metrics = _convert_table(table, used_metric_names)
        datasets.append(dataset)
        lifted_metrics.extend(table_metrics)
    result["datasets"] = datasets

    relationships = _mappings(snowflake.get("relationships"), "'relationships'")
    if relationships:
        result["relationships"] = [_convert_relationship(r) for r in relationships]

    metrics.extend(lifted_metrics)
    if metrics:
        # A backstop, not the primary defense: per-table renaming above resolves
        # the common case, but two model-level metrics sharing a name (a plain
        # input error) are never renamed, since only lifting is.
        duplicates = sorted(_duplicate_names(metrics))
        if duplicates:
            warnings.warn(
                "Metric names are not unique once table-level metrics are lifted "
                f"to the model: {', '.join(duplicates)}"
            )
        result["metrics"] = metrics

    write_stash(result, _stash_data(snowflake, _MODEL_STASH_KEYS))
    _warn_dropped(
        snowflake, "model", _MODEL_MAPPED_KEYS, _MODEL_STASH_KEYS, _MODEL_DROPPED_KEYS
    )

    return result


def _split_table_counts(entries, table, fields):
    """Keep counts whose arguments cannot identify their table at model scope."""
    if not any("count" in str(entry.get("expr")).lower() for entry in entries):
        return [], entries

    # Collect sibling uses before splitting, regardless of declaration order.
    counts = {}
    referenced_by = {}
    for entry in entries:
        name = entry.get("name")
        expr = entry.get("expr")
        if not isinstance(name, str) or _is_blank(name) or not isinstance(expr, str) or not expr.strip():
            continue
        try:
            tree = parse_one(expr, read="snowflake")
        except (ParseError, TokenError, RecursionError):
            continue  # The normal lifting path reports unparseable SQL.
        for column in tree.find_all(exp.Column):
            if (not column.table or column.table.upper() == table.upper()) and column.name.upper() != name.upper():
                referenced_by[column.name.upper()] = name
        # Each aggregate needs its own home dataset (Wide Table Section 5.2).
        # A field in a FILTER or another aggregate cannot supply it.
        if any(
            count.find(exp.Column) is None and not count.find_ancestor(exp.Query, exp.Window)
            for count in tree.find_all(exp.Count)
        ):
            counts[name] = tree

    local, lifted = [], []
    field_names = {str(field["name"]).upper() for field in fields}
    for entry in entries:
        name = entry.get("name")
        if name not in counts:
            lifted.append(entry)
            continue

        tree = counts[name]
        reason = _count_scope_conflict(tree, name, table, field_names, referenced_by)
        if reason:
            warnings.warn(
                f"[metric '{name}' on table '{table}'] keeping the metric at model scope because {reason}. "
                "The count has no home dataset for wide table queries."
            )
            lifted.append(entry)
            continue

        # Rendering the tree can turn COUNT(*) FILTER into COUNT_IF and
        # move the metric out of this dataset on the next import.
        qualified = [col for col in tree.find_all(exp.Column) if col.table]
        if qualified:
            expr = _remove_count_qualifiers(entry["expr"], qualified)
            if expr is None:
                warnings.warn(f"[metric '{name}' on table '{table}'] cannot locate the table qualifier; keeping model scope")
                lifted.append(entry)
                continue
            entry = {**entry, "expr": expr}
        local.append(_convert_named_expr(entry, "metric"))
    return local, lifted


def _remove_count_qualifiers(expr, columns):
    """Remove only the table and dot tokens, preserving literals, comments and spacing."""
    starts = {col.this.meta.get("start") for col in columns}
    tokens = tokenize(expr, read="snowflake")
    pieces = []
    offset = 0
    for table, dot, field in zip(tokens, tokens[1:], tokens[2:]):
        if field.start in starts and dot.text == ".":
            pieces.extend((expr[offset:table.start], expr[table.end + 1:dot.start]))
            offset = dot.end + 1
            starts.remove(field.start)
    if starts:
        return None
    pieces.append(expr[offset:])
    return "".join(pieces)


def _count_scope_conflict(tree, name, table, field_names, referenced_by):
    """Explain why moving this count would break a name or a reference."""
    if name.upper() in field_names:
        return "the name conflicts with a field"
    if name.upper() in referenced_by:
        return f"metric '{referenced_by[name.upper()]}' references it"
    if tree.find(exp.Query, exp.Window):
        return "the expression also contains a query or window"
    for column in tree.find_all(exp.Column):
        if column.db or (column.table and column.table.upper() != table.upper()):
            return f"'{column.sql()}' references another table"
        if column.name.upper() not in field_names:
            return f"'{column.sql()}' is not a declared field"
    return None


def _convert_table(table, used_metric_names=None):
    """Converts a Snowflake table dict to an Ossie dataset dict.

    Args:
        table: The Snowflake table dict.
        used_metric_names: Metric names already claimed at the model level or by
            an earlier table, mutated in place as this table's metrics claim
            theirs. A name already in use is renamed, with the table name as a
            prefix, rather than left to collide once lifted.

    Returns the dataset and the metrics still to lift to model scope.
    """
    if used_metric_names is None:
        used_metric_names = set()

    name = table.get("name")
    if _is_blank(name):
        raise SnowflakeConversionError("Missing required 'name' field in table")

    result = {"name": name, "source": _parse_base_table(table.get("base_table"), name)}

    primary_key = table.get("primary_key")
    if primary_key is not None and not isinstance(primary_key, dict):
        raise SnowflakeConversionError(
            f"Table '{name}': 'primary_key' must be a mapping, got "
            f"{type(primary_key).__name__}"
        )
    columns = require_list(
        (primary_key or {}).get("columns"),
        f"Table '{name}': 'primary_key.columns'",
        SnowflakeConversionError,
    )
    if columns:
        result["primary_key"] = list(columns)

    unique_keys = [
        list(require_list(
            uk.get("columns"),
            f"Table '{name}': 'unique_keys.columns'",
            SnowflakeConversionError,
        ))
        for uk in _mappings(table.get("unique_keys"), f"Table '{name}': 'unique_keys'")
        if uk.get("columns")
    ]

    description = table.get("description")
    if description:
        result["description"] = description

    ai_context = _ai_context(instructions=None, synonyms=table.get("synonyms"))
    if ai_context:
        result["ai_context"] = ai_context

    fields = []
    for key, is_time in (
        ("dimensions", False), ("time_dimensions", True), ("facts", None)
    ):
        for entry in _mappings(table.get(key), f"Table '{name}': '{key}'"):
            fields.append(_convert_field(entry, is_time=is_time))
    if fields:
        result["fields"] = fields

    # A column marked `unique` is a single-column unique key, which Ossie records on
    # the dataset rather than on the field.
    for entry in _all_field_entries(table):
        if entry.get("unique") and entry.get("name"):
            candidate = [entry["name"]]
            if candidate not in unique_keys:
                unique_keys.append(candidate)
    if unique_keys:
        result["unique_keys"] = unique_keys

    metric_entries = _mappings(table.get("metrics"), f"Table '{name}': 'metrics'")

    duplicate_metric_names = _duplicate_names(
        [entry for entry in metric_entries if not _is_blank(entry.get("name"))]
    )
    if duplicate_metric_names:
        raise SnowflakeConversionError(
            f"Table '{name}': duplicate metric name(s): "
            f"{', '.join(sorted(duplicate_metric_names))}"
        )

    local_metrics, metric_entries = _split_table_counts(metric_entries, name, fields)
    if local_metrics:
        result["metrics"] = local_metrics

    # Decided before qualification, because a sibling metric's own bare
    # self-references (see `_qualify_columns`) need the final name, not whatever
    # name the table happened to declare it under.
    sibling_renames = {}
    for entry in metric_entries:
        metric_name = entry.get("name")
        if _is_blank(metric_name):
            continue
        if metric_name in used_metric_names:
            final_name = f"{name}_{metric_name}"
            suffix = 2
            while final_name in used_metric_names:
                # The table-prefixed name can itself already be taken -- by a
                # model-level metric, or another table's own collision rename.
                final_name = f"{name}_{metric_name}_{suffix}"
                suffix += 1
            warnings.warn(
                f"[metric '{metric_name}' on table '{name}'] name collides with "
                f"another metric once lifted to the model; renamed to '{final_name}'"
            )
        else:
            final_name = metric_name
        sibling_renames[metric_name] = final_name
        used_metric_names.add(final_name)

    table_metrics = [
        _convert_named_expr(
            entry, "metric", qualify_with=name, sibling_renames=sibling_renames
        )
        for entry in metric_entries
    ]

    write_stash(result, _stash_data(table, _TABLE_STASH_KEYS))
    _warn_dropped(
        table, f"table '{name}'", _TABLE_MAPPED_KEYS, _TABLE_STASH_KEYS,
        _TABLE_DROPPED_KEYS,
    )

    return result, table_metrics


def _convert_field(entry, is_time):
    """Converts a Snowflake dimension, time_dimension or fact entry to an Ossie field.

    ``is_time`` is the role the entry's position in the Snowflake table implies:
    ``False`` for ``dimensions``, ``True`` for ``time_dimensions``, and ``None``
    for ``facts``, which carry no ``dimension`` block at all.

    ``dimension.is_time`` is only written out when the role differs from what the
    spec's datatype default would give, so a model that relied on that default
    survives an Ossie -> Snowflake -> Ossie round trip unchanged.
    """
    result = _convert_named_expr(entry, "field")

    if is_time is not None:
        default_is_time = result.get("datatype") in TIME_DATATYPES
        result["dimension"] = (
            {} if is_time == default_is_time else {"is_time": is_time}
        )

    return result


def _convert_named_expr(entry, kind, qualify_with=None, sibling_renames=None):
    """Converts a Snowflake field or metric entry to an Ossie field or metric dict.

    Args:
        entry: The Snowflake dimension, time_dimension, fact or metric dict.
        kind: Human-readable type for error messages (e.g., "field", "metric").
        qualify_with: Dataset name to qualify bare column references with, set
            when a table-level metric is being lifted to the model level.
        sibling_renames: Maps every metric name on the same table to the name it
            is lifted under, identity for one that did not collide. Used both to
            rename this entry if it is itself a renamed metric, and to leave a
            bare reference to another metric on the table unqualified.
    """
    name = entry.get("name")
    if _is_blank(name):
        raise SnowflakeConversionError(f"Missing required 'name' in {kind}")
    original_name = name
    name = sibling_renames.get(name, name) if sibling_renames else name

    expr = entry.get("expr")
    if expr is None or (isinstance(expr, str) and not expr.strip()):
        raise SnowflakeConversionError(f"Missing required 'expr' in {kind} '{name}'")
    if isinstance(expr, bool) or not isinstance(expr, (str, int, float)):
        raise SnowflakeConversionError(
            f"'expr' in {kind} '{name}' must be a string, got {type(expr).__name__}"
        )
    expr = str(expr)

    if qualify_with:
        # A metric's own name is excluded from its own sibling lookup: a metric
        # aggregating a column that happens to share its name, like `revenue`
        # over `SUM(revenue)`, refers to the column, not to itself as a metric.
        other_sibling_renames = {
            original: final for original, final in (sibling_renames or {}).items()
            if original != original_name
        }
        expr = _qualify_columns(
            expr, qualify_with, name, sibling_renames=other_sibling_renames
        )

    # A converter that only reads ANSI_SQL drops SNOWFLAKE-only expressions.
    # Use ANSI_SQL when we can establish that the SQL is portable.
    if is_portable_sql(expr):
        dialect = DIALECT_ANSI
    else:
        dialect = DIALECT_SNOWFLAKE
        warnings.warn(
            f"[{kind} '{name}'] expression uses Snowflake-specific SQL; "
            f"labelled {DIALECT_SNOWFLAKE}, so converters that read only "
            f"{DIALECT_ANSI} will drop this {kind}"
        )

    result = {
        "name": name,
        "expression": {
            "nonportable_dialects": [
                {"dialect": dialect, "expression": expr}
            ]
        },
    }

    description = entry.get("description")
    if description:
        result["description"] = description

    datatype, opaque_type = parse_snowflake_datatype(
        entry.get("data_type"), f"{kind} '{name}'"
    )
    if datatype:
        result["datatype"] = datatype

    ai_context = _ai_context(instructions=None, synonyms=entry.get("synonyms"))
    if ai_context:
        result["ai_context"] = ai_context

    stash = _stash_data(entry, _FIELD_STASH_KEYS)
    if opaque_type:
        # The spec's guidance for `Opaque` is to record the concrete type that it
        # stands in for. `ossie-to-snowflake` does not restore it yet, but keeping
        # it here means a future export can without a format change.
        stash["data_type"] = opaque_type
    write_stash(result, stash)

    _warn_dropped(
        entry, f"{kind} '{name}'", _FIELD_MAPPED_KEYS, _FIELD_STASH_KEYS,
        _FIELD_DROPPED_KEYS,
    )

    return result


def _convert_relationship(rel):
    """Converts a Snowflake relationship dict to an Ossie relationship dict."""
    name = rel.get("name")
    if _is_blank(name):
        raise SnowflakeConversionError(
            "Missing required 'name' field in relationship"
        )

    left_table = rel.get("left_table")
    if not left_table:
        raise SnowflakeConversionError(
            f"Relationship '{name}': missing required 'left_table' field"
        )
    right_table = rel.get("right_table")
    if not right_table:
        raise SnowflakeConversionError(
            f"Relationship '{name}': missing required 'right_table' field"
        )

    columns = rel.get("relationship_columns") or []
    if not isinstance(columns, list):
        raise SnowflakeConversionError(
            f"Relationship '{name}': 'relationship_columns' must be a list, got "
            f"{type(columns).__name__}"
        )
    pairs = [
        (c.get("left_column"), c.get("right_column"))
        for c in columns
        if isinstance(c, dict)
    ]
    from_columns = [left for left, _ in pairs]
    to_columns = [right for _, right in pairs]
    # `len(pairs) != len(columns)` catches entries that are not mappings at all,
    # which would otherwise be filtered out and leave an empty, silently broken join.
    if (
        not pairs
        or len(pairs) != len(columns)
        or not all(from_columns)
        or not all(to_columns)
    ):
        raise SnowflakeConversionError(
            f"Relationship '{name}': 'relationship_columns' must give at least one "
            "pair of left_column and right_column"
        )

    result = {
        "name": name,
        "from": left_table,
        "to": right_table,
        "from_columns": from_columns,
        "to_columns": to_columns,
    }

    _warn_dropped(
        rel,
        f"relationship '{name}'",
        _RELATIONSHIP_MAPPED_KEYS,
        (),
        _RELATIONSHIP_DROPPED_KEYS,
    )

    return result


def _parse_base_table(base_table, table_name):
    """Converts a Snowflake base_table into an Ossie dataset source string.

    The inverse of the export direction's ``_parse_source``: a
    ``{database, schema, table}`` triple becomes a dotted identifier and a
    ``{definition}`` subquery is carried through as written. Ossie requires a
    source, so a table without one is an error rather than a silent omission.
    """
    if not isinstance(base_table, dict) or not base_table:
        raise SnowflakeConversionError(
            f"Table '{table_name}': missing required 'base_table'; an Ossie dataset "
            "requires a source"
        )

    definition = base_table.get("definition")
    if definition:
        return str(definition).strip()

    parts = [base_table.get(key) for key in ("database", "schema", "table")]
    if not all(parts):
        raise SnowflakeConversionError(
            f"Table '{table_name}': 'base_table' must give database, schema and "
            "table, or a 'definition' subquery"
        )
    return ".".join(str(part).strip() for part in parts)


def _qualify_columns(expr, dataset, metric_name, sibling_renames=None):
    """Qualifies the bare column references in a lifted metric expression.

    A Snowflake table-level metric resolves against its own table, so ``SUM(amount)``
    is unambiguous there. At model scope the same expression names no table
    at all. It becomes ambiguous as soon as two datasets share a column name,
    and it no longer records which dataset the metric came from. The spec's
    reference form is ``dataset.field`` (``core-spec/expression_language.md``),
    so lifting a metric carries its table into the expression.

    A bare reference to another metric on the same table is different: once
    lifted, that name is a model-level metric, not a dataset field, so it is left
    unqualified -- with the sibling's own final name spliced in if lifting
    renamed it, per ``sibling_renames``. The caller excludes a metric's own name
    from ``sibling_renames`` for its own expression, so a metric aggregating a
    column that happens to share its name, like ``revenue`` over ``SUM(revenue)``,
    qualifies the column instead of reading as a self-reference.

    The parse tree is only used to locate the columns; the prefixes and renames
    are spliced into the original text at the offsets it reports, so everything
    else -- casing, spacing, comments, Snowflake-only functions -- survives
    verbatim.

    Args:
        expr: The metric expression as written in the Snowflake YAML.
        dataset: The Ossie dataset name the metric is being lifted from.
        metric_name: The metric's name, used in the warning message.
        sibling_renames: Maps every other metric name on this table to the name
            it is lifted under (identity for one that did not collide).

    Returns:
        The expression with every bare column reference qualified and every bare
        sibling-metric reference renamed, or the expression unchanged (with a
        warning) when its columns cannot be located.
    """
    try:
        tree = parse_one(expr, read=DIALECT_SNOWFLAKE.lower())
    except (ParseError, TokenError, RecursionError):
        return _warn_unqualified(expr, metric_name, dataset)

    sibling_lookup = {
        original.upper(): final for original, final in (sibling_renames or {}).items()
    }

    prefix_offsets = set()
    # start -> (end, replacement) for a bare reference to a renamed sibling metric.
    renames = {}
    for column in tree.find_all(exp.Column):
        if column.table:
            continue
        # The offset is reported at the opening quote of a quoted identifier, so
        # splicing there qualifies `"Amount"` as `orders."Amount"` and leaves the
        # quoting intact.
        start = column.this.meta.get("start")
        end = column.this.meta.get("end")
        if start is None or end is None:
            return _warn_unqualified(expr, metric_name, dataset)

        final_name = sibling_lookup.get(column.this.this.upper())
        if final_name is not None:
            if final_name != column.this.this:
                quoted = True if column.this.quoted else None
                replacement = exp.to_identifier(final_name, quoted=quoted).sql(
                    dialect=DIALECT_SNOWFLAKE.lower()
                )
                renames[start] = (end, replacement)
            continue

        prefix_offsets.add(start)

    # Quoted only when the dataset name cannot stand as a bare identifier, so a
    # name with a space or a leading digit survives and an ordinary name keeps the
    # casing Snowflake would resolve it with; a reserved word such as `order` is
    # quoted unconditionally, since sqlglot's own auto-quoting does not catch one.
    quoted = True if is_reserved_word(dataset) else None
    prefix = exp.to_identifier(dataset, quoted=quoted).sql(dialect=DIALECT_SNOWFLAKE.lower())

    # Right to left, so an earlier splice does not shift a later offset.
    for start in sorted(set(prefix_offsets) | set(renames), reverse=True):
        if start in renames:
            end, replacement = renames[start]
            expr = f"{expr[:start]}{replacement}{expr[end + 1:]}"
        else:
            expr = f"{expr[:start]}{prefix}.{expr[start:]}"
    return expr


def _warn_unqualified(expr, metric_name, dataset):
    """Warns that a lifted metric expression kept its bare column references."""
    warnings.warn(
        f"[metric '{metric_name}'] column references could not be located, so they "
        f"were not qualified with '{dataset}'; a bare column name is ambiguous "
        "once the metric is lifted to the model level"
    )
    return expr


def _all_field_entries(table):
    """Yields every dimension, time_dimension and fact entry of a Snowflake table."""
    for key in ("dimensions", "time_dimensions", "facts"):
        for entry in table.get(key) or []:
            if isinstance(entry, dict):
                yield entry


def _ai_context(instructions, synonyms):
    """Builds an Ossie ai_context object, or None when there is nothing to say."""
    result = {}
    if instructions:
        result["instructions"] = instructions
    if isinstance(synonyms, list) and synonyms:
        result["synonyms"] = list(synonyms)
    return result or None


def _duplicate_names(entries):
    """Returns the names that appear more than once across `entries`."""
    seen = set()
    duplicates = set()
    for entry in entries:
        name = entry.get("name")
        if name in seen:
            duplicates.add(name)
        seen.add(name)
    return duplicates


def _stash_data(source, stash_keys):
    """Collects the allowlisted Snowflake properties present on `source`."""
    return {key: source[key] for key in stash_keys if source.get(key)}


def _warn_dropped(source, context, mapped_keys, stash_keys, dropped_keys):
    """Warns about Snowflake properties that do not reach the Ossie output.

    Recognized-but-unmappable properties are reported by name; anything this
    converter does not recognize at all is reported separately, since that is the
    signal that the Snowflake model uses something newer than this mapping.
    """
    known = set(mapped_keys) | set(stash_keys) | set(dropped_keys)

    dropped = [key for key in dropped_keys if source.get(key)]
    if dropped:
        warnings.warn(
            f"Dropped from {context} (no Ossie counterpart): " + ", ".join(dropped)
        )

    unknown = sorted(key for key in source if key not in known)
    if unknown:
        warnings.warn(
            f"Dropped from {context} (not recognized by this converter): "
            + ", ".join(unknown)
        )
