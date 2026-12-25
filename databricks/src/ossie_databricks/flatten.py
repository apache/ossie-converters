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

"""Flatten many-to-one relationships from a root dataset into one metric view.

Choosing a root fixes the grain of the view. The result is semantically lossy relative to the
Ossie model: relationships that would fan out, and metrics that read a dataset outside the
reachable star, are omitted with a warning. Prefer `deploy` plus
`compile_ossie_wide_table_query` when the full model grain must be preserved.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlglot import exp

from ossie_databricks import _ossie
from ossie_databricks.expressions import (
    DATABRICKS,
    OSSIE,
    Untranslatable,
    columns,
    parse,
    translate,
)
from ossie_databricks.metric_view import VERSION, name_key, one_name_on_databricks, renamed
from ossie_databricks.result import ConversionError, Result, WarningCode

_SOURCE = "source"


def flatten_ossie_dataset_to_metric_view(
    ossie_model: str | Mapping[str, Any],
    *,
    root: str,
) -> Result[str]:
    """One metric view YAML whose source is `root`, with many-to-one joins folded in.

    Joined datasets contribute dimensions. Root dataset-scoped metrics and model-scoped metrics
    whose every referenced dataset is reachable from `root` (and that reference `root`) become
    measures. Fan-out relationships and other metrics are omitted with warnings.
    """
    model = _ossie.load(ossie_model)
    _ossie.check(model, "the input")
    result: Result[str] = Result("")

    datasets = _by_name(model["datasets"], "datasets")
    root_key = name_key(root)
    if root_key not in datasets:
        raise ConversionError(f"dataset {root!r} is not in the model")
    root_dataset = datasets[root_key]
    if name_key(root_dataset["name"]) != root_key:
        raise ConversionError(f"dataset {root!r} is not in the model")

    edges, omitted_relationships = _many_to_one_edges(model, datasets, root_key)
    for path, message in omitted_relationships:
        result.warn(WarningCode.RELATIONSHIP_OMITTED, path, message)

    tree = _join_tree(root_key, edges)
    reachable = set(_visit_order(root_key, tree))
    join_names = _join_aliases(root_key, tree, datasets)

    view: dict[str, Any] = {
        "version": VERSION,
        "source": root_dataset["source"].strip().removesuffix(";").rstrip(),
    }
    if root_dataset.get("description"):
        view["comment"] = root_dataset["description"]

    joins = _joins_yaml(root_key, tree, datasets, join_names)
    if joins:
        view["joins"] = joins

    dimensions, dim_index = _dimensions(root_key, tree, datasets, join_names)
    if dimensions:
        view["dimensions"] = dimensions

    measures = _measures(
        model,
        root_key=root_key,
        root_dataset=root_dataset,
        reachable=reachable,
        dim_index=dim_index,
        datasets=datasets,
        result=result,
    )
    if measures:
        view["measures"] = measures

    if not dimensions and not measures:
        raise ConversionError(
            f"flattening {root_dataset['name']} produced no dimensions or measures"
        )

    result.value = _ossie.dump(view)
    return result


def _by_name(items: list[dict[str, Any]], what: str) -> dict[str, dict[str, Any]]:
    named: dict[str, dict[str, Any]] = {}
    for item in items:
        key = name_key(item["name"])
        if key in named:
            raise ConversionError(
                f"the {what} {named[key]['name']} and {item['name']} are one name in Ossie"
            )
        named[key] = item
    return named


_Edge = tuple[str, str, Mapping[str, Any], bool]


def _many_to_one_edges(
    model: Mapping[str, Any],
    datasets: Mapping[str, dict[str, Any]],
    root_key: str,
) -> tuple[list[_Edge], list[tuple[str, str]]]:
    """Many-to-one steps as `(from_key, to_key, relationship, reverse)`, plus omit warnings."""
    edges: list[_Edge] = []
    omitted: list[tuple[str, str]] = []
    for relationship in model.get("relationships") or []:
        path = f"relationships[{relationship['name']}]"
        from_key = name_key(relationship["from"])
        to_key = name_key(relationship["to"])
        if from_key not in datasets or to_key not in datasets:
            omitted.append((path, "a side of the relationship is not a dataset of the model"))
            continue
        if from_key == to_key:
            omitted.append((path, "self-relationships are not flattened"))
            continue
        cardinality = relationship.get("cardinality") or "ManyToOne"
        directed: list[tuple[str, str, bool, list[str]]] = []
        if cardinality in ("ManyToOne", "OneToOne"):
            directed.append((from_key, to_key, False, relationship["to_columns"]))
        if cardinality in ("OneToMany", "OneToOne"):
            directed.append((to_key, from_key, True, relationship["from_columns"]))
        if not directed:
            omitted.append((path, f"cardinality {cardinality!r} is not flattened"))
            continue
        kept_any = False
        failed_unique: list[str] = []
        for source, target, reverse, unique_cols in directed:
            if not _columns_are_unique_key(datasets[target], unique_cols):
                side = "from" if reverse else "to"
                failed_unique.append(side)
                continue
            edges.append((source, target, relationship, reverse))
            kept_any = True
        if not kept_any:
            if failed_unique == ["to"]:
                omitted.append(
                    (
                        path,
                        "to_columns are not the primary key or a unique key of the to dataset; "
                        "joining would fan out",
                    )
                )
            elif failed_unique == ["from"]:
                omitted.append(
                    (
                        path,
                        "from_columns are not the primary key or a unique key of the from "
                        "dataset; joining would fan out",
                    )
                )
            else:
                omitted.append(
                    (
                        path,
                        "join columns are not a primary key or unique key on the step's end "
                        "dataset; joining would fan out",
                    )
                )

    reachable_edges: list[_Edge] = []
    touched = {root_key}
    changed = True
    while changed:
        changed = False
        for source, target, relationship, reverse in edges:
            if source in touched and target not in touched:
                reachable_edges.append((source, target, relationship, reverse))
                touched.add(target)
                changed = True
    kept_names = {name_key(r["name"]) for _, _, r, _ in reachable_edges}
    reported: set[str] = set()
    for source, target, relationship, _reverse in edges:
        rel_key = name_key(relationship["name"])
        if rel_key in kept_names or rel_key in reported:
            continue
        reported.add(rel_key)
        path = f"relationships[{relationship['name']}]"
        if target == root_key:
            omitted.append(
                (
                    path,
                    "would fan out from the root; omitted from the flattened view",
                )
            )
        elif target in touched:
            omitted.append(
                (
                    path,
                    "dataset is already joined through another relationship; "
                    "omitted from the flattened view",
                )
            )
        elif source in touched:
            omitted.append(
                (
                    path,
                    "not reachable as many-to-one from the root without fan-out; "
                    "omitted from the flattened view",
                )
            )
        else:
            omitted.append(
                (
                    path,
                    "not reachable from the root through many-to-one joins; "
                    "omitted from the flattened view",
                )
            )
    return reachable_edges, omitted


def _columns_are_unique_key(dataset: Mapping[str, Any], columns: list[str]) -> bool:
    keys = []
    if dataset.get("primary_key"):
        keys.append(list(dataset["primary_key"]))
    keys.extend(list(key) for key in dataset.get("unique_keys") or [])
    wanted = {name_key(c) for c in columns}
    return any({name_key(c) for c in key} == wanted for key in keys)


def _join_tree(
    root_key: str, edges: list[_Edge]
) -> dict[str, list[tuple[str, Mapping[str, Any], bool]]]:
    """`parent_key -> [(child_key, relationship, reverse), ...]` in discovery order."""
    children: dict[str, list[tuple[str, Mapping[str, Any], bool]]] = {}
    seen = {root_key}
    frontier = [root_key]
    while frontier:
        parent = frontier.pop(0)
        for source, target, relationship, reverse in edges:
            if source != parent or target in seen:
                continue
            children.setdefault(parent, []).append((target, relationship, reverse))
            seen.add(target)
            frontier.append(target)
    return children


def _join_aliases(
    root_key: str,
    tree: Mapping[str, list[tuple[str, Mapping[str, Any], bool]]],
    datasets: Mapping[str, dict[str, Any]],
) -> dict[str, str]:
    """Dataset key → join name (dataset name), unique on Databricks."""
    aliases = {root_key: _SOURCE}
    names = [_SOURCE]
    for _parent, kids in tree.items():
        for child_key, _relationship, _reverse in kids:
            alias = datasets[child_key]["name"]
            aliases[child_key] = alias
            names.append(alias)
    pairs = one_name_on_databricks(names)
    if pairs:
        raise ConversionError("join names collide on Databricks: " + ", ".join(pairs))
    return aliases


def _joins_yaml(
    root_key: str,
    tree: Mapping[str, list[tuple[str, Mapping[str, Any], bool]]],
    datasets: Mapping[str, dict[str, Any]],
    join_names: Mapping[str, str],
) -> list[dict[str, Any]]:
    def build(parent_key: str) -> list[dict[str, Any]]:
        items = []
        for child_key, relationship, reverse in tree.get(parent_key, []):
            child = datasets[child_key]
            parent_alias = join_names[parent_key]
            child_alias = join_names[child_key]
            on = _join_on(
                relationship,
                parent_dataset=datasets[parent_key],
                child_dataset=child,
                parent_alias=parent_alias,
                child_alias=child_alias,
                reverse=reverse,
            )
            node: dict[str, Any] = {
                "name": child_alias,
                "source": child["source"].strip().removesuffix(";").rstrip(),
                "on": on,
            }
            nested = build(child_key)
            if nested:
                node["joins"] = nested
            items.append(node)
        return items

    return build(root_key)


def _qualified_column(alias: str, column: str) -> str:
    """`alias.column` with Databricks backticks when the alias or column needs them."""
    return translate(exp.column(column, alias), DATABRICKS)


def _join_on(
    relationship: Mapping[str, Any],
    *,
    parent_dataset: Mapping[str, Any],
    child_dataset: Mapping[str, Any],
    parent_alias: str,
    child_alias: str,
    reverse: bool = False,
) -> str:
    """Equi-join over source columns. Key fields must be plain columns."""
    if reverse:
        pairs = zip(relationship["to_columns"], relationship["from_columns"], strict=True)
        parent_side, child_side = "to", "from"
    else:
        pairs = zip(relationship["from_columns"], relationship["to_columns"], strict=True)
        parent_side, child_side = "from", "to"
    parts = []
    for parent_field, child_field in pairs:
        left = _plain_source_column(parent_dataset, parent_field, side=parent_side)
        right = _plain_source_column(child_dataset, child_field, side=child_side)
        parts.append(
            f"{_qualified_column(parent_alias, left)} = {_qualified_column(child_alias, right)}"
        )
    return " AND ".join(parts)


def _plain_source_column(dataset: Mapping[str, Any], field_name: str, *, side: str) -> str:
    field = _field(dataset, field_name)
    text = _member_sql(field, f"datasets[{dataset['name']}].fields[{field_name}]")
    try:
        tree = parse(text, DATABRICKS)
    except Untranslatable:
        try:
            tree = parse(text, OSSIE)
        except Untranslatable as error:
            raise ConversionError(
                f"relationships {side} key {dataset['name']}.{field_name}: {error}"
            ) from error
    while isinstance(tree, exp.Paren):
        tree = tree.this
    if not isinstance(tree, exp.Column) or tree.table or tree.db or tree.catalog:
        raise ConversionError(
            f"relationships {side} key {dataset['name']}.{field_name} must be a plain source "
            f"column; got {text!r}"
        )
    return tree.name


def _field(dataset: Mapping[str, Any], field_name: str) -> Mapping[str, Any]:
    key = name_key(field_name)
    for field in dataset.get("fields") or []:
        if name_key(field["name"]) == key:
            return field
    raise ConversionError(f"dataset {dataset['name']} has no field {field_name}")


def _member_sql(obj: Mapping[str, Any], path: str) -> str:
    entries = {
        entry["dialect"]: entry["expression"]
        for entry in obj["expression"].get("nonportable_dialects") or []
    }
    try:
        if DATABRICKS in entries:
            return entries[DATABRICKS]
        if obj["expression"].get("sql"):
            return translate(parse(obj["expression"]["sql"], OSSIE), DATABRICKS)
    except Untranslatable as error:
        raise ConversionError(f"{path}: {error}") from error
    unread = ", ".join(entries)
    raise ConversionError(
        f"{path}: no DATABRICKS entry and no sql"
        + (f"; the {unread} text is not read as Databricks SQL" if unread else "")
    )


_MAX_TEXT = 255


def _dimensions(
    root_key: str,
    tree: Mapping[str, list[tuple[str, Mapping[str, Any], bool]]],
    datasets: Mapping[str, dict[str, Any]],
    join_names: Mapping[str, str],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], str]]:
    """Dimensions and a map `(dataset_key, field_key) -> dimension name`."""
    order = _visit_order(root_key, tree)
    used: dict[str, str] = {}
    dimensions: list[dict[str, Any]] = []
    index: dict[tuple[str, str], str] = {}

    for dataset_key in order:
        dataset = datasets[dataset_key]
        alias = join_names[dataset_key]
        for field in dataset.get("fields") or []:
            path = f"datasets[{dataset['name']}].fields[{field['name']}]"
            expr_text = _dimension_expr(field, path, alias)
            name = _unique_dimension_name(field["name"], dataset["name"], used)
            index[(dataset_key, name_key(field["name"]))] = name
            item = {"name": name, "expr": expr_text}
            if field.get("description"):
                item["comment"] = field["description"]
            if field.get("label"):
                item["display_name"] = field["label"][:_MAX_TEXT]
            dimensions.append(item)
    return dimensions, index


def _visit_order(
    root_key: str, tree: Mapping[str, list[tuple[str, Mapping[str, Any], bool]]]
) -> list[str]:
    order = [root_key]
    frontier = [root_key]
    while frontier:
        parent = frontier.pop(0)
        for child_key, _relationship, _reverse in tree.get(parent, []):
            order.append(child_key)
            frontier.append(child_key)
    return order


def _unique_dimension_name(field_name: str, dataset_name: str, used: dict[str, str]) -> str:
    candidate = field_name
    if candidate.lower() in used:
        candidate = f"{dataset_name}_{field_name}"
    if candidate.lower() in used:
        raise ConversionError(
            f"dimension name {candidate!r} collides with {used[candidate.lower()]} on Databricks"
        )
    if candidate.lower() == _SOURCE:
        raise ConversionError(
            f"field {field_name!r} of {dataset_name} cannot be named source on Databricks"
        )
    used[candidate.lower()] = f"{dataset_name}.{field_name}"
    return candidate


def _dimension_expr(field: Mapping[str, Any], path: str, alias: str) -> str:
    text = _member_sql(field, path)
    if alias == _SOURCE:
        return text
    tree = parse(text, DATABRICKS)

    def rename(column: exp.Column) -> exp.Expression | None:
        if column.table or column.db or column.catalog:
            return None
        return exp.column(column.name, alias)

    return translate(renamed(tree, rename), DATABRICKS)


def _measures(
    model: Mapping[str, Any],
    *,
    root_key: str,
    root_dataset: Mapping[str, Any],
    reachable: set[str],
    dim_index: Mapping[tuple[str, str], str],
    datasets: Mapping[str, dict[str, Any]],
    result: Result,
) -> list[dict[str, Any]]:
    measures: list[dict[str, Any]] = []
    used: dict[str, str] = {dim_name.lower(): dim_name for dim_name in dim_index.values()}

    for metric in root_dataset.get("metrics") or []:
        path = f"datasets[{root_dataset['name']}].metrics[{metric['name']}]"
        try:
            text = _root_measure_sql(metric, root_dataset)
        except ConversionError as error:
            result.warn(WarningCode.METRIC_OMITTED, path, str(error))
            continue
        name = metric["name"]
        if name.lower() in used:
            result.warn(
                WarningCode.METRIC_OMITTED,
                path,
                f"measure name {name!r} collides with {used[name.lower()]}",
            )
            continue
        used[name.lower()] = path
        item = {"name": name, "expr": text}
        if metric.get("description"):
            item["comment"] = metric["description"]
        measures.append(item)

    for metric in model.get("metrics") or []:
        path = f"metrics[{metric['name']}]"
        try:
            text = _model_measure_sql(
                metric,
                root_key=root_key,
                reachable=reachable,
                dim_index=dim_index,
                datasets=datasets,
                measure_names={m["name"] for m in measures},
            )
        except _OmitMetric as error:
            result.warn(WarningCode.METRIC_OMITTED, path, str(error))
            continue
        except ConversionError as error:
            result.warn(WarningCode.METRIC_OMITTED, path, str(error))
            continue
        name = metric["name"]
        if name.lower() in used:
            result.warn(
                WarningCode.METRIC_OMITTED,
                path,
                f"measure name {name!r} collides with {used[name.lower()]}",
            )
            continue
        used[name.lower()] = path
        item = {"name": name, "expr": text}
        if metric.get("description"):
            item["comment"] = metric["description"]
        measures.append(item)

    for dataset_key, dataset in datasets.items():
        if dataset_key == root_key:
            continue
        for metric in dataset.get("metrics") or []:
            path = f"datasets[{dataset['name']}].metrics[{metric['name']}]"
            if dataset_key in reachable:
                result.warn(
                    WarningCode.METRIC_OMITTED,
                    path,
                    "dataset-scoped metrics of joined datasets are not measures of the "
                    "flattened root view",
                )
            else:
                result.warn(
                    WarningCode.METRIC_OMITTED,
                    path,
                    "dataset-scoped metric is outside the flattened view",
                )
    return measures


def _root_measure_sql(metric: Mapping[str, Any], root_dataset: Mapping[str, Any]) -> str:
    """DATABRICKS or translated sql for a root dataset metric, with dataset qualifier dropped."""
    entries = {
        entry["dialect"]: entry["expression"]
        for entry in metric["expression"].get("nonportable_dialects") or []
    }
    try:
        if DATABRICKS in entries:
            return entries[DATABRICKS]
        if metric["expression"].get("sql"):
            tree = parse(metric["expression"]["sql"], OSSIE)

            def rename(column: exp.Column) -> exp.Expression | None:
                if column.table.lower() == _SOURCE:
                    return None
                if column.table == root_dataset["name"]:
                    return exp.column(column.name)
                return None

            return translate(renamed(tree, rename), DATABRICKS)
    except Untranslatable as error:
        raise ConversionError(f"{error}") from error
    unread = ", ".join(entries)
    raise ConversionError(
        "no DATABRICKS entry and no sql"
        + (f"; the {unread} text is not read as Databricks SQL" if unread else "")
    )


class _OmitMetric(Exception):
    """A model metric does not belong on this flattened view."""


def _model_measure_sql(
    metric: Mapping[str, Any],
    *,
    root_key: str,
    reachable: set[str],
    dim_index: Mapping[tuple[str, str], str],
    datasets: Mapping[str, dict[str, Any]],
    measure_names: set[str],
) -> str:
    sql = metric["expression"].get("sql")
    if not sql:
        raise _OmitMetric("model-scoped metrics need a portable sql expression to flatten")
    try:
        tree = parse(sql, OSSIE)
    except Untranslatable as error:
        raise ConversionError(str(error)) from error

    referenced: set[str] = set()
    for column in columns(tree):
        parts = _column_parts(column)
        if len(parts) == 1:
            field_key = parts[0]
            if (root_key, field_key) in dim_index:
                referenced.add(root_key)
                continue
            if any(name_key(m) == field_key for m in measure_names):
                referenced.add(root_key)
                continue
            raise ConversionError(f"{column.sql()} does not resolve in the flattened view")
        if len(parts) != 2:
            raise ConversionError(f"{column.sql()} is not a dataset.member reference")
        dataset_key, member_key = parts
        if dataset_key not in datasets:
            raise ConversionError(f"{column.sql()} does not resolve")
        referenced.add(dataset_key)

    if root_key not in referenced:
        raise _OmitMetric("the metric does not read the root dataset")
    missing = referenced - reachable
    if missing:
        names = ", ".join(sorted(datasets[k]["name"] for k in missing))
        raise _OmitMetric(f"reads datasets outside the flattened star: {names}")

    measure_keys = {name_key(n) for n in measure_names}

    def rename(column: exp.Column) -> exp.Expression | None:
        parts = _column_parts(column)
        if len(parts) == 1:
            key = parts[0]
            if key in measure_keys:
                return exp.Anonymous(this="MEASURE", expressions=[exp.column(column.name)])
            dim = dim_index.get((root_key, key))
            return exp.column(dim) if dim else None
        dataset_key, member_key = parts
        dataset = datasets[dataset_key]
        for metric_item in dataset.get("metrics") or []:
            if name_key(metric_item["name"]) == member_key:
                if dataset_key == root_key and member_key in measure_keys:
                    return exp.Anonymous(
                        this="MEASURE", expressions=[exp.column(metric_item["name"])]
                    )
                raise ConversionError(
                    f"{column.sql()} is a dataset metric that is not a measure of this view"
                )
        dim = dim_index.get((dataset_key, member_key))
        if dim is None:
            raise ConversionError(f"{column.sql()} is not a dimension of the flattened view")
        return exp.column(dim)

    rewritten = renamed(tree, rename)
    rewritten = _agg_to_measure(rewritten)
    return translate(rewritten, DATABRICKS)


def _agg_to_measure(tree: exp.Expression) -> exp.Expression:
    def visit(node: exp.Expression) -> exp.Expression:
        if (
            isinstance(node, exp.Agg)
            and isinstance(node.this, exp.Anonymous)
            and node.this.name.upper() == "MEASURE"
        ):
            return node.this
        if isinstance(node, exp.Agg) and isinstance(node.this, exp.Column) and not node.this.table:
            return exp.Anonymous(this="MEASURE", expressions=[node.this.copy()])
        return node

    return tree.transform(visit)


def _column_parts(column: exp.Column) -> tuple[str, ...]:
    parts = []
    if column.catalog:
        parts.append(name_key(column.catalog))
    if column.db:
        parts.append(name_key(column.db))
    if column.table:
        parts.append(name_key(column.table))
    parts.append(name_key(column.name))
    return tuple(parts)
