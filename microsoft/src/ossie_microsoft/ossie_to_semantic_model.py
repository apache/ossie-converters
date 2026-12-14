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

"""Convert an Apache Ossie (OSI) semantic model to a Power BI model (``model.bim`` / TMSL).

Datasets become tables, fields become columns, metrics become measures and relationships
become TMSL relationships. When the document was produced by
:mod:`semantic_model_to_ossie`, the ``POWER_BI``
``nonportable_extensions`` object is replayed so the original Power BI model is restored rather
than approximated. Replayed references to a metric, field or dataset the document no longer
has are removed and reported.

Power BI evaluates DAX. An expression that cannot be translated is emitted as
``BLANK()`` so its calculated column or measure remains in the model, while its original
dialect and expression are stored as annotations on that object.

The ``source`` argument configures generated Direct Lake partitions. Per-dataset
``source_bindings`` generate Snowflake Import partitions instead.

The ``ai_context`` values are saved as annotations on the semantic model object. Relationships which
depend on multiple columns are not supported in Power BI and are skipped. The ``primary_key`` and
``unique_keys`` are stored as annotations on the semantic model object, but only single-column keys
are represented in the TMSL model.

"""

import json
import re
from typing import Literal

import yaml

from . import _sql_to_dax as sql_to_dax
from ._common import (
    DATE_ONLY_FORMAT,
    DEFAULT_COMPATIBILITY_LEVEL,
    DIALECT_ANSI,
    DIALECT_DAX,
    DIALECT_OSSIE_SQL,
    DOUBLE_QUOTED_IDENTIFIER_DIALECTS,
    OSSIE_TO_TMSL_DATATYPE,
    OSSIE_UNSUPPORTED,
    OSSIE_VERSION,
    PORTABLE_SQL,
    RELATIONSHIP_CARDINALITY_METADATA,
    RELATIONSHIP_ENDPOINT_METADATA,
    TIME_ONLY_FORMAT,
    TMSL_TO_OSSIE_DATATYPE,
    UNDERLYING_DATETIME_TYPE_ANNOTATION,
    VENDOR,
    ConversionError,
    apply_extended_metadata,
    dialect_expressions,
    foreign_vendor_extensions,
    is_date_only_format,
    prune,
    read_stash,
    sql_identifier,
    sql_identifier_name,
    underlying_datetime_type,
    warn,
    warn_unsupported,
)
from ._report import record, record_dropped_extensions

# What happens to an Apache Ossie construct Power BI has nowhere to put: unlike the
# import direction, there is no stash on a TMSL document, so it is genuinely dropped.
_DROPPED = "dropped, because a Power BI semantic model has nowhere to record it"

# Stash keys the export interprets rather than replays as TMSL properties.
_STASH_CONTROL_KEYS = frozenset(
    {
        "excludedMeasures",
        "excludedRelationships",
        "excludedTables",
        "document",
        "descriptionSource",
    }
)
_TABLE_CONTROL_KEYS = frozenset({"excludedColumns"})
_RELATIONSHIP_CONTROL_KEYS = frozenset({"flipped", "name", "normalizedEndpoints"})
_MEASURE_CONTROL_KEYS = frozenset({"table", "name"})
_COLUMN_CONTROL_KEYS = frozenset({"dataType", "sourceColumn"})

# Portable Ossie cardinality → TMSL (fromCardinality, toCardinality) relative to
# the relationship's current endpoints. Export inverts ManyToOne↔OneToMany when it
# restores a historically flipped Power BI orientation.
_PORTABLE_CARDINALITY = {
    "ManyToOne": ("many", "one"),
    "OneToMany": ("one", "many"),
    "OneToOne": ("one", "one"),
}

AI_CONTEXT_ANNOTATION = "OssieAIContext"
EXPRESSION_DIALECT_ANNOTATION = "OssieExpressionDialect"
EXPRESSION_ANNOTATION = "OssieExpression"


def _untranslatable(scope, kind, dialect, reason=None):
    """Report an expression this converter cannot translate into DAX."""
    detail = f" ({reason})" if reason else ""
    warn(
        scope,
        f"a '{dialect}' expression could not be translated to DAX{detail}, and Power BI "
        f"evaluates a measure or calculated column only as DAX; the {kind} uses "
        f"BLANK() and preserves the original dialect and expression as annotations. "
        f"Supply a '{DIALECT_DAX}' expression to convert it.",
    )

# Apache Ossie types that Power BI cannot represent faithfully. Power BI stores every
# temporal value as `dateTime`, so a time-of-day type gains a date part and a
# timezone-aware type loses its offset. Its fixed-decimal type is limited to 4 digits
# after the point, while the Ossie `Decimal` leaves precision and scale unspecified, so
# the converter cannot prove a column fits.
_LOSSY_DATATYPE = {
    "Time": "Power BI has no time-only data type; stored as dateTime with a date part",
    "DateTimeTz": "Power BI has no timezone-aware data type; the UTC offset is lost",
    "Decimal": (
        "Power BI 'Fixed Decimal Number' keeps only 4 decimal places (19 significant "
        "digits) and the Apache Ossie 'Decimal' leaves precision and scale "
        "unspecified; values with more decimal places are not kept"
    ),
}

DIRECT_LAKE_COMPATIBILITY_LEVEL = 1702
M_PARTITION_COMPATIBILITY_LEVEL = 1400
# The first level at which TOM accepts defaultPowerBIDataSourceVersion.
POWER_BI_V3_COMPATIBILITY_LEVEL = 1465
DIRECT_LAKE_EXPRESSION = "DatabaseQuery"
ONELAKE_ENDPOINT = "https://onelake.dfs.fabric.microsoft.com"
PLACEHOLDER_DATABASE = "database"
PLACEHOLDER_ITEM_ID = "00000000-0000-0000-0000-000000000000"
PLACEHOLDER_SERVER = "localhost"
PLACEHOLDER_WORKSPACE_ID = "00000000-0000-0000-0000-000000000000"
DEFAULT_SCHEMA = "dbo"

_TABLE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$@#]*$")
_DELIMITED_RE = re.compile(r'^\[([^\]]+)\]$|^"([^"]+)"$|^`([^`]+)`$')
_QUERY_START_RE = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)

_SNOWFLAKE_BINDING_REQUIRED = {"server", "warehouse", "database", "schema", "table"}
_SNOWFLAKE_BINDING_FIELDS = _SNOWFLAKE_BINDING_REQUIRED | {"kind", "role"}


def _unwrap_ossie_0_1_1(document):
    """Normalize the single-model wrapper emitted by Snowflake Semantic Views."""
    if document.get("version") != "0.1.1":
        raise ValueError(
            "Legacy 'semantic_model' wrappers are only supported for Ossie 0.1.1; "
            "place model properties at the document root for other versions"
        )
    models = document["semantic_model"]
    if not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict):
        raise ValueError("Ossie 0.1.1 'semantic_model' must contain exactly one model object")
    document_keys = {"version", "semantic_model", "dialects", "vendors"}
    if document.keys() - document_keys:
        raise ValueError("Ossie 0.1.1 requires model properties inside 'semantic_model'")
    model = models[0]
    if document_keys.intersection(model):
        raise ValueError("Ossie 0.1.1 requires document properties outside its model")
    for key in ("dialects", "vendors"):
        if key in document:
            warn("document", f"legacy root '{key}' declaration is discarded during migration")
    return {"version": OSSIE_VERSION, **_normalize_wrapped_object(model)}


