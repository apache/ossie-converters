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

"""The notebook of the wide table compliance suite, which `wide_table_notebook.py` writes.

These tests do not run the SQL of the notebook: only Databricks does. They check that its
cells create temporary views only, and judge a result as the suite does.
"""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import JSON_BINDING, WIDE_TABLE_CASES, wide_table_case
from wide_table_notebook import notebook

from ossie_databricks import compile_ossie_wide_table_query

# The cases that return rows in the SQL result binding; the JSON binding is skipped (test_query).
CASES = [
    case
    for case in map(wide_table_case, WIDE_TABLE_CASES)
    if case.error is None and case.binding != JSON_BINDING
]


def _typed(cell: str | None) -> Any:
    """A cell of an expected table, as the value that Databricks returns."""
    if cell is None:
        return None
    try:
        return int(cell)
    except ValueError:
        pass
    try:
        # More digits than the suite prints: the notebook rounds an approximate number.
        return float(cell) + 0.001
    except ValueError:
        return cell


class _Spark:
    """Answers the final query of each case with the expected rows of the case.

    The rows are in another order, the numbers are numbers, and the column names are in upper
    case, which the suite does not compare. `wrong` names a case that gets an extra row.
    """

    def __init__(self, wrong: str | None = None) -> None:
        self.statements: list[str] = []
        self.answers = {}
        for case in CASES:
            rows = [tuple(_typed(cell) for cell in row) for row in reversed(case.rows)]
            if case.name == wrong:
                rows.append(rows[0])
            final = compile_ossie_wide_table_query(case.model, case.query).value[-1]
            self.answers[final] = SimpleNamespace(
                columns=[column.upper() for column in case.columns], collect=lambda rows=rows: rows
            )

    def sql(self, statement: str) -> Any:
        self.statements.append(statement)
        return self.answers.get(statement)


def _run(spark: _Spark) -> dict[str, Any]:
    """Run the code cells of the notebook; the names that they define."""
    names: dict[str, Any] = {"spark": spark}
    for cell in json.loads(notebook())["cells"]:
        if cell["cell_type"] == "code":
            exec("".join(cell["source"]), names)
    return names


def test_notebook_passes_on_the_expected_rows():
    spark = _Spark()
    names = _run(spark)

    assert [result[:3] for result in names["RESULTS"]] == [
        (case.name, source, True) for case in CASES for source in ("data", "metric views")
    ]
    # A run leaves nothing in the workspace: each statement is a temporary view or a query.
    created = [s for s in spark.statements if s not in spark.answers]
    assert all(s.startswith("CREATE OR REPLACE TEMPORARY VIEW ") for s in created)
    assert (
        "CREATE OR REPLACE TEMPORARY VIEW retail_tickets AS\n"
        "SELECT CAST(ticket_id AS STRING) AS ticket_id\n"
        "FROM VALUES (NULL) AS t(ticket_id) LIMIT 0"
    ) in created
    # A dataset of a deployed model reads its metric view, and evaluates the measures of it.
    assert any(
        s.startswith("CREATE OR REPLACE TEMPORARY VIEW retail_model__orders ")
        and "source: mv_retail_model_orders\n" in s
        and "expr: MEASURE(source.total_revenue)\n" in s
        for s in created
    )


def test_notebook_fails_on_other_rows():
    with pytest.raises(AssertionError, match="2 runs failed"):
        _run(_Spark(wrong="a02_count_empty_input"))
