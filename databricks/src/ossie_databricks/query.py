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

"""Compile a wide table (Layer 3) query over an Ossie model to Databricks SQL.

The model is not converted. The SQL creates a temporary metric view for each dataset that the
query reads, then runs one query over those views: the lowering of
`core-spec/wide_table_semantics.md`, Section 5. The relationships of the model give the plan of
the query: the home dataset of each metric, the path from it to the dataset of each dimension
and of the filter, and the keys of each step. Each home dataset is a branch. A branch starts at
the view of its home dataset and takes each step of its paths toward the side of one row, so no
row of the home dataset is repeated before the aggregation. It evaluates its metrics with
`MEASURE()`, at the grouping of the query. The branches are combined on their dimension values.
When a branch has no row for some dimension values, each of its measures takes its value over
no rows, which Databricks computes. So the compiler never reads the expression of a dataset
metric. The errors are those of Section 8, checked in the order of its table.

The view of a dataset is the one that `deploy` gives it (`metric_view.from_dataset`): each
expression is the `DATABRICKS` entry as it is written, or else the OSSIE_SQL_2026 expression,
translated. The compiler takes a model-scoped metric apart into its aggregates, so it reads
the `sql` of that metric only. The filter of a query is OSSIE_SQL_2026. An expression without
a verified Databricks form is an error.

Databricks compares names without regard to case, and Ossie compares a name that is not a
regular identifier with regard to case. So the compiler rejects datasets, members of a dataset
and output names that are distinct in Ossie and one name on Databricks. The name of a
temporary view is `<model>__<dataset>`. A dataset source of that name is an error, because the
view would hide it, and so is a branch of the query with that name.

A branch that joins two or more metric views needs Databricks Runtime 19.12 or later.

The compiler works on plain dicts:

- An entry is a dimension or a metric of the query: `text`, the normalized `parts` of its
  reference, its output name `name` (Section 3.3), and `key`, the normalized name.
- A ref is what a reference resolves to: `kind` (`field`, `dataset_metric` or
  `model_metric`), `dataset` (None for a model metric), and `item`.
- A component is an aggregate over one home dataset (Section 5.2), evaluated as one measure:
  `home`, `measure`, the column `column` of its value, and `definition`, the expression of a
  measure that the compiler adds to the view of the home dataset, or None.
- A metric is an `entry`, its `components`, and its `value`, an OSSIE_SQL_2026 tree in which
  a placeholder column stands for each component.
- A step is a relationship crossed from one dataset to another (Section 4): the tuple
  `(source, target, pairs)`, where `pairs` are the field names that it joins on.
"""

import json
import re
from collections.abc import Iterator, Mapping
from itertools import count
from typing import Any

from sqlglot import exp

from ossie_databricks import _ossie, metric_view
from ossie_databricks.expressions import (
    OSSIE,
    Untranslatable,
    databricks_sql,
    databricks_tree,
    name_identifier,
    parse,
)
from ossie_databricks.metric_view import name_key as _name_key
from ossie_databricks.metric_view import one_name_on_databricks
from ossie_databricks.result import ConversionError, Result

# A Layer 1 identifier, regular or in double quotes, and a reference of identifiers.
_IDENTIFIER = r'(?:[A-Za-z_][A-Za-z0-9_$]*|"(?:[^"]|"")+")'
_REFERENCE = re.compile(rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})*")

# A dataset source that names a table, a view or a metric view: one to three identifiers.
_SOURCE_IDENTIFIER = r"(?:[A-Za-z_][A-Za-z0-9_]*|`(?:[^`]|``)+`)"
_SOURCE_NAME = re.compile(rf"{_SOURCE_IDENTIFIER}(?:\.{_SOURCE_IDENTIFIER}){{0,2}}")

# The table of the placeholder columns that stand for the components of a metric.
_COMPONENT = "__component"

# The clauses of an aggregate call, each of which holds the call as `this`.
_CLAUSES = (exp.Filter, exp.WithinGroup)
# Ossie aggregates that sqlglot keeps as plain function calls.
_AGGREGATE_CALLS = frozenset({"APPROX_PERCENTILE"})


