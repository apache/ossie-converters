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
Converts an Ossie YAML semantic model to LookML, the semantic modeling
language for Looker (Google Cloud's semantic layer over BigQuery). Pure offline
conversion: no BigQuery or Looker connection required.

The converter prefers BIGQUERY-dialect expressions, then ANSI_SQL, then
top-level expression.sql. Only that last form carries portable SQL semantics.
Expressions are parsed with sqlglot so that every column
reference can be rewritten to the LookML substitution operator (`${TABLE}.col`
inside a view, `${view.field}` across views) and so that aggregate metrics can
be typed as native LookML measures.

Mapping summary:
    Ossie document        -> one LookML document: views, then explores
    Ossie dataset         -> view (sql_table_name / derived_table, primary key)
    Ossie field           -> dimension, or dimension_group for temporal types
    Ossie metric          -> measure in the view of the dataset it aggregates
    Ossie relationship    -> explore on the many-side dataset with joins that
                             follow the relationship graph transitively
"""

import re
import warnings
from collections import Counter

import sqlglot
import yaml
from sqlglot import exp


SUPPORTED_VERSION = "0.3.0.dev0"

# Only these named alternatives can override the top-level portable SQL.
_DIALECT_PREFERENCE = ("BIGQUERY", "ANSI_SQL")

class _OssieSQL(sqlglot.Dialect):
    class Parser(sqlglot.Dialect.parser_class):
        # Preserve the three authored operands until the column types are known.
        # In particular, an end column named day is still an expression.
        FUNCTIONS = {
            **sqlglot.Dialect.parser_class.FUNCTIONS,
            "DATEDIFF": lambda args: exp.Anonymous(this="DATEDIFF", expressions=args),
        }


def _quoted_column(arg):
    return isinstance(arg, exp.Column) and isinstance(arg.this, exp.Identifier) and arg.this.quoted


def _ansi_datediff(args):
    # Keep the original end operand when only the first argument can be
    # the unit. The default builder would turn the end into an uppercase unit.
    if len(args) == 3 and _interval_part_name(args[0]):
        if _quoted_column(args[2]) or (_quoted_column(args[0]) and not _interval_part_name(args[2])):
            return exp.Anonymous(this="DATEDIFF", expressions=args)
    return sqlglot.Dialect.parser_class.FUNCTIONS["DATEDIFF"](args)


class _AnsiSQL(sqlglot.Dialect):
    class Parser(sqlglot.Dialect.parser_class):
        FUNCTIONS = {**sqlglot.Dialect.parser_class.FUNCTIONS, "DATEDIFF": _ansi_datediff}


_SQLGLOT_DIALECTS = {"BIGQUERY": "bigquery", "ANSI_SQL": _AnsiSQL, "OSSIE_SQL_2026": _OssieSQL}

# Ossie DATEADD/DATEDIFF take a unit as the first argument. sqlglot's default
# reader treats that unit as a column, so _qualify would emit ${TABLE}.day and
# BigQuery has no DATEADD. Canonical names are the BigQuery date_part values.
# Dispatch DATE_ADD / DATETIME_ADD / TIMESTAMP_ADD from the operand field's
# Date / DateTime / DateTimeTz datatype. HOUR/MINUTE/SECOND are not DATE_ADD
# parts; WEEK/MONTH/QUARTER/YEAR are not TIMESTAMP_ADD parts.
_DATE_PARTS = {
    "YEAR": "YEAR", "YEARS": "YEAR", "YY": "YEAR", "YYYY": "YEAR",
    "QUARTER": "QUARTER", "QUARTERS": "QUARTER",
    "MONTH": "MONTH", "MONTHS": "MONTH", "MM": "MONTH",
    "WEEK": "WEEK", "WEEKS": "WEEK",  # DATE_ADD; DATE_DIFF and DATE_TRUNC use WEEK(MONDAY)
    "DAY": "DAY", "DAYS": "DAY", "DD": "DAY", "D": "DAY",
}
_TIMESTAMP_PARTS = {
    "HOUR": "HOUR", "HOURS": "HOUR", "HH": "HOUR",
    "MINUTE": "MINUTE", "MINUTES": "MINUTE", "MI": "MINUTE",
    "SECOND": "SECOND", "SECONDS": "SECOND", "SS": "SECOND",
}
_HMS_PARTS = frozenset(_TIMESTAMP_PARTS.values())
_TIMESTAMP_UNSUPPORTED_PARTS = frozenset({"WEEK", "MONTH", "QUARTER", "YEAR"})
_ADD_CTOR = {
    "date": exp.DateAdd,
    "datetime": exp.DatetimeAdd,
    "timestamp": exp.TimestampAdd,
}
_DIFF_CTOR = {
    "date": exp.DateDiff,
    "datetime": exp.DatetimeDiff,
    "timestamp": exp.TimestampDiff,
}
_ADD_SPELLING = {
    "date": "DATE_ADD",
    "datetime": "DATETIME_ADD",
    "timestamp": "TIMESTAMP_ADD",
}
_DIFF_SPELLING = {
    "date": "DATE_DIFF",
    "datetime": "DATETIME_DIFF",
    "timestamp": "TIMESTAMP_DIFF",
}
_NESTED_ADD_TYPE = {
    exp.DateAdd: "Date",
    exp.DatetimeAdd: "DateTime",
    exp.TimestampAdd: "DateTimeTz",
}
_DATE_ADD_NAMES = frozenset({"DATEADD"})
_DATE_DIFF_NAMES = frozenset({"DATEDIFF"})

# A valid LookML object name (view, field, join); also a bare SQL identifier.
_LOOKML_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# A `${view.field}` reference, capturing the view (`${TABLE}` and `${field}`
# have no dot inside the braces).
_VIEW_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\.")

# sqlglot meta key set by _unwrap_filters on a filtered aggregate whose value
# reads no field (COUNT(*), COUNT(1), SUM(1)).
_READS_NO_FIELD = "ossie_reads_no_field"

# Root `meta` key: the dialect _parse read an expression as, when that is not
# the dialect it is tagged with.
_READ_AS = "ossie_read"

# Expressions that need no parentheses as an operand: a `${...}` reference
# (a Var after _qualify), a parenthesized expression, IF(...) and CASE ... END.
# Not every sqlglot Func qualifies: And and Or are Funcs.
_SELF_DELIMITED = (exp.Var, exp.Paren, exp.If, exp.Case)

# Ossie `datatype` -> LookML dimension `type`.
_SCALAR_TYPES = {
    "String": "string",
    "Integer": "number",
    "Decimal": "number",
    "Float": "number",
    "Boolean": "yesno",
    # LookML has no time-of-day type; keep the value as a string.
    "Time": "string",
}

# Ossie temporal `datatype` -> LookML dimension_group `datatype`.
_TEMPORAL_TYPES = {
    "Date": "date",
    "DateTime": "datetime",
    "DateTimeTz": "timestamp",
}

_DATE_TIMEFRAMES = ["raw", "date", "week", "month", "quarter", "year"]
_TIMESTAMP_TIMEFRAMES = ["raw", "time", "date", "week", "month", "quarter", "year"]

# sqlglot aggregate node -> LookML measure type, for aggregates over a
# row-level expression (symmetric-aggregate safe in Looker).
_NATIVE_MEASURES = {
    exp.Sum: "sum",
    exp.Avg: "average",
    exp.Min: "min",
    exp.Max: "max",
}


class OssieConversionError(Exception):
    """Raised when an Ossie YAML cannot be converted to LookML."""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def convert_ossie_to_lookml(ossie_yaml_str):
    """Top-level entry point. Parses Ossie YAML, validates, converts, returns a
    LookML document as a string.

    Expects the standard Ossie document format::

        version: "0.3.0.dev0"
        name: ...
        datasets: [...]

    Args:
        ossie_yaml_str: Ossie YAML as a string.

    Returns:
        LookML document string.

    Raises:
        OssieConversionError: If the input cannot be converted.
    """
    try:
        root = yaml.safe_load(ossie_yaml_str)
    except yaml.YAMLError as e:
        first_line = str(e).splitlines()[0]
        raise OssieConversionError(f"Invalid Ossie YAML: {first_line}")
    if not isinstance(root, dict):
        raise OssieConversionError("Invalid Ossie YAML: expected a mapping at the root")

    version_str = str(root.get("version", ""))
    if version_str != SUPPORTED_VERSION:
        raise OssieConversionError(
            f"Unsupported Ossie specification version '{version_str}'. "
            f"Supported: {SUPPORTED_VERSION}"
        )

    if "semantic_model" in root:
        raise OssieConversionError(
            "Legacy 'semantic_model' wrappers are not supported; "
            "place the model properties directly at the document root"
        )

    if "dialects" in root or "vendors" in root:
        raise OssieConversionError("Root dialects and vendors are not supported by the Ossie spec")

    # Document metadata is consumed here; it is not a dropped model property.
    model = {
        key: value for key, value in root.items()
        if key != "version"
    }
    return _convert_model(model)


def _convert_model(ossie):
    """Converts the root Ossie model dict to a LookML document string."""
    name = ossie.get("name")
    if not name:
        raise OssieConversionError("Missing required 'name' field in semantic model")

    datasets = _require_list(ossie, "datasets", "Model")
    if not datasets:
        warnings.warn(f"Model '{name}' has no datasets; output will be empty")

    plans = {}
    for index, dataset in enumerate(datasets, 1):
        _require_mapping(dataset, f"Dataset #{index}")
        plan = _plan_dataset(dataset)
        if plan.name in plans:
            raise OssieConversionError(f"Duplicate dataset name '{plan.name}'")
        plans[plan.name] = plan

    model_metrics = _require_list(ossie, "metrics", "Model")
    metric_names = set()
    for index, metric in enumerate(model_metrics, 1):
        _require_mapping(metric, f"Metric #{index}")
        metric_name = _metric_name(metric)
        if metric_name in metric_names:
            raise OssieConversionError(f"Duplicate metric name '{metric_name}'")
        metric_names.add(metric_name)

    # Every declared metric name is reserved before any measure is planned, so
    # hidden helper measures never take a name a metric will need.
    for plan in plans.values():
        plan.reserved_names = plan.metric_names | metric_names

    # Dataset-scoped metrics first, so they keep their own names in their view.
    for plan in plans.values():
        for metric in plan.raw_metrics:
            _plan_metric(metric, plans, scope=plan)
    for metric in model_metrics:
        _plan_metric(metric, plans)

    raw_relationships = _require_list(ossie, "relationships", "Model")
    for index, rel in enumerate(raw_relationships, 1):
        _require_mapping(rel, f"Relationship #{index}")
    relationships = _plan_relationships(raw_relationships, plans)
    _warn_ai_context(ossie, "model", used=("instructions",))

    header = ["# Generated by the Ossie -> LookML converter", f"# Ossie model: {name}"]
    for line in _model_description(ossie).splitlines():
        header.append(f"# {line}")

    blocks = ["\n".join(header)]
    if plans:
        blocks.append("# Views (one per Ossie dataset; place in .view.lkml files)")
        blocks.extend(_render_view(plan) for plan in plans.values())
        blocks.append(
            "# Explores (place in a .model.lkml file alongside `connection` and `include`)"
        )
        blocks.extend(_render_explores(relationships, plans))

    _warn_dropped_fields(ossie, "model")

    return "\n\n".join(blocks) + "\n"


def _model_description(ossie):
    """Combines `description` and a string `ai_context.instructions` into a
    human-readable description for the model header."""
    description = _description(ossie, "Model")
    ai_context = ossie.get("ai_context")
    if isinstance(ai_context, str) and ai_context:
        description = f"{description}\n{ai_context}".strip()
    elif isinstance(ai_context, dict):
        instructions = ai_context.get("instructions")
        if isinstance(instructions, str) and instructions:
            description = f"{description}\n{instructions}".strip()
    return description


# ---------------------------------------------------------------------------
# Datasets -> views
# ---------------------------------------------------------------------------

class _Field:
    """A planned LookML field (dimension or dimension_group) for an Ossie field."""

    def __init__(self, name, lookml_name, kind, sql, column=None):
        self.name = name                # Ossie field name
        self.lookml_name = lookml_name  # dimension or dimension_group name
        self.kind = kind                # "dimension" | "group"
        self.sql = sql                  # LookML sql with ${TABLE} references
        self.column = column            # bare physical column, if the expression is one
        self.type = None                # dimension type
        self.datatype = None            # dimension_group datatype
        self.timeframes = None
        self.primary_key = False
        self.convert_tz = None
        self.label = None
        self.description = None

    @property
    def ref(self):
        """The name other LookML references this field by: `${view.<ref>}`."""
        return f"{self.lookml_name}_raw" if self.kind == "group" else self.lookml_name

    def exposed_names(self):
        """The LookML field names this field occupies in its view."""
        if self.kind == "group":
            return {self.lookml_name, *(f"{self.lookml_name}_{tf}" for tf in self.timeframes)}
        return {self.lookml_name}


class _Measure:
    def __init__(self, name, lookml_type, sql, hidden=False, description=None):
        self.name = name
        self.type = lookml_type
        self.sql = sql
        self.hidden = hidden
        self.description = description


class _Dataset:
    """A planned LookML view for an Ossie dataset."""

    def __init__(self, dataset):
        self.name = dataset.get("name")
        if not self.name:
            raise OssieConversionError("Missing required 'name' field in dataset")
        if not _is_lookml_name(self.name):
            raise OssieConversionError(
                f"Dataset '{self.name}': name is not a valid LookML view name"
            )
        context = f"Dataset '{self.name}'"
        self.source = dataset.get("source")
        # Validated up front: Looker would silently fall back to the view name
        # as the table if sql_table_name were omitted.
        self.table_clause = _convert_source(self.source, self.name)
        self.primary_key = _require_name_list(dataset, "primary_key", context)
        self.raw_fields = _require_list(dataset, "fields", context)
        for index, field in enumerate(self.raw_fields, 1):
            _require_mapping(field, f"{context}: field #{index}")
        self.raw_metrics = _require_list(dataset, "metrics", context)
        self.metric_names = set()      # names of its dataset-scoped metrics
        self.reserved_names = set()    # every metric name a measure here may need
        for index, metric in enumerate(self.raw_metrics, 1):
            _require_mapping(metric, f"{context}: metric #{index}")
        self.description = _entity_description(dataset, context)
        self.fields = []
        # Source column -> temporal datatype of the first field that just selects it.
        self.column_types = {}
        self.pk_dimension = None
        self.measures = []
        self._refs = {}
        # Every LookML field name the view exposes (dimensions, the fields a
        # dimension_group expands to, measures); LookML needs them unique.
        self.used_names = set()

    def register(self, field):
        clash = field.exposed_names() & self.used_names
        if clash:
            raise OssieConversionError(
                f"Dataset '{self.name}': field '{field.name}' would emit LookML "
                f"name(s) {', '.join(sorted(clash))} that the view already uses"
            )
        self.fields.append(field)
        self.used_names.update(field.exposed_names())
        if field.column:
            self._refs.setdefault(field.column.upper(), field)
        self._refs[field.name.upper()] = field

    def free_name(self, *candidates):
        """The first candidate no field in the view uses yet; falls back to
        numbering the last one."""
        for candidate in candidates:
            if candidate not in self.used_names:
                return candidate
        base = candidates[-1]
        n = 2
        while f"{base}_{n}" in self.used_names:
            n += 1
        return f"{base}_{n}"

    def add_measure(self, measure):
        self.used_names.add(measure.name)
        self.measures.append(measure)

    def resolve(self, column):
        """Returns the planned field that exposes `column` (by field name, or
        by the bare column the field's expression selects), or None."""
        return self._refs.get(str(column).upper())


def _plan_dataset(dataset):
    plan = _Dataset(dataset)
    fields = plan.raw_fields

    names = set()
    for field in fields:
        name = field.get("name")
        if not name:
            raise OssieConversionError(
                f"Dataset '{plan.name}': missing required 'name' in field"
            )
        if not _is_lookml_name(name):
            raise OssieConversionError(
                f"Field '{plan.name}.{name}': name is not a valid LookML field name"
            )
        if name in names:
            raise OssieConversionError(
                f"Dataset '{plan.name}': duplicate field name '{name}'"
            )
        names.add(name)
        datatype = field.get("datatype")
        if datatype is not None and not isinstance(datatype, str):
            raise OssieConversionError(
                f"Field '{plan.name}.{name}': 'datatype' must be a string"
            )

    # Fields and dataset-scoped metrics share one namespace (Ossie spec,
    # Metric Scoping, rule 2).
    for metric in plan.raw_metrics:
        metric_name = _metric_name(metric, f"Dataset '{plan.name}': ")
        if metric_name in names:
            raise OssieConversionError(
                f"Dataset '{plan.name}': '{metric_name}' is both a field and a metric"
            )
        if metric_name in plan.metric_names:
            raise OssieConversionError(
                f"Dataset '{plan.name}': duplicate metric name '{metric_name}'"
            )
        plan.metric_names.add(metric_name)

    # Pick each field's expression first: a field with no usable dialect is
    # skipped and must not reserve names in the view.
    selected = {}
    for field in fields:
        context = f"Field '{plan.name}.{field['name']}'"
        _warn_ai_context(field, context, used=("synonyms", "instructions"))
        selected[field["name"]] = _extract_expression(field.get("expression"), context)

    # Like _Dataset.resolve, match a field name or the bare column it selects.
    # Only inspect source columns if a quoted DATEDIFF argument needs them.
    def has_field(column):
        key = column.upper()
        if key not in field_names and not source_names:
            for expr, dialect in selected.values():
                source = _bare_column(expr, dialect)
                if source:
                    source_names.add(source.upper())
        return key in field_names or key in source_names

    field_names = {name.upper() for name, (expr, _) in selected.items() if expr is not None}
    source_names = set()
    extracted = {}
    for field in fields:
        name = field["name"]
        extracted[name] = _check_datediff(
            selected[name], field["expression"], f"Field '{plan.name}.{name}'", has_field
        )
    emitted = {name for name, (expr, _) in extracted.items() if expr is not None}

    # Known before any field is qualified, so that typing an operand does not
    # depend on the order fields are declared in.
    for field in fields:
        datatype = field.get("datatype")
        if datatype not in _TEMPORAL_TYPES:
            continue
        column = _bare_column(*extracted[field["name"]])
        if column is not None:
            plan.column_types.setdefault(column.upper(), datatype)

    # A temporal field `created_time` becomes `dimension_group: created`, unless
    # the shorter name, or a timeframe it expands to (`created_date`), would
    # collide with another field, another group, or a dataset-scoped metric.
    group_names = Counter()
    for field in fields:
        if field["name"] in emitted and _is_temporal(field):
            group_names[_strip_time_suffix(field["name"])] += 1

    for field in fields:
        name = field["name"]
        context = f"Field '{plan.name}.{name}'"
        expr, dialect = extracted[name]
        if expr is None:
            continue
        sql, column, _ = _qualify(expr, dialect, plan.name, {plan.name: plan}, context)

        if _is_temporal(field):
            datatype = field.get("datatype")
            lookml_datatype = _TEMPORAL_TYPES.get(datatype)
            timeframes = _DATE_TIMEFRAMES if lookml_datatype == "date" else _TIMESTAMP_TIMEFRAMES
            # Names the group must not take: every other emitted field, what
            # the groups and dimensions planned so far expose, and the
            # dataset's declared metric names.
            taken = (emitted - {name}) | plan.used_names | plan.metric_names
            short = _strip_time_suffix(name)
            expands_to = {short, *(f"{short}_{tf}" for tf in timeframes)}
            if short != name and (group_names[short] > 1 or (expands_to & taken)):
                short = name
            clashing = [tf for tf in timeframes if f"{short}_{tf}" in taken]
            if "raw" in clashing:
                raise OssieConversionError(
                    f"{context}: dimension_group '{short}' needs '{short}_raw' (its "
                    f"join and measure reference), which another field or metric "
                    f"already uses"
                )
            if clashing:
                warnings.warn(
                    f"{context}: dropped "
                    + ", ".join(f"timeframe '{tf}' ('{short}_{tf}' is already a field or metric)" for tf in clashing)
                    + f" from dimension_group '{short}'"
                )
                timeframes = [tf for tf in timeframes if tf not in clashing]
            planned = _Field(name, short, "group", sql, column)
            planned.datatype = lookml_datatype
            # Ossie DateTime (BigQuery DATETIME) is civil time with no zone;
            # Looker's default timezone conversion would shift it.
            planned.convert_tz = lookml_datatype == "datetime"
            planned.timeframes = timeframes
        else:
            if _is_time(field) is True and field.get("datatype") is None:
                warnings.warn(
                    f"{context}: is_time without a datatype; emitted as a string "
                    f"dimension (a time dimension_group would make Looker treat "
                    f"the column as a TIMESTAMP). Set datatype to Date, DateTime "
                    f"or DateTimeTz to get timeframes"
                )
            planned = _Field(name, name, "dimension", sql, column)
            planned.type = _dimension_type(field.get("datatype"), context)

        planned.label = field.get("label")
        planned.description = _entity_description(field, context)
        plan.register(planned)
        _warn_dropped_fields(field, context, skip=("label",))

    _plan_primary_key(plan)
    _warn_ai_context(dataset, f"Dataset '{plan.name}'", used=("synonyms", "instructions"))
    _warn_dropped_fields(
        dataset, f"dataset '{plan.name}'",
        extra=["unique_keys"] if dataset.get("unique_keys") else None,
    )
    return plan


def _is_temporal(field):
    """A field becomes a dimension_group when its datatype is temporal, unless
    it sets is_time: false (explicit is_time always wins, Ossie spec). is_time
    is a role, not a type: is_time: true alone does not make a group, since
    Looker would treat a string or integer column as a TIMESTAMP."""
    return field.get("datatype") in _TEMPORAL_TYPES and _is_time(field) is not False


def _is_time(field):
    """The field's explicit dimension.is_time, or None when it is not set."""
    dimension = field.get("dimension")
    return dimension.get("is_time") if isinstance(dimension, dict) else None


def _dimension_type(datatype, context):
    if datatype is None:
        return "string"
    if datatype in _TEMPORAL_TYPES:
        # A temporal field with is_time: false: kept off the time axis as a
        # plain value, like Time, without Looker's date casts and conversion.
        return "string"
    if datatype == "Opaque":
        warnings.warn(
            f"{context}: datatype 'Opaque' has no LookML mapping; emitted as type: string"
        )
        return "string"
    lookml_type = _SCALAR_TYPES.get(datatype)
    if lookml_type is None:
        warnings.warn(
            f"{context}: unrecognized datatype '{datatype}'; emitted as type: string"
        )
        return "string"
    return lookml_type


def _plan_primary_key(plan):
    """Marks the single-column key dimension, or synthesizes a hidden
    concatenated dimension for composite keys and keys over dimension_groups
    (Looker allows primary_key on exactly one plain dimension per view)."""
    if not plan.primary_key:
        return
    if len(plan.primary_key) == 1:
        field = plan.resolve(plan.primary_key[0])
        if field is not None and field.kind == "dimension":
            field.primary_key = True
            return

    # Keys name fields, so take each one's expression (a key over a column no
    # field exposes falls back to the physical column).
    parts = []
    for key in plan.primary_key:
        field = plan.resolve(key)
        key_sql = field.sql if field is not None else f"${{TABLE}}.{key}"
        parts.append(f"CAST({key_sql} AS STRING)")
    sql = parts[0] if len(parts) == 1 else "CONCAT(" + ", '|', ".join(parts) + ")"
    name = plan.free_name("primary_key", "pk", "ossie_primary_key")
    plan.pk_dimension = _Field("primary_key", name, "dimension", sql)
    plan.pk_dimension.type = "string"
    plan.pk_dimension.primary_key = True
    plan.used_names.add(name)


def _render_view(plan):
    lines = [f"view: {plan.name} {{"]

    lines.append(_indent(plan.table_clause, 1))
    lines.append("")

    # LookML views have no description parameter; keep the text as a comment
    # here and emit it on the explore, which does.
    if plan.description:
        for line in plan.description.splitlines():
            lines.append(_indent(f"# {line}", 1))
        lines.append("")

    if plan.pk_dimension is not None:
        pk = plan.pk_dimension
        lines.append(_indent(
            "\n".join([
                f"dimension: {pk.lookml_name} {{",
                "  primary_key: yes",
                "  hidden: yes",
                "  type: string",
                f"  sql: {pk.sql} ;;",
                "}",
            ]), 1))
        lines.append("")

    for field in plan.fields:
        lines.append(_indent(_render_field(field), 1))
        lines.append("")

    for measure in plan.measures:
        lines.append(_indent(_render_measure(measure), 1))
        lines.append("")

    while len(lines) > 1 and lines[-1] == "":
        lines.pop()
    lines.append("}")
    return "\n".join(lines)


def _render_field(field):
    if field.kind == "group":
        lines = [f"dimension_group: {field.lookml_name} {{", "  type: time"]
        if field.datatype:
            lines.append(f"  datatype: {field.datatype}")
        if field.convert_tz:
            lines.append("  convert_tz: no")
        lines.append(f"  timeframes: [{', '.join(field.timeframes)}]")
    else:
        lines = [f"dimension: {field.lookml_name} {{"]
        if field.primary_key:
            lines.append("  primary_key: yes")
        lines.append(f"  type: {field.type}")
    lines.append(f"  sql: {field.sql} ;;")
    if field.label:
        lines.append(f'  label: "{_escape(field.label)}"')
    if field.description:
        lines.append(f'  description: "{_escape(field.description)}"')
    lines.append("}")
    return "\n".join(lines)


def _render_measure(measure):
    lines = [f"measure: {measure.name} {{"]
    if measure.hidden:
        lines.append("  hidden: yes")
    lines.append(f"  type: {measure.type}")
    if measure.sql is not None:
        lines.append(f"  sql: {measure.sql} ;;")
    if measure.description:
        lines.append(f'  description: "{_escape(measure.description)}"')
    lines.append("}")
    return "\n".join(lines)


def _convert_source(source, dataset_name):
    """Builds the LookML table clause from an Ossie `source`.

    Returns a `sql_table_name: ... ;;` line for table references (backtick-
    quoting a 3-part BigQuery `project.dataset.table`), or a `derived_table`
    block for subquery sources. `source` is required by the Ossie spec, and
    without it Looker would use the view name as the table, so an empty
    source is an error rather than a warning.
    """
    if source is not None and not isinstance(source, str):
        raise OssieConversionError(f"Dataset '{dataset_name}': 'source' must be a string")
    source_stripped = (source or "").strip()
    if not source_stripped:
        raise OssieConversionError(
            f"Dataset '{dataset_name}': missing required 'source' (Looker would "
            f"fall back to the view name as the table)"
        )

    upper = source_stripped.upper()
    if upper.startswith(("SELECT ", "SELECT\n", "SELECT\t",
                         "WITH ", "WITH\n", "WITH\t")):
        return (
            "derived_table: {\n"
            + _indent(f"sql: {source_stripped} ;;", 1)
            + "\n}"
        )

    if "`" in source_stripped:
        # Already quoted (wholly or per part); wrapping again would be invalid.
        return f"sql_table_name: {source_stripped} ;;"

    parts = source_stripped.split(".")
    if len(parts) == 3:
        # BigQuery fully-qualified names are conventionally backtick-quoted.
        return f"sql_table_name: `{source_stripped}` ;;"

    # Fall back to emitting the reference as-is rather than failing; Looker can
    # resolve 1- or 2-part names against the connection's default project.
    return f"sql_table_name: {source_stripped} ;;"


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------

def _ambiguous_ansi_datediff(sql, has_field):
    """Check the original arguments before the default parser chooses a unit."""
    if "DATEDIFF" not in sql.upper():
        return False
    try:
        tree = sqlglot.parse_one(sql, read=_OssieSQL)
    except sqlglot.errors.SqlglotError:
        # Leave malformed SQL and BigQuery fallback to _parse.
        return False
    for call in tree.find_all(exp.Anonymous):
        if call.name.upper() != "DATEDIFF" or isinstance(call.parent, exp.Dot):
            continue
        args = call.expressions
        if len(args) == 3 and _interval_part_name(args[0]) and _interval_part_name(args[2]):
            # A quoted first argument can disambiguate a unit-last call
            # only when it names a field in scope.
            if _quoted_column(args[0]) and has_field is not None and not has_field(args[0].name):
                return True
            if _quoted_column(args[0]) == _quoted_column(args[2]):
                return True
    return False


def _check_datediff(selected, expression, context, has_field):
    value, dialect = selected
    if dialect == "ANSI_SQL" and _ambiguous_ansi_datediff(value, has_field):
        reason = "ANSI_SQL does not define the argument order of DATEDIFF"
        portable_sql = expression.get("sql")
        if isinstance(portable_sql, str) and portable_sql.strip():
            warnings.warn(f"{context}: {reason}, using top-level sql")
            return portable_sql, "OSSIE_SQL_2026"
        warnings.warn(f"Skipping {context}: {reason}")
        return None, None
    return value, dialect


def _extract_expression(expression, context):
    """Selects the best dialect expression for BigQuery/LookML.

    Prefer BIGQUERY, then ANSI_SQL, then top-level sql. The OSSIE_SQL_2026
    label identifies top-level sql internally. A tagged entry is opaque. Return
    (expression, dialect), or (None, None) if only unsupported or blank
    dialect entries are present (the caller skips the entry). Raises OssieConversionError if the
    expression block is missing or malformed.
    """
    if expression is None or not isinstance(expression, dict):
        raise OssieConversionError(f"Missing or malformed expression for {context}")

    dialects = _require_list(expression, "nonportable_dialects", context)
    available = {}
    for index, d in enumerate(dialects, 1):
        _require_mapping(d, f"{context}: dialect #{index}")
        dialect_name = d.get("dialect") or ""
        if not isinstance(dialect_name, str):
            raise OssieConversionError(f"{context}: dialect #{index}: 'dialect' must be a string")
        value = d.get("expression")
        if value is None:
            continue
        if not isinstance(value, str):
            raise OssieConversionError(
                f"{context}: dialect #{index}: expression must be a string, "
                f"got {type(value).__name__}"
            )
        # A blank entry is unusable; let a lower-priority expression stand in.
        if not value.strip():
            continue
        available.setdefault(dialect_name.upper(), value)

    portable_sql = expression.get("sql")
    if not isinstance(portable_sql, str) or not portable_sql.strip():
        portable_sql = None

    for dialect_name in _DIALECT_PREFERENCE:
        if dialect_name not in available:
            continue
        value = available[dialect_name]
        return value, dialect_name

    if portable_sql is not None:
        return portable_sql, "OSSIE_SQL_2026"
    if not dialects:
        raise OssieConversionError(f"Missing expression for {context}")

    dialect_names = [str(d.get("dialect", "")) for d in dialects]
    warnings.warn(
        f"Skipping {context}: no usable BigQuery-compatible expression "
        f"(has nonportable_dialects: {', '.join(dialect_names)}; requires top-level sql "
        f"or one of {', '.join(_DIALECT_PREFERENCE)})"
    )
    return None, None


def _parse(expr, dialect, context):
    """Parses an expression in its Ossie dialect; returns None (with a
    warning) when sqlglot cannot read it, in which case the caller emits the
    text verbatim. SqlglotError covers tokenizer errors (an unterminated
    string) as well as parse errors."""
    try:
        tree = sqlglot.parse_one(expr, read=_SQLGLOT_DIALECTS[dialect])
    except sqlglot.errors.SqlglotError as e:
        first_line = str(e).splitlines()[0]
        if dialect != "BIGQUERY":
            # BigQuery SQL is often tagged ANSI_SQL (backtick identifiers are
            # the usual tell). Reading it as BigQuery only after the ANSI
            # read failed cannot change the meaning of valid ANSI.
            try:
                tree = sqlglot.parse_one(expr, read="bigquery")
            except sqlglot.errors.SqlglotError:
                pass
            else:
                warnings.warn(
                    f"{context}: not valid {dialect} ({first_line}); read as BIGQUERY"
                )
                tree.meta[_READ_AS] = "BIGQUERY"
                return _normalize_ossie_date_functions(tree, expr, "BIGQUERY")
        warnings.warn(
            f"{context}: could not parse expression ({first_line}); emitted "
            f"verbatim, verify column references in LookML"
        )
        return None
    return _normalize_ossie_date_functions(tree, expr, dialect)


def _bare_column(expr, dialect):
    """The column `expr` selects when it is a single bare identifier, else None.
    Reads `expr` the way _parse does, but silently: _parse reports problems."""
    if expr is None:
        return None
    for read in (_SQLGLOT_DIALECTS[dialect], "bigquery"):
        try:
            tree = sqlglot.parse_one(expr, read=read)
        except sqlglot.errors.SqlglotError:
            continue
        if isinstance(tree, exp.Column) and not tree.table and not tree.args.get("db"):
            return tree.name
        return None
    return None


def _normalize_ossie_date_functions(tree, original, dialect):
    """Freeze DATEADD/DATEDIFF units and rebuild DATEDIFF's end argument.

    sqlglot's default reader treats the unit as a column, so ``_metric_home``
    and the dataset-scope check would see ``day`` / ``hour`` as columns, and
    DATEDIFF's end date sits in ``unit`` as a Var. Datatype dispatch stays in
    ``_qualify``.
    """
    root = tree
    for node in reversed(list(tree.walk())):
        replacement = _normalize_ossie_date_function(node, original, dialect)
        if replacement is node:
            continue
        if node is root:
            root = replacement
        else:
            node.replace(replacement)
    return root


def _normalize_ossie_date_function(node, original, dialect):
    if isinstance(node, exp.Anonymous):
        name = str(node.this).upper()
        args = list(node.expressions)
        if name in _DATE_ADD_NAMES | _DATE_DIFF_NAMES and len(args) == 3:
            return _anonymous_with_frozen_unit(node, args)
        return node
    if isinstance(node, exp.DateDiff) and dialect != "BIGQUERY":
        # Default reader: DATEDIFF(day, start, end) has this=day (a column)
        # and unit=END_DATE. Skip on BIGQUERY so DATE_DIFF(day, first_day,
        # ISOWEEK) stays a column named day.
        if dialect == "ANSI_SQL" and _quoted_column(node.this):
            return node
        part = _interval_part_name(node.this)
        if part and not _date_part_name(node.args.get("unit")):
            end = _end_from_unit(
                node.args.get("unit"), _datediff_end_source(node, original)
            )
            return exp.Anonymous(
                this="DATEDIFF",
                expressions=[
                    _freeze_date_part(node.this),
                    node.expression,
                    end,
                ],
            )
    return node


def _rewrite_ossie_date_functions(tree, dialect, context, home, types):
    """Rewrite DATE_TRUNC/DATEADD/DATEDIFF bottom-up so nested calls are rewritten too.

    sqlglot ``transform`` does not walk children of a replaced node, so a
    DATEADD whose amount is a DATEDIFF would keep the inner call in the
    default-reader shape. Unit/end structure is normalized in ``_parse``;
    this runs from ``_qualify`` once field datatypes are known.
    """
    root = tree
    for node in reversed(list(tree.walk())):
        replacement = _rewrite_ossie_date_function(
            node, dialect, context, home, types
        )
        if replacement is node:
            continue
        if node is root:
            root = replacement
        else:
            node.replace(replacement)
    return root


def _rewrite_ossie_date_function(node, dialect, context, home, types):
    """DATE_TRUNC('week', d) -> DATE_TRUNC(d, WEEK(MONDAY));
    DATEADD/DATEDIFF -> DATE_/DATETIME_/TIMESTAMP_ ADD or DIFF."""
    if dialect == "OSSIE_SQL_2026":
        if isinstance(node, exp.Extract) and node.name.upper() == "DAYOFWEEK":
            return exp.DayOfWeekIso(this=node.expression)
        if isinstance(node, exp.Anonymous) and node.name.upper() == "DATE_PART" and not isinstance(node.parent, exp.Dot):
            args = node.expressions
            if len(args) == 2:
                part, value = args
                if isinstance(part, exp.Literal) and part.is_string and part.name.upper() == "DAYOFWEEK":
                    return exp.DayOfWeekIso(this=value)
    if isinstance(node, exp.Anonymous):
        name = str(node.this).upper()
        args = list(node.expressions)
        if name in _DATE_ADD_NAMES and len(args) == 3:
            rewritten = _rewrite_date_add(
                args[0], args[1], args[2], context, home, types
            )
            return rewritten or _anonymous_with_frozen_unit(node, args)
        if name in _DATE_DIFF_NAMES and len(args) == 3:
            rewritten = _rewrite_date_diff(
                args[0], args[1], args[2], context, home, types
            )
            return rewritten or _anonymous_with_frozen_unit(node, args)
        return node
    if isinstance(node, exp.DateTrunc) and dialect != "BIGQUERY":
        # BigQuery bare WEEK starts Sunday; Ossie DATE_TRUNC('week', ...) is Monday.
        if _date_part_name(node.args.get("unit")) == "WEEK":
            updated = node.copy()
            updated.set("unit", exp.var(_monday_week_unit("WEEK")))
            return updated
        return node
    return node


def _rewrite_date_add(unit, amount, value, context, home, types):
    part = _interval_part_name(unit)
    if not part:
        return None
    family = _family_for_part(
        _bq_family(_operand_type(value, home, types)),
        part,
        "DATEADD",
        context,
        diff=False,
    )
    if family is None:
        return None
    return _ADD_CTOR[family](this=value, expression=amount, unit=exp.var(part))


def _rewrite_date_diff(unit, start, end, context, home, types):
    part = _interval_part_name(unit)
    if not part:
        return None
    return _make_diff(part, start, end, context, home, types)


def _make_diff(part, start, end, context, home, types):
    start, end = _align_date_with_datetime(start, end, home, types)
    ossie_type = _paired_operand_type(start, end, home, types, context)
    if ossie_type is False:
        return None
    family = _family_for_part(
        _bq_family(ossie_type), part, "DATEDIFF", context, diff=True
    )
    if family is None:
        return None
    return _DIFF_CTOR[family](
        this=end, expression=start, unit=exp.var(_monday_week_unit(part))
    )


def _part_token(node):
    if node is None:
        return None
    if isinstance(node, exp.Literal) and node.is_string:
        return str(node.this)
    if isinstance(node, exp.Column) and not node.table:
        return node.name
    if isinstance(node, (exp.Var, exp.Identifier)):
        return node.name
    return None


def _date_part_name(node):
    """Canonical BigQuery DATE_ADD/DATE_DIFF part when `node` is a unit."""
    token = _part_token(node)
    return _DATE_PARTS.get(token.upper()) if token else None


def _monday_week_unit(part: str) -> str:
    """BigQuery ``WEEK`` starts Sunday; Ossie ``DATE_TRUNC('week', ...)`` is Monday."""
    return "WEEK(MONDAY)" if part == "WEEK" else part


def _timestamp_part_name(node):
    """HOUR/MINUTE/SECOND interval part."""
    token = _part_token(node)
    return _TIMESTAMP_PARTS.get(token.upper()) if token else None


def _interval_part_name(node):
    return _date_part_name(node) or _timestamp_part_name(node)


def _temporal_types(plans):
    """Map (dataset, name) to Ossie Date/DateTime/DateTimeTz, for names that
    refer to fields. Like `_Dataset.resolve`, a declared field name wins over
    the source column another field selects."""
    types = {}
    for plan in plans.values():
        ds = plan.name.upper()
        declared = {field["name"].upper(): field.get("datatype") for field in plan.raw_fields}
        for name, datatype in {**plan.column_types, **declared}.items():
            if datatype in _TEMPORAL_TYPES:
                types[(ds, name)] = datatype
    return types


def _operand_type(node, home, types):
    if node is None:
        return None
    nested = _NESTED_ADD_TYPE.get(type(node))
    if nested:
        return nested
    if isinstance(node, exp.Paren):
        return _operand_type(node.this, home, types)
    if not isinstance(node, exp.Column):
        return None
    table = (node.table or home or "").upper() or None
    return types.get((table, node.name.upper()))


def _align_date_with_datetime(start, end, home, types):
    """Casts the Date operand of a Date / DateTime pair to DATETIME.

    BigQuery coerces DATE to DATETIME, but DATETIME_DIFF may reject HOUR,
    MINUTE and SECOND on a DATE operand, so the cast is explicit. The other
    mixes need a time zone and are left alone.
    """
    left = _operand_type(start, home, types)
    right = _operand_type(end, home, types)
    if (left, right) == ("Date", "DateTime"):
        return exp.cast(start, "datetime", dialect="bigquery"), end
    if (left, right) == ("DateTime", "Date"):
        return start, exp.cast(end, "datetime", dialect="bigquery")
    return start, end


def _paired_operand_type(start, end, home, types, context):
    left = _operand_type(start, home, types)
    right = _operand_type(end, home, types)
    if left and right and left != right:
        warnings.warn(
            f"{context}: DATEDIFF operands have datatypes {left} and {right}; "
            f"emitted as-is"
        )
        return False
    return left or right


def _bq_family(ossie_type):
    if ossie_type == "Date":
        return "date"
    if ossie_type == "DateTime":
        return "datetime"
    if ossie_type == "DateTimeTz":
        return "timestamp"
    return None


def _family_for_part(family, part, func, context, diff):
    """BigQuery family for *part*, or None to leave the call as-is."""
    spellings = _DIFF_SPELLING if diff else _ADD_SPELLING
    if family is None:
        if part in _HMS_PARTS:
            _warn_unmapped_interval(func, part, "DATE_ADD/DATE_DIFF", context)
            return None
        return "date"
    if family == "date" and part in _HMS_PARTS:
        _warn_unmapped_interval(func, part, spellings["date"], context)
        return None
    if family == "timestamp" and part in _TIMESTAMP_UNSUPPORTED_PARTS:
        _warn_unmapped_interval(func, part, spellings["timestamp"], context)
        return None
    return family


def _warn_unmapped_interval(func, part, spelling, context):
    warnings.warn(
        f"{context}: {func} {part} has no BigQuery {spelling} spelling; "
        f"emitted as-is"
    )


def _freeze_date_part(node):
    """Keep a date-part token from being qualified as a column."""
    token = _part_token(node)
    if token is None:
        return node
    return exp.Var(this=token)


def _anonymous_with_frozen_unit(node, args):
    frozen = _freeze_date_part(args[0])
    if frozen is args[0]:
        return node
    node.set("expressions", [frozen, *args[1:]])
    return node


def _end_from_unit(unit, original):
    """Rebuilds the DATEDIFF end date sqlglot stored as a date-part unit."""
    if isinstance(unit, (exp.Literal, exp.Column)):
        return unit
    if isinstance(unit, exp.Var):
        name = unit.name
    elif isinstance(unit, exp.Identifier):
        name = unit.name
    elif isinstance(unit, str):
        name = unit
    else:
        return unit
    if _is_date_literal(name, original):
        return exp.Literal.string(name)
    if original and re.search('"' + re.escape(name) + '"', original):
        return exp.column(name, quoted=True)
    match = re.search(r"(?i)\b" + re.escape(name) + r"\b", original or "")
    return exp.column(match.group(0) if match else name)


def _datediff_end_source(node, original: str) -> str:
    """The end-date argument of this DATEDIFF as written, or the call if unknown.

    sqlglot stores that argument as an upper-case Var, so a quote search over
    the whole expression would treat ``'SHIPPED'`` as the end date of
    ``DATEDIFF(..., shipped)``.
    """
    call = _call_source(node, original)
    end = _nth_arg_source(call, 2)
    return end if end is not None else call


def _call_source(node, original: str) -> str:
    """The original text of this call, from the function name through ``)``."""
    start = node.meta.get("start") if node.meta else None
    if isinstance(start, int) and original:
        open_paren = original.find("(", start)
        if open_paren >= 0:
            depth = 0
            for index, char in enumerate(original[open_paren:], open_paren):
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        return original[start : index + 1]
    return node.sql()


def _nth_arg_source(call: str, n: int) -> str | None:
    """The n-th top-level argument of ``NAME(...)``, 0-based."""
    open_paren = call.find("(")
    if open_paren < 0 or not call.endswith(")"):
        return None
    inner = call[open_paren + 1 : -1]
    args: list[str] = []
    start = 0
    depth = 0
    in_single = in_double = False
    for index, char in enumerate(inner):
        if in_single:
            if char == "'":
                in_single = False
            continue
        if in_double:
            if char == '"':
                in_double = False
            continue
        if char == "'":
            in_single = True
        elif char == '"':
            in_double = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            args.append(inner[start:index].strip())
            start = index + 1
    args.append(inner[start:].strip())
    if 0 <= n < len(args):
        return args[n]
    return None


def _is_date_literal(name, original):
    """True when *name* was a single-quoted string in the end-date argument.

    Double quotes delimit an identifier in ANSI_SQL and OSSIE_SQL_2026.
    """
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T].*)?", name):
        return True
    return bool(original and re.search("'" + re.escape(name) + "'", original))


