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

import re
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
            rendered_key = _key(key)
            if isinstance(value[key], (Mapping, list)) and value[key]:
                lines.append(f"{pad}{rendered_key}:\n{rendered}")
            else:
                lines.append(f"{pad}{rendered_key}: {rendered}")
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


# Plain scalars that a YAML 1.1 or 1.2 reader resolves to null, a boolean, or a number.
_NULL = re.compile(r"~|null|Null|NULL")
_BOOL = re.compile(
    r"true|True|TRUE|false|False|FALSE|yes|Yes|YES|no|No|NO|on|On|ON|off|Off|OFF|y|Y|n|N"
)
_NUMBER = re.compile(
    r"[-+]?(\.[0-9]+|[0-9][0-9_,]*(\.[0-9_,]*)?)([eE][-+]?[0-9]+)?"
    r"|[-+]?0[xX][0-9a-fA-F_]+|[-+]?0[oO][0-7_]+|0b[01_]+"
    r"|[-+]?\.([iI][nN][fF]|[nN][aA][nN])"
)
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}"
    r"([Tt ][0-9]{1,2}:[0-9]{2}(:[0-9]{2}(\.[0-9]*)?)?([ \t]*(Z|[-+][0-9]{1,2}(:?[0-9]{2})?))?)?"
)
_PLAIN_UNSAFE_START = tuple("-?:,[]{}#&*!|>'\"%@" + chr(96))
_PLAIN_UNSAFE = re.compile(r":(\s|$)|[ \t]#|[\x00-\x1f\x7f\x85\u2028\u2029]")


def _looks_typed(text: str) -> bool:
    return any(pattern.fullmatch(text) for pattern in (_NULL, _BOOL, _NUMBER, _TIMESTAMP))


def needs_quotes(text: str) -> bool:
    """Whether a string must be quoted to reload as the same string."""
    if text == "" or text != text.strip():
        return True
    if text[0] in _PLAIN_UNSAFE_START:
        return True
    if _PLAIN_UNSAFE.search(text):
        return True
    return _looks_typed(text)


def quote_scalar(text: str) -> str:
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    escaped = "".join(
        ch if (ch >= " " and ch not in "\x7f\x85\u2028\u2029") else f"\\x{ord(ch):02x}"
        for ch in escaped
    )
    return f'"{escaped}"'


def _key(key: Any) -> str:
    if key is None or isinstance(key, (bool, int, float)):
        return _scalar(key)
    text = str(key)
    return quote_scalar(text) if needs_quotes(text) else text


def _scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if needs_quotes(text):
        return quote_scalar(text)
    return text
