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

"""Convert a Power BI semantic model (``model.bim`` / TMSL) to Apache Ossie (OSI).

Concepts that exist in both formats are mapped to the Apache Ossie core: model name and
description, tables -> datasets, columns -> fields, measures -> metrics, relationships ->
relationships, and ``OssieAIContext`` annotations -> AI context.

``isHidden`` and ``displayFolder`` on columns and measures, a
``summarizeBy`` value Ossie can represent, and the ``default_time_granularity``
and ``desired_direction`` annotations are written to ``extended_metadata``.
Other Power BI
constructs with no Apache Ossie counterpart -- format strings, perspectives,
row-level security, KPIs, hierarchies, partitions, calculation groups, cross-filter
direction and so on -- are not discarded. They are preserved verbatim in a
``POWER_BI`` ``nonportable_extensions`` entry so that
:mod:`ossie_microsoft.ossie_to_semantic_model` can rebuild them, per the round-trip
guidance in the repository ``README.md``. Anything that genuinely cannot be represented is
reported through :func:`ossie_microsoft._common.warn`.
"""

import copy
import json
import re

import yaml

from ._common import (
    AUTO_DATE_TABLE_RE,
    DIALECT_DAX,
    DIALECT_OSSIE_SQL,
    OSSIE_TO_TMSL_DATATYPE,
    OSSIE_VERSION,
    RELATIONSHIP_ENDPOINT_METADATA,
    TEMPORAL_DATATYPES,
    TMSL_TO_OSSIE_DATATYPE,
    TMSL_UNSUPPORTED_COLUMN,
    TMSL_UNSUPPORTED_MEASURE,
    TMSL_UNSUPPORTED_MODEL,
    TMSL_UNSUPPORTED_TABLE,
    TMSL_UNTYPED,
    is_date_only_format,
    lift_extended_metadata,
    make_expression,
    make_translated_expression,
    read_stash,
    sql_identifier,
    text,
    underlying_datetime_type,
    warn,
    warn_unsupported,
    write_stash,
)
from ._dax_to_sql import RowColumn, counts_rows, translate_column, translate_measure
from ._report import record, record_items

# What happens to a TMSL construct Apache Ossie cannot express: it survives a round trip
# back to Power BI, but it is invisible to any other consumer of the document.
_PRESERVED = (
    "preserved in the Power BI stash for round trip, but not represented in the "
    "Apache Ossie document"
)

_AI_CONTEXT_ANNOTATION = "OssieAIContext"

# `Schema="dbo", Item="Sales"` navigation in a SQL Server Power Query (M) partition.
_M_ITEM_RE = re.compile(r'Item\s*=\s*"([^"]+)"')
_M_SCHEMA_RE = re.compile(r'Schema\s*=\s*"([^"]+)"')
_M_DATABASE_RE = re.compile(r'Sql\.Databases?\s*\(\s*"[^"]*"\s*,\s*"([^"]+)"')
# `{[Name="base",Kind="View"]}` steps in a Google BigQuery navigator. `Kind` may
# precede `Name`. A step with no Kind is the project.
_M_BQ_STEP_RE = re.compile(r"\{\[([^\]]*)\]\}")
_M_BQ_NAME_RE = re.compile(r'Name\s*=\s*"([^"]+)"')
_M_BQ_KIND_RE = re.compile(r'Kind\s*=\s*"([^"]+)"')
_BQ_TABLE_KINDS = frozenset({"View", "Table"})

# TMSL properties consumed by the Apache Ossie mapping at each level. Everything else is
# preserved verbatim in the stash. This is deliberately a deny-list rather than an
# allow-list: TMSL grows new properties over time, and an allow-list would silently drop
# any it had not been taught about, which is exactly what the losslessness rule forbids.
_MODEL_CONSUMED = frozenset({"description", "tables", "relationships"})
_DOCUMENT_CONSUMED = frozenset({"name", "description", "model"})
_TABLE_CONSUMED = frozenset({"name", "description", "columns", "measures"})
_COLUMN_CONSUMED = frozenset(
    {"name", "description", "dataType", "sourceColumn", "expression", "isKey", "isUnique"}
)
_MEASURE_CONSUMED = frozenset({"name", "description", "expression"})
_RELATIONSHIP_CONSUMED = frozenset(
    {
        "name",
        "fromTable",
        "fromColumn",
        "toTable",
        "toColumn",
        "fromCardinality",
        "toCardinality",
        "isActive",
    }
)
def convert_semantic_model_to_ossie(semantic_model: dict | str, translate_dax: bool = False) -> str:
    """Convert a Power BI semantic model into an Apache Ossie semantic model.

    Args:
        semantic_model: A ``model.bim`` document, either parsed (a TMSL mapping) or as
            JSON text, or a single TMDL document as text. TMDL input requires the
            optional ``tom`` extra.
        translate_dax: When true, DAX measures and calculated columns with an exact
            ``OSSIE_SQL_2026`` form (see ``_dax_to_sql``) are translated, with the
            original DAX kept as a fallback dialect; those that cannot be translated
            safely are kept as DAX with a diagnostic. Off by default, so the default output is
            unchanged.

    Returns:
        The Apache Ossie document serialized as YAML.

    Raises:
        TypeError: if `semantic_model` is neither a parsed TMSL document nor text.
        ValueError: if the document has no ``model`` object.
    """
    return dump_yaml(build_ossie_document(_as_tmsl(semantic_model), translate_dax=translate_dax))