def _anonymous_time_unit_call(node):
    name = str(node.this).upper()
    args = list(node.expressions)
    return (
        name in _DATE_ADD_NAMES | _DATE_DIFF_NAMES
        and len(args) == 3
        and _interval_part_name(args[0]) is not None
    )


def _warn_unknown_functions(tree, context):
    """Warns when a portable call was not given a BigQuery spelling.

    Typed nodes (SUM, DATE_TRUNC, the rewritten DATE_ADD / DATE_DIFF) already
    have a BigQuery spelling. sqlglot leaves everything else as Anonymous.
    """
    names = sorted({
        str(node.this).upper()
        for node in tree.find_all(exp.Anonymous)
        if node.this and not _anonymous_time_unit_call(node)
    })
    for name in names:
        warnings.warn(
            f"{context}: {name} was not translated to BigQuery; emitted as-is"
        )


def _qualify(expr, dialect, home, plans, context, tree=None, metric=False):
    """Rewrites column references in `expr` to LookML substitutions.

    In a field expression a bare `col` is a source column and becomes
    `${TABLE}.col`. In a metric (`metric=True`) names refer to fields (Ossie
    spec, Name Resolution), so a bare name of a computed field of the home view
    becomes `${field}`; a field that just selects the column of the same name
    stays `${TABLE}.col`. `dataset.col` becomes `${dataset.<field>}`, resolved
    through the field names the dataset's view exposes (so a time column joins
    on its `_raw` timeframe).

    Returns (sql, bare_column, tree): `bare_column` is set when the expression
    is a single bare identifier; `tree` is the rewritten sqlglot tree (None
    when the expression could not be parsed).
    """
    expr = expr.strip()
    if tree is None:
        tree = _parse(expr, dialect, context)
    if tree is None:
        return expr, None, None
    read = tree.meta.get(_READ_AS) or dialect
    types = _temporal_types(plans)
    if not metric:
        # A bare name in a field expression is a source column, even when a
        # field shares it (Ossie spec, Name Resolution), so a computed field
        # must not type the column it is computed from.
        for column, datatype in plans[home].column_types.items():
            types[(None, column)] = datatype
    tree = _rewrite_ossie_date_functions(
        tree, read, context, home if metric else None, types
    )
    if read != "BIGQUERY":
        _warn_unknown_functions(tree, context)

    # Parsing (rather than a regex) tells a column apart from a bare literal
    # or keyword such as NULL or CURRENT_DATE, and keeps identifier quoting.
    bare_column = None
    if isinstance(tree, exp.Column) and not tree.table and not tree.args.get("db"):
        bare_column = tree.name

    def rewrite(node):
        if not isinstance(node, exp.Column):
            return node
        column = node.name                           # unquoted, for lookups
        ident = node.this.sql(dialect="bigquery")    # as written, quotes kept
        table = node.table
        if node.args.get("db"):
            warnings.warn(
                f"{context}: '{node.sql(dialect='bigquery')}' is a physical "
                f"reference, not an Ossie dataset.field; emitted as-is"
            )
            return exp.Var(this=node.sql(dialect="bigquery"))
        if not table:
            field = plans[home].resolve(column) if metric else None
            if field is not None and not _selects_column(field, column):
                return exp.Var(this=f"${{{field.ref}}}")
            return exp.Var(this=f"${{TABLE}}.{ident}")
        plan = plans.get(table)
        if plan is None:
            warnings.warn(
                f"{context}: '{table}.{column}' references unknown dataset "
                f"'{table}'; emitted as-is"
            )
            return exp.Var(this=node.sql(dialect="bigquery"))
        field = plan.resolve(column)
        if field is not None:
            return exp.Var(this=f"${{{table}.{field.ref}}}")
        if table == home:
            warnings.warn(
                f"{context}: '{table}.{column}' matches no field in dataset "
                f"'{table}'; referencing the physical column"
            )
            return exp.Var(this=f"${{TABLE}}.{ident}")
        warnings.warn(
            f"{context}: '{table}.{column}' matches no field in dataset "
            f"'{table}'; Looker needs a dimension for it"
        )
        return exp.Var(this=f"${{{table}.{column}}}")

    rewritten = tree.transform(rewrite)
    return rewritten.sql(dialect="bigquery"), bare_column, rewritten