class QueryError(ConversionError):
    """An error of Section 8. `code` is its code, such as `E_NO_PATH`."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def compile_ossie_wide_table_query(
    ossie_model: str | Mapping[str, Any], query: str | Mapping[str, Any]
) -> Result[list[str]]:
    """The Databricks SQL statements that answer `query`, in the order to run them.

    `query` is a wide table query in the JSON binding of Section 3.7, as text or parsed. The
    statements create a temporary metric view `<model>__<dataset>` for each dataset that the
    query reads, and end with the query. Raises `QueryError` for an error of Section 8, and
    `ConversionError` for a model that the SQL cannot evaluate: a dataset that the query reads
    has a query as its source, or a field or a metric that Databricks cannot evaluate.
    """
    model = _ossie.load(ossie_model)
    _ossie.check(model, "the input")
    index = _index(model)
    sql, components, datasets = _lower(index, _parse_query(query))
    result: Result[list[str]] = Result([])
    views = {_view(model, index["datasets"][key]).name.lower() for key in datasets}
    for key in datasets:
        dataset = index["datasets"][key]
        view = metric_view.from_dataset(dataset, result)
        if not _SOURCE_NAME.fullmatch(view["source"]):
            raise ConversionError(
                f"the source of dataset {dataset['name']} is a query; a wide table query reads "
                "tables, views and metric views only"
            )
        source = exp.to_table(view["source"], dialect="databricks")
        if not source.db and source.name.lower() in views:
            raise ConversionError(
                f"the source of dataset {dataset['name']} has the name of a temporary view of "
                f"the query, {source.name}, which would hide it"
            )
        added = [
            {"name": c["measure"], "expr": c["definition"]}
            for c in components
            if c["home"] == key and c["definition"] is not None
        ]
        if added:
            view["measures"] = [*view.get("measures", []), *added]
        definition = _ossie.dump(view)
        if "$$" in definition:
            raise ConversionError(f"the metric view of {dataset['name']} contains $$")
        name = databricks_sql(_view(model, dataset))
        result.value.append(
            f"CREATE OR REPLACE TEMPORARY VIEW {name} WITH METRICS LANGUAGE YAML AS $$\n"
            f"{definition}$$"
        )
    result.value.append(sql)
    return result


# Identifiers (Layer 1, "Namespacing and Identifier Resolution").


def _key(identifier: str) -> str:
    """The normalized form of an identifier as a query writes it."""
    if identifier.startswith('"'):
        return identifier[1:-1].replace('""', '"')
    return identifier.upper()


def _column_key(column: exp.Column) -> tuple[str, ...]:
    return tuple(part.this if part.quoted else part.this.upper() for part in column.parts)


# The query (Section 3).


def _invalid(detail: str) -> QueryError:
    return QueryError("E_INVALID_QUERY", detail)


def _parse_query(query: str | Mapping[str, Any]) -> dict[str, Any]:
    """The dimensions and metrics of a query, as entries, and its filters."""
    if isinstance(query, str):

        def no_duplicates(pairs):
            keys = [key for key, _ in pairs]
            for key in keys:
                if keys.count(key) > 1:
                    raise _invalid(f"duplicate key {json.dumps(key)}")
            return dict(pairs)

        try:
            query = json.loads(query, object_pairs_hook=no_duplicates)
        except json.JSONDecodeError as error:
            raise _invalid(f"not JSON: {error.msg}") from None
    if not isinstance(query, Mapping):
        raise _invalid("a query must be an object")
    for key in query:
        if key not in ("dimensions", "metrics", "filters"):
            raise _invalid(f"unsupported key {json.dumps(key)}")
    dimensions = _entries(query, "dimensions", "field")
    metrics = _entries(query, "metrics", "metric")
    texts = query.get("filters", [])
    if not isinstance(texts, list):
        raise _invalid("filters must be an array")
    conditions = [_filter(text) for text in texts]
    return {
        "dimensions": dimensions,
        "metrics": metrics,
        "filter_count": len(conditions),
        "filter": conditions[0] if conditions else None,
        "filter_text": texts[0] if texts else None,
    }


def _filter(text: Any) -> exp.Expression:
    if not isinstance(text, str):
        raise _invalid(f"a filter must be a string: {json.dumps(text)}")
    try:
        condition = parse(text, OSSIE)
    except Untranslatable:
        condition = None
    if condition is None or not _is_condition(condition) or condition.find(exp.Query):
        raise _invalid(f"filter is not a boolean expression: {text}")
    return condition


def _entries(query: Mapping[str, Any], part: str, key: str) -> list[dict[str, Any]]:
    items = query.get(part, [])
    if not isinstance(items, list):
        raise _invalid(f"{part} must be an array")
    entries = []
    for item in items:
        alias = None
        if isinstance(item, Mapping):
            for name in item:
                if name not in (key, "alias"):
                    raise _invalid(f"unsupported key {json.dumps(name)} in {part}")
            if key not in item:
                raise _invalid(f"an object in {part} must have {json.dumps(key)}")
            if "alias" in item:
                alias = item["alias"]
                if not (isinstance(alias, str) and re.fullmatch(_IDENTIFIER, alias)):
                    raise _invalid(f"alias must be an identifier: {json.dumps(alias)}")
            item = item[key]
        if not isinstance(item, str) or not _REFERENCE.fullmatch(item):
            raise _invalid(f"not a reference in {part}: {json.dumps(item)}")
        parts = re.findall(_IDENTIFIER, item)
        name = alias if alias is not None else parts[-1]
        entries.append(
            {
                "text": item,
                "parts": tuple(_key(p) for p in parts),
                "name": name[1:-1].replace('""', '"') if name.startswith('"') else name,
                "key": _key(name),
            }
        )
    return entries


def _is_condition(node: exp.Expression, index: dict[str, Any] | None = None) -> bool:
    """Check predicate positions, leaving value operands to their own operators.

    The initial syntax check defers field types until name resolution. In
    particular, a simple CASE compares its input to values, while a searched
    CASE tests predicates. Both forms must return booleans in a filter.
    """
    # A comparison can hide a condition in a value operand, for example
    # IF(amount, 1, 0) = 1. SQLGlot also represents each WHEN as an If.
    pending = [node]
    for child in node.walk():
        if isinstance(child, exp.If):
            if child.arg_key == "ifs" and child.parent.this is not None:
                continue  # Simple CASE compares values.
            pending.append(child.this)
        elif isinstance(child, (exp.Not, exp.Connector)):
            pending.append(child)
    seen = set()
    while pending:
        part = pending.pop()
        if id(part) in seen:
            continue
        seen.add(id(part))
        if isinstance(part, exp.Column):
            if index is not None:
                ref = _resolve(index, _column_key(part))
                if ref and ref["item"].get("datatype") not in (None, "Boolean"):
                    return False
        elif _is_aggregate_call(part):
            # Let _check_filter report E_AGGREGATE_IN_WHERE as before.
            continue
        elif isinstance(part, exp.Cast):
            if not part.to.is_type(exp.DataType.Type.BOOLEAN):
                return False
        elif isinstance(part, (exp.Paren, exp.Not, exp.Nullif)):
            pending.append(part.this)
        elif isinstance(part, exp.Connector):
            pending.extend((part.this, part.expression))
        elif isinstance(part, exp.Case):
            for branch in part.args["ifs"]:
                pending.append(branch.args["true"])
            if part.args.get("default") is not None:
                pending.append(part.args["default"])
        elif isinstance(part, (exp.If, exp.Nvl2)):
            pending.extend((part.args.get("true"), part.args.get("false")))
        elif isinstance(part, exp.Coalesce):
            pending.extend([part.this, *part.expressions])
        elif isinstance(part, exp.Anonymous) and part.name.upper() in ("ISNULL", "ISNOTNULL"):
            continue
        elif not isinstance(
            part,
            (
                exp.Predicate,
                exp.Boolean,
                exp.Null,
                exp.Window,
                exp.IsNan,
                exp.StartsWith,
                exp.EndsWith,
                exp.Contains,
            ),
        ):
            return False
    return True


# The model.


def _index(model: dict[str, Any]) -> dict[str, Any]:
    """The datasets and the metrics of the model by normalized name, and the steps of paths.

    A step crosses a ManyToOne or OneToOne relationship from `from` to `to`, and a OneToMany or
    OneToOne relationship from `to` to `from`. `paths` caches `_paths`.
    """
    steps: dict[str, list[tuple]] = {}
    for r in model.get("relationships") or []:
        source, target = _name_key(r["from"]), _name_key(r["to"])
        if source == target:
            continue
        pairs = tuple(zip(r["from_columns"], r["to_columns"], strict=True))
        cardinality = r.get("cardinality") or "ManyToOne"
        if cardinality in ("ManyToOne", "OneToOne"):
            steps.setdefault(source, []).append((source, target, pairs))
        if cardinality in ("OneToMany", "OneToOne"):
            backward = tuple((b, a) for a, b in pairs)
            steps.setdefault(target, []).append((target, source, backward))
    return {
        "model": model,
        "datasets": _by_name(model["datasets"], "datasets"),
        "metrics": _by_name(model.get("metrics") or [], "metrics"),
        "steps": steps,
        "paths": {},
    }


def _by_name(items: list[dict[str, Any]], what: str) -> dict[str, dict[str, Any]]:
    """The items by their normalized name. Ossie compares regular names without regard to case."""
    named: dict[str, dict[str, Any]] = {}
    for item in items:
        key = _name_key(item["name"])
        if key in named:
            raise ConversionError(
                f"the {what} {named[key]['name']} and {item['name']} are one name in Ossie"
            )
        named[key] = item
    return named


def _resolve(index: dict[str, Any], parts: tuple[str, ...]) -> dict[str, Any] | None:
    """The ref of a reference, or None if it does not resolve."""
    if len(parts) == 1:
        metric = index["metrics"].get(parts[0])
        return {"kind": "model_metric", "dataset": None, "item": metric} if metric else None
    dataset = index["datasets"].get(parts[0]) if len(parts) == 2 else None
    if dataset is None:
        return None
    for kind, items in (("field", "fields"), ("dataset_metric", "metrics")):
        for item in dataset.get(items) or []:
            if _name_key(item["name"]) == parts[1]:
                return {"kind": kind, "dataset": dataset, "item": item}
    return None


def _dataset_key(ref: dict[str, Any]) -> str:
    """The normalized name of the dataset of a field or a dataset metric."""
    return _name_key(ref["dataset"]["name"])


def _ref_column(ref: dict[str, Any]) -> exp.Column:
    """A field or a dataset metric, as a column of the view of its dataset."""
    return exp.column(name_identifier(ref["item"]["name"]), _alias(ref["dataset"]))


def _label(ref: dict[str, Any]) -> str:
    if ref["dataset"] is None:
        return ref["item"]["name"]
    return f"{ref['dataset']['name']}.{ref['item']['name']}"


def _paths(index: dict[str, Any], start: str) -> dict[str, list[list[tuple]]]:
    """Each path from `start` that repeats no dataset, by the dataset where it ends."""
    if start not in index["paths"]:
        found: dict[str, list[list[tuple]]] = {}

        def walk(node: str, path: list[tuple], seen: set[str]) -> None:
            found.setdefault(node, []).append(path)
            for step in index["steps"].get(node, []):
                target = step[1]
                if target not in seen:
                    walk(target, [*path, step], seen | {target})

        walk(start, [], {start})
        index["paths"][start] = found
    return index["paths"][start]


def _reaches(index: dict[str, Any], source: str, target: str) -> bool:
    return target in _paths(index, source)


def _name(index: dict[str, Any], key: str) -> str:
    return index["datasets"][key]["name"]


def _alias(dataset: Mapping[str, Any]) -> exp.Identifier:
    return name_identifier(dataset["name"])


def _view(model: Mapping[str, Any], dataset: Mapping[str, Any]) -> exp.Table:
    return exp.table_(name_identifier(f"{model['name']}__{dataset['name']}"))


def _parse(metric: Mapping[str, Any], what: str) -> exp.Expression:
    """The `sql` of a model-scoped metric, parsed.

    The compiler takes the expression apart into its aggregates, so it cannot use a
    `DATABRICKS` entry as it is written, and it does not rewrite Databricks SQL.
    """
    text = metric["expression"].get("sql")
    if text is None:
        raise ConversionError(
            f"{what} has no sql; a wide table query reads no other expression of a "
            "model-scoped metric"
        )
    try:
        return parse(text, OSSIE)
    except Untranslatable as error:
        raise ConversionError(f"{what}: {error}") from None


def _databricks(tree: exp.Expression) -> exp.Expression:
    """An OSSIE_SQL_2026 tree as a Databricks tree for `databricks_sql`."""
    try:
        return databricks_tree(tree)
    except Untranslatable as error:
        raise ConversionError(f"{tree.sql()} has {error}") from None


# Aggregates.


def _is_measure(node: exp.Expression) -> bool:
    """`AGG(m)` or `MEASURE(m)`."""
    return isinstance(node, exp.Agg) or (
        isinstance(node, exp.Anonymous) and node.name.upper() == "MEASURE"
    )


def _is_aggregate_call(node: exp.Expression) -> bool:
    """An aggregate function, `AGG(m)` or `MEASURE(m)`, without its clauses."""
    if isinstance(node, exp.Anonymous) and node.name.upper() in _AGGREGATE_CALLS:
        return True
    return isinstance(node, exp.AggFunc) or _is_measure(node)


def _measured(node: exp.Expression) -> exp.Expression:
    return node.this if isinstance(node, exp.Agg) else node.expressions[0]


def _is_aggregate(node: exp.Expression) -> bool:
    """Whether `node` is an aggregate call, with its WITHIN GROUP and FILTER clauses if any."""
    call = node
    while isinstance(call, _CLAUSES):
        call = call.this
    if not _is_aggregate_call(call):
        return False
    return not (isinstance(node.parent, _CLAUSES) and node.arg_key == "this")


def _within_aggregate(node: exp.Expression) -> bool:
    parent = node.parent
    while parent is not None:
        if _is_aggregate(parent):
            return True
        parent = parent.parent
    return False


def _aggregates(tree: exp.Expression) -> list[exp.Expression]:
    """Each aggregate call of `tree` that is not within another one."""
    return [n for n in tree.walk() if _is_aggregate(n) and not _within_aggregate(n)]


def _is_windowed(call: exp.Expression) -> bool:
    """Whether `call` is the function of a window, possibly through a FILTER or WITHIN GROUP."""
    node = call
    wrappers = (exp.Filter, exp.WithinGroup, exp.IgnoreNulls, exp.RespectNulls)
    while isinstance(node.parent, wrappers) and node.arg_key == "this":
        node = node.parent
    return isinstance(node.parent, exp.Window) and node.arg_key == "this"


# The lowering (Section 5).


def _lower(
    index: dict[str, Any], query: dict[str, Any]
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """The final query, the components of its metrics, and the datasets that it reads."""
    if query["filter_count"] > 1:
        raise QueryError(
            "E_DEFERRED_MULTIPLE_FILTERS",
            f"the query has {query['filter_count']} filters; this version allows at most one",
        )
    if not query["dimensions"] and not query["metrics"]:
        raise QueryError(
            "E_EMPTY_AGGREGATION_QUERY", "the query has neither dimensions nor metrics"
        )
    dimensions, refs, columns = _resolve_query(index, query)
    filter_dataset, condition = _check_filter(index, query, columns)
    _check_names(query)
    parsed = [
        _parse(r["item"], f"metric {_label(r)}") if r["kind"] == "model_metric" else None
        for _, r in refs
    ]
    _check_model_metrics(
        index, [(r, p) for (_, r), p in zip(refs, parsed, strict=True) if p is not None]
    )
    taken = {e["key"] for e in (*query["dimensions"], *query["metrics"])}
    numbers = count(1)
    metrics = [
        _metric(index, e, r, p, taken, numbers) for (e, r), p in zip(refs, parsed, strict=True)
    ]
    homes, joins = _check_paths(index, dimensions, metrics, filter_dataset)
    used = {*homes, *(step[1] for home in homes for step in joins[home])}
    datasets = [key for key in index["datasets"] if key in used]
    # A branch with the name of a temporary view would hide the view.
    views = [_view(index["model"], index["datasets"][key]).name for key in datasets]
    branches = [f"{kind}_{_name(index, home)}" for home in homes for kind in "be"]
    for what, names in (
        ("datasets", [_name(index, key) for key in datasets]),
        ("output names", [e["name"] for e in (*query["dimensions"], *query["metrics"])]),
        ("relations", [*views, *branches]),
    ):
        pairs = one_name_on_databricks(names)
        if pairs:
            raise ConversionError(f"the {what} {', '.join(pairs)} are one name on Databricks")
    select = _sql(index, condition, dimensions, metrics, homes, joins, taken)
    components = [c for m in metrics for c in m["components"]]
    return databricks_sql(select, pretty=True), components, datasets


# Section 8, rows 4 to 6.


def _resolve_query(index: dict[str, Any], query: dict[str, Any]):
    """Each dimension and metric with its ref, and the ref of each column of the filter."""
    unresolved = []

    def resolve(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        ref = _resolve(index, entry["parts"])
        if ref is None:
            unresolved.append(entry["text"])
        return entry, ref

    dimensions = [resolve(e) for e in query["dimensions"]]
    metrics = [resolve(e) for e in query["metrics"]]
    columns = []
    if query["filter"] is not None:
        for c in query["filter"].find_all(exp.Column):
            ref = _resolve(index, _column_key(c))
            if ref is None:
                unresolved.append(c.sql())
            columns.append(ref)
    if unresolved:
        raise QueryError("E_NAME_NOT_FOUND", f"{unresolved[0]} does not resolve")
    for e, r in dimensions:
        if r["kind"] != "field":
            raise QueryError("E_METRIC_IN_DIMENSIONS", f"dimension {e['text']} is a metric")
    for e, r in metrics:
        if r["kind"] == "field":
            raise QueryError("E_FIELD_IN_METRICS", f"metric {e['text']} is a field")
    return dimensions, metrics, columns


# Rows 7 to 9.


def _check_filter(index: dict[str, Any], query: dict[str, Any], columns: list[dict[str, Any]]):
    """The dataset of the filter, and the filter over the views, or None and None."""
    condition, text = query["filter"], query["filter_text"]
    if condition is None:
        return None, None
    for node in condition.walk():
        if _is_aggregate_call(node) and not _is_windowed(node):
            raise QueryError("E_AGGREGATE_IN_WHERE", f"filter has an aggregate: {text}")
    for r in columns:
        if r["kind"] != "field":
            raise QueryError(
                "E_AGGREGATE_IN_WHERE", f"filter references metric {_label(r)}: {text}"
            )
    if not _is_condition(condition, index):
        raise _invalid(f"filter is not a boolean expression: {text}")
    if condition.find(exp.Window):
        raise QueryError("E_WINDOW_IN_WHERE", f"filter has a window function: {text}")
    datasets = list(dict.fromkeys(_dataset_key(r) for r in columns))
    if len(datasets) > 1:
        names = ", ".join(_name(index, d) for d in datasets)
        raise QueryError("E_CROSS_DATASET_FILTER", f"filter reads datasets {names}: {text}")

    def qualify(node: exp.Expression) -> exp.Expression:
        # The view of each dataset has the alias of the dataset's name.
        if isinstance(node, exp.Column):
            return _ref_column(_resolve(index, _column_key(node)))
        return node

    return (datasets[0] if datasets else None), condition.transform(qualify)


# Row 10.


def _check_names(query: dict[str, Any]) -> None:
    seen: dict[str, dict[str, Any]] = {}
    for e in (*query["dimensions"], *query["metrics"]):
        if e["key"] in seen:
            raise QueryError(
                "E_NAME_COLLISION",
                f"{seen[e['key']]['text']} and {e['text']} have output name {e['name']}",
            )
        seen[e["key"]] = e


# Rows 11 to 13.


def _check_model_metrics(index: dict[str, Any], metrics: list[tuple]) -> None:
    """Check each model metric of the query, given as its ref and its parsed expression."""
    for r, tree in metrics:
        for c in tree.find_all(exp.Column):
            # A column of a window's PARTITION BY or ORDER BY is row 12.
            if not _within_aggregate(c) and not c.find_ancestor(exp.Window):
                raise QueryError(
                    "E_UNAGGREGATED_FINER_GRAIN_REFERENCE",
                    f"metric {_label(r)} has {c.sql()} outside every aggregate",
                )
    for r, tree in metrics:
        if tree.find(exp.Window):
            raise QueryError(
                "E_DEFERRED_WINDOWED_METRIC", f"metric {_label(r)} has a window function"
            )
    for r, tree in metrics:
        for node in _aggregates(tree):
            _home(index, r, node)
    for r, tree in metrics:
        if not _aggregates(tree):
            raise ConversionError(f"metric {_label(r)} has no aggregate")


def _home(index: dict[str, Any], metric: dict[str, Any], node: exp.Expression) -> str:
    """The home dataset of an aggregate of a model-scoped metric."""
    # The sort key of WITHIN GROUP is an argument of the call.
    call = node.this if isinstance(node, exp.Filter) else node
    datasets = _datasets(index, metric, call)
    if len(datasets) != 1:
        names = ", ".join(_name(index, d) for d in datasets)
        reads = f"datasets {names}" if datasets else "no dataset"
        raise QueryError(
            "E_AMBIGUOUS_MEASURE_GRAIN",
            f"in metric {_label(metric)}, the arguments of {node.sql()} read {reads}",
        )
    home = datasets[0]
    if isinstance(node, exp.Filter) and set(_datasets(index, metric, node.expression)) - {home}:
        raise QueryError(
            "E_AMBIGUOUS_MEASURE_GRAIN",
            f"in metric {_label(metric)}, the FILTER of {node.sql()} reads a dataset other "
            f"than {_name(index, home)}",
        )
    return home


def _datasets(index: dict[str, Any], metric: dict[str, Any], tree: exp.Expression) -> list[str]:
    datasets = []
    for c in tree.find_all(exp.Column):
        ref = _resolve(index, _column_key(c))
        if ref is None or ref["dataset"] is None:
            raise ConversionError(f"metric {_label(metric)}: {c.sql()} does not resolve")
        datasets.append(_dataset_key(ref))
    return list(dict.fromkeys(datasets))


# Section 5.2.


def _metric(
    index: dict[str, Any],
    entry: dict[str, Any],
    ref: dict[str, Any],
    tree: exp.Expression | None,
    taken: set[str],
    numbers: Iterator[int],
) -> dict[str, Any]:
    """A metric of the query, with a component for each of its aggregates."""
    if ref["kind"] == "dataset_metric":
        component = _component(_dataset_key(ref), ref["item"]["name"], entry["name"])
        return {"entry": entry, "components": [component], "value": _placeholder(0)}
    components: list[dict[str, Any]] = []

    def replace(node: exp.Expression) -> exp.Expression:
        if not _is_aggregate(node):
            return node
        home = _home(index, ref, node)
        column = _fresh(index, home, taken, numbers)
        if _is_measure(node):
            measured = _resolve(index, _column_key(_measured(node)))
            if measured is None or measured["kind"] != "dataset_metric":
                raise ConversionError(f"metric {_label(ref)}: {node.sql()} is not a dataset metric")
            components.append(_component(home, measured["item"]["name"], column))
        else:
            # The aggregate becomes a measure of the view of its home dataset. There, an
            # unqualified name is the dimension of that name, which is the field.
            definition = node.copy()
            for c in list(definition.find_all(exp.Column)):
                field = _resolve(index, _column_key(c))
                if field["kind"] != "field":
                    raise ConversionError(
                        f"metric {_label(ref)}: {c.sql()} in {node.sql()} is a metric, not a "
                        "field; AGG evaluates a metric"
                    )
                c.replace(exp.column(name_identifier(field["item"]["name"])))
            text = databricks_sql(_databricks(definition))
            components.append(_component(home, column, column, text))
        return _placeholder(len(components) - 1)

    return {"entry": entry, "components": components, "value": tree.copy().transform(replace)}


def _component(
    home: str, measure: str, column: str, definition: str | None = None
) -> dict[str, Any]:
    return {"home": home, "measure": measure, "column": column, "definition": definition}


def _placeholder(position: int) -> exp.Column:
    return exp.column(str(position), _COMPONENT)


def _homes(metric: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(c["home"] for c in metric["components"]))


def _fresh(index: dict[str, Any], home: str, taken: set[str], numbers: Iterator[int]) -> str:
    """A component name that the query and the home dataset do not use."""
    dataset = index["datasets"][home]
    items = [*(dataset.get("fields") or []), *(dataset.get("metrics") or [])]
    members = {_name_key(item["name"]) for item in items}
    for number in numbers:
        name = f"c{number}"
        if name.upper() not in taken | members | {"PRESENT"}:
            taken.add(name.upper())
            return name
    raise AssertionError("numbers is infinite")


# Rows 14 to 18.


def _check_paths(index: dict[str, Any], dimensions, metrics, filter_dataset: str | None):
    """The home dataset of each branch, and the steps of its join tree (Section 5.4)."""
    targets = [_dataset_key(r) for _, r in dimensions]

    def reaches(metric: dict[str, Any], target: str) -> bool:
        return all(_reaches(index, home, target) for home in _homes(metric))

    if metrics:
        first = metrics[0]["entry"]["text"]
        for (e, _), target in zip(dimensions, targets, strict=True):
            if not any(reaches(x, target) for x in metrics):
                raise QueryError(
                    "E_NO_PATH",
                    f"metric {first} does not reach {_name(index, target)}, the dataset of "
                    f"dimension {e['text']}, and nor does any other metric",
                )
        for (e, _), target in zip(dimensions, targets, strict=True):
            for x in metrics:
                if not reaches(x, target):
                    raise QueryError(
                        "E_PARTIAL_DIMENSION_REACHABILITY",
                        f"metric {x['entry']['text']} does not reach {_name(index, target)}, "
                        f"the dataset of dimension {e['text']}",
                    )
        homes = list(dict.fromkeys(home for x in metrics for home in _homes(x)))
    else:
        datasets = list(dict.fromkeys(targets))
        anchors = [a for a in datasets if all(_reaches(index, a, d) for d in datasets)]
        if not anchors:
            names = ", ".join(_name(index, d) for d in datasets)
            raise QueryError("E_NO_ANCHOR", f"none of the datasets {names} reaches the others")
        if len(anchors) == 1 and filter_dataset and not _reaches(index, anchors[0], filter_dataset):
            raise QueryError(
                "E_UNSUPPORTED_FILTER_PATH",
                f"the anchor {_name(index, anchors[0])} does not reach "
                f"{_name(index, filter_dataset)}, the dataset of the filter",
            )
        if len(anchors) > 1:
            names = ", ".join(_name(index, a) for a in anchors)
            raise QueryError("E_AMBIGUOUS_PATH", f"datasets {names} qualify as the anchor")
        homes = anchors
    if filter_dataset is not None:
        targets.append(filter_dataset)
        for x in metrics:
            if not reaches(x, filter_dataset):
                raise QueryError(
                    "E_UNSUPPORTED_FILTER_PATH",
                    f"metric {x['entry']['text']} does not reach "
                    f"{_name(index, filter_dataset)}, the dataset of the filter",
                )
    return homes, {home: _join_tree(index, home, targets) for home in homes}


def _join_tree(index: dict[str, Any], home: str, targets: list[str]) -> list[tuple]:
    """The steps of a branch, in join order. Two paths to a joined dataset are row 18."""
    paths = _paths(index, home)
    steps: list[tuple] = []
    joined = {home}
    for target in targets:
        for step in paths[target][0]:
            reached = step[1]
            if len(paths[reached]) > 1:
                raise QueryError(
                    "E_AMBIGUOUS_PATH",
                    f"{len(paths[reached])} paths lead from {_name(index, home)} to "
                    f"{_name(index, reached)}",
                )
            if reached not in joined:
                joined.add(reached)
                steps.append(step)
    return steps


# The SQL.


def _relation(index: dict[str, Any], key: str) -> exp.Expression:
    """The view of a dataset, with the dataset's name as its alias."""
    dataset = index["datasets"][key]
    return exp.alias_(_view(index["model"], dataset), _alias(dataset), table=True)


