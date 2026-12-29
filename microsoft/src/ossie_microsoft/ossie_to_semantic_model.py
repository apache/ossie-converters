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
than approximated.

Power BI evaluates DAX. An expression that cannot be translated is emitted as
``BLANK()`` so its calculated column or measure remains in the model, while its original
dialect and expression are stored as annotations on that object.

The ``source`` argument configures generated Direct Lake partitions. Per-dataset
``source_bindings`` generate Snowflake Import partitions instead. A dataset ``source`` is a
string, or a ``kind: table`` object with one to three name parts, which maps to the same
partition as the equivalent dotted string. Any other shape is refused.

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
    opaque_expression,
    prune,
    read_stash,
    set_annotation,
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
_MEASURE_CONTROL_KEYS = frozenset({"table", "name", "tableIndex"})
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


# Why an OSSIE_SQL_2026 entry is not translated: it is opaque, so the converter keeps its
# text as metadata instead of reading it (apache/ossie#868, apache/ossie#872).
OPAQUE_REASON = (
    "an OSSIE_SQL_2026 entry in nonportable_dialects is opaque; only the top-level sql "
    "is read"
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
    positions = {}
    _apply_dataset_metrics(tables, datasets, seen_measures, positions)
    _apply_measures(
        tables, semantic_model.get("metrics") or [], seen_measures=seen_measures,
        positions=positions,
    )
    _restore_measure_order(tables, positions)
    _restore_excluded_measures(tables, stash.get("excludedMeasures") or [])

    relationships = _convert_relationships(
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
    # A source that is neither a string nor a valid `kind: table` object is refused even when a
    # binding or preserved partitions would replace it, so a malformed source is never ignored.
    source = dataset.get("source")
    if not (source is None or isinstance(source, str) or _structured_source_parts(source)):
        raise ConversionError(
            f"Dataset {name!r} has an unsupported source for Power BI export: use a string, "
            "or kind: table with an identifier of one to three names"
        )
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


def _structured_source_parts(source):
    """Return the name parts of a valid ``kind: table`` source, or None.

    Each part is one name as stored, so a dot or a delimiter inside a part is literal and
    nothing is split again. Direct Lake holds at most a schema and an entity, so a longer
    identifier has no partition; the caller refuses it instead of emitting it as a query.
    """
    if not isinstance(source, dict) or set(source) != {"kind", "identifier"}:
        return None
    if source["kind"] != "table":
        return None
    parts = source["identifier"]
    if not isinstance(parts, list) or not 1 <= len(parts) <= 3:
        return None
    if not all(isinstance(part, str) and part.strip() for part in parts):
        return None
    return list(parts)


def _convert_partition(table_name, source):
    if isinstance(source, dict):
        parts = _structured_source_parts(source)
    else:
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
    # Only an opaque OSSIE_SQL_2026 entry: it has no readable form, so it must not fall
    # through to a plain column named after the field.
    opaque = None if expressions else opaque_expression(field.get("expression"))
    placeholder = False
    metadata_properties = None

    source_column = None if opaque is not None else _source_column(expressions, name, stash)
    if source_column is not None:
        column["sourceColumn"] = source_column
    elif opaque is not None:
        column["type"] = "calculated"
        column["expression"] = "BLANK()"
        placeholder = True
        _untranslatable(scope, "calculated column", DIALECT_OSSIE_SQL, OPAQUE_REASON)
        _apply_expression_annotations(column, DIALECT_OSSIE_SQL, opaque)
        metadata_properties = [EXPRESSION_DIALECT_ANNOTATION, EXPRESSION_ANNOTATION]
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
        # while accepting both quoted and unquoted imports from older versions.
        return stashed

    return sql_identifier_name(expression, dialect)


def _preferred_expression(expressions):
    # DAX is native, so a DAX entry is the one form Power BI evaluates without
    # translation. The portable top-level `sql` is the spec's primary form, so it comes
    # next, ahead of an ANSI_SQL entry that may be a stale copy; it reads as
    # OSSIE_SQL_2026. An OSSIE_SQL_2026 entry is opaque (apache/ossie#868) and is not in
    # `expressions` at all (see dialect_expressions).
    if DIALECT_DAX in expressions:
        return DIALECT_DAX, expressions[DIALECT_DAX]
    if PORTABLE_SQL in expressions:
        return DIALECT_OSSIE_SQL, expressions[PORTABLE_SQL]
    if DIALECT_ANSI in expressions:
        return DIALECT_ANSI, expressions[DIALECT_ANSI]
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


def _apply_dataset_metrics(tables, datasets, seen_measures, positions):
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
            positions=positions,
        )


def _restore_measure_order(tables, positions):
    """Put each table's measures back in the order they had in Power BI.

    Dataset-scoped metrics are attached before model-level ones, so a table's measures
    come out grouped by that pass. ``positions`` maps each exported measure to its index
    in the source table. Measures with a position take the slots they already occupy, in
    source order; the others (verbatim measures of excluded tables, restored later) keep
    theirs.
    """
    for table in tables:
        measures = table.get("measures") or []
        slots = [slot for slot, measure in enumerate(measures) if id(measure) in positions]
        ordered = sorted((measures[slot] for slot in slots), key=lambda m: positions[id(m)])
        for slot, measure in zip(slots, ordered, strict=True):
            measures[slot] = measure


def _unique_measure_name(base, seen_measures):
    """Return ``base``, or ``base_2`` / ``base_3`` / ... free of model-wide collisions."""
    name = base
    n = 2
    while name.casefold() in seen_measures:
        name = f"{base}_{n}"
        n += 1
    return name


def _apply_measures(
    tables, metrics, *, positions, seen_measures=None, home_table=None,
    source_path_prefix="/metrics",
):
    """Attach Apache Ossie metrics to their home Power BI table as measures.

    ``home_table`` places dataset-scoped metrics on that table and scopes SQL names
    to it. ``seen_measures`` tracks measure names already emitted model-wide; collisions
    are renamed ``_2``, ``_3``, ... ``positions`` records the source index of each
    measure that has one (see ``_restore_measure_order``).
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
        opaque = None if expressions else opaque_expression(metric.get("expression"))
        if not expressions and opaque is None:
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

        placeholder = False
        if opaque is not None:
            dialect, expression = DIALECT_OSSIE_SQL, opaque
            _untranslatable(scope, "measure", dialect, OPAQUE_REASON)
            dax, placeholder = "BLANK()", True
        else:
            dialect, expression = _preferred_expression(expressions)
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
        table_index = stash.get("tableIndex")
        if isinstance(table_index, int) and table_index >= 0:
            positions[id(measure)] = table_index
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
    converted = []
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
        if not _endpoints_exist(scope, table_columns, from_table, from_column,
                                to_table, to_column):
            record("relationship", source_path, relationship, "dropped", reason="missing_endpoint")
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
                stashed_cardinality = (
                    str(stash.get("fromCardinality", "many")).lower(),
                    str(stash.get("toCardinality", "one")).lower(),
                )
                # A current stash that already means the same pair is replayed as
                # written (spelling, omitted defaults), so an unedited round trip
                # reproduces the source TMSL exactly.
                if not (
                    metadata_is_current
                    and any(key in stash for key in RELATIONSHIP_CARDINALITY_METADATA)
                    and stashed_cardinality == (from_cardinality, to_cardinality)
                ):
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
        if (
            portable_cardinality_applied
            and tmsl["fromCardinality"] == tmsl["toCardinality"] == "one"
        ):
            # Power BI documents one-to-one relationships as always filtering in both
            # directions, while TMSL's default crossFilteringBehavior is oneDirection.
            tmsl.setdefault("crossFilteringBehavior", "bothDirections")
        _apply_ai_context(tmsl, relationship.get("ai_context"))
        converted.append(prune(tmsl))
        record(
            "relationship", source_path, relationship, "translated",
            target_name=tmsl["name"], dropped_properties=dropped_properties or None,
        )
    return converted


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


def _endpoints_exist(scope, table_columns, from_table, from_column, to_table, to_column):
    for table, column in ((from_table, from_column), (to_table, to_column)):
        if table not in table_columns:
            warn(scope, f"table '{table}' is not in the model; relationship skipped")
            return False
        if column not in table_columns[table]:
            warn(
                scope,
                f"column '{table}'[{column}] is not in the model; relationship skipped",
            )
            return False
    return True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _apply_underlying_datetime_type(column, datatype):
    original = underlying_datetime_type(column)
    if datatype == "Time" or (datatype == "Date" and original == "Time"):
        set_annotation(column, UNDERLYING_DATETIME_TYPE_ANNOTATION, datatype)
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
    set_annotation(target, AI_CONTEXT_ANNOTATION, value)


def _apply_expression_annotations(target, dialect, expression):
    set_annotation(target, EXPRESSION_DIALECT_ANNOTATION, dialect)
    set_annotation(target, EXPRESSION_ANNOTATION, expression)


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
