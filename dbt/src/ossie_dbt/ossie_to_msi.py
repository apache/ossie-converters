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

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Dict, List, Optional, Set, Tuple

import sqlglot
from sqlglot import exp

from ossie import (
    OssieCardinality,
    OssieFieldExtendedMetadata,
    OssieMetricExtendedMetadata,
    OssieNonportableExtension,
    OssieDataset,
    OssieDataType,
    OssieDialect,
    OssieDialectExpression,
    OssieExpression,
    OssieField,
    OssieRelationship,
    OssieSemanticModel,
    OssieVendor,
)
from ossie_dbt.converter_issues import ConverterIssue, ConverterIssueType, ConverterResult
from ossie_dbt.ratio_helpers import mark_ratio_helpers
from ossie_dbt.expression_utils import (
    ROW_COUNT_EXPR,
    postgres_date_part_sql,
    _extract_agg_info,
    _contains_distinct_row_count,
    _get_dataset_qualifier,
    postgres_comparison_sql,
    postgres_extraction_sql,
    _is_constant_expr,
    postgres_round_sql,
    _strip_qualifier,
    _try_parse_ratio,
    postgres_datediff_sql,
    PORTABLE_METRIC_WRITERS,
    portable_to_target_tree,
    transpile_portable_metric_sql,
    postgres_division_sql,
)

from metricflow_semantic_interfaces.implementations.element_config import (
    PydanticSemanticLayerElementConfig,
)
from metricflow_semantic_interfaces.implementations.elements.dimension import (
    PydanticDimension,
    PydanticDimensionTypeParams,
)
from metricflow_semantic_interfaces.implementations.elements.entity import PydanticEntity
from metricflow_semantic_interfaces.implementations.elements.measure import (
    PydanticMeasureAggregationParameters,
)
from metricflow_semantic_interfaces.implementations.filters.where_filter import (
    PydanticWhereFilter,
    PydanticWhereFilterIntersection,
)
from metricflow_semantic_interfaces.implementations.metric import (
    PydanticMetric,
    PydanticMetricAggregationParams,
    PydanticMetricInput,
    PydanticMetricTypeParams,
)
from metricflow_semantic_interfaces.implementations.project_configuration import (
    PydanticProjectConfiguration,
)
from metricflow_semantic_interfaces.implementations.time_spine import PydanticTimeSpine
from metricflow_semantic_interfaces.implementations.semantic_manifest import (
    PydanticSemanticManifest,
)
from metricflow_semantic_interfaces.implementations.semantic_model import (
    PydanticNodeRelation,
    PydanticSemanticModel,
    PydanticSemanticModelDefaults,
)
from metricflow_semantic_interfaces.type_enums import (
    AggregationType,
    DimensionType,
    EntityType,
    MetricType,
    TimeGranularity,
)


# The language of the top-level `sql`; the label this converter gives that expression.
_PORTABLE_SQL = "OSSIE_SQL_2026"
_FILTER_TIME_GRAINS = frozenset(grain.value for grain in TimeGranularity)


@dataclass(frozen=True)
class _KeySets:
    primary: Set[str]
    unique: Set[str]
    foreign: Set[str]


@dataclass(frozen=True)
class _ExportedFields:
    entities: Set[Tuple[str, str]]
    dimensions: Set[Tuple[str, str]]


def _unique_metric_name(base: str, taken_names: Set[str]) -> str:
    """Return `base`, or `base_2`, `base_3`, … if taken, and record the result in `taken_names`."""
    name, suffix = base, 2
    while name in taken_names:
        name, suffix = f"{base}_{suffix}", suffix + 1
    taken_names.add(name)
    return name


def _with_ossie_datatype(meta: Dict[str, Any], datatype: Optional[OssieDataType]) -> Dict[str, Any]:
    """Return `meta` with `ossie.datatype` replaced by the element's Ossie datatype, when both are set.

    dbt -> Ossie reads `meta.ossie.datatype` when MetricFlow has no native datatype. A stale copy
    left in `meta` would replace an edited or conflicting Ossie datatype on the next pass.
    """
    ossie_meta = meta.get("ossie")
    if datatype is None or not isinstance(ossie_meta, dict) or "datatype" not in ossie_meta:
        return meta
    return {**meta, "ossie": {**ossie_meta, "datatype": datatype.value}}


class _UnresolvedRowCountDataset(Exception):
    """A row-count expression that cannot be safely converted into a metric.

    Either it does not identify exactly one dataset to count the rows of (a bare ``COUNT(*)`` with
    more than one dataset, or a qualifier matching none or several), or it is a form with no sensible
    translation at all, such as ``COUNT(DISTINCT *)``.
    """


class _FilterDimensionNameConflict(Exception):
    """MetricFlow would parse the dimension in an entity reference as a time grain."""


class _UnsupportedMetricExpression(Exception):
    """An expression that cannot be represented without inventing MetricFlow semantics."""