def _normalize_wrapped_object(obj):
    """Migrate legacy extensions and expression dialects on model objects without
    changing the input."""
    normalized = dict(obj)
    expression = obj.get("expression")
    if isinstance(expression, dict) and "dialects" in expression:
        if "nonportable_dialects" in expression:
            raise ConversionError(
                "A wrapped expression cannot mix legacy dialects and nonportable_dialects"
            )
        # 0.1.1 names the list `dialects`; apache/ossie#817 renames it.
        expression = dict(expression)
        expression["nonportable_dialects"] = expression.pop("dialects")
        normalized["expression"] = expression
    if "custom_extensions" in obj:
        if "nonportable_extensions" in obj:
            raise ConversionError("A wrapped model object cannot mix legacy and current extensions")
        extensions = []
        for ext in normalized.pop("custom_extensions") or []:
            if not isinstance(ext, dict):
                raise ConversionError("Legacy custom_extensions entries must be mappings")
            # Accept vendor/content aliases for compatibility with older caller inputs.
            # The 0.1.1 schema uses vendor_name/data.
            vendor = ext.get("vendor_name") or ext.get("vendor")
            # Foreign payloads are opaque to Power BI. Keep the vendor for the loss notice.
            data = {}
            if vendor == VENDOR:
                data = ext.get("data", ext.get("content")) or {}
                if isinstance(data, str):
                    try:
                        data = json.loads(data)
                    except ValueError as e:
                        raise ConversionError(
                            "Legacy POWER_BI extension data is invalid JSON"
                        ) from e
            extensions.append({"vendor_name": vendor, "data": data})
        normalized["nonportable_extensions"] = extensions
    for key in ("datasets", "fields", "metrics", "relationships"):
        if isinstance(children := obj.get(key), list):
            normalized[key] = [
                _normalize_wrapped_object(child) if isinstance(child, dict) else child
                for child in children
            ]
    return normalized


def convert_ossie_to_semantic_model(
    ossie_yaml_str,
    source: dict = None,
    output_format: Literal["TMSL", "TMDL"] = "TMSL",
    *,
    source_bindings: dict | None = None,
    require_source_bindings: bool = False,
) -> dict | str:
    """Convert an Apache Ossie document into a Power BI semantic model.

    Args:
        ossie_yaml_str: The Apache Ossie document as YAML text. A parsed mapping is
            also accepted. Supports a flat document or a 0.1.1 wrapper with one model.
        source: Optional OneLake location for generated Direct Lake partitions, as
            ``{"workspaceId": ..., "itemId": ...}``.
        output_format: ``"TMSL"`` (the default) for a ``model.bim`` mapping, or
            ``"TMDL"`` for a single TMDL document as text.
        source_bindings: Optional mapping from dataset names to Snowflake Import
            targets. Each target supplies server, warehouse, database, schema, and
            table, with optional kind ("table" or "view") and role.
        require_source_bindings: Fail when a dataset has neither a Snowflake
            binding nor preserved Power BI partitions.

    Returns:
        The TMSL model mapping or the TMDL text selected by ``output_format``.

    Raises:
        TypeError: if the input is neither YAML text nor a parsed document.
        ValueError: if the document contains no semantic model or the output format is
            unsupported.
    """
    normalized_format = str(output_format).upper()
    if normalized_format not in {"TMSL", "TMDL"}:
        raise ValueError("output_format must be 'TMSL' or 'TMDL'")

    document = (
        yaml.safe_load(ossie_yaml_str)
        if isinstance(ossie_yaml_str, str)
        else ossie_yaml_str
    )
    if not isinstance(document, dict):
        raise TypeError("input must be Apache Ossie YAML text or a parsed document")

    if "semantic_model" in document:
        document = _unwrap_ossie_0_1_1(document)
    if "dialects" in document or "vendors" in document:
        raise ValueError("Root dialects and vendors are not supported by the Ossie spec")
    if not document.get("name"):
        raise ValueError("document requires 'name' and 'datasets' at the root")
    datasets = document.get("datasets")
    if (
        not isinstance(datasets, list)
        or not datasets
        or any(not isinstance(dataset, dict) or not dataset.get("name") for dataset in datasets)
    ):
        raise ValueError("document 'datasets' must be a non-empty list of named objects")
    if require_source_bindings and source_bindings is None:
        source_bindings = {}
    if source_bindings is not None:
        _validate_source_bindings(source_bindings, datasets)

    version = document.get("version")
    if version and version != OSSIE_VERSION:
        warn(
            "document",
            f"document targets Apache Ossie spec {version}, this converter targets "
            f"{OSSIE_VERSION}; conversion may be incomplete",
        )
    semantic_model = document

    stash = read_stash(semantic_model)
    _warn_foreign_extensions("model", semantic_model)
    dropped_properties = warn_unsupported(
        "model", semantic_model, OSSIE_UNSUPPORTED, "Power BI", _DROPPED
    )
    record("model", "", semantic_model, "translated", dropped_properties=dropped_properties or None)

    tables, table_columns, generated_partitions = _convert_datasets(
        datasets, source_bindings, require_source_bindings
    )
    # Restore excluded hosts before placing metrics so a metric whose home table was a
    # calculated table retains its original table placement.
    tables.extend(stash.get("excludedTables") or [])
    seen_measures = {}
    _apply_dataset_metrics(tables, datasets, seen_measures)
    _apply_measures(tables, semantic_model.get("metrics") or [], seen_measures=seen_measures)
    _restore_excluded_measures(tables, stash.get("excludedMeasures") or [])

    relationships, skipped_relationships = _convert_relationships(
        semantic_model.get("relationships") or [], table_columns
    )
    relationships.extend(stash.get("excludedRelationships") or [])

    model = {"tables": tables}
    if generated_partitions:
        expressions, expression_name = _merge_direct_lake_expressions(
            stash.get("expressions"), source
        )
        model["expressions"] = expressions
        for partition in generated_partitions:
            partition["source"]["expressionSource"] = expression_name
    description = semantic_model.get("description")
    if description and stash.get("descriptionSource") != "document":
        model["description"] = description
    if relationships:
        model["relationships"] = relationships
    # Everything the import could not represent, replayed verbatim. `setdefault` so a
    # preserved value can never overwrite a property derived from the current core
    # fields -- the core document is the source of truth if the two disagree.
    document_properties = dict(stash.get("document") or {})
    for key, value in stash.items():
        if key not in _STASH_CONTROL_KEYS:
            model.setdefault(key, value)
    _drop_stale_references(model, skipped_relationships)
    model.setdefault("culture", "en-US")
    _apply_ai_context(model, semantic_model.get("ai_context"))

    bim = {"name": semantic_model.get("name") or "semantic_model"}
    if description and stash.get("descriptionSource") == "document":
        bim["description"] = description
    bim.update(document_properties)
    bim.setdefault("compatibilityLevel", DEFAULT_COMPATIBILITY_LEVEL)
    if generated_partitions or source_bindings is not None:
        minimum_level = (
            DIRECT_LAKE_COMPATIBILITY_LEVEL if generated_partitions
            else M_PARTITION_COMPATIBILITY_LEVEL
        )
        compatibility_level = bim["compatibilityLevel"]
        if not isinstance(compatibility_level, int) or isinstance(compatibility_level, bool):
            raise ConversionError(
                "POWER_BI nonportable_extensions document 'compatibilityLevel' must be "
                "an integer when generating Power BI partitions, got "
                f"{compatibility_level!r}"
            )
        bim["compatibilityLevel"] = max(compatibility_level, minimum_level)
    # Power BI Desktop saves every model with this, and opens a model without it as a
    # legacy one: modeling is blocked, and refresh looks for each table's query in a
    # mashup document instead of in its partition. A stashed value is kept, and an older
    # model, which TOM would reject with it, is left as it was.
    level = bim["compatibilityLevel"]
    if isinstance(level, int) and level >= POWER_BI_V3_COMPATIBILITY_LEVEL:
        model.setdefault("defaultPowerBIDataSourceVersion", "powerBI_V3")
    bim["model"] = model
    if normalized_format == "TMSL":
        return bim

    from .tom import serialize_tmdl

    return serialize_tmdl(bim)


# ---------------------------------------------------------------------------
# Datasets -> tables
# ---------------------------------------------------------------------------


