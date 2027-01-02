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
"""Converts an Ossie document into Lightdash semantic definitions.

``convert`` produces a dictionary in the shape of a dbt ``schema.yml``, whose
``meta`` blocks hold Lightdash dimensions, metrics, and joins, for merging
into a dbt project that Lightdash reads. ``convert_models`` produces native
Lightdash model files (``type: model``, ``sql_from``, typed dimensions),
which ``lightdash deploy`` reads directly. Lightdash presentation attributes
that have no Ossie vocabulary round-trip through ``nonportable_extensions``
entries with ``vendor_name: LIGHTDASH``. Their keys are merged into the
generated definitions and win for presentation attributes. Structural keys
(``sql`` on dimensions, ``sql`` and ``description`` on metrics,
``join`` and ``sql_on`` on joins) are protected, so they can't override the
definition derived from Ossie.
"""

import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from sqlglot import exp
from sqlglot.errors import SqlglotError

from ossie import (
    OssieDataset,
    OssieDialect,
    OssieExpression,
    OssieMetric,
    OssieSemanticModel,
)

from ossie_lightdash.converter_issues import (
    ConverterIssue,
    ConverterIssueType,
    ConverterResult,
)
from ossie_lightdash.datatype_utils import datatype_to_lightdash_type, is_temporal
from ossie_lightdash.expression_utils import (
    has_source_column,
    is_bigquery_column_name,
    is_column_reference,
    ossie_sql_to_lightdash,
    parse_aggregation,
    postgres_date_part_sql,
    qualifier_of,
    qualify_bare_columns,
    postgres_division_sql,
    referenced_datasets,
    postgres_comparison_sql,
    postgres_round_sql,
    references_omitted_field,
    strip_qualifier,
)

LIGHTDASH_VENDOR_NAME = "LIGHTDASH"

# Ossie vocabulary owns the structural keys, and the import never writes them
# to the extension. Dropping them here keeps a hand-written extension from
# overriding the definition derived from Ossie. ``type`` stays overridable on
# a metric whose expression is not a recognized aggregation, because that is
# how a type an expression can't express (``boolean``, ``string``, and so on)
# reaches Lightdash.
_PROTECTED_DIMENSION_KEYS = {"sql", "label", "ai_hint", "hidden", "column_meta"}
_PROTECTED_METRIC_KEYS = {"sql", "description", "ai_hint", "name", "model"}
_PROTECTED_AGGREGATION_KEYS = _PROTECTED_METRIC_KEYS | {"type", "percentile"}
_PROTECTED_JOIN_KEYS = {"join", "sql_on", "alias"}
# Dataset extension keys that map to Ossie vocabulary or are handled separately.
_PROTECTED_MODEL_KEYS = {"joins", "metrics", "primary_key", "ai_hint", "name", "type", "sql_from"}
# Order of the top-level keys in a Lightdash model file. Any other key (model
# meta from the extension) follows in source order.
_MODEL_KEY_ORDER = ("type", "name", "label", "description", "sql_from", "primary_key", "ai_hint")
_DIMENSION_KEY_ORDER = ("name", "type", "label", "description", "sql", "hidden")

# The joins a dataset declares, keyed by the joined dataset. The value is the
# name Lightdash SQL uses to reference it: the joined model, or its alias. When
# a dataset is joined more than once, the first join wins.
JoinReferences = Dict[str, str]


def _lightdash_extension_data(element: Any, issues: List[ConverterIssue]) -> Dict[str, Any]:
    """Gets the ``LIGHTDASH`` extension data of an Ossie element, or an empty mapping."""
    data: Dict[str, Any] = {}
    for extension in element.nonportable_extensions or []:
        # The vendor name is LIGHTDASH. Documents written before it was
        # registered used the lowercase name.
        if extension.vendor_name.upper() == LIGHTDASH_VENDOR_NAME:
            data.update(extension.data)
        else:
            issues.append(
                ConverterIssue(
                    issue_type=ConverterIssueType.FOREIGN_EXTENSION_IGNORED,
                    element_name=getattr(element, "name", "<unnamed>"),
                )
            )
    return data


def _ai_hint(ai_context: Any) -> Any:
    """Converts an Ossie `ai_context` to a Lightdash `ai_hint`. One line stays
    a string, a multi-line instruction becomes a list, and the synonyms and
    examples of the structured form become extra hints."""
    if ai_context is None:
        return None
    if isinstance(ai_context, str):
        hints = ai_context.split("\n")
    else:
        hints = (ai_context.instructions or "").split("\n")
        if ai_context.synonyms:
            hints.append("Also known as: " + ", ".join(ai_context.synonyms))
        if ai_context.examples:
            hints.append("Example questions: " + "; ".join(ai_context.examples))
    hints = [hint for hint in hints if hint]
    if not hints:
        return None
    return hints[0] if len(hints) == 1 else hints