def _selects_column(field, column):
    """True when `field` is a plain pass-through of the source column `column`."""
    return field.column is not None and field.column.upper() == str(column).upper()


# ---------------------------------------------------------------------------
# Metrics -> measures
# ---------------------------------------------------------------------------

def _metric_name(metric, prefix=""):
    """The metric's name, checked to be a valid LookML name (YAML reads
    `2024` as an int and `yes` / `on` as booleans)."""
    name = metric.get("name")
    if name is None or name == "":
        raise OssieConversionError(f"{prefix}Missing required 'name' in metric")
    if not _is_lookml_name(name):
        raise OssieConversionError(f"{prefix}Metric '{name}': name is not a valid LookML name")
    return name


def _plan_metric(metric, plans, scope=None):
    """Plans a measure. `scope` is the dataset that declares a dataset-scoped
    metric; its measure goes in that view and may reference only its fields."""
    name = _metric_name(metric)
    context = f"Metric '{scope.name}.{name}'" if scope else f"Metric '{name}'"

    def has_field(column):
        candidates = [scope] if scope is not None else plans.values()
        return sum(plan.resolve(column) is not None for plan in candidates) == 1

    expression = metric.get("expression")
    expr, dialect = _check_datediff(
        _extract_expression(expression, context), expression, context, has_field
    )
    if expr is None:
        return
    if not plans:
        warnings.warn(f"{context}: model has no datasets to hold the measure; skipped")
        return

    description = _entity_description(metric, context)
    _warn_ai_context(metric, context, used=("synonyms", "instructions"))
    _warn_dropped_fields(
        metric, context, extra=["datatype"] if metric.get("datatype") else None,
    )

    tree = _parse(expr, dialect, context)
    if tree is None:
        home = scope or next(iter(plans.values()))
        home.add_measure(_Measure(_measure_name(home, name, context), "number", expr.strip(), description=description))
        return

    tree = _unwrap_filters(tree)
    if scope is not None:
        for column in tree.find_all(exp.Column):
            if column.table and column.table != scope.name:
                raise OssieConversionError(
                    f"{context}: references dataset '{column.table}'; a dataset-scoped "
                    f"metric reaches only its own dataset's fields (declare it in the "
                    f"model-root metrics instead)"
                )
            if not column.table and scope.resolve(column.name) is None:
                warnings.warn(
                    f"{context}: '{column.name}' matches no field of dataset "
                    f"'{scope.name}'; referencing the source column"
                )
        home = scope
    else:
        home = _metric_home(tree, plans, context)
    sql, _, rewritten = _qualify(expr, dialect, home.name, plans, context, tree=tree, metric=True)
    measure_name = _measure_name(home, name, context)

    if rewritten.find(exp.Filter) is not None:
        # A FILTER that _unwrap_filters could not rewrite (e.g. over a
        # multi-argument DISTINCT): hoisting the inner aggregate would drop
        # the condition, so keep the whole expression inline.
        warnings.warn(
            f"{context}: contains an aggregate FILTER LookML cannot type natively; "
            f"emitted as type: number with the aggregate inline (not protected "
            f"by symmetric aggregates)"
        )
        home.add_measure(_Measure(measure_name, "number", sql, description=description))
        return

    if rewritten.find(exp.Window) is not None:
        warnings.warn(
            f"{context}: window functions cannot be expressed as a LookML "
            f"measure; emitted as type: number with the expression verbatim"
        )
        home.add_measure(_Measure(measure_name, "number", sql, description=description))
        return

    # A single native aggregate becomes a typed measure.
    native = _native_measure(rewritten)
    if native is not None:
        lookml_type, agg_sql = native
        home.add_measure(_Measure(measure_name, lookml_type, agg_sql, description=description))
        return

    # Otherwise hoist each native aggregate into a hidden typed measure and
    # express the metric as arithmetic over them, so Looker's symmetric
    # aggregates still protect the aggregates across joins. Looker counts each
    # row of the measure's own view once, so a helper over another dataset's
    # field goes in that dataset's view (SUM(store.employees) per store, not
    # per sales row).
    helpers = []
    taken = {measure_name}

    def hoist(node):
        native = _native_measure(node)
        if native is None:
            return node
        lookml_type, agg_sql = native
        view = _aggregated_view(node, home, plans)
        used = taken | view.used_names | view.reserved_names
        n = len(helpers) + 1
        while f"{name}_{lookml_type}_{n}" in used:
            n += 1
        helper_name = f"{name}_{lookml_type}_{n}"
        taken.add(helper_name)
        helpers.append((view, _Measure(helper_name, lookml_type, agg_sql, hidden=True)))
        ref = helper_name if view is home else f"{view.name}.{helper_name}"
        return exp.Var(this=f"${{{ref}}}")

    composite = rewritten.transform(hoist)
    if composite.find(exp.AggFunc) is not None:
        warnings.warn(
            f"{context}: contains an aggregate LookML cannot type natively; "
            f"emitted as type: number with the aggregate inline (not protected "
            f"by symmetric aggregates)"
        )
        home.add_measure(_Measure(measure_name, "number", sql, description=description))
        return

    for view, helper in helpers:
        view.add_measure(helper)
    home.add_measure(
        _Measure(measure_name, "number", composite.sql(dialect="bigquery"), description=description)
    )