def _validate_source_bindings(bindings, datasets):
    if not isinstance(bindings, dict):
        raise ConversionError("source bindings must be a mapping keyed by dataset name")
    dataset_names = {dataset["name"] for dataset in datasets}
    for name, binding in bindings.items():
        if name not in dataset_names:
            raise ConversionError(f"source binding refers to unknown dataset {name!r}")
        if not isinstance(binding, dict):
            raise ConversionError(f"Snowflake source binding for {name!r} must be a mapping")
        unknown_fields = binding.keys() - _SNOWFLAKE_BINDING_FIELDS
        if unknown_fields:
            fields = ", ".join(sorted(map(str, unknown_fields)))
            raise ConversionError(
                f"Snowflake source binding for {name!r} has unknown fields: {fields}"
            )
        text_fields = _SNOWFLAKE_BINDING_REQUIRED | (binding.keys() & {"role"})
        for field in sorted(text_fields):
            value = binding.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ConversionError(
                    f"Snowflake source binding for {name!r} requires non-empty text for '{field}'"
                )
        kind = binding.get("kind", "table")
        if not isinstance(kind, str) or kind.lower() not in ("table", "view"):
            raise ConversionError(
                f"Snowflake source binding for {name!r} requires kind 'table' or 'view'"
            )


def _convert_datasets(datasets, source_bindings, require_source_bindings):
    tables = []
    generated_partitions = []
    # Maps a table name to the set of its column names, used to validate relationships.
    table_columns = {}
    for index, dataset in enumerate(datasets):
        if not isinstance(dataset, dict) or not dataset.get("name"):
            continue
        table, generated_partition = _convert_dataset(
            dataset, f"/datasets/{index}", source_bindings, require_source_bindings
        )
        if generated_partition is not None:
            generated_partitions.append(generated_partition)
        tables.append(table)
        table_columns[table["name"]] = {c["name"] for c in table["columns"]}
    return tables, table_columns, generated_partitions


def _convert_dataset(dataset, source_path, source_bindings, require_source_bindings):
    name = dataset["name"]
    scope = f"dataset '{name}'"
    stash = read_stash(dataset)
    partitions = stash.get("partitions")
    binding = source_bindings.get(name) if source_bindings is not None else None
    if source_bindings is not None and binding is None and not partitions:
        message = "missing Snowflake source binding; add this dataset to --source-bindings"
        if require_source_bindings:
            raise ConversionError(f"[{scope}] {message}")
        warn(scope, f"{message}. Using the default partition")
    _warn_foreign_extensions(scope, dataset, source_path)
    dropped_properties = warn_unsupported(scope, dataset, OSSIE_UNSUPPORTED, "Power BI", _DROPPED)
    record("dataset", source_path, dataset, "translated", target_name=name,
           dropped_properties=dropped_properties or None)

    key_columns = _key_columns(dataset, scope, source_path)
    unique_columns = _unique_columns(dataset, scope, source_path)
    column_index = _dataset_column_index(dataset)

    columns = []
    for index, field in enumerate(dataset.get("fields") or []):
        field_path = f"{source_path}/fields/{index}"
        if not isinstance(field, dict) or not field.get("name"):
            record("field", field_path, field, "dropped", reason="invalid_field")
            continue
        column = _convert_field(field, scope, column_index.get, field_path, name)
        if column is None:
            continue
        if column["name"] in key_columns:
            column["isKey"] = True
        elif column["name"] in unique_columns:
            column["isUnique"] = True
        columns.append(column)

    table = {"name": name, "columns": columns}
    if dataset.get("description"):
        table["description"] = dataset["description"]

    # rowNumber columns are storage-engine artifacts the import set aside.
    for column in stash.get("excludedColumns") or []:
        columns.insert(0, column)

    generated_partition = None
    if binding is not None:
        if "refreshPolicy" in stash or (partitions and len(partitions) > 1):
            warn(
                scope,
                "the Snowflake source binding replaces the existing partition layout "
                "and removes any incremental refresh policy",
            )
        stash.pop("refreshPolicy", None)
        partitions = [_snowflake_import_partition(name, binding)]
    elif not partitions:
        generated_partition = _convert_partition(name, dataset.get("source") or name)
        partitions = [generated_partition]
        if generated_partition["mode"] != "directLake":
            generated_partition = None
    table["partitions"] = partitions

    for key, value in stash.items():
        if key not in _TABLE_CONTROL_KEYS and key != "partitions":
            table.setdefault(key, value)
    _apply_ai_context(table, dataset.get("ai_context"))
    return table, generated_partition


def _snowflake_import_partition(table_name, binding):
    options = ['Implementation="2.0"']
    if "role" in binding:
        options.append(f"Role={_m_string(binding['role'])}")
    server, warehouse, database, schema, table = (
        _m_string(binding[key]) for key in ("server", "warehouse", "database", "schema", "table")
    )
    kind = binding.get("kind", "table").title()
    return {
        "name": table_name,
        "mode": "import",
        "source": {
            "type": "m",
            "expression": [
                "let",
                f"    Source = Snowflake.Databases({server}, {warehouse}, [{', '.join(options)}]),",
                f'    Database = Source{{[Name={database}, Kind="Database"]}}[Data],',
                f'    Schema = Database{{[Name={schema}, Kind="Schema"]}}[Data],',
                f'    Navigation = Schema{{[Name={table}, Kind="{kind}"]}}[Data]',
                "in",
                "    Navigation",
            ],
        },
    }


def _convert_partition(table_name, source):
    source = str(source).strip()
    parts = _table_reference_parts(source)
    if parts is None:
        warn(
            f"dataset '{table_name}'",
            "Direct Lake cannot read a query source; using an import partition",
        )
        return {
            "name": table_name,
            "mode": "import",
            "source": {"type": "m", "expression": _tmsl_text(_m_expression(source))},
        }

    partition_source = {"type": "entity", "entityName": parts[-1]}
    if len(parts) > 1:
        partition_source["schemaName"] = parts[-2]
    partition_source["expressionSource"] = DIRECT_LAKE_EXPRESSION
    return {"name": table_name, "mode": "directLake", "source": partition_source}


def _direct_lake_expression(source):
    """Build the shared M expression for generated Direct Lake partitions."""
    source = source or {}
    if not isinstance(source, dict):
        raise TypeError("source must be a mapping with workspaceId and itemId")
    workspace_id = source.get("workspaceId") or PLACEHOLDER_WORKSPACE_ID
    item_id = source.get("itemId") or PLACEHOLDER_ITEM_ID
    if not source.get("workspaceId") or not source.get("itemId"):
        record("source", "", {"name": DIRECT_LAKE_EXPRESSION}, "placeholder",
               reason="missing_source_ids",
               missing_ids=[key for key in ("workspaceId", "itemId") if not source.get(key)])
        warn(
            DIRECT_LAKE_EXPRESSION,
            "no workspaceId/itemId given; the Direct Lake source uses placeholder ids",
        )

    url = f"{ONELAKE_ENDPOINT}/{workspace_id}/{item_id}"
    return {
        "name": DIRECT_LAKE_EXPRESSION,
        "kind": "m",
        "expression": [
            "let",
            f"    Source = AzureStorage.DataLake({_m_string(url)})",
            "in",
            "    Source",
        ],
    }


def _merge_direct_lake_expressions(preserved, source):
    """Add or reuse the source expression without changing preserved partitions."""
    expressions = list(preserved) if isinstance(preserved, list) else []
    named = [
        expression
        for expression in expressions
        if isinstance(expression, dict) and isinstance(expression.get("name"), str)
    ]
    direct_lake = next(
        (
            expression
            for expression in named
            if expression["name"].casefold() == DIRECT_LAKE_EXPRESSION.casefold()
        ),
        None,
    )

    if source is not None and not isinstance(source, dict):
        raise TypeError("source must be a mapping with workspaceId and itemId")
    explicit_source = bool(
        source and (source.get("workspaceId") or source.get("itemId"))
    )
    desired = _direct_lake_expression(source) if explicit_source else None
    if direct_lake is not None and _compatible_direct_lake_expression(
        direct_lake, desired
    ):
        return expressions, direct_lake["name"]

    desired = desired or _direct_lake_expression(source)
    used_names = {expression["name"].casefold() for expression in named}
    name = DIRECT_LAKE_EXPRESSION
    suffix = 1
    while name.casefold() in used_names:
        name = f"{DIRECT_LAKE_EXPRESSION}_{suffix}"
        suffix += 1
    desired["name"] = name
    expressions.append(desired)
    return expressions, name