def _ordered(entries: Dict[str, Any], order: Tuple[str, ...]) -> Dict[str, Any]:
    """Reorders ``entries`` so the keys in ``order`` come first. The rest keep their order."""
    return {
        **{key: entries[key] for key in order if key in entries},
        **{key: value for key, value in entries.items() if key not in order},
    }


def _to_lightdash_model(
    dataset: OssieDataset, model: Dict[str, Any], issues: List[ConverterIssue]
) -> Dict[str, Any]:
    """Reshapes a dbt model with Lightdash meta into a Lightdash model file."""
    meta = dict(model.get("meta") or {})
    out: Dict[str, Any] = {"type": "model", "name": model["name"]}
    if model.get("description"):
        out["description"] = model["description"]
    out["sql_from"] = dataset.source
    joins = meta.pop("joins", None)
    model_metrics = meta.pop("metrics", None)
    out.update(meta)
    if joins:
        out["joins"] = joins
    if model_metrics:
        out["metrics"] = model_metrics

    dimensions: List[Dict[str, Any]] = []
    for column in model.get("columns") or []:
        column_meta = column.get("meta") or {}
        dimension = dict(column_meta.get("dimension") or {})
        dimension["name"] = column["name"]
        if column.get("description") and "description" not in dimension:
            dimension["description"] = column["description"]
        if not dimension.get("type"):
            issues.append(
                ConverterIssue(
                    issue_type=ConverterIssueType.DIMENSION_TYPE_DEFAULTED,
                    element_name=f"{model['name']}.{column['name']}",
                )
            )
            dimension["type"] = "string"
        if not dimension.get("sql"):
            dimension["sql"] = f"${{TABLE}}.{column['name']}"
        if column_meta.get("metrics"):
            dimension["metrics"] = column_meta["metrics"]
        if column_meta.get("additional_dimensions"):
            dimension["additional_dimensions"] = column_meta["additional_dimensions"]
        if any(key not in ("dimension", "metrics", "additional_dimensions") for key in column_meta):
            issues.append(
                ConverterIssue(
                    issue_type=ConverterIssueType.COLUMN_META_NOT_REPRESENTABLE,
                    element_name=f"{model['name']}.{column['name']}",
                )
            )
        dimensions.append(_ordered(dimension, _DIMENSION_KEY_ORDER))
    out["dimensions"] = dimensions
    return _ordered(out, _MODEL_KEY_ORDER)


def _nest_meta_under_config(node: Dict[str, Any]) -> None:
    """Moves a node's ``meta`` under ``config``, the placement dbt 1.10 and later use."""
    meta = node.pop("meta", None)
    if meta:
        node["config"] = {"meta": meta}


_MODEL_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SOURCE_IDENTIFIER = r'(?:[A-Za-z_][A-Za-z0-9_$]*|"(?:""|[^"])+"|`(?:``|[^`])+`|\[(?:\]\]|[^\]])+\])'
_SOURCE_PATH_RE = re.compile(rf"{_SOURCE_IDENTIFIER}(?:\s*\.\s*{_SOURCE_IDENTIFIER})*")


def _metric_names(model: Dict[str, Any], columns: Dict[str, Dict[str, Any]]) -> Set[str]:
    """Gets the Lightdash metric names already defined on a model: its own
    metrics and the metrics of its columns, which share one namespace."""
    names = set((model.get("meta") or {}).get("metrics") or {})
    for column in columns.values():
        names.update((column.get("meta") or {}).get("metrics") or {})
    return names


def _model_name_for(dataset: OssieDataset) -> str:
    """Derives the model name: a simple source's table name, otherwise the dataset name.

    Raises:
        ValueError: If neither forms a valid model name.
    """
    if not isinstance(dataset.source, str):
        raise ValueError(f"Dataset {dataset.name!r} requires a source string for Lightdash export")
    source = dataset.source.strip()
    # BigQuery can quote the whole project.dataset.table path with backticks.
    if re.fullmatch(r"`[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+`", source):
        source = source[1:-1]
        candidate = source.rsplit(".", 1)[-1]
    elif _SOURCE_PATH_RE.fullmatch(source):
        candidate = re.findall(_SOURCE_IDENTIFIER, source)[-1]
        if candidate[0] in ('"', '`', '['):
            candidate = candidate[1:-1]
    else:
        candidate = dataset.name
    if not _MODEL_NAME_RE.fullmatch(candidate):
        candidate = dataset.name
    if not _MODEL_NAME_RE.fullmatch(candidate):
        raise ValueError(
            f"Dataset {dataset.name!r} has no safe Lightdash model name; use a dataset "
            "name starting with a letter or underscore, followed by letters, digits or underscores."
        )
    return candidate


