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

"""Bounded Looker filter grammar shared by metrics and static source queries."""

import re
from datetime import date

from sqlglot import exp

from ._lookml_fields import literal


class FilterMappingError(ValueError):
    pass


_NUMBER = r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _combine(parts, operator):
    return "(" + f" {operator} ".join(f"({part})" for part in parts) + ")"


def _string_terms(text):
    terms, current = [], []
    escaped = False
    for character in text:
        if escaped:
            if character not in '"%_^,-':
                raise FilterMappingError(f"Unsupported filter escape '^{character}'")
            current.append((character, True))
            escaped = False
        elif character == "^":
            escaped = True
        elif character == ",":
            terms.append(current)
            current = []
        else:
            current.append((character, False))
    if escaped:
        raise FilterMappingError("Trailing escape in string filter")
    terms.append(current)
    for term in terms:
        while term and term[0] == (" ", False):
            term.pop(0)
        while term and term[-1] == (" ", False):
            term.pop()
        if not term:
            raise FilterMappingError("Empty filter term; use EMPTY for empty/null values")
    return terms


def _strings(column, text):
    positives, negatives = [], []
    for term in _string_terms(text):
        plain = "".join(c for c, _ in term)
        special = plain.upper() if not any(escaped for _, escaped in term) else None
        if special == "NULL":
            positives.append(f"{column} IS NULL")
        elif special == "EMPTY":
            positives.append(f"({column} IS NULL OR {column} = '')")
        elif special in ("-NULL", "NOT NULL"):
            negatives.append(f"{column} IS NOT NULL")
        elif special == "-EMPTY":
            negatives.append(f"({column} IS NOT NULL AND {column} <> '')")
        else:
            if term[0] == ("-", False):
                raise FilterMappingError("String exclusion NULL semantics require source-engine verification")
            if any(c == '"' and not escaped for c, escaped in term):
                raise FilterMappingError('Escape literal double quotes with ^"')
            wildcard = any(c in "%_" and not escaped for c, escaped in term)
            if wildcard:
                pattern = "".join("\\" + c if c == "\\" or (escaped and c in "%_") else c
                                  for c, escaped in term)
                positives.append(f"{column} LIKE {literal(pattern)}")
            else:
                positives.append(f"{column} = {literal(plain)}")
    clauses = ([_combine(positives, "OR")] if positives else []) + negatives
    return _combine(clauses, "AND")


def _number_terms(text):
    # Commas inside numeric intervals are not OR separators.
    return re.split(r"\s+(?:OR)\s+|,(?![^\[\]()]*[\])])", text, flags=re.IGNORECASE)


def _number_atom(column, text):
    text = text.strip()
    if text.upper() == "NULL":
        return f"{column} IS NULL"
    if text.upper() in ("NOT NULL", "-NULL"):
        return f"{column} IS NOT NULL"
    interval = re.fullmatch(rf"([\[(])\s*({_NUMBER}|-inf)?\s*,\s*({_NUMBER}|inf)?\s*([\])])", text)
    if interval:
        left, low, high, right = interval.groups()
        clauses = []
        if low and low != "-inf":
            clauses.append(f"{column} {'>=' if left == '[' else '>'} {low}")
        elif left != "(":
            raise FilterMappingError("An infinite lower bound must be open")
        if high and high != "inf":
            clauses.append(f"{column} {'<=' if right == ']' else '<'} {high}")
        elif right != ")":
            raise FilterMappingError("An infinite upper bound must be open")
        return _combine(clauses, "AND") if clauses else f"{column} IS NOT NULL"
    interval = re.fullmatch(rf"({_NUMBER})\s+to\s+({_NUMBER})", text, flags=re.IGNORECASE)
    if interval:
        return f"{column} BETWEEN {interval[1]} AND {interval[2]}"
    comparison = re.fullmatch(rf"(>=|<=|>|<|=)?\s*({_NUMBER})", text)
    if comparison:
        return f"{column} {comparison[1] or '='} {comparison[2]}"
    raise FilterMappingError(f"Unsupported numeric filter term '{text}'")


def _numbers(column, text):
    return _combine([
        _combine([_number_atom(column, atom) for atom in re.split(r"\s+AND\s+", term, flags=re.IGNORECASE)], "AND")
        for term in _number_terms(text)
    ], "OR")


def _date_add(value, count, unit):
    operation = "DATE_SUB" if count < 0 else "DATE_ADD"
    return f"{operation}({value}, INTERVAL {abs(count)} {unit.upper()})"


