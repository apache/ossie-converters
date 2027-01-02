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

"""Compile a grouped AGG query over two exported dataset views to PrestoDB."""

from dataclasses import dataclass
from functools import cache, cached_property
from typing import Callable
from unicodedata import category

import sqlglot
from ossie.models import OssieDataset, OssieSemanticModel
from sqlglot import exp
from sqlglot.dialects.presto import Presto
from sqlglot.errors import SqlglotError

from .exporter import exact_decimal, quote, select_sql


class _OssieQuery(Presto):
    """Use OST's NULL placement for omitted clauses while parsing semantic SQL."""

    NULL_ORDERING = "nulls_are_large"


class QueryError(ValueError):
    """The semantic query cannot be represented by this compiler."""


def _only(node, *allowed):
    unexpected = [key for key, value in node.args.items() if value and key not in allowed]
    if unexpected:
        raise QueryError(f"unsupported {node.key} clause: {', '.join(unexpected)}")


def _index(names):
    result = {}
    for name in names:
        if name.lower() in result:
            raise QueryError(f"ambiguous model name {name!r}")
        result[name.lower()] = name
    return result


@dataclass
class Relation:
    dataset: OssieDataset
    alias: str
    fields: dict[str, str]
    stored_key: Callable[[str], str]

    @cached_property
    def semantic_fields(self):
        result = {}
        for name in self.fields.values():
            result.setdefault(self.stored_key(name), []).append(name)
        return result

    def semantic_column(self, ref, context=""):
        matches = self.semantic_fields.get(_reference_key(ref.this), ())
        if len(matches) != 1:
            reason = "ambiguous" if matches else "unknown"
            raise QueryError(f"{context}{reason} field {ref.sql()}")
        return self.column(matches[0])

    def column(self, name):
        if name.lower() not in self.fields:
            raise QueryError(f"unknown field {self.alias}.{name}")
        return f"{quote(self.alias)}.{quote(self.fields[name.lower()])}"

    def keys(self):
        if not self.dataset.primary_key:
            raise QueryError(f"measure source {self.dataset.name} needs a declared primary key")
        return [self.column(key) for key in self.dataset.primary_key]

    def size_column(self):
        name = "_ossie_key_count"
        while name in self.fields:
            name += "_"
        return name

    def source(self, prefix, measured):
        table = f"{prefix}.{quote(self.dataset.name)}"
        if measured:
            keys = ", ".join(self.keys())
            # Count before the join so a broken source key is distinguishable
            # from a legitimate fan-out or a NULL row added by an outer join.
            table = (
                f"(SELECT {quote(self.alias)}.*, COUNT(*) OVER (PARTITION BY {keys}) "
                f"AS {quote(self.size_column())} FROM {table} AS {quote(self.alias)})"
            )
        return f"{table} AS {quote(self.alias)}"

    def first_copy(self, groups):
        keys = self.keys()
        size = f"{quote(self.alias)}.{quote(self.size_column())}"
        partition = ", ".join([*groups, *keys])
        valid = " AND ".join(f"{key} IS NOT NULL" for key in keys)
        message = exp.Literal.string(f"{self.dataset.name}: NULL or duplicate primary key").sql(
            dialect="presto"
        )
        return (
            f"CASE WHEN {size} IS NULL THEN FALSE WHEN {size} <> 1 OR NOT ({valid}) THEN FAIL({message}) "
            f"ELSE ROW_NUMBER() OVER (PARTITION BY {partition}) = 1 END"
        )


def _relation(table, model, stored_key):
    if not isinstance(table, exp.Table) or not isinstance(table.this, exp.Identifier):
        raise QueryError("expected a model.dataset relation")
    _only(table, "this", "db", "alias")
    if table.args.get("alias"):
        _only(table.args["alias"], "this")
    if not table.db or _reference_key(table.args["db"]) != stored_key(model.name):
        raise QueryError(f"expected dataset in model {model.name!r}")
    key = _reference_key(table.this)
    found = [ds for ds in model.datasets if stored_key(ds.name) == key]
    if len(found) != 1:
        raise QueryError(f"unknown or ambiguous dataset {table.name!r}")
    ds = found[0]
    return Relation(ds, table.alias_or_name, _index(f.name for f in ds.fields or ()), stored_key)


