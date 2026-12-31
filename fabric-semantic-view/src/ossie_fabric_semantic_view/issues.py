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

"""Conversion results and the constructs a conversion could not carry across."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class ConversionError(ValueError):
    """The input cannot be converted at all (not a model, wrong document shape)."""


@dataclass(frozen=True)
class Issue:
    """One construct that was not converted faithfully.

    ``code`` is stable and meant for tests and tooling; ``where`` names the site
    (``model``, ``dataset 'sales'``, ``relationship 'r'``, ``metric 'm'``);
    ``message`` says what happened in plain words.
    """

    code: str
    where: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)

    def __str__(self) -> str:
        return f"[{self.where}] {self.message}"


@dataclass
class ConversionResult:
    """A converted document and everything that could not be carried across."""

    document: dict[str, Any]
    issues: list[Issue] = field(default_factory=list)

    def add(self, code: str, where: str, message: str) -> None:
        self.issues.append(Issue(code, where, message))

    @property
    def codes(self) -> list[str]:
        return [issue.code for issue in self.issues]
