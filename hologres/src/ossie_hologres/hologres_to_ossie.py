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

"""Convert the engine's model_yaml to a flat Ossie semantic model."""

import re

from ossie import OssieSemanticModel
from sqlglot import exp

from .expressions import import_expression, parse, physical_name
from .native import Member, Table, View


def _member(table: Table, member: Member, *, metric: bool, resolve=None) -> dict:
    result = {
        "name": member.name,
        "expression": import_expression(
            member.expr, table.name, member.name, metric=metric, resolve=resolve
        ),
    }
    if member.description is not None:
        result["description"] = member.description
    if not metric:
        result["dimension"] = {}
    return result


def _dataset(table: Table) -> dict:
    parts = table.base_table.parts
    # A dotted string cannot preserve literal dots or case-sensitive names.
    source = (
        ".".join(parts)
        if all(re.fullmatch(r"[a-z_][a-z0-9_]*", p) for p in parts)
        else {"kind": "table", "identifier": parts}
    )
    dataset = {"name": table.name, "source": source}
    if table.dimensions:
        dataset["fields"] = [_member(table, d, metric=False) for d in table.dimensions]
    if table.metrics:
        # A declared field named source hides the source qualifier in Ossie.
        # Bind those physical columns to ordinary, non-dimension fields instead.
        shadowed = any(d.name.casefold() == "source" for d in table.dimensions)
        taken = {m.name.casefold() for m in table.dimensions + table.metrics}
        projections = {}

        def resolve(column: str) -> str:
            if column not in projections:
                name = f"source_column_{len(projections) + 1}"
                while name in taken:
                    name += "_"
                projections[column] = name
                dataset["fields"].append(_projection(name, column))
            return projections[column]

        dataset["metrics"] = [
            _member(table, m, metric=True, resolve=resolve if shadowed else None)
            for m in table.metrics
        ]
    return dataset


def _projection(name: str, column: str) -> dict:
    sql = exp.to_identifier(column, quoted=True).sql(dialect="postgres")
    return {"name": name, "expression": {"sql": sql}}


def _key_field(dataset: dict, column: str) -> str:
    """Reuse a direct projection, or declare a non-dimension key field."""
    fields = dataset.setdefault("fields", [])
    for field in fields:
        sql = field["expression"].get("sql")
        if sql:
            tree = parse(sql, field["name"], metric=False)
            if isinstance(tree, exp.Column) and physical_name(tree.this) == column:
                return field["name"]
    taken = {m["name"].casefold() for m in fields + dataset.get("metrics", [])}
    taken.add("source")
    name = column
    while name.casefold() in taken:
        name += "_key"
    fields.append(_projection(name, column))
    return name


def hologres_to_ossie(model: dict) -> dict:
    """Read one Hologres Semantic View, retaining dataset-level metric scope."""
    view = View.model_validate(model)
    datasets = {t.name: _dataset(t) for t in view.tables}
    for table in view.tables:
        if table.keys:
            ds = datasets[table.name]
            ds["primary_key"] = [_key_field(ds, key) for key in table.keys]

    relationships = []
    names = {r.name.casefold() for r in view.relationships if r.name}
    for rel in view.relationships:
        left, right = datasets[rel.left_table], datasets[rel.right_table]
        name = rel.name or f"{rel.left_table}_to_{rel.right_table}"
        if not rel.name:
            while name.casefold() in names:
                name += "_rel"
            names.add(name.casefold())
        relationships.append(
            {
                "name": name,
                "from": rel.left_table,
                "to": rel.right_table,
                "from_columns": [_key_field(left, p.left_column) for p in rel.relationship_columns],
                "to_columns": right["primary_key"],
                "cardinality": "ManyToOne",
            }
        )
    return OssieSemanticModel(
        name=view.name,
        description=view.description,
        datasets=list(datasets.values()),
        relationships=relationships or None,
    ).model_dump(mode="json", by_alias=True, exclude_none=True)
