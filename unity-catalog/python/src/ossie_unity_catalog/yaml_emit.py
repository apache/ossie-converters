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

"""Deterministic YAML emission shared by the Python and Rust converters."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def dump_yaml(value: Any, indent: int = 0) -> str:
    """Emit a restricted YAML document with sorted mapping keys."""
    return _emit(value, indent).rstrip() + "\n"


def _emit(value: Any, indent: int) -> str:
    pad = " " * indent
    if isinstance(value, Mapping):
        if not value:
            return "{}\n"
        lines = []
        for key in sorted(value, key=str):
            rendered = _emit(value[key], indent + 2)
            if isinstance(value[key], (Mapping, list)) and value[key]:
                lines.append(f"{pad}{key}:\n{rendered}")
            else:
                lines.append(f"{pad}{key}: {rendered}")
        return "".join(lines)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if not value:
            return "[]\n"
        lines = []
        for item in value:
            rendered = _emit(item, indent + 2)
            if isinstance(item, (Mapping, list)) and item:
                first, _, rest = rendered.partition("\n")
                lines.append(f"{pad}- {first.lstrip()}\n")
                if rest:
                    lines.append(rest if rest.endswith("\n") else rest + "\n")
            else:
                lines.append(f"{pad}- {rendered}")
        return "".join(lines)
    return _scalar(value) + "\n"


def _scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == "" or any(ch in text for ch in ":#{}[],&*!|>'\"%@`\n") or text[:1] in "-?":
        escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return text
