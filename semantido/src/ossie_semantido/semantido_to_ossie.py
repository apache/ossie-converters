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

"""semantido SemanticLayer -> Apache Ossie document conversion.

Builds the Ossie model through the typed ``apache-ossie`` objects, so the
output is schema-conformant by construction. Governance metadata that has
no Ossie core field (privacy levels, SQL filters, time grain, the primary
time axis) is preserved losslessly in ``nonportable_extensions`` under the
``SEMANTIDO`` vendor name, with ``data`` as a structured object.
"""

import re
from typing import List, Optional

from ossie import (
    OssieAIContextObject,
    OssieDataset,
    OssieDataType,
    OssieDialect,
    OssieDialectExpression,
    OssieDimension,
    OssieExpression,
    OssieField,
    OssieNonportableExtension,
    OssieRelationship,
    OssieSemanticModel,
)
from semantido.generators.semantic_layer import (
    Column,
    SemanticLayer,
    Table,
)

from ossie_semantido.constants import VENDOR_NAME
from ossie_semantido.converter_issues import (
    ConverterIssue,
    ConverterIssueType,
    ConverterResult,
)

# Each side is ``[qualifier. ...]table.column``; any leading qualifiers
# (schema, database) are consumed non-capturing so a schema-qualified join such
# as ``sales.orders.party_id = sales.party.id`` still yields (table, column).
_EQUALITY_RE = re.compile(r"^\s*(?:\w+\.)*(\w+)\.(\w+)\s*=\s*(?:\w+\.)*(\w+)\.(\w+)\s*$")
_AND_SPLIT_RE = re.compile(r"\s+AND\s+", re.IGNORECASE)


def _parse_join(
    join_condition: Optional[str], from_table: str
) -> Optional[tuple[list[str], list[str]]]:
    """Parse a (possibly composite) equi-join into aligned column arrays.

    Handles a single ``a.x = b.y`` as well as a composite
    ``a.x = b.x AND a.y = b.y`` (optionally parenthesized), orienting every
    pair so ``from_columns`` belongs to ``from_table`` regardless of which
    side of each equality it appeared on. Returns ``None`` if any conjunct is
    not a simple column equality or does not reference ``from_table``.
    """
    text = (join_condition or "").strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    from_columns: list[str] = []
    to_columns: list[str] = []
    for part in _AND_SPLIT_RE.split(text):
        match = _EQUALITY_RE.match(part)
        if not match:
            return None
        left_table, left_col, right_table, right_col = match.groups()
        if left_table == from_table:
            from_columns.append(left_col)
            to_columns.append(right_col)
        elif right_table == from_table:
            from_columns.append(right_col)
            to_columns.append(left_col)
        else:
            return None
    if not from_columns:
        return None
    return from_columns, to_columns

# Maps a SQL base type (as semantido reports it, e.g. ``VARCHAR``,
# ``TIMESTAMP``) to Ossie's portable logical datatype. The exact SQL string
# is still kept verbatim in the SEMANTIDO extension so a round-trip is lossless.
_OSSIE_DATATYPE_BY_SQL = {
    "VARCHAR": OssieDataType.STRING,
    "CHAR": OssieDataType.STRING,
    "TEXT": OssieDataType.STRING,
    "INTEGER": OssieDataType.INTEGER,
    "INT": OssieDataType.INTEGER,
    "BIGINT": OssieDataType.INTEGER,
    "SMALLINT": OssieDataType.INTEGER,
    "NUMERIC": OssieDataType.DECIMAL,
    "DECIMAL": OssieDataType.DECIMAL,
    "FLOAT": OssieDataType.FLOAT,
    "REAL": OssieDataType.FLOAT,
    "DOUBLE": OssieDataType.FLOAT,
    "BOOLEAN": OssieDataType.BOOLEAN,
    "BOOL": OssieDataType.BOOLEAN,
    "DATE": OssieDataType.DATE,
    "TIME": OssieDataType.TIME,
    "DATETIME": OssieDataType.DATE_TIME,
    "TIMESTAMP": OssieDataType.DATE_TIME,
}