def _as_tmsl(semantic_model):
    """Normalize a model.bim mapping, model.bim JSON text or TMDL text into TMSL."""
    if isinstance(semantic_model, dict):
        return semantic_model
    if not isinstance(semantic_model, str):
        raise TypeError(
            "semantic_model must be a parsed model.bim document, model.bim JSON text, "
            "or TMDL text"
        )

    stripped = semantic_model.lstrip("\ufeff").lstrip()
    if stripped.startswith("{"):
        return json.loads(stripped)

    from .tom import deserialize_tmdl

    return deserialize_tmdl(semantic_model)


def build_ossie_document(bim_file, translate_dax=False):
    """Convert a parsed ``model.bim`` document into an Apache Ossie document (dict).

    When ``translate_dax`` is true, measures and calculated columns are translated to
    ``OSSIE_SQL_2026`` where the translation is exact (see ``_dax_to_sql``); otherwise
    they are kept as DAX, which is the default.
    """
    if not isinstance(bim_file, dict):
        raise TypeError("bim_file must be a parsed model.bim document (dict)")

    model = bim_file.get("model")
    if not isinstance(model, dict):
        raise ValueError("model.bim is missing the required 'model' object")

    all_tables = [
        (index, table) for index, table in enumerate(model.get("tables") or [])
        if isinstance(table, dict) and table.get("name")
    ]
    tables = [(index, table) for index, table in all_tables if _is_exported_table(table)]
    if not tables:
        raise ValueError(
            "model.bim has no tables that can be exported as Apache Ossie datasets"
        )
    excluded_tables = []
    metric_tables = []
    for index, table in all_tables:
        if not _is_exported_table(table):
            excluded_tables.append(table)
            record(
                "dataset", f"/model/tables/{index}", table, "vendor_metadata",
                vendor="POWER_BI", reason="excluded_table", detail=_exclusion_reason(table),
                table=table["name"],
            )
            record_items(
                "field", f"/model/tables/{index}/columns", table.get("columns"),
                "vendor_metadata", vendor="POWER_BI", reason="excluded_table", table=table["name"],
            )
        if _is_measure_table(table):
            metric_tables.append((index, table))
        else:
            record_items(
                "metric", f"/model/tables/{index}/measures", table.get("measures"),
                "vendor_metadata", vendor="POWER_BI", reason="excluded_table", table=table["name"],
            )
    exported_names = {table["name"] for _, table in tables}

    semantic_model = {"name": bim_file.get("name") or "semantic_model"}
    metadata_properties = warn_unsupported(
        "model", model, TMSL_UNSUPPORTED_MODEL, "Apache Ossie", _PRESERVED
    )
    record("model", "/model", bim_file, "translated", vendor="POWER_BI",
           metadata_properties=metadata_properties or None)
    description = model.get("description") or bim_file.get("description")
    if description:
        semantic_model["description"] = text(description)
    model_ai_context, model_stash = _split_ai_context(model, _MODEL_CONSUMED)
    if model_ai_context is not None:
        semantic_model["ai_context"] = model_ai_context
    semantic_model["datasets"] = [
        _convert_table(table, f"/model/tables/{index}", translate_dax=translate_dax)
        for index, table in tables
    ]

    relationships, excluded_relationships = _convert_relationships(
        model.get("relationships") or [], exported_names
    )
    if relationships:
        semantic_model["relationships"] = relationships

    resolve_field = _build_field_resolver(semantic_model["datasets"]) if translate_dax else None
    metrics, excluded_measures = _convert_metrics(
        metric_tables, translate_dax=translate_dax, resolve_field=resolve_field,
        datasets=semantic_model["datasets"],
    )
    excluded_tables = _strip_converted_measures(excluded_tables, metrics)
    if translate_dax:
        metrics = _scope_metrics_to_their_table(
            metrics, semantic_model["datasets"], resolve_field,
            _measure_bodies(table for _, table in metric_tables),
        )
    if metrics:
        semantic_model["metrics"] = metrics

    # An excluded table whose measures became model-level metrics is reported differently:
    # its measures are not lost to the stash, so the warning must not imply they are.
    metric_home_tables = frozenset(
        table_name
        for metric in metrics
        if (table_name := read_stash(metric).get("table"))
    )

    _stash_model(
        semantic_model,
        bim_file,
        model,
        model_stash,
        excluded_tables,
        excluded_relationships,
        excluded_measures,
        metric_home_tables,
    )

    return {"version": OSSIE_VERSION, **semantic_model}


# ---------------------------------------------------------------------------
# Tables -> datasets
# ---------------------------------------------------------------------------


def _is_exported_table(table):
    """Whether a TMSL table becomes an Apache Ossie dataset.

    Excluded tables are still preserved verbatim in the model stash; they are simply not
    part of the vendor-neutral model.
    """
    return _exclusion_reason(table) is None


def _exclusion_reason(table):
    """Why a TMSL table is not an Apache Ossie dataset, or None if it is one.

    The reason is reported to the caller, so it names the specific construct rather
    than listing every rule that could have applied.
    """
    if table.get("isPrivate"):
        return "table is private"
    if table.get("calculationGroup"):
        # A calculation group is a DAX calculation modifier, not a logical dataset.
        return "calculation groups are not converted to Apache Ossie"
    if _is_calculated_table(table):
        # A calculated table is materialized by a DAX expression rather than read from
        # a source. Exporting it as a dataset would state a physical source that does
        # not exist.
        return "calculated tables are not converted to Apache Ossie"
    if AUTO_DATE_TABLE_RE.match(table["name"]):
        return "table is an auto-generated date table"
    return None


def _is_calculated_table(table):
    return any(
        isinstance(partition, dict)
        and isinstance(partition.get("source"), dict)
        and partition["source"].get("type") == "calculated"
        for partition in table.get("partitions") or []
    )


