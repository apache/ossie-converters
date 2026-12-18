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

"""The reserved-word set stays the Ossie grammar's list, plus SQLite's real gaps."""

import re
import sqlite3
from pathlib import Path

import pytest

from ossie_microsoft._common import (
    _OSSIE_EXPRESSION_RESERVED,
    _RESERVED_SQL_IDENTIFIERS,
    _SQLITE_BARE_IDENTIFIER_RESERVED,
    sql_identifier,
)

# apache/ossie, pinned as the `ossie` submodule. CI checks it out.
_GRAMMAR = (
    Path(__file__).resolve().parents[2]
    / "ossie"
    / "core-spec"
    / "grammar"
    / "OssieExpression.g4"
)
_KEYWORD_RULE = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*:\s*'([A-Z0-9_]+)'\s*;", re.M)

# Every keyword on https://www.sqlite.org/lang_keywords.html (the 147-word list).
# The test probes the installed SQLite, so a word this build accepts or rejects
# differently than the quoting set fails here.
_SQLITE_KEYWORDS = frozenset({
    "abort", "action", "add", "after", "all", "alter", "always", "analyze", "and",
    "as", "asc", "attach", "autoincrement", "before", "begin", "between", "by",
    "cascade", "case", "cast", "check", "collate", "column", "commit", "conflict",
    "constraint", "create", "cross", "current", "current_date", "current_time",
    "current_timestamp", "database", "default", "deferrable", "deferred", "delete",
    "desc", "detach", "distinct", "do", "drop", "each", "else", "end", "escape",
    "except", "exclude", "exclusive", "exists", "explain", "fail", "filter",
    "first", "following", "for", "foreign", "from", "full", "generated", "glob",
    "group", "groups", "having", "if", "ignore", "immediate", "in", "index",
    "indexed", "initially", "inner", "insert", "instead", "intersect", "into",
    "is", "isnull", "join", "key", "last", "left", "like", "limit", "match",
    "materialized", "natural", "no", "not", "nothing", "notnull", "null", "nulls",
    "of", "offset", "on", "or", "order", "others", "outer", "over", "partition",
    "plan", "pragma", "preceding", "primary", "query", "raise", "range",
    "recursive", "references", "regexp", "reindex", "release", "rename",
    "replace", "restrict", "returning", "right", "rollback", "row", "rows",
    "savepoint", "select", "set", "table", "temp", "temporary", "then", "ties",
    "to", "transaction", "trigger", "unbounded", "union", "unique", "update",
    "using", "vacuum", "values", "view", "virtual", "when", "where", "window",
    "with", "without",
})


def _grammar_words(text):
    """Reserved and non-reserved identifiers declared by OssieExpression.g4."""
    keywords = {name.lower() for name, literal in _KEYWORD_RULE.findall(text) if name == literal}
    match = re.search(r"nonReservedWord\s*:\s*(.*?);", text, re.S)
    assert match, "OssieExpression.g4 has no nonReservedWord rule"
    nonreserved = {word.lower() for word in re.findall(r"[A-Z][A-Z0-9_]*", match.group(1))}
    return keywords, nonreserved


def _sqlite_bare_identifier_fails(word):
    """True when an unquoted name does not read as a column or table in SQLite.

    The shapes are the ones this converter emits: a calculated-column expression
    (`COALESCE(name, 0) + 1`), a qualified column (`SUM("Fact Sales".name)`), and a
    qualified table (`SUM(name.amount)`). A wrong value counts too: `NULL` and
    `CURRENT_DATE` parse and mean something else.
    """
    quoted = '"' + word.replace('"', '""') + '"'
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(f'CREATE TABLE "Fact Sales" ({quoted} INTEGER)')
        connection.execute('INSERT INTO "Fact Sales" VALUES (10)')
        try:
            value = connection.execute(
                f'SELECT COALESCE({word}, 0) + 1 FROM "Fact Sales"'
            ).fetchone()[0]
            if value != 11:
                return True
        except sqlite3.Error:
            return True
        try:
            value = connection.execute(
                f'SELECT SUM("Fact Sales".{word}) FROM "Fact Sales"'
            ).fetchone()[0]
            if value != 10:
                return True
        except sqlite3.Error:
            return True
    finally:
        connection.close()
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(f"CREATE TABLE {quoted} (amount INTEGER)")
        connection.execute(f"INSERT INTO {quoted} VALUES (10)")
        value = connection.execute(f"SELECT SUM({word}.amount) FROM {quoted}").fetchone()[0]
        return value != 10
    except sqlite3.Error:
        return True
    finally:
        connection.close()


def test_reserved_identifiers_match_ossie_expression_grammar_and_sqlite():
    assert _GRAMMAR.is_file(), f"ossie submodule grammar not found at {_GRAMMAR}"
    keywords, nonreserved = _grammar_words(_GRAMMAR.read_text(encoding="utf-8"))
    assert nonreserved <= keywords
    grammar_reserved = keywords - nonreserved
    sqlite_needs_quote = {
        word
        for word in keywords | _SQLITE_KEYWORDS
        if _sqlite_bare_identifier_fails(word)
    }
    sqlite_extra = sqlite_needs_quote - grammar_reserved
    assert grammar_reserved == _OSSIE_EXPRESSION_RESERVED, (
        "OssieExpression.g4 reserved words drifted: "
        f"extra {sorted(_OSSIE_EXPRESSION_RESERVED - grammar_reserved)}, "
        f"missing {sorted(grammar_reserved - _OSSIE_EXPRESSION_RESERVED)}"
    )
    assert sqlite_extra == _SQLITE_BARE_IDENTIFIER_RESERVED, (
        "SQLite keywords that cannot be bare identifiers drifted: "
        f"extra {sorted(_SQLITE_BARE_IDENTIFIER_RESERVED - sqlite_extra)}, "
        f"missing {sorted(sqlite_extra - _SQLITE_BARE_IDENTIFIER_RESERVED)}"
    )
    assert grammar_reserved | sqlite_needs_quote == _RESERVED_SQL_IDENTIFIERS
    # The grammar keeps these usable as names, and SQLite accepts them unquoted.
    assert {"row", "filter", "date", "current"} <= nonreserved
    assert {"row", "filter", "date", "current"}.isdisjoint(_RESERVED_SQL_IDENTIFIERS)


@pytest.mark.parametrize(
    ("word", "quoted"),
    [
        ("select", True),
        ("InDeX", True),
        ("Null", True),
        ("Current_Date", True),
        ("group", True),
        ("row", False),
        ("filter", False),
        ("date", False),
        ("amount", False),
    ],
)
def test_sql_identifier_quotes_only_grammar_or_sqlite_reserved_words(word, quoted):
    assert sql_identifier(word) == (f'"{word}"' if quoted else word)
