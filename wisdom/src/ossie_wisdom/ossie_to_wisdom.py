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

"""Converts an Ossie Document into a WisdomAI domain export (format 1.0).

The output mirrors the JSON produced by wisdom's ``exportDomain`` RPC so it
can be fed to ``importDomain``. Inverse of :mod:`ossie_wisdom.wisdom_to_ossie`:
model ``ai_context`` splits back into system instructions and knowledge items,
fields split back into columns and formulas, relationship direction is read as
many-to-one (with a WISDOM custom extension, or the ai_context notes of older
documents, restoring the other cardinalities), and metrics attach to the table
their expression references.

IDs are derived deterministically from element names, and connections are
per-dialect placeholders expected to be remapped when the domain is imported.
"""

import hashlib
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from ossie import (
    OssieAIContextObject,
    OssieNonportableExtension,
    OssieDataset,
    OssieDialect,
    OssieExpression,
    OssieRelationship,
    OssieSemanticModel,
    OssieVendor,
)
from ossie_wisdom.converter_issues import ConverterIssue, ConverterIssueType, ConverterResult
from ossie_wisdom.wisdom_to_ossie import (
    NOT_TABLE_NAMES,
    PROJECT_PATH,
    RELATIONSHIP_TYPE_NOTES,
    SOURCE_NAME,
    TABLE_KEYWORDS,
    WisdomToOssieConverter,
    changes_case,
    decode_extension_data,
    has_other_syntax,
    has_quoted_names,
    quote_bigquery_identifier,
)

_NOTE_RELATIONSHIP_TYPES = {note: relationship_type for relationship_type, note in RELATIONSHIP_TYPE_NOTES.items()}

_RELATIONSHIP_TYPES = {"MANY_TO_ONE", *RELATIONSHIP_TYPE_NOTES}

_WISDOM_DIALECT = {
    OssieDialect.SNOWFLAKE: "snowflake",
    OssieDialect.DATABRICKS: "databricks",
    OssieDialect.BIGQUERY: "bigquery",
    OssieDialect.ANSI_SQL: "ansi",
}


def _stable_id(prefix: str, value: str) -> str:
    # usedforsecurity=False: IDs only, and required for FIPS-enabled OpenSSL builds.
    return f"{prefix}_{hashlib.md5(value.encode('utf-8'), usedforsecurity=False).hexdigest()}"


class UnsupportedSourceError(ValueError):
    """A dataset source cannot be represented in a Wisdom export."""


