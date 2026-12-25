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

"""Parse individual SQL expressions and bind columns without rewriting literals."""

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

AGGREGATES = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)


def parse(sql: str, where: str, *, metric: bool) -> exp.Expression:
    try:
        statements = sqlglot.parse(sql, read="postgres")
    except SqlglotError as error:
        raise ValueError(f"{where}: invalid expression: {error}") from error
    if len(statements) != 1 or statements[0] is None:
        raise ValueError(f"{where}: expected a single expression")
    tree = statements[0]
    if metric and not isinstance(tree, AGGREGATES):
        raise ValueError(f"{where}: expected a single COUNT, SUM, AVG, MIN or MAX aggregate")
    for node in tree.walk():
        if isinstance(node, exp.AggFunc) and (not metric or node is not tree):
            raise ValueError(f"{where}: nested or unexpected aggregate")
        if isinstance(node, exp.Distinct) and not (
            isinstance(tree, exp.Count) and node is tree.this and len(node.expressions) == 1
        ):
            raise ValueError(f"{where}: only COUNT(DISTINCT expr) supports DISTINCT")
        if isinstance(node, exp.Star) and not (isinstance(tree, exp.Count) and node is tree.this):
            raise ValueError(f"{where}: star is only supported in COUNT(*)")
        if isinstance(node, (exp.Query, exp.Subquery, exp.Window, exp.Filter, exp.Alias,
                             exp.DDL, exp.DML, exp.Command, exp.Parameter, exp.Placeholder,
                             exp.Order, exp.Rand, exp.ExplodingGenerateSeries, exp.Unnest,
                             exp.Explode, exp.Anonymous)):
            raise ValueError(f"{where}: unsupported {node.key}")
        if isinstance(node, exp.Column) and (node.db or node.catalog):
            raise ValueError(f"{where}: expected a column or alias.column")
    if metric and (tree.this is None or tree.expressions):
        raise ValueError(f"{where}: expected one aggregate argument")
    return tree


def physical_name(identifier: exp.Identifier) -> str:
    return identifier.name if identifier.quoted else identifier.name.lower()


def native_expression(sql: str, alias: str, name: str, *, metric: bool) -> exp.Expression:
    where = f"{alias}.{name}"
    tree = parse(sql, where, metric=metric)
    for col in tree.find_all(exp.Column):
        qualifier = col.args.get("table")
        if qualifier and physical_name(qualifier) != alias:
            raise ValueError(f"{where}: unexpected table alias {col.table!r}")
        qualify(col, alias)
    return tree


def import_expression(sql: str, alias: str, name: str, *, metric: bool) -> dict:
    tree = native_expression(sql, alias, name, metric=metric)
    for col in tree.find_all(exp.Column):
        # An Ossie field reads the source directly. A metric must distinguish
        # physical columns from logical fields, even if their names coincide.
        col.set("table", exp.to_identifier("source") if metric else None)
    text = tree.sql(dialect="postgres", comments=False)
    portable = (*AGGREGATES, exp.Star, exp.Distinct, exp.Column, exp.Identifier)
    if all(isinstance(node, portable) for node in tree.walk()):
        return {"sql": text}
    return {"nonportable_dialects": [{"dialect": "POSTGRES", "expression": text}]}


def select_sql(expression, where: str) -> str:
    dialects = {d.dialect.upper(): d.expression for d in expression.nonportable_dialects or []}
    sql = dialects.get("POSTGRES") or expression.sql or dialects.get("ANSI_SQL")
    if not sql:
        raise ValueError(f"{where}: expected POSTGRES, portable sql or ANSI_SQL")
    return sql


def qualify(col: exp.Column, alias: str) -> None:
    col.set("table", exp.to_identifier(alias, quoted=alias.lower() != alias or not alias.isidentifier()))


def field_expression(field, alias: str) -> exp.Expression:
    where = f"{alias}.{field.name}"
    tree = parse(select_sql(field.expression, where), where, metric=False)
    for col in tree.find_all(exp.Column):
        if col.table and col.table.casefold() != alias.casefold():
            raise ValueError(f"{where}: unexpected table alias {col.table!r}")
        qualify(col, alias)
    return tree
