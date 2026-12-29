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

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Dict, List, Optional, Sequence, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from ossie import (
    OssieCardinality,
    OssieDefaultAggregation,
    OssieDesiredDirection,
    OssieFieldExtendedMetadata,
    OssieMetricExtendedMetadata,
    OssieNonportableExtension,
    OssieDataType,
    OssieDataset,
    OssieDialect,
    OssieDialectExpression,
    OssieDimension,
    OssieExpression,
    OssieField,
    OssieMetric,
    OssieRelationship,
    OssieSemanticModel,
    OssieTimeGranularity,
    OssieVendor,
)
from ossie_dbt.converter_issues import ConverterIssue, ConverterIssueType, ConverterResult
from ossie_dbt.expression_utils import (
    PORTABLE_SQL_READER,
    _is_constant_expr,
    column_span,
    is_portable_sql,
    replace_columns_in_sql,
)
from ossie_dbt.filter_utils import _collect_filter_templates, _render_metric_filter
from ossie_dbt.ratio_helpers import unchanged_ratio_helpers

from metricflow_semantic_interfaces.enum_extension import assert_values_exhausted
from metricflow_semantic_interfaces.implementations.node_relation import PydanticNodeRelation
from metricflow_semantic_interfaces.implementations.semantic_manifest import PydanticSemanticManifest
from metricflow_semantic_interfaces.implementations.time_spine import (
    PydanticTimeSpine,
    PydanticTimeSpinePrimaryColumn,
)
from metricflow_semantic_interfaces.protocols.dimension import Dimension
from metricflow_semantic_interfaces.protocols.entity import Entity
from metricflow_semantic_interfaces.protocols.measure import (
    Measure,
    MeasureAggregationParameters,
)
from metricflow_semantic_interfaces.protocols.meta import SemanticLayerElementConfig
from metricflow_semantic_interfaces.protocols.metric import Metric
from metricflow_semantic_interfaces.protocols.semantic_model import SemanticModel
from metricflow_semantic_interfaces.transformations.convert_count import ConvertCountMetricToSumRule
from metricflow_semantic_interfaces.transformations.semantic_manifest_transformer import (
    PydanticSemanticManifestTransformer,
)
from metricflow_semantic_interfaces.type_enums import (
    AggregationType,
    DataType,
    DimensionType,
    EntityType,
    MetricType,
)


# A source column that can name a new field: an unquoted SQL identifier without vendor characters such as $.
_PLAIN_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_MSI_TO_OSSIE_DATATYPE = {
    DataType.STRING: OssieDataType.STRING,
    DataType.INTEGER: OssieDataType.INTEGER,
    DataType.DECIMAL: OssieDataType.DECIMAL,
    DataType.FLOAT: OssieDataType.FLOAT,
    DataType.BOOLEAN: OssieDataType.BOOLEAN,
    DataType.DATE: OssieDataType.DATE,
    DataType.TIME: OssieDataType.TIME,
    DataType.DATETIME: OssieDataType.DATE_TIME,
    DataType.DATETIME_TZ: OssieDataType.DATE_TIME_TZ,
    DataType.OPAQUE: OssieDataType.OPAQUE,
}


@dataclass(frozen=True)
class _EntityEntry:
    dataset: str
    entity_type: EntityType


def _has_nonportable_semantics(
    metric: Metric,
    metric_index: Dict[str, Metric],
    visiting: Optional[set[str]] = None,
) -> bool:
    """Return whether a metric uses semantics Ossie cannot represent."""
    if metric.type is MetricType.CUMULATIVE or metric.type is MetricType.CONVERSION:
        return True

    visiting = visiting or set()
    if metric.name in visiting:
        return False
    visiting.add(metric.name)

    params = metric.type_params
    if params.window is not None or params.grain_to_date is not None:
        return True
    # A semi-additive metric (e.g. stock on hand) is not a plain aggregate over all rows.
    agg_params = params.metric_aggregation_params
    if agg_params is not None and agg_params.non_additive_dimension is not None:
        return True

    inputs = list(params.metrics or [])
    if params.numerator is not None:
        inputs.append(params.numerator)
    if params.denominator is not None:
        inputs.append(params.denominator)

    for input_metric in inputs:
        if input_metric.offset_window is not None or input_metric.offset_to_grain is not None:
            return True
        dependency = metric_index.get(input_metric.name)
        if dependency is not None and _has_nonportable_semantics(dependency, metric_index, visiting):
            return True
    return False


def _has_timespine_semantics(
    metric: Metric,
    metric_index: Dict[str, Metric],
    visiting: Optional[set[str]] = None,
) -> bool:
    """Return whether a metric relies on time-spine null filling.

    ``join_to_timespine`` and ``fill_nulls_with`` change which rows appear and
    what an empty group reads as, and neither is expressible in an Ossie
    expression. Neither changes the aggregation itself, though, so the base
    expression stays faithful -- the same situation as a CUMULATIVE metric,
    which is preserved with an issue rather than dropped.
    """
    visiting = visiting or set()
    if metric.name in visiting:
        return False
    visiting.add(metric.name)

    params = metric.type_params
    if params.join_to_timespine or params.fill_nulls_with is not None:
        return True

    inputs = list(params.metrics or [])
    if params.numerator is not None:
        inputs.append(params.numerator)
    if params.denominator is not None:
        inputs.append(params.denominator)

    for input_metric in inputs:
        dependency = metric_index.get(input_metric.name)
        if dependency is not None and _has_timespine_semantics(dependency, metric_index, visiting):
            return True
    return False


class AmbiguousDerivedReferenceError(Exception):
    """A DERIVED metric's expression reference does not resolve to a single expression.

    Raised by the expression resolver and handled in :meth:`MSIToOssieConverter.convert`,
    which drops the metric and records a ConverterIssue rather than failing the run.
    """


