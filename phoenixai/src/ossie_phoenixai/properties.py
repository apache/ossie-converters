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

"""How the converter handles each property that the Ossie schema allows (P3 of RULES.md).

Every property of the pinned schema, named `<object>.<property>` (`model` for the document root,
otherwise the schema's definition name; `*` for the additional properties an object allows), is
one of:

* MAPPED: it has a counterpart in the output, named in `where`;
* WARNED: it is ignored, and a warning says so;
* STRUCTURAL: it holds or selects other properties, which are themselves in the table.

`rule` is the RULES.md rule that says how. `tests/test_properties.py` compares the table with the
schema, so a property the schema adds, or one this table names and the schema no longer has,
fails a test.
"""

from typing import NamedTuple

MAPPED, WARNED, STRUCTURAL = "mapped", "warned", "structural"


class Handling(NamedTuple):
    kind: str
    rule: str
    where: str


_DESCRIPTION = "a description line of the view, dimension or metric"
_EXTENSIONS = Handling(WARNED, "desc.extensions-warned", "NONPORTABLE_EXTENSION_IGNORED")

PROPERTIES: dict[str, Handling] = {
    "model.version": Handling(STRUCTURAL, "deps.invalid-document", "checked by the validator"),
    "model.name": Handling(MAPPED, "conv.view-names", "the view names and `ossie.model`"),
    "model.description": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "model.ai_context": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "model.datasets": Handling(STRUCTURAL, "base.own-source", "one base Semantic View each"),
    "model.relationships": Handling(STRUCTURAL, "rel.foreign-reference", "entities and joins"),
    "model.metrics": Handling(STRUCTURAL, "combine.placement", "metrics"),
    "model.nonportable_extensions": _EXTENSIONS,
    "Dataset.name": Handling(MAPPED, "conv.view-names", "the view name and `ossie.dataset`"),
    "Dataset.source": Handling(MAPPED, "source.table", "the relation the view reads"),
    "Dataset.primary_key": Handling(MAPPED, "keys.primary", "the PRIMARY entity and the grain"),
    "Dataset.unique_keys": Handling(MAPPED, "keys.unique", "UNIQUE entities"),
    "Dataset.description": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Dataset.ai_context": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Dataset.fields": Handling(STRUCTURAL, "base.fields", "dimensions"),
    "Dataset.metrics": Handling(STRUCTURAL, "agg.home-base-view", "metrics"),
    "Dataset.nonportable_extensions": _EXTENSIONS,
    "Field.name": Handling(
        MAPPED, "desc.ossie-name", "the dimension name, or an `ossie.name` line when renamed"
    ),
    "Field.expression": Handling(MAPPED, "base.fields", "the dimension expression"),
    "Field.dimension": Handling(STRUCTURAL, "desc.properties", "holds is_time"),
    "Field.label": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Field.display_name": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Field.description": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Field.datatype": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Field.ai_context": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Field.extended_metadata": Handling(STRUCTURAL, "desc.properties", "holds its properties"),
    "Field.nonportable_extensions": _EXTENSIONS,
    "Dimension.is_time": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "FieldExtendedMetadata.default_aggregation": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "FieldExtendedMetadata.default_time_granularity": Handling(
        MAPPED, "desc.properties", _DESCRIPTION
    ),
    "FieldExtendedMetadata.hidden": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "FieldExtendedMetadata.group_labels": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Metric.name": Handling(
        MAPPED, "desc.ossie-name", "the metric name, or an `ossie.name` line when renamed"
    ),
    "Metric.expression": Handling(MAPPED, "combine.placement", "the metric expression"),
    "Metric.display_name": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Metric.description": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Metric.datatype": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Metric.ai_context": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Metric.extended_metadata": Handling(STRUCTURAL, "desc.properties", "holds its properties"),
    "Metric.nonportable_extensions": _EXTENSIONS,
    "MetricExtendedMetadata.desired_direction": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "MetricExtendedMetadata.hidden": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "MetricExtendedMetadata.group_labels": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Relationship.name": Handling(
        MAPPED, "desc.properties", "the `[relationship ...]` line of the main Semantic View"
    ),
    "Relationship.from": Handling(MAPPED, "rel.foreign-reference", "the entity and the join"),
    "Relationship.to": Handling(MAPPED, "rel.foreign-reference", "the entity and the join"),
    "Relationship.from_columns": Handling(
        MAPPED, "rel.foreign-reference", "the entity and the join"
    ),
    "Relationship.to_columns": Handling(MAPPED, "rel.foreign-reference", "the entity and the join"),
    "Relationship.cardinality": Handling(
        MAPPED, "rel.cardinality", "the entity's direction, and a description line"
    ),
    "Relationship.ai_context": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "Relationship.nonportable_extensions": _EXTENSIONS,
    "Expression.sql": Handling(MAPPED, "expr.source-order", "the translated expression"),
    "Expression.nonportable_dialects": Handling(
        STRUCTURAL, "expr.source-order", "holds the dialect entries"
    ),
    # One entry is the expression written; the others spell the same expression in another
    # dialect, so they add no meaning that the output lacks.
    "DialectExpression.dialect": Handling(
        STRUCTURAL, "expr.source-order", "selects the entry to write"
    ),
    "DialectExpression.expression": Handling(
        MAPPED, "expr.source-order", "the expression, when its entry is selected"
    ),
    "NonportableExtension.vendor_name": Handling(
        STRUCTURAL, "desc.extensions-warned", "named in the warning"
    ),
    "NonportableExtension.data": Handling(
        STRUCTURAL, "desc.extensions-warned", "part of the extension the warning reports"
    ),
    "AIContext.instructions": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "AIContext.synonyms": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "AIContext.examples": Handling(MAPPED, "desc.properties", _DESCRIPTION),
    "AIContext.*": Handling(MAPPED, "desc.properties", _DESCRIPTION),
}
