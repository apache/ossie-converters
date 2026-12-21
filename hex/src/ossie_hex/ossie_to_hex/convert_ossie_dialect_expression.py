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


from collections.abc import Callable

from ossie import OssieDialectExpression

from ..hex import HexSql
from ..util.parse_sql import SQLGlotDialect, exp
from .context import ExportContext
from .load_ossie_dialect_expression import parse_ossie_dialect_expression

OssieRefResolver = Callable[[exp.Column], exp.Expression | None]
"""A function that resolves an Ossie column reference to a Hex SQL expression.

The metric's scope determines what the column refers to. The parsed column
preserves the qualifier and the quoting of each identifier.
"""


def convert_ossie_dialect_expression(
    ossie_dialect_expression: OssieDialectExpression | None,
    *,
    resolve: OssieRefResolver | None,
    ctx: ExportContext,
) -> HexSql | None:
    """Convert an Ossie dialect expression to an equivalent Hex SQL string.

    If a resolver is provided, it is used to resolve Ossie field expression syntax
    to Hex semantic reference syntax.
    """
    if ossie_dialect_expression is None:
        return None

    if resolve is None:
        sql: HexSql = ossie_dialect_expression.expression
        return sql

    parsed = parse_ossie_dialect_expression(ossie_dialect_expression, ctx=ctx)
    if parsed is None:
        return None
    return convert_parsed_ossie_dialect_expression(
        parsed.expr,
        parsed.dialect,
        resolve=resolve,
    )


def convert_parsed_ossie_dialect_expression(
    expr: exp.Expression,
    dialect: SQLGlotDialect | None,
    *,
    resolve: OssieRefResolver,
) -> HexSql | None:
    """Convert an already parsed Ossie expression to Hex SQL.

    Returns None if the resolver cannot resolve a reference.
    """
    valid = True

    def replace_reference(node: exp.Expression) -> exp.Expression:
        nonlocal valid
        if not isinstance(node, exp.Column):
            return node
        replacement = resolve(node)
        if replacement is None:
            valid = False
            return node
        return replacement

    transformed = expr.transform(replace_reference)
    return transformed.sql(dialect=dialect) if valid else None
