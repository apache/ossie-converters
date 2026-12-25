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

"""Structured conversion issues (data, not only stderr text)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class IssueType(Enum):
    """What could not be carried across, or only partially."""

    METRIC_NOT_CONVERTIBLE = "METRIC_NOT_CONVERTIBLE"
    MEASURE_NOT_CONVERTIBLE = "MEASURE_NOT_CONVERTIBLE"
    ENTITY_SKIPPED = "ENTITY_SKIPPED"
    PARTIAL_MAPPING = "PARTIAL_MAPPING"


@dataclass(frozen=True)
class ConverterIssue:
    """One named element that did not fully convert."""

    issue_type: IssueType
    element_name: str
    detail: str = ""

    def __str__(self) -> str:
        suffix = f": {self.detail}" if self.detail else ""
        return f"[{self.issue_type.value}] {self.element_name}{suffix}"


@dataclass
class IssueLog:
    """Accumulates issues for a single conversion run."""

    issues: list[ConverterIssue] = field(default_factory=list)

    def add(
        self,
        issue_type: IssueType,
        element_name: str,
        detail: str = "",
    ) -> ConverterIssue:
        issue = ConverterIssue(issue_type, element_name, detail)
        self.issues.append(issue)
        return issue

    def of_type(self, issue_type: IssueType) -> list[ConverterIssue]:
        return [i for i in self.issues if i.issue_type is issue_type]

    def __len__(self) -> int:
        return len(self.issues)

    def __iter__(self):
        return iter(self.issues)