def _ossie_datatype(data_type: Optional[str]) -> Optional[OssieDataType]:
    """Map a semantido SQL type string to a portable Ossie datatype, if known."""
    if not data_type:
        return None
    base = data_type.split("(")[0].strip().upper()
    return _OSSIE_DATATYPE_BY_SQL.get(base)


def _extension(payload: dict) -> OssieNonportableExtension:
    """Wrap semantido-specific metadata as a spec-conformant nonportable extension."""
    return OssieNonportableExtension(vendor_name=VENDOR_NAME, data=payload)


# Keep ordinary references recognizable to consumers that add a table qualifier.
# Use the same ANSI keyword set as the Wisdom importer.
_ANSI_KEYWORDS = frozenset(
    """
    ALL AND ANY ARRAY AS ASC ASYMMETRIC BETWEEN BOTH BY CASE CAST CHECK COLLATE COLUMN CONSTRAINT
    CREATE CROSS CURRENT_CATALOG CURRENT_DATE CURRENT_ROLE CURRENT_SCHEMA CURRENT_TIME
    CURRENT_TIMESTAMP CURRENT_USER DEFAULT DELETE DESC DISTINCT DROP ELSE END EXCEPT EXISTS FALSE
    FETCH FOR FOREIGN FROM FULL GRANT GROUP HAVING IN INNER INSERT INTERSECT INTO IS JOIN LATERAL
    LEADING LEFT LIKE LIMIT LOCALTIME LOCALTIMESTAMP NATURAL NOT NULL OFFSET ON ONLY OR ORDER OUTER
    PRIMARY REFERENCES RIGHT SELECT SESSION_USER SET SOME SYMMETRIC SYSTEM_USER TABLE THEN TO
    TRAILING TRUE UNION UNIQUE UPDATE USER USING VALUES WHEN WHERE WINDOW WITH
    """.split()
)


# A table reference: names that are "quoted", `quoted`, [quoted] or unquoted, with dots between.
SOURCE_NAME = r'(?:"(?:[^"]|"")+"|`(?:[^`]|``)+`|\[(?:[^\]]|\]\])+\]|[\w$#@-]+)'
_TABLE_REFERENCE = re.compile(rf"(?!(?i:select)-){SOURCE_NAME}(?:\.{SOURCE_NAME})*")


def has_quoted_names(source: str) -> bool:
    """Whether the source is a table reference with quotes around at least one name."""
    has_quotes = not set('"`[').isdisjoint(source)
    return has_quotes and _TABLE_REFERENCE.fullmatch(source) is not None


def qualified_name(table: str, schema: Optional[str]) -> str:
    return f"{schema}.{table}" if schema else table


def can_quote(table: str, schema: Optional[str]) -> bool:
    """Whether these are names for certain, and not part of a query or of other text."""
    # SQLAlchemy writes a database and schema as one dotted schema: db.sales.
    return bool(
        re.fullmatch(r"[\w$#@-]*", schema or "")
        and re.fullmatch(r"[\w$#@-]+(?:\.[\w$#@-]+)*", table)
    )


def join_source(table: str, schema: Optional[str]) -> str:
    """Write a table and its schema as an Ossie ``source``, with the quotes the names need."""
    if not can_quote(table, schema):
        return qualified_name(table, schema)
    plain = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    # A schema such as default is common, so only a table name is checked for keywords.
    if not plain.fullmatch(table) or table.upper() in _ANSI_KEYWORDS:
        table = f'"{table}"'
    if schema and not plain.fullmatch(schema):
        schema = f'"{schema}"'
    return qualified_name(table, schema)


def _column_expression(name: str) -> OssieExpression:
    if re.fullmatch(r"[a-z_][a-z0-9_]*", name) and name.upper() not in _ANSI_KEYWORDS:
        expression = name
    else:
        expression = '"' + name.replace('"', '""') + '"'
    return OssieExpression(
        nonportable_dialects=[
            OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression=expression)
        ]
    )