def _date_period(text, timezone, week_start):
    text = text.strip().lower().replace("/", "-")
    absolute = re.fullmatch(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", text)
    if absolute:
        year, month, day = absolute.groups()
        try:
            value = date(int(year), int(month or 1), int(day or 1)).isoformat()
        except ValueError as exc:
            raise FilterMappingError(f"Invalid date '{text}'") from exc
        start = f"DATE '{value}'"
        unit = "day" if day else "month" if month else "year"
        return start, _date_add(start, 1, unit)
    quarter = re.fullmatch(r"(\d{4})-q([1-4])", text)
    if quarter:
        start = f"DATE '{quarter[1]}-{(int(quarter[2]) - 1) * 3 + 1:02}-01'"
        return start, _date_add(start, 1, "quarter")
    if timezone is None:
        raise FilterMappingError("Relative date filters require an explicit query timezone")
    today = f"CURRENT_DATE({literal(timezone)})"
    if text in ("today", "yesterday", "tomorrow"):
        offset = {"today": 0, "yesterday": -1, "tomorrow": 1}[text]
        start = _date_add(today, offset, "day") if offset else today
        return start, _date_add(start, 1, "day")
    match = re.fullmatch(r"(this|last|next) (week|month|quarter|year)", text)
    if match:
        when, unit = match.groups()
        count = {"this": 0, "last": -1, "next": 1}[when]
        truncate = f"WEEK({week_start.upper()})" if unit == "week" else unit.upper()
        base = f"DATE_TRUNC({today}, {truncate})"
        start = _date_add(base, count, unit) if count else base
        return start, _date_add(start, 1, unit)
    match = re.fullmatch(r"(?:last )?(\d+) (day|week|month|quarter|year)s?( ago)?", text)
    if match:
        count, unit, ago = match.groups()
        count = int(count)
        if not ago and count < 1:
            raise FilterMappingError("A trailing period must be positive")
        truncate = f"WEEK({week_start.upper()})" if unit == "week" else unit.upper()
        base = today if unit == "day" else f"DATE_TRUNC({today}, {truncate})"
        start = _date_add(base, -count if ago else 1 - count, unit)
        return start, _date_add(start, 1, unit) if ago else _date_add(base, 1, unit)
    raise FilterMappingError(f"Unsupported date filter '{text}'")


def _date_condition(column, text, timezone, week_start):
    text = text.strip()
    if text.upper() == "NULL":
        return f"{column} IS NULL"
    if text.upper() in ("NOT NULL", "-NULL"):
        return f"{column} IS NOT NULL"
    directional = re.fullmatch(r"(before|after)\s+(.+)", text, flags=re.IGNORECASE)
    if directional:
        start, _ = _date_period(directional[2], timezone, week_start)
        return f"{column} {'<' if directional[1].lower() == 'before' else '>='} {start}"
    span = re.fullmatch(r"(.+?)\s+for\s+(\d+)\s+(day|week|month|quarter|year)s?", text, flags=re.IGNORECASE)
    if span:
        if int(span[2]) < 1:
            raise FilterMappingError("Date span must be positive")
        start, _ = _date_period(span[1], timezone, week_start)
        end = _date_add(start, int(span[2]), span[3])
    elif " to " in text.lower():
        bounds = re.split(r"\s+to\s+", text, flags=re.IGNORECASE)
        if len(bounds) != 2:
            raise FilterMappingError("Date ranges need exactly two bounds")
        start, _ = _date_period(bounds[0], timezone, week_start)
        end, _ = _date_period(bounds[1], timezone, week_start)
    else:
        start, end = _date_period(text, timezone, week_start)
    return f"({column} >= {start} AND {column} < {end})"


def filter_sql(expression, kind, value, *, query_timezone=None, week_start_day="monday"):
    """Render a predicate over an AST expression. No SQL fragments come from values."""
    if not isinstance(value, str) or not value.strip():
        raise FilterMappingError("Filter value must be a nonempty string")
    if week_start_day not in _DAYS:
        raise FilterMappingError(f"Invalid week_start_day '{week_start_day}'")
    column = f"({expression.sql('bigquery')})"
    text = value.strip()
    if text.upper() == "NULL":
        return f"{column} IS NULL"
    if text.upper() in ("-NULL", "NOT NULL"):
        return f"{column} IS NOT NULL"
    if kind in ("string", "zipcode", "String"):
        return _strings(column, text)
    if kind in ("number", "Integer", "Decimal", "Float"):
        return _numbers(column, text)
    if kind in ("yesno", "Boolean"):
        if text.lower() == "yes":
            return f"COALESCE({column}, FALSE)"
        if text.lower() == "no":
            return f"NOT COALESCE({column}, FALSE)"
        raise FilterMappingError("Boolean filters accept yes, no, NULL or NOT NULL")
    if kind in ("date", "Date", "DateTime", "DateTimeTz"):
        if kind == "DateTimeTz":
            if query_timezone is None:
                raise FilterMappingError("Timestamp date filters require a query timezone")
            column = f"DATE({column}, {literal(query_timezone)})"
        elif kind == "DateTime":
            column = f"DATE({column})"
        return _combine([_date_condition(column, term, query_timezone, week_start_day)
                         for term in text.split(",")], "OR")
    raise FilterMappingError(f"No filter mapping for type '{kind}'")