def _aggregated_view(node, home, plans):
    """The view an aggregate rewritten by _qualify reads from: the dataset
    its `${view.field}` references name when they all name one, else `home`
    (which `${TABLE}.col` and bare `${field}` references point at). A filtered
    aggregate whose value reads no field stays in `home`, like a plain
    COUNT(*): `COUNT(*) FILTER (WHERE customers.region = 'EU')` counts the
    metric's rows, not EU customers."""
    if node.meta.get(_READS_NO_FIELD):
        return home
    views = set()
    for var in node.find_all(exp.Var):
        if var.name.startswith("${"):
            match = _VIEW_REF.match(var.name)
            views.add(match.group(1) if match else home.name)
    if len(views) == 1:
        return plans.get(views.pop(), home)
    return home


def _measure_name(home, name, context):
    """LookML field names are unique per view across dimensions and
    measures, so a metric named like a field of its home dataset is renamed."""
    if name not in home.used_names:
        return name
    renamed = home.free_name(f"{name}_measure")
    warnings.warn(
        f"{context}: name clashes with a field of view '{home.name}'; "
        f"emitted as measure '{renamed}'"
    )
    return renamed


def _unwrap_filters(tree):
    """Rewrites `AGG(x) FILTER (WHERE c)` as `AGG(IF(c, x, NULL))`, the same
    aggregate as a plain one Looker can type and hoist. `COUNT(*) FILTER
    (WHERE c)` (or `COUNT(1)`) becomes `SUM(IF(c, 1, 0))`, a native sum that
    symmetric aggregates keep correct across fanning joins (it is NULL rather
    than 0 over no rows at all).

    An aggregate whose value reads no field (`COUNT(*)`, `COUNT(1)`, `SUM(1)`)
    is marked _READS_NO_FIELD: it aggregates rows of the metric's view, and
    the condition only filters them, so _aggregated_view keeps it there."""
    def unwrap(node):
        if not (
            isinstance(node, exp.Filter)
            and isinstance(node.this, exp.AggFunc)
            and isinstance(node.expression, exp.Where)
        ):
            return node
        agg = node.this.copy()
        condition = node.expression.this

        def guarded(value):
            return exp.If(this=condition.copy(), true=value, false=exp.Null())

        arg = agg.this
        reads_field = isinstance(arg, exp.Expression) and arg.find(exp.Column) is not None
        if isinstance(agg, exp.Count) and isinstance(arg, (exp.Star, exp.Literal)):
            agg = exp.Sum(this=exp.If(
                this=condition.copy(), true=exp.Literal.number(1), false=exp.Literal.number(0),
            ))
        elif isinstance(arg, exp.Distinct):
            if len(arg.expressions) != 1:
                return node
            arg.set("expressions", [guarded(arg.expressions[0])])
        elif isinstance(arg, exp.Expression):
            agg.set("this", guarded(arg))
        else:
            return node
        if not reads_field:
            agg.meta[_READS_NO_FIELD] = True
        return agg

    unwrapped = tree.transform(unwrap)
    # A FILTER at the root is replaced by its aggregate, which has no marker.
    if _READ_AS in tree.meta:
        unwrapped.meta[_READ_AS] = tree.meta[_READ_AS]
    return unwrapped


