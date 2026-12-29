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

"""Shared vocabulary: versions, YAML I/O, identifiers and the few expressions both sides share."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import yaml

OSSIE_VERSION = "0.3.0.dev0"
# The only version Fabric semantic views accept (Microsoft Learn, "Semantic view YAML
# syntax reference", ms.date 2026-10-20).
FABRIC_VERSION = "0.2.0.dev0"

# The key under `expression` that holds dialect entries in Ossie 0.3.0.dev0. Fabric's
# own YAML (based on Ossie 0.2.0.dev0) and older Ossie documents use `dialects`; both
# names are read, `nonportable_dialects` is written to Ossie.
DIALECTS_KEY = "nonportable_dialects"
LEGACY_DIALECTS_KEY = "dialects"
DIALECTS_KEYS = (DIALECTS_KEY, LEGACY_DIALECTS_KEY)

DAX = "DAX"
# The portable form is the top-level `sql`. An ANSI_SQL entry is read as portable SQL
# when there is no `sql`. A tagged OSSIE_SQL_2026 entry is opaque under
# `nonportable_dialects`, and read as portable only under the legacy `dialects` key.
OSSIE_SQL = "OSSIE_SQL_2026"
ANSI_SQL = "ANSI_SQL"
DATATYPES = {"String", "Integer", "Decimal", "Float", "Boolean", "Date", "Time", "DateTime", "DateTimeTz", "Opaque"}


# ----------------------------------------------------------------------------- YAML


class _DoubleQuoted(str):
    """A string always written in double quotes (DAX expressions, as Microsoft advises)."""


class _Dumper(yaml.SafeDumper):
    pass


def _represent_quoted(dumper: yaml.SafeDumper, value: _DoubleQuoted):
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(value), style='"')


_Dumper.add_representer(_DoubleQuoted, _represent_quoted)


def quoted(value: str) -> str:
    return _DoubleQuoted(value)


def load_yaml(text: str) -> Any:
    return yaml.safe_load(text)


def dump_yaml(document: Any) -> str:
    return yaml.dump(
        document,
        Dumper=_Dumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=4096,
    )


# ---------------------------------------------------------------------- identifiers

_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SOURCE_PART = re.compile(r'"(?:[^"]|"")+"|`(?:[^`]|``)+`|\[(?:[^\]]|\]\])+\]|[^.\s"`\[\]()\',;]+')
# Words quoted when a column name is written as an OSSIE_SQL_2026 identifier.
_SQL_RESERVED = {
    "ALL", "AND", "AS", "ASC", "BETWEEN", "BY", "CASE", "CAST", "CROSS", "CURRENT_DATE", "DATE", "DESC",
    "DISTINCT", "ELSE", "END", "EXISTS", "FALSE", "FROM", "FULL", "GROUP", "HAVING", "IN", "INNER", "INTERVAL",
    "IS", "JOIN", "KEY", "LEFT", "LIKE", "LIMIT", "NOT", "NULL", "ON", "OR", "ORDER", "OUTER", "RIGHT",
    "SELECT", "TABLE", "THEN", "TIME", "TIMESTAMP", "TRUE", "UNION", "USER", "VALUE", "WHEN", "WHERE", "WITH",
}


def _unquote(part: str) -> str:
    if part[0] == '"':
        return part[1:-1].replace('""', '"')
    if part[0] == "`":
        return part[1:-1].replace("``", "`")
    if part[0] == "[":
        return part[1:-1].replace("]]", "]")
    return part


def split_source(source: Any) -> list[str] | None:
    """The unquoted parts of a table reference, or None when it is not one (a query).

    Reads a dotted string and, from Ossie 0.3.0.dev0, a `{kind: table, identifier: [...]}`
    object, whose parts are names as stored.
    """
    if isinstance(source, dict):
        parts = source.get("identifier")
        if source.get("kind") == "table" and isinstance(parts, list) and parts and all(
            isinstance(p, str) and p for p in parts
        ):
            return list(parts)
        return None
    if not isinstance(source, str):
        return None
    text = source.strip()
    parts: list[str] = []
    pos = 0
    while True:
        match = _SOURCE_PART.match(text, pos)
        if not match:
            return None
        parts.append(_unquote(match.group(0)))
        pos = match.end()
        if pos == len(text):
            return parts
        if text[pos] != ".":
            return None
        pos += 1


def sql_identifier(name: str) -> str:
    """A column name as an OSSIE_SQL_2026 identifier, double-quoted when it is not plain."""
    if _PLAIN.match(name) and name.upper() not in _SQL_RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'


_SQL_IDENT = r'(?:[A-Za-z_][A-Za-z0-9_]*|"(?:[^"]|"")+")'
_SQL_COLUMN = re.compile(rf"^\s*({_SQL_IDENT})\s*$")


def _sql_name(token: str) -> str:
    return _unquote(token) if token.startswith('"') else token


def _entries(expression: Any, keys: tuple[str, ...]) -> list[dict]:
    if not isinstance(expression, dict):
        return []
    entries: list[dict] = []
    for key in keys:
        for entry in expression.get(key) or []:
            if isinstance(entry, dict) and isinstance(entry.get("expression"), str):
                entries.append(entry)
    return entries


def expression_entries(expression: Any) -> list[dict]:
    """Every dialect entry of an Ossie or Fabric expression, under either key name."""
    return _entries(expression, DIALECTS_KEYS)


def portable_sql(expression: Any) -> str | None:
    """The portable SQL of an expression.

    `sql`, else an ANSI_SQL entry, else (legacy `dialects` only) an OSSIE_SQL_2026 entry.
    """
    if isinstance(expression, dict) and isinstance(expression.get("sql"), str):
        return expression["sql"]
    for entry in expression_entries(expression):
        if entry.get("dialect") == ANSI_SQL:
            return entry["expression"]
    for entry in _entries(expression, (LEGACY_DIALECTS_KEY,)):
        if entry.get("dialect") == OSSIE_SQL:
            return entry["expression"]
    return None


def dax_of(expression: Any) -> str | None:
    for entry in expression_entries(expression):
        if entry.get("dialect") == DAX and entry["expression"].strip():
            return entry["expression"]
    return None


def column_of_field(field: dict) -> str | None:
    """The physical column a field names, when its expression is exactly one column."""
    sql = portable_sql(field.get("expression"))
    if sql is None:
        return None
    match = _SQL_COLUMN.match(sql)
    return _sql_name(match.group(1)) if match else None


# ---------------------------------------------------------------------- DAX <-> SQL
#
# Only single aggregations over one column (or the rows of one table) are translated,
# in both directions, where the two languages agree on blanks and NULLs:
#
#   OSSIE_SQL_2026                DAX
#   SUM(x)                        SUM('t'[x])
#   AVG(x)                        AVERAGE('t'[x])
#   MIN(x) / MAX(x)               MIN('t'[x]) / MAX('t'[x])
#   COUNT(x)                      COUNT('t'[x]), or COUNTA('t'[x]) (see below)
#   COUNT(DISTINCT x)             DISTINCTCOUNTNOBLANK('t'[x])
#   COUNT(*)                      COUNTROWS('t')
#
# DAX's DISTINCTCOUNT counts BLANK as a value and SQL's COUNT(DISTINCT) does not, so it
# is kept as DAX only. A count over no rows is 0 in SQL and BLANK in DAX.
#
# DAX aggregations depend on the column's data type, which only the Ossie field declares:
# COUNT, MIN and MAX do not support TRUE/FALSE. COUNTA counts the values that are not blank
# in a column of any type, so it is written unless the field declares a type COUNT supports.
# MINA and MAXA return numbers, not TRUE/FALSE, so MIN and MAX of a Boolean have no DAX here.
# SUM and AVERAGE need numbers. (learn.microsoft.com/dax: COUNT, COUNTA, MIN, MAX, AVERAGE)

_SQL_TO_DAX = {"SUM": "SUM", "AVG": "AVERAGE", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNT"}
_NUMERIC = {"Integer", "Decimal", "Float"}
_COUNTABLE = _NUMERIC | {"String", "Date", "Time", "DateTime", "DateTimeTz"}
_DAX_TO_SQL = {"SUM": "SUM", "AVERAGE": "AVG", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNT", "COUNTA": "COUNT"}

_SQL_AGG = re.compile(
    rf"^\s*(SUM|AVG|MIN|MAX|COUNT)\s*\(\s*(DISTINCT\s+)?"
    rf"(\*|{_SQL_IDENT}(?:\s*\.\s*{_SQL_IDENT})?)\s*\)\s*$",
    re.IGNORECASE,
)
_SQL_REF_PARTS = re.compile(_SQL_IDENT)

_DAX_TABLE = r"'(?:[^']|'')+'|[A-Za-z_][A-Za-z0-9_]*"
_DAX_COLUMN = r"\[(?:[^\]]|\]\])+\]"
_DAX_AGG = re.compile(
    rf"^\s*(SUM|AVERAGE|MIN|MAX|COUNTA?|DISTINCTCOUNTNOBLANK)\s*\(\s*({_DAX_TABLE})\s*({_DAX_COLUMN})\s*\)\s*$",
    re.IGNORECASE,
)
_DAX_ROWS = re.compile(rf"^\s*COUNTROWS\s*\(\s*({_DAX_TABLE})\s*\)\s*$", re.IGNORECASE)
_DAX_REF = re.compile(rf"({_DAX_TABLE})\s*({_DAX_COLUMN})")
_DAX_TABLE_ARG = re.compile(rf"\b(?:COUNTROWS|ALL|VALUES|FILTER|RELATEDTABLE)\s*\(\s*({_DAX_TABLE})\s*[,)]", re.IGNORECASE)
_DAX_STRING = re.compile(r'"(?:[^"]|"")*"')


def dax_table(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def dax_column(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _dax_table_name(token: str) -> str:
    return token[1:-1].replace("''", "'") if token.startswith("'") else token


def _dax_column_name(token: str) -> str:
    return token[1:-1].replace("]]", "]")


def sql_aggregate(sql: str) -> tuple[str, bool, list[str] | None] | None:
    """(function, distinct, reference parts or None for `*`) of a single SQL aggregation."""
    match = _SQL_AGG.match(sql)
    if not match:
        return None
    function, distinct, ref = match.group(1).upper(), bool(match.group(2)), match.group(3)
    if ref == "*":
        return (function, distinct, None) if function == "COUNT" and not distinct else None
    if distinct and function != "COUNT":
        return None
    return function, distinct, [_sql_name(p) for p in _SQL_REF_PARTS.findall(ref)]


def dax_supports(function: str, datatype: str | None) -> bool:
    """Whether DAX has an equivalent of this SQL aggregation for a field of this declared type."""
    if datatype not in DATATYPES or datatype == "Opaque" or function == "COUNT":
        return True                           # not declared, so nothing to hold against it
    return datatype in _NUMERIC if function in ("SUM", "AVG") else datatype != "Boolean"


def dax_for(function: str, distinct: bool, table: str, column: str | None, datatype: str | None = None) -> str:
    if column is None:
        return f"COUNTROWS({dax_table(table)})"
    name = "DISTINCTCOUNTNOBLANK" if distinct else _SQL_TO_DAX[function]
    if name == "COUNT" and datatype not in _COUNTABLE:
        name = "COUNTA"
    return f"{name}({dax_table(table)}{dax_column(column)})"


def dax_aggregate(dax: str) -> tuple[str, bool, str, str | None] | None:
    """(SQL function, distinct, table, column or None for rows) of a single DAX aggregation."""
    match = _DAX_ROWS.match(dax)
    if match:
        return "COUNT", False, _dax_table_name(match.group(1)), None
    match = _DAX_AGG.match(dax)
    if not match:
        return None
    function = match.group(1).upper()
    table, column = _dax_table_name(match.group(2)), _dax_column_name(match.group(3))
    if function == "DISTINCTCOUNTNOBLANK":
        return "COUNT", True, table, column
    return _DAX_TO_SQL[function], False, table, column


def sql_for(function: str, distinct: bool, reference: str | None) -> str:
    if reference is None:
        return "COUNT(*)"
    return f"{function}({'DISTINCT ' if distinct else ''}{reference})"


def dax_column_references(dax: str) -> list[tuple[str, str]]:
    """Every (table, column) a DAX expression names, outside string literals, in order."""
    text = _DAX_STRING.sub('""', dax)
    return [(_dax_table_name(t), _dax_column_name(c)) for t, c in _DAX_REF.findall(text)]


def dax_table_references(dax: str) -> list[str]:
    """Tables a DAX expression names without a column (COUNTROWS('t') and the like)."""
    text = _DAX_STRING.sub('""', dax)
    return [_dax_table_name(t) for t in _DAX_TABLE_ARG.findall(text)]


# ---------------------------------------------------------------- names in OSSIE_SQL_2026
#
# Enough of core-spec/grammar/OssieExpression.g4 to tell names from keywords, functions,
# types and literals. A word that is only a keyword in one place counts as a name elsewhere.

_SQL_TOKEN = re.compile(
    r"""(?P<skip>\s+|--[^\r\n]*|/\*.*?\*/)
    |(?P<string>'(?:[^']|'')*')
    |(?P<number>(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)
    |(?P<quoted>"(?:[^"]|"")+")
    |(?P<word>[^\W\d][\w$]*)
    |(?P<op><>|!=|<=|>=|\|\||[=<>+\-*/%(),.])""",
    re.VERBOSE | re.DOTALL,
)
_SQL_KEYWORDS = {
    "AND", "AS", "BETWEEN", "BY", "CASE", "CAST", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "DISTINCT",
    "ELSE", "END", "EXTRACT", "FALSE", "FROM", "ILIKE", "IN", "IS", "LIKE", "NOT", "NULL", "OR", "ORDER", "THEN",
    "TRUE", "TRY_CAST", "WHEN", "WHERE",
}
_OPERAND_ENDS = {"END", "NULL", "TRUE", "FALSE", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP"}


@dataclass(frozen=True)
class SqlName:
    """One part of a name: a regular identifier ignores case, a quoted one does not."""

    text: str
    quoted: bool

    def matches(self, name: str) -> bool:
        return self.text == name if self.quoted else self.text.casefold() == name.casefold()


def sql_references(sql: str) -> list[tuple[SqlName, ...]] | None:
    """Every name an OSSIE_SQL_2026 expression refers to, one tuple of parts per reference.

    None when the text cannot be read, or calls AGG or METRIC: a view has no
    dataset-scoped metric for AGG to evaluate, and no metric may call METRIC.
    """
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(sql):
        match = _SQL_TOKEN.match(sql, pos)
        if not match:
            return None
        if match.lastgroup != "skip":
            tokens.append((str(match.lastgroup), match.group(0)))
        pos = match.end()

    def upper(index: int) -> str:
        return tokens[index][1].upper() if 0 <= index < len(tokens) and tokens[index][0] in ("word", "op") else ""

    references: list[tuple[SqlName, ...]] = []
    i = 0
    while i < len(tokens):
        kind, text = tokens[i]
        if kind not in ("word", "quoted") or (kind == "word" and text.upper() in _SQL_KEYWORDS):
            i += 1
            continue
        start, parts = i, [SqlName(_sql_name(text), kind == "quoted")]
        while upper(i + 1) == "." and i + 2 < len(tokens) and tokens[i + 2][0] in ("word", "quoted"):
            kind, text = tokens[i + 2]
            parts.append(SqlName(_sql_name(text), kind == "quoted"))
            i += 2
        i += 1
        if len(parts) == 1 and upper(i) == "(":
            if parts[0].text.upper() in ("AGG", "METRIC"):
                return None
            # DATEADD and DATEDIFF take their date part as a bare word.
            if parts[0].text.upper() in ("DATEADD", "DATEDIFF") and i + 1 < len(tokens) and tokens[i + 1][0] == "word" and upper(i + 2) == ",":
                i += 2
            continue
        if len(parts) == 1 and tokens[start][0] == "word" and _is_syntax(tokens, start, upper):
            continue
        references.append(tuple(parts))
    return references


def _is_syntax(tokens: list[tuple[str, str]], i: int, upper) -> bool:
    """Whether the word at ``i`` is a keyword here, though it may name a column elsewhere."""
    before, word, after = upper(i - 1), upper(i), upper(i + 1)
    if before == "AS":                                              # CAST(x AS type)
        return True
    if before == "(" and upper(i - 2) == "EXTRACT":                 # EXTRACT(part FROM x)
        return True
    if word in ("DATE", "TIME", "TIMESTAMP", "TIMESTAMP_NTZ"):      # DATE '2026-01-01'
        return i + 1 < len(tokens) and tokens[i + 1][0] == "string"
    # The rest follow an operand or another such word, where no name can stand.
    follows_operand = i > 0 and (
        tokens[i - 1][0] in ("string", "number", "quoted")
        or before == ")"
        or (tokens[i - 1][0] == "word" and (before not in _SQL_KEYWORDS or before in _OPERAND_ENDS))
    )
    if word in ("ASC", "DESC", "NULLS", "FIRST", "LAST", "PRECEDING", "FOLLOWING", "ROW", "GROUP", "WITHIN"):
        return follows_operand
    if word == "PARTITION":
        return after == "BY"
    if word in ("ROWS", "RANGE"):
        return follows_operand or (before == "(" and after in ("BETWEEN", "UNBOUNDED", "CURRENT"))
    if word in ("UNBOUNDED", "CURRENT"):
        return after in ("PRECEDING", "FOLLOWING", "ROW")
    return False


_DAX_BARE_COLUMN = re.compile(rf"({_DAX_TABLE})?\s*({_DAX_COLUMN})")
_DAX_WORD = re.compile(r"'(?:[^']|'')+'|\b[A-Za-z_][A-Za-z0-9_]*\b(?!\s*\()")


def dax_only_table(dax: str, tables: Iterable[str]) -> str | None:
    """The one of ``tables`` a DAX expression reads, or None when it reads several or may.

    A `[name]` without a table can be another measure, which may read any table.
    """
    text = _DAX_STRING.sub('""', dax)
    if any(not table for table, _ in _DAX_BARE_COLUMN.findall(text)):
        return None
    known = {t.casefold(): t for t in tables}
    without_columns = re.sub(_DAX_COLUMN, "", text)
    named = {_dax_table_name(w).casefold() for w in _DAX_WORD.findall(without_columns)} & set(known)
    return known[named.pop()] if len(named) == 1 else None
