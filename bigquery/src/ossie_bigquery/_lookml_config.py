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

"""Explicit, validated settings for the strict LookML importer."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import tomllib
from typing import Any, Literal

from .ossie_to_lookml import OssieConversionError


class ConfigurationError(OssieConversionError):
    pass


@dataclass(frozen=True)
class ImportConfig:
    version: int = 1
    calendar_duration_mode: Literal["strict", "completed_months", "powerbi_boundaries"] = "strict"
    calendar_timezone: str | None = None
    query_timezone: str | None = None
    database_timezone: str | None = None


def resolve_config(config: Mapping[str, Any] | None) -> ImportConfig:
    if config is None:
        return ImportConfig()
    if not isinstance(config, Mapping):
        raise ConfigurationError("Configuration must be a mapping.")
    unknown = set(config) - ImportConfig.__dataclass_fields__.keys()
    if unknown:
        raise ConfigurationError(f"Unknown configuration keys: {', '.join(sorted(map(str, unknown)))}")
    version = config.get("version", 1)
    if type(version) is not int or version != 1:
        raise ConfigurationError("Configuration version must be integer 1.")
    mode = config.get("calendar_duration_mode", "strict")
    if mode not in ("strict", "completed_months", "powerbi_boundaries"):
        raise ConfigurationError("calendar_duration_mode must be strict, completed_months, or powerbi_boundaries.")
    for key in ("calendar_timezone", "query_timezone", "database_timezone"):
        value = config.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ConfigurationError(f"{key} must be a nonempty IANA timezone string.")
    return ImportConfig(**config)


def load_lookml_config(path: str | Path) -> dict[str, Any]:
    """Load TOML; semantic validation occurs in analyze_lookml and its report."""
    try:
        with Path(path).open("rb") as stream:
            return tomllib.load(stream)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(f"Invalid LookML configuration TOML: {exc}") from exc
