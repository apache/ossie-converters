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

"""StarRocks identifiers and literals, and the descriptions of the generated objects.

Identifiers are always back-quoted (a name is never split on its dots), string literals escape
quotes, backslashes and control characters, and the description lines put each Ossie property
as JSON behind a label. The markers `ossie.model`, `ossie.dataset` and `ossie.component` are
description text only; PhoenixAI stores them and does not interpret them.
"""

import json
from collections.abc import Iterable
from typing import Any

DEFAULT_CATALOG = "default_catalog"


def ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def qualified(*parts: str) -> str:
    return ".".join(ident(part) for part in parts)


def ident_list(names: Iterable[str]) -> str:
    return ", ".join(ident(name) for name in names)


def field_group(names: list[str]) -> str:
    """The field group of an entity or a grain: one name, or a bracketed list."""
    return ident(names[0]) if len(names) == 1 else f"[{ident_list(names)}]"


_LITERAL_ESCAPES = {
    "\\": "\\\\",
    "'": "\\'",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\0": "\\0",
    "\b": "\\b",
    "\x1a": "\\Z",
}


def literal(value: str) -> str:
    """A single-quoted literal that the StarRocks parser reads back as `value`."""
    return "'" + "".join(_LITERAL_ESCAPES.get(c, c) for c in value) + "'"


def key(name: str) -> str:
    """A name as StarRocks compares column, dimension, metric and object names: without case.
    Names that fold alike collide in one Semantic View or database (`names.suffix`).

    It is not how Ossie resolves a reference, which `convert` does by the validator's rules: in
    an OSSIE_SQL_2026 expression a regular identifier is compared upper-cased and a quoted one
    as written (so `amount` and `AMOUNT` are one name, `"my col"` and `"My Col"` two); in a key,
    a relationship's columns and an expression of another dialect, names are compared
    case-folded; a relationship's `from` and `to` name a dataset as written."""
    return name.casefold()


def order(name: str) -> tuple[str, str]:
    """The order elements are processed in: by `key`, then names that fold alike as written."""
    return key(name), name


def to_json(value: Any) -> str:
    """Compact JSON with sorted object keys, as the description markers carry a value."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


_AI_CONTEXT_ORDER = ("instructions", "synonyms", "examples")
# The properties of a field's or a metric's extended_metadata, in the order of the
# specification's table (spec.md, Extended Metadata); others follow by name.
_EXTENDED_METADATA_ORDER = (
    "group_labels",
    "hidden",
    "desired_direction",
    "default_aggregation",
    "default_time_granularity",
)


def _object_lines(label: str, value: Any, order: tuple[str, ...]) -> list[str]:
    """One labeled line per property of `value`, those of `order` first, then the others
    sorted; one line for the whole value when it is not an object."""
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{label}: {to_json(value)}"]
    names = [name for name in order if name in value]
    names += sorted(name for name in value if name not in order)
    return [f"{label}.{name}: {to_json(value[name])}" for name in names]


def ai_context_lines(ai_context: Any) -> list[str]:
    return _object_lines("ossie.ai_context", ai_context, _AI_CONTEXT_ORDER)


def description_lines(
    element: dict[str, Any], *, member: bool = False, ossie_name: str | None = None
) -> list[str]:
    """The description of an element, then its other descriptive properties as labeled lines.

    `member` adds the properties of a field or a metric: display_name, label,
    dimension.is_time, datatype, extended_metadata. `ossie_name`, given when the member is
    published under another name, comes first among them.
    """
    lines = []
    description = element.get("description")
    if description:
        lines.append(description)
    if ossie_name is not None:
        lines.append(f"ossie.name: {to_json(ossie_name)}")
    if member:
        if element.get("display_name") is not None:
            lines.append(f"ossie.display_name: {to_json(element['display_name'])}")
        if element.get("label") is not None:
            lines.append(f"ossie.label: {to_json(element['label'])}")
        dimension = element.get("dimension")
        if isinstance(dimension, dict) and isinstance(dimension.get("is_time"), bool):
            lines.append(f"ossie.dimension.is_time: {str(dimension['is_time']).lower()}")
        if element.get("datatype") is not None:
            lines.append(f"ossie.datatype: {to_json(element['datatype'])}")
        lines += _object_lines(
            "ossie.extended_metadata",
            element.get("extended_metadata"),
            _EXTENDED_METADATA_ORDER,
        )
    lines += ai_context_lines(element.get("ai_context"))
    return lines
