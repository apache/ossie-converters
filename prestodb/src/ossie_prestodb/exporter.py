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

"""Render supported table projections, without connecting to PrestoDB."""

import re
from dataclasses import dataclass

import sqlglot
from ossie.models import OssieExpression, OssieSemanticModel
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

# A source is a table name, never a FROM clause. Quoted parts may contain dots
# and doubled quotes. Bind shorter names before generating the view definition.
PART = r'(?:[A-Za-z_][A-Za-z_0-9]*|"(?:[^"]|"")+"|`(?:[^`]|``)+`)'
TABLE = re.compile(rf"{PART}(?:\s*\.\s*{PART}){{0,2}}")
ROW_NODES = (
    exp.Column,
    exp.Identifier,
    exp.Literal,
    exp.Null,
    exp.Boolean,
    exp.Paren,
    exp.Neg,
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Coalesce,
    exp.Upper,
    exp.DPipe,
)


@dataclass(frozen=True)
class Export:
    ddl: str
    diagnostics: tuple[str, ...]


def quote(name: str) -> str:
    if not name.strip() or any(ord(char) < 32 for char in name):
        raise ValueError(f"invalid identifier {name!r}")
    return '"' + name.replace('"', '""') + '"'


def model_name(name: str) -> str:
    if name.startswith('"'):
        if not re.fullmatch(r'"(?:[^"]|"")+"', name):
            raise ValueError(f"invalid delimited identifier {name!r}")
        return name[1:-1].replace('""', '"')
    return name


def source_name(source: str, catalog: str, schema: str) -> tuple[str, ...]:
    source = source.strip()
    if not TABLE.fullmatch(source):
        raise ValueError(f"expected a one- to three-part table name, got {source!r}")
    # Some shared vendor fixtures delimit physical source parts with backticks.
    parts = tuple(
        part[1:-1].replace("``", "`") if part.startswith("`") else model_name(part)
        for part in re.findall(PART, source)
    )
    return (catalog, schema)[: 3 - len(parts)] + parts


def portable_sql(expression: OssieExpression) -> tuple[str, str]:
    dialect, sql = "OSSIE_SQL_2026", expression.sql
    if sql is None:
        for dialect in ("OSSIE_SQL_2026", "ANSI_SQL"):
            alternatives = [
                item.expression
                for item in expression.nonportable_dialects or ()
                if item.dialect.upper() == dialect
            ]
            if len(alternatives) > 1:
                raise ValueError(f"expected portable sql or one unambiguous {dialect} expression")
            if alternatives:
                sql = alternatives[0]
                break
        else:
            raise ValueError("expected portable sql or a tagged OSSIE_SQL_2026 or ANSI_SQL expression")

    return sql, dialect


def row_sql(expression: OssieExpression) -> tuple[str, str]:
    sql, dialect = portable_sql(expression)
    # Only the common scalar subset below is accepted. Parsing in the target
    # dialect keeps ANSI string/identifier quoting and Presto's || semantics.
    expressions = sqlglot.parse(sql, read="presto")
    if len(expressions) != 1 or expressions[0] is None:
        raise ValueError("expected a single row expression")
    tree = expressions[0]
    for node in tree.walk():
        if type(node) not in ROW_NODES:
            raise ValueError(f"unsupported row expression ({node.key})")
        if isinstance(node, exp.Coalesce) and not node.expressions:
            raise ValueError("COALESCE requires at least two arguments in PrestoDB")
        if isinstance(node, exp.Column) and len(node.parts) != 1:
            raise ValueError("expected an unqualified physical source column")
        if isinstance(node, exp.Identifier):
            quote(node.name)
    if not tree.find(exp.Column, exp.Literal, exp.Boolean):
        raise ValueError("an all-NULL projection has no concrete view column type")
    return tree.sql(
        dialect="presto", identify=True, comments=False, unsupported_level=ErrorLevel.RAISE
    ), dialect