class OssieToMSIConverter:
    """Converts an Ossie Document into a PydanticSemanticManifest.

    The conversion is inherently lossy: Ossie stores metrics as raw SQL expressions
    and carries no metric-type metadata (SIMPLE / RATIO / CUMULATIVE / …).  The
    converter reconstructs a best-effort MSI manifest using the following rules:

    * Datasets → one PydanticSemanticModel each.
    * Fields are classified as entities or dimensions using key and relationship
      metadata.  Aggregation info now lives directly on metrics (via
      `metric_aggregation_params`), not on semantic model measures.
    * Time dimensions always receive `TimeGranularity.DAY` — Ossie has no
      granularity field.
    * Metric expressions are parsed with sqlglot:
      - single-agg patterns (`SUM(col)`, `COUNT(DISTINCT col)`, …) → SIMPLE
        metric with `metric_aggregation_params` (no measure reference needed)
      - `(expr_a) / (expr_b)` → RATIO (with auto-generated sub-metrics named
        `<metric>_numerator` / `<metric>_denominator`, suffixed `_2`, `_3`, … on a name clash)
      - expressions that cannot be represented without changing aggregation
        semantics are dropped with a ConverterIssue
    """

    def __init__(self, dialect: OssieDialect = OssieDialect.ANSI_SQL) -> None:
        self._dialect = dialect

    def convert(self, document: OssieSemanticModel) -> ConverterResult[PydanticSemanticManifest]:
        self._relationships = list(document.relationships or [])
        semantic_models: List[PydanticSemanticModel] = []
        issues = [
            ConverterIssue(ConverterIssueType.COMPOSITE_RELATIONSHIP_LOSS, relationship.name)
            for relationship in document.relationships or []
            if len(relationship.from_columns) > 1
        ]

        for dataset in document.datasets:
            model, dataset_issues = self._convert_dataset(dataset, document)
            semantic_models.append(model)
            issues.extend(dataset_issues)
        exported = _ExportedFields(
            entities={(m.name, e.name.casefold()) for m in semantic_models for e in m.entities},
            dimensions={(m.name, d.name) for m in semantic_models for d in m.dimensions},
        )
        metrics, metric_issues, sub_metric_owners = self._convert_metrics(document, exported)
        issues.extend(metric_issues)
        issues.extend(self._missing_relationship_entity_issues(document, exported.entities))

        time_spines, spine_issues = self._time_spines_from_extensions(document.nonportable_extensions, document.name)
        issues.extend(spine_issues)
        issues.extend(self._relationship_issues(document, semantic_models))
        issues.extend(self._implicit_relationship_issues(document, semantic_models))
        issues.extend(self._time_binding_issues(document, semantic_models, metrics, time_spines, sub_metric_owners))
        issues.extend(self._foreign_pair_issues(document, semantic_models))

        return ConverterResult(
            output=PydanticSemanticManifest(
                semantic_models=semantic_models,
                metrics=metrics,
                project_configuration=PydanticProjectConfiguration(time_spines=time_spines),
            ),
            issues=issues,
        )

    @staticmethod
    def _relationship_issues(
        document: OssieSemanticModel, semantic_models: List[PydanticSemanticModel]
    ) -> List[ConverterIssue]:
        """Compare each surviving single-column join with what the importer will infer."""
        entities = {
            (model.name, entity.name.casefold()): entity.type
            for model in semantic_models for entity in model.entities
        }
        issues = []
        for rel in document.relationships or []:
            if len(rel.from_columns) != 1 or len(rel.to_columns) != 1:
                continue
            left, right = rel.from_columns[0].casefold(), rel.to_columns[0].casefold()
            source = entities.get((rel.from_dataset, left))
            target = entities.get((rel.to, right))
            if source is None or target is None:
                continue
            if left != right:
                issues.append(ConverterIssue(ConverterIssueType.RELATIONSHIP_ENTITY_MISMATCH, rel.name))
                continue
            if rel.from_dataset == rel.to or source == target == EntityType.FOREIGN:
                continue

            # Compare in the declared direction. The importer puts the foreign side first.
            if source == EntityType.FOREIGN:
                inferred = OssieCardinality.MANY_TO_ONE
            elif target == EntityType.FOREIGN:
                inferred = OssieCardinality.ONE_TO_MANY
            else:
                inferred = OssieCardinality.ONE_TO_ONE
            if inferred != (rel.cardinality or OssieCardinality.MANY_TO_ONE):
                issues.append(ConverterIssue(ConverterIssueType.RELATIONSHIP_CARDINALITY_CHANGED, rel.name))
        return issues

    @staticmethod
    def _implicit_relationship_issues(
        document: OssieSemanticModel, models: List[PydanticSemanticModel]
    ) -> List[ConverterIssue]:
        """Report extra joins implied by the entities actually written to the manifest."""
        # Composite loss is reported separately. Suppress only the paired
        # endpoints, so a third dataset with the same entity still warns.
        declared = {
            frozenset({
                (r.from_dataset.lower(), left.lower()),
                (r.to.lower(), right.lower()),
            })
            for r in document.relationships or []
            for left, right in zip(r.from_columns, r.to_columns)
        }
        by_name: Dict[str, List[Tuple[str, PydanticEntity]]] = defaultdict(list)
        for model in models:
            for entity in model.entities:
                by_name[entity.name.lower()].append((model.name, entity))

        issues = []
        for name, entries in by_name.items():
            # A common key such as "id" can imply hundreds of extra pairs.
            examples = []
            count = 0
            for (left, a), (right, b) in combinations(entries, 2):
                if left == right or a.type == b.type == EntityType.FOREIGN:
                    continue
                if frozenset({(left.lower(), name), (right.lower(), name)}) in declared:
                    continue
                count += 1
                if len(examples) < 3:
                    first, second = sorted((f"{left}.{a.name}", f"{right}.{b.name}"))
                    examples.append(f"{first} = {second}")
            if count:
                if count > len(examples):
                    examples.append(f"and {count - len(examples)} more")
                issues.append(ConverterIssue(
                    ConverterIssueType.IMPLICIT_ENTITY_RELATIONSHIP,
                    f"entity '{name}' ({', '.join(examples)})",
                ))
        return issues

    # ------------------------------------------------------------------
    # Time spine and aggregation time dimension (#302)
    # ------------------------------------------------------------------

    @staticmethod
    def _dbt_extension_values(
        nonportable_extensions: Optional[List[OssieNonportableExtension]], key: str
    ) -> List[Any]:
        """The value under `key` of every `DBT` entry that has it, in document order."""
        return [
            ext.data[key]
            for ext in nonportable_extensions or []
            if ext.vendor_name == OssieVendor.DBT.value and isinstance(ext.data, dict) and key in ext.data
        ]

    @classmethod
    def _time_spines_from_extensions(
        cls, nonportable_extensions: Optional[List[OssieNonportableExtension]], element_name: str
    ) -> Tuple[List[PydanticTimeSpine], List[ConverterIssue]]:
        spines: List[PydanticTimeSpine] = []
        issues: List[ConverterIssue] = []
        for value in cls._dbt_extension_values(nonportable_extensions, "time_spines"):
            try:
                if not isinstance(value, list):
                    raise ValueError("time_spines must be a list")
                spines.extend(PydanticTimeSpine.parse_obj(item) for item in value)
            except ValueError:  # a pydantic v1 ValidationError is a ValueError
                issues.append(ConverterIssue(ConverterIssueType.INVALID_DBT_CUSTOM_EXTENSION, element_name))
        return spines, issues

    @classmethod
    def _agg_time_dimension_from_extensions(
        cls, nonportable_extensions: Optional[List[OssieNonportableExtension]]
    ) -> Optional[str]:
        """The stored aggregation time dimension; a malformed or repeated value is ignored."""
        values = [
            v
            for v in cls._dbt_extension_values(nonportable_extensions, "agg_time_dimension")
            if isinstance(v, str) and v
        ]
        return values[0] if len(values) == 1 else None

    @classmethod
    def _defaults_from_extensions(
        cls, nonportable_extensions: Optional[List[OssieNonportableExtension]]
    ) -> Optional[PydanticSemanticModelDefaults]:
        for value in cls._dbt_extension_values(nonportable_extensions, "defaults"):
            if isinstance(value, dict) and isinstance(value.get("agg_time_dimension"), str):
                return PydanticSemanticModelDefaults(agg_time_dimension=value["agg_time_dimension"])
        return None

    @classmethod
    def _primary_entity_from_extensions(
        cls, nonportable_extensions: Optional[List[OssieNonportableExtension]]
    ) -> Optional[str]:
        """A semantic model's primary entity with no key column (e.g. a fact's row entity), if stored."""
        values = [
            v for v in cls._dbt_extension_values(nonportable_extensions, "primary_entity") if isinstance(v, str) and v
        ]
        return values[0] if len(values) == 1 else None

    def _split_joined_filter(
        self,
        expr_str: str,
        datasets: List[OssieDataset],
        dialect: str,
        agg_time_dimension: Optional[str],
        exported: _ExportedFields,
    ) -> Optional[Tuple[str, List[str]]]:
        """Move conditions on related datasets out of `AGG(CASE WHEN cond THEN value END)` into metric filters.

        `COUNT(DISTINCT CASE WHEN cond THEN value END)` is read the same way.

        A MetricFlow SIMPLE metric reads one semantic model, but the dbt -> Ossie side writes a filter through
        an entity (`{{ Dimension('customer__region') }}`) as a column of the related dataset
        (`customers.region`). Each such condition becomes a MetricFlow filter again, through the
        relationship from the value's dataset; conditions on the value's own dataset stay in the CASE.
        Returns (expression, filter templates), or None when the expression has no such condition or a
        reference cannot be resolved (the caller then reports it as before).
        """
        try:
            tree = sqlglot.parse_one(expr_str, read=dialect)
        except sqlglot.errors.SqlglotError:
            return None
        if not isinstance(tree, exp.AggFunc):
            return None
        # sqlglot parses COUNT(DISTINCT x) as Count(this=Distinct(expressions=[x])), so the CASE is one level down.
        distinct = tree.this if isinstance(tree.this, exp.Distinct) and len(tree.this.expressions) == 1 else None
        case = distinct.expressions[0] if distinct is not None else tree.this
        if not isinstance(case, exp.Case):
            return None
        ifs = case.args.get("ifs") or []
        if len(ifs) != 1 or case.args.get("default") is not None:
            return None
        condition, value = ifs[0].this, ifs[0].args.get("true")
        value_owners = {column.table for column in value.find_all(exp.Column)}
        if len(value_owners) != 1 or "" in value_owners:
            return None
        main = value_owners.pop()
        by_name = {dataset.name: dataset for dataset in datasets}
        if main not in by_name:
            return None
        main_dataset = by_name[main]
        agg_time = agg_time_dimension or (
            (self._defaults_from_extensions(main_dataset.nonportable_extensions) or
             PydanticSemanticModelDefaults(agg_time_dimension="")).agg_time_dimension or None
        )
        # Key columns match field names case-insensitively, as in entity classification, and entities are
        # named after the fields.
        def folded(columns: Optional[List[str]]) -> List[str]:
            return [name.casefold() for name in columns or []]

        def field_named(dataset: OssieDataset, column: str) -> Optional[str]:
            # Even an exact spelling cannot distinguish two entities after
            # MetricFlow normalizes their names.
            matches = [f.name for f in dataset.fields or [] if f.name.casefold() == column.casefold()]
            return matches[0] if len(matches) == 1 else None

        def key_entities(dataset: OssieDataset) -> Set[str]:
            # A stored primary_entity qualifies local dimensions but does not create a join key.
            keys = set(folded(dataset.primary_key))
            for unique_key in dataset.unique_keys or []:
                keys.update(folded(unique_key))
            return {f.name.lower() for f in dataset.fields or [] if f.name.casefold() in keys}

        primary_entity = self._primary_entity_from_extensions(main_dataset.nonportable_extensions) or (
            field_named(main_dataset, main_dataset.primary_key[0])
            if main_dataset.primary_key and len(main_dataset.primary_key) == 1
            else None
        )

        def is_key(dataset: OssieDataset, columns: List[str]) -> bool:
            return folded(columns) == folded(dataset.primary_key) or any(
                folded(columns) == folded(key) for key in dataset.unique_keys or []
            )

        # Count paths from the value's dataset before picking an entity. A second
        # path can be written in the opposite direction.
        relationships_to: Dict[str, List[OssieRelationship]] = {}
        for relationship in getattr(self, "_relationships", []):
            if relationship.from_dataset == main and relationship.cardinality is not OssieCardinality.ONE_TO_MANY:
                relationships_to.setdefault(relationship.to, []).append(relationship)
            elif relationship.to == main and relationship.cardinality in (
                OssieCardinality.ONE_TO_MANY, OssieCardinality.ONE_TO_ONE,
            ):
                relationships_to.setdefault(relationship.from_dataset, []).append(relationship)
        entity_to = {}
        shared_key: Dict[str, List[str]] = {}
        for related, found in relationships_to.items():
            target = by_name.get(related)
            if len(found) != 1 or target is None:
                continue
            relationship = found[0]
            if relationship.to == main:
                # Only the declared 'from' side gets a foreign entity for OneToOne.
                if relationship.cardinality is OssieCardinality.ONE_TO_ONE and not is_key(
                    main_dataset, relationship.to_columns
                ):
                    continue
                relationship = relationship.model_copy(update={
                    "from_dataset": main, "to": related,
                    "from_columns": relationship.to_columns, "to_columns": relationship.from_columns,
                    "cardinality": (
                        OssieCardinality.MANY_TO_ONE
                        if relationship.cardinality is OssieCardinality.ONE_TO_MANY
                        else OssieCardinality.ONE_TO_ONE
                    ),
                })
            if (
                len(relationship.from_columns) != 1
                or folded(relationship.to_columns) != folded(relationship.from_columns)
                or not is_key(target, relationship.to_columns)
            ):
                continue
            target_entity = field_named(target, relationship.to_columns[0])
            entity = field_named(main_dataset, relationship.from_columns[0])
            if entity is not None and target_entity is not None and entity != target_entity:
                if entity.lower() != target_entity.lower():
                    continue
                # A case-only match cannot disambiguate two relationships, including
                # a second one declared from the other end.
                if sum(
                    {rel.from_dataset, rel.to} == {main, related} for rel in self._relationships
                ) != 1:
                    continue
                entity = target_entity = entity.lower()
            if entity is None or entity != target_entity:
                continue
            key_holders = [ds.name for ds in datasets if ds.name != main and entity.lower() in key_entities(ds)]
            if related in key_holders:
                # A declared key may have been skipped during field conversion.
                if (main, entity.casefold()) in exported.entities and (related, entity.casefold()) in exported.entities:
                    entity_to[related] = entity
                    # Other datasets keyed on the same entity; a filter dimension one of them also has is ambiguous.
                    shared_key[related] = [name for name in key_holders if name != related]

        def conjuncts(node: exp.Expression) -> List[exp.Expression]:
            node = node.unnest()
            if isinstance(node, exp.And):
                return conjuncts(node.left) + conjuncts(node.right)
            return [node]

        local: List[exp.Expression] = []
        templates: List[str] = []
        for conjunct in conjuncts(condition):
            fields = {(column.table, column.name) for column in conjunct.find_all(exp.Column)}
            owners = {owner for owner, _ in fields}
            if owners <= {main, ""}:
                local.append(conjunct)
                continue
            if not fields <= exported.dimensions:
                return None
            # MetricFlow applies this condition in WHERE. Aggregates and windows
            # inside a subquery belong to that query's own scope.
            if any(
                isinstance(node, (exp.AggFunc, exp.Window))
                for node in conjunct.walk(prune=lambda node: isinstance(node, exp.Query))
            ):
                return None
            # Held in a parenthesis so a condition that is a bare column can be replaced too.
            holder = exp.Paren(this=conjunct.copy())
            for column in list(holder.find_all(exp.Column)):
                # MetricFlow lowercases dimension names when loading the manifest.
                # Keep the actual field and its SQL unchanged.
                dataset = by_name.get(column.table)
                if dataset is None:
                    return None
                dimension = column.name.lower()
                matches = [f for f in dataset.fields or [] if f.name.lower() == dimension]
                if len(matches) != 1 or matches[0].name != column.name:
                    return None
                is_metric_time = column.table == main and column.name == agg_time
                if column.table == main:
                    if is_metric_time:
                        reference = "{{ TimeDimension('metric_time', 'day') }}"
                    elif primary_entity:
                        reference = "{{ Dimension('%s__%s') }}" % (primary_entity.lower(), dimension)
                    else:
                        return None
                elif column.table in entity_to:
                    # MetricFlow cannot tell which of several datasets keyed on the entity this dimension belongs to.
                    if any(
                        name.lower() == dimension
                        for table, name in exported.dimensions
                        if table in shared_key[column.table]
                    ):
                        return None
                    entity = entity_to[column.table].lower()
                    reference = (
                        "{{ TimeDimension('%s__%s', 'day') }}" % (entity, dimension)
                        if matches[0].is_time_dimension()
                        else "{{ Dimension('%s__%s') }}" % (entity, dimension)
                    )
                else:
                    return None
                # In customer__year, MetricFlow reads year as a grain on customer.
                # The metric_time reference has no entity prefix and stays valid.
                if not is_metric_time and dimension in _FILTER_TIME_GRAINS:
                    raise _FilterDimensionNameConflict
                # Only replace column nodes. Placeholder text can also appear
                # in literals or as the prefix of another placeholder. Keep a column
                # node: SQLGlot quotes a Var used as a date unit.
                column.replace(exp.Column(this=exp.Identifier(this=reference, quoted=False)))
            templates.append(holder.this.sql(dialect=dialect))
        if not templates:
            return None
        inner = exp.Case(ifs=[exp.If(this=exp.and_(*local), true=value)]) if local else value
        if distinct is not None:
            distinct.set("expressions", [inner])
        else:
            tree.set("this", inner)
        return tree.sql(dialect=dialect), templates

    @staticmethod
    def _time_binding_issues(
        document: OssieSemanticModel,
        semantic_models: List[PydanticSemanticModel],
        metrics: List[PydanticMetric],
        time_spines: List[PydanticTimeSpine],
        owners: Dict[str, str],
    ) -> List[ConverterIssue]:
        """Report what MetricFlow needs to load the manifest but the Ossie model did not carry.

        Nothing is guessed: with several time dimensions to choose from, or none declared, the
        converter leaves the binding out and says so. `owners` maps every generated sub-metric to
        the metric it was generated from.
        """
        issues: List[ConverterIssue] = []
        simple = [m for m in metrics if m.type_params.metric_aggregation_params is not None]
        if simple and not time_spines:
            issues.append(ConverterIssue(ConverterIssueType.TIME_SPINE_LOSS, document.name))
        defaults = {sm.name: sm.defaults.agg_time_dimension for sm in semantic_models if sm.defaults is not None}
        # Report under the metric the author declared, so a ratio sub-metric is never named, and never
        # under a different metric that merely shares a prefix with it.
        reported: Set[str] = set()
        for metric in simple:
            params = metric.type_params.metric_aggregation_params
            if params.agg_time_dimension or defaults.get(params.semantic_model):
                continue
            owner = owners.get(metric.name, metric.name)
            if owner not in reported:
                reported.add(owner)
                issues.append(ConverterIssue(ConverterIssueType.AGG_TIME_DIMENSION_LOSS, owner))
        return issues

    # ------------------------------------------------------------------
    # Dataset conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _missing_relationship_entity_issues(
        document: OssieSemanticModel, entities: Set[Tuple[str, str]]
    ) -> List[ConverterIssue]:
        """Check both ends of each single-column join against the entities actually exported."""
        if not document.relationships:
            return []
        issues = []
        for rel in document.relationships:
            if len(rel.from_columns) != 1 or len(rel.to_columns) != 1:
                continue
            left = (rel.from_dataset, rel.from_columns[0].casefold())
            right = (rel.to, rel.to_columns[0].casefold())
            if left not in entities or right not in entities:
                issues.append(ConverterIssue(ConverterIssueType.MISSING_RELATIONSHIP_ENTITY, rel.name))
        return issues

    def _convert_dataset(
        self,
        dataset: OssieDataset,
        ossie_sm: OssieSemanticModel,
    ) -> Tuple[PydanticSemanticModel, List[ConverterIssue]]:
        if not isinstance(dataset.source, str):
            raise ValueError(f"Dataset {dataset.name!r} requires a source string for dbt export")
        key_sets = self._build_key_sets(dataset, ossie_sm)

        entities: List[PydanticEntity] = []
        dimensions: List[PydanticDimension] = []
        issues: List[ConverterIssue] = []

        for field in dataset.fields or []:
            selected = self._get_dialect_expression(field.expression)
            if selected is None:
                issues.append(ConverterIssue(ConverterIssueType.UNSUPPORTED_FIELD_EXPRESSION, field.name))
                continue
            expr = self._field_sql(field.expression, selected)
            issues.extend(
                self._classify_field(
                    field,
                    expr,
                    expr if expr != field.name else None,
                    key_sets.primary,
                    key_sets.unique,
                    key_sets.foreign,
                    entities,
                    dimensions,
                )
            )

        primary_entity = self._primary_entity_from_extensions(dataset.nonportable_extensions)
        if key_sets.primary and dimensions and not primary_entity and not any(
            entity.type is EntityType.PRIMARY for entity in entities
        ):
            issues.append(ConverterIssue(ConverterIssueType.MISSING_PRIMARY_ENTITY, dataset.name))

        config, config_issues = self._config_from_custom_extensions(dataset.nonportable_extensions, dataset.name)
        issues.extend(config_issues)
        return (
            PydanticSemanticModel(
                name=dataset.name,
                node_relation=self._parse_source(dataset.source),
                description=dataset.description,
                entities=entities,
                dimensions=dimensions,
                measures=[],
                config=config,
                defaults=self._defaults_from_extensions(dataset.nonportable_extensions),
                primary_entity=primary_entity,
            ),
            issues,
        )

    @staticmethod
    def _config_from_custom_extensions(
        nonportable_extensions: Optional[List[OssieNonportableExtension]],
        element_name: str,
        datatype: Optional[OssieDataType] = None,
    ) -> Tuple[Optional[PydanticSemanticLayerElementConfig], List[ConverterIssue]]:
        """Reconstruct MSI `config.meta` from the `DBT` entry that dbt -> Ossie writes (#42).

        That entry's `data` is a JSON object with `config.meta` under its `meta` key. A `DBT`
        entry without a `meta` key holds other dbt config, such as `materialized` or `tags`,
        and is left alone, like the extensions of other vendors. An empty `meta` is treated
        as absent, as it is in the other direction.

        Ossie documents are external input, so a `DBT` vendor name does not guarantee this
        converter wrote the entry. Data that is not a JSON object, or whose `meta` is not an
        object, is skipped and recorded as `INVALID_DBT_CUSTOM_EXTENSION` rather than
        failing the conversion.

        `datatype` is the element's Ossie datatype; it replaces a `meta.ossie.datatype`
        carried in the entry (see `_with_ossie_datatype`).
        """
        issues: List[ConverterIssue] = []
        restored: Optional[Dict[str, Any]] = None
        for ext in nonportable_extensions or []:
            if ext.vendor_name != OssieVendor.DBT.value:
                continue
            payload = ext.data
            if isinstance(payload, dict) and "meta" not in payload:
                continue
            meta = payload.get("meta") if isinstance(payload, dict) else None
            if not isinstance(meta, dict):
                issues.append(ConverterIssue(ConverterIssueType.INVALID_DBT_CUSTOM_EXTENSION, element_name))
                continue
            if not meta:
                continue
            if restored is None:
                restored = meta
            else:
                issues.append(ConverterIssue(ConverterIssueType.DUPLICATE_DBT_CUSTOM_EXTENSION, element_name))
        if restored is None:
            return None, issues
        return PydanticSemanticLayerElementConfig(meta=_with_ossie_datatype(restored, datatype)), issues

    @staticmethod
    def _msi_label(display_name: Optional[str], label: Optional[str] = None) -> Optional[str]:
        """Prefer Ossie `display_name` (dbt label); fall back to legacy `label`."""
        return display_name or label

    @classmethod
    def _with_meta(cls, config: Optional[PydanticSemanticLayerElementConfig], meta: Dict[str, Any]) -> (
        PydanticSemanticLayerElementConfig
    ):
        return PydanticSemanticLayerElementConfig(meta=meta)

    @classmethod
    def _merge_extended_metadata_into_config(
        cls,
        config: Optional[PydanticSemanticLayerElementConfig],
        extended_metadata: Optional[OssieFieldExtendedMetadata | OssieMetricExtendedMetadata],
    ) -> Optional[PydanticSemanticLayerElementConfig]:
        """Restore portable presentation lifted to `extended_metadata` back into `config.meta`."""
        if extended_metadata is None:
            return config
        meta: Dict[str, Any] = dict(config.meta) if config is not None and config.meta else {}
        payload = extended_metadata.model_dump(exclude_none=True)
        if "hidden" in payload:
            meta["hidden"] = payload["hidden"]
        group_labels = payload.get("group_labels")
        if isinstance(group_labels, list) and group_labels:
            if len(group_labels) == 1:
                meta["group_label"] = group_labels[0]
            else:
                meta["group_labels"] = group_labels
        for key in ("desired_direction", "default_aggregation", "default_time_granularity"):
            if key in payload:
                meta[key] = payload[key]
        if not meta:
            return config
        return cls._with_meta(config, meta)

    @classmethod
    def _config_preserving_categorization_label(
        cls,
        config: Optional[PydanticSemanticLayerElementConfig],
        display_name: Optional[str],
        label: Optional[str],
    ) -> Optional[PydanticSemanticLayerElementConfig]:
        """Keep Ossie categorization `label` when MSI takes the display-name slot.

        MetricFlow has a single `label`. Ossie `display_name` is the dbt display label;
        Ossie `label` is categorization (apache/ossie#287). Whenever Ossie `label` is set,
        store it under `config.meta.ossie.label` so equal display_name/label pairs still
        round-trip (MSI alone cannot tell the two apart).
        """
        if not label:
            return config
        meta: Dict[str, Any] = dict(config.meta) if config is not None and config.meta else {}
        ossie_meta = meta.get("ossie")
        ossie_meta = dict(ossie_meta) if isinstance(ossie_meta, dict) else {}
        ossie_meta["label"] = label
        meta["ossie"] = ossie_meta
        return cls._with_meta(config, meta)

    @staticmethod
    def _build_key_sets(dataset: OssieDataset, ossie_sm: OssieSemanticModel) -> _KeySets:
        """Return a _KeySets with primary, unique, and foreign key column sets for a dataset."""
        for key_type, keys in (
            ("primary key", [dataset.primary_key] if dataset.primary_key else []),
            ("unique key", dataset.unique_keys or []),
        ):
            for key in keys:
                if len(key) > 1:
                    raise ValueError(
                        f"Dataset {dataset.name!r} has composite {key_type} {key!r}; "
                        "MetricFlow entities cannot represent composite keys losslessly"
                    )

        foreign = set()
        for relationship in ossie_sm.relationships or []:
            foreign_dataset = relationship.from_dataset
            foreign_columns = relationship.from_columns
            if relationship.cardinality is OssieCardinality.ONE_TO_MANY:
                foreign_dataset = relationship.to
                foreign_columns = relationship.to_columns
            if foreign_dataset == dataset.name:
                foreign.update(name.casefold() for name in foreign_columns)

        return _KeySets(
            primary={name.casefold() for name in dataset.primary_key or []},
            unique={col.casefold() for keys in (dataset.unique_keys or []) for col in keys},
            foreign=foreign,
        )

    @staticmethod
    def _foreign_pair_issues(
        document: OssieSemanticModel, semantic_models: List[PydanticSemanticModel]
    ) -> List[ConverterIssue]:
        """The importer skips pairs of FOREIGN entities even when their names match."""
        if not document.relationships:
            return []
        foreign = {
            (model.name, entity.name.casefold())
            for model in semantic_models
            for entity in model.entities
            if entity.type == EntityType.FOREIGN
        }
        issues = []
        for rel in document.relationships:
            if len(rel.from_columns) != 1 or len(rel.to_columns) != 1:
                continue
            name = rel.from_columns[0].casefold()
            if name != rel.to_columns[0].casefold():
                continue
            if (rel.from_dataset, name) in foreign and (rel.to, name) in foreign:
                issues.append(ConverterIssue(ConverterIssueType.FOREIGN_ENTITY_RELATIONSHIP_LOSS, rel.name))
        return issues

    def _classify_field(
        self,
        field: OssieField,
        expr: str,
        expr_or_none: Optional[str],
        primary_key_cols: Set[str],
        unique_key_cols: Set[str],
        foreign_key_cols: Set[str],
        entities: List[PydanticEntity],
        dimensions: List[PydanticDimension],
    ) -> List[ConverterIssue]:
        """Classify a single Ossie field and append it to the appropriate list.

        Classification order (first match wins):
        1. primary_key → PRIMARY entity
        2. unique_keys → UNIQUE entity
        3. foreign key (from relationship) → FOREIGN entity
        4. effective time-dimension role → TIME dimension (granularity defaults to DAY)
        5. fallback → CATEGORICAL dimension

        Aggregation info lives on metrics (`metric_aggregation_params`), not on
        semantic model measures, so there is no measure classification step.
        """
        config, issues = self._config_from_custom_extensions(field.nonportable_extensions, field.name, field.datatype)
        config = self._merge_extended_metadata_into_config(config, field.extended_metadata)
        config = self._config_preserving_categorization_label(config, field.display_name, field.label)
        label = self._msi_label(field.display_name, field.label)
        key_name = field.name.casefold()
        if key_name in primary_key_cols:
            entities.append(
                PydanticEntity(
                    name=field.name,
                    type=EntityType.PRIMARY,
                    expr=expr_or_none,
                    description=field.description,
                    label=label,
                    role=None,
                    config=config,
                )
            )
            return issues
        if key_name in unique_key_cols:
            entities.append(
                PydanticEntity(
                    name=field.name,
                    type=EntityType.UNIQUE,
                    expr=expr_or_none,
                    description=field.description,
                    label=label,
                    role=None,
                    config=config,
                )
            )
            return issues
        if key_name in foreign_key_cols:
            entities.append(
                PydanticEntity(
                    name=field.name,
                    type=EntityType.FOREIGN,
                    expr=expr_or_none,
                    description=field.description,
                    label=label,
                    role=None,
                    config=config,
                )
            )
            return issues
        if field.is_time_dimension():
            # Ossie carries no granularity metadata; default to DAY.
            dimensions.append(
                PydanticDimension(
                    name=field.name,
                    type=DimensionType.TIME,
                    type_params=PydanticDimensionTypeParams(time_granularity=TimeGranularity.DAY),
                    expr=expr_or_none,
                    description=field.description,
                    label=label,
                    config=config,
                )
            )
            return issues
        dimensions.append(
            PydanticDimension(
                name=field.name,
                type=DimensionType.CATEGORICAL,
                type_params=None,
                expr=expr_or_none,
                description=field.description,
                label=label,
                config=config,
            )
        )
        return issues

    # ------------------------------------------------------------------
    # Metric conversion
    # ------------------------------------------------------------------

    def _convert_metrics(
        self, ossie_sm: OssieSemanticModel, exported: _ExportedFields
    ) -> Tuple[List[PydanticMetric], List[ConverterIssue], Dict[str, str]]:
        """The manifest metrics, the issues, and every generated sub-metric with the metric that owns it."""
        metrics: List[PydanticMetric] = []
        issues: List[ConverterIssue] = []
        owners: Dict[str, str] = {}
        # Names of document metrics and of sub-metrics generated so far; generated names must not reuse them.
        taken_names: Set[str] = {metric.name for metric in ossie_sm.metrics or []}
        for metric in ossie_sm.metrics or []:
            dialect_expr = self._get_dialect_expression(metric.expression, metric=True)
            dialect = self._sql_dialect(dialect_expr.dialect) if dialect_expr is not None else None
            if dialect_expr is None or dialect is None:
                issues.append(
                    ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, metric.name)
                )
                continue
            config, config_issues = self._config_from_custom_extensions(
                metric.nonportable_extensions, metric.name, metric.datatype
            )
            config = self._merge_extended_metadata_into_config(config, metric.extended_metadata)
            label = self._msi_label(metric.display_name)
            # Reserve sub-metric names on a copy, so a dropped metric leaves no gap in the numbering.
            reserved_names = set(taken_names)
            try:
                converted = self._convert_metric(
                    exported,
                    metric.name,
                    dialect_expr.expression,
                    metric.description,
                    ossie_sm.datasets,
                    dialect,
                    portable_postgres=self._uses_portable_postgres(metric.expression),
                    taken_names=reserved_names,
                    config=config,
                    label=label,
                    agg_time_dimension=self._agg_time_dimension_from_extensions(metric.nonportable_extensions),
                )
                # Sign after restoring user metadata; never replace that metadata.
                mark_ratio_helpers(converted)
                metrics.extend(converted)
                taken_names = reserved_names
                if any(m.filter is not None for m in converted):
                    # The only filters built here are conditions moved out of a CASE (_split_joined_filter).
                    issues.append(ConverterIssue(ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS, metric.name))
                owners.update({m.name: metric.name for m in converted if m.name != metric.name})
            except _UnresolvedRowCountDataset:
                # Also drops a ratio and its sub-metrics as a whole, so nothing references a missing metric.
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.ROW_COUNT_METRIC_DROPPED, element_name=metric.name)
                )
            except _FilterDimensionNameConflict:
                issues.append(ConverterIssue(ConverterIssueType.FILTER_DIMENSION_NAME_CONFLICT, metric.name))
            except _UnsupportedMetricExpression:
                issues.append(
                    ConverterIssue(ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION, metric.name)
                )
            else:
                issues.extend(config_issues)
        return metrics, issues, owners

    def _convert_metric(
        self,
        exported: _ExportedFields,
        name: str,
        expr_str: str,
        description: Optional[str],
        datasets: List[OssieDataset],
        dialect: str = "",
        *,
        portable_postgres: bool = False,
        taken_names: Optional[Set[str]] = None,
        config: Optional[PydanticSemanticLayerElementConfig] = None,
        label: Optional[str] = None,
        is_ratio_input: bool = False,
        agg_time_dimension: Optional[str] = None,
    ) -> List[PydanticMetric]:
        """Return one or more PydanticMetric objects for the given Ossie expression.

        Simple metrics use `metric_aggregation_params` to store aggregation type
        and column expression directly — no intermediate measure is created.

        Multiple metrics are returned when a RATIO metric requires auto-generated
        sub-metrics for its numerator and denominator. Helpers remain public,
        while the owning ratio carries provenance alongside its restored metadata.
        Their names are added to `taken_names`, which holds every name already in use.
        """
        if taken_names is None:
            taken_names = {name}
        # --- SIMPLE: single aggregation ---
        filter_templates: List[str] = []
        split = self._split_joined_filter(expr_str, datasets, dialect, agg_time_dimension, exported)
        if split is not None:
            expr_str, filter_templates = split
        agg_result = _extract_agg_info(expr_str, dialect)
        if agg_result is not None:
            agg, col, percentile, use_discrete = agg_result
            # Only scalar inputs use SQL division. MetricFlow handles the
            # quotients between aggregates, including nested RATIO metrics.
            if portable_postgres:
                col = postgres_division_sql(col)
            is_row_count = agg is AggregationType.COUNT and col == ROW_COUNT_EXPR
            if is_row_count or (agg is AggregationType.SUM and _is_constant_expr(col)):
                # A constant, not a column: it must not go through the column → dataset lookup.
                semantic_model_name = self._find_dataset_for_row_count(expr_str, datasets, dialect)
            else:
                semantic_model_name = self._find_dataset_for_col(expr_str, datasets, dialect)
                dataset = next(dataset for dataset in datasets if dataset.name == semantic_model_name)
                col = self._expand_metric_fields(col, dataset, dialect)
            agg_params = (
                PydanticMeasureAggregationParameters(
                    percentile=percentile,
                    use_discrete_percentile=use_discrete,
                )
                if percentile is not None
                else None
            )
            return [
                PydanticMetric(
                    name=name,
                    description=description,
                    label=label,
                    type=MetricType.SIMPLE,
                    type_params=PydanticMetricTypeParams(
                        expr=col,
                        # MetricFlow lowers COUNT to SUM of row indicators, which is NULL on empty input.
                        # Keep generated ratio inputs unchanged so filling cannot alter the quotient.
                        fill_nulls_with=0 if agg is AggregationType.COUNT and not is_ratio_input else None,
                        metric_aggregation_params=PydanticMetricAggregationParams(
                            semantic_model=semantic_model_name,
                            agg=agg,
                            agg_params=agg_params,
                            agg_time_dimension=agg_time_dimension,
                            non_additive_dimension=None,
                        ),
                    ),
                    filter=PydanticWhereFilterIntersection(
                        where_filters=[PydanticWhereFilter(where_sql_template=t) for t in filter_templates]
                    )
                    if filter_templates
                    else None,
                    metadata=None,
                    config=config,
                )
            ]

        # --- RATIO: (num_expr) / (den_expr) ---
        ratio_result = _try_parse_ratio(expr_str, dialect)
        if ratio_result is not None:
            num_expr, den_expr = ratio_result
            # MetricFlow rejects names containing a double underscore, so use a single one.
            num_name = _unique_metric_name(f"{name}_numerator", taken_names)
            den_name = _unique_metric_name(f"{name}_denominator", taken_names)
            # Helpers are converter-generated. Copying the author's meta onto them
            # would duplicate it on the next dbt -> Ossie pass.
            num_metrics = self._convert_metric(
                exported,
                num_name, num_expr, None, datasets, dialect,
                portable_postgres=portable_postgres, taken_names=taken_names, agg_time_dimension=agg_time_dimension,
                is_ratio_input=True,
            )
            den_metrics = self._convert_metric(
                exported,
                den_name, den_expr, None, datasets, dialect,
                portable_postgres=portable_postgres, taken_names=taken_names, agg_time_dimension=agg_time_dimension,
                is_ratio_input=True,
            )
            ratio_metric = PydanticMetric(
                name=name,
                description=description,
                label=label,
                type=MetricType.RATIO,
                type_params=PydanticMetricTypeParams(
                    numerator=PydanticMetricInput(name=num_name, filter=None, alias=None),
                    denominator=PydanticMetricInput(name=den_name, filter=None, alias=None),
                ),
                filter=None,
                metadata=None,
                config=config,
            )
            return [*num_metrics, *den_metrics, ratio_metric]

        if _contains_distinct_row_count(expr_str, dialect):
            raise _UnresolvedRowCountDataset(f"{expr_str!r} has no sensible SIMPLE or RATIO translation")

        raise _UnsupportedMetricExpression(expr_str)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _find_dataset_for_col(
        self,
        raw_expr_str: str,
        datasets: List[OssieDataset],
        dialect: str = "",
    ) -> str:
        """Resolve every referenced column to one model, never a rendered scalar body."""
        columns = list(sqlglot.parse_one(raw_expr_str, read=dialect).find_all(exp.Column))
        qualifiers = {
            ".".join(part.name for part in column.parts[:-1])
            for column in columns
            if len(column.parts) > 1
        }
        owners: Set[str] = set()
        for column in columns:
            if len(column.parts) > 1:
                qualifier = ".".join(part.name for part in column.parts[:-1])
                matches = [dataset.name for dataset in datasets if dataset.name == qualifier]
                if not matches:
                    matches = [
                        dataset.name for dataset in datasets
                        if _strip_qualifier(dataset.name) == _strip_qualifier(qualifier)
                    ]
                if not matches and not any(part.args.get("quoted") for part in column.parts[:-1]):
                    matches = [
                        dataset.name for dataset in datasets
                        if _strip_qualifier(dataset.name).casefold() == _strip_qualifier(qualifier).casefold()
                    ]
                if not matches and len(datasets) == 1 and len(qualifiers) == 1:
                    matches = [datasets[0].name]
            else:
                matches = [
                    dataset.name for dataset in datasets
                    if any(self._field_matches_column(field, column) for field in dataset.fields or [])
                ]
                if not matches and len(datasets) == 1:
                    matches = [datasets[0].name]
            if len(matches) != 1:
                raise _UnsupportedMetricExpression(
                    f"{column.sql(dialect=dialect)!r} does not identify one semantic model"
                )
            owners.add(matches[0])
        if not columns and len(datasets) == 1:
            return datasets[0].name
        if len(owners) != 1:
            raise _UnsupportedMetricExpression(
                f"{raw_expr_str!r} does not identify one semantic model"
            )
        return owners.pop()

    def _uses_portable_postgres(self, expression: OssieExpression) -> bool:
        # A portable ROUND can already have been rendered as PostgreSQL.
        # Check which input was selected, not the dialect of the result.
        return (
            self._dialect == OssieDialect.POSTGRES
            and expression.sql is not None
            and not any(item.dialect == self._dialect for item in expression.nonportable_dialects or [])
        )

    def _field_sql(self, expression: OssieExpression, selected: OssieDialectExpression) -> str:
        if self._uses_portable_postgres(expression):
            return postgres_division_sql(selected.expression)
        return selected.expression

    def _expand_metric_fields(self, sql: str, dataset: OssieDataset, dialect: str) -> str:
        """Replace logical field names with source SQL before writing a dbt metric."""
        fields = {field.name: field for field in dataset.fields or []}
        tree = sqlglot.parse_one(sql, read=dialect)
        changed = False
        renderer = dialect
        for column in list(tree.find_all(exp.Column)):
            field = fields.get(column.name)
            if field is None and not column.this.quoted:
                matches = [field for name, field in fields.items() if name.casefold() == column.name.casefold()]
                if len(matches) > 1:
                    raise _UnsupportedMetricExpression(f"Ambiguous field {column.name!r} in {dataset.name!r}")
                field = matches[0] if matches else None
            if field is None:
                # Earlier converters emitted source column names directly.
                continue
            expression = self._get_dialect_expression(field.expression)
            if expression is None:
                raise _UnsupportedMetricExpression(f"Field {field.name!r} has no SQL expression")
            try:
                reader = self._sql_dialect(expression.dialect)
                source = sqlglot.parse_one(self._field_sql(field.expression, expression), read=reader)
            except sqlglot.errors.SqlglotError as exc:
                raise _UnsupportedMetricExpression(f"Cannot parse source SQL for {field.name!r}") from exc
            if reader == "postgres" and any(diff.args.get("unit") is not None for diff in source.find_all(exp.DateDiff)):
                raise _UnsupportedMetricExpression(f"Ambiguous PostgreSQL DATEDIFF in {field.name!r}")
            if source == column:
                continue
            if self._dialect == OssieDialect.POSTGRES and reader == "postgres" and dialect == "snowflake":
                # The Snowflake renderer writes EXTRACT as DATE_PART with an
                # unquoted unit, which PostgreSQL interprets as a column.
                if source.find(exp.Extract) is not None:
                    renderer = "postgres"
                # A portable metric uses the Snowflake renderer. Keep PostgreSQL
                # function names instead of emitting GREATEST_IGNORE_NULLS or LEAST_IGNORE_NULLS.
                for comparison in source.find_all(exp.Greatest, exp.Least):
                    comparison.set("ignore_nulls", False)
            if reader == "snowflake" and dialect in PORTABLE_METRIC_WRITERS.values():
                # A portable field read by the Snowflake reader is written for the metric's target.
                source = portable_to_target_tree(source, dialect)
            if isinstance(source, exp.Alias):
                # Older documents sometimes repeat an unquoted display name as
                # the source, even when the metric reads it as one quoted column.
                if column.this.quoted and expression.expression == field.name:
                    continue
                raise _UnsupportedMetricExpression(f"Field {field.name!r} does not contain scalar SQL")
            if not isinstance(source, (exp.Column, exp.Literal)):
                source = exp.Paren(this=source)
            if tree is column:
                tree = source
            else:
                column.replace(source)
            changed = True
        if renderer == "postgres":
            # An untyped division would gain a DOUBLE PRECISION cast that postgres_division_sql already handles.
            for division in tree.find_all(exp.Div):
                division.set("typed", True)
        return tree.sql(dialect=renderer) if changed else sql

    def _field_matches_column(self, field: OssieField, column: exp.Column) -> bool:
        if field.name == column.name:
            return True
        dialect_expr = self._get_dialect_expression(field.expression)
        if dialect_expr is None:
            return False
        try:
            field_expr = sqlglot.parse_one(
                dialect_expr.expression, read=self._sql_dialect(dialect_expr.dialect)
            )
        except sqlglot.errors.SqlglotError:
            return False
        return isinstance(field_expr, exp.Column) and field_expr.name == column.name

    @staticmethod
    def _find_dataset_for_row_count(
        raw_expr_str: str, datasets: List[OssieDataset], dialect: str = ""
    ) -> str:
        """Determine which dataset a ``COUNT(*)`` counts the rows of.

        Only the qualifier decides: ``COUNT(orders.*)`` names ``orders`` (a schema prefix such as
        ``db.orders.*`` is matched on its last segment). A bare ``COUNT(*)`` is only unambiguous when the
        document has a single dataset; otherwise guessing would count the rows of an unrelated table.
        Raises ``_UnresolvedRowCountDataset`` when no single dataset can be determined.
        """
        dataset_names = [dataset.name for dataset in datasets]
        qualifier = _get_dataset_qualifier(raw_expr_str, dialect)
        if qualifier is None:
            if len(dataset_names) == 1:
                return dataset_names[0]
            raise _UnresolvedRowCountDataset(
                f"'COUNT(*)' is ambiguous with {len(dataset_names)} datasets ({', '.join(dataset_names)})"
            )

        if qualifier in dataset_names:
            return qualifier
        by_last_segment = [name for name in dataset_names if _strip_qualifier(name) == _strip_qualifier(qualifier)]
        if len(by_last_segment) == 1:
            return by_last_segment[0]
        raise _UnresolvedRowCountDataset(
            f"'COUNT({qualifier}.*)' does not match exactly one dataset ({', '.join(dataset_names)})"
        )

    def _get_dialect_expression(
        self, ossie_expr: OssieExpression, *, metric: bool = False
    ) -> Optional[OssieDialectExpression]:
        """Return the expression for the preferred dialect.

        With ``metric=True``, portable ``sql`` is also written in the converter's dialect when it
        has a verified writer (``PORTABLE_METRIC_WRITERS``). Fields keep the author's text.
        """
        selected = self._select_dialect_expression(ossie_expr)
        writer = PORTABLE_METRIC_WRITERS.get(self._dialect.value)
        if (
            metric
            and writer is not None
            and selected is not None
            and ossie_expr.sql is not None
            and not any(item.dialect == self._dialect for item in ossie_expr.nonportable_dialects or [])
        ):
            sql = transpile_portable_metric_sql(
                selected.expression, writer, read=writer if selected.dialect == self._dialect else "snowflake"
            )
            if sql is not None:
                return OssieDialectExpression(dialect=self._dialect, expression=sql)
        return selected

    def _select_dialect_expression(
        self, ossie_expr: OssieExpression
    ) -> Optional[OssieDialectExpression]:
        """Pick the expression by preference.

        Preference order: the converter's dialect, then the top-level ``sql``, then
        the first entry available. The top-level ``sql`` is written in OSSIE_SQL_2026,
        Ossie's portable expression language, based on ANSI SQL:2003 Core, so it is
        read as ANSI_SQL is. A ``nonportable_dialects`` entry labelled OSSIE_SQL_2026
        is opaque (apache/ossie#868), so it is never selected.
        Exclude non-SQL entries before applying that order to fields and metrics.

        `nonportable_dialects` has no `uniqueItems` constraint, so one dialect may appear
        more than once. The first entry wins in that case, as it already does
        for the converter's own dialect.
        """
        ossie_sql_expr: Optional[OssieDialectExpression] = (
            OssieDialectExpression(dialect=_PORTABLE_SQL, expression=ossie_expr.sql)
            if ossie_expr.sql is not None
            else None
        )
        first_expr: Optional[OssieDialectExpression] = ossie_sql_expr

        for dialect_expr in ossie_expr.nonportable_dialects or []:
            if dialect_expr.dialect.upper() == _PORTABLE_SQL:
                continue
            if self._sql_dialect(dialect_expr.dialect) is None:
                continue
            if first_expr is None:
                first_expr = dialect_expr
            if dialect_expr.dialect == self._dialect:
                return dialect_expr

        if ossie_sql_expr is not None and self._dialect == OssieDialect.POSTGRES:
            sql = postgres_date_part_sql(ossie_sql_expr.expression)
            if sql != ossie_sql_expr.expression:
                ossie_sql_expr = OssieDialectExpression(dialect=OssieDialect.POSTGRES, expression=sql)
            sql = postgres_datediff_sql(ossie_sql_expr.expression)
            if sql != ossie_sql_expr.expression:
                ossie_sql_expr = OssieDialectExpression(dialect=OssieDialect.POSTGRES, expression=sql)

        if ossie_sql_expr is not None:
            if self._dialect == OssieDialect.POSTGRES:
                sql = postgres_extraction_sql(ossie_sql_expr.expression, ossie_expr.sql)
                if sql != ossie_sql_expr.expression:
                    ossie_sql_expr = OssieDialectExpression(dialect=OssieDialect.POSTGRES, expression=sql)
                sql = postgres_comparison_sql(ossie_sql_expr.expression)
                ossie_sql_expr = ossie_sql_expr.model_copy(update={"expression": sql})
                sql = postgres_round_sql(ossie_sql_expr.expression)
                if sql != ossie_sql_expr.expression:
                    # The Snowflake reader gives a bare NUMERIC cast scale zero.
                    return OssieDialectExpression(dialect=OssieDialect.POSTGRES, expression=sql)
            return ossie_sql_expr
        return first_expr

    @staticmethod
    def _sql_dialect(dialect: str) -> Optional[str]:
        # SQLGlot also registers non-SQL expression languages; those are not SQL fallbacks.
        if dialect in {
            OssieDialect.DAX,
            OssieDialect.MDX,
            OssieDialect.MAQL,
            OssieDialect.TABLEAU,
            OssieDialect.SIGMA,
            OssieDialect.THOUGHTSPOT,
        }:
            return None
        # The portable core's DATEADD/DATEDIFF unit-first syntax matches this reader.
        if dialect in {OssieDialect.ANSI_SQL, _PORTABLE_SQL}:
            return "snowflake"
        reader = dialect.lower()
        try:
            sqlglot.Dialect.get_or_raise(reader)
        except ValueError:
            return None
        return reader

    @staticmethod
    def _parse_source(source: str) -> PydanticNodeRelation:
        """Parse `schema.table` or `db.schema.table` into a PydanticNodeRelation."""
        parts = source.split(".")
        if len(parts) >= 3:
            database, schema, alias = parts[0], parts[1], ".".join(parts[2:])
            return PydanticNodeRelation(alias=alias, schema_name=schema, database=database)
        if len(parts) == 2:
            schema, alias = parts
            return PydanticNodeRelation(alias=alias, schema_name=schema)
        return PydanticNodeRelation(alias=source, schema_name="")
