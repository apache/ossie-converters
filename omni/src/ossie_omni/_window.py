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

"""Omni measure `window:` parameters <-> an Ossie `... OVER (...)` expression.

An Omni window measure keeps the function in `sql` and the window in `window:`
(`partition_by`, `order_by`, `offset_start`, `offset_end`, `offset_type`). Ossie
writes both as one expression, `AVG(m) OVER (PARTITION BY ... ORDER BY ... frame)`.
"""

import re

from ._common import ConversionError

# Ranking and offset functions take no frame clause.
_NO_FRAME_FUNCS = {"ROW_NUMBER", "RANK", "DENSE_RANK", "NTILE", "PERCENT_RANK",
                   "CUME_DIST", "LAG", "LEAD"}

_OMNI_REF = re.compile(r"^\$\{\s*(.*?)\s*\}$")
_DOTTED = re.compile(r"^([A-Za-z_]\w*)\.([A-Za-z_]\w*)$")
_BARE = re.compile(r"^[A-Za-z_]\w*$")
_ORDER_ITEM = re.compile(
    r"^(?P<ref>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)"
    r"(?:\s+(?P<dir>ASC|DESC))?(?:\s+NULLS\s+(?P<nulls>FIRST|LAST))?$", re.IGNORECASE)
_FRAME = re.compile(r"^(?P<unit>ROWS|RANGE)\s+(?:BETWEEN\s+(?P<lo>.+?)\s+AND\s+(?P<hi>.+)"
                    r"|(?P<single>.+))$", re.IGNORECASE | re.DOTALL)
_BOUND = re.compile(r"^(?:(?P<unb>UNBOUNDED)\s+(?P<unb_dir>PRECEDING|FOLLOWING)|"
                    r"(?P<cur>CURRENT\s+ROW)|(?P<n>\d+)\s+(?P<n_dir>PRECEDING|FOLLOWING))$",
                    re.IGNORECASE)


class WindowUnmappable(Exception):
    """An OVER clause that Omni's window parameters cannot express."""


def _depths(s):
    """Parenthesis depth after each character, ignoring string literals."""
    depths, depth, quote = [], 0, None
    for ch in s:
        if quote:
            depths.append(depth)
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        depths.append(depth)
    return depths


def _top_level_matches(s, pattern):
    depths = _depths(s)
    return [m for m in re.finditer(pattern, s, re.IGNORECASE) if depths[m.start()] == 0]


def _split_top(s, sep=","):
    depths, out, start = _depths(s), [], 0
    for i, ch in enumerate(s):
        if ch == sep and depths[i] == 0:
            out.append(s[start:i])
            start = i + 1
    out.append(s[start:])
    return [part.strip() for part in out]


def function_name(expr):
    m = re.match(r"^\s*([A-Za-z_]\w*)\s*\(", expr or "")
    return m.group(1).upper() if m else None


def _closing_paren(s, open_at):
    """Index of the parenthesis that closes the one at `open_at`, or -1."""
    depths = _depths(s)
    for i in range(open_at + 1, len(s)):
        if s[i] == ")" and depths[i] == depths[open_at] - 1:
            return i
    return -1


def is_single_call(expr):
    """True when `expr` is one function call: `name(...)` closing on its last character."""
    m = re.match(r"^\s*[A-Za-z_]\w*\s*\(", expr or "")
    if not m:
        return False
    body = expr.rstrip()
    return _closing_paren(body, m.end() - 1) == len(body) - 1


_TIMEFRAME_NOTE = ("timeframe reference in a window field has no Ossie form; flattened "
                   "to the base field, original measure preserved in nonportable_extensions")


def _qualify(field, view, notes):
    ref = _OMNI_REF.match(field.strip())
    field = ref.group(1) if ref else field.strip()
    if re.search(r"\[[^\]]*\]$", field):
        # `created_at[month]`: as in measure sql, keep the base field and warn.
        field = re.sub(r"\[[^\]]*\]$", "", field).strip()
        if _TIMEFRAME_NOTE not in notes:
            notes.append(_TIMEFRAME_NOTE)
    if "." in field:
        return field
    if not view:
        raise ConversionError(f"window field '{field}' needs a view qualifier")
    return f"{view}.{field}"


