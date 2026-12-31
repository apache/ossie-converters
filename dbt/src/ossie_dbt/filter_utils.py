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

from collections import Counter
from functools import partial
from typing import Mapping, Optional, Sequence, Tuple

import jinja2
from jinja2.sandbox import SandboxedEnvironment

from metricflow_semantic_interfaces.protocols.entity import Entity
from metricflow_semantic_interfaces.protocols.semantic_model import SemanticModel
from metricflow_semantic_interfaces.protocols.where_filter import WhereFilterIntersection
from metricflow_semantic_interfaces.type_enums import DimensionType, EntityType


class OneToManyFilterError(ValueError):
    """The filter would need a join from a key to a foreign entity."""


def _many_side_references(model: SemanticModel, models: Mapping[str, SemanticModel]) -> set[str]:
    """Find dimensions reachable only through a one-hop fan-out."""
    keys = {e.name for e in model.entities if e.type in (EntityType.PRIMARY, EntityType.UNIQUE)}
    many: set[str] = set()
    keyed: set[str] = set()
    for other in models.values():
        if other.name == model.name:
            continue
        for entity in other.entities:
            if entity.name in keys:
                refs = many if entity.type is EntityType.FOREIGN else keyed
                refs.update(f"{entity.name}__{dim.name}".lower() for dim in other.dimensions)
    return many - keyed


class _DimensionStub:
    """Jinja sandbox stub for `{{ Dimension('entity__dim') }}`.

    Renders to the qualified column name, e.g. `order__status`, when unresolved.
    Local references render to declared Ossie fields, e.g. `orders.status`.
    Method chaining (`grain`, `date_part`) appends a `__<suffix>` part.
    """

    def __init__(
        self, name: str, entity_path: Sequence[str] = (), *, local_fields: Optional[Mapping[str, str]] = None,
        many_side: Optional[set[str]] = None,
    ) -> None:
        self._col = "__".join(list(entity_path) + [name])
        self._field = local_fields.get(self._col, self._col) if local_fields else self._col
        self._many_side = many_side
        self._suffix = ""

    def grain(self, time_granularity: str) -> "_DimensionStub":
        self._suffix = f"__{time_granularity.lower()}"
        return self

    def date_part(self, date_part_name: str) -> "_DimensionStub":
        self._suffix = f"__{date_part_name.lower()}"
        return self

    def descending(self, _is_descending: bool) -> "_DimensionStub":
        return self

    def __str__(self) -> str:
        if self._many_side and self._col.lower() in self._many_side:
            raise OneToManyFilterError(self._col)
        if self._suffix:
            return f"{self._col}{self._suffix}"
        return self._field


class _TimeDimensionStub:
    """Jinja sandbox stub for `{{ TimeDimension('entity__dim', 'grain') }}`.

    Renders to `entity__dim` or `entity__dim__grain` when a granularity is provided.
    Local references without a granularity can render to declared Ossie fields.
    """

    def __init__(
        self,
        name: str,
        time_granularity_name: Optional[str] = None,
        entity_path: Sequence[str] = (),
        *,
        local_fields: Optional[Mapping[str, str]] = None,
        granularities: Optional[Mapping[str, str]] = None,
        many_side: Optional[set[str]] = None,
        **kwargs: object,
    ) -> None:
        self._col = "__".join(list(entity_path) + [name])
        self._many_side = many_side
        self._field = self._col
        self._resolved = False
        if local_fields and not kwargs.get("date_part_name") and self._col in local_fields:
            self._field = local_fields[self._col]
            self._resolved = True
        self._granularity = (granularities or {}).get(self._col)
        self._grain = time_granularity_name
        self._is_date_part = False

    def grain(self, time_granularity: str) -> "_TimeDimensionStub":
        self._grain = time_granularity
        return self

    def date_part(self, date_part_name: str) -> "_TimeDimensionStub":
        self._grain = date_part_name
        self._is_date_part = True
        return self

    def descending(self, _is_descending: bool) -> "_TimeDimensionStub":
        return self

    def __str__(self) -> str:
        if self._many_side and self._col.lower() in self._many_side:
            raise OneToManyFilterError(self._col)
        if self._grain:
            # At the dimension's own granularity the reference is the field itself. A date part (day of
            # month, ...) is not a granularity: it stays as MetricFlow wrote it.
            if (
                self._resolved
                and not self._is_date_part
                and self._granularity is not None
                and self._grain.lower() == self._granularity
            ):
                return self._field
            return f"{self._col}__{self._grain.lower()}"
        return self._field


class _EntityStub:
    """Jinja sandbox stub for `{{ Entity('name') }}`."""

    def __init__(
        self, name: str, entity_path: Sequence[str] = (), *, local_fields: Optional[Mapping[str, str]] = None
    ) -> None:
        self._col = "__".join(list(entity_path) + [name])
        self._field = local_fields.get(self._col, self._col) if local_fields else self._col

    def descending(self, _is_descending: bool) -> "_EntityStub":
        return self

    def __str__(self) -> str:
        return self._field