def _owner(ref, relations):
    if not isinstance(ref, exp.Column) or not isinstance(ref.this, exp.Identifier) or len(ref.parts) != 2:
        raise QueryError("use a qualified dataset alias and field or measure name")
    if ref.table.lower() not in relations:
        raise QueryError(f"unknown relation {ref.table!r}")
    return relations[ref.table.lower()]


def _condition(node, relations):
    if isinstance(node, exp.Paren):
        return _condition(node.this, relations)
    if isinstance(node, exp.And):
        return f"({_condition(node.this, relations)} AND {_condition(node.expression, relations)})"
    if not isinstance(node, exp.EQ):
        raise QueryError("join conditions must be equalities between source fields")
    left, right = node.this, node.expression
    lhs, rhs = _owner(left, relations), _owner(right, relations)
    if lhs is rhs:
        raise QueryError("each join equality must reference both relations")
    return f"{lhs.semantic_column(left)} = {rhs.semantic_column(right)}"


# OssieExpression.g4 IDENTIFIER. SQL parser keywords and token boundaries
# do not determine whether a stored name is a regular Ossie identifier.
_LETTERS = {"Lu", "Ll", "Lt", "Lm", "Lo"}
_CONTINUATION = _LETTERS | {"Mn", "Mc", "Nd"}


def _is_regular(name: str) -> bool:
    if not name or (name[0] != "_" and category(name[0]) not in _LETTERS):
        return False
    return all(char in "_$" or category(char) in _CONTINUATION for char in name[1:])


def _stored_key(name: str) -> str:
    return name.upper() if _is_regular(name) else name


def _reference_key(identifier: exp.Identifier) -> str:
    if identifier.quoted:
        return identifier.name
    if not _is_regular(identifier.name):
        raise QueryError(f"expected a regular or quoted identifier: {identifier.sql()}")
    return identifier.name.upper()


def _metric(ref, owner):
    key = _reference_key(ref.this)
    matches = [m for m in owner.dataset.metrics or () if owner.stored_key(m.name) == key]
    if len(matches) != 1:
        raise QueryError(f"unknown or ambiguous dataset metric {ref.sql()}")
    metric = matches[0]
    try:
        sql, dialect = select_sql(metric.expression)
    except ValueError as error:
        raise QueryError(f"{ref.sql()}: {error}") from error
    expressions = sqlglot.parse(sql, read="presto")
    if len(expressions) != 1 or not isinstance(expressions[0], (exp.Count, exp.Sum)):
        raise QueryError(f"{ref.sql()}: expected COUNT(*), COUNT(field) or SUM(field)")
    formula = expressions[0]
    _only(formula, "this", "big_int")
    arg = formula.this
    if isinstance(formula, exp.Count) and isinstance(arg, exp.Star):
        _only(arg)
        return metric, "COUNT", None
    if not isinstance(arg, exp.Column) or len(arg.parts) != 1 or not isinstance(arg.this, exp.Identifier):
        raise QueryError(f"{ref.sql()}: expected an unqualified declared field in the aggregate")
    if dialect == "OSSIE_SQL_2026":
        if not arg.this.quoted and not _is_regular(arg.name):
            raise QueryError(f"{ref.sql()}: expected a regular or quoted field name in the aggregate")
        value = owner.semantic_column(arg, f"{ref.sql()}: ")
    else:
        # The ANSI fallback binds directly to case-insensitive Presto view columns.
        value = owner.column(arg.name)
    return metric, formula.sql_name(), value


def compile_query(model: OssieSemanticModel, sql: str, catalog: str, schema: str) -> str:
    """Use model keys to aggregate each contributing row once per output group."""
    try:
        statements = sqlglot.parse(sql, read=_OssieQuery)
        # SQLGlot retains comments after a terminator on a Semicolon node.
        if len(statements) == 2 and isinstance(statements[1], exp.Semicolon):
            statements.pop()
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            raise QueryError("expected one semantic SELECT")
        return _compile(model, statements[0], f"{quote(catalog)}.{quote(schema)}")
    except SqlglotError as error:
        raise QueryError(f"invalid semantic query or metric: {error}") from error