def _compatible_direct_lake_expression(expression, desired):
    if expression.get("kind") != "m" or "expression" not in expression:
        return False
    if desired is None:
        return True
    return _tmsl_expression_text(expression["expression"]) == _tmsl_expression_text(
        desired["expression"]
    )


def _tmsl_expression_text(expression):
    if isinstance(expression, list):
        return "\n".join(str(line) for line in expression)
    return str(expression)


def _m_expression(source):
    """Build Power Query M for a table reference or SQL query source."""
    parts = _table_reference_parts(source)
    if parts is None:
        query = source.rstrip().rstrip(";")
        return (
            f"let\n"
            f"    Source = Sql.Database({_m_string(PLACEHOLDER_SERVER)}, "
            f"{_m_string(PLACEHOLDER_DATABASE)}, [Query={_m_string(query)}])\n"
            f"in\n"
            f"    Source"
        )

    database, schema, item = _padded_reference(parts)
    return (
        f"let\n"
        f"    Source = Sql.Database({_m_string(PLACEHOLDER_SERVER)}, {_m_string(database)}),\n"
        f"    Navigation = Source{{[Schema={_m_string(schema)}, "
        f"Item={_m_string(item)}]}}[Data]\n"
        f"in\n"
        f"    Navigation"
    )


def _table_reference_parts(source):
    """Split a qualified table reference into identifier parts, or None for a query.

    A delimited part (``[x]``, ``"x"`` or ```x```) may legally contain spaces and
    punctuation, so only undelimited parts are held to the bare-identifier rule.
    Rejecting a delimited name here would send a perfectly good table reference down
    the query branch and emit it as SQL it was never meant to be.
    """
    if _QUERY_START_RE.match(source):
        return None
    raw = [part.strip() for part in _split_qualified_name(source)]
    if not raw or len(raw) > 3:
        return None
    parts = []
    for part in raw:
        delimited = _DELIMITED_RE.match(part)
        if delimited is None and not _TABLE_IDENTIFIER_RE.match(part):
            return None
        unquoted = _unquote(part)
        if not unquoted:
            return None
        parts.append(unquoted)
    return parts


def _padded_reference(parts):
    parts = list(parts)
    while len(parts) < 3:
        parts.insert(0, DEFAULT_SCHEMA if len(parts) == 1 else PLACEHOLDER_DATABASE)
    return tuple(parts)


def _split_qualified_name(source):
    """Split on dots outside square-bracket, double-quote, or backtick delimiters."""
    parts = []
    current = ""
    closing = None
    for char in source:
        if closing:
            current += char
            if char == closing:
                closing = None
        elif char in ('"', "`", "["):
            current += char
            closing = "]" if char == "[" else char
        elif char == ".":
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    return parts


def _unquote(value):
    match = _DELIMITED_RE.match(value.strip())
    return next(group for group in match.groups() if group is not None) if match else value.strip()


def _m_string(value):
    escaped = value.replace("#(", "#(#)(").replace('"', '""')
    escaped = escaped.replace("\r", "#(cr)").replace("\n", "#(lf)").replace("\t", "#(tab)")
    return f'"{escaped}"'


def _key_columns(dataset, scope, source_path):
    primary_key = dataset.get("primary_key") or []
    if len(primary_key) > 1:
        # TMSL marks a single column per table with `isKey`; there is no composite form.
        warn(
            scope,
            f"Power BI has no composite key; primary key ({', '.join(primary_key)}) "
            "is not marked on the table",
        )
        record("key", f"{source_path}/primary_key", dataset, "dropped",
               columns=primary_key, reason="unsupported_composite_key")
        return set()
    return set(primary_key)


def _unique_columns(dataset, scope, source_path):
    columns = set()
    for index, unique_key in enumerate(dataset.get("unique_keys") or []):
        if not isinstance(unique_key, list):
            continue
        if len(unique_key) > 1:
            warn(
                scope,
                f"Power BI has no composite unique constraint; unique key "
                f"({', '.join(unique_key)}) is not marked on the table",
            )
            record("key", f"{source_path}/unique_keys/{index}", dataset, "dropped",
                   columns=unique_key, reason="unsupported_composite_key")
            continue
        columns.update(unique_key)
    return columns


# ---------------------------------------------------------------------------
# Fields -> columns
# ---------------------------------------------------------------------------


def _convert_field(field, dataset_scope, resolve_column, source_path, dataset_name):
    name = field["name"]
    scope = f"{dataset_scope} field '{name}'"
    stash = read_stash(field)
    _warn_foreign_extensions(scope, field, source_path)
    dropped_properties = warn_unsupported(scope, field, OSSIE_UNSUPPORTED, "Power BI", _DROPPED)

    column = {"name": name}
    expressions = dialect_expressions(field.get("expression"))
    placeholder = False
    metadata_properties = None

    source_column = _source_column(expressions, name, stash)
    if source_column is not None:
        column["sourceColumn"] = source_column
    else:
        dialect, expression = _preferred_expression(expressions)
        if dialect != DIALECT_DAX:
            column["type"] = "calculated"
            dax, reason = sql_to_dax.translate_concatenation(
                expression,
                dialect,
                lambda column_name: resolve_column(column_name.casefold()),
            )
            if dax is None:
                _untranslatable(scope, "calculated column", dialect, reason)
                column["expression"] = "BLANK()"
                placeholder = True
            else:
                column["expression"] = dax
            _apply_expression_annotations(column, dialect, expression)
            metadata_properties = [EXPRESSION_DIALECT_ANNOTATION, EXPRESSION_ANNOTATION]
        else:
            column["type"] = "calculated"
            column["expression"] = _tmsl_text(expression)

    datatype = _column_datatype(field, stash, scope)
    if datatype:
        column["dataType"] = datatype
    elif field.get("datatype"):
        dropped_properties.append("datatype")
    if field.get("description"):
        column["description"] = field["description"]
    logical_type = field.get("datatype")
    if "formatString" not in stash and logical_type != underlying_datetime_type(stash):
        if logical_type == "Date":
            column["formatString"] = DATE_ONLY_FORMAT
        elif logical_type == "Time":
            column["formatString"] = TIME_ONLY_FORMAT

    # Whatever the import could not represent, including a `dataType` the portable
    # vocabulary could not reproduce. `setdefault` so a preserved value -- notably a
    # stale `type` -- can never contradict what the current expression implies.
    for key, value in stash.items():
        if key not in _COLUMN_CONTROL_KEYS:
            column.setdefault(key, value)
    _apply_underlying_datetime_type(column, logical_type)
    apply_extended_metadata(column, field, include_aggregation=True, scope=scope)
    _apply_ai_context(column, field.get("ai_context"))
    record(
        "field", source_path, field, "placeholder" if placeholder else "translated",
        target_name=column["name"], target_dataset=dataset_name,
        reason="unsupported_expression" if placeholder else None,
        vendor="POWER_BI" if metadata_properties else None,
        metadata_properties=metadata_properties, dropped_properties=dropped_properties or None,
    )
    return column


def _dataset_column_index(dataset):
    """Map unqualified and dataset-qualified SQL aliases to unique model columns."""
    seen = {}
    table = dataset["name"]
    for field in dataset.get("fields") or []:
        if not isinstance(field, dict) or not field.get("name"):
            continue
        target = (table, field["name"])
        aliases = {field["name"]}
        expressions = dialect_expressions(field.get("expression"))
        if expressions:
            dialect, expression = _preferred_expression(expressions)
            if dialect != DIALECT_DAX:
                candidate = sql_identifier_name(expression, dialect)
                if candidate is not None:
                    aliases.add(candidate)
        for alias in aliases:
            for key in (alias, f"{table}.{alias}"):
                seen.setdefault(key.casefold(), set()).add(target)
    return {key: next(iter(matches)) for key, matches in seen.items() if len(matches) == 1}