def _native_measure(node):
    """Returns (lookml_type, sql) when `node` is an aggregate Looker can type
    natively: SUM/AVG/MIN/MAX over a row-level expression, COUNT(DISTINCT x),
    COUNT(*), COUNT(<literal>) or COUNT(x). Returns None otherwise."""
    if isinstance(node, exp.Count):
        arg = node.this
        if isinstance(arg, (exp.Star, exp.Literal)):
            return "count", None
        if isinstance(arg, exp.Distinct):
            if len(arg.expressions) == 1 and arg.expressions[0].find(exp.AggFunc) is None:
                return "count_distinct", arg.expressions[0].sql(dialect="bigquery")
            return None
        if isinstance(arg, exp.Expression) and arg.find(exp.AggFunc) is None:
            # COUNT(x) counts non-null values. An inline COUNT would count
            # fanned-out rows; a native sum of 0/1 flags keeps symmetric
            # aggregates, like COUNT(*) FILTER (NULL rather than 0 over no rows).
            # IS binds tighter than NOT, AND and OR, so an operator expression
            # is parenthesized: `NOT x IS NOT NULL` would test x, not NOT x.
            if not isinstance(arg, _SELF_DELIMITED):
                arg = exp.paren(arg, copy=False)
            return "sum", f"IF({arg.sql(dialect='bigquery')} IS NOT NULL, 1, 0)"
        return None
    lookml_type = _NATIVE_MEASURES.get(type(node))
    if lookml_type is None or node.args.get("distinct"):
        return None
    arg = node.this
    if isinstance(arg, exp.Distinct) or arg.find(exp.AggFunc) is not None:
        return None
    return lookml_type, arg.sql(dialect="bigquery")