def _is_measure_table(table):
    """Whether measures on a table can become model-level Apache Ossie metrics."""
    if _is_exported_table(table):
        return True
    # Calculated tables have no portable dataset source, but their measures are still
    # model-level metrics and can be restored to the original table from the stash.
    return (
        _is_calculated_table(table)
        and not table.get("isPrivate")
        and not table.get("calculationGroup")
        and not AUTO_DATE_TABLE_RE.match(table["name"])
    )


def _convert_table(table, source_path, translate_dax=False):
    dataset = {"name": table["name"], "source": _table_source(table)}
    scope = f"table '{table['name']}'"
    row_columns = _row_columns(table) if translate_dax else None

    metadata_properties = warn_unsupported(
        scope, table, TMSL_UNSUPPORTED_TABLE, "Apache Ossie", _PRESERVED
    )
    record("dataset", source_path, table, "translated", table=table["name"],
           target_name=dataset["name"], vendor="POWER_BI",
           metadata_properties=metadata_properties or None)
    primary_key = []
    unique_keys = []
    fields = []
    field_stashes = []
    excluded_columns = []
    for index, column in enumerate(table.get("columns") or []):
        column_path = f"{source_path}/columns/{index}"
        if not isinstance(column, dict) or not column.get("name"):
            record("field", column_path, column, "dropped", reason="invalid_column",
                   table=table["name"])
            continue
        # A rowNumber column is a storage-engine artifact with no user-visible data. It
        # is kept in the stash so an export can put it back.
        if column.get("type") == "rowNumber":
            excluded_columns.append(column)
            record(
                "field", column_path, column, "vendor_metadata",
                vendor="POWER_BI", reason="row_number_column", table=table["name"],
            )
            continue
        field, column_stash, reason, detail = _convert_column(
            column, scope, table["name"], row_columns
        )
        calculated = column.get("type") == "calculated"
        record(
            "field", column_path, column, "source_dialect" if reason else "translated",
            target_name=field["name"], target_dataset=dataset["name"], table=table["name"],
            source_dialect=DIALECT_DAX if calculated else None,
            target_dialect=(DIALECT_DAX if reason else DIALECT_OSSIE_SQL) if calculated else None,
            reason=reason, detail=detail,
            vendor="POWER_BI" if column_stash else None,
            metadata_properties=sorted(column_stash) or None,
        )
        fields.append(field)
        field_stashes.append((field, column_stash))
        if column.get("isKey"):
            primary_key.append(column["name"])
        elif column.get("isUnique"):
            unique_keys.append([column["name"]])

    if primary_key:
        dataset["primary_key"] = primary_key
    if unique_keys:
        dataset["unique_keys"] = unique_keys
    if table.get("description"):
        dataset["description"] = text(table["description"])
    ai_context, table_stash = _split_ai_context(table, _TABLE_CONSUMED)
    if ai_context is not None:
        dataset["ai_context"] = ai_context
    if fields:
        dataset["fields"] = fields

    # Stashes are written last so `nonportable_extensions` sorts after the core properties.
    for field, column_stash in field_stashes:
        write_stash(field, column_stash)

    if excluded_columns:
        table_stash["excludedColumns"] = excluded_columns
    write_stash(dataset, table_stash)
    return dataset


def _table_source(table):
    """Best-effort physical source for a table, falling back to its name.

    The exact partition definition is preserved in the dataset stash, so this only has
    to be a human-meaningful identifier rather than a lossless one.
    """
    for partition in table.get("partitions") or []:
        source = partition.get("source") if isinstance(partition, dict) else None
        if not isinstance(source, dict):
            continue
        source_type = source.get("type")
        if source_type == "query" and source.get("query"):
            return text(source["query"]).strip()
        if source_type == "entity" and source.get("entityName"):
            schema = source.get("schemaName")
            return f"{schema}.{source['entityName']}" if schema else source["entityName"]
        if source_type in ("m", "calculated") and source.get("expression"):
            expression = text(source["expression"]).strip()
            if source_type == "calculated":
                return expression
            qualified = _qualified_name_from_m(expression)
            if qualified:
                return qualified
    return table["name"]


def _qualified_name_from_sql_server_m(expression):
    item = _M_ITEM_RE.search(expression)
    if not item:
        return None
    parts = [item.group(1)]
    schema = _M_SCHEMA_RE.search(expression)
    if schema:
        parts.insert(0, schema.group(1))
        database = _M_DATABASE_RE.search(expression)
        if database:
            parts.insert(0, database.group(1))
    return ".".join(parts)


def _qualified_name_from_bigquery_m(expression):
    """Read project.dataset.table from a Google BigQuery navigator.

    A missing outer part is left off, matching the SQL Server path: dataset and
    view become ``dataset.view``, and a project is included only when both of
    those are present. Without a view or table there is no physical relation.
    """
    if "GoogleBigQuery.Database" not in expression:
        return None
    project = dataset = table = None
    for step in _M_BQ_STEP_RE.finditer(expression):
        name_match = _M_BQ_NAME_RE.search(step.group(1))
        if name_match is None:
            continue
        name = name_match.group(1)
        kind_match = _M_BQ_KIND_RE.search(step.group(1))
        kind = kind_match.group(1) if kind_match else None
        if kind == "Schema":
            dataset = name
        elif kind in _BQ_TABLE_KINDS:
            table = name
        elif kind is None and project is None:
            project = name
    if table is None:
        return None
    parts = [table]
    if dataset:
        parts.insert(0, dataset)
        if project:
            parts.insert(0, project)
    return ".".join(parts)