class MSIToOssieConverter:
    """Converts an MSI SemanticManifest into an Ossie Document.

    Holds no per-call state on the instance, so one instance may be reused, including concurrently
    from multiple threads, across any number of ``convert()`` calls.
    """

    def __init__(self, dialect: Optional[str] = None) -> None:
        self._dialect = dialect

    def convert(
        self, manifest: PydanticSemanticManifest, ossie_model_name: str = "semantic_model"
    ) -> ConverterResult[OssieSemanticModel]:
        helper_families = unchanged_ratio_helpers(manifest.metrics, manifest.saved_queries)
        manifest = PydanticSemanticManifestTransformer.transform(manifest)
        issues: List[ConverterIssue] = []

        datasets = [self._convert_semantic_model(sm) for sm in manifest.semantic_models]
        if not datasets:
            raise ValueError(
                "Manifest contains no semantic models; an Ossie semantic model requires at least one dataset."
            )

        entity_index, entity_issues = self._build_entity_index(manifest.semantic_models)
        issues.extend(entity_issues)
        relationships = self._build_relationships(entity_index)

        metric_index = self._build_metric_index(manifest.metrics)
        dataset_index = {dataset.name: dataset for dataset in datasets}
        fields_by_dataset = {dataset.name: list(dataset.fields or []) for dataset in datasets}
        semantic_model_index = {sm.name: sm for sm in manifest.semantic_models}
        # A SIMPLE metric can leave its time dimension to the model default, and that default is a
        # binding just as much as an explicit one is; the metric level lookup below would otherwise
        # read a conflict between the legs of a ratio as a single agreed binding (#302 review).
        model_defaults: Dict[str, Optional[str]] = {
            name: sm.defaults.agg_time_dimension if sm.defaults is not None else None
            for name, sm in semantic_model_index.items()
        }
        expression_cache: Dict[Tuple[str, Tuple[str, ...]], Tuple[str, bool]] = {}

        ossie_metrics: List[OssieMetric] = []
        for metric in manifest.metrics:
            if metric.type is MetricType.CONVERSION:
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.CONVERSION_METRIC_DROPPED, element_name=metric.name)
                )
                continue
            if metric.type_params.is_private:
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.PRIVATE_METRIC_DROPPED, element_name=metric.name)
                )
                continue
            if metric.type is MetricType.CUMULATIVE:
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.CUMULATIVE_SEMANTICS_LOSS, element_name=metric.name)
                )
            elif _has_nonportable_semantics(metric, metric_index):
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS,
                        element_name=metric.name,
                    )
                )
                continue
            elif _has_timespine_semantics(metric, metric_index):
                # Null filling is lost; the aggregation is not. Preserve the
                # expression and report the loss, as CUMULATIVE above does.
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.TIMESPINE_SEMANTICS_LOSS,
                        element_name=metric.name,
                    )
                )
            try:
                expr, used_case_filter = self._resolve_metric_expression(
                    metric, metric_index, expression_cache, dataset_index, fields_by_dataset, semantic_model_index
                )
            except AmbiguousDerivedReferenceError:
                # Every other unsupported shape drops one metric and records an issue;
                # an ambiguous reference is no reason to fail the whole conversion.
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.AMBIGUOUS_REFERENCE_METRIC_DROPPED,
                        element_name=metric.name,
                    )
                )
                continue
            if used_case_filter:
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS,
                        element_name=metric.name,
                    )
                )
            leaf_bindings = self._leaf_time_bindings(metric, metric_index, model_defaults)
            agg_time_extension = None
            resolved = {binding or default for binding, default in leaf_bindings if binding or default}
            if len(resolved) > 1:
                # One Ossie metric cannot carry several bindings, and picking one would be a guess.
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.AGG_TIME_DIMENSION_LOSS, element_name=metric.name
                    )
                )
            elif len(resolved) == 1:
                binding = next(iter(resolved))
                # Skip the entry only when every leaf already carries the binding as its model default.
                if not all(default == binding for _, default in leaf_bindings):
                    agg_time_extension = {"agg_time_dimension": binding}
            # Measure annotations declare aggregate result types, including on generated metrics.
            # Preserve recognized annotations without validating SQL/type compatibility.
            metric_extended, metric_meta_keys = self._metric_extended_metadata_from_meta(metric.config)
            ossie_metrics.append(
                OssieMetric(
                    name=metric.name,
                    expression=self._make_expression(expr, generated_ratio=metric.type is MetricType.RATIO),
                    display_name=metric.label,
                    description=metric.description,
                    datatype=self._resolve_datatype(metric.datatype, metric.config),
                    extended_metadata=metric_extended,
                    nonportable_extensions=self._with_dbt_extension(
                        self._custom_extensions_from_meta(metric.config, strip_keys=metric_meta_keys),
                        agg_time_extension,
                    ),
                )
            )
            if len(manifest.semantic_models) > 1 and self._aggregates_a_constant(metric):
                # SUM(1) and the like carry no column, so the semantic model the metric belonged to
                # cannot be written into the Ossie expression. Converting it back refuses rather than
                # guesses (ROW_COUNT_METRIC_DROPPED); record the loss here so it is not silent.
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.CONSTANT_METRIC_SEMANTIC_MODEL_LOSS,
                        element_name=metric.name,
                    )
                )

        # Only an unchanged generated family with an exported owner and no other loss can
        # be folded away. Never suppress private-metric warnings: inlining an
        # expression cannot preserve visibility, filters, or every other consumer.
        exported = {metric.name for metric in ossie_metrics}
        # The owner inlines its helpers' filters and reports their FILTER_CASE_SEMANTICS_LOSS itself.
        lossy = {
            issue.element_name
            for issue in issues
            if issue.issue_type is not ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS
        }
        helpers = set()
        for owner, names in helper_families.items():
            if owner in exported and not ({owner, *names} & lossy):
                helpers.update(names)
        ossie_metrics = [metric for metric in ossie_metrics if metric.name not in helpers]
        issues = [
            issue
            for issue in issues
            if issue.issue_type is not ConverterIssueType.FILTER_CASE_SEMANTICS_LOSS
            or issue.element_name not in helpers
        ]

        # Metric conversion can accumulate new fields. Copy the frozen datasets
        # that need those fields before exporting them.
        datasets_with_metric_fields = [
            dataset.model_copy(update={"fields": fields_by_dataset[dataset.name]})
            if len(fields_by_dataset[dataset.name]) > len(dataset.fields or [])
            else dataset
            for dataset in datasets
        ]

        return ConverterResult(
            output=OssieSemanticModel(
                version="0.3.0.dev0",
                name=ossie_model_name,
                datasets=datasets_with_metric_fields,
                relationships=relationships if relationships else None,
                metrics=ossie_metrics if ossie_metrics else None,
                nonportable_extensions=self._with_dbt_extension(
                    None, self._time_spine_extension(manifest.project_configuration)
                ),
            ),
            issues=issues,
        )

    def _convert_semantic_model(self, sm: SemanticModel) -> OssieDataset:
        fields: List[OssieField] = []
        for entity in sm.entities:
            fields.append(self._convert_entity(entity))
        for dim in sm.dimensions:
            fields.append(self._convert_dimension(dim))
        for measure in sm.measures:
            fields.append(self._convert_measure(measure))

        primary_key, unique_keys = self._extract_keys(sm.entities)

        return OssieDataset(
            name=sm.name,
            source=sm.node_relation.relation_name,
            primary_key=primary_key,
            unique_keys=unique_keys if unique_keys else None,
            description=sm.description,
            fields=fields if fields else None,
            nonportable_extensions=self._with_dbt_extension(
                self._custom_extensions_from_meta(sm.config),
                {
                    **(
                        {"defaults": {"agg_time_dimension": sm.defaults.agg_time_dimension}}
                        if sm.defaults is not None and sm.defaults.agg_time_dimension
                        else {}
                    ),
                    **({"primary_entity": sm.primary_entity} if sm.primary_entity else {}),
                }
                or None,
            ),
        )

    def _convert_dimension(self, dim: Dimension) -> OssieField:
        expr = dim.expr if dim.expr is not None else dim.name
        is_time = dim.type is DimensionType.TIME
        extended, meta_keys = self._field_extended_metadata_from_meta(dim.config)
        categorization_label = self._categorization_label_from_meta(dim.config)

        return OssieField(
            name=dim.name,
            expression=self._make_expression(expr),
            dimension=OssieDimension(is_time=is_time),
            # dbt `label` is a display name; Ossie `label` is categorization (apache/ossie#287).
            display_name=dim.label,
            label=categorization_label,
            description=dim.description,
            datatype=self._resolve_datatype(dim.datatype, dim.config),
            extended_metadata=extended,
            nonportable_extensions=self._custom_extensions_from_meta(
                dim.config,
                strip_keys=meta_keys,
                strip_ossie_label=categorization_label is not None,
            ),
        )

    @staticmethod
    def _resolve_datatype(
        native_datatype: Optional[DataType], config: Optional[SemanticLayerElementConfig]
    ) -> Optional[OssieDataType]:
        """Prefer MetricFlow's native datatype, falling back to dbt's meta.ossie extension."""
        if native_datatype in _MSI_TO_OSSIE_DATATYPE:
            return _MSI_TO_OSSIE_DATATYPE[native_datatype]
        elif config is not None:
            ossie_meta = config.meta.get("ossie")
            if not isinstance(ossie_meta, dict):
                return None
            datatype = ossie_meta.get("datatype")
            if not isinstance(datatype, str):
                return None
            try:
                return OssieDataType(datatype)
            except ValueError:
                return None
        else:
            return None

    def _convert_entity(self, entity: Entity) -> OssieField:
        expr = entity.expr if entity.expr is not None else entity.name
        extended, meta_keys = self._field_extended_metadata_from_meta(entity.config)
        categorization_label = self._categorization_label_from_meta(entity.config)

        return OssieField(
            name=entity.name,
            expression=self._make_expression(expr),
            display_name=entity.label,
            label=categorization_label,
            description=entity.description,
            datatype=self._resolve_datatype(None, entity.config),
            extended_metadata=extended,
            nonportable_extensions=self._custom_extensions_from_meta(
                entity.config,
                strip_keys=meta_keys,
                strip_ossie_label=categorization_label is not None,
            ),
        )

    def _convert_measure(self, measure: Measure) -> OssieField:
        expr = measure.expr if measure.expr is not None else measure.name
        extended, meta_keys = self._field_extended_metadata_from_meta(measure.config)
        categorization_label = self._categorization_label_from_meta(measure.config)

        return OssieField(
            name=measure.name,
            expression=self._make_expression(expr),
            display_name=measure.label,
            label=categorization_label,
            description=measure.description,
            datatype=self._resolve_datatype(None, measure.config),
            extended_metadata=extended,
            nonportable_extensions=self._custom_extensions_from_meta(
                measure.config,
                strip_keys=meta_keys,
                strip_ossie_label=categorization_label is not None,
            ),
        )

    @staticmethod
    def _categorization_label_from_meta(config: Optional[SemanticLayerElementConfig]) -> Optional[str]:
        """Ossie categorization `label` stashed under `config.meta.ossie.label` on import."""
        if config is None or not config.meta:
            return None
        ossie_meta = config.meta.get("ossie")
        if not isinstance(ossie_meta, dict):
            return None
        label = ossie_meta.get("label")
        return label if isinstance(label, str) and label else None

    @staticmethod
    def _enum_or_none(enum_cls: Any, value: Any) -> Any:
        if not isinstance(value, str):
            return None
        try:
            return enum_cls(value)
        except ValueError:
            return None

    @classmethod
    def _group_labels_from_meta(cls, meta: Dict[str, Any]) -> Tuple[Optional[List[str]], frozenset[str]]:
        """Merge `group_labels` and `group_label` without dropping either.

        A list under `group_labels` is the base. A string `group_label` is appended
        when it is not already in that list. Only keys that were actually consumed are
        returned for stripping; a non-string `group_label` stays in the stash.
        """
        labels: List[str] = []
        consumed: set[str] = set()
        raw_labels = meta.get("group_labels")
        if isinstance(raw_labels, list) and all(isinstance(item, str) and item for item in raw_labels):
            labels.extend(raw_labels)
            consumed.add("group_labels")
        elif raw_labels is not None:
            # Malformed list: do not treat group_label as a substitute; leave both in the stash.
            return None, frozenset()
        group_label = meta.get("group_label")
        if isinstance(group_label, str) and group_label:
            if group_label not in labels:
                labels.append(group_label)
            consumed.add("group_label")
        if not labels:
            return None, frozenset()
        return labels, frozenset(consumed)

    @classmethod
    def _field_extended_metadata_from_meta(
        cls, config: Optional[SemanticLayerElementConfig]
    ) -> Tuple[Optional[OssieFieldExtendedMetadata], frozenset[str]]:
        """Lift portable presentation keys from `config.meta` into `extended_metadata` (ossie#287)."""
        if config is None or not config.meta:
            return None, frozenset()
        meta = config.meta
        lifted: Dict[str, Any] = {}
        keys: set[str] = set()
        if "hidden" in meta:
            if isinstance(meta["hidden"], bool):
                lifted["hidden"] = meta["hidden"]
                keys.add("hidden")
        group_labels, group_keys = cls._group_labels_from_meta(meta)
        if group_labels is not None:
            lifted["group_labels"] = group_labels
            keys |= set(group_keys)
        default_aggregation = cls._enum_or_none(OssieDefaultAggregation, meta.get("default_aggregation"))
        if default_aggregation is not None:
            lifted["default_aggregation"] = default_aggregation
            keys.add("default_aggregation")
        default_time_granularity = cls._enum_or_none(
            OssieTimeGranularity, meta.get("default_time_granularity")
        )
        if default_time_granularity is not None:
            lifted["default_time_granularity"] = default_time_granularity
            keys.add("default_time_granularity")
        if not lifted:
            return None, frozenset()
        return OssieFieldExtendedMetadata(**lifted), frozenset(keys)

    @classmethod
    def _metric_extended_metadata_from_meta(
        cls, config: Optional[SemanticLayerElementConfig]
    ) -> Tuple[Optional[OssieMetricExtendedMetadata], frozenset[str]]:
        """Lift portable presentation keys from metric `config.meta` into `extended_metadata`."""
        if config is None or not config.meta:
            return None, frozenset()
        meta = config.meta
        lifted: Dict[str, Any] = {}
        keys: set[str] = set()
        if "hidden" in meta:
            if isinstance(meta["hidden"], bool):
                lifted["hidden"] = meta["hidden"]
                keys.add("hidden")
        group_labels, group_keys = cls._group_labels_from_meta(meta)
        if group_labels is not None:
            lifted["group_labels"] = group_labels
            keys |= set(group_keys)
        desired_direction = cls._enum_or_none(OssieDesiredDirection, meta.get("desired_direction"))
        if desired_direction is not None:
            lifted["desired_direction"] = desired_direction
            keys.add("desired_direction")
        if not lifted:
            return None, frozenset()
        return OssieMetricExtendedMetadata(**lifted), frozenset(keys)

    @staticmethod
    def _custom_extensions_from_meta(
        config: Optional[SemanticLayerElementConfig],
        *,
        strip_keys: frozenset[str] = frozenset(),
        strip_ossie_label: bool = False,
    ) -> Optional[List[OssieNonportableExtension]]:
        """Carry a non-empty MSI `config.meta` dict across as one Ossie `nonportable_extensions` entry.

        `config.meta` is otherwise silently dropped at this boundary (#42). It goes under a
        `meta` key, mirroring dbt's own `config`, so Ossie -> dbt can tell it apart from
        `DBT` entries that hold other dbt config, such as `materialized` or `tags`.

        Keys lifted into first-class `extended_metadata` / `display_name` are omitted here so
        portable presentation is not duplicated in the DBT stash (same approach as microsoft#492).
        `config.meta.ossie.label` is stripped only when it was lifted onto a field's Ossie `label`.
        """
        if config is None or not config.meta:
            return None
        meta = {key: value for key, value in config.meta.items() if key not in strip_keys}
        if strip_ossie_label:
            ossie_meta = meta.get("ossie")
            if isinstance(ossie_meta, dict) and "label" in ossie_meta:
                ossie_meta = {key: value for key, value in ossie_meta.items() if key != "label"}
                if ossie_meta:
                    meta["ossie"] = ossie_meta
                else:
                    meta.pop("ossie", None)
        if not meta:
            return None
        # YAML-parsed meta can hold datetime.date, which extension data rejects.
        # The JSON round trip with default=str keeps those values as strings.
        return [
            OssieNonportableExtension(
                vendor_name=OssieVendor.DBT.value,
                data=json.loads(json.dumps({"meta": meta}, default=str)),
            )
        ]

    @staticmethod
    def _with_dbt_extension(
        extensions: Optional[List[OssieNonportableExtension]],
        data: Optional[Dict[str, Any]],
    ) -> Optional[List[OssieNonportableExtension]]:
        """Append one `DBT` entry holding `data`, kept apart from the entry that carries `config.meta`.

        Ossie -> dbt reads `meta` only from entries that have a `meta` key, so a separate entry
        for the time spine and aggregation time dimension cannot collide with it.
        """
        if not data:
            return extensions
        entry = OssieNonportableExtension(
            vendor_name=OssieVendor.DBT.value, data=json.loads(json.dumps(data, default=str))
        )
        return [*(extensions or []), entry]

    @staticmethod
    def _time_spine_extension(project_configuration: Any) -> Optional[Dict[str, Any]]:
        """Preserve modern and legacy time spines in the modern format (#302, #433)."""
        spines = list(getattr(project_configuration, "time_spines", None) or [])
        configured_grains = {spine.primary_column.time_granularity for spine in spines}

        # Match MetricFlow's backward compatibility behavior: modern spines
        # take precedence, and the first legacy spine wins for each remaining
        # granularity.
        legacy_spines = getattr(
            project_configuration, "time_spine_table_configurations", None
        ) or []

        for legacy in legacy_spines:
            if legacy.grain in configured_grains:
                continue

            spines.append(
                PydanticTimeSpine(
                    node_relation=PydanticNodeRelation.from_string(legacy.location),
                    primary_column=PydanticTimeSpinePrimaryColumn(
                        name=legacy.column_name,
                        time_granularity=legacy.grain,
                    ),
                )
            )
            configured_grains.add(legacy.grain)

        if not spines:
            return None
        return {"time_spines": [json.loads(spine.json(exclude_none=True)) for spine in spines]}

    @staticmethod
    def _leaf_time_bindings(
        metric: Metric,
        metric_index: Dict[str, Metric],
        model_defaults: Dict[str, Optional[str]],
        visiting: Optional[set[str]] = None,
    ) -> set[Tuple[Optional[str], Optional[str]]]:
        """For each SIMPLE leaf under `metric`: its explicit binding and its model's default.

        MetricFlow resolves a leaf without an explicit binding through `defaults.agg_time_dimension`,
        so the default is part of the binding. Collecting only the explicit ones let one leg's binding
        be written onto a leg that had a different default, and hid the conflict (#302 review).
        """
        visiting = visiting if visiting is not None else set()
        if metric.name in visiting:
            return set()
        visiting.add(metric.name)
        params = metric.type_params
        found: set[Tuple[Optional[str], Optional[str]]] = set()
        agg_params = params.metric_aggregation_params
        if agg_params is not None:
            found.add((agg_params.agg_time_dimension, model_defaults.get(agg_params.semantic_model)))
        inputs = list(params.metrics or [])
        if params.numerator is not None:
            inputs.append(params.numerator)
        if params.denominator is not None:
            inputs.append(params.denominator)
        for input_metric in inputs:
            dependency = metric_index.get(input_metric.name)
            if dependency is not None:
                found |= MSIToOssieConverter._leaf_time_bindings(
                    dependency, metric_index, model_defaults, visiting
                )
        return found

    @staticmethod
    def _extract_keys(entities: Sequence[Entity]) -> Tuple[Optional[List[str]], List[List[str]]]:
        primary_key: Optional[List[str]] = None
        unique_keys: List[List[str]] = []

        for entity in entities:
            if entity.type is EntityType.PRIMARY:
                primary_key = [entity.name]
            elif entity.type is EntityType.UNIQUE:
                unique_keys.append([entity.name])

        return primary_key, unique_keys

    @staticmethod
    def _build_metric_index(metrics: Sequence[Metric]) -> Dict[str, Metric]:
        """Map metric name to Metric for recursive resolution."""
        return {metric.name: metric for metric in metrics}

    @staticmethod
    def _lookup_metric(metric_index: Dict[str, Metric], name: str, context: str) -> Metric:
        """Look up a metric by name, raising a clear ValueError if not found."""
        try:
            return metric_index[name]
        except KeyError:
            raise ValueError(f"Unknown metric referenced: context={context!r}, metric_name={name!r}")

    def _resolve_metric_expression(
        self,
        metric: Metric,
        metric_index: Dict[str, Metric],
        cache: Dict[Tuple[str, Tuple[str, ...]], Tuple[str, bool]],
        dataset_index: Dict[str, OssieDataset],
        fields_by_dataset: Dict[str, List[OssieField]],
        semantic_model_index: Dict[str, SemanticModel],
        parent_filters: Tuple[str, ...] = (),
    ) -> Tuple[str, bool]:
        """Recursively resolve a metric to a (SQL expression, used_case_filter) tuple."""
        combined_filters = parent_filters + _collect_filter_templates(metric.filter)

        cache_key = (metric.name, combined_filters)
        if cache_key in cache:
            return cache[cache_key]

        if metric.type is MetricType.SIMPLE:
            result = self._resolve_simple(metric, dataset_index, fields_by_dataset, semantic_model_index, combined_filters)
        elif metric.type is MetricType.CUMULATIVE:
            result = self._resolve_cumulative(metric, metric_index, cache, dataset_index, fields_by_dataset, semantic_model_index, combined_filters)
        elif metric.type is MetricType.RATIO:
            result = self._resolve_ratio(metric, metric_index, cache, dataset_index, fields_by_dataset, semantic_model_index, combined_filters)
        elif metric.type is MetricType.DERIVED:
            result = self._resolve_derived(metric, metric_index, cache, dataset_index, fields_by_dataset, semantic_model_index, combined_filters)
        elif metric.type is MetricType.CONVERSION:
            # CONVERSION metrics are skipped in convert(); this branch should never be reached.
            raise RuntimeError(f"Unexpected CONVERSION metric in expression resolver: metric_name={metric.name!r}")
        else:
            assert_values_exhausted(metric.type)

        cache[cache_key] = result
        return result

    def _resolve_simple(
        self,
        metric: Metric,
        dataset_index: Dict[str, OssieDataset],
        fields_by_dataset: Dict[str, List[OssieField]],
        semantic_model_index: Dict[str, SemanticModel],
        filter_templates: Tuple[str, ...],
    ) -> Tuple[str, bool]:
        """Resolve a SIMPLE metric using metric_aggregation_params (always set after transformation).

        No special case for a row count: ``SUM`` with ``expr == '1'`` already renders as ``SUM(1)``
        through the generic path below. That matches ``COUNT(*)`` on any non-empty input (over zero
        rows ``SUM(1)`` is NULL where ``COUNT(*)`` is 0, as with MetricFlow's own COUNT → SUM rewrite)
        and is portable across engines, unlike ``COUNT(<dataset>.*)``, which several engines reject or
        interpret differently.
        """
        agg_params_obj = metric.type_params.metric_aggregation_params
        if agg_params_obj is None:
            raise ValueError(
                f"SIMPLE metric has no metric_aggregation_params after transformation: metric_name={metric.name!r}"
            )
        col = metric.type_params.expr if metric.type_params.expr is not None else metric.name
        # Resolve inherited filters where the input metric's semantic model is known. References through an
        # entity resolve to the related dataset only when the aggregated value reads the metric's own dataset:
        # in SUM(CASE WHEN customers.region = 'EMEA' THEN 1 END) the related dataset is the only one named, so
        # the expression would count its rows instead.
        filter_sql = _render_metric_filter(
            filter_templates,
            semantic_model_index.get(agg_params_obj.semantic_model),
            None if _is_constant_expr(col) else semantic_model_index,
            agg_params_obj.agg_time_dimension,
        )
        dataset = dataset_index[agg_params_obj.semantic_model]
        measure = metric.type_params.measure
        fields = fields_by_dataset[dataset.name]
        qualified = self._qualify_col(col, dataset, fields, measure.name if measure else None)
        if qualified == col:
            qualified = self._qualify_compound_input(col, dataset, fields)
        return self._build_agg_expression(agg_params_obj.agg, qualified, agg_params_obj.agg_params, filter_sql), bool(filter_sql)

    @staticmethod
    def _aggregates_a_constant(metric: Metric) -> bool:
        """Return True for a SIMPLE SUM over a constant expr, e.g. a row count rewritten to SUM(1).

        Only SUM: it is the one aggregation the Ossie → MSI side resolves as a constant (and refuses on
        ambiguous datasets). MAX(1), AVG(1) and the like go through the ordinary column lookup there.
        """
        params = metric.type_params.metric_aggregation_params
        expr = metric.type_params.expr
        if metric.type is not MetricType.SIMPLE or params is None or expr is None:
            return False
        return params.agg is AggregationType.SUM and _is_constant_expr(expr)

    @staticmethod
    def _matching_field(dataset: OssieDataset, source_sql: str, preferred_name: Optional[str]) -> Optional[str]:
        matches: List[str] = []
        for field in dataset.fields or []:
            expression = field.expression
            field_sql = expression.sql if expression.sql is not None else expression.nonportable_dialects[0].expression
            # A dimension expr written as a YAML block scalar ends in a newline.
            if field_sql.strip() == source_sql:
                matches.append(field.name)
        if preferred_name in matches:
            return preferred_name
        if source_sql in matches:
            return source_sql
        return matches[0] if matches else None

    def _field_for_source(
        self, dataset: OssieDataset, fields: List[OssieField], source_column: str, preferred_name: Optional[str]
    ) -> str:
        existing = self._matching_field(dataset, source_column, preferred_name)
        if existing is not None:
            return existing
        for field in fields[len(dataset.fields or []):]:
            expression = field.expression
            field_sql = expression.sql if expression.sql is not None else expression.nonportable_dialects[0].expression
            if field_sql == source_column:
                return field.name

        names = {field.name.casefold() for field in fields}
        name = source_column
        if name.casefold() in names:
            name = f"{source_column}_input"
            suffix = 2
            while name.casefold() in names:
                name = f"{source_column}_input_{suffix}"
                suffix += 1
        fields.append(OssieField(name=name, expression=self._make_expression(source_column)))
        return name

    def _qualify_col(
        self, col: str, dataset: OssieDataset, fields: List[OssieField], preferred_name: Optional[str]
    ) -> str:
        """Qualify col with semantic_model if it is an unqualified identifier or a COUNT-converted expr."""
        # Quoted identifiers (e.g. "my col", `my col`) are not handled — qualifying
        # them correctly requires dialect-aware parsing and is deferred as a follow-up.
        if _PLAIN_IDENTIFIER_RE.match(col):
            field = self._field_for_source(dataset, fields, col, preferred_name)
            return f"{dataset.name}.{field}"
        m = ConvertCountMetricToSumRule.COUNT_CONVERSION_RE.match(col)
        if m:
            source_col = m.group(1)
            field = self._field_for_source(dataset, fields, source_col, None)
            return f"CASE WHEN {dataset.name}.{field} IS NOT NULL THEN 1 ELSE 0 END"
        return col

    def _sql_reader(self) -> str:
        # SQLGlot's Snowflake reader handles Ossie's unit-first DATEADD and DATEDIFF.
        if self._dialect in (None, OssieDialect.ANSI_SQL, "OSSIE_SQL_2026"):
            return "snowflake"
        reader = self._dialect.lower()
        try:
            sqlglot.Dialect.get_or_raise(reader)
        except ValueError:
            return "snowflake"
        return reader

    def _qualify_compound_input(self, sql: str, dataset: OssieDataset, fields: List[OssieField]) -> str:
        """Qualify each column of a compound input with the field that reads it.

        A column resolves as a bare input does in ``_qualify_col``: to a field whose expression is
        that column, or to a field added for it. A field is added only for a plain identifier, and
        only when the input is portable Ossie SQL or the converter was given a dialect: without
        one, a vendor function can parse with its arguments in other places, so the unit in
        BigQuery's ``DATE_TRUNC(ts, MONTH)`` would read as a column. The input stays as written
        when it is not one expression, holds a query, alias, aggregate, window or star, names a
        column of another relation, or has a column that no field reads and none can be added for.
        """
        dialect_reader = self._sql_reader()
        portable = is_portable_sql(sql)
        # Portable Ossie SQL is read as is_portable_sql read it: a dialect's own reader can take the
        # unit of DATEDIFF(DAY, a, b) for a column.
        reader = PORTABLE_SQL_READER if portable else dialect_reader
        try:
            statements = sqlglot.parse(sql, read=reader)
        except SqlglotError:
            return sql
        if len(statements) != 1 or statements[0] is None:
            return sql
        tree = statements[0]
        if isinstance(tree, exp.Column) or tree.find(exp.Query, exp.Alias, exp.AggFunc, exp.Window, exp.Star):
            return sql

        dataset_sql = exp.to_identifier(dataset.name).sql(dialect=reader)
        may_add_fields = portable or (
            self._dialect not in (None, OssieDialect.ANSI_SQL, "OSSIE_SQL_2026")
            and dialect_reader == self._dialect.lower()
        )
        # Resolve against a copy, so that an input left as written adds no field.
        resolved = list(fields)
        replacements: dict[tuple[int, int], str] = {}
        columns: list[tuple[tuple[int, int], exp.Column]] = []
        for column in tree.find_all(exp.Column):
            if column.db or column.catalog or (column.table and column.table != dataset.name):
                return sql
            span = column_span(column)
            if span is None:
                return sql
            columns.append((span, column))
        # In the order they are written, so that added fields follow the input: the tree puts the
        # end of DATEDIFF(day, started_at, ended_at) before its start.
        for span, column in sorted(columns, key=lambda item: item[0]):
            source_sql = column.this.sql(dialect=reader)
            count = len(resolved)
            name = self._field_for_source(dataset, resolved, source_sql, column.name)
            if len(resolved) > count and not (may_add_fields and _PLAIN_IDENTIFIER_RE.match(source_sql)):
                return sql
            if name != column.name:
                replacements[span] = f"{dataset_sql}.{exp.to_identifier(name).sql(dialect=reader)}"
            elif not column.table:
                start, end = span
                replacements[span] = f"{dataset_sql}.{sql[start:end]}"
        try:
            qualified = replace_columns_in_sql(sql, replacements)
        except ValueError:
            return sql
        fields.extend(resolved[len(fields):])
        return qualified

    def _resolve_cumulative(
        self,
        metric: Metric,
        metric_index: Dict[str, Metric],
        cache: Dict[Tuple[str, Tuple[str, ...]], Tuple[str, bool]],
        dataset_index: Dict[str, OssieDataset],
        fields_by_dataset: Dict[str, List[OssieField]],
        semantic_model_index: Dict[str, SemanticModel],
        filter_templates: Tuple[str, ...],
    ) -> Tuple[str, bool]:
        """Resolve a CUMULATIVE metric to its base aggregation expression.

        Window/grain semantics are not representable in an Ossie expression string.
        """
        cumulative_params = metric.type_params.cumulative_type_params
        if cumulative_params is None or cumulative_params.metric is None:
            raise ValueError(
                f"CUMULATIVE metric has no sub-metric after transformation: metric_name={metric.name!r}"
            )
        sub_input = cumulative_params.metric
        sub_filter = filter_templates + _collect_filter_templates(sub_input.filter)
        return self._resolve_metric_expression(
            self._lookup_metric(metric_index, sub_input.name, f"CUMULATIVE metric '{metric.name}'"),
            metric_index,
            cache,
            dataset_index,
            fields_by_dataset,
            semantic_model_index,
            sub_filter,
        )

    def _resolve_ratio(
        self,
        metric: Metric,
        metric_index: Dict[str, Metric],
        cache: Dict[Tuple[str, Tuple[str, ...]], Tuple[str, bool]],
        dataset_index: Dict[str, OssieDataset],
        fields_by_dataset: Dict[str, List[OssieField]],
        semantic_model_index: Dict[str, SemanticModel],
        filter_templates: Tuple[str, ...],
    ) -> Tuple[str, bool]:
        """Resolve a RATIO metric as (numerator) / NULLIF(denominator, 0), both fully inlined.

        MetricFlow divides by NULLIF(denominator, 0), so a group whose denominator is 0 gets NULL;
        a plain division would make the whole query fail on engines that raise on division by zero.
        """
        if metric.type_params.numerator is None or metric.type_params.denominator is None:
            raise ValueError(
                f"RATIO metric is missing numerator or denominator: metric_name={metric.name!r}"
            )
        num_input = metric.type_params.numerator
        den_input = metric.type_params.denominator
        num_filter = filter_templates + _collect_filter_templates(num_input.filter)
        den_filter = filter_templates + _collect_filter_templates(den_input.filter)
        num_expr, num_used = self._resolve_metric_expression(
            self._lookup_metric(metric_index, num_input.name, f"RATIO metric '{metric.name}' numerator"),
            metric_index,
            cache,
            dataset_index,
            fields_by_dataset,
            semantic_model_index,
            num_filter,
        )
        den_expr, den_used = self._resolve_metric_expression(
            self._lookup_metric(metric_index, den_input.name, f"RATIO metric '{metric.name}' denominator"),
            metric_index,
            cache,
            dataset_index,
            fields_by_dataset,
            semantic_model_index,
            den_filter,
        )
        return f"({num_expr}) / NULLIF({den_expr}, 0)", num_used or den_used

    def _resolve_derived(
        self,
        metric: Metric,
        metric_index: Dict[str, Metric],
        cache: Dict[Tuple[str, Tuple[str, ...]], Tuple[str, bool]],
        dataset_index: Dict[str, OssieDataset],
        fields_by_dataset: Dict[str, List[OssieField]],
        semantic_model_index: Dict[str, SemanticModel],
        filter_templates: Tuple[str, ...],
    ) -> Tuple[str, bool]:
        """Resolve a DERIVED metric by substituting each input metric's expression into the expr string.

        Compound sub-expressions (DERIVED/RATIO) are wrapped in parentheses to preserve operator precedence.

        All references are substituted in a single pass. Substituting them one at a
        time would re-scan text inserted by an earlier reference, so a metric named
        after a column appearing in an already-inlined expression would be expanded
        twice. The replacement is a callback rather than a string so that backslashes
        in the resolved SQL (e.g. from a `LIKE 'a\\b'` filter) are inserted verbatim
        instead of being interpreted as `re.sub` template escapes.

        Listing the same input metric twice under one reference raises
        :class:`AmbiguousDerivedReferenceError` when the expression uses that reference
        and the two occurrences resolve differently (e.g. distinct per-input filters and
        no aliases): the expression has a single token for them, so either resolution
        would be an arbitrary choice. MetricFlow does not reject this shape upstream —
        `DerivedMetricRule._validate_alias_collision` only compares entries that set an
        alias. Occurrences that resolve identically are redundant rather than ambiguous,
        and a duplicated reference the expression never substitutes cannot affect the
        result; both are accepted.
        """
        expr = metric.type_params.expr or ""
        resolutions: Dict[str, List[str]] = {}
        used_by_ref: Dict[str, bool] = {}
        for input_metric in metric.type_params.metrics or []:
            ref = input_metric.alias if input_metric.alias else input_metric.name
            dep_metric = self._lookup_metric(metric_index, input_metric.name, f"DERIVED metric '{metric.name}'")
            input_filter = filter_templates + _collect_filter_templates(input_metric.filter)
            resolved, dep_used = self._resolve_metric_expression(
                dep_metric, metric_index, cache, dataset_index, fields_by_dataset, semantic_model_index, input_filter
            )
            if dep_metric.type in (MetricType.DERIVED, MetricType.RATIO):
                resolved = f"({resolved})"
            distinct = resolutions.setdefault(ref, [])
            if resolved not in distinct:
                distinct.append(resolved)
            used_by_ref[ref] = used_by_ref.get(ref, False) or dep_used

        if not resolutions:
            return expr, False

        # The `\b` anchors already stop a short reference from matching inside a
        # longer identifier; sorting by length (then name) keeps the alternation order stable
        # and independent of the order metrics happen to be declared in.
        pattern = re.compile(
            r"\b(" + "|".join(re.escape(ref) for ref in sorted(resolutions, key=lambda ref: (-len(ref), ref))) + r")\b"
        )

        # Only a reference the expression actually uses can be ambiguous; one that is
        # listed but never substituted has no bearing on the result.
        substituted_refs = set(pattern.findall(expr))
        for ref in sorted(substituted_refs):
            if len(resolutions[ref]) > 1:
                raise AmbiguousDerivedReferenceError(
                    "DERIVED metric references an input metric that is listed more than once with "
                    "differing resolutions, making the reference ambiguous; give each occurrence a "
                    f"distinct alias: metric_name={metric.name!r}, reference={ref!r}"
                )

        return (
            pattern.sub(lambda match: resolutions[match.group(0)][0], expr),
            any(used_by_ref.get(ref, False) for ref in substituted_refs),
        )

    @staticmethod
    def _build_entity_index(
        semantic_models: Sequence[SemanticModel],
    ) -> Tuple[Dict[str, List[_EntityEntry]], List[ConverterIssue]]:
        """Map each entity name to the _EntityEntry objects that declare it."""
        index: Dict[str, List[_EntityEntry]] = defaultdict(list)
        issues: List[ConverterIssue] = []
        for sm in semantic_models:
            for entity in sm.entities:
                if entity.type is EntityType.NATURAL:
                    issues.append(
                        ConverterIssue(issue_type=ConverterIssueType.NATURAL_ENTITY_DROPPED, element_name=entity.name)
                    )
                    continue
                index[entity.name].append(_EntityEntry(dataset=sm.name, entity_type=entity.type))
        return dict(index), issues

    _ONE_SIDE_ENTITY_TYPES = {EntityType.PRIMARY, EntityType.UNIQUE}

    @classmethod
    def _relationship_direction(cls, a: _EntityEntry, b: _EntityEntry) -> Tuple[str, str]:
        """Put the many-side dataset first, breaking ties by dataset name."""
        from_entry, to_entry = sorted(
            (a, b), key=lambda entry: (entry.entity_type in cls._ONE_SIDE_ENTITY_TYPES, entry.dataset)
        )
        return from_entry.dataset, to_entry.dataset

    @staticmethod
    def _build_relationships(
        entity_index: Dict[str, List[_EntityEntry]],
    ) -> List[OssieRelationship]:
        """Resolve implicit MSI entity links into explicit Ossie relationships.

        Every pair of datasets sharing an entity name is a candidate join path, except when
        both sides declare that entity as FOREIGN. A pair of PRIMARY or UNIQUE entities
        yields OneToOne; a FOREIGN entity points to the other side with the default ManyToOne.
        """
        relationships: List[OssieRelationship] = []
        for entity_name, entries in entity_index.items():
            for entry_a, entry_b in combinations(entries, 2):
                if entry_a.dataset == entry_b.dataset:
                    continue
                if (
                    entry_a.entity_type not in MSIToOssieConverter._ONE_SIDE_ENTITY_TYPES
                    and entry_b.entity_type not in MSIToOssieConverter._ONE_SIDE_ENTITY_TYPES
                ):
                    continue
                from_dataset, to_dataset = MSIToOssieConverter._relationship_direction(entry_a, entry_b)
                relationships.append(
                    OssieRelationship(
                        name=f"{from_dataset}__{to_dataset}__{entity_name}",
                        from_dataset=from_dataset,
                        to=to_dataset,
                        from_columns=[entity_name],
                        to_columns=[entity_name],
                        cardinality=(
                            OssieCardinality.ONE_TO_ONE
                            if entry_a.entity_type in MSIToOssieConverter._ONE_SIDE_ENTITY_TYPES
                            and entry_b.entity_type in MSIToOssieConverter._ONE_SIDE_ENTITY_TYPES
                            else None
                        ),
                    )
                )
        return relationships

    @staticmethod
    def _build_agg_expression(
        agg: AggregationType,
        col: str,
        agg_params: Optional[MeasureAggregationParameters],
        filter_sql: Optional[str] = None,
    ) -> str:
        # Inject the filter as CASE WHEN inside the aggregation.  NULL values
        # produced by CASE WHEN are ignored by all standard SQL aggregate
        # functions, preserving correct filtering semantics.
        fc = f"CASE WHEN {filter_sql} THEN {col} END" if filter_sql else col

        if agg is AggregationType.SUM:
            return f"SUM({fc})"
        elif agg is AggregationType.MIN:
            return f"MIN({fc})"
        elif agg is AggregationType.MAX:
            return f"MAX({fc})"
        elif agg is AggregationType.COUNT:
            return f"COUNT({fc})"
        elif agg is AggregationType.COUNT_DISTINCT:
            return f"COUNT(DISTINCT {fc})"
        elif agg is AggregationType.AVERAGE:
            return f"AVG({fc})"
        elif agg is AggregationType.SUM_BOOLEAN:
            # col is already a boolean condition; the filter becomes an extra AND term.
            if filter_sql:
                return f"SUM(CASE WHEN ({filter_sql}) AND ({col}) THEN 1 ELSE 0 END)"
            return f"SUM(CASE WHEN {col} THEN 1 ELSE 0 END)"
        elif agg is AggregationType.MEDIAN:
            return f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {fc})"
        elif agg is AggregationType.PERCENTILE:
            percentile = agg_params.percentile if agg_params and agg_params.percentile is not None else 0.5
            use_discrete = agg_params.use_discrete_percentile if agg_params else False
            func = "PERCENTILE_DISC" if use_discrete else "PERCENTILE_CONT"
            return f"{func}({percentile}) WITHIN GROUP (ORDER BY {fc})"
        else:
            assert_values_exhausted(agg)

    def _make_expression(self, expr: str, *, generated_ratio: bool = False) -> OssieExpression:
        if self._dialect is None and is_portable_sql(expr, generated_ratio=generated_ratio):
            return OssieExpression(sql=expr)
        dialect = self._dialect if self._dialect is not None else OssieDialect.ANSI_SQL
        return OssieExpression(nonportable_dialects=[OssieDialectExpression(dialect=dialect, expression=expr)])