def _column_to_field(column: Column, sources: dict) -> OssieField:
    ai_kwargs = {}
    if column.synonyms:
        ai_kwargs["synonyms"] = tuple(column.synonyms)
    if column.sample_values:
        ai_kwargs["examples"] = tuple(str(v) for v in column.sample_values)
    if column.application_rules:
        ai_kwargs["instructions"] = " ".join(column.application_rules)

    extension_payload = {}
    if column.privacy_level is not None:
        extension_payload["privacy_level"] = column.privacy_level.value
    if column.time_grain is not None:
        extension_payload["time_grain"] = column.time_grain.value
    if column.data_type:
        extension_payload["data_type"] = column.data_type
    if column.references:
        # Name the table by its source, if semantido kept it.
        target = column.references.rpartition(".")[0]
        extension_payload["references"] = (
            sources.get(target, target) + column.references[len(target) :]
        )
    if column.concept:  # semantido v0.4.0+
        extension_payload["concept"] = column.concept
    if column.application_rules:
        # Also joined into ai_context.instructions above for Ossie-native
        # consumers; kept verbatim here so the reverse direction can
        # regenerate the authored list.
        extension_payload["application_rules"] = list(column.application_rules)

    return OssieField(
        name=column.name,
        expression=_column_expression(column.name),
        dimension=OssieDimension(is_time=True) if column.is_time_dimension else None,
        datatype=_ossie_datatype(column.data_type),
        description=column.description or None,
        ai_context=OssieAIContextObject(**ai_kwargs) if ai_kwargs else None,
        nonportable_extensions=[_extension(extension_payload)]
        if extension_payload
        else None,
    )


def _table_to_dataset(table: Table, sources: dict) -> OssieDataset:
    instructions_parts = [
        p for p in (table.business_context, table.application_context) if p
    ]

    ai_kwargs = {}
    if instructions_parts:
        ai_kwargs["instructions"] = " ".join(instructions_parts)
    if table.synonyms:
        ai_kwargs["synonyms"] = tuple(table.synonyms)

    extension_payload = {}
    if table.sql_filters:
        extension_payload["sql_filters"] = table.sql_filters
    if table.time_dimension:
        extension_payload["time_dimension"] = table.time_dimension
    if table.concept:  # semantido v0.4.0+
        extension_payload["concept"] = table.concept
    if table.unique_keys:  # semantido v0.5.0+
        extension_payload["unique_keys"] = [list(k) for k in table.unique_keys]
    # ai_context.instructions joins business + application context for
    # Ossie-native consumers; the split is preserved here, so the reverse
    # direction regenerates the authored attributes rather than merging.
    if table.business_context:
        extension_payload["business_context"] = table.business_context
    if table.application_context:
        extension_payload["application_context"] = table.application_context

    return OssieDataset(
        name=table.name,
        source=sources[qualified_name(table.name, table.schema)],
        primary_key=table.primary_key if table.primary_key else None,
        description=table.description or None,
        ai_context=OssieAIContextObject(**ai_kwargs) if ai_kwargs else None,
        fields=[_column_to_field(c, sources) for c in table.columns] or None,
        nonportable_extensions=[_extension(extension_payload)]
        if extension_payload
        else None,
    )


def _parse_reference(reference: str) -> tuple[str, str]:
    """Split a semantido column reference (``[schema.]table.column``) into
    ``(table, column)``.

    The bare table name is returned, since that is what ``_table_to_dataset``
    uses as the Ossie dataset name and therefore what a relationship's ``to``
    must name.
    """
    qualified_table, _, column = reference.rpartition(".")
    return qualified_table.split(".")[-1], column