def _qualified_name_from_snowflake_m(expression):
    """Read the selected static Database/Schema/Table-or-View navigation chain."""
    identifier = r'(?:[A-Za-z_]\w*|#"(?:[^\"]|\"\")*")'
    connection = re.search(
        rf'({identifier})\s*=\s*Snowflake\.Databases\s*\(', expression
    )
    selected = re.search(rf'\bin\s+({identifier})\s*$', expression)
    if connection is None or selected is None:
        return None

    def unquote(value):
        if value.startswith('#"'):
            value = value[2:-1]
        return value.replace('""', '"').replace('#(#)(', '#(')

    paths = {unquote(connection.group(1)): ()}
    steps = re.finditer(
        rf'({identifier})\s*=\s*({identifier})\s*\{{\s*\['
        r'((?:[^\]"\[]|"(?:[^\"]|\"\")*")*)\]\s*\}\s*\[Data\]',
        expression,
    )
    for step in steps:
        parent = paths.get(unquote(step.group(2)))
        properties = dict(re.findall(r'(Name|Kind)\s*=\s*"((?:[^\"]|\"\")*)"', step.group(3)))
        kind, name = properties.get("Kind"), properties.get("Name")
        if parent is None or name is None:
            continue
        expected = ({"Database"}, {"Schema"}, {"Table", "View"})
        if len(parent) < 3 and kind in expected[len(parent)]:
            paths[unquote(step.group(1))] = (*parent, unquote(name))
    parts = paths.get(unquote(selected.group(1)), ())
    if len(parts) != 3:
        return None
    # Preserve case and special characters of quoted Snowflake object names.
    return ".".join(part if re.fullmatch(r"[A-Z_][A-Z0-9_$]*", part)
                    else '"' + part.replace('"', '""') + '"' for part in parts)


# Each parser returns a qualified name, or None when the M expression is not
# that warehouse. Another warehouse is another function in this tuple.
_M_SOURCE_PARSERS = (
    _qualified_name_from_sql_server_m,
    _qualified_name_from_bigquery_m,
    _qualified_name_from_snowflake_m,
)


def _qualified_name_from_m(expression):
    for parser in _M_SOURCE_PARSERS:
        qualified = parser(expression)
        if qualified:
            return qualified
    return None


# ---------------------------------------------------------------------------
# Columns -> fields
# ---------------------------------------------------------------------------


def _convert_column(column, table_scope, table_name=None, row_columns=None):
    name = column["name"]
    scope = f"{table_scope} column '{name}'"

    warn_unsupported(scope, column, TMSL_UNSUPPORTED_COLUMN, "Apache Ossie", _PRESERVED)

    reason = detail = None
    if column.get("type") == "calculated":
        # A calculated column is DAX. It is carried across as DAX rather than rewritten
        # into SQL, so no expression semantics are invented, unless translation is on
        # and the translation is exact.
        expression, reason, detail = _calculated_column_expression(
            text(column.get("expression", "")), scope, table_name, row_columns, name
        )
    else:
        source_column = column.get("sourceColumn") or name
        expression = {"sql": sql_identifier(source_column)}

    field = {"name": name, "expression": expression}

    tmsl_type = column.get("dataType")
    datatype = underlying_datetime_type(column) if tmsl_type == "dateTime" else None
    datatype = datatype or _map_datatype(tmsl_type, column.get("formatString"), scope)
    if datatype:
        field["datatype"] = datatype
    if column.get("description"):
        field["description"] = text(column["description"])
    ai_context, stash = _split_ai_context(column, _COLUMN_CONSUMED)
    if ai_context is not None:
        field["ai_context"] = ai_context
    for key in ("isKey", "isUnique"):
        if column.get(key) is False:
            stash[key] = False
    if datatype in TEMPORAL_DATATYPES or column.get("dataCategory") == "Time":
        field["dimension"] = {"is_time": True}

    if column.get("type") == "calculated":
        # `type` is implied by the DAX expression on the way back out.
        stash.pop("type", None)
    if not _is_reversible_datatype(column.get("dataType"), datatype):
        # The portable type does not map back to this exact TMSL type, so keep the
        # original rather than let the export guess.
        stash["dataType"] = column.get("dataType")
    extended = lift_extended_metadata(stash, include_aggregation=True, scope=scope)
    if extended:
        field["extended_metadata"] = extended
    return field, stash, reason, detail


def _is_reversible_datatype(tmsl_type, datatype):
    if not tmsl_type:
        return True
    if datatype in ("Date", "Time") and tmsl_type == "dateTime":
        # The Power BI metadata carries the logical type even though both use dateTime.
        return True
    if tmsl_type == "decimal":
        # The type survives, but the scale does not: Power BI keeps exactly 4 decimal
        # places while an Apache Ossie `Decimal` leaves precision and scale
        # unspecified. Stashing the type is what lets the export tell a column that
        # already fits (this one, imported from Power BI) from an authored `Decimal`
        # it cannot prove fit.
        return False
    return OSSIE_TO_TMSL_DATATYPE.get(datatype) == tmsl_type


def _map_datatype(tmsl_type, format_string, scope):
    """Map a TMSL ``dataType`` to an Apache Ossie portable data type.

    Returns None when no portable type applies, which is a legitimate outcome: the
    Apache Ossie ``datatype`` field is optional and inventing a type would be worse than
    omitting one.
    """
    if not tmsl_type:
        return None
    if tmsl_type in TMSL_UNTYPED:
        # `automatic`/`unknown` mean the engine has not resolved a type yet.
        warn(scope, f"data type '{tmsl_type}' carries no type information; datatype omitted")
        return None

    datatype = TMSL_TO_OSSIE_DATATYPE.get(tmsl_type)
    if datatype is None:
        warn(scope, f"unrecognized TMSL data type '{tmsl_type}'; datatype omitted")
        return None

    if tmsl_type in ("binary", "variant"):
        warn(scope, f"'{tmsl_type}' has no portable equivalent; mapped to 'Opaque'")
    elif tmsl_type == "dateTime" and is_date_only_format(format_string):
        # A date-only format also identifies Date when no annotation is available.
        return "Date"
    return datatype


