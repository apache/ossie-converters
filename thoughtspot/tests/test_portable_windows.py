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
"""Window aggregations in portable expressions.

ThoughtSpot differs from SQL in two ways that decide what translates:

- moving_* and cumulative_* take their partition from the search's columns,
  and have no PARTITION BY argument.
- Their frames count the query's result rows, not dates or source rows.

So an unordered window, a fixed partition total, is exact as group_aggregate.
An ordered window with no PARTITION BY is translated, with a warning that the
search's other columns partition it. Anything else is refused.
"""
from __future__ import annotations

import pytest

from ossie_thoughtspot.issues import IssueLog
from ossie_thoughtspot.ossie_to_thoughtspot import _translate_ansi_sql

APPROXIMATE = "TS-EXPR-WINDOW-APPROXIMATE"


def _translate(expr: str):
    log = IssueLog()
    out = _translate_ansi_sql(expr, lambda key: ("D", key.split(".")[-1]), log,
                              object_ref="metric:probe")
    return out, [i.code for i in log.issues]


@pytest.mark.parametrize("expr, formula", [
    ("SUM(x) OVER (PARTITION BY r)",
     "group_aggregate ( sum ( [D::x] ) , { [D::r] } , query_filters ( ) )"),
    ("MAX(x) OVER (PARTITION BY a, b)",
     "group_aggregate ( max ( [D::x] ) , { [D::a] , [D::b] } , query_filters ( ) )"),
    ("COUNT(DISTINCT c) OVER (PARTITION BY r)",
     "group_aggregate ( unique count ( [D::c] ) , { [D::r] } , query_filters ( ) )"),
    ("AVG(x) OVER ()",
     "group_aggregate ( average ( [D::x] ) , {} , query_filters ( ) )"),
])
def test_an_unordered_window_is_an_exact_group_aggregate(expr, formula):
    out, codes = _translate(expr)
    assert out == formula
    assert APPROXIMATE not in codes


@pytest.mark.parametrize("expr, formula", [
    # SQL's default frame with an ORDER BY is a running total.
    ("SUM(x) OVER (ORDER BY d)", "cumulative_sum ( [D::x] , [D::d] )"),
    ("SUM(x) OVER (ORDER BY d ASC NULLS LAST)", "cumulative_sum ( [D::x] , [D::d] )"),
    ("MIN(x) OVER (ORDER BY d ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
     "cumulative_min ( [D::x] , [D::d] )"),
    ("MAX(x) OVER (ORDER BY d RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
     "cumulative_max ( [D::x] , [D::d] )"),
    ("AVG(x) OVER (ORDER BY d ROWS BETWEEN 6 PRECEDING AND CURRENT ROW)",
     "moving_average ( [D::x] , 6 , 0 , [D::d] )"),
    ("SUM(x) OVER (ORDER BY d ROWS BETWEEN 2 PRECEDING AND 1 FOLLOWING)",
     "moving_sum ( [D::x] , 2 , 1 , [D::d] )"),
    ("SUM(x) OVER (ORDER BY d ROWS BETWEEN CURRENT ROW AND 3 FOLLOWING)",
     "moving_sum ( [D::x] , 0 , 3 , [D::d] )"),
    ("SUM(x) OVER (ORDER BY d rows 2 PRECEDING)",
     "moving_sum ( [D::x] , 2 , 0 , [D::d] )"),
    ("SUM(x) OVER (ORDER BY d ROWS 2 preceding)",
     "moving_sum ( [D::x] , 2 , 0 , [D::d] )"),
    ("AVG(x) OVER (ORDER BY d rOwS BeTwEeN 2 pReCeDiNg AnD 1 fOlLoWiNg)",
     "moving_average ( [D::x] , 2 , 1 , [D::d] )"),
    ("MIN(x) OVER (ORDER BY d range between unbounded preceding and current row)",
     "cumulative_min ( [D::x] , [D::d] )"),
    ("MAX(x) OVER (ORDER BY d rows between current row and 3 following)",
     "moving_max ( [D::x] , 0 , 3 , [D::d] )"),
    ("SUM(x) OVER (ORDER BY y, d)", "cumulative_sum ( [D::x] , [D::y] , [D::d] )"),
])
def test_an_ordered_window_is_translated_with_a_warning(expr, formula):
    out, codes = _translate(expr)
    assert out == formula
    assert APPROXIMATE in codes


@pytest.mark.parametrize("expr, reason", [
    ("SUM(x) OVER (PARTITION BY r ORDER BY d)", "a fixed partition on an ordered window"),
    ("SUM(x) OVER (ORDER BY d DESC)", "moving_* and cumulative_* order ascending"),
    ("SUM(x) OVER (ORDER BY d DESC NULLS LAST)", "DESC, with NULL placement as specified"),
    ("SUM(x) OVER (PARTITION BY r ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)",
     "a frame with no ORDER BY covers arbitrary rows"),
    ("SUM(x) OVER (ORDER BY d NULLS FIRST)", "the specification sorts NULL last"),
    ("SUM(x) OVER (ORDER BY d + 1)", "an ORDER BY expression"),
    ("SUM(x) OVER (PARTITION BY r + 1)", "a PARTITION BY expression"),
    ("SUM(x * 2) OVER (ORDER BY d)", "an ordered window over an expression"),
    ("COUNT(x) OVER (ORDER BY d)", "no cumulative or moving count"),
    ("SUM(x) OVER (ORDER BY d ROWS BETWEEN 3 PRECEDING AND 1 PRECEDING)",
     "a frame that leaves out the current row is a LAG"),
    ("SUM(x) OVER (ORDER BY d ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING)",
     "an unbounded end"),
    ("SUM(x) OVER (ORDER BY d range between 2 preceding and current row)",
     "a lowercase range offset is still an interval"),
    ("SUM(x) OVER (ORDER BY d rows between 3 preceding and 1 preceding)",
     "the current row must still be in the frame"),
    ("SUM(x) OVER (ORDER BY d RANGE BETWEEN 3 PRECEDING AND CURRENT ROW)",
     "a RANGE offset is an interval, not a row count"),
    ("SUM(SUM(x) OVER (PARTITION BY r))", "a window inside an aggregate"),
    ("ROW_NUMBER() OVER (ORDER BY d)", "no row_number in ThoughtSpot"),
    ("RANK() OVER (ORDER BY x DESC)", "rank's tie handling is unverified"),
    ("NTILE(4) OVER (ORDER BY x)", "no ntile in ThoughtSpot"),
    ("LAG(x, 1) OVER (ORDER BY d)", "no lag in ThoughtSpot"),
])
def test_what_has_no_faithful_form_is_refused(expr, reason):
    out, _ = _translate(expr)
    assert out is None, reason