def _column_datatype(field, stash, scope):
    """Resolve a column's TMSL ``dataType``, preferring the core document.

    The import stashes the original TMSL type whenever the portable vocabulary cannot
    reproduce it -- ``binary``, ``variant``, ``automatic``, ``unknown``. That value is
    only replayed while the portable type still agrees with it; once someone edits the
    Apache Ossie ``datatype``, the edit wins and the stashed type is stale.
    """
    datatype = field.get("datatype")
    if datatype == "Time" and underlying_datetime_type(stash) == "Time":
        # The model already stores Power BI's date part; re-export loses nothing new.
        return OSSIE_TO_TMSL_DATATYPE[datatype]
    stashed = stash.get("dataType")
    if stashed is not None and TMSL_TO_OSSIE_DATATYPE.get(stashed) == datatype:
        return stashed
    return _map_datatype(datatype, scope)


def _source_column(expressions, name, stash):
    """Resolve a plain field expression to a TMSL ``sourceColumn``, or None.

    A ``sourceColumn`` names a column in the table's source query, so a plain column
    reference carries across directly. A computed SQL expression has no such equivalent
    and is not rewritten into DAX.
    """
    if not expressions:
        # No expression at all: the field name is the column name by definition.
        return name

    dialect, expression = _preferred_expression(expressions)
    if dialect == DIALECT_DAX:
        return None
    stashed = stash.get("sourceColumn")
    if (
        dialect in DOUBLE_QUOTED_IDENTIFIER_DIALECTS
        and isinstance(stashed, str)
        and stashed
        and (stashed == expression or sql_identifier(stashed) == expression.strip())
    ):
        # A preserved source column the source query exposes under a name that is not a
        # bare SQL identifier, still unedited. Restrict stash matching to double-quoted
        # SQL dialects so string literals in other dialects cannot replay an old stash,
        # while accepting both current quoted and legacy unquoted imports.
        return stashed

    return sql_identifier_name(expression, dialect)


def _preferred_expression(expressions):
    # DAX is native. The portable `sql` form is the spec's primary form, so it comes
    # next, ahead of an ANSI_SQL entry that may be a stale copy; it reads as
    # OSSIE_SQL_2026.
    if DIALECT_DAX in expressions:
        return DIALECT_DAX, expressions[DIALECT_DAX]
    if PORTABLE_SQL in expressions:
        return DIALECT_OSSIE_SQL, expressions[PORTABLE_SQL]
    for dialect in (DIALECT_ANSI, DIALECT_OSSIE_SQL):
        if dialect in expressions:
            return dialect, expressions[dialect]
    dialect = next(
        (name for name in sorted(expressions) if name in sql_to_dax.READABLE_DIALECTS),
        None,
    )
    if dialect is None:
        dialect = sorted(expressions)[0]
    return dialect, expressions[dialect]


def _map_datatype(datatype, scope):
    if not datatype:
        return None
    if datatype == "Opaque":
        warn(scope, "'Opaque' has no Power BI equivalent; data type left unspecified")
        return None
    tmsl_type = OSSIE_TO_TMSL_DATATYPE.get(datatype)
    if tmsl_type is None:
        warn(scope, f"unrecognized Apache Ossie data type '{datatype}'; left unspecified")
        return None
    if datatype in _LOSSY_DATATYPE:
        warn(scope, _LOSSY_DATATYPE[datatype])
    return tmsl_type


# ---------------------------------------------------------------------------
# Metrics -> measures
# ---------------------------------------------------------------------------


def _column_index(tables, home_table=None):
    """Map SQL-visible column references to Power BI ``(table, column)`` pairs.

    A name that occurs in more than one table is deliberately dropped: DAX must name
    the table, and guessing which one a metric meant would be exactly the kind of
    plausible-but-wrong output this converter refuses to produce.

    When ``home_table`` is set, unqualified names and ``source.column`` resolve against
    that table (dataset-scoped metric binding).
    """
    seen = {}
    home_aliases = {}
    for table in tables:
        for column in table.get("columns") or []:
            target = (table["name"], column["name"])
            # A metric's SQL names the physical column, which TMSL carries as
            # `sourceColumn`; DAX addresses the same column by its model `name`.
            for key in {column.get("sourceColumn"), column["name"]}:
                if not key:
                    continue
                folded = key.casefold()
                seen.setdefault(folded, set()).add(target)
                qualified = f"{table['name']}.{key}".casefold()
                seen.setdefault(qualified, set()).add(target)
                if home_table is not None and table["name"] == home_table:
                    home_aliases[folded] = target
                    home_aliases[f"source.{key}".casefold()] = target
    index = {key: next(iter(hits)) for key, hits in seen.items() if len(hits) == 1}
    index.update(home_aliases)
    return index


def _translate_metric_expression(expression, dialect, tables, scope, home_table=None):
    """Translate a metric's SQL to DAX, or report why it could not be and return None."""
    index = _column_index(tables, home_table=home_table)

    def resolve_table():
        if home_table is not None:
            return home_table
        return tables[0]["name"] if len(tables) == 1 else None

    dax, reason = sql_to_dax.translate(
        expression,
        dialect,
        lambda name: index.get(name.casefold()),
        resolve_table,
    )
    if dax is None:
        _untranslatable(scope, "measure", dialect, reason)
    return dax


def _apply_dataset_metrics(tables, datasets, seen_measures):
    """Export ``datasets[].metrics`` as measures on each declaring dataset's table."""
    for index, dataset in enumerate(datasets):
        if not isinstance(dataset, dict) or not dataset.get("name"):
            continue
        metrics = dataset.get("metrics") or []
        if not metrics:
            continue
        _apply_measures(
            tables,
            metrics,
            seen_measures=seen_measures,
            home_table=dataset["name"],
            source_path_prefix=f"/datasets/{index}/metrics",
        )


def _unique_measure_name(base, seen_measures):
    """Return ``base``, or ``base_2`` / ``base_3`` / ... free of model-wide collisions."""
    name = base
    n = 2
    while name.casefold() in seen_measures:
        name = f"{base}_{n}"
        n += 1
    return name


def _apply_measures(
    tables, metrics, *, seen_measures=None, home_table=None, source_path_prefix="/metrics"
):
    """Attach Apache Ossie metrics to their home Power BI table as measures.

    ``home_table`` places dataset-scoped metrics on that table and scopes SQL names
    to it. ``seen_measures`` tracks measure names already emitted model-wide; collisions
    are renamed ``_2``, ``_3``, ...
    """
    if seen_measures is None:
        seen_measures = {}
    by_name = {table["name"]: table for table in tables}
    for index, metric in enumerate(metrics):
        source_path = f"{source_path_prefix}/{index}"
        if not isinstance(metric, dict) or not metric.get("name"):
            record("metric", source_path, metric, "dropped", reason="invalid_metric")
            continue
        scope = f"metric '{metric['name']}'"
        stash = read_stash(metric)
        measure_name = stash.get("name", metric["name"])

        _warn_foreign_extensions(scope, metric, source_path)
        dropped_properties = warn_unsupported(
            scope, metric, OSSIE_UNSUPPORTED, "Power BI", _DROPPED
        )

        expressions = dialect_expressions(metric.get("expression"))
        if not expressions:
            warn(scope, "metric has no expression; skipped")
            record("metric", source_path, metric, "dropped", reason="missing_expression")
            continue

        if home_table is not None:
            table = by_name.get(home_table)
            if table is None:
                warn(
                    scope,
                    f"home table '{home_table}' is missing; the measure was not exported",
                )
                record(
                    "metric", source_path, metric, "dropped",
                    reason="missing_home_table", target_name=measure_name,
                )
                continue
        else:
            table = by_name.get(stash.get("table"))
            if table is None:
                table = tables[0]
                warn(
                    scope,
                    f"no home table recorded; the measure is placed on '{table['name']}'",
                )

        exported_name = _unique_measure_name(measure_name, seen_measures)
        if exported_name != measure_name:
            warn(
                scope,
                f"measure name '{measure_name}' collides with "
                f"{seen_measures[measure_name.casefold()]}; renamed to '{exported_name}'",
            )

        dialect, expression = _preferred_expression(expressions)
        placeholder = False
        if dialect == DIALECT_DAX:
            dax = _tmsl_text(expression)
        else:
            dax = _translate_metric_expression(
                expression, dialect, tables, scope, home_table=home_table
            )
            if dax is None:
                dax = "BLANK()"
                placeholder = True

        measure = {
            "name": exported_name,
            "expression": dax,
        }
        if metric.get("description"):
            measure["description"] = metric["description"]
        if metric.get("datatype") and "dataType" not in stash:
            # A Power BI measure has no writable data type: the engine infers the result
            # type from the DAX. Emitting one would be a property the model does not own.
            warn(
                scope,
                f"Power BI infers a measure's data type from its DAX expression, so "
                f"datatype '{metric['datatype']}' is not applied",
            )
            dropped_properties.append("datatype")
        for key, value in stash.items():
            if key not in _MEASURE_CONTROL_KEYS:
                measure.setdefault(key, value)
        apply_extended_metadata(
            measure, metric, include_aggregation=False, scope=scope
        )
        metadata_properties = None
        if dialect != DIALECT_DAX:
            _apply_expression_annotations(measure, dialect, expression)
            metadata_properties = [EXPRESSION_DIALECT_ANNOTATION, EXPRESSION_ANNOTATION]
        _apply_ai_context(measure, metric.get("ai_context"))
        table.setdefault("measures", []).append(measure)
        if home_table is not None:
            origin = f"dataset-scoped metric '{home_table}.{measure_name}'"
        else:
            origin = f"metric '{measure_name}'"
        seen_measures[exported_name.casefold()] = origin
        record(
            "metric", source_path, metric, "placeholder" if placeholder else "translated",
            target_name=measure["name"], target_dataset=table["name"],
            reason="unsupported_expression" if placeholder else None,
            vendor="POWER_BI" if metadata_properties else None,
            metadata_properties=metadata_properties, dropped_properties=dropped_properties or None,
        )


