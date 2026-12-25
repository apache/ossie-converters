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

"""Bind Ossie fields, keys and aggregations to Hologres physical tables."""

import re
import warnings

from ossie import OssieDataset, OssieMetric, OssieSemanticModel
from sqlglot import exp

from .expressions import (
    ExpressionError,
    export_expression,
    field_expression,
    physical_name,
    qualify,
)
from .native import View, check_unique

_PART = r'(?:"(?:[^"]|"")+"|[^\W\d][\w$]*)'


def _base_table(dataset: OssieDataset) -> dict:
    source = dataset.source
    if isinstance(source, str):
        if not re.fullmatch(rf"{_PART}(?:\.{_PART}){{0,2}}", source):
            raise ValueError(f"{dataset.name}.source: expected [database.][schema.]table")
        parts = [
            p[1:-1].replace('""', '"') if p.startswith('"') else p.lower()
            for p in re.findall(_PART, source)
        ]
    else:
        parts = source.identifier
        if len(parts) > 3:
            raise ValueError(f"{dataset.name}.source: expected at most three table name parts")
    return dict(zip(("database", "schema", "table")[-len(parts) :], parts))


def _member(item, tree: exp.Expression) -> dict:
    result = {"name": item.name, "expr": tree.sql(dialect="postgres", comments=False)}
    if item.description is not None:
        result["description"] = item.description
    return result


class _Binding:
    """One logical dataset and the physical expressions available to its metrics."""

    def __init__(self, dataset: OssieDataset):
        self.alias = dataset.name
        self.table = {"name": dataset.name, "base_table": _base_table(dataset)}
        fields = dataset.fields or []
        check_unique((f.name for f in fields + (dataset.metrics or [])), dataset.name)
        self.fields = {f.name.casefold(): field_expression(f, self.alias) for f in fields}
        if dataset.primary_key:
            self.table["primary_key"] = {"columns": self.keys(dataset.primary_key)}
        for field in fields:
            if field.dimension is not None:
                self.table.setdefault("dimensions", []).append(
                    _member(field, self.fields[field.name.casefold()])
                )

    def field(self, name: str, where: str) -> exp.Expression:
        if name.casefold() not in self.fields:
            raise ValueError(f"{where}: unknown field {self.alias}.{name}")
        return self.fields[name.casefold()]

    def keys(self, names: list[str]) -> list[str]:
        columns = []
        for name in names:
            tree = self.field(name, "key")
            if not isinstance(tree, exp.Column):
                raise ExpressionError(f"{self.alias}.{name}: key must reference a physical column")
            columns.append(physical_name(tree.this))
        return columns


def _add_metric(metric: OssieMetric, tables: dict[str, _Binding], owner: _Binding | None = None):
    where = f"{owner.alias}.{metric.name}" if owner else metric.name
    tree = export_expression(metric.expression, where, metric=True)
    columns = list(tree.find_all(exp.Column))
    scoped = owner is not None
    if not scoped:
        aliases = {col.table.casefold() for col in columns} or set(tables)
        if len(aliases) != 1 or not aliases.issubset(tables):
            raise ValueError(f"{where}: model metric must resolve to exactly one dataset")
        owner = tables[aliases.pop()]
    for col in columns:
        if scoped and col.table.casefold() == "source":
            if "source" in owner.fields:
                raise ValueError(f"{where}: field named source hides the source qualifier")
            qualify(col, owner.alias)
        else:
            if scoped and col.table:
                raise ValueError(f"{where}: use a declared field or source.column")
            field = owner.field(col.name, where).copy()
            if not isinstance(field, exp.Column):
                field = exp.Paren(this=field)
            col.replace(field)
    owner.table.setdefault("metrics", []).append(_member(metric, tree))


def _relationship(rel, tables: dict[str, _Binding]) -> dict:
    left = tables.get(rel.from_dataset.casefold())
    right = tables.get(rel.to.casefold())
    if not left or not right:
        raise ValueError(f"{rel.name}: unknown dataset")
    lhs, rhs = rel.from_columns, rel.to_columns
    if rel.cardinality == "OneToMany":
        left, right, lhs, rhs = right, left, rhs, lhs
    elif rel.cardinality == "OneToOne":
        raise ValueError(f"{rel.name}: one-to-one relationships are unsupported")
    return {
        "name": rel.name,
        "left_table": left.alias,
        "right_table": right.alias,
        "relationship_columns": [
            {"left_column": a, "right_column": b}
            for a, b in zip(left.keys(lhs), right.keys(rhs), strict=True)
        ],
        "relationship_type": "many_to_one",
    }


def _warn_metadata(model: OssieSemanticModel) -> None:
    def report(item, path, *extra):
        keys = (
            "ai_context",
            "nonportable_extensions",
            "display_name",
            "label",
            "extended_metadata",
            "datatype",
            *extra,
        )
        lost = [key for key in keys if getattr(item, key, None) is not None]
        dimension = getattr(item, "dimension", None)
        if dimension is not None and dimension.is_time is not None:
            lost.append("dimension.is_time")
        if lost:
            warnings.warn(f"{path}: Hologres omits {', '.join(lost)}", stacklevel=3)

    report(model, model.name)
    for dataset in model.datasets:
        report(dataset, dataset.name, "unique_keys", "description")
        for field in dataset.fields or []:
            extra = ("description",) if field.dimension is None else ()
            report(field, f"{dataset.name}.{field.name}", *extra)
        for metric in dataset.metrics or []:
            report(metric, f"{dataset.name}.{metric.name}")
    for item in (model.relationships or []) + (model.metrics or []):
        report(item, item.name)


def ossie_to_hologres(model: dict) -> dict:
    """Build one model_yaml mapping. Reject any unrepresentable measure or join."""
    if "version" not in model:
        raise ValueError("Missing Ossie version")
    doc = OssieSemanticModel.model_validate(model)
    check_unique((d.name for d in doc.datasets), "datasets")
    tables = {d.name.casefold(): _Binding(d) for d in doc.datasets}
    for dataset in doc.datasets:
        for metric in dataset.metrics or []:
            _add_metric(metric, tables, tables[dataset.name.casefold()])
    for metric in doc.metrics or []:
        _add_metric(metric, tables)
    result = {"name": doc.name, "tables": [b.table for b in tables.values()]}
    if doc.description is not None:
        result["description"] = doc.description
    if doc.relationships:
        result["relationships"] = [_relationship(r, tables) for r in doc.relationships]
    if not any("metrics" in t or "dimensions" in t for t in result["tables"]):
        raise ValueError(f"{doc.name}: no dimensions or metrics to export")
    view = View.model_validate(result)
    _warn_metadata(doc)
    return view.as_dict()