def _compile(model, select, prefix):
    _only(select, "expressions", "from_", "joins", "group", "order")
    joins = select.args.get("joins") or []
    if not select.args.get("from_") or len(joins) != 1:
        raise QueryError("expected two model datasets connected by one JOIN")
    join = joins[0]
    _only(join, "this", "side", "kind", "on")
    if join.kind and join.kind != ("OUTER" if join.side else "INNER"):
        raise QueryError(f"unsupported join kind {join.kind}")
    join_type = (join.side or join.kind or "INNER").upper()
    if join_type not in ("INNER", "LEFT", "RIGHT", "FULL") or join.args.get("on") is None:
        raise QueryError("expected an INNER, LEFT, RIGHT or FULL equijoin with ON")
    stored_key = cache(_stored_key)
    left = _relation(select.args["from_"].this, model, stored_key)
    right = _relation(join.this, model, stored_key)
    relations = {r.alias.lower(): r for r in (left, right)}
    if len(relations) != 2:
        raise QueryError("give the two relations distinct aliases")
    condition = _condition(join.args["on"], relations)

    groups = {}
    group = select.args.get("group")
    if group:
        _only(group, "expressions")
        for key in group.expressions:
            field = _owner(key, relations).semantic_column(key)
            groups.setdefault(field, f"g{len(groups)}")
    inner = [f"{col} AS {name}" for col, name in groups.items()]
    owners = {}
    outputs = []
    names = set()
    for item in select.expressions:
        expr = item.unalias()
        name = item.alias_or_name
        if not name or name.lower() in names:
            raise QueryError("give each output a distinct name and each AGG an explicit alias")
        names.add(name.lower())
        if isinstance(expr, exp.Column):
            col = _owner(expr, relations).semantic_column(expr)
            if col not in groups:
                raise QueryError(f"{col} must be in GROUP BY")
            result = groups[col]
        elif isinstance(expr, exp.Agg):
            if not isinstance(item, exp.Alias):
                raise QueryError("give every AGG an explicit output alias")
            _only(expr, "this")
            ref = expr.this
            rel = _owner(ref, relations)
            metric, aggregate, value = _metric(ref, rel)
            marker = owners.setdefault(rel.alias.lower(), f"take{len(owners)}")
            operand = "*"
            if value:
                operand = f"v{len(outputs)}"
                inner.append(f"{value} AS {operand}")
            result = f"{aggregate}({operand}) FILTER (WHERE {marker})"
            if metric.datatype == "Decimal":
                result = exact_decimal(result, f"{rel.dataset.name}.{metric.name}")
        else:
            raise QueryError("project only grouped fields or AGG(alias.metric) AS output_name")
        outputs.append(f"{result} AS {quote(name)}")
    if not owners:
        raise QueryError("expected at least one dataset measure wrapped in AGG")
    for alias, marker in owners.items():
        inner.append(f"{relations[alias].first_copy(groups)} AS {marker}")

    lhs = left.source(prefix, left.alias.lower() in owners)
    rhs = right.source(prefix, right.alias.lower() in owners)
    ranked = ",\n    ".join(inner)
    projection = ",\n  ".join(outputs)
    sql = (
        f"SELECT\n  {projection}\nFROM (\n  SELECT\n    {ranked}\n  FROM {lhs}\n"
        f"  {join_type} JOIN {rhs} ON {condition}\n) AS ranked"
    )
    if groups:
        sql += "\nGROUP BY " + ", ".join(f"ranked.{name}" for name in groups.values())
    order = select.args.get("order")
    if order:
        ordered = []
        for item in order.expressions:
            _only(item, "this", "desc", "nulls_first")
            ref = item.this
            if isinstance(ref, exp.Column) and len(ref.parts) == 1 and ref.name.lower() in names:
                sort = quote(ref.name)
            else:
                col = _owner(ref, relations).semantic_column(ref)
                if col not in groups:
                    raise QueryError("ORDER BY must reference an output alias or a grouped field")
                sort = "ranked." + groups[col]
            direction = "DESC" if item.args.get("desc") else "ASC"
            nulls = "FIRST" if item.args.get("nulls_first") else "LAST"
            ordered.append(f"{sort} {direction} NULLS {nulls}")
        sql += "\nORDER BY " + ", ".join(ordered)
    return sql + ";\n"