def _restore_excluded_measures(tables, excluded_measures):
    """Restore measures that could not become Apache Ossie metrics."""
    by_name = {table["name"]: table for table in tables}
    current = {
        measure["name"].casefold()
        for table in tables
        for measure in table.get("measures") or []
        if isinstance(measure, dict) and measure.get("name")
    }
    restorations = []
    for excluded in excluded_measures:
        if not isinstance(excluded, dict):
            continue
        home_table = excluded.get("table")
        measure = excluded.get("measure")
        measure_name = measure.get("name") if isinstance(measure, dict) else None
        scope = f"excluded measure '{measure_name or '<unnamed>'}'"
        table = by_name.get(home_table)
        if table is None:
            warn(
                scope,
                f"home table '{home_table or '<unknown>'}' is missing; "
                "the measure was not restored",
            )
            continue
        if not measure_name:
            warn(scope, "the preserved measure has no name; it was not restored")
            continue
        key = measure_name.casefold()
        if key in current:
            continue
        current.add(key)
        index = excluded.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            index = None
        restorations.append((table, index, measure))

    for table, index, measure in restorations:
        measures = table.setdefault("measures", [])
        if index is None:
            measures.append(measure)
        else:
            measures.insert(index, measure)


# ---------------------------------------------------------------------------
# Relationships
# ---------------------------------------------------------------------------


def _convert_relationships(relationships, table_columns):
    """Convert the Apache Ossie relationships to TMSL.

    Also returns the relationships skipped because they name a dataset or field that is
    not in the document, each with the missing object, so :func:`_check_roles` can stop
    on one that would carry a role's filter.
    """
    converted = []
    skipped = []
    for index, relationship in enumerate(relationships):
        source_path = f"/relationships/{index}"
        if not isinstance(relationship, dict):
            record(
                "relationship", source_path, relationship, "dropped", reason="invalid_relationship",
            )
            continue
        scope = f"relationship '{relationship.get('name', '<unnamed>')}'"
        stash = read_stash(relationship)
        _warn_foreign_extensions(scope, relationship, source_path)
        dropped_properties = warn_unsupported(
            scope, relationship, OSSIE_UNSUPPORTED, "Power BI", _DROPPED
        )

        from_columns = relationship.get("from_columns") or []
        to_columns = relationship.get("to_columns") or []
        if len(from_columns) != 1 or len(to_columns) != 1:
            # A TMSL relationship joins exactly one column to one column.
            warn(
                scope,
                "Power BI relationships join a single column pair; composite "
                "relationships have no equivalent and are skipped",
            )
            record(
                "relationship", source_path, relationship, "dropped",
                reason="unsupported_column_pairs",
            )
            continue

        from_table = relationship.get("from")
        to_table = relationship.get("to")
        from_column, to_column = from_columns[0], to_columns[0]
        missing = _missing_ossie_endpoint(
            table_columns, from_table, from_column, to_table, to_column
        )
        if missing is not None:
            warn(scope, f"{missing} is not in the model; relationship skipped")
            record("relationship", source_path, relationship, "dropped", reason="missing_endpoint")
            skipped.append((_skipped_relationship(relationship, stash), missing))
            continue

        endpoints = [from_table, from_column, to_table, to_column]
        metadata_is_current = _relationship_metadata_is_current(
            relationship, stash, endpoints
        )
        unflipped = False
        if metadata_is_current and stash.get("flipped"):
            # Restore the original orientation the import normalized away.
            from_table, to_table = to_table, from_table
            from_column, to_column = to_column, from_column
            unflipped = True

        tmsl = {
            "name": _relationship_name(relationship, stash, endpoints),
            "fromTable": from_table,
            "fromColumn": from_column,
            "toTable": to_table,
            "toColumn": to_column,
        }
        portable_cardinality_applied = False
        if "cardinality" in relationship:
            portable = relationship["cardinality"]
            if not isinstance(portable, str) or portable not in _PORTABLE_CARDINALITY:
                warn(
                    scope,
                    f"invalid Ossie cardinality {portable!r}; expected "
                    "ManyToOne, OneToMany, or OneToOne",
                )
            else:
                # Cardinality is relative to the live Ossie endpoints. Restoring a
                # flipped Power BI orientation also reverses the directional constraint.
                mapped = portable
                if unflipped:
                    mapped = {
                        "ManyToOne": "OneToMany",
                        "OneToMany": "ManyToOne",
                        "OneToOne": "OneToOne",
                    }[portable]
                from_cardinality, to_cardinality = _PORTABLE_CARDINALITY[mapped]
                tmsl["fromCardinality"] = from_cardinality
                tmsl["toCardinality"] = to_cardinality
                portable_cardinality_applied = True
        guarded_metadata = (
            RELATIONSHIP_ENDPOINT_METADATA
            if "normalizedEndpoints" in stash
            else RELATIONSHIP_CARDINALITY_METADATA
        )
        for key, value in stash.items():
            if portable_cardinality_applied and key in RELATIONSHIP_CARDINALITY_METADATA:
                continue
            if key not in _RELATIONSHIP_CONTROL_KEYS and (
                metadata_is_current or key not in guarded_metadata
            ):
                tmsl.setdefault(key, value)
        _apply_ai_context(tmsl, relationship.get("ai_context"))
        converted.append(prune(tmsl))
        record(
            "relationship", source_path, relationship, "translated",
            target_name=tmsl["name"], dropped_properties=dropped_properties or None,
        )
    return converted, skipped


def _skipped_relationship(relationship, stash):
    """The filtering properties of a skipped relationship, for :func:`_check_roles`.

    The endpoints stay in Apache Ossie orientation, where ``to`` is the one side, so a
    filter flows from ``toTable`` to ``fromTable`` as in TMSL. A rename does not change
    how the relationship filters, so the stashed properties are used even though the
    endpoints they were recorded for no longer match.
    """
    skipped = {
        "name": relationship.get("name", "<unnamed>"),
        "fromTable": relationship.get("from"),
        "toTable": relationship.get("to"),
    }
    for key in ("fromCardinality", "toCardinality", "isActive", "securityFilteringBehavior"):
        if key in stash:
            skipped[key] = stash[key]
    return skipped


