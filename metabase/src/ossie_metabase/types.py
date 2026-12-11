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

"""Map Metabase base_type / semantic_type onto Ossie field attributes."""

from __future__ import annotations

from typing import Any

# Metabase base_type → Ossie datatype. type/PK, type/FK, type/Currency are semantic.
_BASE_TYPE_TO_OSSIE: dict[str, str] = {
    "type/BigInteger": "Integer",
    "type/Integer": "Integer",
    "type/Number": "Decimal",
    "type/Decimal": "Decimal",
    "type/Float": "Float",
    "type/Text": "String",
    "type/TextLike": "String",
    "type/UUID": "String",
    "type/Boolean": "Boolean",
    "type/Date": "Date",
    "type/DateTime": "DateTime",
    "type/DateTimeWithLocalTZ": "DateTimeTz",
    "type/DateTimeWithTZ": "DateTimeTz",
    "type/DateTimeWithZoneID": "DateTimeTz",
    "type/Instant": "DateTimeTz",
    "type/Time": "Time",
    "type/TimeWithLocalTZ": "Time",
    "type/TimeWithTZ": "Time",
    "type/JSON": "Opaque",
    "type/SerializedJSON": "Opaque",
    "type/Structured": "Opaque",
}

_TIME_SEMANTIC = frozenset(
    {
        "type/CreationTimestamp",
        "type/CreationDate",
        "type/CreationTime",
        "type/UpdatedTimestamp",
        "type/UpdatedDate",
        "type/UpdatedTime",
        "type/JoinTimestamp",
        "type/JoinDate",
        "type/JoinTime",
        "type/CancelationTimestamp",
        "type/CancelationDate",
        "type/CancelationTime",
        "type/DeletionTimestamp",
        "type/DeletionDate",
        "type/DeletionTime",
        "type/Birthdate",
    }
)

_TIME_BASE = frozenset(
    {
        "type/Date",
        "type/DateTime",
        "type/DateTimeWithLocalTZ",
        "type/DateTimeWithTZ",
        "type/DateTimeWithZoneID",
        "type/Instant",
        "type/Time",
        "type/TimeWithLocalTZ",
        "type/TimeWithTZ",
    }
)


def ossie_datatype(base_type: str | None, effective_type: str | None = None) -> str | None:
    for candidate in (effective_type, base_type):
        if candidate and candidate in _BASE_TYPE_TO_OSSIE:
            return _BASE_TYPE_TO_OSSIE[candidate]
    return None


def is_time_field(
    base_type: str | None,
    semantic_type: str | None,
    effective_type: str | None = None,
) -> bool:
    if semantic_type in _TIME_SEMANTIC:
        return True
    for candidate in (effective_type, base_type):
        if candidate in _TIME_BASE:
            return True
    return False


def is_primary_key(semantic_type: str | None) -> bool:
    # Entity key → type/PK (type/EntityKey kept as a defensive alias).
    return semantic_type in {"type/PK", "type/EntityKey"}


def is_foreign_key(semantic_type: str | None) -> bool:
    return semantic_type == "type/FK"


def field_extension_payload(field: dict[str, Any]) -> dict[str, Any]:
    """Metabase-only column attributes preserved under METABASE."""
    keep = {}
    for key in (
        "base_type",
        "effective_type",
        "database_type",
        "semantic_type",
        "coercion_strategy",
        "display_name",
        "entity_id",
        "settings",
    ):
        if key in field and field[key] is not None:
            keep[key] = field[key]
    return keep