# ---------------------------------------------------------------------------
# Measures -> metrics
# ---------------------------------------------------------------------------


def _build_field_resolver(datasets):
    """Return a resolver mapping a DAX (table, column) to an Ossie (dataset, field, datatype).

    A Power BI measure addresses a column as ``'Table'[Column]`` by the model names,
    which the converter uses verbatim as the dataset and field names. So a reference
    resolves exactly when that dataset carries that field; anything else (an unknown
    column, a measure table, a column that was not exported) does not resolve, and the
    translator keeps the measure as DAX. The field's ``datatype`` (None when the model
    gives none) tells the translator whether an aggregate over it is a number.
    """
    known = {}
    for dataset in datasets or []:
        dataset_name = dataset.get("name")
        if not dataset_name:
            continue
        for field in dataset.get("fields") or []:
            field_name = field.get("name")
            if field_name:
                known[(dataset_name, field_name)] = field.get("datatype")

    def resolve(table, column):
        if (table, column) not in known:
            return None
        return table, column, known[(table, column)]

    return resolve


#: TMSL data types a calculated column translation can read, by fragment kind.
_ROW_KINDS = {
    "string": "text",
    "int64": "number",
    "decimal": "number",
    "double": "number",
    "boolean": "boolean",
}

#: TMSL number types the translator tells from other numbers, as ``RowColumn.number``.
#: DAX stores a calculated column's value converted to its declared type, so an ``int64``
#: column is translated only for an expression that is a whole number already
#: (``[Amount] / 3`` is not), and a ``decimal`` column only for a whole number or a fixed
#: decimal.
_ROW_NUMBERS = {
    "int64": "whole number",
    "decimal": "fixed decimal",
}


def _row_kind(column):
    """Return the ``RowColumn.kind`` of a column, for translating calculated columns."""
    data_type = column.get("dataType")
    calculated = column.get("type") == "calculated"
    if calculated and (not data_type or data_type in TMSL_UNTYPED):
        # Nothing is declared (``automatic`` and ``unknown`` mean the engine has not
        # resolved a type), so the column's type is its expression's.
        return None
    if data_type == "dateTime":
        # Same precedence as import: the annotation wins, and a date-only format is
        # only the fallback (``_map_datatype``). A time-only column is neither a date
        # nor a datetime, so YEAR/MONTH/DAY stay DAX instead of reading a year it
        # does not have.
        annotated = underlying_datetime_type(column)
        if annotated == "Time":
            return "time"
        if annotated == "Date" or is_date_only_format(column.get("formatString")):
            return "date"
        return "datetime"
    if not calculated:
        return _ROW_KINDS.get(data_type)
    # Any other declared type keeps its own name, so no expression is taken for it.
    return _ROW_KINDS.get(data_type, data_type)


def _row_columns(table):
    """Describe ``table``'s columns for translating its calculated columns."""
    columns = {}
    for column in table.get("columns") or []:
        if not isinstance(column, dict) or not column.get("name"):
            continue
        if column.get("type") == "rowNumber":
            continue
        calculated = column.get("type") == "calculated"
        columns[column["name"]] = RowColumn(
            source=None if calculated else (column.get("sourceColumn") or column["name"]),
            dax=text(column.get("expression", "")) if calculated else None,
            kind=_row_kind(column),
            # TOM's default is nullable; only an explicit false rules BLANK out.
            nullable=column.get("isNullable") is not False,
            number=_ROW_NUMBERS.get(column.get("dataType")),
        )
    return columns


def _calculated_column_expression(dax_expression, scope, table_name, row_columns, name):
    """Build a field expression and its retained-DAX reason/detail for the report."""
    if row_columns is None:
        return make_expression(dax_expression, DIALECT_DAX), "dax_translation_disabled", None
    declared = row_columns[name]
    sql, reason = translate_column(
        dax_expression, table_name, row_columns, declared.kind, declared.number
    )
    if sql is None:
        warn(
            scope,
            f"DAX calculated column kept as-is; not translated to OSSIE_SQL_2026 ({reason})",
        )
        return make_expression(dax_expression, DIALECT_DAX), "dax_translation_refused", reason
    return make_translated_expression(sql, dax_expression), None, None


def _measure_expression(dax_expression, scope, translate_dax, resolve_field, measures=None):
    """Build a metric's expression from a DAX measure body.

    By default, and whenever a measure cannot be translated safely, the DAX is kept
    verbatim as the sole dialect. When translation is on and succeeds, the metric
    carries the translation as its portable ``sql`` with the original DAX kept as a
    ``nonportable_dialects`` entry, so no information is lost and a reader that trusts
    only DAX still has it.
    ``measures`` maps the model's measure names to their DAX, so a reference to another
    measure can be expanded. Return the expression plus a retained-DAX reason code
    and refusal detail for the CLI report.
    """
    if not translate_dax:
        return make_expression(dax_expression, DIALECT_DAX), "dax_translation_disabled", None
    if resolve_field is None:
        return (make_expression(dax_expression, DIALECT_DAX),
                "dax_translation_refused", "no field resolver")

    sql, reason = translate_measure(dax_expression, resolve_field, measures)
    if sql is None:
        warn(scope, f"DAX measure kept as-is; not translated to OSSIE_SQL_2026 ({reason})")
        return make_expression(dax_expression, DIALECT_DAX), "dax_translation_refused", reason

    return make_translated_expression(sql, dax_expression), None, None


