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

import contextlib
import sqlite3

import pytest

from ossie_sigma.sigma_formula import parse_formula, to_ansi_sql, to_sql


@pytest.mark.parametrize("search", ["50%", "a_b", "_", "%", "!", "!_", "b", "it's", "a\\b", "b\\", ""])
@pytest.mark.parametrize(
    ("function", "matches"),
    [
        ("Contains", lambda text, search: search in text),
        ("StartsWith", str.startswith),
        ("EndsWith", str.endswith),
    ],
)
def test_text_search_matches_the_exact_text(function, matches, search):
    names = ["50%", "500", "a_b", "axb", "50% off", "x_", "b!", "!_", "it's", "%", "_a", "ab", "a\\b", "b\\", ""]
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        db.execute('CREATE TABLE t ("Name" TEXT, "Search" TEXT)')
        db.executemany("INSERT INTO t VALUES (?, ?)", [(name, search) for name in names])
        # The search text can be a literal or a column.
        for argument in (f'"{search}"', "[Search]"):
            sql = to_ansi_sql(parse_formula(f"{function}([Name], {argument})"))
            found = [row[0] for row in db.execute(f'SELECT "Name" FROM t WHERE {sql} ORDER BY rowid')]
            assert found == [name for name in names if matches(name, search)]


def test_escaped_text_search_renders_for_bigquery():
    # BigQuery has no ESCAPE clause and always escapes with a backslash.
    assert to_sql(parse_formula('Contains([Name], "a_b")'), dialect="bigquery") == r"`Name` LIKE '%a\\_b%'"
