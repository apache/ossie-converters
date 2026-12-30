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

"""Ossie semantic model -> PhoenixAI Semantic View DDL.

Each dataset `X` of model `M` becomes a base Semantic View `M__X`: its fields are its
dimensions, its declared keys its PRIMARY and UNIQUE entities and its grain, and each
relationship whose many side it is a FOREIGN REFERENCES entity. A dataset that declares no key
takes all its fields as its grain and one UNIQUE entity. The relationships split the datasets
into components (trees). A component of one dataset is queried through its base Semantic
View, which carries all its metrics. A component of several datasets gets a main Semantic View
that joins the base Semantic Views with FULL OUTER JOIN ... WITH SEMANTIC and publishes every
field and metric of the component except the window metrics; each aggregate goes to the base
Semantic View of the dataset whose rows it reads, and what combines aggregates of several
datasets stays in the main Semantic View. A window (of a dataset-scoped metric, or read
through AGG) is computed in its dataset's base Semantic View only, since the groups the main
Semantic View's FULL OUTER JOIN adds would change its values. Every view is
`reaggregate: true`, and no contract type is written: CREATE infers them.

Metrics follow Ossie's Layer 3 query semantics (wide_table_semantics.md): each aggregate of a
model-scoped metric is an aggregate term (Layer 3's "component", not a component of datasets)
of the one dataset its arguments read. A model-scoped metric that Layer 3 rejects (Section 5.2)
is left out: one with a window function, an unaggregated field, an aggregate whose arguments
read several datasets or none, or an aggregate whose FILTER reads another dataset.

The conversion reads only the document, never a catalog, so the same model and options give the
same DDL anywhere. What needs the catalog (that a source and its columns exist, their types,
nullability) is left to the server, which checks it when the DDL is run.

An element that cannot be converted is left out with a warning, and so is everything that
depends on it; the rest still converts. Datasets, fields, metrics and relationships are
processed in name order, so reordering the document's arrays does not change the DDL.
"""

from __future__ import annotations

import heapq
import re
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import TokenType

from ossie_phoenixai import _ossie
from ossie_phoenixai.expressions import (
    ANSI,
    OSSIE,
    STARROCKS,
    Expression,
    Untranslatable,
    is_aggregate,
    oid,
    read_portable,
    read_starrocks,
)
from ossie_phoenixai.model import (
    Binding,
    Dataset,
    Field,
    Key,
    Leaf,
    Metric,
    Placement,
    Relationship,
    Source,
    Step,
)
from ossie_phoenixai.result import ConversionError, ConversionWarning, Result, WarningCode
from ossie_phoenixai.sql import (
    DEFAULT_CATALOG,
    ai_context_lines,
    description_lines,
    field_group,
    ident,
    ident_list,
    key,
    literal,
    order,
    qualified,
    to_json,
)

DEFAULT_DATABASE = "ossie"
HELPER_SUFFIX = "__part"
SOURCE_QUALIFIER = "source"
# The description line of every main Semantic View that tells a reader where its results differ
# from Layer 3 (the extra groups of the README's "Differences from Ossie query semantics").
MAIN_VIEW_NOTE = (
    "Unlike Ossie Layer 3, this view also returns groups that no row of a metric's dataset "
    "reaches, with that metric NULL (0 for a count); the other groups have the same values."
)


def convert_ossie_to_phoenixai(
    yaml_text: str,
    catalog: str = DEFAULT_CATALOG,
    database: str = DEFAULT_DATABASE,
    view_database: str | None = None,
) -> Result:
    """Convert one Ossie model document to the DDL of its Semantic Views.

    `catalog` and `database` locate the Semantic Views (`<catalog>.<database>.<name>`).
    `view_database` is the database, in `catalog`, of the helper views that a dataset whose
    `source` is a query needs; without it such a dataset is left out with a warning.

    Raises `ConversionError` when the document is not a valid Ossie model, as the pinned
    validator decides, or when nothing of it can be converted.
    """
    document = _ossie.load(yaml_text)
    _ossie.check(document)
    converter = _Converter(document, catalog, database, view_database)
    sql = converter.run()
    return Result(sql=sql, warnings=converter.warnings)