def _measure_bodies(tables):
    """Map every measure name in ``tables`` to its DAX, for expanding measure references."""
    bodies = {}
    for table in tables:
        for measure in table.get("measures") or []:
            if isinstance(measure, dict) and measure.get("name"):
                expression = measure.get("expression")
                bodies[measure["name"]] = text(expression) if expression is not None else ""
    return bodies


def _convert_metrics(tables, translate_dax=False, resolve_field=None, datasets=()):
    metrics = []
    excluded = []
    seen = set()
    measures = _measure_bodies(table for _, table in tables) if translate_dax else None
    datasets_by_name = {dataset["name"]: dataset for dataset in datasets}
    for table_index, table in tables:
        for index, measure in enumerate(table.get("measures") or []):
            source_path = f"/model/tables/{table_index}/measures/{index}"
            if not isinstance(measure, dict) or not measure.get("name"):
                record("metric", source_path, measure, "dropped", reason="invalid_measure",
                       table=table["name"])
                continue
            scope = f"table '{table['name']}' measure '{measure.get('name')}'"
            warn_unsupported(scope, measure, TMSL_UNSUPPORTED_MEASURE, "Apache Ossie", _PRESERVED)
            original_expression = measure.get("expression")
            expression = (
                text(original_expression)
                if original_expression is not None
                else ""
            )
            if not expression.strip():
                warn(
                    scope,
                    "measure has no expression; excluded from the Apache Ossie model "
                    "and preserved in nonportable_extensions",
                )
                excluded.append(
                    {"table": table["name"], "measure": measure, "index": index}
                )
                record(
                    "metric", source_path, measure, "vendor_metadata",
                    vendor="POWER_BI", reason="missing_expression", table=table["name"],
                )
                continue

            # Measure names are unique per model in Power BI, but a qualified name may
            # still be needed if a caller merged models.
            name = measure["name"]
            if name in seen:
                name = f"{table['name']}.{name}"
                warn(scope, f"duplicate measure name; renamed to '{name}'")
            seen.add(name)

            # A measure its own dataset can translate is converted as that dataset's metric,
            # which _scope_metrics_to_their_table then places there. Without a model-level
            # translation only a row count gets this far (see _dataset_scoped_expression).
            converted_expression = None
            if translate_dax and table["name"] in datasets_by_name:
                converted_expression = _dataset_scoped_expression(
                    {"name": name, "expression": make_expression(expression, DIALECT_DAX)},
                    datasets_by_name[table["name"]], resolve_field, measures,
                )
            if converted_expression is not None:
                reason = detail = None
            else:
                converted_expression, reason, detail = _measure_expression(
                    expression, scope, translate_dax, resolve_field, measures
                )
            metric = {"name": name, "expression": converted_expression}
            if measure.get("description"):
                metric["description"] = text(measure["description"])
            # A measure's result type is inferred from its DAX, so it is reported for
            # information only and always preserved verbatim in the stash rather than
            # being reconstructed from the portable type on the way back out.
            datatype = _map_datatype(
                measure.get("dataType"), measure.get("formatString"), scope
            )
            if datatype:
                metric["datatype"] = datatype

            ai_context, stash = _split_ai_context(measure, _MEASURE_CONSUMED)
            if ai_context is not None:
                metric["ai_context"] = ai_context
            extended = lift_extended_metadata(
                stash, include_aggregation=False, scope=scope
            )
            if extended:
                metric["extended_metadata"] = extended
            # Power BI measures belong to a table. The home table is recorded so an
            # export can put the measure back. Metrics are model-level here; with
            # --translate-dax, _scope_metrics_to_their_table moves the dataset-scoped ones.
            stash["table"] = table["name"]
            if translate_dax:
                # Dataset-scoped metrics are exported apart from model-level ones, so the
                # measure's place among its table's measures is kept to put it back.
                stash["tableIndex"] = index
            if name != measure["name"]:
                stash["name"] = measure["name"]
            write_stash(metric, stash)
            metrics.append(metric)
            record(
                "metric", source_path, measure, "source_dialect" if reason else "translated",
                target_name=name, table=table["name"], source_dialect=DIALECT_DAX,
                target_dialect=DIALECT_DAX if reason else DIALECT_OSSIE_SQL,
                reason=reason, detail=detail,
                vendor="POWER_BI", metadata_properties=sorted(stash),
            )
    return metrics, excluded


def _scope_metrics_to_their_table(metrics, datasets, resolve_field, measures):
    """Move a measure that reads only its own table into that dataset.

    A Power BI measure belongs to a table, and one that aggregates only that table's
    columns (``SUM(Sales[Amount])`` on ``Sales``) aggregates the rows of that table,
    which is what a dataset-scoped metric means. Written there, it reaches every target
    that carries a dataset's metrics with the dataset, such as a metric view. The SQL
    names the fields by single-part name, as the spec requires of a dataset-scoped
    metric, and a metric's expression is an aggregate over the dataset, so a measure that
    aggregates neither a field nor the rows of its table (a constant, with or without a
    filter on the table) stays too. A measure that reads another table, sits on a table
    that is not a dataset (a measure table), reads a field whose name needs quotes (a
    reserved word, or spaces), or whose name is also a field name of the table, stays a
    model-level metric, with its OSSIE_SQL_2026 translation beside the DAX. Return the
    model-level metrics left. This holds for the aggregate and for a filter condition alike:
    a dataset-scoped metric writes its fields bare.
    """
    by_name = {dataset["name"]: dataset for dataset in datasets}
    remaining = []
    for metric in metrics:
        dataset = by_name.get(read_stash(metric).get("table"))
        scoped = _dataset_scoped_expression(metric, dataset, resolve_field, measures)
        if scoped is None:
            remaining.append(metric)
            continue
        # The stash keeps the home table, which is now also the declaring dataset.
        moved = {key: scoped if key == "expression" else value for key, value in metric.items()}
        dataset.setdefault("metrics", []).append(moved)
    return remaining


