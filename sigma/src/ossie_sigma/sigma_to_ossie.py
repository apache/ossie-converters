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

"""Sigma data model spec (JSON) -> Apache Ossie (OssieSemanticModel)."""

from __future__ import annotations

from collections import Counter
from typing import Any, Optional

from ossie import (
    OssieNonportableExtension,
    OssieDataset,
    OssieDialect,
    OssieDialectExpression,
    OssieExpression,
    OssieField,
    OssieMetric,
    OssieRelationship,
    OssieSemanticModel,
    OssieVendor,
)

from ossie_sigma.converter_issues import ConverterIssue, ConverterIssueType, ConverterResult
from ossie_sigma.expression_utils import build_expression, qualify
from ossie_sigma.sigma_formula import FormulaParseError, is_plain_column_ref, parse_formula, to_ansi_sql
from ossie_sigma.spec_keys import MODEL_LEVEL_SPEC_KEYS

_MODEL_LEVEL_SPEC_KEYS = MODEL_LEVEL_SPEC_KEYS

# Spec keys this converter maps onto a portable Ossie concept. Everything else on an
# element/column/metric/relationship is Sigma-native presentation or governance state
# (`filters`, `folders`, `order`, `sort`, `summary`, `groupings`, `columnSecurities`,
# `visibleAsSource`, `hidden`, `isHighlighted`, `timeline`, ...)
# and is preserved verbatim under a `native` key in `nonportable_extensions`. Capturing the
# residue by subtraction rather than by an allow-list means a future `schemaVersion`
# that adds a field still round-trips losslessly instead of silently dropping it.
_MAPPED_MODEL_KEYS = frozenset({"name", "description", "pages"})
_MAPPED_ELEMENT_KEYS = frozenset(
    {"id", "kind", "name", "description", "source", "columns", "metrics", "relationships", "uniqueKeys"}
)
_MAPPED_COLUMN_KEYS = frozenset({"id", "formula", "name", "description", "format"})
_MAPPED_METRIC_KEYS = frozenset({"id", "formula", "name", "description"})
# Keep the original relationshipType in native metadata for old-document
# compatibility and to distinguish an omitted type from an explicit N:1.
# Export always gives explicit portable cardinality precedence over this copy.
_MAPPED_RELATIONSHIP_KEYS = frozenset({"id", "name", "description", "targetElementId", "keys"})

# Sigma column formats describe *display* formatting, not storage type — the data model
# spec has no datatype field at all — so only the format kinds Sigma accepts (`number` and
# `datetime`) carry any type signal, and only coarsely. Anything else is `Opaque` with the
# format preserved.
_FORMAT_TO_DATATYPE = {
    "number": "Decimal",
    "datetime": "DateTime",
    # Sigma's API does not accept kind "date". Older Ossie files written by this converter
    # may still carry it, so keep reading it as a date and time.
    "date": "DateTime",
}


def _native_residue(obj: dict[str, Any], mapped: frozenset) -> dict[str, Any]:
    """Return the entries of *obj* that no portable Ossie concept covers."""
    return {k: v for k, v in obj.items() if k not in mapped}


def _derived_source_marker(source: dict[str, Any], element_id: str) -> str:
    """A readable ``OssieDataset.source`` stand-in for a non-warehouse-table source.

    The authoritative copy is the full native `source` block in `nonportable_extensions`;
    this only has to be human-readable and stable.
    """
    kind = source.get("kind") or "unknown"
    if kind == "sql":
        return f"sql:{source.get('connectionId', element_id)}"
    if kind == "data-model":
        return f"data-model:{source.get('dataModelId', '')}/{source.get('elementId', '')}"
    if kind in ("table", "join", "union"):
        return f"{kind}:{source.get('elementId', element_id)}"
    return f"{kind}:{element_id}"


def _vendor_ext(data: dict[str, Any]) -> OssieNonportableExtension:
    return OssieNonportableExtension(vendor_name=OssieVendor.SIGMA.value, data=data)


