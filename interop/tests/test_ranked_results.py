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

"""Compare account IDs selected from two metrics whose scores can agree within tolerance.

Ranking belongs to the consuming query. The metric parser still sees only aggregates.
The four-place cast models one rounding policy, independent of any vendor runtime.
"""

from contextlib import closing
from decimal import Decimal

import pytest

from interop import portability_execution as execute

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

FIXED = "CAST(SUM(sales.amount) * 0.3 AS DECIMAL(18, 4))"
FLOATING = "CAST(SUM(sales.amount) AS DOUBLE) * 0.3"


def _model(sql):
    fields = [
        {"name": name, "datatype": kind, "expression": {"sql": name}}
        for name, kind in [("account_id", "String"), ("amount", "Decimal")]
    ]
    return {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [{"name": "sales", "source": "sales", "fields": fields}],
        "metrics": [{"name": "score", "expression": {"sql": sql}}],
    }


def _side(sql):
    model = _model(sql)
    return execute._prepare(
        model, "score", model["metrics"][0]["expression"], None, None
    )


@pytest.mark.parametrize(
    ("amount_a", "amount_b", "winners"),
    [
        ("1000000.0001", "1000000.0000", ["A"]),
        ("1000000.0000", "1000000.0001", ["B"]),
        ("1000000.0000", "1000000.0000", ["A", "B"]),
    ],
)
def test_rank_one_membership_with_close_scores(amount_a, amount_b, winners):
    rows = [("B", Decimal(amount_b)), ("A", Decimal(amount_a))]
    left, right = _side(FIXED), _side(FLOATING)
    runner = execute._Runner(duckdb, left.columns, rows, left, right)
    reports = []
    with closing(runner.con) as con:
        for view in ("authored_view", "returned_view"):
            reports.append(
                con.execute(
                    f"""
                    WITH scores AS (
                        SELECT account_id, {runner.sides[view].metric_sql} AS score
                        FROM {view}
                        GROUP BY account_id
                    )
                    SELECT account_id, score, RANK() OVER (ORDER BY score DESC)
                    FROM scores
                    ORDER BY account_id
                    """
                ).fetchall()
            )

    fixed, floating = reports
    assert [r[0] for r in fixed] == [r[0] for r in floating] == ["A", "B"]
    assert all(execute._same(a[1], b[1]) for a, b in zip(fixed, floating))
    assert [account for account, _, rank in fixed if rank == 1] == ["A", "B"]
    assert [account for account, _, rank in floating if rank == 1] == winners
