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

"""Results, warnings, and the error type of the converter."""

from dataclasses import dataclass, field
from enum import StrEnum


class ConversionError(Exception):
    """The input cannot be converted at all."""


class WarningCode(StrEnum):
    """Why a part of the model was changed, left out, or needs attention."""

    NONPORTABLE_EXTENSION_IGNORED = "NONPORTABLE_EXTENSION_IGNORED"
    ANSI_SQL_READ_AS_OSSIE = "ANSI_SQL_READ_AS_OSSIE"
    NO_EXPRESSION = "NO_EXPRESSION"
    NOT_TRANSLATED = "NOT_TRANSLATED"
    UNSUPPORTED_REFERENCE = "UNSUPPORTED_REFERENCE"
    UNSUPPORTED_METRIC = "UNSUPPORTED_METRIC"
    METRIC_UNDEFINED_BY_SPEC = "METRIC_UNDEFINED_BY_SPEC"
    DEPENDENCY_OMITTED = "DEPENDENCY_OMITTED"
    SOURCE_UNSUPPORTED = "SOURCE_UNSUPPORTED"
    DATASET_OMITTED = "DATASET_OMITTED"
    KEY_DROPPED = "KEY_DROPPED"
    RELATIONSHIP_OMITTED = "RELATIONSHIP_OMITTED"
    NAME_SUFFIXED = "NAME_SUFFIXED"
    WINDOW_NOT_IN_MAIN_VIEW = "WINDOW_NOT_IN_MAIN_VIEW"


@dataclass(frozen=True)
class ConversionWarning:
    code: WarningCode
    path: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] at {self.path}: {self.message}"


@dataclass
class Result:
    """The DDL script, and what the conversion changed or left out."""

    sql: str
    warnings: list[ConversionWarning] = field(default_factory=list)