def _dataset_scoped_expression(metric, dataset, resolve_field, measures):
    """The metric's expression as a metric of ``dataset``, or None if it is not one."""
    if dataset is None:
        return None
    fields = {field["name"] for field in dataset.get("fields") or []}
    if metric["name"] in fields:
        return None  # fields and dataset-scoped metrics share one namespace
    entries = metric["expression"].get("nonportable_dialects") or []
    by_dialect = {entry.get("dialect"): entry.get("expression") for entry in entries}
    portable = metric["expression"].get("sql") or by_dialect.get(DIALECT_OSSIE_SQL)
    dax = by_dialect.get(DIALECT_DAX)
    # #456's gate: the DAX alone says nothing about what a measure reads, so a measure is
    # scoped only once its model-level translation exists. The one exception is a row count:
    # COUNTROWS has no model-level form (COUNT(*) reads no dataset), so a measure that counts
    # rows of its own table, inline or through a reference to such a measure, is translated
    # here alone. Every other measure keeps the gate and stays model-level as on main.
    if dax is None or (portable is None and not counts_rows(dax, measures)):
        return None  # not translated: the DAX alone says nothing about what it reads
    # Refused when it reads another table or a field whose name needs quotes; the
    # translator decides this from the DAX column references it resolves.
    sql, _ = translate_measure(dax, resolve_field, measures, dataset=dataset["name"])
    if sql is None:
        return None
    expression = copy.deepcopy(metric["expression"])
    expression["sql"] = sql
    for entry in expression.get("nonportable_dialects") or []:
        if entry.get("dialect") == DIALECT_OSSIE_SQL:
            entry["expression"] = sql
    return expression


def _strip_converted_measures(excluded_tables, metrics):
    """Keep converted metrics out of the table stash to avoid restoring them twice."""
    converted = set()
    for metric in metrics:
        stash = read_stash(metric)
        table_name = stash.get("table")
        measure_name = stash.get("name", metric.get("name"))
        if table_name and measure_name:
            converted.add((table_name.casefold(), measure_name.casefold()))

    if not converted:
        return excluded_tables

    result = []
    for table in excluded_tables:
        measures = table.get("measures")
        if not isinstance(measures, list):
            result.append(table)
            continue
        remaining = [
            measure
            for measure in measures
            if not isinstance(measure, dict)
            or not measure.get("name")
            or (table["name"].casefold(), measure["name"].casefold()) not in converted
        ]
        if len(remaining) == len(measures):
            result.append(table)
            continue
        preserved = dict(table)
        if remaining:
            preserved["measures"] = remaining
        else:
            preserved.pop("measures", None)
        result.append(preserved)
    return result


# ---------------------------------------------------------------------------
# Relationships
# ---------------------------------------------------------------------------


def _convert_relationships(relationships, exported_names):
    converted = []
    excluded = []
    seen = set()
    for index, relationship in enumerate(relationships):
        source_path = f"/model/relationships/{index}"
        if not isinstance(relationship, dict):
            record(
                "relationship", source_path, relationship, "dropped", reason="invalid_relationship",
            )
            continue
        scope = f"relationship '{relationship.get('name', '<unnamed>')}'"

        from_table = relationship.get("fromTable")
        from_column = relationship.get("fromColumn")
        to_table = relationship.get("toTable")
        to_column = relationship.get("toColumn")
        if not all((from_table, from_column, to_table, to_column)):
            warn(scope, "relationship is missing an endpoint; skipped")
            excluded.append(relationship)
            record(
                "relationship", source_path, relationship, "vendor_metadata",
                vendor="POWER_BI", reason="missing_endpoint",
            )
            continue

        # Apache Ossie has no notion of an inactive relationship; keeping one would make
        # it look like an active join path.
        if relationship.get("isActive") is False:
            warn(scope, "inactive relationships have no Apache Ossie counterpart; skipped")
            excluded.append(relationship)
            record(
                "relationship", source_path, relationship, "vendor_metadata",
                vendor="POWER_BI", reason="inactive_relationship",
            )
            continue

        if from_table not in exported_names or to_table not in exported_names:
            warn(scope, "relationship references a table that is not exported; skipped")
            excluded.append(relationship)
            record(
                "relationship", source_path, relationship, "vendor_metadata",
                vendor="POWER_BI", reason="excluded_table",
            )
            continue

        # TMSL spells these lowercase, but the property is case-insensitive to the
        # engine, so normalize rather than mistake "One" for an unknown cardinality.
        from_cardinality = str(relationship.get("fromCardinality", "many")).lower()
        to_cardinality = str(relationship.get("toCardinality", "one")).lower()
        if from_cardinality == "many" and to_cardinality == "many":
            # Apache Ossie has no many-to-many cardinality.
            warn(scope, "many-to-many relationships have no Apache Ossie counterpart; skipped")
            excluded.append(relationship)
            record(
                "relationship", source_path, relationship, "vendor_metadata",
                vendor="POWER_BI", reason="unsupported_cardinality",
            )
            continue

        flipped = from_cardinality == "one" and to_cardinality == "many"
        if flipped:
            from_table, to_table = to_table, from_table
            from_column, to_column = to_column, from_column

        name = f"{from_table}_{from_column}_to_{to_table}_{to_column}"
        if name in seen:
            warn(scope, f"duplicate relationship '{name}'; skipped")
            excluded.append(relationship)
            record(
                "relationship", source_path, relationship, "vendor_metadata",
                vendor="POWER_BI", reason="duplicate_relationship",
            )
            continue
        seen.add(name)

        converted_relationship = {
            "name": name,
            "from": from_table,
            "to": to_table,
            "from_columns": [from_column],
            "to_columns": [to_column],
        }
        # Portable OneToOne only; many/one is Ossie's default (omit), and one/many
        # was flipped above into that same default shape.
        if from_cardinality == "one" and to_cardinality == "one":
            converted_relationship["cardinality"] = "OneToOne"

        ai_context, stash = _split_ai_context(relationship, _RELATIONSHIP_CONSUMED)
        if ai_context is not None:
            converted_relationship["ai_context"] = ai_context
        if relationship.get("name"):
            stash["name"] = relationship["name"]
        # Cardinalities are recorded whenever the source stated them, so the export
        # reproduces the relationship exactly rather than falling back to the TMSL
        # many-to-one default and silently widening it.
        for key in ("fromCardinality", "toCardinality"):
            if key in relationship:
                stash[key] = relationship[key]
        if "isActive" in relationship:
            # Inactive relationships are excluded above. Preserve an explicitly active
            # value so an otherwise lossless Power BI round trip does not omit it.
            stash["isActive"] = relationship["isActive"]
        if flipped:
            # Recorded so an export restores the original one-to-many orientation
            # instead of silently rewriting the model shape.
            stash["flipped"] = True
        if flipped or any(key in relationship for key in RELATIONSHIP_ENDPOINT_METADATA):
            # These properties describe this specific relationship. Remember its
            # normalized endpoints so later Ossie edits cannot replay stale metadata.
            stash["normalizedEndpoints"] = [
                from_table,
                from_column,
                to_table,
                to_column,
            ]
        write_stash(converted_relationship, stash)
        converted.append(converted_relationship)
        record(
            "relationship", source_path, relationship, "translated", target_name=name,
            vendor="POWER_BI" if stash else None, metadata_properties=sorted(stash) or None,
        )
    return converted, excluded


