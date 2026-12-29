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

from dataclasses import dataclass

from ossie import (
    OssieAIContext,
    OssieCardinality,
    OssieDataset,
    OssieDataType,
    OssieDialect,
    OssieDialectExpression,
    OssieDimension,
    OssieExpression,
    OssieField,
    OssieFieldExtendedMetadata,
    OssieMetric,
    OssieMetricExtendedMetadata,
    OssieNonportableExtension,
    OssieRelationship,
    OssieSemanticModel,
    OssieSource,
)


@dataclass
class Quick:
    """Test declarations done quick™."""

    @staticmethod
    def dialect(name: str) -> OssieDialect:
        return OssieDialect(name)

    @staticmethod
    def datatype(name: str) -> OssieDataType:
        return OssieDataType(name)

    @staticmethod
    def dialect_expression(dialect: str, sql: str) -> OssieDialectExpression:
        return OssieDialectExpression(
            dialect=dialect,
            expression=sql,
        )

    @staticmethod
    def expression(dialects: list[tuple[str, str]] | str) -> OssieExpression:
        """Use plain SQL for portable examples, pairs for tagged examples."""
        if isinstance(dialects, str):
            return OssieExpression(sql=dialects)
        return OssieExpression(
            nonportable_dialects=[
                Quick.dialect_expression(dialect, sql) for dialect, sql in dialects
            ],
        )

    # TODO: add datatype
    @staticmethod
    def field(
        name: str,
        datatype: str | None,
        expression: list[tuple[str, str]] | str,
        *,
        description: str | None = None,
        label: str | None = None,
        display_name: str | None = None,
        dimension: OssieDimension | None = None,
        extended_metadata: OssieFieldExtendedMetadata | None = None,
        ai_context: OssieAIContext | None = None,
        nonportable_extensions: list[OssieNonportableExtension] | None = None,
    ) -> OssieField:
        return OssieField(
            name=name,
            datatype=Quick.datatype(datatype) if datatype else None,
            expression=Quick.expression(expression),
            dimension=dimension,
            label=label,
            display_name=display_name,
            description=description,
            extended_metadata=extended_metadata,
            ai_context=ai_context,
            nonportable_extensions=nonportable_extensions,
        )

    @staticmethod
    def dataset(
        name: str,
        source: OssieSource,
        fields: list[tuple[str, str, list[tuple[str, str]] | str]],
        *,
        metrics: list[OssieMetric] | None = None,
        description: str | None = None,
        primary_key: list[str] | None = None,
        unique_keys: list[list[str]] | None = None,
        ai_context: OssieAIContext | None = None,
        nonportable_extensions: list[OssieNonportableExtension] | None = None,
    ) -> OssieDataset:
        return OssieDataset(
            name=name,
            source=source,
            metrics=metrics,
            fields=[
                Quick.field(name, datatype, expression)
                for name, datatype, expression in fields
            ],
            description=description,
            primary_key=primary_key,
            unique_keys=unique_keys,
            ai_context=ai_context,
            nonportable_extensions=nonportable_extensions,
        )

    @staticmethod
    def metric(
        name: str,
        datatype: str | None,
        expression: list[tuple[str, str]] | str,
        *,
        description: str | None = None,
        display_name: str | None = None,
        extended_metadata: OssieMetricExtendedMetadata | None = None,
        ai_context: OssieAIContext | None = None,
        nonportable_extensions: list[OssieNonportableExtension] | None = None,
    ) -> OssieMetric:
        return OssieMetric(
            name=name,
            datatype=Quick.datatype(datatype) if datatype else None,
            expression=Quick.expression(expression),
            display_name=display_name,
            description=description,
            extended_metadata=extended_metadata,
            ai_context=ai_context,
            nonportable_extensions=nonportable_extensions,
        )

    @staticmethod
    def relationship(
        name: str,
        from_dataset: str,
        to_dataset: str,
        from_columns: list[str],
        to_columns: list[str],
        *,
        cardinality: OssieCardinality | None = None,
        ai_context: OssieAIContext | None = None,
        nonportable_extensions: list[OssieNonportableExtension] | None = None,
    ) -> OssieRelationship:
        return OssieRelationship(
            name=name,
            from_dataset=from_dataset,
            to=to_dataset,
            from_columns=from_columns,
            to_columns=to_columns,
            cardinality=cardinality,
            ai_context=ai_context,
            nonportable_extensions=nonportable_extensions,
        )

    @staticmethod
    def semantic_model(
        name: str,
        datasets: list[OssieDataset],
        metrics: list[OssieMetric],
        relationships: list[OssieRelationship],
        *,
        description: str | None = None,
        ai_context: OssieAIContext | None = None,
        nonportable_extensions: list[OssieNonportableExtension] | None = None,
    ) -> OssieSemanticModel:
        return OssieSemanticModel(
            name=name,
            datasets=datasets,
            metrics=metrics,
            relationships=relationships,
            description=description,
            ai_context=ai_context,
            nonportable_extensions=nonportable_extensions,
        )