class _MetricStub:
    """Jinja sandbox stub for `{{ Metric('name') }}`."""

    def __init__(self, name: str, group_by: Sequence[str] = ()) -> None:
        self._name = name

    def descending(self, _is_descending: bool) -> "_MetricStub":
        return self

    def __str__(self) -> str:
        return self._name


def _can_compete_for_local_field(model: SemanticModel, entity: Entity, target: SemanticModel) -> bool:
    """Whether MetricFlow can join model to target through entity, making a shared dimension ambiguous."""
    if model.has_validity_dimensions and target.has_validity_dimensions:
        return False
    # A natural key needs a validity window to select a single target row.
    keys = {EntityType.PRIMARY, EntityType.UNIQUE}
    if target.has_validity_dimensions:
        keys.add(EntityType.NATURAL)
    return any(e.name == entity.name and e.type in keys for e in target.entities)


def _joined_references(
    model: SemanticModel, models: Mapping[str, SemanticModel]
) -> Tuple[Mapping[str, str], Mapping[str, str], Mapping[str, str], set[str]]:
    """References that reach another semantic model through one of this model's entities.

    `<entity>__<dimension>` resolves to `<model>.<dimension>` when `<model>` is the only other semantic model
    that has that entity as its primary, unique or natural key and declares the dimension: the dataset the
    Ossie relationship for that entity points to. Several models can share the entity, as MetricFlow allows,
    as long as each dimension name (in MetricFlow's lowercase spelling) belongs to one of them; MetricFlow
    cannot resolve a name that two of them declare, so neither is resolved.
    A model this one reaches through two or more entities has none: `<model>.<dimension>` would not say which
    relationship the filter joins through.
    Returns dimensions, time dimensions, granularities and qualified names that also match a local field.
    """
    key_types = (EntityType.PRIMARY, EntityType.UNIQUE, EntityType.NATURAL)
    dimensions: dict = {}
    time_dimensions: dict = {}
    granularities: dict = {}
    ambiguous: set[str] = set()
    home_names = {dim.name.lower() for dim in model.dimensions}
    targets_of = {}
    for entity in model.entities:
        # primary_entity names local fields but supplies no column for a join from another model.
        targets = [
            other
            for other in models.values()
            if other.name != model.name
            and any(e.name == entity.name and e.type in key_types for e in other.entities)
        ]
        if targets:
            targets_of[entity.name] = targets
        if entity.type in key_types:
            for target in targets:
                if _can_compete_for_local_field(model, entity, target):
                    ambiguous.update(
                        f"{entity.name}__{dim.name}".lower()
                        for dim in target.dimensions
                        if dim.name.lower() in home_names
                    )
    reached = Counter(target.name for targets in targets_of.values() for target in targets)
    for entity_name, targets in targets_of.items():
        # How many of the models declare each name; spellings within one model are left to the caller, as before.
        owners = Counter(name for target in targets for name in {dim.name.lower() for dim in target.dimensions})
        for target in targets:
            if reached[target.name] != 1:
                continue
            for dim in target.dimensions:
                if owners[dim.name.lower()] != 1:
                    continue
                reference = f"{entity_name}__{dim.name}"
                dimensions[reference] = f"{target.name}.{dim.name}"
                if dim.type is DimensionType.TIME:
                    time_dimensions[reference] = f"{target.name}.{dim.name}"
                    if dim.type_params is not None:
                        granularities[reference] = str(dim.type_params.time_granularity.value).lower()
    return dimensions, time_dimensions, granularities, ambiguous