@pytest.mark.parametrize("frame", ["rows between 2 preceding", "rOwS bEtWeEn 2 preceding aNd"])
def test_incomplete_mixed_case_frame_is_refused(frame):
    out, codes = _translate(f"SUM(x) OVER (ORDER BY d {frame})")
    assert out is None
    assert "TS-EXPR-ANSI-UNSTRUCTURED" in codes
    assert APPROXIMATE not in codes


@pytest.mark.parametrize("clause", [
    "PARTITION BY",
    "PARTITION BY ORDER BY x",
    "partition by /* key */ order by y rows 2 preceding",
    "PARTITION BY ORDER BY y ROWS BETWEEN 2 PRECEDING AND 1 FOLLOWING",
])
def test_empty_partition_is_not_an_unpartitioned_window(clause):
    out, codes = _translate(f"SUM(x) OVER ({clause})")
    assert out is None
    assert codes == ["TS-EXPR-ANSI-UNSTRUCTURED"]


@pytest.mark.parametrize("name", ["rows", "range", "y"])
def test_partition_column_is_not_a_frame_keyword(name):
    out, codes = _translate(f"SUM(x) OVER (PARTITION BY {name})")
    assert out == f"group_aggregate ( sum ( [D::x] ) , {{ [D::{name}] }} , query_filters ( ) )"
    assert codes == []


def test_percent_of_total_composes():
    out, codes = _translate("x / SUM(x) OVER () * 100")
    assert out == ("([D::x] / (group_aggregate ( sum ( [D::x] ) , {} , "
                   "query_filters ( ) ))) * 100")
    assert APPROXIMATE not in codes


@pytest.mark.parametrize("direction", ["PRECEDING", "following"])
@pytest.mark.parametrize("frame", [
    "ROWS CURRENT ROW {direction}",
    "ROWS BETWEEN Current Row /* gap */ {direction} AND CURRENT ROW",
    "ROWS BETWEEN 1 PRECEDING AND CURRENT ROW {direction}",
    "RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW {direction}",
])
def test_current_row_does_not_take_a_direction(frame, direction):
    sql = f"SUM(x) OVER (ORDER BY d {frame.format(direction=direction)})"
    out, codes = _translate(sql)
    assert out is None
    assert codes == ["TS-EXPR-ANSI-UNSTRUCTURED"]


def test_direction_in_comment_after_current_row_is_inert():
    out, codes = _translate("SUM(x) OVER (ORDER BY d ROWS CURRENT ROW /* PRECEDING */)")
    assert out == "moving_sum ( [D::x] , 0 , 0 , [D::d] )"
    assert codes == [APPROXIMATE]


@pytest.mark.parametrize("frame", [
    "ROWS",
    "ROWS BETWEEN",
    "ROWS BETWEEN AND CURRENT ROW",
    "ROWS BETWEEN 1 PRECEDING",
    "RANGE BETWEEN UNBOUNDED PRECEDING AND",
    "ROWS 1 PRECEDING AND",
    "ROWS 1 PRECEDING AND CURRENT ROW",
    "ROWS BETWEEN CURRENT ROW /* AND CURRENT ROW */",
    "ROWS BETWEEN 1 PRECEDING AND BETWEEN CURRENT ROW",
])
def test_incomplete_frame_does_not_invent_a_bound(frame):
    log = IssueLog()
    out = _translate_ansi_sql(f"SUM(x) OVER (ORDER BY d {frame})",
                              lambda key: ("D", key), log, object_ref="metric:probe")
    codes = [i.code for i in log.issues]
    assert out is None
    assert "incomplete window frame" in log.issues[0].message
    assert "TS-EXPR-ANSI-UNSTRUCTURED" in codes
    assert APPROXIMATE not in codes


@pytest.mark.parametrize("frame", [
    "ROWS 1 PRECEDING",
    "ROWS /* BETWEEN */ 1 PRECEDING",
    "ROWS BETWEEN 1 PRECEDING AND CURRENT ROW",
])
def test_only_a_single_bound_can_omit_the_end(frame):
    out, codes = _translate(f"SUM(x) OVER (ORDER BY d {frame})")
    assert out == "moving_sum ( [D::x] , 1 , 0 , [D::d] )"
    assert APPROXIMATE in codes


def test_an_unrelated_parse_error_is_not_a_frame_error():
    log = IssueLog()
    assert _translate_ansi_sql("SUM(", lambda key: ("D", key), log,
                               object_ref="metric:probe") is None
    assert "does not parse" in log.issues[0].message
    assert "window frame" not in log.issues[0].message