class _Converter:
    def __init__(
        self, document: dict[str, Any], catalog: str, database: str, view_database: str | None
    ):
        self.document = document
        self.catalog = catalog
        self.database = database
        self.view_database = view_database
        self.model_name: str = document["name"]
        self.warnings: list[ConversionWarning] = []
        self.datasets: dict[str, Dataset] = {}
        self.metrics: list[Metric] = []  # every metric, in order_key order
        self.relationships: list[Relationship] = []
        self.adjacency: dict[Dataset, list[Step]] = {}
        self.components: list[list[Dataset]] = []
        self.main_names: dict[int, str] = {}
        self.order: list[Metric] = []  # the placed metrics, each after those it reads
        self._find = None  # the union-find of the relationships' components
        self.ansi_reads = 0

    def warn(self, code: WarningCode, path: str, message: str) -> None:
        self.warnings.append(ConversionWarning(code, path, message))

    # ------------------------------------------------------------------------------------------

    def run(self) -> str:
        self._check_identifiers()
        self._warn_extensions()
        self._read_datasets()
        self._read_relationships()
        self._read_metrics()
        if self.ansi_reads:
            self.warn(
                WarningCode.ANSI_SQL_READ_AS_OSSIE,
                "model",
                f"{self.ansi_reads} expression(s) have only an ANSI_SQL form, which was read as "
                f"{OSSIE} (Ossie does not define ANSI_SQL)",
            )
        live = self._live_datasets()
        if not live:
            # Nothing is written, so the warnings that say why go with the error.
            reasons = "".join(f"\n  {warning}" for warning in self.warnings)
            raise ConversionError(
                f"model '{self.model_name}' has no dataset that can be converted"
                + (f":{reasons}" if reasons else "")
            )
        self._components(live)
        self._bind_metrics()
        self._place()
        self._name()
        return self._render()

    def _live_datasets(self) -> list[Dataset]:
        return [d for d in self.datasets.values() if not d.omitted]

    # -- extensions -----------------------------------------------------------------------------

    def _warn_extensions(self) -> None:
        def visit(element: Any, path: str) -> None:
            if not isinstance(element, dict):
                return
            extensions = element.get("nonportable_extensions")
            if extensions:
                vendors = sorted({str(e.get("vendor_name")) for e in extensions})
                self.warn(
                    WarningCode.NONPORTABLE_EXTENSION_IGNORED,
                    f"{path}.nonportable_extensions" if path else "nonportable_extensions",
                    f"ignored ({', '.join(vendors)}); this converter does not read extensions",
                )
            for name in ("datasets", "fields", "metrics", "relationships"):
                for index, child in enumerate(element.get(name) or []):
                    visit(child, f"{path}.{name}[{index}]" if path else f"{name}[{index}]")

        visit(self.document, "")

    # -- datasets, fields, keys -----------------------------------------------------------------

    def _read_datasets(self) -> None:
        specs = list(enumerate(self.document["datasets"]))
        specs.sort(key=lambda item: order(item[1]["name"]))
        for index, spec in specs:
            dataset = Dataset(spec=spec, path=f"datasets[{index}]")
            self.datasets[dataset.name] = dataset
            dataset.source = self._read_source(dataset)
            if dataset.source is None:
                dataset.omitted = True
                continue
            fields = sorted(enumerate(spec.get("fields") or []), key=lambda f: order(f[1]["name"]))
            for field_index, field_spec in fields:
                field = Field(dataset, field_spec, f"{dataset.path}.fields[{field_index}]")
                dataset.fields[field.name] = field
                self._read_field(field)
            self._read_keys(dataset)
            if not dataset.live_fields():
                dataset.omitted = True
                self.warn(
                    WarningCode.DATASET_OMITTED,
                    dataset.path,
                    f"dataset '{dataset.name}' has no field that converts, so its Semantic "
                    "View would have no dimension",
                )

    def _read_source(self, dataset: Dataset) -> Source | None:
        source = dataset.spec["source"]
        path = f"{dataset.path}.source"
        if isinstance(source, dict):
            # The only kind the validator accepts is `table`: each part is one name as stored.
            parts = source["identifier"]
            text = qualified(*parts)
        else:
            text = source.strip()
            parts = _qualified_name(text)
        if parts is not None:
            if len(parts) == 1 or len(parts) > 3:
                self.warn(
                    WarningCode.SOURCE_UNSUPPORTED,
                    path,
                    f"source '{text}' of dataset '{dataset.name}' must be database.object or "
                    "catalog.database.object; the dataset is left out",
                )
                return None
            return Source(parts=[DEFAULT_CATALOG, *parts] if len(parts) == 2 else parts)
        if not _starts_a_query(text):
            self.warn(
                WarningCode.SOURCE_UNSUPPORTED,
                path,
                f"source of dataset '{dataset.name}' is neither a table name "
                "(database.object or catalog.database.object) nor a query whose first token is "
                "SELECT, WITH or a parenthesis; the dataset is left out",
            )
            return None
        if self.view_database is None:
            self.warn(
                WarningCode.SOURCE_UNSUPPORTED,
                path,
                f"dataset '{dataset.name}' has a query source, which is created as a helper "
                "view; pass a view database (--view-database) to convert it. The dataset is "
                "left out",
            )
            return None
        try:
            return Source(query=_qualify_query(text))
        except Untranslatable as error:
            self.warn(
                WarningCode.SOURCE_UNSUPPORTED,
                path,
                f"query source of dataset '{dataset.name}': {error}; the dataset is left out",
            )
            return None

    def _expression(self, spec: dict[str, Any], path: str, what: str) -> Expression | None:
        """The expression of a field or metric to convert: its STARROCKS entry as written, or
        else its portable form translated; None, with a warning, when there is neither."""
        # The validator lists the top-level `sql` first, as OSSIE_SQL_2026, and leaves out
        # empty texts and an OSSIE_SQL_2026 entry in nonportable_dialects, which is opaque
        # (apache/ossie#868); the first of a dialect wins.
        entries: dict[str, str] = {}
        for entry in _ossie.read_expressions(spec):
            entries.setdefault(entry.dialect, entry.text)
        path = f"{path}.expression"
        if STARROCKS in entries:
            try:
                return read_starrocks(entries[STARROCKS])
            except Untranslatable as error:
                self.warn(
                    WarningCode.NOT_TRANSLATED,
                    path,
                    f"the {STARROCKS} expression of {what} cannot be read ({error}); the "
                    "next form is used instead",
                )
        # The portable `sql`, else an ANSI_SQL entry. Ossie does not define ANSI_SQL, so reading
        # it as OSSIE_SQL_2026 is this converter's choice, reported once per document.
        chosen = next(((entries[d], d) for d in (OSSIE, ANSI) if d in entries), None)
        if chosen is None:
            self.warn(
                WarningCode.NO_EXPRESSION,
                path,
                f"{what} has no usable {STARROCKS}, {OSSIE} or {ANSI} expression; it is left out",
            )
            return None
        if chosen[1] == ANSI:
            self.ansi_reads += 1
        try:
            return read_portable(chosen[0], chosen[1])
        except Untranslatable as error:
            self.warn(WarningCode.NOT_TRANSLATED, path, f"{what} is left out: {error}")
            return None

    def _read_field(self, field: Field) -> None:
        what = f"field '{field.dataset.name}.{field.name}'"
        expression = self._expression(field.spec, field.path, what)
        if expression is None:
            field.omitted = True
            return
        problem = None
        for node in expression.nodes():
            if is_aggregate(node) or isinstance(node, (exp.Window, exp.Agg)):
                problem = (
                    "it has an aggregate or window function, which a Semantic View dimension "
                    "cannot contain"
                )
            elif isinstance(node, (exp.Subquery, exp.Query)):
                problem = "it contains a subquery"
            elif isinstance(node, exp.Column) and len(node.parts) != 1:
                problem = (
                    f"'{node.sql()}' is not a column of the dataset's source; a field "
                    "expression refers only to its own source's columns"
                )
            if problem:
                break
        if problem:
            self.warn(
                WarningCode.UNSUPPORTED_REFERENCE, field.path, f"{what} is left out: {problem}"
            )
            field.omitted = True
            return
        field.expression = expression
        if isinstance(expression.tree, exp.Column):
            field.bare_column = expression.tree.name

    def _read_keys(self, dataset: Dataset) -> None:
        spec = dataset.spec
        declared: list[tuple[str, list[str], str]] = []
        if spec.get("primary_key"):
            declared.append(("PRIMARY", spec["primary_key"], f"{dataset.path}.primary_key"))
        for index, names in enumerate(spec.get("unique_keys") or []):
            if names:
                declared.append(("UNIQUE", names, f"{dataset.path}.unique_keys[{index}]"))
        if not declared:
            return
        seen: set[frozenset[Field]] = set()
        for role, names, path in declared:
            fields = [self._folded_field(dataset, name, path) for name in names]
            if any(f is None or f.omitted for f in fields):
                missing = [n for n, f in zip(names, fields, strict=True) if f is None or f.omitted]
                self.warn(
                    WarningCode.KEY_DROPPED,
                    path,
                    f"the {role.lower()} key {names} of dataset '{dataset.name}' names fields "
                    f"{missing} that are left out; the key is not declared",
                )
                continue
            new = Key(role, fields)
            if new.field_set() in seen:
                continue  # the same key again: it states no further fact
            seen.add(new.field_set())
            dataset.keys.append(new)
        if not dataset.keys:
            self.warn(
                WarningCode.KEY_DROPPED,
                dataset.path,
                f"dataset '{dataset.name}' has no key left; its grain becomes all its fields",
            )
            return
        # The primary key, or else the unique key of fewest fields, ties by sorted field names.
        dataset.grain = min(
            dataset.keys,
            key=lambda k: (
                k.role != "PRIMARY",
                len(k.fields),
                sorted(order(f.name) for f in k.fields),
            ),
        )

    # -- relationships and components -----------------------------------------------------------

    def _read_relationships(self) -> None:
        specs = sorted(
            enumerate(self.document.get("relationships") or []), key=lambda r: order(r[1]["name"])
        )
        parent: dict[Dataset, Dataset] = {d: d for d in self.datasets.values()}

        def find(dataset: Dataset) -> Dataset:
            while parent[dataset] is not dataset:
                dataset = parent[dataset]
            return dataset

        for dataset in self.datasets.values():
            self.adjacency[dataset] = []
        for index, spec in specs:
            relationship = self._read_relationship(spec, f"relationships[{index}]")
            if relationship is None:
                continue
            many, one = relationship.many, relationship.one
            if find(many) is find(one):
                self.warn(
                    WarningCode.RELATIONSHIP_OMITTED,
                    relationship.path,
                    f"relationship '{relationship.name}' joins datasets '{many.name}' and "
                    f"'{one.name}', which earlier relationships (in name order) already join; "
                    "the relationships must form trees, so it is left out",
                )
                continue
            parent[find(many)] = find(one)
            self.relationships.append(relationship)
            self.adjacency[many].append(Step(relationship, one, True))
            self.adjacency[one].append(Step(relationship, many, False))
        for steps in self.adjacency.values():
            steps.sort(key=lambda step: order(step.end.name))
        self._find = find

    def _read_relationship(self, spec: dict[str, Any], path: str) -> Relationship | None:
        name = spec["name"]
        # `from` and `to` name a dataset as written, as the validator reads them.
        start, end = self.datasets.get(spec["from"]), self.datasets.get(spec["to"])
        if start is None or end is None or start.omitted or end.omitted:
            self.warn(
                WarningCode.DEPENDENCY_OMITTED,
                path,
                f"relationship '{name}' is left out: it joins a dataset that is left out",
            )
            return None
        if start is end:
            self.warn(
                WarningCode.RELATIONSHIP_OMITTED,
                path,
                f"relationship '{name}' relates dataset '{start.name}' to itself; declare the "
                "two roles as two datasets. It is left out",
            )
            return None
        from_fields = [self._folded_field(start, n, path) for n in spec["from_columns"]]
        to_fields = [self._folded_field(end, n, path) for n in spec["to_columns"]]
        if any(f is None or f.omitted for f in from_fields + to_fields):
            self.warn(
                WarningCode.DEPENDENCY_OMITTED,
                path,
                f"relationship '{name}' is left out: it names a field that is left out",
            )
            return None
        for side, fields in (("from", from_fields), ("to", to_fields)):
            if len(set(fields)) != len(fields):
                # A field group names each field once, and the pairs could not be matched with
                # a key's fields one to one.
                self.warn(
                    WarningCode.RELATIONSHIP_OMITTED,
                    path,
                    f"relationship '{name}' names a field twice in {side}_columns "
                    f"{spec[f'{side}_columns']}; a FOREIGN REFERENCES entity pairs each field of "
                    "a key with one field. It is left out",
                )
                return None
        cardinality = spec.get("cardinality") or "ManyToOne"
        # The side whose rows match at most one row of the other is the referenced key.
        candidates = {
            "ManyToOne": [(start, from_fields, end, to_fields)],
            "OneToMany": [(end, to_fields, start, from_fields)],
            "OneToOne": [
                (start, from_fields, end, to_fields),
                (end, to_fields, start, from_fields),
            ],
        }[cardinality]
        for many, many_fields, one, one_fields in candidates:
            target = frozenset(one_fields)
            key_ = next((k for k in one.keys if k.field_set() == target), None)
            if key_ is not None:
                # FOREIGN REFERENCES names the key as it is declared, so every list of the
                # pairs is put in the key's order.
                pairs = sorted(
                    zip(from_fields, to_fields, many_fields, one_fields, strict=True),
                    key=lambda pair: key_.fields.index(pair[3]),
                )
                columns = [list(column) for column in zip(*pairs, strict=True)]
                from_fields, to_fields, many_fields, one_fields = columns
                return Relationship(
                    spec, path, many, many_fields, one, one_fields,
                    start, from_fields, end, to_fields,
                )  # fmt: skip
        one = candidates[0][2]
        self.warn(
            WarningCode.RELATIONSHIP_OMITTED,
            path,
            f"relationship '{name}' ({cardinality}) references fields "
            f"{[f.name for f in candidates[0][3]]} of dataset '{one.name}', which are not a "
            "primary or unique key it declares; a FOREIGN REFERENCES entity needs one. It is "
            "left out",
        )
        return None

    def _components(self, live: list[Dataset]) -> None:
        groups: dict[Dataset, list[Dataset]] = {}
        for dataset in live:
            groups.setdefault(self._find(dataset), []).append(dataset)
        ordered = sorted(groups.values(), key=lambda group: order(group[0].name))
        for index, group in enumerate(ordered):
            for dataset in group:
                dataset.component = index
            self.components.append(group)

    # -- metrics --------------------------------------------------------------------------------

    def _read_metrics(self) -> None:
        for index, spec in enumerate(self.document.get("metrics") or []):
            self.metrics.append(Metric(spec, f"metrics[{index}]", None))
        for dataset in self.datasets.values():
            for index, spec in enumerate(dataset.spec.get("metrics") or []):
                metric = Metric(spec, f"{dataset.path}.metrics[{index}]", dataset)
                dataset.metrics[metric.name] = metric
                self.metrics.append(metric)
        self.metrics.sort(key=Metric.order_key)
        for metric in self.metrics:
            if metric.dataset is not None and metric.dataset.omitted:
                metric.omitted = True
                self.warn(
                    WarningCode.DEPENDENCY_OMITTED,
                    metric.path,
                    f"{metric.label} belongs to a dataset that is left out",
                )
                continue
            metric.expression = self._expression(metric.spec, metric.path, metric.label)
            if metric.expression is None:
                metric.omitted = True

    def _omit(self, metric: Metric, code: WarningCode, message: str) -> None:
        metric.omitted = True
        self.warn(code, metric.path, f"{metric.label} is left out: {message}")

    def _bind_metrics(self) -> None:
        # Dataset-scoped metrics first, each in name order: they read no metric, and a
        # model-scoped metric reads only them, so whether a metric it reads is left out is
        # known when it is bound.
        for metric in sorted(self.metrics, key=lambda m: m.dataset is None):
            if metric.omitted:
                continue
            try:
                self._walk(metric, metric.expression.tree, None, None)
            except _Omit as omit:
                self._omit(metric, omit.code, omit.message)
                continue
            if not metric.leaves and not metric.references:
                self._omit(metric, WarningCode.UNSUPPORTED_METRIC, "it aggregates no dataset")
                continue
            for leaf in metric.leaves:
                problem = self._assign_owner(metric, leaf)
                if problem:
                    self._omit(metric, WarningCode.METRIC_UNDEFINED_BY_SPEC, problem)
                    break

    def _walk(
        self, metric: Metric, node: exp.Expression, leaf: Leaf | None, window: exp.Window | None
    ) -> None:
        if isinstance(node, (exp.Subquery, exp.Query)):
            raise _Omit(WarningCode.UNSUPPORTED_METRIC, "it contains a subquery")
        if isinstance(node, exp.Window):
            if metric.dataset is None:
                raise _Omit(
                    WarningCode.METRIC_UNDEFINED_BY_SPEC,
                    _layer3("it has a window function", "E_DEFERRED_WINDOWED_METRIC"),
                )
            if leaf is not None or window is not None:
                raise _Omit(WarningCode.UNSUPPORTED_METRIC, "it nests a window function")
            metric.has_window = True
            # The window's own function is not an aggregate of one dataset's rows: it runs
            # after aggregation, over its arguments.
            function = node.this
            if isinstance(function, exp.Filter):
                raise _Omit(WarningCode.UNSUPPORTED_METRIC, "a window function with FILTER")
            for child in function.iter_expressions():
                self._walk(metric, child, None, node)
            for arg in ("partition_by", "order", "spec"):
                value = node.args.get(arg)
                for child in value if isinstance(value, list) else [value] if value else []:
                    self._walk(metric, child, None, node)
            return
        if isinstance(node, exp.Agg):
            self._bind_agg(metric, node, leaf, window)
            return
        aggregate = (
            node
            if isinstance(node, exp.Filter) and is_aggregate(node.this)
            else node
            if is_aggregate(node) and not isinstance(node.parent, exp.Filter)
            else None
        )
        if aggregate is not None:
            if leaf is not None:
                raise _Omit(
                    WarningCode.UNSUPPORTED_METRIC,
                    f"it nests aggregate '{metric.expression.written(aggregate)}' in "
                    f"'{metric.expression.written(leaf.node)}'",
                )
            new = Leaf(aggregate)
            metric.leaves.append(new)
            if isinstance(aggregate, exp.Filter):
                # The FILTER clause's references are judged apart from the arguments'.
                for child in aggregate.this.iter_expressions():
                    self._walk(metric, child, new, window)
                new.filter_from = len(new.refs)
                self._walk(metric, aggregate.expression, new, window)
            else:
                for child in aggregate.iter_expressions():
                    self._walk(metric, child, new, window)
            return
        if isinstance(node, exp.Column):
            if isinstance(node.this, exp.Star):
                raise _Omit(WarningCode.UNSUPPORTED_REFERENCE, f"'{node.sql()}'")
            binding = self._bind_reference(metric, node)
            metric.bindings[oid(node)] = binding
            if leaf is not None:
                leaf.refs.append(node)
                metric.leaf_refs.add(oid(node))
            elif window is not None:
                if binding.field is None:
                    raise _Omit(
                        WarningCode.UNSUPPORTED_REFERENCE,
                        f"it uses source column '{binding.column}' in a window; a window may "
                        "use fields, which are dimensions, but not source columns",
                    )
                if _in_window_function(node, window):
                    raise _Omit(
                        WarningCode.UNSUPPORTED_REFERENCE,
                        f"it uses '{metric.expression.written(node)}' in the arguments of a "
                        "window function outside any aggregate; a window runs over aggregated "
                        "rows, so its function reads aggregates and metrics, and fields only in "
                        "PARTITION BY and ORDER BY",
                    )
            elif metric.dataset is None:
                raise _Omit(
                    WarningCode.METRIC_UNDEFINED_BY_SPEC,
                    _layer3(
                        f"it uses '{metric.expression.written(node)}' outside any aggregate",
                        "E_UNAGGREGATED_FINER_GRAIN_REFERENCE",
                    ),
                )
            else:
                raise _Omit(
                    WarningCode.UNSUPPORTED_REFERENCE,
                    f"it uses '{metric.expression.written(node)}' outside any aggregate; a "
                    "metric aggregates rows",
                )
            return
        for child in node.iter_expressions():
            self._walk(metric, child, leaf, window)

    def _bind_agg(
        self, metric: Metric, node: exp.Agg, leaf: Leaf | None, window: exp.Window | None
    ) -> None:
        if leaf is not None:
            raise _Omit(WarningCode.UNSUPPORTED_METRIC, "it aggregates AGG(...) again")
        argument = node.this
        if not isinstance(argument, exp.Column) or len(argument.parts) != 2:
            raise _Omit(WarningCode.UNSUPPORTED_REFERENCE, f"'{node.sql()}'")
        dialect = metric.expression.dialect
        qualifier, name = argument.parts
        if metric.dataset is not None:
            # AGG(source.measure): a measure of the dataset's source, read as a source metric.
            if not self._names_source(metric.dataset, dialect, qualifier):
                raise _Omit(WarningCode.UNSUPPORTED_REFERENCE, f"'{node.sql()}'")
            new = Leaf(node, measure=name.name, owner=metric.dataset)
            metric.leaves.append(new)
            return
        dataset = self._resolve(self.datasets, dialect, qualifier, f"'{node.sql()}'")
        target = (
            None
            if dataset is None
            else self._resolve(dataset.metrics, dialect, name, f"'{node.sql()}'")
        )
        if target is None:
            raise _Omit(
                WarningCode.UNSUPPORTED_REFERENCE,
                f"'{node.sql()}' names no dataset-scoped metric",
            )
        if target.omitted:
            raise _Omit(WarningCode.DEPENDENCY_OMITTED, f"{target.label} is left out")
        metric.bindings[oid(node)] = Binding(metric=target)
        if target not in metric.references:
            metric.references.append(target)

    def _bind_reference(self, metric: Metric, node: exp.Column) -> Binding:
        parts = node.parts
        dialect = metric.expression.dialect
        written = metric.expression.written(node)
        if metric.dataset is not None:
            dataset = metric.dataset
            if len(parts) == 1:
                field = self._resolve(dataset.fields, dialect, parts[0], f"'{written}'")
                if field is None:
                    raise _Omit(
                        WarningCode.UNSUPPORTED_REFERENCE,
                        f"'{written}' is not a field of dataset '{dataset.name}'",
                    )
                if field.omitted:
                    raise _Omit(WarningCode.DEPENDENCY_OMITTED, f"field '{field.name}' is left out")
                return Binding(dataset=dataset, field=field)
            if len(parts) == 2 and self._names_source(dataset, dialect, parts[0]):
                return Binding(dataset=dataset, column=parts[1].name)
            raise _Omit(
                WarningCode.UNSUPPORTED_REFERENCE,
                f"'{written}': a dataset-scoped metric refers to its fields by name and its "
                "source columns as source.column",
            )
        if len(parts) != 2:
            raise _Omit(
                WarningCode.UNSUPPORTED_REFERENCE,
                f"'{written}': a model-scoped metric refers to fields as dataset.field",
            )
        dataset = self._resolve(self.datasets, dialect, parts[0], f"'{written}'")
        if dataset is None:
            raise _Omit(WarningCode.UNSUPPORTED_REFERENCE, f"'{written}' names no dataset")
        if dataset.omitted:
            raise _Omit(WarningCode.DEPENDENCY_OMITTED, f"dataset '{dataset.name}' is left out")
        field = self._resolve(dataset.fields, dialect, parts[1], f"'{written}'")
        if field is None:
            raise _Omit(
                WarningCode.UNSUPPORTED_REFERENCE,
                f"'{written}' is not a field of dataset '{dataset.name}'",
            )
        if field.omitted:
            raise _Omit(WarningCode.DEPENDENCY_OMITTED, f"field '{written}' is left out")
        return Binding(dataset=dataset, field=field)

    # -- names as Ossie resolves them -------------------------------------------------------------

    def _check_identifiers(self) -> None:
        """Raise when the document declares two names that Ossie reads as one identifier.

        The validator rejects only a name repeated exactly, but an OSSIE_SQL_2026 expression
        compares a regular identifier upper-cased (expression_language.md), so `amount` and
        `AMOUNT` are one field to every reference, and which one a reference means is
        undefined. Names that differ as written and need quotes, such as `my col` and `My Col`,
        are two identifiers and both convert."""

        def check(names: list[str], what: str) -> None:
            groups: dict[str, list[str]] = {}
            for name in names:
                groups.setdefault(_ossie.declared_name(name), []).append(name)
            for group in groups.values():
                if len(group) > 1:
                    raise ConversionError(
                        f"{what} {' and '.join(repr(n) for n in group)} are one identifier in "
                        f"{OSSIE}, which compares a regular identifier upper-cased "
                        "(expression_language.md), so a reference to them is ambiguous"
                    )

        datasets = self.document["datasets"]
        check([d["name"] for d in datasets], f"model '{self.model_name}': the datasets")
        for dataset in datasets:
            # A dataset's fields and dataset-scoped metrics share one namespace (spec.md).
            members = [m["name"] for m in (dataset.get("fields") or [])]
            members += [m["name"] for m in (dataset.get("metrics") or [])]
            check(members, f"dataset '{dataset['name']}': the fields or metrics")
        metrics = [m["name"] for m in (self.document.get("metrics") or [])]
        check(metrics, f"model '{self.model_name}': the model-scoped metrics")

    def _folded_field(self, dataset: Dataset, name: str, path: str) -> Field | None:
        """The field a key or a relationship names: compared case-folded, as the validator
        compares these lists; a name that folds like several fields is ambiguous."""
        found = [f for f in dataset.fields.values() if key(f.name) == key(name)]
        if len(found) > 1:
            raise ConversionError(
                f"'{name}' at {path} names fields {[f.name for f in found]} of dataset "
                f"'{dataset.name}': names in keys and relationships are compared without "
                "case, so the reference is ambiguous"
            )
        return found[0] if found else None

    def _resolve(self, members: dict[str, Any], dialect: str, part: exp.Expression, what: str):
        """The member of `members` (by name) that identifier `part` of an expression names, as
        the validator resolves it in `dialect` (`_identifier_key`); None when none does."""
        wanted = _identifier_key(dialect, part)
        found = [m for n, m in members.items() if _name_key(dialect, n) == wanted]
        if len(found) > 1:
            raise ConversionError(
                f"{what} names {[m.name for m in found]}: in {dialect} names are compared "
                "without case, so the reference is ambiguous"
            )
        return found[0] if found else None

    @staticmethod
    def _names_source(dataset: Dataset, dialect: str, part: exp.Expression) -> bool:
        """Whether `part` is the `source` qualifier of a dataset-scoped metric: it names it, and
        the dataset declares no field named `source` (expression_language.md)."""
        source = _name_key(dialect, SOURCE_QUALIFIER)
        return _identifier_key(dialect, part) == source and not any(
            _name_key(dialect, name) == source for name in dataset.fields
        )

    def _assign_owner(self, metric: Metric, leaf: Leaf) -> str | None:
        """The home dataset of an aggregate, or why Layer 3 rejects the metric
        (wide_table_semantics.md, Section 5.2).

        A dataset-scoped metric is one aggregate term of its dataset, whatever its expression.
        In a model-scoped metric, each aggregate is an aggregate term whose arguments read
        exactly one dataset, and whose FILTER clause reads no other.
        """
        if leaf.owner is not None:
            return None
        if metric.dataset is not None:
            leaf.owner = metric.dataset
            return None
        refs = leaf.refs if leaf.filter_from is None else leaf.refs[: leaf.filter_from]
        filter_refs = [] if leaf.filter_from is None else leaf.refs[leaf.filter_from :]
        arguments = _datasets(metric, refs)
        call = metric.expression.written(leaf.node) if len(arguments) != 1 or filter_refs else ""
        if not arguments:
            return _layer3(
                f"the arguments of '{call}' read no dataset", "E_AMBIGUOUS_MEASURE_GRAIN"
            )
        if len(arguments) > 1:
            return _layer3(
                f"the arguments of '{call}' read datasets {[d.name for d in arguments]}",
                "E_AMBIGUOUS_MEASURE_GRAIN",
            )
        others = [d for d in _datasets(metric, filter_refs) if d is not arguments[0]]
        if others:
            return _layer3(
                f"the FILTER of '{call}' reads datasets {[d.name for d in others]}, not only "
                f"'{arguments[0].name}', which its arguments read",
                "E_AMBIGUOUS_MEASURE_GRAIN",
            )
        leaf.owner = arguments[0]
        return None

    # -- placement ------------------------------------------------------------------------------

    def _topological(self) -> list[Metric]:
        """Every metric after those it references, the first by order_key among those ready."""
        live = [m for m in self.metrics if not m.omitted]
        pending = {m: len(m.references) for m in live}
        users: dict[Metric, list[Metric]] = {}
        for metric in live:
            for reference in metric.references:
                users.setdefault(reference, []).append(metric)
        ready = [(m.order_key(), i, m) for i, m in enumerate(live) if not pending[m]]
        heapq.heapify(ready)
        ordered = []
        position = {m: i for i, m in enumerate(live)}
        while ready:
            _, _, metric = heapq.heappop(ready)
            ordered.append(metric)
            for user in users.get(metric, []):
                pending[user] -= 1
                if pending[user] == 0:
                    heapq.heappush(ready, (user.order_key(), position[user], user))
        return ordered

    def _place(self) -> None:
        order = self._topological()
        for metric in order:
            # Binding left out every metric that reads a metric left out.
            assert not any(reference.omitted for reference in metric.references)
            components: set[int] = set()
            owners: list[Dataset] = []
            same_base = True
            for leaf in metric.leaves:
                components.add(leaf.owner.component)
                if leaf.owner not in owners:
                    owners.append(leaf.owner)
            reads_window = False
            for reference in metric.references:
                components.add(reference.component)
                reads_window = reads_window or reference.base_only
                if reference.placement is Placement.MAIN:
                    same_base = False
                elif reference.base_owner not in owners:
                    owners.append(reference.base_owner)
            if len(components) > 1:
                names = [[d.name for d in self.components[c]] for c in sorted(components)]
                self._omit(
                    metric,
                    WarningCode.UNSUPPORTED_METRIC,
                    f"it reads datasets of different relationship components {names}",
                )
                continue
            metric.component = next(iter(components))
            component = self.components[metric.component]
            if len(component) == 1:
                metric.placement, metric.base_owner = Placement.BASE, component[0]
            elif metric.has_window or reads_window:
                # In the main view the FULL OUTER JOIN adds groups that no row of the window's
                # dataset reaches, with NULL aggregates, and they would take part in the window
                # (a rank, a running total) of the real groups. So a window, and a metric that
                # reads one, is computed only where its dataset's rows are alone: its base view.
                if not (same_base and len(owners) == 1):
                    self._omit(
                        metric,
                        WarningCode.UNSUPPORTED_METRIC,
                        "it reads a window metric, which is computed only in the base Semantic "
                        "View of its dataset, together with aggregates or metrics of "
                        f"{'other datasets' if len(owners) > 1 else 'the main Semantic View'}; "
                        "no view computes both",
                    )
                    continue
                metric.placement, metric.base_owner = Placement.BASE, owners[0]
                metric.base_only = True
                self.warn(
                    WarningCode.WINDOW_NOT_IN_MAIN_VIEW,
                    metric.path,
                    f"{metric.label} "
                    f"{'has a window function' if metric.has_window else 'reads a window metric'}"
                    f", so it is computed only in the base Semantic View of dataset "
                    f"'{owners[0].name}' and the main Semantic View does not publish it: there "
                    "the FULL OUTER JOIN adds groups that would change the window's values. It "
                    f"can be grouped only by the fields of '{owners[0].name}'",
                )
            elif same_base and len(owners) == 1:
                metric.placement, metric.base_owner = Placement.BASE, owners[0]
            else:
                metric.placement = Placement.MAIN
        self.order = [m for m in order if not m.omitted]

    # -- names ----------------------------------------------------------------------------------

    def _name(self) -> None:
        """Name the views and their members. In each namespace the names the author wrote are
        claimed first, then the generated ones; a name that is taken, compared as `key` folds
        it, gets the first free suffix `__2`, `__3`, ... (`_Namespace.claim`)."""
        prefix = self.model_name
        # A component of one dataset has no main view, so only the components of several
        # datasets decide whether the one main view can take the model's name: adding an
        # unrelated dataset does not rename it.
        only = sum(len(component) > 1 for component in self.components) == 1
        views = _Namespace(f"model '{self.model_name}'")
        for dataset in self._live_datasets():
            dataset.object_name = self._claim(
                views,
                f"{prefix}__{dataset.name}",
                f"the base Semantic View of dataset '{dataset.name}'",
                dataset.path,
            )
        for index, component in enumerate(self.components):
            if len(component) > 1:
                self.main_names[index] = self._claim(
                    views,
                    prefix if only else f"{prefix}__component__{component[0].name}",
                    f"the main Semantic View of component {[d.name for d in component]}",
                    component[0].path,
                )
        # A helper view is in the view database; it shares the namespace of the Semantic Views
        # only when that is their database.
        helpers = views if key(self.view_database or "") == key(self.database) else None
        for dataset in self._live_datasets():
            if dataset.source.query is not None:
                name = f"{dataset.object_name}__src"
                dataset.source_view_name = (
                    name
                    if helpers is None
                    else self._claim(
                        helpers, name, f"the helper view of dataset '{dataset.name}'", dataset.path
                    )
                )
        for dataset in self._live_datasets():
            self._name_base_view(dataset)
        for index in self.main_names:
            self._name_main_view(index)

    def _claim(self, names: _Namespace, name: str, what: str, path: str) -> str:
        """`name`, or the first free `name__<n>`, with a warning when it is suffixed."""
        final = names.claim(name, what)
        if final != name:
            self.warn(
                WarningCode.NAME_SUFFIXED,
                path,
                f"{what} is named '{final}' in {names.where}: '{name}' is the name of "
                f"{names.owners[key(name)]}",
            )
        return final

    def _base_metrics(self, dataset: Dataset) -> list[Metric]:
        return [m for m in self.order if m.placement is Placement.BASE and m.base_owner is dataset]

    def _name_base_view(self, dataset: Dataset) -> None:
        standalone = len(self.components[dataset.component]) == 1
        names = _Namespace(f"Semantic View '{dataset.object_name}'")
        # The author's names: the metrics computed here, in name order (a model-scoped metric
        # before a dataset-scoped one of the same name), then the fields not named like them.
        metrics = sorted(self._base_metrics(dataset), key=Metric.order_key)
        for metric in metrics:
            metric.base_name = self._claim(names, metric.name, metric.label, metric.path)
        prefixed = [f for f in dataset.live_fields() if f.name in names]
        for field in dataset.live_fields():
            if field not in prefixed:
                field.base_name = self._claim(
                    names, field.name, f"field '{dataset.name}.{field.name}'", field.path
                )
        # The generated names: helper metrics, then the fields named like a metric.
        for metric in self.order:
            if metric.placement is not Placement.MAIN:
                continue
            for index, leaf in enumerate(metric.leaves, start=1):
                if leaf.owner is dataset:
                    # Only a model-scoped metric is placed in a main view: a dataset-scoped
                    # metric is whole in its dataset's base view, a window one included.
                    leaf.helper_name = self._claim(
                        names,
                        f"{metric.name}{HELPER_SUFFIX}{index}",
                        f"aggregate {index} of {metric.label}",
                        metric.path,
                    )
                    dataset.helpers.append((metric, index, leaf))
        for field in prefixed:
            field.base_name = self._claim(
                names,
                f"{dataset.name}__{field.name}",
                f"field '{dataset.name}.{field.name}'",
                field.path,
            )
        if standalone:
            for field in dataset.live_fields():
                field.public_name = field.base_name
        for metric in metrics:
            if standalone or metric.base_only:
                metric.public_name = metric.base_name
        if dataset.keyless:
            dataset.grain_dims = [f.base_name for f in dataset.live_fields()]
        else:
            dataset.grain_dims = [f.base_name for f in dataset.grain.fields]

    def _main_metrics(self, index: int) -> list[Metric]:
        """The metrics the main Semantic View of component `index` publishes, in `self.order`."""
        return [m for m in self.order if m.component == index and not m.base_only]

    def _name_main_view(self, index: int) -> None:
        component = self.components[index]
        metrics = sorted(self._main_metrics(index), key=Metric.order_key)
        names = _Namespace(f"Semantic View '{self.main_names[index]}'")
        # A dataset-scoped metric is published as <dataset>__<metric> when another metric has
        # its name; a field as <dataset>__<field> when another field, or a metric, has its name.
        counts: dict[str, int] = {}
        for metric in metrics:
            counts[key(metric.name)] = counts.get(key(metric.name), 0) + 1
        model_names = {key(m.name) for m in metrics if m.dataset is None}
        shared_metrics = [
            m
            for m in metrics
            if m.dataset is not None and (counts[key(m.name)] > 1 or key(m.name) in model_names)
        ]
        fields = [f for d in component for f in d.live_fields()]
        # The datasets whose fields have each name; names that fold alike in one dataset are
        # the author's two names, and the second one in name order is suffixed.
        field_datasets: dict[str, set[Dataset]] = {}
        for field in fields:
            field_datasets.setdefault(key(field.name), set()).add(field.dataset)
        # The author's names first: the metrics not prefixed, then the fields not prefixed.
        for metric in metrics:
            if metric not in shared_metrics:
                metric.public_name = self._claim(names, metric.name, metric.label, metric.path)
        shared_fields = [
            f for f in fields if len(field_datasets[key(f.name)]) > 1 or f.name in names
        ]
        for field in fields:
            if field not in shared_fields:
                field.public_name = self._claim(
                    names, field.name, f"field '{field.dataset.name}.{field.name}'", field.path
                )
        # Then the generated ones.
        for metric in shared_metrics:
            metric.public_name = self._claim(
                names, f"{metric.dataset.name}__{metric.name}", metric.label, metric.path
            )
        for field in shared_fields:
            field.public_name = self._claim(
                names,
                f"{field.dataset.name}__{field.name}",
                f"field '{field.dataset.name}.{field.name}'",
                field.path,
            )

    # -- DDL ------------------------------------------------------------------------------------

    def _view(self, name: str) -> str:
        return qualified(self.catalog, self.database, name)

    def _helper_view(self, dataset: Dataset) -> str:
        return qualified(self.catalog, self.view_database, dataset.source_view_name)

    def _render(self) -> str:
        statements = []
        live = self._live_datasets()
        for dataset in live:
            if dataset.source.query is not None:
                statements.append(
                    f"CREATE VIEW {self._helper_view(dataset)} AS\n{dataset.source.query}"
                )
        done: set[Dataset] = set()

        def add(dataset: Dataset) -> None:
            # A view that a FOREIGN REFERENCES entity names is created first.
            if dataset in done:
                return
            done.add(dataset)
            for step in self.adjacency[dataset]:
                if step.forward:
                    add(step.end)
            statements.append(self._render_base_view(dataset))

        for dataset in live:
            add(dataset)
        for index in sorted(self.main_names):
            statements.append(self._render_main_view(index))
        return "".join(f"{statement};\n\n" for statement in statements).rstrip("\n") + "\n"

    def _source_relation(self, dataset: Dataset) -> str:
        relation = (
            self._helper_view(dataset)
            if dataset.source.query is not None
            else qualified(*dataset.source.parts)
        )
        return f"{relation} AS {ident(dataset.name)}"

    @staticmethod
    def _column(dataset: Dataset, column: str) -> str:
        return f"{ident(dataset.name)}.{ident(column)}"

    def _render_field(self, field: Field) -> str:
        if field.rendered is None:
            field.rendered = self._render_field_text(field)
        return field.rendered

    def _render_field_text(self, field: Field) -> str:
        replacements = {
            oid(node): self._column(field.dataset, node.name)
            for node in field.expression.nodes()
            if isinstance(node, exp.Column)
        }
        return field.expression.render(replacements=replacements)

    def _row_reference(self, binding: Binding) -> str:
        if binding.field is None:
            return self._column(binding.dataset, binding.column)
        field = binding.field
        if field.bare_column is not None:
            return self._column(field.dataset, field.bare_column)
        return f"({self._render_field(field)})"

    def _leaf_replacements(self, metric: Metric) -> dict[int, str]:
        replacements = {}
        for leaf in metric.leaves:
            if leaf.measure is not None:
                replacements[oid(leaf.node)] = self._column(leaf.owner, leaf.measure)
            for ref in leaf.refs:
                replacements[oid(ref)] = self._row_reference(metric.bindings[oid(ref)])
        return replacements

    def _render_aggregate(self, metric: Metric, leaf: Leaf) -> str:
        if leaf.measure is not None:
            return self._column(leaf.owner, leaf.measure)
        return metric.expression.render(leaf.node, self._leaf_replacements(metric))

    def _render_metric(self, metric: Metric) -> str:
        """A metric in the view its placement names. In a base Semantic View, where it is whole,
        its aggregates are computed over the source; in the main Semantic View they are their
        helper metrics. Its other references are the names of that view."""
        base = metric.placement is Placement.BASE
        if base:
            replacements = self._leaf_replacements(metric)
        else:
            replacements = {
                oid(leaf.node): f"{ident(leaf.owner.name)}.{ident(leaf.helper_name)}"
                for leaf in metric.leaves
            }
        for node_id, binding in metric.bindings.items():
            if node_id in metric.leaf_refs:
                continue
            if binding.metric is not None:
                name = binding.metric.base_name if base else binding.metric.public_name
            else:
                name = binding.field.base_name if base else binding.field.public_name
            replacements[node_id] = ident(name)
        return metric.expression.render(replacements=replacements)

    def _render_base_view(self, dataset: Dataset) -> str:
        standalone = len(self.components[dataset.component]) == 1
        metric_contract, metric_select = [], []
        for metric in self._base_metrics(dataset):
            metric_contract.append(
                _member(metric.base_name, _member_lines(metric, metric.base_name))
            )
            metric_select.append(f"{self._render_metric(metric)} AS {ident(metric.base_name)}")
        for metric, index, leaf in dataset.helpers:
            note = (
                f"Ossie helper: aggregate {index} of {metric.label}, "
                f"{metric.expression.written(leaf.node)}"
            )
            metric_contract.append(_member(leaf.helper_name, [note]))
            metric_select.append(
                f"{self._render_aggregate(metric, leaf)} AS {ident(leaf.helper_name)}"
            )
        dimension_contract, dimension_select = [], []
        for field in dataset.live_fields():
            dimension_contract.append(
                _member(field.base_name, _member_lines(field, field.base_name))
            )
            dimension_select.append(f"{self._render_field(field)} AS {ident(field.base_name)}")
        entities = [
            f"{field_group([f.base_name for f in k.fields])} {k.role}" for k in dataset.keys
        ]
        if dataset.keyless:
            entities.append(f"{field_group(dataset.grain_dims)} UNIQUE")
        for relationship in self.relationships:
            if relationship.many is dataset:
                target = relationship.one
                entities.append(
                    f"{field_group([f.base_name for f in relationship.many_fields])} FOREIGN "
                    f"REFERENCES {self._view(target.object_name)}."
                    f"[{ident_list(f.base_name for f in relationship.one_fields)}]"
                )
        lines = description_lines(dataset.spec)
        lines.append(
            f"ossie.model: {to_json(self.model_name)}, ossie.dataset: {to_json(dataset.name)}"
        )
        if standalone:
            model_lines = description_lines(self.document)
            if model_lines:
                lines += ["", f"[model {self.model_name}]", *model_lines]
        return _create_semantic_view(
            self._view(dataset.object_name),
            "\n".join(lines),
            entities,
            dimension_contract,
            metric_contract,
            dataset.grain_dims,
            dimension_select,
            metric_select,
            self._source_relation(dataset),
        )

    def _render_main_view(self, index: int) -> str:
        component = self.components[index]
        dimension_contract, dimension_select, grain = [], [], []
        for dataset in component:
            for field in dataset.live_fields():
                dimension_contract.append(
                    _member(field.public_name, _member_lines(field, field.public_name))
                )
                dimension_select.append(
                    f"{ident(dataset.name)}.{ident(field.base_name)} AS {ident(field.public_name)}"
                )
                grain.append(field.public_name)
        metric_contract, metric_select = [], []
        for metric in self._main_metrics(index):
            metric_contract.append(
                _member(metric.public_name, _member_lines(metric, metric.public_name))
            )
            expression = (
                f"{ident(metric.base_owner.name)}.{ident(metric.base_name)}"
                if metric.placement is Placement.BASE
                else self._render_metric(metric)
            )
            metric_select.append(f"{expression} AS {ident(metric.public_name)}")
        # The JOIN tree: the first dataset by name, then repeatedly the first by name of the
        # datasets next to what is joined.
        joined = [component[0]]
        text = f"{self._view(component[0].object_name)} AS {ident(component[0].name)}"
        while len(joined) < len(component):
            step = min(
                (s for d in joined for s in self.adjacency[d] if s.end not in joined),
                key=lambda s: order(s.end.name),
            )
            relationship = step.relationship
            conditions = [
                f"{ident(relationship.from_dataset.name)}.{ident(a.base_name)} = "
                f"{ident(relationship.to_dataset.name)}.{ident(b.base_name)}"
                for a, b in zip(relationship.from_fields, relationship.to_fields, strict=True)
            ]
            text += (
                f"\nFULL OUTER JOIN {self._view(step.end.object_name)} AS {ident(step.end.name)}"
                f" WITH SEMANTIC ON {' AND '.join(conditions)}"
            )
            joined.append(step.end)
        lines = description_lines(self.document)
        lines.append(MAIN_VIEW_NOTE)
        lines.append(
            f"ossie.model: {to_json(self.model_name)}, "
            f"ossie.component: {to_json([d.name for d in component])}"
        )
        for dataset in component:
            dataset_lines = description_lines(dataset.spec)
            if dataset_lines:
                lines += ["", f"[dataset {dataset.name}]", *dataset_lines]
        # Every relationship of the component, so that its name and cardinality, which the
        # entity and the join do not carry, are kept.
        for relationship in self.relationships:
            if relationship.from_dataset.component != index:
                continue
            lines += [
                "",
                f"[relationship {relationship.name}] {relationship.spec['from']} -> "
                f"{relationship.spec['to']}",
            ]
            if relationship.spec.get("cardinality") is not None:
                lines.append(f"ossie.cardinality: {to_json(relationship.spec['cardinality'])}")
            lines += ai_context_lines(relationship.spec.get("ai_context"))
        return _create_semantic_view(
            self._view(self.main_names[index]),
            "\n".join(lines),
            [f"{field_group(grain)} UNIQUE"],
            dimension_contract,
            metric_contract,
            grain,
            dimension_select,
            metric_select,
            text,
        )