def _rename_duplicate_relationships(
    relationships: list[OssieRelationship], issues: list[ConverterIssue]
) -> list[OssieRelationship]:
    """Give same-named relationships unique model-level names.

    Runs on the emitted relationships only, so a dropped one never renames another.
    """
    counts = Counter(rel.name for rel in relationships)
    reserved_names = set(counts)
    renamed: list[OssieRelationship] = []
    for rel in relationships:
        name = rel.name
        if counts[name] == 1:
            renamed.append(rel)
            continue
        alias = _unique_alias(f"{rel.from_dataset}_{name}", reserved_names)
        ext = {**rel.nonportable_extensions[0].data, "imported_name": alias}
        if ext.get("explicit_name"):
            ext["original_name"] = name
            clash = "Multiple relationships use this name."
        else:
            clash = "This unnamed relationship's ID is also the name or ID of another relationship."
        renamed.append(rel.model_copy(update={"name": alias, "nonportable_extensions": [_vendor_ext(ext)]}))
        issues.append(
            ConverterIssue(
                ConverterIssueType.RELATIONSHIP_RENAMED,
                f"{rel.from_dataset}.{name}",
                f"{clash} Imported as '{alias}' at model scope.",
            )
        )
    return renamed


def _require_id(obj: dict[str, Any], kind: str, dataset_name: str, issues: list[ConverterIssue]) -> Optional[str]:
    """Return ``obj["id"]``, or ``None`` and record a :class:`ConverterIssue` if absent.

    Every Sigma element/column/metric/relationship requires an id for the Data Model
    API to accept the spec, so a spec missing one is already malformed; rather than
    inventing a synthetic id that other parts of the same spec could never actually
    reference, the object is dropped from the conversion.
    """
    obj_id = obj.get("id")
    if obj_id:
        return obj_id
    issues.append(
        ConverterIssue(
            ConverterIssueType.MISSING_ID,
            f"{dataset_name}.{obj.get('name')}" if obj.get("name") else dataset_name,
            f"Sigma {kind} has no id; every Sigma {kind} requires one for the Data Model API "
            "to accept the spec, so it was dropped from the conversion.",
        )
    )
    return None


def _column_display_name(column: dict[str, Any]) -> str:
    """The Ossie field name for a Sigma column: its explicit `name`, else derived from formula."""
    if column.get("name"):
        return column["name"]
    formula = column.get("formula", "")
    ref = is_plain_column_ref(formula)
    if ref is not None:
        return ref.column
    return column["id"]


def _folder_for_column(element: dict[str, Any], column_id: str) -> Optional[dict[str, Any]]:
    for folder in element.get("folders") or []:
        if column_id in (folder.get("items") or []):
            return folder
    return None


class _ElementIndex:
    """Resolves a Sigma relationship key (model column id, or a raw
    ``inode-<file>/<PHYSICAL_COLUMN>`` warehouse-column reference) to the Ossie
    field name of a table element."""

    def __init__(self, element: dict[str, Any]) -> None:
        self.element = element
        # Columns with no id are dropped elsewhere (in the main convert() loop, which
        # emits the MISSING_ID issue); silently excluding them here too just keeps
        # this index consistent with what actually gets modeled as an Ossie field.
        self.columns_by_id: dict[str, dict[str, Any]] = {
            c["id"]: c for c in element.get("columns") or [] if c.get("id")
        }
        # A column formula may self-qualify with this element's own physical table
        # name (e.g. a column of the `EVENTS` warehouse table written as
        # `[EVENTS/ORG_ID]` rather than `[ORG_ID]`) — that is still a plain physical
        # column of *this* element, unlike a genuine cross-table reference such as
        # `[OtherTable/Y]`, which must not be indexed here at all.
        own_table_names = {element.get("name")}
        path = (element.get("source") or {}).get("path")
        if path:
            own_table_names.add(path[-1])
        own_table_names.discard(None)

        self.physical_by_upper: dict[str, str] = {}
        # Ambiguous keys (case-insensitive collisions) are tracked separately rather
        # than resolved to whichever column happened to be seen last, so a lookup
        # can correctly report itself as unresolved instead of silently guessing.
        self._ambiguous_upper: set[str] = set()
        for column in element.get("columns") or []:
            ref = is_plain_column_ref(column.get("formula", ""))
            if ref is not None and (ref.table is None or ref.table in own_table_names):
                key = ref.column.upper()
                display_name = _column_display_name(column)
                if key in self.physical_by_upper and self.physical_by_upper[key] != display_name:
                    self._ambiguous_upper.add(key)
                self.physical_by_upper[key] = display_name

    def resolve(self, column_ref_id: str) -> tuple[str, bool]:
        """Return ``(ossie_field_name, resolved)``."""
        if column_ref_id in self.columns_by_id:
            return _column_display_name(self.columns_by_id[column_ref_id]), True
        if column_ref_id.startswith("inode-"):
            physical_name = column_ref_id.rsplit("/", 1)[-1]
            key = physical_name.upper()
            if key in self._ambiguous_upper:
                return physical_name, False
            resolved = self.physical_by_upper.get(key)
            if resolved is not None:
                return resolved, True
            return physical_name, False
        return column_ref_id, False


