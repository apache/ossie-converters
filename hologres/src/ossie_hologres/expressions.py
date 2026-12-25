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

import re
from collections.abc import Callable

import sqlglot
from ossie import OssieExpression, OssieField
from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.errors import SqlglotError

AGGREGATES = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)


class ExpressionError(ValueError):
    """The SQL expression cannot be represented in a Hologres Semantic View."""


def parse(sql: str, where: str, *, metric: bool) -> exp.Expression:
    # PostgreSQL allows a reserved word after a dot, even when the parser
    # would otherwise treat the word as the start of a statement.
    simple = re.fullmatch(r"([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)", sql.strip())
    if not metric and simple and simple[2].upper() in Postgres.Tokenizer.KEYWORDS:
        sql = f'{simple[1]}."{simple[2].lower()}"'
    try:
        statements = sqlglot.parse(sql, read="postgres")
    except SqlglotError as error:
        raise ValueError(f"{where}: invalid expression: {error}") from error
    if len(statements) != 1 or statements[0] is None:
        raise ValueError(f"{where}: expected a single expression")
    tree = statements[0]
    if not isinstance(tree, (exp.Condition, exp.Interval)):
        raise ExpressionError(f"{where}: expected a scalar expression, got {tree.key}")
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
        if isinstance(
            node,
            (
                exp.Query,
                exp.Subquery,
                exp.Window,
                exp.Filter,
                exp.Alias,
                exp.DDL,
                exp.DML,
                exp.Command,
                exp.Parameter,
                exp.Placeholder,
                exp.Order,
                exp.Rand,
                exp.ExplodingGenerateSeries,
                exp.Unnest,
                exp.Explode,
                exp.Anonymous,
                exp.Uuid,
                exp.RowNumber,
                exp.GenerateSeries,
                exp.Values,
                exp.Tuple,
            ),
        ):
            raise ExpressionError(f"{where}: unsupported {node.key}")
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


def import_expression(
    sql: str,
    alias: str,
    name: str,
    *,
    metric: bool,
    resolve: Callable[[str], str] | None = None,
) -> dict:
    tree = native_expression(sql, alias, name, metric=metric)
    for col in tree.find_all(exp.Column):
        # An Ossie field reads the source directly. A metric must distinguish
        # physical columns from logical fields, even if their names coincide.
        if resolve is not None:
            field = resolve(physical_name(col.this))
            col.replace(exp.column(field))
        else:
            col.set("table", exp.to_identifier("source") if metric else None)
            # A keyword like o.current_date can become a function once bare.
            if not metric and col.name.upper() in Postgres.Tokenizer.KEYWORDS:
                col.set("this", exp.to_identifier(physical_name(col.this), quoted=True))
    text = tree.sql(dialect="postgres", comments=False)
    portable = (*AGGREGATES, exp.Star, exp.Distinct, exp.Column, exp.Identifier)
    if all(isinstance(node, portable) for node in tree.walk()):
        return {"sql": text}
    return {"nonportable_dialects": [{"dialect": "POSTGRES", "expression": text}]}


def export_expression(expression: OssieExpression, where: str, *, metric: bool) -> exp.Expression:
    dialects = {d.dialect.upper(): d.expression for d in expression.nonportable_dialects or []}
    sql = dialects.get("POSTGRES") or expression.sql or dialects.get("ANSI_SQL")
    if not sql:
        raise ValueError(f"{where}: expected POSTGRES, portable sql or ANSI_SQL")
    tree = parse(sql, where, metric=metric)
    if "POSTGRES" in dialects or not expression.sql:
        return tree

    # Ossie specifies true division and NULL propagation. PostgreSQL truncates
    # integer quotients and ignores NULL operands of GREATEST and LEAST.
    for node in reversed(list(tree.walk())):
        if isinstance(node, exp.Div):
            node.set("this", exp.cast(node.this, "DECIMAL", dialect="postgres"))
        elif isinstance(node, (exp.Greatest, exp.Least)):
            missing = exp.or_(*(arg.is_(exp.Null()) for arg in node.iter_expressions()))
            wrapped = exp.case().when(missing, exp.Null()).else_(node.copy())
            if node is tree:
                tree = wrapped
            else:
                node.replace(wrapped)
    return tree


def qualify(col: exp.Column, alias: str) -> None:
    quoted = (
        alias.lower() != alias
        or not alias.isidentifier()
        or alias.upper() in Postgres.Tokenizer.KEYWORDS
    )
    col.set("table", exp.to_identifier(alias, quoted=quoted))


def field_expression(field: OssieField, alias: str) -> exp.Expression:
    where = f"{alias}.{field.name}"
    tree = export_expression(field.expression, where, metric=False)
    for col in tree.find_all(exp.Column):
        if col.table and col.table.casefold() != alias.casefold():
            raise ValueError(f"{where}: unexpected table alias {col.table!r}")
        qualify(col, alias)
    return tree
