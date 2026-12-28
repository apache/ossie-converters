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

"""Apache Ossie (OssieSemanticModel) -> Sigma data model spec (JSON)."""

from __future__ import annotations

import re
from typing import Any, Callable, Optional, Union
from uuid import NAMESPACE_URL, uuid5

import sqlglot
from sqlglot.errors import ParseError, TokenError
from ossie import (
    OssieDataset,
    OssieField,
    OssieMetric,
    OssieRelationship,
    OssieSemanticModel,
    OssieVendor,
)

from ossie_sigma.converter_issues import ConverterError, ConverterIssue, ConverterIssueType, ConverterResult
from ossie_sigma.expression_utils import (
    SQL_DIALECT_READERS,
    infer_single_dataset_qualifier,
    preferred_sql_expression,
    sigma_dialect_text,
)
from ossie_sigma.sigma_formula import (
    FormulaParseError, column_references, is_plain_column_ref, sql_to_sigma_formula,
)
from ossie_sigma.spec_keys import MODEL_LEVEL_SPEC_KEYS

# Objects a `SIGMA` nonportable_extensions vendor entry can be attached to.
_SigmaExtensionHost = Union[OssieDataset, OssieField, OssieMetric, OssieRelationship, OssieSemanticModel]

_ID_NAMESPACE = uuid5(NAMESPACE_URL, "ossie.apache.org/converters/sigma")

# The only value the data model spec endpoints currently accept.
_SCHEMA_VERSION = 1

# A column's `format` tells Sigma how to show a value (for example, how many decimals).
#
# What was broken: for date columns we used to write `format.kind = "date"`. Sigma does
# not know a kind called "date" (it only knows "number" and "datetime"). When Sigma sees
# a kind it does not know, it rejects the whole model, not just that column.
#
# By default, only number columns get a `format.kind` from us. Date, DateTime and
# DateTimeTz columns (and metrics) get no `format` unless `--format-defaults`
# (`format_defaults=`) is passed, so Sigma shows them its own default way.
#
# If the model already carries a format of its own (kept in nonportable_extensions), that one
# is still used and always wins over `--format-defaults`.
_NUMERIC_DATATYPE_TO_FORMAT_KIND = {
    "Integer": "number",
    "Decimal": "number",
    "Float": "number",
}

_TEMPORAL_DATATYPE_TO_FORMAT_KIND = {
    "Date": "datetime",
    "DateTime": "datetime",
    "DateTimeTz": "datetime",
}

_DATATYPE_TO_FORMAT_KIND = {
    **_NUMERIC_DATATYPE_TO_FORMAT_KIND,
    **_TEMPORAL_DATATYPE_TO_FORMAT_KIND,
}

_SUPPORTED_FORMAT_KINDS = frozenset({"number", "datetime"})