def _measure_call(index: dict[str, Any], component: dict[str, Any]) -> exp.Expression:
    dataset = index["datasets"][component["home"]]
    argument = exp.column(name_identifier(component["measure"]), _alias(dataset))
    return exp.Anonymous(this="MEASURE", expressions=[argument])


def _branch(index, condition, dimensions, home: str, steps, names, items) -> exp.Select:
    """The SELECT of a branch: its dimensions, with the given names, then `items`."""
    columns = [_named(_ref_column(r), name) for (_, r), name in zip(dimensions, names, strict=True)]
    select = exp.select(*columns, *items).from_(_relation(index, home))
    for source, target, pairs in steps:
        left, right = _alias(index["datasets"][source]), _alias(index["datasets"][target])
        on = exp.and_(
            *(
                exp.column(name_identifier(a), left.copy()).eq(
                    exp.column(name_identifier(b), right.copy())
                )
                for a, b in pairs
            )
        )
        select = select.join(_relation(index, target), on=on, join_type="LEFT")
    if condition is not None:
        select = select.where(_databricks(condition))
    if dimensions:
        select = select.group_by(*(_ref_column(r) for _, r in dimensions))
    return select


def _value(metric: dict[str, Any], value) -> exp.Expression:
    """The Databricks value of a metric, with `value(component)` for each component."""

    def replace(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column) and node.table == _COMPONENT:
            return value(metric["components"][int(node.name)])
        return node

    skeleton = _databricks(metric["value"])
    return _named(skeleton.transform(replace), name_identifier(metric["entry"]["name"]))