def _metric_home(tree, plans, context):
    """Picks the view that holds a metric's measure: the first dataset it
    qualifies a column with, else the first dataset exposing its bare columns,
    else the first dataset in the model."""
    order = list(plans)
    qualified = []
    bare = []
    for column in tree.find_all(exp.Column):
        if column.table and column.table in plans:
            if column.table not in qualified:
                qualified.append(column.table)
        elif not column.table:
            bare.append(column.name)

    if qualified:
        if len(qualified) > 1:
            warnings.warn(
                f"{context}: references datasets {', '.join(repr(q) for q in qualified)}; "
                f"emitted in view '{qualified[0]}' and only valid in explores "
                f"that join the others"
            )
        return plans[qualified[0]]

    if bare:
        owners = [
            ds for ds in order
            if all(plans[ds].resolve(col) is not None for col in bare)
        ]
        if len(owners) == 1:
            return plans[owners[0]]
        reason = "no dataset exposes" if not owners else "several datasets expose"
        fallback = owners[0] if owners else order[0]
        warnings.warn(
            f"{context}: {reason} column(s) {', '.join(repr(b) for b in bare)}; "
            f"emitted in view '{fallback}'. Qualify columns as dataset.field to "
            f"place the measure"
        )
        return plans[fallback]

    warnings.warn(
        f"{context}: references no dataset columns; emitted in view '{order[0]}'"
    )
    return plans[order[0]]