def _relationship_name(relationship, stash, endpoints):
    name = relationship.get("name")
    if name is None or name == _generated_relationship_name(endpoints):
        return stash.get("name", name)
    return name


def _relationship_metadata_is_current(relationship, stash, endpoints):
    if "normalizedEndpoints" in stash:
        return stash["normalizedEndpoints"] == endpoints

    # Stashes written before normalizedEndpoints was introduced can still be checked
    # against the generated Ossie relationship name. This preserves their unchanged
    # round trip while avoiding stale metadata after the common endpoint-only edit.
    return relationship.get("name") == _generated_relationship_name(endpoints)


def _generated_relationship_name(endpoints):
    return f"{endpoints[0]}_{endpoints[1]}_to_{endpoints[2]}_{endpoints[3]}"


def _missing_ossie_endpoint(table_columns, from_table, from_column, to_table, to_column):
    for table, column in ((from_table, from_column), (to_table, to_column)):
        if table not in table_columns:
            return f"table '{table}'"
        if column not in table_columns[table]:
            return f"column '{table}'[{column}]"
    return None


# ---------------------------------------------------------------------------
# Stashed references
# ---------------------------------------------------------------------------


def _drop_stale_references(model, skipped_relationships=()):
    """Remove replayed Power BI objects that name an object no longer in the model.

    Perspectives, roles, hierarchies and the other objects Apache Ossie cannot represent
    are replayed from the stash as the import saw them. After an edit to the Ossie
    document that deletes or renames a metric, field or dataset, they can name an object
    that is gone; TOM rejects such a model, and a TMDL folder written from it cannot be
    read back. Each such reference is removed, as Power BI Desktop removes it when the
    object is deleted there, and reported. Role permissions, and relationships that
    carry a role's filter, are the exception: see :func:`_check_roles`, which also
    checks the Apache Ossie relationships ``_convert_relationships`` skipped
    (``skipped_relationships``, pairs of a relationship and the object it is missing).
    DAX is not parsed, so a role filter or a measure that mentions a deleted object is
    left as it is.

    The stash payloads are detached copies (see ``read_stash``), so they are edited in
    place. Power BI resolves names case-insensitively, and so does this check.
    """
    tables = [t for t in model["tables"] if isinstance(t, dict) and t.get("name")]
    columns = {_key(t["name"]): _names(t.get("columns")) for t in tables}
    measures = {_key(t["name"]): _names(t.get("measures")) for t in tables}
    checked_relationships = [
        (r, _missing_endpoint(r, columns)) for r in _dicts(model.get("relationships"))
    ]
    checked_relationships.extend(skipped_relationships)
    _check_roles(_dicts(model.get("roles")), checked_relationships, columns)

    for table in tables:
        _drop_stale_sort_by_columns(table, columns[_key(table["name"])])
        _drop_stale_levels(table, columns[_key(table["name"])])
    hierarchies = {
        _key(t["name"]): {
            _key(h.get("name")): _names(h.get("levels"))
            for h in t.get("hierarchies") or []
            if isinstance(h, dict)
        }
        for t in tables
    }

    relationships = [
        r
        for r in model.get("relationships") or []
        if not isinstance(r, dict) or not _stale_relationship(r, columns)
    ]
    if relationships:
        model["relationships"] = relationships
    else:
        model.pop("relationships", None)
    relationship_names = _names(relationships)

    for table in tables:
        _drop_stale_variations(table, relationship_names, hierarchies)
    for perspective in _dicts(model.get("perspectives")):
        _drop_stale_perspective_members(perspective, columns, measures, hierarchies)
    for culture in _dicts(model.get("cultures")):
        _drop_stale_translations(culture, columns, measures, hierarchies)


def _key(name):
    return name.casefold() if isinstance(name, str) else name


def _names(objects):
    return {_key(o.get("name")) for o in _dicts(objects)}


def _dicts(objects):
    return [o for o in objects or [] if isinstance(o, dict)]


def _kept(owner, key, is_current):
    """Keep only the entries of ``owner[key]`` that ``is_current`` accepts."""
    if isinstance(owner.get(key), list):
        owner[key] = [o for o in owner[key] if not isinstance(o, dict) or is_current(o)]


def _drop_stale_sort_by_columns(table, own_columns):
    for column in _dicts(table.get("columns")):
        sort_by = column.get("sortByColumn")
        if sort_by is not None and _key(sort_by) not in own_columns:
            warn(
                f"table '{table['name']}' column '{column.get('name')}'",
                f"sort-by column '{sort_by}' is not in the model; sortByColumn removed",
            )
            del column["sortByColumn"]


def _drop_stale_levels(table, own_columns):
    def level_is_current(level, scope):
        column = level.get("column")
        if column is None or _key(column) in own_columns:
            return True
        warn(
            scope,
            f"column '{column}' is not in the model; level '{level.get('name')}' removed",
        )
        return False

    def hierarchy_is_current(hierarchy):
        scope = f"table '{table['name']}' hierarchy '{hierarchy.get('name')}'"
        if not hierarchy.get("levels"):
            return True
        _kept(hierarchy, "levels", lambda level: level_is_current(level, scope))
        if hierarchy["levels"]:
            return True
        # Power BI Desktop removes a hierarchy with its last level.
        warn(scope, "no level is left; hierarchy removed")
        return False

    _kept(table, "hierarchies", hierarchy_is_current)


def _stale_relationship(relationship, columns):
    """Report and return True when a relationship names a missing table or column."""
    missing = _missing_endpoint(relationship, columns)
    if missing is None:
        return False
    warn(
        f"relationship '{relationship.get('name', '<unnamed>')}'",
        f"{missing} is not in the model; relationship removed",
    )
    return True


def _missing_endpoint(relationship, columns):
    """Describe the first table or column a relationship names that is not in the model."""
    for side in ("from", "to"):
        table = relationship.get(f"{side}Table")
        column = relationship.get(f"{side}Column")
        if table is None:
            continue
        if _key(table) not in columns:
            return f"table '{table}'"
        if column is not None and _key(column) not in columns[_key(table)]:
            return f"column '{table}'[{column}]"
    return None


def _drop_stale_variations(table, relationship_names, hierarchies):
    for column in _dicts(table.get("columns")):

        def variation_is_current(variation, column=column):
            scope = (
                f"table '{table['name']}' column '{column.get('name')}' "
                f"variation '{variation.get('name')}'"
            )
            relationship = variation.get("relationship")
            if relationship is not None and _key(relationship) not in relationship_names:
                warn(
                    scope,
                    f"relationship '{relationship}' is not in the model; variation removed",
                )
                return False
            default = variation.get("defaultHierarchy")
            if isinstance(default, dict) and _key(default.get("hierarchy")) not in (
                hierarchies.get(_key(default.get("table"))) or {}
            ):
                # The default hierarchy is optional; the variation still works without it.
                warn(
                    scope,
                    f"hierarchy '{default.get('table')}'[{default.get('hierarchy')}] is "
                    "not in the model; default hierarchy removed",
                )
                del variation["defaultHierarchy"]
            return True

        had_variations = bool(column.get("variations"))
        _kept(column, "variations", variation_is_current)
        if had_variations and column["variations"] == []:
            del column["variations"]


def _drop_stale_perspective_members(perspective, columns, measures, hierarchies):
    scope = f"perspective '{perspective.get('name')}'"
    action = "removed from the perspective"
    _kept(
        perspective,
        "tables",
        lambda entry: _table_entry_is_current(
            entry, scope, action, columns, measures, hierarchies
        ),
    )