def _bigquery_field_sql(sql: str, field_name: str, issues: List[ConverterIssue]) -> str | None:
    # Only a single quoted identifier is a direct source column. Double
    # quotes would make it a string literal in GoogleSQL.
    match = re.fullmatch(r'"((?:[^"]|"")+)"', sql.strip())
    if not match:
        return sql
    column = match.group(1).replace('""', '"')
    if not is_bigquery_column_name(column):
        issues.append(ConverterIssue(ConverterIssueType.UNSUPPORTED_BIGQUERY_COLUMN, field_name))
        return None
    issues.append(ConverterIssue(ConverterIssueType.BIGQUERY_COLUMN_REWRITTEN, field_name))
    return "${TABLE}." + exp.to_identifier(column, quoted=True).sql(dialect="bigquery")


class OssieToLightdashConverter:
    """Converts an ``OssieSemanticModel`` into Lightdash definitions.

    ``dialect`` is the expression dialect to prefer, the project's warehouse.
    Prefer top-level ``sql`` over the legacy portable fallback. Only SDKs
    that still declare ``OSSIE_SQL_2026`` can read that entry as SQL.
    """

    def __init__(
        self,
        dialect: OssieDialect = OssieDialect.ANSI_SQL,
        *,
        meta_under_config: bool = False,
    ) -> None:
        self._dialect = dialect
        self._meta_under_config = meta_under_config

    def convert(self, document: OssieSemanticModel) -> ConverterResult[Dict[str, Any]]:
        """Converts the document into a dbt ``schema.yml`` dictionary with Lightdash ``meta``."""
        issues: List[ConverterIssue] = []
        models = [model for _, model in self._convert_semantic_model(document, issues)]
        if self._meta_under_config:
            for model in models:
                _nest_meta_under_config(model)
                for column in model.get("columns") or []:
                    _nest_meta_under_config(column)
        return ConverterResult(output={"version": 2, "models": models}, issues=issues)

    def convert_models(self, document: OssieSemanticModel) -> ConverterResult[List[Dict[str, Any]]]:
        """Converts the document into Lightdash model files, one dictionary per dataset.

        The model-file format has a place for everything the dbt format keeps
        in the extension: ``sql_from`` is the dataset's ``source`` verbatim,
        model meta becomes top-level keys, and every dimension has its own
        ``type`` and ``sql``.
        """
        issues: List[ConverterIssue] = []
        models: List[Dict[str, Any]] = []
        for dataset, model in self._convert_semantic_model(document, issues):
            models.append(_to_lightdash_model(dataset, model, issues))
        return ConverterResult(output=models, issues=issues)

    def _pick_expression(
        self, expression: OssieExpression, element_name: str, issues: List[ConverterIssue]
    ) -> str | None:
        # SDKs before apache/ossie#868 still define this entry as portable.
        legacy = getattr(OssieDialect, "OSSIE_SQL_2026", None)
        alternatives = [
            entry for entry in expression.nonportable_dialects or []
            if entry.dialect == legacy or entry.dialect.upper() != "OSSIE_SQL_2026"
        ]
        by_dialect = {entry.dialect: entry.expression for entry in alternatives}
        if self._dialect in by_dialect:
            return by_dialect[self._dialect]
        if self._dialect == OssieDialect.POSTGRES and expression.sql is not None:
            sql = postgres_comparison_sql(expression.sql)
            if sql != expression.sql:
                # Keep the guarded call in the portable path for other PostgreSQL rewrites.
                expression = expression.model_copy(update={"sql": sql})

        if expression.sql is not None:
            if self._dialect == OssieDialect.POSTGRES and "/" in expression.sql:
                expression = expression.model_copy(update={"sql": postgres_division_sql(expression.sql)})
            if self._dialect == OssieDialect.POSTGRES:
                return postgres_round_sql(postgres_date_part_sql(expression.sql))
            return expression.sql
        if legacy is not None and legacy in by_dialect:
            return by_dialect[legacy]
        if OssieDialect.ANSI_SQL in by_dialect:
            return by_dialect[OssieDialect.ANSI_SQL]
        if not alternatives:
            issues.append(ConverterIssue(ConverterIssueType.NO_USABLE_DIALECT, element_name))
            return None
        issues.append(ConverterIssue(ConverterIssueType.DIALECT_UNAVAILABLE, element_name))
        return alternatives[0].expression

    def _convert_semantic_model(
        self, semantic_model: OssieSemanticModel, issues: List[ConverterIssue]
    ) -> List[Tuple[OssieDataset, Dict[str, Any]]]:
        datasets = semantic_model.datasets or []
        dataset_names = {dataset.name for dataset in datasets}
        model_name_by_dataset: Dict[str, str] = {}
        dataset_by_model_name: Dict[str, str] = {}
        for dataset in datasets:
            name = _model_name_for(dataset)
            # Also reject names that differ only in case, for case-insensitive
            # file systems.
            previous = dataset_by_model_name.get(name.casefold())
            if previous is not None:
                raise ValueError(
                    f"Datasets {previous!r} and {dataset.name!r} both export to "
                    f"Lightdash model {name!r}; model names must be unique (ignoring case)."
                )
            if dataset.name in model_name_by_dataset:
                raise ValueError(f"Duplicate dataset name: {dataset.name!r}")
            dataset_by_model_name[name.casefold()] = dataset.name
            model_name_by_dataset[dataset.name] = name

        # An omitted dimension cannot be referenced by a generated join or key.
        field_sql = {
            dataset.name: {
                field.name: self._pick_expression(field.expression, field.name, issues)
                for field in dataset.fields or []
            }
            for dataset in datasets
        }
        if self._dialect == OssieDialect.BIGQUERY:
            # Translate only portable or ANSI field references. A quoted string
            # in an explicit BigQuery override must remain a string.
            legacy = getattr(OssieDialect, "OSSIE_SQL_2026", None)
            for dataset in datasets:
                fields = field_sql[dataset.name]
                for field in dataset.fields or []:
                    sql = fields[field.name]
                    dialects = {entry.dialect for entry in field.expression.nonportable_dialects or []}
                    if sql is None or self._dialect in dialects:
                        continue
                    if field.expression.sql is not None or OssieDialect.ANSI_SQL in dialects or legacy in dialects:
                        fields[field.name] = _bigquery_field_sql(sql, field.name, issues)
        # Bind before pruning. A later spelling must not replace a missing
        # first field, even if the reference matches the later one exactly.
        field_names: dict[str, dict[str, str]] = {}
        for dataset, fields in field_sql.items():
            names = field_names[dataset] = {}
            for name in fields:
                first = names.setdefault(name.casefold(), name)
                if first != name:
                    issues.append(ConverterIssue(
                        ConverterIssueType.FIELD_NAME_CASE_COLLISION, f"{dataset}.{name}"
                    ))

        def resolve(dataset: str, column: str) -> str:
            return field_names.get(dataset, {}).get(column.casefold(), column)

        def is_omitted(dataset: str, name: str) -> bool:
            fields = field_sql.get(dataset, {})
            column = resolve(dataset, name)
            return column in fields and fields[column] is None

        check_metric = is_omitted if any(None in fields.values() for fields in field_sql.values()) else None

        # Plan joins before rendering expressions, because fields and metrics can
        # reference other datasets only through the joins their own dataset
        # declares.
        joins_by_dataset, references_by_dataset, explicit_cardinalities = self._plan_joins(
            semantic_model, model_name_by_dataset, is_omitted, resolve, issues
        )

        models_by_dataset: Dict[str, Dict[str, Any]] = {}
        columns_by_dataset: Dict[str, Dict[str, Dict[str, Any]]] = {}
        stash_by_dataset: Dict[str, Dict[str, Any]] = {}
        for dataset in datasets:
            stash = _lightdash_extension_data(dataset, issues)
            stash_by_dataset[dataset.name] = stash
            # A join kept in the extension (chained, expression, extra
            # conditions) is restored verbatim. It replaces the generated join
            # to the same target and alias, and its target becomes
            # referenceable.
            joins = joins_by_dataset.setdefault(dataset.name, [])
            references = references_by_dataset.setdefault(dataset.name, {})
            for stashed_join in stash.get("joins") or []:
                if not isinstance(stashed_join, dict) or not isinstance(stashed_join.get("join"), str):
                    continue
                key = (stashed_join.get("join"), stashed_join.get("alias"))
                cardinality = explicit_cardinalities.get((dataset.name, *key))
                if cardinality is not None:
                    # Preserve residual SQL and presentation, while honoring
                    # the portable constraint edited since the native import.
                    stashed_join = {**stashed_join, "relationship": cardinality}
                for index, join in enumerate(joins):
                    if (join.get("join"), join.get("alias")) == key:
                        joins[index] = stashed_join
                        break
                else:
                    joins.append(stashed_join)
                # `references` is keyed by Ossie dataset name, the way field
                # and metric expressions name a dataset. The join names the
                # Lightdash model, which can differ: dataset `customer_ds`
                # over source `public.customer` is model `customer`. A join
                # to a model outside the document is keyed by the model name,
                # so an expression that names it still resolves.
                joined_model = stashed_join["join"]
                joined_dataset = dataset_by_model_name.get(joined_model.casefold(), joined_model)
                references.setdefault(
                    joined_dataset, stashed_join.get("alias") or joined_model
                )
            if not joins:
                del joins_by_dataset[dataset.name]

        for dataset in datasets:
            model, columns = self._convert_dataset(
                dataset,
                model_name_by_dataset[dataset.name],
                field_sql[dataset.name],
                is_omitted,
                resolve,
                dataset_names,
                references_by_dataset.get(dataset.name, {}),
                issues,
            )
            meta = model.setdefault("meta", {})
            meta.update(
                {
                    key: value
                    for key, value in stash_by_dataset[dataset.name].items()
                    if key not in _PROTECTED_MODEL_KEYS
                }
            )
            if not meta:
                del model["meta"]
            models_by_dataset[dataset.name] = model
            columns_by_dataset[dataset.name] = columns

        for metric in semantic_model.metrics or []:
            self._convert_metric(
                metric,
                [dataset.name for dataset in datasets],
                models_by_dataset,
                columns_by_dataset,
                references_by_dataset,
                check_metric,
                resolve,
                issues,
            )
        # A dataset-scoped metric (`datasets[].metrics`) belongs to its
        # dataset and names that dataset's fields unqualified.
        for dataset in datasets:
            for metric in dataset.metrics or []:
                self._convert_metric(
                    metric,
                    [dataset.name for dataset in datasets],
                    models_by_dataset,
                    columns_by_dataset,
                    references_by_dataset,
                    check_metric,
                    resolve,
                    issues,
                    scope_dataset=dataset.name,
                )

        for dataset_name, joins in joins_by_dataset.items():
            models_by_dataset[dataset_name].setdefault("meta", {})["joins"] = joins

        return [(dataset, models_by_dataset[dataset.name]) for dataset in datasets]

    def _plan_joins(
        self,
        semantic_model: OssieSemanticModel,
        model_name_by_dataset: Dict[str, str],
        is_omitted: Callable[[str, str], bool],
        resolve: Callable[[str, str], str],
        issues: List[ConverterIssue],
    ) -> Tuple[
        Dict[str, List[Dict[str, Any]]], Dict[str, JoinReferences],
        Dict[Tuple[str, str, Optional[str]], str],
    ]:
        explicit_cardinalities: Dict[Tuple[str, str, Optional[str]], str] = {}
        joins_by_dataset: Dict[str, List[Dict[str, Any]]] = {}
        references_by_dataset: Dict[str, JoinReferences] = {}
        joined_pairs: Set[Tuple[str, str]] = set()
        for relationship in semantic_model.relationships or []:
            from_model_name = model_name_by_dataset.get(relationship.from_dataset)
            to_model_name = model_name_by_dataset.get(relationship.to)
            if from_model_name is None or to_model_name is None:
                continue
            if len(relationship.from_columns) != len(relationship.to_columns):
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.RELATIONSHIP_COLUMNS_MISMATCHED,
                        element_name=relationship.name,
                    )
                )
                continue
            if any(
                is_omitted(dataset, column)
                for dataset, columns in (
                    (relationship.from_dataset, relationship.from_columns),
                    (relationship.to, relationship.to_columns),
                )
                for column in columns
            ):
                issues.append(ConverterIssue(ConverterIssueType.FIELD_OMITTED, relationship.name))
                continue
            pairs = [
                (resolve(relationship.from_dataset, left), resolve(relationship.to, right))
                for left, right in zip(relationship.from_columns, relationship.to_columns)
            ]
            extension_data = _lightdash_extension_data(relationship, issues)
            # Lightdash rejects a second join to the same table without an
            # alias. An alias from the extension is restored. Otherwise the
            # relationship name is the alias for every repeat of a dataset
            # pair, and for a self-join, whose two sides would otherwise
            # share one reference.
            pair = (relationship.from_dataset, relationship.to)
            alias = extension_data.get("alias")
            if alias is None and (pair in joined_pairs or relationship.from_dataset == relationship.to):
                alias = relationship.name
            joined_pairs.add(pair)
            join_reference = alias or to_model_name
            sql_on = " AND ".join(
                f"${{{from_model_name}.{left}}} = ${{{join_reference}.{right}}}"
                for left, right in pairs
            )
            # Retain the native fallback for older imports, but an explicit
            # portable cardinality below takes precedence over native metadata.
            join: Dict[str, Any] = {"join": to_model_name}
            if alias:
                join["alias"] = alias
            join["sql_on"] = sql_on
            join["relationship"] = "many-to-one"
            join.update(
                {
                    key: value
                    for key, value in extension_data.items()
                    if key not in _PROTECTED_JOIN_KEYS
                }
            )
            if relationship.cardinality is not None:
                join["relationship"] = {
                    "ManyToOne": "many-to-one",
                    "OneToMany": "one-to-many",
                    "OneToOne": "one-to-one",
                }[relationship.cardinality]
                explicit_cardinalities[(relationship.from_dataset, to_model_name, alias)] = join["relationship"]
            joins_by_dataset.setdefault(relationship.from_dataset, []).append(join)
            references_by_dataset.setdefault(relationship.from_dataset, {}).setdefault(
                relationship.to, join_reference
            )
        return joins_by_dataset, references_by_dataset, explicit_cardinalities

    def _convert_dataset(
        self,
        dataset: OssieDataset,
        model_name: str,
        field_sql: dict[str, str | None],
        is_omitted: Callable[[str, str], bool],
        resolve: Callable[[str, str], str],
        dataset_names: Set[str],
        references: JoinReferences,
        issues: List[ConverterIssue],
    ) -> tuple:
        columns_by_name: Dict[str, Dict[str, Any]] = {}
        for field in dataset.fields or []:
            expression = field_sql[field.name]
            if expression is None:
                continue
            column: Dict[str, Any] = {"name": field.name}
            if field.description:
                column["description"] = field.description

            dimension: Dict[str, Any] = {}
            if field.dimension is None:
                # Every Lightdash column is a dimension. A measure-only Ossie
                # field becomes a hidden one.
                dimension["hidden"] = True
            elif field.extended_metadata and field.extended_metadata.hidden is not None:
                dimension["hidden"] = field.extended_metadata.hidden
            if field.display_name or field.label:
                dimension["label"] = field.display_name or field.label
            ai_hint = _ai_hint(field.ai_context)
            if ai_hint is not None:
                dimension["ai_hint"] = ai_hint
            lightdash_type = datatype_to_lightdash_type(field.datatype)
            if lightdash_type is not None:
                dimension["type"] = lightdash_type
            elif field.dimension is not None and field.dimension.is_time:
                # There is no datatype to translate, and the field is declared
                # as a time axis. `date` is the closest Lightdash type.
                dimension["type"] = "date"
            if (
                field.dimension is not None
                and field.dimension.is_time
                and not is_temporal(field.datatype)
                and field.datatype is not None
            ):
                # A non-temporal datatype with a time-axis role (for example,
                # a year stored as Integer) has no Lightdash equivalent.
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.TIME_ROLE_NOT_REPRESENTABLE,
                        element_name=field.name,
                    )
                )
            if (
                field.dimension is not None
                and field.dimension.is_time is False
                and is_temporal(field.datatype)
            ):
                # The field is explicitly removed from the time axis.
                # Lightdash's marker for that is `time_intervals: OFF`.
                dimension["time_intervals"] = "OFF"
            if expression and expression != field.name:
                unjoined = referenced_datasets(expression, dataset_names) - {
                    dataset.name,
                    *references,
                }
                if unjoined:
                    issues.append(
                        ConverterIssue(
                            issue_type=ConverterIssueType.FIELD_REFERENCE_UNJOINED,
                            element_name=field.name,
                        )
                    )
                dimension["sql"] = ossie_sql_to_lightdash(
                    expression, dataset.name, references
                )
            field_data = _lightdash_extension_data(field, issues)
            native_label = field_data.get("label")
            if field.display_name and isinstance(native_label, str) and native_label:
                dimension["label"] = native_label
            if field.dimension is not None and isinstance(field_data.get("hidden"), bool):
                dimension["hidden"] = field_data["hidden"]
            dimension.update(
                {
                    key: value
                    for key, value in field_data.items()
                    if key not in _PROTECTED_DIMENSION_KEYS
                }
            )
            # A dimension with no attributes is Lightdash's default: no meta.
            if dimension:
                column["meta"] = {"dimension": dimension}
            column_meta = field_data.get("column_meta")
            if isinstance(column_meta, dict) and column_meta:
                column.setdefault("meta", {}).update(
                    {
                        key: value
                        for key, value in column_meta.items()
                        if key not in ("dimension", "metrics")
                    }
                )
            columns_by_name[field.name] = column

        model: Dict[str, Any] = {"name": model_name}
        if dataset.description:
            model["description"] = dataset.description
        meta: Dict[str, Any] = {}
        if dataset.primary_key:
            keys = list(dataset.primary_key)
            if any(is_omitted(dataset.name, key) for key in keys):
                issues.append(ConverterIssue(ConverterIssueType.FIELD_OMITTED, dataset.name))
            else:
                resolved = [resolve(dataset.name, key) for key in keys]
                meta["primary_key"] = resolved[0] if len(resolved) == 1 else resolved
        ai_hint = _ai_hint(dataset.ai_context)
        if ai_hint is not None:
            meta["ai_hint"] = ai_hint
        if meta:
            model["meta"] = meta
        model["columns"] = list(columns_by_name.values())
        return model, columns_by_name

    def _convert_metric(
        self,
        metric: OssieMetric,
        dataset_names: List[str],
        models_by_dataset: Dict[str, Dict[str, Any]],
        columns_by_dataset: Dict[str, Dict[str, Dict[str, Any]]],
        references_by_dataset: Dict[str, JoinReferences],
        is_omitted: Callable[[str, str], bool] | None,
        resolve: Callable[[str, str], str],
        issues: List[ConverterIssue],
        scope_dataset: Optional[str] = None,
    ) -> None:
        """Converts one metric into a Lightdash metric on the model that holds it.

        ``scope_dataset`` is set for a dataset-scoped metric. Its expression
        names the dataset's fields unqualified (``SUM(ss_quantity)``), so the
        fields are qualified first and the metric always goes on that model.
        A model-scoped metric names fields as ``dataset.field`` and goes on
        the model ``_resolve_target_dataset`` selects.
        """
        expression = self._pick_expression(metric.expression, metric.name, issues)
        if expression is None:
            return
        extension_data = _lightdash_extension_data(metric, issues)

        authored_expression = expression
        if scope_dataset is not None:
            target_dataset: Optional[str] = scope_dataset
            try:
                expression = qualify_bare_columns(
                    expression,
                    scope_dataset,
                    columns_by_dataset[scope_dataset],
                    dialect=self._dialect.name,
                )
            except (ValueError, SqlglotError):
                # Lightdash resolves a bare column name against the model's
                # own table, so the expression still works as written.
                pass
        else:
            target_dataset = self._resolve_target_dataset(
                expression, dataset_names, references_by_dataset, extension_data.get("model")
            )
        if target_dataset is None:
            issues.append(
                ConverterIssue(
                    issue_type=ConverterIssueType.CROSS_DATASET_METRIC_DROPPED,
                    element_name=metric.name,
                )
            )
            return
        if is_omitted and references_omitted_field(
            authored_expression, target_dataset, is_omitted, self._dialect.name, source_columns=scope_dataset is not None
        ):
            issues.append(ConverterIssue(ConverterIssueType.FIELD_OMITTED, metric.name))
            return
        references = references_by_dataset.get(target_dataset, {})

        definition: Dict[str, Any] = {}
        if metric.display_name:
            definition["label"] = metric.display_name
        if metric.extended_metadata and metric.extended_metadata.hidden is not None:
            definition["hidden"] = metric.extended_metadata.hidden
        if metric.description:
            definition["description"] = metric.description
        ai_hint = _ai_hint(metric.ai_context)
        if ai_hint is not None:
            definition["ai_hint"] = ai_hint

        # A single aggregation becomes a typed metric: on the column when the
        # operand is one of the dataset's columns, otherwise on the model with
        # the operand as `sql`. Any other expression becomes a `number` metric
        # with raw SQL.
        target_column: Optional[str] = None
        parsed = parse_aggregation(expression)
        # Lightdash's keyed aggregates require distinct_keys. SQL DISTINCT
        # over source values has no such key, so keep the complete formula.
        if (
            scope_dataset is not None
            and parsed is not None
            and parsed.lightdash_type in ("sum_distinct", "average_distinct")
            and not extension_data.get("distinct_keys")
            and has_source_column(parsed.inner)
        ):
            parsed = None
        if parsed is not None:
            definition["type"] = parsed.lightdash_type
            inner = parsed.inner
            inner_qualifier = qualifier_of(inner)
            # For a simple column, only an authored source qualifier denotes
            # a raw column. Qualifying a bare field can add the same prefix
            # when the declaring dataset itself is named "source".
            source_column = (
                scope_dataset is not None
                and expression == authored_expression
                and inner_qualifier is not None
                and inner_qualifier.casefold() == "source"
            )
            if (
                is_column_reference(inner)
                and not source_column
                and inner_qualifier in (None, target_dataset)
            ):
                name = resolve(target_dataset, strip_qualifier(inner))
                if name in columns_by_dataset[target_dataset]:
                    target_column = name
            if target_column is None:
                definition["sql"] = ossie_sql_to_lightdash(
                    inner,
                    target_dataset,
                    references,
                    source_columns=scope_dataset is not None,
                )
            if parsed.percentile is not None:
                definition["percentile"] = parsed.percentile
            protected = _PROTECTED_AGGREGATION_KEYS
        else:
            definition["type"] = extension_data.get("type", "number")
            definition["sql"] = ossie_sql_to_lightdash(
                expression,
                target_dataset,
                references,
                source_columns=scope_dataset is not None,
            )
            protected = _PROTECTED_METRIC_KEYS

        definition.update(
            {
                key: value
                for key, value in extension_data.items()
                if key not in protected
            }
        )

        # The Lightdash name is the one from the extension, else the Ossie
        # name with the `<model>_` field-ID prefix removed, else the Ossie
        # name as is.
        lightdash_name = extension_data.get("name")
        if not isinstance(lightdash_name, str) or not lightdash_name:
            prefix = f"{target_dataset}_"
            lightdash_name = (
                metric.name[len(prefix):]
                if metric.name.startswith(prefix) and len(metric.name) > len(prefix)
                else metric.name
            )

        # Lightdash scopes metric names per model, across the model's own
        # metrics and its columns' metrics. Two Ossie metrics can map to one
        # name (`revenue` and `orders_revenue` on `orders` both strip to
        # `revenue`), and the later one must not overwrite the earlier one.
        # It keeps its full Ossie name when that is free, else a suffix.
        model = models_by_dataset[target_dataset]
        taken = _metric_names(model, columns_by_dataset[target_dataset])
        if lightdash_name in taken:
            candidate = metric.name
            suffix = 2
            while candidate in taken:
                candidate = f"{metric.name}_{suffix}"
                suffix += 1
            issues.append(
                ConverterIssue(
                    issue_type=ConverterIssueType.METRIC_NAME_COLLISION,
                    element_name=f"{metric.name} (as {lightdash_name!r} on {target_dataset!r}; renamed to {candidate!r})",
                )
            )
            lightdash_name = candidate

        if target_column is not None:
            column = columns_by_dataset[target_dataset][target_column]
            metrics = column.setdefault("meta", {}).setdefault("metrics", {})
        else:
            metrics = model.setdefault("meta", {}).setdefault("metrics", {})
        metrics[lightdash_name] = definition

    @staticmethod
    def _resolve_target_dataset(
        expression: str,
        dataset_names: List[str],
        references_by_dataset: Dict[str, JoinReferences],
        stashed_model: Any = None,
    ) -> Optional[str]:
        """Selects the dataset whose model holds the metric.

        The model the metric came from, when the extension records one, wins
        as long as it can reach every referenced dataset through its joins.
        A metric on ``orders`` that only reads ``customers`` columns must go
        back on ``orders``: on ``customers`` the same SQL aggregates over a
        different set of rows. Without a usable stashed model, the metric
        goes on the dataset that joins all the others directly, because
        Lightdash resolves ``${other.column}`` only against the joins the
        model declares, never transitively.

        Returns:
            The dataset name, or None when no dataset joins every referenced
            dataset.
        """
        referenced = referenced_datasets(expression, set(dataset_names))
        if stashed_model in dataset_names and referenced - {stashed_model} <= set(
            references_by_dataset.get(stashed_model, {})
        ):
            return stashed_model
        if len(referenced) == 0:
            return dataset_names[0] if len(dataset_names) == 1 else None
        if len(referenced) == 1:
            return next(iter(referenced))
        for name in dataset_names:
            if name in referenced and referenced - {name} <= set(
                references_by_dataset.get(name, {})
            ):
                return name
        return None