def _validate_format_defaults(
    format_defaults: Optional[dict[str, dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """Validate and normalize user-supplied per-kind Sigma format defaults."""
    if format_defaults is None:
        return {}
    if not isinstance(format_defaults, dict):
        raise ValueError("format_defaults must be a mapping of format kinds to option objects.")

    normalized: dict[str, dict[str, Any]] = {}
    for kind, options in format_defaults.items():
        if kind not in _SUPPORTED_FORMAT_KINDS:
            supported = ", ".join(sorted(_SUPPORTED_FORMAT_KINDS))
            raise ValueError(f"Unsupported format kind {kind!r}; expected one of: {supported}.")
        if not isinstance(options, dict):
            raise ValueError(f"Format options for {kind!r} must be a mapping/object.")
        if "kind" in options and options["kind"] != kind:
            raise ValueError(
                f"Format options for {kind!r} specify conflicting kind {options['kind']!r}."
            )
        normalized[kind] = {"kind": kind, **options}
    return normalized


def _stable_id(*parts: str) -> str:
    """Deterministic id for an object with no preserved native Sigma id.

    Only used for datasets/fields/relationships that originate purely in Ossie (no
    ``SIGMA`` nonportable_extensions carrying a native id) — anything previously
    round-tripped through Sigma keeps its real id instead, since Sigma ids are
    referenced by other objects (controls, other data models) that this converter
    cannot see or update.
    """
    return str(uuid5(_ID_NAMESPACE, "/".join(parts))).replace("-", "")


def _sigma_ext(item: _SigmaExtensionHost) -> Optional[dict[str, Any]]:
    for ext in item.nonportable_extensions or []:
        if ext.vendor_name == OssieVendor.SIGMA.value:
            return ext.data
    return None


def _export_name(name: Optional[str], ext: dict[str, Any]) -> Optional[str]:
    """Restore the optional Sigma name unless the user edited it in Ossie."""
    if not name:
        return None
    if "imported_name" in ext:
        return ext.get("original_name") if name == ext["imported_name"] else name
    if not ext or ext.get("explicit_name"):
        return name
    # Without an alias, the importer used the ID as the unnamed object's name.
    # Only imported objects carry an `id`, so any other name was written in Ossie.
    return None if ext.get("id") and name == ext["id"] else name


def _original_columns(raw_ids: list[str], ids: dict[str, str]) -> list[str] | None:
    """Recover an older import's projection only if every id is still known."""
    by_id = {value: name for name, value in ids.items()}
    if not all(value in by_id for value in raw_ids):
        return None
    return [by_id[value] for value in raw_ids]


def _keep_endpoint(
    imported: Any, dataset: str, columns: list[str], raw_ids: list[str], ids: dict[str, str],
) -> bool:
    if imported is not None:
        return imported == [dataset, columns]
    original = _original_columns(raw_ids, ids)
    return original is None or original == columns


def _dataset_metric_issue(metric: OssieMetric, dataset_name: str) -> ConverterIssue | None:
    """Check the SQL fallback only when no native Sigma formula takes precedence."""
    native = (_sigma_ext(metric) or {}).get("native") or {}
    formula = native.get("formula") if isinstance(native, dict) else None
    if isinstance(formula, str) and formula.strip():
        return None
    if sigma_dialect_text(metric.expression) is not None:
        return None
    sql = preferred_sql_expression(metric.expression)
    if sql is None:
        return None
    try:
        tree = sqlglot.parse_one(sql.expression, read=SQL_DIALECT_READERS[sql.dialect])
    except (ParseError, TokenError):
        return None
    for column in tree.find_all(sqlglot.exp.Column):
        if not column.table:
            continue
        if len(column.parts) == 2 and column.table.casefold() == "source":
            return ConverterIssue(
                ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE,
                f"{dataset_name}.{metric.name}",
                "Metric references source.column. Sigma metrics must reference modeled "
                "element columns, and this converter cannot prove which physical column "
                "the source reference denotes, so the metric was omitted.",
            )
        if len(column.parts) != 2 or column.table != dataset_name:
            return ConverterIssue(
                ConverterIssueType.CROSS_DATASET_METRIC_DROPPED,
                f"{dataset_name}.{metric.name}",
                f"Metric references {column.sql()} outside its declaring dataset "
                f"{dataset_name!r} and was omitted.",
            )
    return None


def _resolve_formula(
    expression, dataset_alias: str, element_name: str, issues: list[ConverterIssue],
    *, source_alias: Optional[str] = None, modeled_fields: Optional[set[str]] = None,
    modeled_dependencies: Optional[set[str]] = None,
    metric_field: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    """Prefer native Sigma formula text, then translate the preferred SQL dialect.

    Returns ``None`` when no valid Sigma formula can be produced. `formula` is a
    required property of every Sigma column and metric, and the data model API
    validates the whole document before applying any of it — so a placeholder or empty
    formula would not degrade one field, it would fail the entire create/update call.
    Callers therefore omit the column/metric instead.
    """
    native = sigma_dialect_text(expression)
    if native is not None:
        return native

    sql = preferred_sql_expression(expression)
    if sql is not None:
        translated = sql_to_sigma_formula(
            sql.expression, dataset_alias=dataset_alias, dialect=SQL_DIALECT_READERS[sql.dialect],
            source_alias=source_alias, modeled_fields=modeled_fields,
            modeled_dependencies=modeled_dependencies, metric_field=metric_field,
        )
        if translated is not None:
            return translated
        label = "portable SQL" if expression.sql is not None else sql.dialect
        detail = f"{label} expression {sql.expression!r} has no Sigma formula equivalent"
    else:
        dialects = ", ".join(d.dialect for d in expression.nonportable_dialects or []) or "none"
        detail = f"no supported SQL dialect expression to translate from (have: {dialects})"

    issues.append(
        ConverterIssue(
            ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE,
            element_name,
            f"{detail}; omitted from the Sigma spec rather than emitting a placeholder "
            "formula that would fail validation for the entire data model on upload.",
        )
    )
    return None


def _declared_field(
    matches: list[str], entry: str, element_name: str, issues: list[ConverterIssue],
) -> str | None:
    """Return the field a key, join or metric names, before checking it survived export.

    `matches` holds the declared field names equal to the entry ignoring case, in
    declaration order. Ossie identifiers are case insensitive, so those names
    declare one field and the entry names the first of them, as the reference
    validator resolves it. Callers never fall back to another spelling.
    """
    if len(matches) > 1:
        issues.append(ConverterIssue(
            ConverterIssueType.FIELD_NAME_CASE_COLLISION,
            element_name,
            f"{entry} matches fields {matches!r} ignoring case. It names the first "
            f"declared, '{matches[0]}', as Ossie resolves it.",
        ))
    return matches[0] if matches else None


class OssieToSigmaConverter:
    """Converts an :class:`OssieSemanticModel` into a Sigma data model spec (as plain JSON)."""

    def __init__(self, format_defaults: Optional[dict[str, dict[str, Any]]] = None) -> None:
        self._format_defaults = _validate_format_defaults(format_defaults)

    def _default_format(
        self, datatype: Optional[str], *, default_to_number: bool = False
    ) -> Optional[dict[str, Any]]:
        """Resolve a default Sigma format from ``format_defaults`` or built-in rules."""
        kind = _DATATYPE_TO_FORMAT_KIND.get(datatype) if datatype is not None else None
        if kind is None and datatype is None and default_to_number:
            kind = "number"
        if kind is not None and kind in self._format_defaults:
            return dict(self._format_defaults[kind])
        if not default_to_number and datatype in _NUMERIC_DATATYPE_TO_FORMAT_KIND:
            return {"kind": "number"}
        return None

    def convert(self, document: OssieSemanticModel) -> ConverterResult[dict[str, Any]]:
        issues: list[ConverterIssue] = []

        model = document
        model_ext = _sigma_ext(model) or {}

        spec: dict[str, Any] = {"kind": "data-model", "name": model.name}
        if model.description:
            spec["description"] = model.description
        # Restores every model-level spec key captured into nonportable_extensions on the
        # way in (see sigma_to_ossie._MODEL_LEVEL_SPEC_KEYS, the same tuple), not just
        # the identity/versioning keys, so createdAt/createdBy/updatedAt/updatedBy/
        # ownerId/url round-trip losslessly instead of being silently dropped.
        for key in MODEL_LEVEL_SPEC_KEYS:
            if key in model_ext:
                spec[key] = model_ext[key]
        # `schemaVersion` is required on create/update, so a document that never came
        # from Sigma still needs one; the spec currently defines a single version.
        spec.setdefault("schemaVersion", _SCHEMA_VERSION)
        spec.update(model_ext.get("native") or {})

        pages: dict[str, dict[str, Any]] = {}

        def _page(page_id: Optional[str], page_name: Optional[str]) -> dict[str, Any]:
            key = page_id or "page-default"
            if key not in pages:
                pages[key] = {"id": page_id or _stable_id("page", key), "name": page_name or "Page 1", "elements": []}
            return pages[key]

        dataset_names = {d.name for d in model.datasets}
        dataset_element_id: dict[str, str] = {}
        for dataset in model.datasets:
            ext = _sigma_ext(dataset) or {}
            dataset_element_id[dataset.name] = ext.get("id") or _stable_id("element", dataset.name)

        element_ids = set(dataset_element_id.values())

        def missing_owner(element_id: str, kind: str, name: str) -> bool:
            if isinstance(element_id, str) and element_id in element_ids:
                return False
            issues.append(ConverterIssue(
                ConverterIssueType.STALE_ELEMENT_REFERENCE,
                name,
                f"{kind} omitted because Sigma element {element_id!r} does not exist in the exported model.",
            ))
            return True

        metrics_by_element: dict[str, list[OssieMetric]] = {}
        for metric in model.metrics or []:
            ext = _sigma_ext(metric) or {}
            element_id = ext.get("element_id")
            if element_id is None:
                sql = preferred_sql_expression(metric.expression)
                owning_dataset = (
                    infer_single_dataset_qualifier(
                        sql.expression, dataset_names, dialect=SQL_DIALECT_READERS[sql.dialect]
                    )
                    if sql is not None
                    else None
                )
                element_id = dataset_element_id.get(owning_dataset) if owning_dataset else None
                if element_id is None:
                    issues.append(
                        ConverterIssue(
                            ConverterIssueType.CROSS_DATASET_METRIC_DROPPED,
                            metric.name,
                            "Sigma metrics are scoped to a single element; this Ossie metric's "
                            "expression does not unambiguously reference exactly one dataset "
                            "(it may span datasets via a relationship, e.g. a ratio metric), so "
                            "it has no faithful Sigma representation and was dropped.",
                        )
                    )
                    continue
            elif missing_owner(element_id, "Metric", metric.name):
                continue
            metrics_by_element.setdefault(element_id, []).append(metric)

        for dataset in model.datasets:
            for metric in dataset.metrics or []:
                issue = _dataset_metric_issue(metric, dataset.name)
                if issue is not None:
                    issues.append(issue)
                    continue
                metrics_by_element.setdefault(dataset_element_id[dataset.name], []).append(metric)

        relationships_by_element: dict[str, list[OssieRelationship]] = {}
        for rel in model.relationships or []:
            ext = _sigma_ext(rel) or {}
            element_id = ext.get("element_id")
            imported_from = ext.get("imported_from")
            if not element_id or (isinstance(imported_from, list) and imported_from
                                  and imported_from[0] != rel.from_dataset):
                element_id = dataset_element_id.get(rel.from_dataset, "")
            if missing_owner(element_id, "Relationship", f"{rel.from_dataset}.{rel.name}"):
                continue
            relationships_by_element.setdefault(element_id, []).append(rel)

        # A relationship key names a column on each side, so every dataset's column ids
        # have to exist before any relationship is built.
        field_ids_by_dataset: dict[str, dict[str, str]] = {}
        # field expression -> column id, as a fallback for relationship keys that
        # name a field's expression instead of the field. None means ambiguous.
        expr_ids_by_dataset: dict[str, dict[str, Optional[str]]] = {}
        built_elements: list[tuple[OssieDataset, dict[str, Any]]] = []
        declared_fields: dict[str, dict[str, list[str]]] = {}
        for dataset in model.datasets:
            names: dict[str, list[str]] = {}
            for field in dataset.fields or []:
                names.setdefault(field.name.casefold(), []).append(field.name)
            declared_fields[dataset.name] = names
            element = self._build_element(
                dataset, dataset_element_id, metrics_by_element, field_ids_by_dataset,
                expr_ids_by_dataset, names, issues
            )
            built_elements.append((dataset, element))
            ext = _sigma_ext(dataset) or {}
            page = _page(ext.get("page_id"), ext.get("page_name"))
            page["elements"].append(element)

        for dataset, element in built_elements:
            relationships = relationships_by_element.get(dataset_element_id[dataset.name], [])
            built = [
                self._build_relationship(
                    r, dataset.name, dataset_element_id, field_ids_by_dataset,
                    expr_ids_by_dataset, declared_fields, issues
                )
                for r in relationships
            ]
            built = [r for r in built if r is not None]
            if built:
                element["relationships"] = built

        for entry in model_ext.get("non_table_elements", []):
            page = _page(entry.get("page_id"), entry.get("page_name"))
            page["elements"].append(entry["element"])

        spec["pages"] = list(pages.values()) or [{"id": _stable_id("page", "default"), "name": "Page 1", "elements": []}]

        return ConverterResult(output=spec, issues=issues)

    def _build_element(
        self,
        dataset: OssieDataset,
        dataset_element_id: dict[str, str],
        metrics_by_element: dict[str, list[OssieMetric]],
        field_ids_by_dataset: dict[str, dict[str, str]],
        expr_ids_by_dataset: dict[str, dict[str, Optional[str]]],
        declared: dict[str, list[str]],
        issues: list[ConverterIssue],
    ) -> dict[str, Any]:
        ext = _sigma_ext(dataset) or {}
        element_id = dataset_element_id[dataset.name]
        # An unedited import alias goes back to the name native formulas refer to.
        element_name = _export_name(dataset.name, ext) if "imported_name" in ext else dataset.name
        own_names = (None, dataset.name, element_name)

        # A round-tripped element carries its whole native `source` block, so every
        # source kind (`sql`, `join`, `union`, `data-model`, ...) is reproduced exactly.
        # Only a document that never came from Sigma has to synthesise one, and the
        # only kind derivable from a `database.schema.table` string is warehouse-table.
        if not isinstance(dataset.source, str):
            raise ConverterError(f"Dataset {dataset.name!r} requires a source string for Sigma export")
        source: dict[str, Any] = dict(ext.get("source") or {"kind": "warehouse-table"})
        if source.get("kind") == "warehouse-table":
            # `path` is re-derived rather than replayed, so an edit to the Ossie
            # document's `source` reaches Sigma instead of being silently overridden by
            # the preserved original. The other kinds have no such portable field.
            source["path"] = dataset.source.split(".")

        field_ids: dict[str, str] = field_ids_by_dataset.setdefault(dataset.name, {})
        columns = []
        dependencies_by_field: dict[str, set[str]] = {}
        columns_by_field: dict[str, dict[str, Any]] = {}
        omitted_fields: set[str] = set()
        for field in dataset.fields or []:
            dependencies: set[str] = set()
            field_ext = _sigma_ext(field) or {}
            col_id = field_ext.get("id") or _stable_id("column", dataset.name, field.name)
            column = self._build_column(
                dataset, field, col_id, field_ext, issues,
                source_alias=source["path"][-1] if source.get("kind") == "warehouse-table" else None,
                modeled_fields={sibling.name for sibling in dataset.fields or [] if sibling.name != field.name},
                modeled_dependencies=dependencies,
            )
            if column is None:
                omitted_fields.add(field.name)
                continue
            if (sigma_dialect_text(field.expression) is not None
                    or "formula" in (field_ext.get("native") or {})):
                # Native formulas can close a dependency cycle through a newly
                # translated field. Inspect only bracket tokens, never reparse
                # an entire potentially deep calculation.
                try:
                    native_refs = column_references(column["formula"])
                except FormulaParseError:
                    native_refs = []  # Unsupported native syntax remains opaque.
                plain = is_plain_column_ref(column["formula"]) if re.fullmatch(
                    r"\[[^\[\]]+\]", column["formula"].strip(),
                ) else None
                for ref in native_refs:
                    if source.get("kind") == "warehouse-table" and ref.table == source["path"][-1]:
                        continue
                    if ref.table not in own_names:
                        continue
                    for sibling in dataset.fields or []:
                        if sibling.name.casefold() == ref.column.casefold():
                            if sibling.name == field.name and plain is not None:
                                continue  # Legacy bare passthrough columns.
                            dependencies.add(sibling.name)
            field_ids[field.name] = col_id
            expr_ids = expr_ids_by_dataset.setdefault(dataset.name, {})
            preferred = preferred_sql_expression(field.expression)
            field_expr = preferred.expression if preferred is not None else None
            if field_expr and field_expr != field.name:
                # A producer may key a relationship on the field's expression rather
                # than its name (msi-to-ossie emits a MetricFlow entity's `expr`).
                # None marks an ambiguous expression so it is never guessed at.
                expr_ids[field_expr] = None if field_expr in expr_ids else col_id
            columns.append(column)
            columns_by_field[field.name] = column
            dependencies_by_field[field.name] = dependencies

        # Resolve explicit modeled dependencies independent of declaration order.
        # Anything left cannot reach emitted inputs (missing members or a cycle).
        remaining, resolved = set(columns_by_field), set()
        while remaining:
            ready = {name for name in remaining if dependencies_by_field[name] <= resolved}
            if not ready:
                break
            resolved.update(ready)
            remaining.difference_update(ready)
        for name in sorted(remaining):
            columns.remove(columns_by_field[name])
            field_ids.pop(name, None)
            omitted_fields.add(name)
            issues.append(ConverterIssue(
                ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE,
                f"{dataset.name}.{name}",
                "Modeled sibling dependencies are missing or cyclic; the column was omitted.",
            ))

        element: dict[str, Any] = {
            "id": element_id,
            "kind": "table",
            "name": element_name,
            "source": source,
            "columns": columns,
        }
        if element_name is None:
            del element["name"]
        if dataset.description:
            element["description"] = dataset.description
        original_key = ext.get("imported_primary_key")
        if original_key is None and "unique_keys_raw" in ext:
            original_key = _original_columns(ext["unique_keys_raw"], field_ids)
        if "unique_keys_raw" in ext and (original_key is None or original_key == (dataset.primary_key or [])):
            # Preserved verbatim from the Sigma -> Ossie direction: it may contain
            # entries that never resolved to a modeled field (kept only in Ossie's
            # nonportable_extensions, not in primary_key) or raw warehouse column
            # references, neither of which `field_ids` can reconstruct.
            element["uniqueKeys"] = ext["unique_keys_raw"]
        elif dataset.primary_key:
            missing = []
            key_ids = []
            for name in dataset.primary_key:
                field = _declared_field(
                    declared.get(name.casefold(), []), f"Primary key entry '{name}'", dataset.name, issues,
                )
                if field is None or field not in field_ids:
                    missing.append(name)
                else:
                    key_ids.append(field_ids[field])
            if missing:
                issues.append(ConverterIssue(
                    ConverterIssueType.UNIQUE_KEY_COLUMN_UNRESOLVED,
                    dataset.name,
                    f"Primary key fields {missing!r} have no exported columns. "
                    "The entire key was omitted because a subset need not be unique.",
                ))
            else:
                element["uniqueKeys"] = key_ids
        element.update(ext.get("native") or {})

        metrics = [
            self._build_metric(m, dataset.name, declared, issues)
            for m in metrics_by_element.get(element_id, [])
        ]
        metrics = [m for m in metrics if m is not None]
        if omitted_fields:
            omitted_names = {name.casefold() for name in omitted_fields}
            valid_metrics = []
            for metric in metrics:
                try:
                    references = column_references(metric["formula"])
                    missing = any(
                        ref.table in own_names
                        and ref.column.casefold() in omitted_names
                        for ref in references if ref.column not in field_ids
                    )
                except FormulaParseError:
                    missing = True  # Cannot verify it after removing modeled columns.
                if missing:
                    issues.append(ConverterIssue(
                        ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE,
                        f"{dataset.name}.{metric.get('name', metric['id'])}",
                        "Metric depends on an omitted column or cannot be checked after pruning; omitted.",
                    ))
                else:
                    valid_metrics.append(metric)
            metrics = valid_metrics
        # A native id is Sigma's identity for a metric. A model-scoped metric and a
        # dataset-scoped metric can target the same element and synthesize the same
        # id, so do not emit a document Sigma cannot distinguish. The first metric is
        # retained deterministically after invalid metrics are pruned (model-scoped
        # metrics preserve their prior order).
        metric_ids: set[str] = set()
        unique_metrics: list[dict[str, Any]] = []
        for metric in metrics:
            metric_id = metric["id"]
            if metric_id in metric_ids:
                issues.append(ConverterIssue(
                    ConverterIssueType.METRIC_COLLISION_DROPPED,
                    f"{dataset.name}.{metric.get('name', metric_id)}",
                    f"Multiple metrics targeting Sigma element {element_id!r} have id {metric_id!r}; "
                    "the later metric was omitted because Sigma metric ids must be unique within an element.",
                ))
                continue
            metric_ids.add(metric_id)
            unique_metrics.append(metric)
        metrics = unique_metrics
        if metrics:
            element["metrics"] = metrics

        return element

    def _build_column(
        self,
        dataset: OssieDataset,
        field: OssieField,
        col_id: str,
        field_ext: dict[str, Any],
        issues: list[ConverterIssue],
        *,
        source_alias: Optional[str] = None,
        modeled_fields: Optional[set[str]] = None,
        modeled_dependencies: Optional[set[str]] = None,
    ) -> Optional[dict[str, Any]]:
        formula = _resolve_formula(
            field.expression, dataset.name, f"{dataset.name}.{field.name}", issues,
            source_alias=source_alias, modeled_fields=modeled_fields,
            modeled_dependencies=modeled_dependencies,
        )
        if formula is None:
            return None

        column: dict[str, Any] = {"id": col_id, "formula": formula}
        # Only parse a single bracket reference here. Re-parsing a generated,
        # deeply nested calculated formula can exhaust the Sigma parser's stack.
        plain_reference = (
            is_plain_column_ref(formula)
            if re.fullmatch(r"\[[^\[\]]+\]", formula.strip())
            else None
        )
        needs_name = plain_reference is None or plain_reference.column != field.name
        if field.name and (needs_name or field_ext.get("explicit_name")):
            column["name"] = field.name
        if field.description:
            column["description"] = field.description

        # A preserved native format always wins: it carries display detail (formatString,
        # currencySymbol, ...) that the coarse datatype mapping cannot reconstruct.
        if "format" in field_ext:
            column["format"] = field_ext["format"]
        else:
            default_fmt = self._default_format(field.datatype)
            if default_fmt is not None:
                column["format"] = default_fmt
            elif field.datatype == "Opaque":
                issues.append(
                    ConverterIssue(
                        ConverterIssueType.OPAQUE_DATATYPE,
                        f"{dataset.name}.{field.name}",
                        "Field has an Opaque datatype with no preserved native Sigma format; "
                        "no format was emitted.",
                    )
                )
        column.update(field_ext.get("native") or {})
        if "formula" in (field_ext.get("native") or {}) and modeled_dependencies is not None:
            # The effective native formula supersedes the SQL-derived dependencies.
            modeled_dependencies.clear()
        return column

    def _build_metric(
        self, metric: OssieMetric, dataset_name: str, declared: dict[str, list[str]],
        issues: list[ConverterIssue],
    ) -> Optional[dict[str, Any]]:
        ext = _sigma_ext(metric) or {}
        label = f"{dataset_name}.{metric.name}"

        def metric_field(name: str) -> Optional[str]:
            return _declared_field(
                declared.get(name.casefold(), []), f"Metric operand '{name}'", label, issues,
            )

        formula = _resolve_formula(metric.expression, dataset_name, label, issues, metric_field=metric_field)
        if formula is None:
            return None

        result: dict[str, Any] = {
            "id": ext.get("id") or _stable_id("metric", dataset_name, metric.name),
            "formula": formula,
        }
        name = _export_name(metric.name, ext)
        if name is not None:
            result["name"] = name
        if metric.description:
            result["description"] = metric.description
        if "format" in ext:
            result["format"] = ext["format"]
        else:
            default_fmt = self._default_format(metric.datatype, default_to_number=True)
            if default_fmt is not None:
                result["format"] = default_fmt
        result.update(ext.get("native") or {})
        return result

    def _build_relationship(
        self,
        rel: OssieRelationship,
        dataset_name: str,
        dataset_element_id: dict[str, str],
        field_ids_by_dataset: dict[str, dict[str, str]],
        expr_ids_by_dataset: dict[str, dict[str, Optional[str]]],
        declared_fields: dict[str, dict[str, list[str]]],
        issues: list[ConverterIssue],
    ) -> Optional[dict[str, Any]]:
        ext = _sigma_ext(rel) or {}
        source_ids = field_ids_by_dataset.get(dataset_name, {})
        target_ids = field_ids_by_dataset.get(rel.to, {})
        target_element_id = dataset_element_id.get(rel.to, rel.to)
        result: dict[str, Any] = {
            # Scoped by owning dataset, like column ids (dataset+field) and metric ids
            # (dataset+metric): unscoped by dataset, two unrelated relationships with
            # the same name on different table pairs would hash to the same id.
            "id": ext.get("id") or _stable_id("relationship", dataset_name, rel.name),
            "targetElementId": target_element_id,
        }
        name = _export_name(rel.name, ext)
        if name is not None:
            result["name"] = name
        if ext.get("description"):
            result["description"] = ext["description"]

        raw_keys = ext.get("raw_keys")
        # An untouched endpoint can be an inode reference with no modeled
        # column. Rebuilding both ends after a one-sided edit would lose it.
        pairs = [k for k in raw_keys or [] if k.get("sourceColumnId") and k.get("targetColumnId")]
        keep_source = _keep_endpoint(
            ext.get("imported_from"), rel.from_dataset, rel.from_columns,
            [key["sourceColumnId"] for key in pairs], source_ids,
        )
        keep_target = _keep_endpoint(
            ext.get("imported_to"), rel.to, rel.to_columns,
            [key["targetColumnId"] for key in pairs], target_ids,
        )
        if raw_keys is not None and keep_source and keep_target:
            result["keys"] = raw_keys
        else:
            if len(rel.from_columns) != len(rel.to_columns):
                # zip() below stops at the shorter array; record what it drops.
                issues.append(
                    ConverterIssue(
                        ConverterIssueType.RELATIONSHIP_COLUMN_ARITY_MISMATCH,
                        f"{dataset_name}.{rel.name}",
                        f"from_columns ({len(rel.from_columns)}) and to_columns "
                        f"({len(rel.to_columns)}) have different lengths; the "
                        f"{abs(len(rel.from_columns) - len(rel.to_columns))} extra "
                        "key column(s) were dropped from the Sigma relationship.",
                    )
                )
            keys = []
            omitted = False

            def resolved(side: str, column: str, ids: dict[str, str]) -> Optional[str]:
                names = declared_fields.get(side, {}).get(column.casefold(), [])
                if names:
                    # An omitted field still owns its name. Never substitute an expression.
                    field = _declared_field(
                        names, f"Join column '{column}' of dataset '{side}'", f"{dataset_name}.{rel.name}", issues,
                    )
                    if field in ids:
                        return ids[field]
                    named = "" if field == column else f" names field '{field}', which"
                    detail = (
                        f"Join column '{column}' of dataset '{side}'{named} was omitted from the "
                        "Sigma output (no usable expression), so the relationship was dropped."
                    )
                else:
                    expression_id = expr_ids_by_dataset.get(side, {}).get(column)
                    if expression_id is not None:
                        return expression_id
                    detail = (
                        f"Join column '{column}' is not a modeled field of dataset '{side}'; "
                        "it was written unchanged as the Sigma column id. That is only valid "
                        "if it is a raw warehouse reference (inode-<file>/<COLUMN>), so check it."
                    )
                issues.append(
                    ConverterIssue(
                        ConverterIssueType.RELATIONSHIP_COLUMN_UNRESOLVED,
                        f"{dataset_name}.{rel.name}",
                        detail,
                    )
                )
                return None if names else column

            for i, (from_col, to_col) in enumerate(zip(rel.from_columns, rel.to_columns)):
                original = pairs[i] if i < len(pairs) else {}
                source_id = original.get("sourceColumnId") if keep_source else None
                target_id = original.get("targetColumnId") if keep_target else None
                source_id = source_id or resolved(dataset_name, from_col, source_ids)
                target_id = target_id or resolved(rel.to, to_col, target_ids)
                if source_id is None or target_id is None:
                    omitted = True
                    continue
                keys.append({"sourceColumnId": source_id, "targetColumnId": target_id})
            if omitted:
                return None
            result["keys"] = keys
        result.update(ext.get("native") or {})
        # Explicit Ossie cardinality wins over metadata from an earlier import.
        if rel.cardinality is not None:
            result["relationshipType"] = {
                "ManyToOne": "N:1", "OneToMany": "1:N", "OneToOne": "1:1",
            }[rel.cardinality]
        elif "relationshipType" not in result and not ext.get("id"):
            result["relationshipType"] = "N:1"
        return result