def _foreign_key_relationships(layer: SemanticLayer) -> List[OssieRelationship]:
    """Build Ossie relationships from the model's foreign keys.

    Each foreign key becomes exactly one relationship whose ``from`` is the
    table that holds the key — the many side, as the Ossie spec requires — and
    whose ``to`` is the referenced table. A composite key stays a single
    relationship with aligned multi-column ``from_columns``/``to_columns``.

    The keys come from semantido's grouped ``table.foreign_keys`` (v0.6.0+),
    which preserves which columns belong to one constraint — so a composite key
    is not split, and two single-column keys to the same table are not merged.
    Deriving relationships from the keys, rather than from SQLAlchemy
    ``relationship()`` attributes, is what keeps the direction right and the
    set complete:

    - a ``relationship()`` pair linked by ``back_populates`` describes one join
      from both ends, and the one-to-many end reports the parent as its
      ``from`` — which on a round trip marks the parent's primary key as the
      foreign key;
    - the same pair reports the join twice;
    - a foreign key with no ``relationship()`` attribute is not reported at all.
    """
    # A declared relationship()'s description still travels with its key:
    # index descriptions by the oriented foreign key (holding table, key
    # columns, referenced table) so the many side — the end a foreign key
    # actually matches — is the one whose text is kept.
    descriptions: dict = {}
    for rel in layer.relationships:
        if not rel.description:
            continue
        parsed = _parse_join(rel.join_condition, rel.from_table)
        if parsed is None:
            continue
        from_columns, _ = parsed
        descriptions[(rel.from_table, tuple(from_columns), rel.to_table)] = (
            rel.description
        )

    # A table name can contain a dot, so look the whole name up first.
    names = {
        qualified_name(table.name, table.schema): table.name
        for table in layer.tables.values()
    }
    relationships: List[OssieRelationship] = []
    for table in layer.tables.values():
        for fk in table.foreign_keys or []:
            parsed_refs = [_parse_reference(ref) for ref in fk.references]
            # Every column of one constraint targets the same table.
            to_table = names.get(
                fk.references[0].rpartition(".")[0], parsed_refs[0][0]
            )
            to_columns = [column for _, column in parsed_refs]
            from_columns = list(fk.columns)
            description = descriptions.get(
                (table.name, tuple(from_columns), to_table)
            )
            relationships.append(
                OssieRelationship(
                    name=f"{table.name}__{to_table}__{'_'.join(from_columns)}",
                    from_dataset=table.name,
                    to=to_table,
                    from_columns=from_columns,
                    to_columns=to_columns,
                    # A foreign key is many-to-one; that is the Ossie default,
                    # so cardinality is left unset rather than written out.
                    ai_context=(
                        OssieAIContextObject(instructions=description)
                        if description
                        else None
                    ),
                )
            )
    return relationships


def semantic_layer_to_ossie(
    layer: SemanticLayer, model_name: str, description: Optional[str] = None
) -> ConverterResult[OssieSemanticModel]:
    """Convert a synced semantido SemanticLayer into an Ossie document."""
    issues: List[ConverterIssue] = []

    tables = {
        qualified_name(table.name, table.schema): table
        for table in layer.tables.values()
    }
    sources = {name: join_source(t.name, t.schema) for name, t in tables.items()}
    # Add no quotes if the names already have some, or if the next export would read
    # another table than this one, as with the dotted schema db.sales.
    if any(
        has_quoted_names(name)
        or (name.count(".") > 1 and not can_quote(table.name, table.schema))
        for name, table in tables.items()
    ):
        sources = {name: name for name in tables}
    for name, table in tables.items():
        if sources[name] != name:
            issues.append(ConverterIssue(ConverterIssueType.SOURCE_QUOTED, table.name))
    datasets = [_table_to_dataset(t, sources) for t in tables.values()]

    relationships = _foreign_key_relationships(layer)

    model_payload = {}
    if layer.application_glossary:
        model_payload["application_glossary"] = layer.application_glossary
    if layer.concept_registry is not None:  # semantido v0.4.0+
        # The registry is the meaning artifact: definitions, relations,
        # external mappings, and grain (v0.5.0). Serialized whole so a
        # round-trip regenerates the authoring code.
        model_payload["concept_registry"] = layer.concept_registry.to_dict()
    model_extensions = [_extension(model_payload)] if model_payload else None

    # An OssieSemanticModel is a single semantic model: datasets,
    # relationships, metrics, and nonportable_extensions live at the root.
    document = OssieSemanticModel(
        name=model_name,
        description=description,
        datasets=datasets,
        relationships=relationships or None,
        nonportable_extensions=model_extensions,
    )
    return ConverterResult(output=document, issues=issues)
