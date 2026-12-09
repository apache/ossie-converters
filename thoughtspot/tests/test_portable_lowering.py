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
"""Cases where parsing produced a plausible formula with the wrong meaning.

Each was emitted by the first version of `expressions.portable`, and none
raised an issue: the parse succeeded, a catalog row matched, and a formula came
out. They are pinned here as refusals or as the correct output, so the wrong
answer cannot come back quietly.
"""
from __future__ import annotations

import pytest

from ossie_thoughtspot.expressions.portable import lower_portable
from ossie_thoughtspot.issues import IssueLog


def _lower(expr: str) -> tuple[str | None, list[str]]:
    log = IssueLog()
    out = lower_portable(expr, lambda key: ("D", key), log, object_ref="metric:probe")
    return out, [i["code"] for i in log.as_dicts()]


@pytest.mark.parametrize(
    "expr",
    [
        # A worked example, not a template: the bucket count is hard-coded.
        # Emitted `NTILE(4) OVER (ORDER BY SUM(10))`.
        "NTILE(10)",
        # `if ( x > 0 ) then 1 else if ( x < 0 ) then -1 else 0` returns 0 for
        # a NULL input; SQL returns NULL.
        "SIGN(x)",
        # Divides with safe_divide, so base 1 gives 0 rather than NULL.
        "LOG(b, x)",
        # sqlglot's node for IF() and IIF(); neither row is vetted.
        "IF(a > 1, b, c)",
        "GREATEST(a, b)",
    ],
)
def test_a_catalog_row_that_is_not_vetted_is_refused(expr):
    out, codes = _lower(expr)
    assert out is None
    assert codes == ["TS-EXPR-ANSI-UNMATCHED"]


def test_a_simple_case_compares_its_subject_in_every_branch():
    # Emitted `( if ( 1 ) then 'a' else null )`: the subject was dropped.
    out, _ = _lower("CASE x WHEN 1 THEN 'a' WHEN 2 THEN 'b' END")
    assert out == "( if ( [D::x] = 1 ) then 'a' else if ( [D::x] = 2 ) then 'b' else null )"


def test_a_vendor_function_is_looked_up_by_its_own_name():
    # sqlglot parses ZEROIFNULL as an Anonymous node, whose sql_name() is
    # "ANONYMOUS", so the catalog lookup missed and a vetted row was refused.
    assert _lower("ZEROIFNULL(x)")[0] == "ifnull ( [D::x] , 0 )"


def test_a_compound_argument_keeps_its_grouping():
    # NULLIFZERO's template embeds its argument in `= 0` and `else`, so an
    # ungrouped `a + b` would regroup as `a + b = 0`.
    assert _lower("NULLIFZERO(a + b)")[0] == (
        "if ( ([D::a] + [D::b]) = 0 ) then null else ([D::a] + [D::b])"
    )


def test_or_over_and_keeps_sql_precedence_explicitly():
    assert _lower("a OR b AND c")[0] == "[D::a] or ([D::b] and [D::c])"


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("'plain'", "'plain'"),
        # Emitted `'it's'`, which ends the literal early.
        ("'it''s'", "\"it's\""),
    ],
)
def test_a_string_literal_is_written_so_it_reads_back_whole(expr, expected):
    assert _lower(expr)[0] == expected


@pytest.mark.parametrize("expr", ["'it''s \"x\"'", "'a\\b'"])
def test_a_string_literal_with_no_verified_spelling_is_refused(expr):
    assert _lower(expr)[0] is None


@pytest.mark.parametrize(
    "expr,expected",
    [
        # mod ( ) rejects a DOUBLE operand at import and the column's type is
        # unknown, so the warehouse's own MOD; ts-cli's sqlf_mod does the same.
        ("x % 2", 'sql_double_op ( "MOD({0}, {1})" , [D::x] , 2 )'),
        ("MOD(x, y)", 'sql_double_op ( "MOD({0}, {1})" , [D::x] , [D::y] )'),
        # Both integers: mod ( ) is safe.
        ("7 % 2", "mod ( 7 , 2 )"),
        # A row-level pass-through cannot wrap an aggregate.
        ("SUM(x) % 7", "mod ( (sum ( [D::x] )) , 7 )"),
    ],
)
def test_modulo_uses_native_mod_only_where_it_is_safe(expr, expected):
    assert _lower(expr)[0] == expected


def test_a_three_part_reference_is_refused_rather_than_truncated():
    # Emitted `[SCHEMA::Field]`: the dataset part was dropped.
    assert _lower('schema.dataset."Field"')[0] is None


def test_an_unresolved_reference_keeps_its_own_code():
    log = IssueLog()
    out = lower_portable("SUM(missing)", lambda key: None, log, object_ref="metric:probe")
    assert out is None
    assert [i["code"] for i in log.as_dicts()] == ["TS-EXPR-ANSI-UNRESOLVED"]
