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

"""Errors and warnings raised by the Unity Catalog converter."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Generic, TypeVar

T = TypeVar("T")


class ConversionError(ValueError):
    """The input cannot be converted."""


class UnityCatalogApiError(RuntimeError):
    """A Unity Catalog REST or MCP call failed."""

    def __init__(self, status: int, error_code: str, message: str) -> None:
        super().__init__(f"{status} {error_code}: {message}")
        self.status = status
        self.error_code = error_code
        self.message = message


@dataclass(frozen=True)
class ConversionWarning:
    """One loss or rewrite the conversion reports and continues past."""

    code: str
    message: str
    path: str = ""

    def __str__(self) -> str:
        if self.path:
            return f"{self.code}: {self.path}: {self.message}"
        return f"{self.code}: {self.message}"


@dataclass
class Result(Generic[T]):
    """A conversion result and the warnings collected while producing it."""

    value: T
    warnings: list[ConversionWarning] = field(default_factory=list)

    def warn(self, code: str, message: str, path: str = "") -> None:
        self.warnings.append(ConversionWarning(code, message, path))