# ---------------------------------------------------------------------------
# Relationships -> explores
# ---------------------------------------------------------------------------

class _Relationship:
    def __init__(self, name, from_ds, to_ds, columns, cardinality):
        self.name = name
        self.from_ds = from_ds
        self.to_ds = to_ds
        self.columns = columns  # list of (from_column, to_column)
        self.cardinality = cardinality


def _plan_relationships(relationships, plans):
    planned = []
    seen = set()
    for rel in relationships:
        rel_name = rel.get("name")
        if rel_name is None or rel_name == "":
            raise OssieConversionError("Missing required 'name' field in relationship")
        if not isinstance(rel_name, str):
            raise OssieConversionError(f"Relationship '{rel_name}': name must be a string")
        if rel_name in seen:
            raise OssieConversionError(f"Duplicate relationship name '{rel_name}'")
        seen.add(rel_name)
        context = f"Relationship '{rel_name}'"

        from_ds = rel.get("from")
        to_ds = rel.get("to")
        if not from_ds or not to_ds:
            raise OssieConversionError(f"{context}: both 'from' and 'to' are required")
        if not isinstance(from_ds, str) or not isinstance(to_ds, str):
            raise OssieConversionError(f"{context}: 'from' and 'to' must be dataset names")

        from_cols = _require_name_list(rel, "from_columns", context)
        to_cols = _require_name_list(rel, "to_columns", context)
        if not from_cols or not to_cols:
            raise OssieConversionError(
                f"{context}: from_columns and to_columns must each list at least one column"
            )
        if len(from_cols) != len(to_cols):
            raise OssieConversionError(
                f"{context}: from_columns and to_columns must have the same length "
                f"(got {len(from_cols)} and {len(to_cols)})"
            )

        cardinality = rel.get("cardinality", "ManyToOne")
        cardinalities = {
            "ManyToOne": "many_to_one",
            "OneToMany": "one_to_many",
            "OneToOne": "one_to_one",
        }
        if not isinstance(cardinality, str) or cardinality not in cardinalities:
            raise OssieConversionError(
                f"{context}: cardinality must be ManyToOne, OneToMany, or OneToOne"
            )

        _warn_dropped_fields(
            rel, f"relationship '{rel_name}'",
            extra=["ai_context"] if rel.get("ai_context") else None,
        )

        missing = [ds for ds in (from_ds, to_ds) if ds not in plans]
        if missing:
            for ds in missing:
                warnings.warn(f"{context}: dataset '{ds}' is not defined in the model; join skipped")
            continue

        if not plans[to_ds].primary_key:
            warnings.warn(
                f"{context}: dataset '{to_ds}' is a join target but declares no "
                f"primary_key; Looker needs one for symmetric aggregates"
            )

        planned.append(_Relationship(
            rel_name, from_ds, to_ds, list(zip(from_cols, to_cols)), cardinalities[cardinality]
        ))
    return planned