class _Omit(Exception):
    def __init__(self, code: WarningCode, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _Namespace:
    """The names claimed in one Semantic View, or by the views of a model, compared as StarRocks
    compares them, without case (`key`). A name that is taken gets the first free suffix `__2`,
    `__3`, ..."""

    def __init__(self, where: str):
        self.where = where
        self.owners: dict[str, str] = {}

    def __contains__(self, name: str) -> bool:
        return key(name) in self.owners

    def claim(self, name: str, what: str) -> str:
        final, n = name, 1
        while final in self:
            n += 1
            final = f"{name}__{n}"
        self.owners[key(final)] = what
        return final


def _name_key(dialect: str, name: str) -> str:
    """A name the document declares, as references in `dialect` compare it: in OSSIE_SQL_2026
    a regular identifier upper-cased and any other as written (the validator's declared_name);
    in any other dialect, such as STARROCKS or ANSI_SQL, case-folded, as the validator does."""
    return _ossie.declared_name(name) if dialect == OSSIE else key(name)


def _identifier_key(dialect: str, part: exp.Expression) -> str:
    """An identifier of an expression in `dialect`, in the form `_name_key` gives names."""
    return _ossie.normalized_identifier(part) if dialect == OSSIE else key(part.name)


def _in_window_function(node: exp.Expression, window: exp.Window) -> bool:
    """Whether `node` is in the arguments of `window`'s function, not in its PARTITION BY,
    ORDER BY or frame."""
    while node.parent is not window:
        node = node.parent
    return node.arg_key == "this"


def _layer3(reason: str, code: str) -> str:
    return f"{reason}, which Layer 3 rejects ({code}, wide_table_semantics.md Section 5.2)"


def _datasets(metric: Metric, refs: list[exp.Column]) -> list[Dataset]:
    """The datasets that `refs` read, each once, in name order."""
    found = {id(b.dataset): b.dataset for b in (metric.bindings[oid(r)] for r in refs)}
    return sorted(found.values(), key=lambda d: order(d.name))


def _member_lines(member: Field | Metric, published: str) -> list[str]:
    """The description lines of a dimension or metric published as `published`; when that is not
    its Ossie name, an `ossie.name` line gives the name: `<dataset>.<name>` for a field or a
    dataset-scoped metric, `<name>` for a model-scoped metric."""
    owner = member.dataset  # None for a model-scoped metric
    renamed = published != member.name
    ossie_name = (f"{owner.name}.{member.name}" if owner else member.name) if renamed else None
    return description_lines(member.spec, member=True, ossie_name=ossie_name)


def _member(name: str, lines: list[str]) -> str:
    description = "\n".join(lines)
    return f"{ident(name)} description: {literal(description)}" if description else ident(name)


def _create_semantic_view(
    name: str,
    description: str,
    entities: list[str],
    dimension_contract: list[str],
    metric_contract: list[str],
    grain: list[str],
    dimension_select: list[str],
    metric_select: list[str],
    source: str,
) -> str:
    ddl = f"CREATE SEMANTIC VIEW {name} (\n"
    if description:
        ddl += f"  description: {literal(description)}\n"
    ddl += "  reaggregate: true\n"
    ddl += "  entities:\n    " + ",\n    ".join(entities) + "\n"
    ddl += "  dimensions:\n    " + ",\n    ".join(dimension_contract) + "\n"
    ddl += "  metrics:"
    if metric_contract:
        ddl += "\n    " + ",\n    ".join(metric_contract)
    ddl += f"\n) AS\ngrain: {field_group(grain)}\nSELECT\n  dimensions:\n    "
    ddl += ",\n    ".join(dimension_select) + "\n"
    if metric_select:
        ddl += "  metrics:\n    " + ",\n    ".join(metric_select) + "\n"
    return ddl + f"FROM {source}"


# -- sources ---------------------------------------------------------------------------------------


# One part of a dotted name: back-quoted, double-quoted or bare.
_NAME_PART = re.compile(r'`((?:[^`]|``)+)`|"((?:[^"]|"")+)"|([A-Za-z0-9_$]+)')


def _qualified_name(text: str) -> list[str] | None:
    """The parts of a dotted name of bare, back-quoted or double-quoted identifiers, or None
    when `text` is not one."""
    parts, position = [], 0
    while True:
        match = _NAME_PART.match(text, position)
        if match is None:
            return None
        if match.group(1) is not None:
            parts.append(match.group(1).replace("``", "`"))
        elif match.group(2) is not None:
            parts.append(match.group(2).replace('""', '"'))
        else:
            if match.group(3).isdigit():
                return None
            parts.append(match.group(3))
        position = match.end()
        if position == len(text):
            return parts
        if text[position] != ".":
            return None
        position += 1


def _starts_a_query(text: str) -> bool:
    """Whether the first token of `text`, after any comments, opens a query."""
    try:
        tokens = sqlglot.tokenize(text, read="starrocks")
    except TokenError:
        return False
    opening = (TokenType.SELECT, TokenType.WITH, TokenType.L_PAREN)
    return bool(tokens) and tokens[0].token_type in opening


def _names_a_visible_cte(table: exp.Table) -> bool:
    """Whether a one-part table name is a CTE of a WITH clause that encloses it. A CTE is
    visible only inside the query that declares it, so a table outside that query with the same
    name is a table, not the CTE."""
    name = key(table.name)
    node = table.parent
    while node is not None:
        clause = node.args.get("with_")
        if clause is not None and any(key(cte.alias) == name for cte in clause.expressions):
            return True
        node = node.parent
    return False


def _qualify_query(text: str) -> str:
    """A query source with every two-part table name qualified with `default_catalog`, so the
    helper view reads the same tables in any session; CTE names are left as written."""
    text = text.strip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    try:
        statements = [s for s in sqlglot.parse(text, read="starrocks") if s is not None]
    except (ParseError, TokenError) as error:
        raise Untranslatable(f"it does not parse ({error})") from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise Untranslatable("it must be one SELECT or WITH query")
    tree = statements[0]
    replacements = []
    for table in tree.find_all(exp.Table):
        parts = [p for p in (table.args.get("catalog"), table.args.get("db"), table.this) if p]
        if not all(isinstance(p, exp.Identifier) for p in parts):
            raise Untranslatable(f"cannot read table '{table.sql()}'")
        if len(parts) == 1:
            if _names_a_visible_cte(table):
                continue
            raise Untranslatable(
                f"table '{parts[0].name}' names no database and is not a CTE of the query"
            )
        if len(parts) == 2:
            if not all("start" in p.meta for p in parts):
                raise Untranslatable(f"cannot locate table '{table.sql()}' in the query")
            replacements.append(
                (
                    parts[0].meta["start"],
                    parts[1].meta["end"] + 1,
                    qualified(DEFAULT_CATALOG, parts[0].name, parts[1].name),
                )
            )
    out, cursor = [], 0
    for start, end, replacement in sorted(replacements):
        out += [text[cursor:start], replacement]
        cursor = end
    query = "".join(out) + text[cursor:]
    # A comment after the last token, such as `-- note`, would swallow the `;` that ends the
    # helper view's statement: end the query on its own line then.
    last = sqlglot.tokenize(text, read="starrocks")[-1]
    return query + "\n" if text[last.end + 1 :].strip() else query