# ---------------------------------------------------------------------------
# Stash helpers
# ---------------------------------------------------------------------------


def _passthrough(obj, consumed):
    """Collect every TMSL property the Apache Ossie mapping did not consume."""
    return {
        key: value
        for key, value in obj.items()
        if key not in consumed and value not in (None, [], {})
    }


def _split_ai_context(obj, consumed):
    """Return the mapped AI context and a stash containing all other properties."""
    stash = _passthrough(obj, consumed)
    annotations = stash.get("annotations")
    if not isinstance(annotations, list):
        return None, stash

    ai_context = None
    remaining = []
    for annotation in annotations:
        if isinstance(annotation, dict) and annotation.get("name") == _AI_CONTEXT_ANNOTATION:
            if ai_context is None and "value" in annotation:
                ai_context = _decode_ai_context(annotation["value"])
        else:
            remaining.append(annotation)

    if remaining:
        stash["annotations"] = remaining
    else:
        stash.pop("annotations", None)
    return ai_context, stash


def _decode_ai_context(value):
    """Decode schema-compatible JSON objects, retaining other annotation text."""
    if not isinstance(value, str):
        return value
    try:
        decoded = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return value
    if not isinstance(decoded, dict):
        return value
    if "instructions" in decoded and not isinstance(decoded["instructions"], str):
        return value
    for key in ("synonyms", "examples"):
        if key in decoded and (
            not isinstance(decoded[key], list)
            or any(not isinstance(item, str) for item in decoded[key])
        ):
            return value
    return decoded


def _stash_model(
    semantic_model,
    bim_file,
    model,
    stash,
    excluded_tables,
    excluded_relationships,
    excluded_measures,
    metric_home_tables=frozenset(),
):
    # Properties that sit outside the `model` object (compatibilityLevel and friends) are
    # nested so they cannot collide with a model property of the same name.
    document = _passthrough(bim_file, _DOCUMENT_CONSUMED)
    # TMSL allows a description on both the document and the model. The Apache Ossie
    # model has one, so record where it came from and keep the other verbatim.
    if not model.get("description") and bim_file.get("description"):
        stash["descriptionSource"] = "document"
    elif model.get("description") and bim_file.get("description"):
        document["description"] = bim_file["description"]
    if document:
        stash["document"] = document
    if excluded_tables:
        stash["excludedTables"] = excluded_tables
        for table in excluded_tables:
            if table["name"] in metric_home_tables:
                # The table is not a dataset, but its measures are first-class metrics,
                # so only the table definition stays in nonportable_extensions.
                detail = (
                    "excluded from the Apache Ossie model as a dataset; its measures are "
                    "exported as Apache Ossie metrics and the table definition is "
                    "preserved in nonportable_extensions"
                )
            else:
                detail = (
                    "excluded from the Apache Ossie model and preserved in nonportable_extensions"
                )
            warn(f"table '{table['name']}'", f"{_exclusion_reason(table)}; {detail}")
    if excluded_relationships:
        stash["excludedRelationships"] = excluded_relationships
    if excluded_measures:
        stash["excludedMeasures"] = excluded_measures
    write_stash(semantic_model, stash)


# ---------------------------------------------------------------------------
# YAML output
# ---------------------------------------------------------------------------


class _OssieDumper(yaml.SafeDumper):
    pass


def _represent_str(dumper, data):
    # Multi-line DAX/M/SQL reads far better as a literal block than as an escaped scalar.
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_OssieDumper.add_representer(str, _represent_str)


def dump_yaml(document):
    """Serialize an Apache Ossie document to YAML."""
    return yaml.dump(
        document,
        Dumper=_OssieDumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=float("inf"),
    )


__all__ = ["convert_semantic_model_to_ossie", "build_ossie_document"]
