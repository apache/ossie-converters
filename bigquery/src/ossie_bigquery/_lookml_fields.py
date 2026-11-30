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

"""Row-level BigQuery mappings, before LookML reference substitution."""

from decimal import Decimal, InvalidOperation


class FieldMappingError(ValueError):
    """The field needs semantics that this profile cannot reproduce."""


DEFAULT_TIMEFRAMES = (
    "date", "day_of_month", "day_of_week", "day_of_week_index", "day_of_year",
    "hour", "hour_of_day", "minute", "month", "month_name", "month_num",
    "quarter", "quarter_of_year", "time", "time_of_day", "week", "week_of_year", "year",
)
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_EXTRACT = {
    "year": "YEAR", "month_num": "MONTH", "day_of_month": "DAY",
    "day_of_year": "DAYOFYEAR", "week_of_year": "ISOWEEK", "hour_of_day": "HOUR",
}
_FORMATS = {
    "month": "%Y-%m", "month_name": "%B", "day_of_week": "%A",
    "hour": "%Y-%m-%d %H", "minute": "%Y-%m-%d %H:%M",
    "second": "%Y-%m-%d %H:%M:%S", "time_of_day": "%H:%M",
    "millisecond": "%Y-%m-%d %H:%M:%E3S", "microsecond": "%Y-%m-%d %H:%M:%E6S",
}
_BUCKETS = {
    "hour": {2, 3, 4, 6, 8, 12},
    "minute": {2, 3, 4, 5, 6, 10, 12, 15, 20, 30},
    "millisecond": {2, 4, 5, 8, 10, 20, 25, 40, 50, 100, 125, 200, 250, 500},
}


def literal(value):
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def temporal_base(entry):
    sql = entry.get("sql", "${TABLE}." + entry["name"])
    datatype = entry.get("datatype", "timestamp")
    if datatype == "epoch":
        return f"TIMESTAMP_SECONDS(CAST({sql} AS INT64))", "timestamp"
    if datatype == "yyyymmdd":
        return f"PARSE_DATE('%Y%m%d', CAST({sql} AS STRING))", "date"
    if datatype not in ("date", "datetime", "timestamp"):
        raise FieldMappingError(f"unsupported temporal datatype '{datatype}'")
    return sql, datatype


def timeframe(entry, frame, settings, query_timezone, database_timezone):
    sql, datatype = temporal_base(entry)
    if frame == "raw":
        # raw must retain the underlying value, including epoch/yyyymmdd encodings.
        raw_type = {"epoch": "Integer", "yyyymmdd": "Integer", "date": "Date",
                    "datetime": "DateTime", "timestamp": "DateTimeTz"}
        return entry.get("sql", "${TABLE}." + entry["name"]), raw_type[entry.get("datatype", "timestamp")]
    if frame == "yesno":
        return f"({sql}) IS NOT NULL", "Boolean"
    if datatype == "date":
        civil = f"DATETIME({sql})"
    elif entry.get("convert_tz", "yes") == "yes":
        if query_timezone is None:
            raise FieldMappingError("query timezone is required for timezone-converted fields")
        if datatype == "datetime":
            if database_timezone is None:
                raise FieldMappingError("database timezone is required for civil datetime conversion")
            sql = f"TIMESTAMP({sql}, {literal(database_timezone)})"
        civil = f"DATETIME({sql}, {literal(query_timezone)})"
    elif datatype == "timestamp":
        if database_timezone is None:
            raise FieldMappingError("database timezone is required when convert_tz is no")
        civil = f"DATETIME({sql}, {literal(database_timezone)})"
    else:
        civil = sql
    date = f"DATE({civil})"
    if frame.startswith("fiscal_"):
        if frame not in ("fiscal_year", "fiscal_quarter", "fiscal_month_num", "fiscal_quarter_of_year"):
            raise FieldMappingError(f"Unknown fiscal timeframe '{frame}'")
        offset = settings.get("fiscal_month_offset", "0")
        try:
            offset = int(offset)
        except (ValueError, TypeError) as exc:
            raise FieldMappingError("fiscal_month_offset must be an integer") from exc
        civil = f"DATETIME(DATE_SUB({date}, INTERVAL {offset} MONTH))"
        date = f"DATE({civil})"
        frame = frame.removeprefix("fiscal_")
    if frame == "time":
        return civil, "DateTime"
    if frame == "date":
        return date, "Date"
    for unit, sizes in _BUCKETS.items():
        if frame.startswith(unit) and frame[len(unit):].isdigit():
            size = int(frame[len(unit):])
            if size not in sizes:
                raise FieldMappingError(f"Unsupported {unit} bucket size '{size}'")
            return (f"DATETIME_SUB(DATETIME_TRUNC({civil}, {unit.upper()}), "
                    f"INTERVAL MOD(EXTRACT({unit.upper()} FROM {civil}), {size}) {unit.upper()})", "DateTime")
    week = settings.get("week_start_day", "monday").lower()
    if week not in _DAYS:
        raise FieldMappingError(f"invalid week_start_day '{week}'")
    if frame == "week":
        return f"DATE_TRUNC({date}, WEEK({week.upper()}))", "Date"
    if frame == "day_of_week_index":
        offset = (_DAYS.index(week) + 1) % 7 + 1
        return f"MOD(EXTRACT(DAYOFWEEK FROM {date}) - {offset} + 7, 7)", "Integer"
    if frame in _EXTRACT:
        return f"EXTRACT({_EXTRACT[frame]} FROM {civil})", "Integer"
    if frame in _FORMATS:
        return f"FORMAT_DATETIME('{_FORMATS[frame]}', {civil})", "String"
    if frame in ("quarter", "quarter_of_year"):
        prefix = f"CAST(EXTRACT(YEAR FROM {civil}) AS STRING), '-Q'" if frame == "quarter" else "'Q'"
        return f"CONCAT({prefix}, CAST(EXTRACT(QUARTER FROM {civil}) AS STRING))", "String"
    raise FieldMappingError(f"timeframe '{frame}' has no verified mapping")