def exact_decimal(expression: str, label: str, *, check_only: bool = False) -> str:
    """Let the engine bind the expression type without inventing a precision or scale."""
    actual = f"TYPEOF({expression})"
    exact = f"{actual} LIKE 'decimal(%' OR {actual} IN ('tinyint', 'smallint', 'integer', 'bigint')"
    message = exp.Literal.string(f"{label} requires an exact Decimal, got ").sql(dialect="presto")
    return f"IF({exact}, {'TRUE' if check_only else expression}, FAIL(CONCAT({message}, {actual})))"


def export_views(
    model: OssieSemanticModel,
    catalog: str,
    schema: str,
    *,
    source_catalog: str | None = None,
    source_schema: str | None = None,
    check_types: bool = False,
) -> Export:
    target_prefix = ".".join(map(quote, (catalog, schema)))
    targets = set()
    sources = set()
    statements = []
    notes = []
    for dataset in model.datasets:
        name = model_name(dataset.name)
        target = (catalog.lower(), schema.lower(), name.lower())
        if target in targets:
            raise ValueError(f"duplicate target view {name!r}")
        targets.add(target)
        try:
            parts = source_name(
                dataset.source,
                source_catalog if source_catalog is not None else catalog,
                source_schema if source_schema is not None else schema,
            )
        except ValueError as error:
            raise ValueError(f"{dataset.name}: {error}") from error
        sources.add(tuple(part.lower() for part in parts))
        source = ".".join(map(quote, parts))
        if not dataset.fields:
            raise ValueError(f"{dataset.name}: view needs at least one declared field")
        columns = []
        checks = []
        typed_columns = []
        aliases = set()
        for field in dataset.fields:
            alias = model_name(field.name)
            if alias.lower() in aliases:
                raise ValueError(f"{dataset.name}: duplicate output column {alias!r}")
            aliases.add(alias.lower())
            if alias != alias.lower():
                notes.append(f"warning: PrestoDB can expose {dataset.name}.{alias} in lowercase metadata")
            try:
                expression, dialect = row_sql(field.expression)
            except (ValueError, SqlglotError) as error:
                raise ValueError(f"{dataset.name}.{field.name}: {error}") from error
            if field.datatype == "Decimal":
                label = f"{dataset.name}.{field.name}"
                if check_types:
                    typed_columns.append(f"{expression} AS {quote(alias)}")
                    checks.append(
                        f"{exact_decimal('types.' + quote(alias), label, check_only=True)} AS {quote(alias)}"
                    )
                else:
                    expression = exact_decimal(expression, label)
            columns.append(f"  {expression} AS {quote(alias)}")
            notes.append(f"rendered {dataset.name}.{field.name} from {dialect}")
        if check_types:
            if checks:
                # The LEFT JOIN yields one typed NULL row even for an empty source.
                # LIMIT 0 lets Presto bind physical types without reading its rows.
                statements.append(
                    "SELECT "
                    + ",\n".join(checks)
                    + "\nFROM (VALUES 1) AS seed(n) LEFT JOIN "
                    + "(SELECT "
                    + ", ".join(typed_columns)
                    + f" FROM {source} LIMIT 0) AS types ON TRUE;"
                )
            continue
        projection = ",\n".join(columns)
        statements.append(
            f"CREATE VIEW {target_prefix}.{quote(name)} AS\nSELECT\n{projection}\nFROM {source};"
        )
        notes.extend(
            f"warning: omitted metric {dataset.name}.{metric.name}" for metric in dataset.metrics or ()
        )
        if dataset.primary_key:
            notes.append(f"warning: omitted primary key {dataset.name} {dataset.primary_key!r}")
        for key in dataset.unique_keys or ():
            notes.append(f"warning: omitted unique key {dataset.name} {key!r}")
    collisions = targets & sources
    if collisions:
        raise ValueError(f"target view collides with a source table: {sorted(collisions)!r}")
    notes.extend(f"warning: omitted metric {metric.name}" for metric in model.metrics or ())
    notes.extend(f"warning: omitted relationship {rel.name}" for rel in model.relationships or ())
    if check_types and not statements:
        statements.append('SELECT TRUE AS "no_declared_decimal_fields";')
    return Export("\n\n".join(statements) + "\n", tuple(notes))