def _render_filter_template(
    template: str,
    model: Optional[SemanticModel] = None,
    models: Optional[Mapping[str, SemanticModel]] = None,
    agg_time_dimension: Optional[str] = None,
    *,
    resolve_joined: bool = True,
) -> str:
    """Render an MSI where-filter Jinja template to a plain SQL fragment.

    Jinja references such as `{{ Dimension('order__status') }}`,
    `{{ TimeDimension('order__ds', 'day') }}`, `{{ Entity('user') }}`,
    and `{{ Metric('revenue') }}` are resolved to their column-name
    equivalents using lightweight stubs. The output is a best-effort SQL
    string suitable for embedding in an Ossie expression.

    When the input metric's semantic model is known, local references such as
    `order__status` resolve to declared Ossie fields such as `orders.status`.

    Sandboxing is necessary to prevent SSTI-to-RCE style exploits
    """
    dimensions: Mapping[str, str] = {}
    time_dimensions: Mapping[str, str] = {}
    granularities: Mapping[str, str] = {}
    entities: Mapping[str, str] = {}
    ambiguous: set[str] = set()

    many_side: set[str] = set()
    if model is not None:
        local_entities = {e.name for e in model.entities if e.type in (EntityType.PRIMARY, EntityType.UNIQUE)}
        if model.primary_entity:
            local_entities.add(model.primary_entity)

        def local_references(names: Sequence[str]) -> Mapping[str, str]:
            # Ossie dataset fields use the declared MetricFlow names, even when backed by a different column.
            references = {name: f"{model.name}.{name}" for name in names}
            for entity in local_entities:
                references.update({f"{entity}__{name}": f"{model.name}.{name}" for name in names})
            return references

        dimensions = local_references([d.name for d in model.dimensions])
        time_dimensions = local_references([d.name for d in model.dimensions if d.type is DimensionType.TIME])
        entities = local_references([e.name for e in model.entities])
        granularities = {
            reference: str(d.type_params.time_granularity.value).lower()
            for d in model.dimensions
            if d.type is DimensionType.TIME and d.type_params is not None
            for reference, field in time_dimensions.items()
            if field == f"{model.name}.{d.name}"
        }
        # Constant measures still need the direction check, even though
        # qualifying their joined dimensions would change the grain.
        if models:
            many_side = _many_side_references(model, models)
            many_side.difference_update(ref.lower() for ref in dimensions)
        if models and resolve_joined:
            # Dimensions of the models this one joins to through its entities (e.g. customer__region).
            joined_dimensions, joined_time_dimensions, joined_granularities, ambiguous = _joined_references(model, models)
            dimensions = {**joined_dimensions, **dimensions}
            time_dimensions = {**joined_time_dimensions, **time_dimensions}
            granularities = {**joined_granularities, **granularities}
        # metric_time is the metric's aggregation time dimension.
        agg_time = agg_time_dimension or (model.defaults.agg_time_dimension if model.defaults else None)
        if agg_time and agg_time in time_dimensions:
            time_dimensions = {**time_dimensions, "metric_time": time_dimensions[agg_time]}
            granularities = {**granularities, "metric_time": granularities.get(agg_time, "day")}

    # An exported filter uses MetricFlow's lowercase spelling even when
    # the manifest still carries the original dimension name.
    def with_lowercase_dimensions(references: Mapping[str, str]) -> Mapping[str, str]:
        # Remove both spellings before a lowercase alias can bring the reference back.
        if ambiguous:
            references = {ref: field for ref, field in references.items() if ref.lower() not in ambiguous}
        result = dict(references)
        counts = Counter(ref.lower() for ref in references)
        for ref, field in references.items():
            if "__" in ref and counts[ref.lower()] == 1:
                result[ref.lower()] = field
        return result

    return (
        SandboxedEnvironment(undefined=jinja2.StrictUndefined)
        .from_string(template)
        .render(
            Dimension=partial(_DimensionStub, local_fields=with_lowercase_dimensions(dimensions), many_side=many_side),
            TimeDimension=partial(
                _TimeDimensionStub,
                many_side=many_side,
                local_fields=with_lowercase_dimensions(time_dimensions),
                granularities=with_lowercase_dimensions(granularities),
            ),
            Entity=partial(_EntityStub, local_fields=entities),
            Metric=_MetricStub,
        )
    )


def _collect_filter_templates(filter_: Optional[WhereFilterIntersection]) -> Tuple[str, ...]:
    """Collect an MSI where-filter intersection as templates for later rendering."""
    if filter_ is None:
        return ()
    return tuple(part.where_sql_template for part in filter_.where_filters)


def _render_metric_filter(
    templates: Sequence[str],
    model: Optional[SemanticModel],
    models: Optional[Mapping[str, SemanticModel]] = None,
    agg_time_dimension: Optional[str] = None,
    *,
    resolve_joined: bool = True,
) -> Optional[str]:
    """Render and merge MSI where-filter templates into a single SQL fragment."""
    rendered = (
        _render_filter_template(template, model, models, agg_time_dimension, resolve_joined=resolve_joined).strip()
        for template in dict.fromkeys(templates)
    )
    return _merge_filter_sqls(*rendered)


def _merge_filter_sqls(*parts: Optional[str]) -> Optional[str]:
    """Join non-None SQL filter strings with AND, wrapping each in parens when multiple.

    Repeated fragments are dropped. Filters are conjoined and AND is idempotent, so an
    input metric that restates a filter an enclosing metric already applies contributes
    nothing but ``(X) AND (X)`` noise — and would otherwise make two logically identical
    resolutions of the same reference compare unequal.
    """
    active = list(dict.fromkeys(p for p in parts if p))
    if not active:
        return None
    if len(active) == 1:
        return active[0]
    return " AND ".join(f"({p})" for p in active)
