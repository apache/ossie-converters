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

from __future__ import annotations

from ossie_metabase._common import expression_block, portable_sql, qualify_aggregate_sql


def test_expression_block_uses_top_level_sql():
    assert expression_block("SUM(TOTAL)") == {"sql": "SUM(TOTAL)"}


def test_portable_sql_prefers_top_level():
    expr = {
        "sql": "SUM(orders.TOTAL)",
        "nonportable_dialects": [
            {"dialect": "BIGQUERY", "expression": "SUM(TOTAL)"},
            {"dialect": "ANSI_SQL", "expression": "SUM(TOTAL)"},
        ],
    }
    assert portable_sql(expr) == "SUM(orders.TOTAL)"


def test_portable_sql_ignores_opaque_dialects():
    assert (
        portable_sql(
            {"nonportable_dialects": [{"dialect": "BIGQUERY", "expression": "SUM(TOTAL)"}]}
        )
        is None
    )
    assert (
        portable_sql(
            {
                "nonportable_dialects": [
                    {"dialect": "OSSIE_SQL_2026", "expression": "SUM(TOTAL)"},
                ]
            }
        )
        is None
    )


def test_portable_sql_accepts_ansi_sql_interop():
    assert (
        portable_sql(
            {
                "nonportable_dialects": [
                    {"dialect": "ANSI_SQL", "expression": "SUM(TOTAL)"},
                ]
            }
        )
        == "SUM(TOTAL)"
    )
    assert (
        portable_sql(
            {
                "nonportable_dialects": [
                    {"dialect": "OSSIE_SQL_2026", "expression": "SUM(TOTAL)"},
                    {"dialect": "ANSI_SQL", "expression": "SUM(amount)"},
                ]
            }
        )
        == "SUM(amount)"
    )


def test_qualify_aggregate_sql():
    assert qualify_aggregate_sql("SUM(TOTAL)", "orders") == "SUM(orders.TOTAL)"
    assert qualify_aggregate_sql("COUNT(*)", "orders") == "COUNT(*)"
    assert (
        qualify_aggregate_sql("COUNT(DISTINCT ID)", "orders")
        == "COUNT(DISTINCT orders.ID)"
    )
    assert qualify_aggregate_sql("SUM(orders.TOTAL)", "orders") == "SUM(orders.TOTAL)"