def tier(entry):
    values = entry.get("tiers", entry.get("bins", []))
    try:
        bounds = [Decimal(value) for value in values]
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise FieldMappingError("tier boundaries must be finite numbers") from exc
    if not bounds or any(not value.is_finite() for value in bounds):
        raise FieldMappingError("tier boundaries must be nonempty and finite")
    if any(a >= b for a, b in zip(bounds, bounds[1:])):
        raise FieldMappingError("tier boundaries must be strictly increasing")
    style = entry.get("style", "classic")
    if style not in ("classic", "interval", "integer", "relational"):
        raise FieldMappingError(f"unknown tier style '{style}'")
    if style == "integer" and any(value != value.to_integral_value() for value in bounds):
        raise FieldMappingError("integer tiers require integer boundaries")
    if "value_format" in entry or "value_format_name" in entry:
        raise FieldMappingError("formatted tier labels need a Looker number-format renderer")
    sql = entry.get("sql", "${TABLE}." + entry["name"])
    labels = []
    for index in range(len(bounds) + 1):
        low = format(bounds[index - 1], "f") if index else None
        high = format(bounds[index], "f") if index < len(bounds) else None
        if style in ("classic", "interval"):
            label = f"[{low},{high or 'inf'})" if low is not None else f"[-inf,{high})"
            if style == "classic":
                label = f"T{index:02} {label}"
        elif style == "integer":
            label = (f"Below {high}" if low is None else f"{low} or Above" if high is None
                     else f"{low} to {format(bounds[index] - 1, 'f')}")
        else:
            label = (f"<{high}" if low is None else f">={low}" if high is None
                     else f">={low} and < {high}")
        labels.append(label)
    arms = [f"WHEN ({sql}) < {bound} THEN {literal(labels[index])}"
            for index, bound in enumerate(bounds)]
    return f"CASE WHEN ({sql}) IS NULL THEN NULL {' '.join(arms)} ELSE {literal(labels[-1])} END"


def typed_timeframe(entry, frame, target, settings, query_timezone, database_timezone):
    """Keep the temporal value behind a formatted timeframe, not its display text."""
    if target not in ("date", "datetime"):
        raise FieldMappingError(f"Unsupported field-reference type '{target}'")
    if frame == "raw":
        entry = {**entry, "convert_tz": "no"}
        frame = "time"
    civil, _ = timeframe(entry, "time", settings, query_timezone, database_timezone)
    if frame in ("time", "date"):
        value = civil
    elif frame == "week":
        value = f"DATETIME_TRUNC({civil}, WEEK({settings.get('week_start_day', 'monday').upper()}))"
    elif frame in ("month", "quarter", "year", "hour", "minute", "second"):
        value = f"DATETIME_TRUNC({civil}, {frame.upper()})"
    elif any(frame.startswith(unit) and frame[len(unit):].isdigit() for unit in _BUCKETS):
        value, _ = timeframe(entry, frame, settings, query_timezone, database_timezone)
    else:
        raise FieldMappingError(f"Typed reference to '{frame}' has no verified temporal mapping")
    return f"{'DATE' if target == 'date' else 'DATETIME'}({value})"


def dimension(entry, settings, query_timezone, database_timezone):
    kind = entry.get("type", "string")
    if entry.get("case"):
        case = entry["case"]
        if any("sql" not in part or "label" not in part for part in case.get("whens", [])):
            raise FieldMappingError("Every case when requires sql and label")
        arms = " ".join(f"WHEN {part['sql']} THEN {literal(part['label'])}" for part in case.get("whens", []))
        other = f" ELSE {literal(case['else'])}" if "else" in case else ""
        return f"CASE {arms}{other} END", "String"
    if kind in ("tier", "bin"):
        return tier(entry), "String"
    if kind == "location":
        if not entry.get("sql_latitude") or not entry.get("sql_longitude"):
            raise FieldMappingError("location requires sql_latitude and sql_longitude")
        return f"ST_GEOGPOINT({entry['sql_longitude']}, {entry['sql_latitude']})", "Opaque"
    if kind == "date" or kind.startswith("date_"):
        return timeframe(entry, "date" if kind == "date" else kind[5:],
                         settings, query_timezone, database_timezone)
    if kind == "yesno":
        return f"COALESCE(({entry.get('sql', '${TABLE}.' + entry['name'])}), FALSE)", "Boolean"
    return entry.get("sql", "${TABLE}." + entry["name"]), {
        "string": "String", "zipcode": "String", "number": "Decimal", "yesno": "Boolean",
    }.get(kind)