def _sql(index, condition, dimensions, metrics, homes, joins, taken: set[str]) -> exp.Select:
    outputs = [name_identifier(e["name"]) for e, _ in dimensions]
    if len(homes) == 1:
        items = [_value(x, lambda c: _measure_call(index, c)) for x in metrics]
        return _branch(index, condition, dimensions, homes[0], joins[homes[0]], outputs, items)

    # Several branches (Section 5.5). In the branches, a column has its output name unless
    # another column has the name, compared without regard to case as Databricks does.
    used: set[str] = set()

    def column(name: str, prefix: str) -> exp.Identifier:
        if name.lower() in used:
            n = 1
            while f"{prefix}{n}" in used or f"{prefix}{n}".upper() in taken:
                n += 1
            name = f"{prefix}{n}"
        used.add(name.lower())
        return name_identifier(name)

    components = [c for x in metrics for c in x["components"]]
    keys = [column(e["name"], "k") for e, _ in dimensions]
    present = column("present", "present")
    names = {id(c): column(c["column"], "c") for c in components}
    branches = {home: name_identifier(f"b_{_name(index, home)}") for home in homes}
    empties = {home: name_identifier(f"e_{_name(index, home)}") for home in homes}

    def measures(home: str) -> list[exp.Expression]:
        calls = [(c, _measure_call(index, c)) for c in components if c["home"] == home]
        return [exp.alias_(call, names[id(c)]) for c, call in calls]

    ctes = []
    for home in homes:
        items = measures(home)
        if dimensions:
            items.insert(0, exp.alias_(exp.Literal.number(1), present))
        ctes.append(
            (branches[home], _branch(index, condition, dimensions, home, joins[home], keys, items))
        )
    if dimensions:
        # The value of each measure over no rows: without GROUP BY, an aggregation gives one
        # row, also over no rows.
        for home in homes:
            empty = exp.select(*measures(home)).from_(_relation(index, home)).where(exp.false())
            ctes.append((empties[home], empty))

    def value(c: dict[str, Any]) -> exp.Expression:
        branch = branches[c["home"]]
        result = exp.column(names[id(c)].copy(), branch.copy())
        if not dimensions:
            return result
        # A branch without a row for a key takes the value of each measure over no rows.
        missing = exp.column(present.copy(), branch.copy()).is_(exp.null())
        empty = exp.column(names[id(c)].copy(), empties[c["home"]].copy())
        return exp.Case(ifs=[exp.If(this=missing, true=empty)], default=result)

    def merged(key: exp.Identifier, earlier: list[exp.Identifier]) -> exp.Expression:
        # The key of the rows that the earlier branches give: the value of the branch that
        # has the row, as the other branches pad it with NULL.
        columns = [exp.column(key.copy(), branch.copy()) for branch in earlier]
        if len(columns) == 1:
            return columns[0]
        return exp.Coalesce(this=columns[0], expressions=columns[1:])

    order = [branches[home] for home in homes]
    items = [_named(merged(k, order), name) for k, name in zip(keys, outputs, strict=True)]
    items += [_value(x, value) for x in metrics]
    select = exp.select(*items).from_(exp.table_(order[0].copy()))
    for i, branch in enumerate(order[1:], start=1):
        if not dimensions:
            # Without dimensions, each branch has one row.
            select = select.join(exp.table_(branch.copy()), join_type="CROSS")
            continue
        # Each branch matches the merged key of the branches before it, so that a key that
        # several branches give stays one row (Section 5.5, Appendix B.2).
        on = exp.and_(
            *(
                exp.NullSafeEQ(
                    this=merged(k, order[:i]), expression=exp.column(k.copy(), branch.copy())
                )
                for k in keys
            )
        )
        select = select.join(exp.table_(branch.copy()), on=on, join_type="FULL")
    if dimensions:
        for home in homes:
            select = select.join(exp.table_(empties[home].copy()), join_type="CROSS")
    for name, cte in ctes:
        select = select.with_(name, as_=cte)
    return select


def _named(value: exp.Expression, name: exp.Identifier) -> exp.Expression:
    """`value` named `name`, without AS if it is a column of that name."""
    if isinstance(value, exp.Column) and value.name == name.name:
        return value
    return exp.alias_(value, name.copy())