class OssieToWisdomConverter:
    """Converts an Ossie Document into a wisdom domain export dict."""

    def convert(self, document: OssieSemanticModel, exported_at: Optional[str] = None) -> ConverterResult[dict]:
        issues: List[ConverterIssue] = []

        model = document
        domain_uuid = _stable_id("ET_DOMAIN", model.name)
        zsheet_refs = {
            dataset.name: {"uuid": _stable_id("ET_ZSHEET", dataset.name), "name": dataset.name, "version": "1"}
            for dataset in model.datasets
        }
        consumed_extensions: set[int] = set()
        relationships = self._convert_relationships(model, zsheet_refs, consumed_extensions, issues)
        self._report_custom_extensions(model, consumed_extensions, issues)

        dataset_dialects = {dataset.name: self._infer_dataset_dialect(dataset) for dataset in model.datasets}
        measures_by_dataset = self._assign_metrics(model, dataset_dialects, issues)

        tables = []
        table_metadata = []
        for dataset in model.datasets:
            zsheet = self._convert_dataset(
                dataset, zsheet_refs, dataset_dialects[dataset.name], measures_by_dataset.get(dataset.name, []), issues
            )
            tables.append({"zsheet_uuid": zsheet_refs[dataset.name]["uuid"], "zsheet_json": zsheet})
            location = zsheet["location"]
            table_metadata.append(
                {
                    "zsheet_uuid": zsheet_refs[dataset.name]["uuid"],
                    "connection_id": location["connectionId"],
                    "database": location["database"],
                    "schema": location["schema"],
                    "table_name": location["dbTable"],
                }
            )

        instructions, knowledge = self._split_ai_context(model, issues)
        domain_zsheet: dict = {
            "ref": {"uuid": domain_uuid, "name": model.name, "version": "1"},
            "zsheetType": "DOMAIN",
            "relationshipGraph": {
                "zsheets": list(zsheet_refs.values()),
                "relationships": relationships,
            },
        }
        if model.description:
            domain_zsheet["description"] = model.description
        if instructions:
            domain_zsheet["domainSystemInstructions"] = instructions
        if knowledge:
            domain_zsheet["knowledge"] = knowledge

        connections = [
            {"connection_id": f"et-connection-{dialect}", "dialect": dialect, "name": dialect}
            for dialect in sorted({_WISDOM_DIALECT[d] for d in dataset_dialects.values()})
        ]

        export = {
            "version": "1.0",
            "export_metadata": {
                "exported_at": exported_at or datetime.now(timezone.utc).isoformat(),
                "source_domain_id": domain_uuid,
                "domain_name": model.name,
            },
            "domain": {"zsheet_json": domain_zsheet},
            "tables": tables,
            "connections": connections,
            "reviewed_queries": {"ref": None, "items_json": "{}"},
            "synonym_sets": {"ref": None, "items_json": "{}"},
            "table_metadata": table_metadata,
            "recommended_questions": [],
        }
        return ConverterResult(output=export, issues=issues)

    def _report_custom_extensions(
        self, model: OssieSemanticModel, consumed: set[int], issues: List[ConverterIssue]
    ) -> None:
        elements = [(model.name, model.nonportable_extensions)]
        for dataset in model.datasets:
            elements.append((dataset.name, dataset.nonportable_extensions))
            for field in dataset.fields or []:
                elements.append((f"{dataset.name}.{field.name}", field.nonportable_extensions))
        for relationship in model.relationships or []:
            elements.append((relationship.name, relationship.nonportable_extensions))
        for metric in model.metrics or []:
            elements.append((metric.name, metric.nonportable_extensions))
        for name, extensions in elements:
            # Entries _convert_relationships used or already reported (keyed by id) are skipped.
            if any(id(extension) not in consumed for extension in extensions or []):
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.CUSTOM_EXTENSION_DROPPED, element_name=name)
                )

    def _infer_dataset_dialect(self, dataset: OssieDataset) -> OssieDialect:
        for field in dataset.fields or []:
            for entry in field.expression.nonportable_dialects or []:
                if entry.dialect in (OssieDialect.SNOWFLAKE, OssieDialect.DATABRICKS, OssieDialect.BIGQUERY):
                    return entry.dialect
        return OssieDialect.ANSI_SQL

    def _split_ai_context(self, model: OssieSemanticModel, issues: List[ConverterIssue]) -> Tuple[str, List[dict]]:
        ai_context = model.ai_context
        if ai_context is None:
            return "", []
        if isinstance(ai_context, OssieAIContextObject):
            if ai_context.synonyms or ai_context.examples:
                issues.append(ConverterIssue(issue_type=ConverterIssueType.AI_CONTEXT_DROPPED, element_name=model.name))
            text = ai_context.instructions or ""
        else:
            text = ai_context

        instruction_lines: List[str] = []
        contents: List[str] = []
        current: Optional[str] = None
        for line in text.split("\n"):
            if line.startswith("- "):
                if current is not None:
                    contents.append(current)
                current = line[2:]
            elif current is not None:
                current += "\n" + line
            else:
                instruction_lines.append(line)
        if current is not None:
            contents.append(current)

        knowledge = [
            {"name": content, "content": content, "id": _stable_id("ET_UNSTRUCTURED_KNOWLEDGE", content)}
            for content in contents
            if content.strip()
        ]
        return "\n".join(instruction_lines).strip(), knowledge

    def _convert_dataset(
        self,
        dataset: OssieDataset,
        zsheet_refs: Dict[str, dict],
        dialect: OssieDialect,
        measures: List[dict],
        issues: List[ConverterIssue],
    ) -> dict:
        ref = zsheet_refs[dataset.name]
        ref_lite = {"uuid": ref["uuid"], "name": ref["name"]}
        if not isinstance(dataset.source, str):
            raise UnsupportedSourceError(f"Dataset {dataset.name!r} requires a source string for Wisdom export")
        # Without fields, nothing shows which quotes the database uses, so they stay in the location.
        source_dialect = dialect if dataset.fields else None
        database, schema, table = self._split_source(dataset.source, source_dialect)
        if WisdomToOssieConverter().join_source([database, schema, table], source_dialect) != dataset.source:
            issues.append(
                ConverterIssue(issue_type=ConverterIssueType.SOURCE_NOT_PRESERVED, element_name=dataset.name)
            )

        columns: List[dict] = []
        formulas: List[dict] = []
        for field in dataset.fields or []:
            if not self._has_dialects(field.expression, f"{dataset.name}.{field.name}", issues):
                continue
            expression = self._pick_expression(field.expression, dialect, f"{dataset.name}.{field.name}", issues)
            if field.ai_context is not None:
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.AI_CONTEXT_DROPPED, element_name=f"{dataset.name}.{field.name}"
                    )
                )
            properties: dict = {}
            if field.label:
                properties["displayName"] = field.label
            if field.dimension and field.dimension.is_time:
                properties["dataType"] = "TIMESTAMP"
            if self._is_bare_column(expression, field.name) or (
                dialect == OssieDialect.BIGQUERY and expression == quote_bigquery_identifier(field.name)
            ):
                column: dict = {"name": field.name}
                if field.description:
                    column["description"] = field.description
                if properties:
                    column["properties"] = properties
                column["location"] = {"name": field.name, "zsheetRef": ref_lite}
                columns.append(column)
            else:
                formula: dict = {"name": field.name, "expression": expression}
                if field.description:
                    formula["description"] = field.description
                if properties:
                    formula["properties"] = properties
                formula["location"] = {"name": field.name, "zsheetRef": ref_lite}
                formula["id"] = _stable_id("FORMULA", f"{dataset.name}.{field.name}")
                formulas.append(formula)

        zsheet: dict = {
            "ref": ref,
            "location": {
                "database": database,
                "schema": schema,
                "dbTable": table,
                "connectionId": f"et-connection-{_WISDOM_DIALECT[dialect]}",
            },
            "source": {"alias": dataset.name, "zsheet": ref_lite},
            "columns": columns,
        }
        if dataset.description:
            zsheet["description"] = dataset.description
        if formulas:
            zsheet["formulas"] = formulas
        if measures:
            zsheet["measures"] = measures
        if dataset.primary_key:
            zsheet["primaryKey"] = {"columns": list(dataset.primary_key)}
        if dataset.unique_keys:
            issues.append(ConverterIssue(issue_type=ConverterIssueType.UNIQUE_KEYS_DROPPED, element_name=dataset.name))
        if dataset.ai_context is not None:
            content = self._ai_context_text(dataset.ai_context, dataset.name, issues)
            if content:
                zsheet["knowledge"] = [
                    {"name": content, "content": content, "id": _stable_id("ET_UNSTRUCTURED_KNOWLEDGE", content)}
                ]
        return zsheet

    def _ai_context_text(self, ai_context, element_name: str, issues: List[ConverterIssue]) -> str:
        if isinstance(ai_context, OssieAIContextObject):
            if ai_context.synonyms or ai_context.examples:
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.AI_CONTEXT_DROPPED, element_name=element_name)
                )
            return ai_context.instructions or ""
        return ai_context

    def _split_source(self, source: str, dialect: Optional[OssieDialect]) -> Tuple[str, str, str]:
        parts = source.split(".")
        if dialect and has_quoted_names(source, dialect) and not has_other_syntax(source, dialect):
            names = [
                name[1:-1].replace(name[-1] * 2, name[-1]) if name[0] in '"`[' else name
                for name in SOURCE_NAME.findall(source)
            ]
            path = ".".join(names)
            # Where the import could not put needed quotes back, they stay in the location as before:
            # around a name that contains quotes itself or looks like part of a query, or that needs
            # them for its case or as a keyword, and with ANSI_SQL, which also stands for portable
            # expressions, backticks and "my-db".s.t.
            portable = dialect == OssieDialect.ANSI_SQL and ("`" in source or PROJECT_PATH.fullmatch(path))
            unclear = has_quoted_names(path, dialect) or NOT_TABLE_NAMES.match(path) or has_other_syntax(path, dialect)
            if not (portable or unclear):
                parts = SOURCE_NAME.findall(source) if self._loses_needed_quotes(source, names, dialect) else names
            if dialect == OssieDialect.BIGQUERY:
                # A dot separates names there even inside backticks: `project.dataset.table`.
                parts = ".".join(parts).split(".")
        if len(parts) >= 3:
            return parts[0], parts[1], ".".join(parts[2:])
        if len(parts) == 2:
            return "", parts[0], parts[1]
        return "", "", parts[0]

    def _loses_needed_quotes(self, source: str, names: List[str], dialect: OssieDialect) -> bool:
        """Whether a name needs quotes for its case or as a keyword, and the import would not add them."""
        if dialect not in (OssieDialect.ANSI_SQL, OssieDialect.SNOWFLAKE):
            return False
        returned = SOURCE_NAME.findall(WisdomToOssieConverter().join_source(names, dialect))
        for original, name, after in zip(SOURCE_NAME.findall(source), names, returned):
            if original != name and after == name:
                # Brackets are from SQL Server, which does not change the case.
                changed = changes_case(name, dialect) and original[0] != "["
                if changed or name.upper() in TABLE_KEYWORDS[dialect]:
                    return True
        return False

    def _has_dialects(self, expression: OssieExpression, element_name: str, issues: List[ConverterIssue]) -> bool:
        if expression.sql is not None or expression.nonportable_dialects:
            return True
        issues.append(
            ConverterIssue(issue_type=ConverterIssueType.MISSING_DIALECT_EXPRESSION, element_name=element_name)
        )
        return False

    def _pick_expression(
        self, expression: OssieExpression, dialect: OssieDialect, element_name: str, issues: List[ConverterIssue]
    ) -> str:
        by_dialect = {entry.dialect: entry.expression for entry in expression.nonportable_dialects or []}
        if dialect in by_dialect:
            return by_dialect[dialect]
        if OssieDialect.ANSI_SQL in by_dialect:
            return by_dialect[OssieDialect.ANSI_SQL]
        # The top-level `sql` is OSSIE_SQL_2026, which is ANSI-SQL-compatible; it is the
        # ANSI_SQL-equivalent fallback. An OSSIE_SQL_2026 entry is opaque (apache/ossie#868).
        if expression.sql is not None:
            return expression.sql
        issues.append(
            ConverterIssue(issue_type=ConverterIssueType.MISSING_DIALECT_EXPRESSION, element_name=element_name)
        )
        return expression.nonportable_dialects[0].expression

    def _is_bare_column(self, expression: str, name: str) -> bool:
        return expression in (
            name,
            '"' + name.replace('"', '""') + '"',
            "`" + name.replace("`", "``") + "`",
        )

    def _assign_metrics(
        self, model: OssieSemanticModel, dataset_dialects: Dict[str, OssieDialect], issues: List[ConverterIssue]
    ) -> Dict[str, List[dict]]:
        measures: Dict[str, List[dict]] = {}
        dataset_names = [dataset.name for dataset in model.datasets]
        for metric in model.metrics or []:
            if metric.ai_context is not None:
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.AI_CONTEXT_DROPPED, element_name=metric.name)
                )
            if not self._has_dialects(metric.expression, metric.name, issues):
                continue
            # Attach to a dataset first so the expression can be picked in that dataset's dialect.
            texts = [entry.expression for entry in metric.expression.nonportable_dialects or []]
            reference_text = " ".join([metric.expression.sql or "", *texts])
            dataset_name = self._find_referenced_dataset(reference_text, dataset_names)
            if dataset_name is None:
                dataset_name = dataset_names[0]
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.METRIC_TABLE_UNRESOLVED, element_name=metric.name)
                )
            expression = self._pick_expression(
                metric.expression, dataset_dialects[dataset_name], metric.name, issues
            )
            ref = {"uuid": _stable_id("ET_ZSHEET", dataset_name), "name": dataset_name}
            measure: dict = {"name": metric.name, "expression": expression}
            if metric.description:
                measure["description"] = metric.description
            measure["location"] = {"name": metric.name, "zsheetRef": ref}
            measure["id"] = _stable_id("MEASURE", f"{dataset_name}.{metric.name}")
            measures.setdefault(dataset_name, []).append(measure)
        return measures

    def _find_referenced_dataset(self, expression: str, dataset_names: List[str]) -> Optional[str]:
        best: Optional[str] = None
        best_position = len(expression) + 1
        for name in dataset_names:
            pattern = re.compile(r'(?<![A-Za-z0-9_"`])["`]?' + re.escape(name) + r'["`]?\s*\.')
            match = pattern.search(expression)
            if match and match.start() < best_position:
                best = name
                best_position = match.start()
        return best

    def _convert_relationships(
        self,
        model: OssieSemanticModel,
        zsheet_refs: Dict[str, dict],
        consumed: set[int],
        issues: List[ConverterIssue],
    ) -> List[dict]:
        edges = []
        for relationship in model.relationships or []:
            left = relationship.from_dataset
            right = relationship.to
            if left not in zsheet_refs or right not in zsheet_refs:
                issues.append(
                    ConverterIssue(
                        issue_type=ConverterIssueType.RELATIONSHIP_DROPPED, element_name=relationship.name
                    )
                )
                continue
            relationship_type = None
            extension = self._wisdom_extension(relationship)
            if extension is not None:
                relationship_type = self._stored_relationship_type(extension, relationship)
                if relationship_type is not None:
                    consumed.add(id(extension))
            if relationship_type is None and isinstance(relationship.ai_context, str):
                # Fall back to the note for documents written before the WISDOM extension,
                # and for entries that are stale or unreadable. An entry the note replaces
                # stays unconsumed, so it is reported as dropped.
                relationship_type = _NOTE_RELATIONSHIP_TYPES.get(relationship.ai_context.strip())
            if relationship_type is None:
                if extension is not None:
                    # Reported once, as unresolved, rather than also as dropped.
                    consumed.add(id(extension))
                    issues.append(
                        ConverterIssue(
                            issue_type=ConverterIssueType.RELATIONSHIP_TYPE_UNRESOLVED,
                            element_name=relationship.name,
                        )
                    )
                relationship_type = "MANY_TO_ONE"
            # A note that states the exported type is carried by relationshipType; anything else is lost.
            if relationship.ai_context is not None and (
                not isinstance(relationship.ai_context, str)
                or _NOTE_RELATIONSHIP_TYPES.get(relationship.ai_context.strip()) != relationship_type
            ):
                issues.append(
                    ConverterIssue(issue_type=ConverterIssueType.AI_CONTEXT_DROPPED, element_name=relationship.name)
                )

            left_columns, right_columns = relationship.from_columns, relationship.to_columns
            if relationship_type == "ONE_TO_MANY":
                # The forward path swapped sides to put the many side in `from`; swap back.
                # left_ref, right_ref and the join conditions below must be built after this.
                left, right = right, left
                left_columns, right_columns = right_columns, left_columns

            left_ref = {"uuid": zsheet_refs[left]["uuid"], "name": left}
            right_ref = {"uuid": zsheet_refs[right]["uuid"], "name": right}
            conditions = [
                {
                    "leftColumn": {"name": left_column, "zsheetRef": left_ref},
                    "rightColumn": {"name": right_column, "zsheetRef": right_ref},
                }
                for left_column, right_column in zip(left_columns, right_columns)
            ]
            properties: dict = {"relationshipType": relationship_type}
            if len(conditions) == 1:
                properties["joinCondition"] = conditions[0]
            else:
                properties["compoundJoinCondition"] = {
                    "nestedCondition": {
                        "logicalOperator": "AND",
                        "conditions": [{"simpleCondition": condition} for condition in conditions],
                    }
                }
            edges.append(
                {
                    "properties": properties,
                    "leftDataSource": {"zsheet": left_ref},
                    "rightDataSource": {"zsheet": right_ref},
                }
            )
        return edges

    def _wisdom_extension(self, relationship: OssieRelationship) -> OssieNonportableExtension | None:
        for extension in relationship.nonportable_extensions or []:
            if extension.vendor_name == OssieVendor.WISDOM.value:
                return extension
        return None

    def _stored_relationship_type(
        self, extension: OssieNonportableExtension, relationship: OssieRelationship
    ) -> str | None:
        """Returns the type to export for the relationship as it stands, or None when the entry is
        malformed or stale."""
        data = decode_extension_data(extension.data)
        if data is None:
            return None
        relationship_type = data.get("relationshipType")
        if not isinstance(relationship_type, str) or relationship_type not in _RELATIONSHIP_TYPES:
            return None
        endpoints = [relationship.from_dataset, relationship.to]
        if data.get("normalizedEndpoints") == endpoints:
            return relationship_type
        if data.get("normalizedEndpoints") == endpoints[::-1]:
            # from/to were reversed after import. ONE_TO_ONE and MANY_TO_MANY are symmetric. A reversed
            # ONE_TO_MANY now has its many side in `from`, so it is exported as MANY_TO_ONE in the new
            # direction rather than swapped back.
            return "MANY_TO_ONE" if relationship_type == "ONE_TO_MANY" else relationship_type
        # An endpoint moved to another dataset, so the stored type may no longer apply.
        return None