def _bound(n, scope):
    if isinstance(n, bool) or not isinstance(n, int):
        raise ConversionError(f"{scope}: window offsets must be integers, got {n!r}")
    if n < 0:
        return f"{-n} PRECEDING"
    return "CURRENT ROW" if n == 0 else f"{n} FOLLOWING"


def window_to_over(window, view, func, scope):
    """The `OVER (...)` clause for an Omni `window:` mapping. Returns (clause, notes),
    where `notes` lists what the clause could not carry exactly, as warning texts."""
    if not isinstance(window, dict):
        raise ConversionError(f"{scope}: window must be a mapping")
    for key in ("partition_by", "order_by"):
        if not isinstance(window.get(key) or [], list):
            raise ConversionError(f"{scope}: window {key} must be a list")
    parts, notes = [], []
    partition = window.get("partition_by") or []
    if partition:
        parts.append("PARTITION BY " + ", ".join(_qualify(str(f), view, notes)
                                                 for f in partition))
    items = []
    for entry in window.get("order_by") or []:
        if not isinstance(entry, (str, dict)):
            raise ConversionError(
                f"{scope}: window order_by entry must be a field or a mapping")
        field = entry if isinstance(entry, str) else entry.get("field")
        if not field:
            raise ConversionError(f"{scope}: window order_by entry has no field")
        item = _qualify(str(field), view, notes)
        if isinstance(entry, dict):
            if entry.get("desc"):
                item += " DESC"
            nulls = entry.get("null_sort")
            if nulls in ("nulls_first", "nulls_last"):
                item += " NULLS " + nulls.split("_")[1].upper()
            elif nulls is not None:
                raise ConversionError(f"{scope}: unknown null_sort '{nulls}'")
        items.append(item)
    if items:
        parts.append("ORDER BY " + ", ".join(items))

    start, end = window.get("offset_start"), window.get("offset_end")
    if func not in _NO_FRAME_FUNCS and (start is not None or end is not None):
        unit = window.get("offset_type", "rows")
        if unit not in ("rows", "range"):
            raise ConversionError(f"{scope}: unknown offset_type '{unit}'")
        lo = "UNBOUNDED PRECEDING" if start is None else _bound(start, scope)
        hi = _bound(end, scope) if end is not None else (
            "CURRENT ROW" if items else "UNBOUNDED FOLLOWING")
        parts.append(f"{unit.upper()} BETWEEN {lo} AND {hi}")
        if unit == "range" and not (start is None and end == 0):
            notes.append("RANGE frame with offsets is outside the frame forms the Ossie "
                         "spec lists")
    return "(" + " ".join(parts) + ")", notes


def split_over(expr, masked=None):
    """Split `fn(args) OVER (body)` into (`fn(args)`, `body`); None if `expr` is not
    one function call followed by a closing OVER clause."""
    # Use equal-width blanks for literals and comments, but return the original SQL.
    scan = expr if masked is None else masked
    for m in _top_level_matches(scan, r"\bOVER\s*\("):
        open_at = m.end() - 1
        if _closing_paren(scan, open_at) == len(expr.rstrip()) - 1 and is_single_call(scan[:m.start()]):
            return expr[:m.start()].strip(), expr.rstrip()[open_at + 1:-1].strip()
    return None


def _field_ref(text, view, views, fields):
    text = text.strip()
    if view is not None:
        # A dataset-scoped metric names its own fields by single-part name, matched
        # like the rest of its expression (unquoted names ignore case).
        if _BARE.match(text) and text.lower() in fields:
            return f"{view}.{fields[text.lower()]}"
        raise WindowUnmappable(f"'{text}' is not a field of the metric's dataset")
    m = _DOTTED.match(text)
    if m and m.group(1) in views:
        return text
    raise WindowUnmappable(f"'{text}' is not a field reference")