def _unique_alias(base: str, reserved_names: set[str]) -> str:
    """Return *base*, or *base* with the first free ``_2``, ``_3``, ... suffix, and reserve it."""
    alias = base
    suffix = 2
    while alias in reserved_names:
        alias = f"{base}_{suffix}"
        suffix += 1
    reserved_names.add(alias)
    return alias


class SigmaToOssieConverter:
    """Converts a Sigma data model spec (as parsed JSON) into an :class:`OssieSemanticModel`."""

    def convert(self, spec: dict[str, Any]) -> ConverterResult[OssieSemanticModel]:
        issues: list[ConverterIssue] = []

        elements: list[tuple[dict[str, Any], dict[str, Any]]] = []  # (page, element)
        for page in spec.get("pages") or []:
            for element in page.get("elements") or []:
                elements.append((page, element))

        all_table_elements = [(p, e) for p, e in elements if e.get("kind") == "table"]
        other_elements = [(p, e) for p, e in elements if e.get("kind") != "table"]

        # Elements with no id are dropped up front: every id lookup below
        # (dataset_name_by_id, index_by_id, relationship targets) assumes it can key on
        # e["id"], so an id-less element must not reach any of them.
        table_elements = []
        for p, e in all_table_elements:
            if _require_id(e, "table element", e.get("name") or "<unnamed>", issues) is not None:
                table_elements.append((p, e))

        if not table_elements:
            raise ValueError("Spec contains no table elements; an Ossie semantic model requires at least one dataset.")

        index_by_id = {e["id"]: _ElementIndex(e) for _, e in table_elements}

        datasets: list[OssieDataset] = []
        relationships: list[OssieRelationship] = []
        metrics: list[OssieMetric] = []

        # Reserve even names on later tables before assigning model-level aliases.
        metric_counts = Counter(
            metric.get("name") or metric["id"]
            for _, table in table_elements
            for metric in table.get("metrics") or []
            if metric.get("id")
        )
        reserved_names = set(metric_counts)

        # Sigma lets elements share a name; Ossie dataset names must be unique. The first
        # element keeps the name and every later one gets a suffix that no element uses.
        dataset_name_by_id: dict[str, str] = {}
        element_names = [e.get("name", e["id"]) for _, e in table_elements]
        reserved_dataset_names = set(element_names)
        seen_names: set[str] = set()
        for (_, element), name in zip(table_elements, element_names):
            dataset_name_by_id[element["id"]] = (
                _unique_alias(name, reserved_dataset_names) if name in seen_names else name
            )
            seen_names.add(name)

        for page, element in table_elements:
            element_name = element.get("name", element["id"])
            dataset_name = dataset_name_by_id[element["id"]]
            if dataset_name != element_name:
                issues.append(
                    ConverterIssue(
                        ConverterIssueType.DATASET_RENAMED,
                        element_name,
                        f"Another table element uses this name. Element {element['id']!r} was "
                        f"imported as '{dataset_name}'.",
                    )
                )
            source = element.get("source") or {}

            source_kind = source.get("kind")
            if source_kind == "warehouse-table":
                source_str = ".".join(source.get("path") or [])
            else:
                # `sql`, `table`, `data-model`, `join` and `union` sources have no
                # `database.schema.table` location to put in OssieDataset.source.
                source_str = _derived_source_marker(source, element["id"])
                issues.append(
                    ConverterIssue(
                        ConverterIssueType.DERIVED_ELEMENT_NOT_MODELED,
                        dataset_name,
                        f"Element source kind {source_kind!r} is not a warehouse table; Ossie's "
                        "OssieDataset.source is a physical location string and Ossie has no "
                        "first-class 'derived dataset' concept, so the full native source block "
                        "is carried in nonportable_extensions and `source` holds a marker only.",
                    )
                )

            fields: list[OssieField] = []
            field_sources = {
                _column_display_name(column): column.get("formula", "")
                for column in element.get("columns") or []
                if column.get("id")
            } if source_kind == "warehouse-table" else None
            for column in element.get("columns") or []:
                column_id = _require_id(column, "column", dataset_name, issues)
                if column_id is None:
                    continue
                formula = column.get("formula", "")
                field_name = _column_display_name(column)
                expression = build_expression(
                    formula, dataset_alias=element_name, field_sources=field_sources,
                    field_name=field_name,
                    source_alias=(source.get("path") or [None])[-1] if source_kind == "warehouse-table" else None,
                )
                if not any(d.dialect == OssieDialect.ANSI_SQL for d in expression.nonportable_dialects):
                    issues.append(
                        ConverterIssue(
                            ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE,
                            f"{dataset_name}.{field_name}",
                            f"Formula {formula!r} has no ANSI SQL equivalent; preserved as SIGMA-dialect text only.",
                        )
                    )

                datatype = None
                fmt = column.get("format") or {}
                fmt_kind = fmt.get("kind")
                ext_data: dict[str, Any] = {"id": column_id}
                if column.get("name"):
                    ext_data["explicit_name"] = True
                folder = _folder_for_column(element, column_id)
                if folder is not None:
                    ext_data["folder_id"] = folder["id"]
                if fmt:
                    # The format object carries display detail (formatString, prefix,
                    # currencySymbol, ...) that no Ossie field models, so it is always
                    # preserved whole, even when `kind` did yield a datatype.
                    ext_data["format"] = fmt
                    datatype = _FORMAT_TO_DATATYPE.get(fmt_kind)
                    if datatype is None:
                        datatype = "Opaque"
                        issues.append(
                            ConverterIssue(
                                ConverterIssueType.OPAQUE_DATATYPE,
                                f"{dataset_name}.{field_name}",
                                f"Sigma column format {fmt_kind!r} has no portable Ossie datatype.",
                            )
                        )
                native = _native_residue(column, _MAPPED_COLUMN_KEYS)
                if native:
                    ext_data["native"] = native

                fields.append(
                    OssieField(
                        name=field_name,
                        expression=expression,
                        description=column.get("description"),
                        datatype=datatype,
                        nonportable_extensions=[_vendor_ext(ext_data)],
                    )
                )

            dataset_ext: dict[str, Any] = {
                "id": element["id"],
                "page_id": page.get("id"),
                "page_name": page.get("name"),
            }
            if dataset_name != element_name:
                dataset_ext["imported_name"] = dataset_name
                if element.get("name"):
                    dataset_ext["original_name"] = element_name
            if source:
                dataset_ext["source"] = source
            native = _native_residue(element, _MAPPED_ELEMENT_KEYS)
            if native:
                dataset_ext["native"] = native
            if element.get("filters"):
                issues.append(
                    ConverterIssue(
                        ConverterIssueType.FILTER_NOT_MODELED,
                        dataset_name,
                        "Sigma element filters (`number-range`, `date-range`, `top-n`, `list`, "
                        "`text-match`, `hierarchy`) restrict which rows an element shows; Ossie "
                        "models the shape of a dataset, not a saved row restriction on it, so "
                        "they are preserved verbatim in nonportable_extensions only.",
                    )
                )

            index = index_by_id[element["id"]]
            raw_unique_keys = element.get("uniqueKeys") or []
            unique_keys: list[str] = []
            modeled_names = {field.name for field in fields}
            for key in raw_unique_keys:
                name, resolved = index.resolve(key)
                if not resolved or name not in modeled_names:
                    issues.append(
                        ConverterIssue(
                            ConverterIssueType.UNIQUE_KEY_COLUMN_UNRESOLVED,
                            dataset_name,
                            f"Could not resolve uniqueKeys entry {key!r} to a modeled Ossie field "
                            "name. The entire primary_key was omitted. The raw Sigma uniqueKeys "
                            "list is preserved in nonportable_extensions for round trips.",
                        )
                    )
                    continue
                unique_keys.append(name)
            if raw_unique_keys:
                if len(unique_keys) != len(raw_unique_keys):
                    # The resolved subset need not identify a row.
                    unique_keys.clear()
                # Preserved verbatim (including any entries that failed to resolve
                # above, and regardless of whether a resolved entry was a raw
                # warehouse column reference or a modeled column id) so Ossie -> Sigma
                # can restore the exact original list rather than re-deriving it from
                # the internal column ids that `unique_keys` resolves to.
                dataset_ext["unique_keys_raw"] = raw_unique_keys
                # Keep the imported projection separate from the editable list.
                # An unresolved composite key has an empty projection.
                dataset_ext["imported_primary_key"] = list(unique_keys)

            datasets.append(
                OssieDataset(
                    name=dataset_name,
                    source=source_str,
                    primary_key=unique_keys or None,
                    description=element.get("description"),
                    fields=fields or None,
                    nonportable_extensions=[_vendor_ext(dataset_ext)],
                )
            )

            for metric in element.get("metrics") or []:
                metric_id = _require_id(metric, "metric", dataset_name, issues)
                if metric_id is None:
                    continue
                formula = metric.get("formula", "")
                metric_name = metric.get("name") or metric_id
                try:
                    node = qualify(parse_formula(formula), dataset_name, element_name)
                    sql = to_ansi_sql(node, dataset_alias=None)
                except FormulaParseError:
                    sql = None

                dialect_exprs = [OssieDialectExpression(dialect=OssieDialect.SIGMA, expression=formula)]
                if sql is not None:
                    dialect_exprs.append(OssieDialectExpression(dialect=OssieDialect.ANSI_SQL, expression=sql))
                else:
                    issues.append(
                        ConverterIssue(
                            ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE,
                            f"{dataset_name}.{metric_name}",
                            f"Metric formula {formula!r} has no ANSI SQL equivalent.",
                        )
                    )

                metric_ext: dict[str, Any] = {"id": metric_id, "element_id": element["id"]}
                if metric.get("name"):
                    metric_ext["explicit_name"] = True
                if metric_counts[metric_name] > 1:
                    alias = _unique_alias(f"{dataset_name}_{metric_name}", reserved_names)
                    metric_ext["imported_name"] = alias
                    if metric.get("name"):
                        metric_ext["original_name"] = metric_name
                    clash = (
                        "Multiple metrics use this name."
                        if metric.get("name")
                        else "This unnamed metric's ID is also the name or ID of another metric."
                    )
                    issues.append(
                        ConverterIssue(
                            ConverterIssueType.METRIC_RENAMED,
                            f"{dataset_name}.{metric_name}",
                            f"{clash} Imported as '{alias}' at model scope.",
                        )
                    )
                    metric_name = alias
                native = _native_residue(metric, _MAPPED_METRIC_KEYS)
                if native:
                    metric_ext["native"] = native

                metrics.append(
                    OssieMetric(
                        name=metric_name,
                        expression=OssieExpression(nonportable_dialects=dialect_exprs),
                        description=metric.get("description"),
                        nonportable_extensions=[_vendor_ext(metric_ext)],
                    )
                )

            for rel in element.get("relationships") or []:
                rel_id = _require_id(rel, "relationship", dataset_name, issues)
                if rel_id is None:
                    continue
                native_cardinality = rel.get("relationshipType", "N:1")
                cardinalities = {"N:1": "ManyToOne", "1:N": "OneToMany", "1:1": "OneToOne"}
                if not isinstance(native_cardinality, str) or native_cardinality not in cardinalities:
                    issues.append(ConverterIssue(
                        ConverterIssueType.RELATIONSHIP_DROPPED,
                        rel.get("name") or rel_id,
                        f"Unsupported Sigma relationship cardinality {native_cardinality!r}; "
                        "no portable relationship was emitted.",
                    ))
                    continue
                target_id = rel.get("targetElementId")
                target_name = dataset_name_by_id.get(target_id, target_id)
                from_index = index_by_id[element["id"]]
                to_index = index_by_id.get(target_id)

                from_columns: list[str] = []
                to_columns: list[str] = []
                for key in rel.get("keys") or []:
                    source_col_id = key.get("sourceColumnId")
                    target_col_id = key.get("targetColumnId")
                    if not source_col_id or not target_col_id:
                        continue
                    from_col, from_resolved = from_index.resolve(source_col_id)
                    if to_index is not None:
                        to_col, to_resolved = to_index.resolve(target_col_id)
                    else:
                        to_col, to_resolved = target_col_id, False
                    from_columns.append(from_col)
                    to_columns.append(to_col)
                    if not (from_resolved and to_resolved):
                        issues.append(
                            ConverterIssue(
                                ConverterIssueType.RELATIONSHIP_COLUMN_UNRESOLVED,
                                rel.get("name") or rel_id,
                                "Could not resolve one or both join key columns to a modeled Ossie "
                                "field name; the raw Sigma column reference is preserved in "
                                "nonportable_extensions for exact round-trip reconstruction.",
                            )
                        )

                if not from_columns or not to_columns:
                    issues.append(
                        ConverterIssue(
                            ConverterIssueType.RELATIONSHIP_DROPPED,
                            rel.get("name") or rel_id,
                            "Relationship has no join keys and was dropped; Ossie relationships "
                            "require at least one pair of join columns.",
                        )
                    )
                    continue

                rel_ext: dict[str, Any] = {
                    "id": rel_id,
                    "element_id": element["id"],
                    "raw_keys": rel.get("keys"),
                    "imported_from": [dataset_name, list(from_columns)],
                    "imported_to": [target_name, list(to_columns)],
                }
                if rel.get("name"):
                    rel_ext["explicit_name"] = True
                if rel.get("description"):
                    rel_ext["description"] = rel["description"]
                native = _native_residue(rel, _MAPPED_RELATIONSHIP_KEYS)
                if native:
                    rel_ext["native"] = native

                relationships.append(
                    OssieRelationship(
                        name=rel.get("name") or rel_id,
                        **{"from": dataset_name},
                        to=target_name,
                        from_columns=from_columns,
                        to_columns=to_columns,
                        cardinality=cardinalities[native_cardinality] if "relationshipType" in rel else None,
                        nonportable_extensions=[_vendor_ext(rel_ext)],
                    )
                )

        relationships = _rename_duplicate_relationships(relationships, issues)

        model_ext: dict[str, Any] = {k: spec[k] for k in _MODEL_LEVEL_SPEC_KEYS if k in spec}
        native = _native_residue(spec, _MAPPED_MODEL_KEYS | frozenset(_MODEL_LEVEL_SPEC_KEYS))
        if native:
            model_ext["native"] = native
        if other_elements:
            model_ext["non_table_elements"] = [
                {"page_id": page.get("id"), "page_name": page.get("name"), "element": element}
                for page, element in other_elements
            ]
            for _, element in other_elements:
                issues.append(
                    ConverterIssue(
                        ConverterIssueType.UNSUPPORTED_ELEMENT_KIND,
                        element.get("name") or element.get("id") or "<unnamed>",
                        f"Sigma element kind {element.get('kind')!r} is not a table and has no "
                        "equivalent in the Ossie semantic model; preserved verbatim in "
                        "nonportable_extensions only. See LIMITATIONS.md.",
                    )
                )

        document = OssieSemanticModel(
            name=spec.get("name", "sigma_data_model"),
            description=spec.get("description"),
            datasets=datasets,
            relationships=relationships or None,
            metrics=metrics or None,
            nonportable_extensions=[_vendor_ext(model_ext)] if model_ext else None,
        )

        return ConverterResult(output=document, issues=issues)
