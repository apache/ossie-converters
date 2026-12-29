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
from enum import Enum
from typing import Generic, List, TypeVar


class ConverterIssueType(Enum):
    """Identifies the kind of information loss that occurred during conversion."""

    CONVERSION_METRIC_DROPPED = "CONVERSION_METRIC_DROPPED"
    PRIVATE_METRIC_DROPPED = "PRIVATE_METRIC_DROPPED"
    DUPLICATE_PRIMARY_ENTITY_DIMENSION = "DUPLICATE_PRIMARY_ENTITY_DIMENSION"
    MISSING_PRIMARY_ENTITY = "MISSING_PRIMARY_ENTITY"
    MISSING_RELATIONSHIP_ENTITY = "MISSING_RELATIONSHIP_ENTITY"
    NATURAL_ENTITY_DROPPED = "NATURAL_ENTITY_DROPPED"
    CUMULATIVE_SEMANTICS_LOSS = "CUMULATIVE_SEMANTICS_LOSS"
    TIMESPINE_SEMANTICS_LOSS = "TIMESPINE_SEMANTICS_LOSS"
    FOREIGN_ENTITY_RELATIONSHIP_LOSS = "FOREIGN_ENTITY_RELATIONSHIP_LOSS"
    NON_PORTABLE_METRIC_SEMANTICS = "NON_PORTABLE_METRIC_SEMANTICS"
    COMPOSITE_RELATIONSHIP_LOSS = "COMPOSITE_RELATIONSHIP_LOSS"
    ROW_COUNT_METRIC_DROPPED = "ROW_COUNT_METRIC_DROPPED"
    AMBIGUOUS_REFERENCE_METRIC_DROPPED = "AMBIGUOUS_REFERENCE_METRIC_DROPPED"
    CONSTANT_METRIC_SEMANTIC_MODEL_LOSS = "CONSTANT_METRIC_SEMANTIC_MODEL_LOSS"
    RELATIONSHIP_CARDINALITY_CHANGED = "RELATIONSHIP_CARDINALITY_CHANGED"
    RELATIONSHIP_ENTITY_MISMATCH = "RELATIONSHIP_ENTITY_MISMATCH"
    UNSUPPORTED_FIELD_EXPRESSION = "UNSUPPORTED_FIELD_EXPRESSION"
    UNSUPPORTED_METRIC_EXPRESSION = "UNSUPPORTED_METRIC_EXPRESSION"
    INVALID_DBT_CUSTOM_EXTENSION = "INVALID_DBT_CUSTOM_EXTENSION"
    DUPLICATE_DBT_CUSTOM_EXTENSION = "DUPLICATE_DBT_CUSTOM_EXTENSION"
    IMPLICIT_ENTITY_RELATIONSHIP = "IMPLICIT_ENTITY_RELATIONSHIP"
    TIME_SPINE_LOSS = "TIME_SPINE_LOSS"
    AGG_TIME_DIMENSION_LOSS = "AGG_TIME_DIMENSION_LOSS"
    FILTER_DIMENSION_NAME_CONFLICT = "FILTER_DIMENSION_NAME_CONFLICT"
    FILTER_GROUP_SEMANTICS_LOSS = "FILTER_GROUP_SEMANTICS_LOSS"


@dataclass(frozen=True)
class ConverterIssue:
    """Records a single instance of information loss during conversion."""

    issue_type: ConverterIssueType
    element_name: str


T = TypeVar("T")


@dataclass(frozen=True)
class ConverterResult(Generic[T]):
    """Return value of a converter's convert() method, pairing the output with any conversion issues."""

    output: T
    issues: List[ConverterIssue]