def _check_roles(roles, relationships, columns):
    """Stop on a stale reference that a role's restriction depends on.

    A role permission that names a table or column no longer in the model, and a stale
    active relationship that carries a role's row filter to another table, are security,
    and a rename cannot be told apart from a deletion here. Removing the permission of a
    renamed column would show it to the role; removing that of a renamed table, or a
    relationship whose column was renamed, would lift the role's row filter from a table,
    while whoever edited the document cannot see the roles. So, unlike the other stale
    references, these stop the export; all of them are named at once, so they can be
    fixed in one pass.
    """
    stale = _stale_permissions(roles, columns) + _stale_filter_relationships(
        roles, relationships, columns
    )
    if stale:
        raise ConversionError(
            "; ".join(stale)
            + ". A role permission, or a relationship that carries a role's filter, is "
            "not removed, because the object it names may have been renamed rather than "
            "deleted, and removing it would lift the role's restriction. Rename or remove "
            "it, then export again: role permissions are in the roles, and relationships "
            "kept aside on import in the excludedRelationships, of the model's POWER_BI "
            "nonportable_extensions; other relationships are in the document's "
            "relationships."
        )


def _stale_permissions(roles, columns):
    stale = []
    for role in roles:
        prefix = f"role '{role.get('name')}' has a"
        for permission in _dicts(role.get("tablePermissions")):
            table = permission.get("name")
            if _key(table) not in columns:
                stale.append(f"{prefix} table permission on '{table}', which is not in the model")
                continue
            stale.extend(
                f"{prefix} column permission on '{table}'[{column.get('name')}], which is "
                "not in the model"
                for column in _dicts(permission.get("columnPermissions"))
                if _key(column.get("name")) not in columns[_key(table)]
            )
    return stale


def _stale_filter_relationships(roles, relationships, columns):
    """Name each stale relationship that carries a role's row filter to another table.

    A role's filter reaches every table that active relationships filter from a table
    the role filters: from the one side to the many side (from ``toTable`` to
    ``fromTable``, as for a many-to-many relationship), and both ways for a one-to-one
    relationship or one that filters security both ways. Stale relationships are
    followed too, so every one on the way is named. Inactive relationships carry no
    filter, so they are removed as other stale references are.

    ``relationships`` are pairs of a TMSL-shaped relationship and the table or column it
    names that is not in the model, or None.
    """
    directions = []
    for relationship, missing in relationships:
        if relationship.get("isActive", True) is False:
            continue
        from_table = relationship.get("fromTable")
        to_table = relationship.get("toTable")
        if from_table is None or to_table is None:
            continue
        directions.append((to_table, from_table, relationship, missing))
        if _filters_security_both_ways(relationship):
            directions.append((from_table, to_table, relationship, missing))

    stale = []
    for role in roles:
        filtered = [
            permission.get("name")
            for permission in _dicts(role.get("tablePermissions"))
            if permission.get("filterExpression") and _key(permission.get("name")) in columns
        ]
        reached = {_key(table) for table in filtered}
        named = set()
        while filtered:
            table = filtered.pop(0)
            for source, target, relationship, missing in directions:
                if _key(source) != _key(table):
                    continue
                if missing is not None and id(relationship) not in named:
                    named.add(id(relationship))
                    stale.append(
                        f"relationship '{relationship.get('name', '<unnamed>')}' carries "
                        f"the filter of role '{role.get('name')}' from '{source}' to "
                        f"'{target}', and {missing} is not in the model"
                    )
                if _key(target) not in reached:
                    reached.add(_key(target))
                    filtered.append(target)
    return stale


def _filters_security_both_ways(relationship):
    one_to_one = (
        relationship.get("fromCardinality", "many") == "one"
        and relationship.get("toCardinality", "one") == "one"
    )
    return one_to_one or relationship.get("securityFilteringBehavior") == "bothDirections"


def _drop_stale_translations(culture, columns, measures, hierarchies):
    translations = culture.get("translations")
    translated_model = translations.get("model") if isinstance(translations, dict) else None
    if not isinstance(translated_model, dict):
        return
    scope = f"culture '{culture.get('name')}'"
    action = "translation removed"
    _kept(
        translated_model,
        "tables",
        lambda entry: _table_entry_is_current(
            entry, scope, action, columns, measures, hierarchies, levels=True
        ),
    )


def _table_entry_is_current(
    entry, scope, action, columns, measures, hierarchies, levels=False
):
    """Check a perspective or translation entry for a table, and prune its members."""
    table = entry.get("name")
    if _key(table) not in columns:
        warn(scope, f"table '{table}' is not in the model; {action}")
        return False
    for key, kind, existing in (
        ("columns", "column", columns[_key(table)]),
        ("measures", "measure", measures[_key(table)]),
        ("hierarchies", "hierarchy", hierarchies[_key(table)]),
    ):
        _kept(
            entry,
            key,
            lambda member, kind=kind, existing=existing: _member_is_current(
                member, kind, table, existing, scope, action
            ),
        )
    if levels:
        for hierarchy in _dicts(entry.get("hierarchies")):
            existing = hierarchies[_key(table)][_key(hierarchy.get("name"))]
            _kept(
                hierarchy,
                "levels",
                lambda level, hierarchy=hierarchy, existing=existing: _level_is_current(
                    level, table, hierarchy.get("name"), existing, scope, action
                ),
            )
    return True


def _member_is_current(member, kind, table, existing, scope, action):
    name = member.get("name")
    if _key(name) in existing:
        return True
    warn(scope, f"{kind} '{table}'[{name}] is not in the model; {action}")
    return False


def _level_is_current(level, table, hierarchy, existing, scope, action):
    name = level.get("name")
    if _key(name) in existing:
        return True
    warn(
        scope,
        f"level '{name}' of hierarchy '{table}'[{hierarchy}] is not in the model; {action}",
    )
    return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _apply_underlying_datetime_type(column, datatype):
    original = underlying_datetime_type(column)
    if datatype == "Time" or (datatype == "Date" and original == "Time"):
        _set_annotation(column, UNDERLYING_DATETIME_TYPE_ANNOTATION, datatype)
    elif original and datatype and original != datatype:
        # An edit to the portable type takes precedence over the imported annotation.
        remaining = [
            entry
            for entry in column["annotations"]
            if not isinstance(entry, dict)
            or entry.get("name") != UNDERLYING_DATETIME_TYPE_ANNOTATION
        ]
        if remaining:
            column["annotations"] = remaining
        else:
            del column["annotations"]
    # Import treats a date-only format as Date when no annotation says otherwise.
    # After an edit to DateTime or DateTimeTz that annotation is gone, so the
    # leftover format would reimport as Date and undo the edit. Drop it. A format
    # that still matches Date, or that an annotation still overrides, stays.
    if (
        datatype in ("DateTime", "DateTimeTz")
        and not underlying_datetime_type(column)
        and is_date_only_format(column.get("formatString"))
    ):
        del column["formatString"]


def _apply_ai_context(target, ai_context):
    if ai_context is None:
        return
    value = (
        ai_context
        if isinstance(ai_context, str)
        else json.dumps(ai_context, ensure_ascii=False, sort_keys=True)
    )
    _set_annotation(target, AI_CONTEXT_ANNOTATION, value)


def _apply_expression_annotations(target, dialect, expression):
    _set_annotation(target, EXPRESSION_DIALECT_ANNOTATION, dialect)
    _set_annotation(target, EXPRESSION_ANNOTATION, expression)


def _set_annotation(target, name, value):
    annotations = target.setdefault("annotations", [])
    for annotation in annotations:
        if isinstance(annotation, dict) and annotation.get("name") == name:
            annotation["value"] = str(value)
            return
    annotations.append({"name": name, "value": str(value)})


def _tmsl_text(value):
    """Serialize a string the way Power BI writes multi-line TMSL properties.

    TMSL accepts either a plain string or an array of lines; Power BI emits an array
    whenever the value spans multiple lines. Matching that keeps generated files
    diffable against ones written by Power BI itself.
    """
    if "\n" not in value:
        return value
    return value.replace("\r\n", "\n").split("\n")


def _warn_foreign_extensions(scope, obj, source_path=""):
    record_dropped_extensions(obj, source_path)
    for ext in foreign_vendor_extensions(obj):
        vendor = ext.get("vendor_name") or "<unknown>"
        warn(
            scope,
            f"foreign nonportable_extensions for vendor '{vendor}' "
            "have no Power BI equivalent and are dropped",
        )


__all__ = ["convert_ossie_to_semantic_model", "ConversionError"]
