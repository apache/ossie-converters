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
"""Percentiles, TRY_CAST, TIMESTAMP_NTZ literals and POSITION.

Each is a warehouse pass-through, so what matters beyond the corpus cases is
what is still refused: the shapes the template would carry wrongly.
"""
from __future__ import annotations

import pytest

from ossie_thoughtspot.issues import IssueLog
from ossie_thoughtspot.ossie_to_thoughtspot import _translate_ansi_sql


def _translate(expr: str):
    log = IssueLog()
    out = _translate_ansi_sql(expr, lambda key: ("D", key.split(".")[-1]), log,
                              object_ref="metric:probe")
    return out, log


def _codes(log):
    return [i.code for i in log.issues]


def test_percentile_carries_desc():
    out, _ = _translate("PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY x DESC NULLS LAST)")
    assert out == ('sql_double_aggregate_op ( "PERCENTILE_CONT(0.25) WITHIN GROUP '
                   '(ORDER BY {0} DESC)" , [D::x] )')


@pytest.mark.parametrize("expr", [
    "PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY x)",
    "TRY_CAST(x AS INTEGER)",
    "TIMESTAMP_NTZ '2024-01-15 10:30:00'",
    "POSITION('a' IN str)",
])
def test_each_pass_through_is_reported(expr):
    out, log = _translate(expr)
    assert out is not None
    assert "TS-EXPR-PASSTHROUGH" in _codes(log)


@pytest.mark.parametrize("expr, reason", [
    ("PERCENTILE_CONT(1.5) WITHIN GROUP (ORDER BY x)", "p outside 0 to 1"),
    ("PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY x)", "p not a literal"),
    ("PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x, y)", "two sort keys"),
    ("PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY SUM(x))", "an aggregate inside"),
    ("PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY x)", "the result takes the key's type, unknown here"),
    ("TRY_CAST(x AS VARCHAR)", "a string target renders differently per warehouse"),
    ("TRY_CAST(x AS TIMESTAMP)", "TIMESTAMP means a different type on Databricks"),
    ("TRY_CAST(x AS DATE)", "no date pass-through variant"),
    ("TRY_CAST(SUM(x) AS INTEGER)", "an aggregate inside a row-level pass-through"),
    ("TIMESTAMP_NTZ '15/01/2024 10:30'", "not an ISO timestamp"),
    ("POSITION(SUM(x) IN str)", "an aggregate inside a row-level pass-through"),
])
def test_unsafe_shapes_are_refused(expr, reason):
    out, _ = _translate(expr)
    assert out is None, reason


def test_try_cast_targets_keep_their_type():
    assert _translate("TRY_CAST(x AS DOUBLE)")[0] == (
        'sql_double_op ( "TRY_CAST({0} AS DOUBLE)" , [D::x] )')
    assert _translate("TRY_CAST(x AS BIGINT)")[0] == (
        'sql_int_op ( "TRY_CAST({0} AS BIGINT)" , [D::x] )')
    assert _translate("TRY_CAST(x AS BOOLEAN)")[0] == (
        'sql_bool_op ( "TRY_CAST({0} AS BOOLEAN)" , [D::x] )')
    assert _translate("TRY_CAST(x AS DECIMAL(10, 2))")[0] == (
        'sql_double_op ( "TRY_CAST({0} AS DECIMAL(10, 2))" , [D::x] )')


def test_a_percentile_composes_with_arithmetic():
    out, _ = _translate("PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY x) - "
                        "PERCENTILE_CONT(0.1) WITHIN GROUP (ORDER BY x)")
    assert out == (
        '(sql_double_aggregate_op ( "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY {0})" , [D::x] ))'
        ' - (sql_double_aggregate_op ( "PERCENTILE_CONT(0.1) WITHIN GROUP (ORDER BY {0})" , [D::x] ))')