def over_to_window(body, view, views, func, fields=None):
    """Parse an OVER clause body into an Omni `window:` mapping. `view` is set for a
    dataset-scoped metric: its bare field names resolve through `fields` (lowercased
    Ossie field name -> Omni dimension name) to that view. `views` are the known
    view names, for the `view.field` references of a model-scoped metric."""
    fields = fields or {}
    pos = {}
    for key, pattern in (("partition", r"\bPARTITION\s+BY\b"), ("order", r"\bORDER\s+BY\b"),
                         ("frame", r"(?<![\w.\"])(?:ROWS|RANGE|GROUPS)\b")):
        found = _top_level_matches(body, pattern)
        if found:
            pos[key] = found[0]
    ordered = sorted(pos.items(), key=lambda kv: kv[1].start())
    if [k for k, _ in ordered] != [k for k in ("partition", "order", "frame") if k in pos]:
        raise WindowUnmappable("clauses are out of order")
    if ordered and body[:ordered[0][1].start()].strip():
        raise WindowUnmappable("a named or inherited window")
    if not ordered and body.strip():
        raise WindowUnmappable("unrecognised window clause")

    def section(i):
        # The frame keeps its ROWS/RANGE keyword; the other clauses lose theirs.
        end = ordered[i + 1][1].start() if i + 1 < len(ordered) else len(body)
        start = ordered[i][1].start() if ordered[i][0] == "frame" else ordered[i][1].end()
        return body[start:end].strip()

    window = {}
    has_order = False
    for i, (key, _) in enumerate(ordered):
        text = section(i)
        if key == "partition":
            window["partition_by"] = [_field_ref(p, view, views, fields)
                                      for p in _split_top(text)]
        elif key == "order":
            entries = []
            for raw in _split_top(text):
                m = _ORDER_ITEM.match(raw)
                if not m:
                    raise WindowUnmappable(f"ORDER BY '{raw}' is not a plain field")
                entry = {"field": _field_ref(m.group("ref"), view, views, fields)}
                if (m.group("dir") or "").upper() == "DESC":
                    entry["desc"] = True
                if m.group("nulls"):
                    entry["null_sort"] = "nulls_" + m.group("nulls").lower()
                entries.append(entry)
            window["order_by"] = entries
            has_order = True
        else:
            offsets = _frame_to_offsets(text, has_order)
            # Ranking and offset functions take no frame (Omni ignores the offsets
            # for them), so a frame written on one has no effect and is not kept.
            if func not in _NO_FRAME_FUNCS:
                window.update(offsets)
    return window


def _parse_bound(text):
    m = _BOUND.match(text.strip())
    if not m:
        raise WindowUnmappable(f"unsupported frame bound '{text.strip()}'")
    if m.group("cur"):
        return "current", 0
    if m.group("unb"):
        return ("unbounded_" + m.group("unb_dir").lower()), None
    n = int(m.group("n"))
    return "n", (-n if m.group("n_dir").upper() == "PRECEDING" else n)


def _frame_to_offsets(text, has_order):
    m = _FRAME.match(text)
    if not m:
        if re.match(r"(?i)GROUPS\b", text):
            raise WindowUnmappable("GROUPS frames have no Omni form")
        raise WindowUnmappable(f"unsupported frame '{text}'")
    lo_kind, lo = _parse_bound(m.group("lo") or m.group("single"))
    hi_kind, hi = _parse_bound(m.group("hi") or "CURRENT ROW")
    if lo_kind == "unbounded_following" or hi_kind == "unbounded_preceding":
        raise WindowUnmappable("the frame start or end has no Omni form")
    out = {}
    if lo is not None:
        out["offset_start"] = lo
    if hi_kind == "unbounded_following":
        if has_order:
            raise WindowUnmappable("UNBOUNDED FOLLOWING with ORDER BY has no Omni form")
    else:
        out["offset_end"] = hi
    if m.group("unit").upper() == "RANGE":
        out["offset_type"] = "range"
    return out