def _join_ref(plan, alias, column, context):
    field = plan.resolve(column)
    if field is None:
        warnings.warn(
            f"{context}: column '{column}' matches no field in dataset "
            f"'{plan.name}'; Looker needs a dimension for it"
        )
        return f"${{{alias}.{column}}}"
    return f"${{{alias}.{field.ref}}}"


def _render_explores(relationships, plans):
    out_edges = {}
    targets = set()
    for rel in relationships:
        out_edges.setdefault(rel.from_ds, []).append(rel)
        targets.add(rel.to_ds)

    blocks = []
    for name, plan in plans.items():
        if name in out_edges:
            blocks.append(_render_explore(plan, out_edges, plans))
        elif name not in targets:
            # A view is only queryable through an explore.
            blocks.append(_render_explore(plan, {}, plans))
    return blocks


def _render_explore(base, out_edges, plans):
    """Renders one explore rooted at `base`, following many-to-one
    relationships transitively (breadth first)."""
    joins = []
    used_names = {base.name}
    # Queue entries: (dataset name, join name it was joined under, datasets on
    # the path from the base, so cycles stop).
    queue = [(base.name, base.name, (base.name,))]
    while queue:
        current, current_alias, path = queue.pop(0)
        edges = out_edges.get(current, [])
        target_counts = Counter(e.to_ds for e in edges)
        for rel in edges:
            context = f"Relationship '{rel.name}'"
            if rel.to_ds in path:
                warnings.warn(
                    f"{context}: '{rel.to_ds}' is already on the join path "
                    f"{' -> '.join(path)} in explore '{base.name}'; skipped to avoid a cycle"
                )
                continue

            if current_alias != current:
                # Under an aliased parent, children are aliased too so the two
                # paths (e.g. billing vs shipping address) stay distinct.
                join_name, aliased = f"{current_alias}_{rel.to_ds}", True
            elif target_counts[rel.to_ds] > 1:
                if not _is_lookml_name(rel.name):
                    raise OssieConversionError(
                        f"{context}: '{rel.name}' is needed as a LookML join alias "
                        f"(dataset '{rel.to_ds}' is joined more than once from "
                        f"'{current}') but is not a valid LookML name"
                    )
                join_name, aliased = rel.name, True
            else:
                join_name, aliased = rel.to_ds, False

            if join_name in used_names:
                warnings.warn(
                    f"{context}: dataset '{rel.to_ds}' is already joined as "
                    f"'{join_name}' in explore '{base.name}'; skipped"
                )
                continue
            used_names.add(join_name)

            predicates = [
                f"{_join_ref(plans[current], current_alias, fc, context)} = "
                f"{_join_ref(plans[rel.to_ds], join_name, tc, context)}"
                for fc, tc in rel.columns
            ]
            lines = [f"join: {join_name} {{"]
            if aliased:
                lines.append(f"  from: {rel.to_ds}")
            lines.append("  type: left_outer")
            lines.append(f"  relationship: {rel.cardinality}")
            lines.append(f"  sql_on: {' AND '.join(predicates)} ;;")
            lines.append("}")
            joins.append("\n".join(lines))
            queue.append((rel.to_ds, join_name, path + (rel.to_ds,)))

    if not joins and not base.description:
        return f"explore: {base.name} {{}}"

    lines = [f"explore: {base.name} {{"]
    if base.description:
        lines.append(_indent(f'description: "{_escape(base.description)}"', 1))
        lines.append("")
    for join in joins:
        lines.append(_indent(join, 1))
        lines.append("")
    while len(lines) > 1 and lines[-1] == "":
        lines.pop()
    lines.append("}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _strip_time_suffix(name):
    """LookML convention: a dimension_group named `created` exposes
    `created_date`, `created_month`, etc. Strip a trailing `_date`/`_time` so
    the generated timeframes don't read as `created_date_date`."""
    for suffix in ("_date", "_time", "_datetime", "_timestamp"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def _description(entity, context):
    """The entity's `description`, checked to be a string (YAML reads `2024`
    as an int and `yes` / `on` as booleans)."""
    description = entity.get("description")
    if description is None:
        return ""
    if not isinstance(description, str):
        raise OssieConversionError(f"{context}: 'description' must be a string")
    return description


def _entity_description(entity, context):
    """Builds a description string from `description` plus any `ai_context`
    synonyms, mirroring the Snowflake converter's behavior."""
    description = _description(entity, context)
    ai_context = entity.get("ai_context")
    if isinstance(ai_context, str) and ai_context:
        description = f"{description} {ai_context}".strip()
    elif isinstance(ai_context, dict):
        instructions = ai_context.get("instructions")
        if isinstance(instructions, str) and instructions:
            description = f"{description} {instructions}".strip()
        synonyms = ai_context.get("synonyms")
        if isinstance(synonyms, list) and synonyms:
            joined = ", ".join(str(s) for s in synonyms)
            description = (
                f"{description} (synonyms: {joined})".strip()
                if description
                else f"synonyms: {joined}"
            )
    return description


def _warn_ai_context(entity, context, used):
    """Reports ai_context keys the LookML carries nowhere (e.g. `examples`)."""
    ai_context = entity.get("ai_context")
    if not isinstance(ai_context, dict):
        return
    dropped = [key for key, value in ai_context.items() if key not in used and value]
    if dropped:
        warnings.warn(
            f"{context}: dropped ai_context key(s) with no LookML counterpart: "
            + ", ".join(f"ai_context.{key}" for key in dropped)
        )


def _is_lookml_name(value):
    return isinstance(value, str) and bool(_LOOKML_NAME.match(value))


def _require_mapping(value, context):
    if not isinstance(value, dict):
        raise OssieConversionError(f"{context}: expected a mapping, got {type(value).__name__}")
    return value


def _require_list(container, key, context):
    """Returns `container[key]` as a list (missing or null means empty)."""
    value = container.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise OssieConversionError(
            f"{context}: '{key}' must be a list, got {type(value).__name__}"
        )
    return value


def _require_name_list(container, key, context):
    """Returns `container[key]` as a list of non-empty strings."""
    value = _require_list(container, key, context)
    if not all(isinstance(item, str) and item for item in value):
        raise OssieConversionError(
            f"{context}: '{key}' must contain only non-empty strings"
        )
    return value


def _escape(text):
    """Escapes a string for a double-quoted LookML value."""
    return str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _indent(text, levels):
    """Indents every line of `text` by `levels` * 2 spaces."""
    pad = "  " * levels
    return "\n".join(pad + line if line else line for line in text.splitlines())


def _warn_dropped_fields(source, context, extra=None, skip=()):
    """Warns about Ossie properties that have no LookML counterpart."""
    dropped = list(extra or [])
    for key in ("nonportable_extensions", "version", "label"):
        if key not in skip and source.get(key):
            dropped.append(key)
    if dropped:
        warnings.warn(
            f"Dropped from {context} (no LookML counterpart): " + ", ".join(dropped)
        )
