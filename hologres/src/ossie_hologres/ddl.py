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

"""Render one CREATE SEMANTIC VIEW statement for review and execution."""

import warnings

from .expressions import native_expression
from .native import Member, Table, View


def _quote(name: str) -> str:
    if not name or "\x00" in name:
        raise ValueError("Expected a nonempty identifier without NUL")
    return '"' + name.replace('"', '""') + '"'


def _comment(description: str | None) -> str:
    if description is None:
        return ""
    if "\x00" in description:
        raise ValueError("NUL in COMMENT")
    return " COMMENT = '" + description.replace("'", "''") + "'"


def _columns(columns) -> str:
    return "(" + ", ".join(map(_quote, columns)) + ")"


def _table(table: Table) -> str:
    source = ".".join(map(_quote, table.base_table.parts[-2:]))
    key = f" PRIMARY KEY {_columns(table.keys)}" if table.keys else ""
    return f"{_quote(table.name)} AS {source}{key}"


def _member(alias: str, member: Member, *, metric: bool) -> str:
    tree = native_expression(member.expr, alias, member.name, metric=metric)
    sql = tree.sql(dialect="postgres", identify=True, normalize=True, comments=False)
    return f"{_quote(alias)}.{_quote(member.name)} AS {sql}{_comment(member.description)}"


def render_ddl(model: dict, *, schema: str | None = None) -> str:
    """Render a native model in the current database. Never execute the SQL."""
    view = View.model_validate(model)
    databases = {t.base_table.database for t in view.tables if t.base_table.database}
    if len(databases) > 1:
        raise ValueError("Hologres cannot reference multiple databases in one view")
    name = _quote(view.name)
    if schema is not None:
        name = f"{_quote(schema)}.{name}"
    keys = {t.name: t.keys for t in view.tables}
    relationships = []
    for rel in view.relationships:
        prefix = f"{_quote(rel.name)} AS " if rel.name else ""
        left = _columns(p.left_column for p in rel.relationship_columns)
        right = _columns(keys[rel.right_table])
        relationships.append(
            f"{prefix}{_quote(rel.left_table)}{left} REFERENCES {_quote(rel.right_table)}{right}"
        )

    sections = {
        "TABLES": [_table(t) for t in view.tables],
        "RELATIONSHIPS": relationships,
        "DIMENSIONS": [_member(t.name, d, metric=False) for t in view.tables for d in t.dimensions],
        "METRICS": [_member(t.name, m, metric=True) for t in view.tables for m in t.metrics],
    }
    lines = [f"CREATE SEMANTIC VIEW {name}"]
    for keyword, members in sections.items():
        if members:
            lines.extend([f"  {keyword} (", "    " + ",\n    ".join(members), "  )"])
    if view.description is not None:
        lines.append(" " + _comment(view.description))
    if databases:
        warnings.warn(
            f"DDL omits database {next(iter(databases))!r}. Connect to the intended database before execution.",
            stacklevel=2,
        )
    return "\n".join(lines) + ";\n"
