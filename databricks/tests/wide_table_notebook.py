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

"""Write the wide table compliance suite as a notebook that runs on Databricks.

The unit tests compare the SQL text of each case. They cannot run it: only Databricks evaluates
a metric view. The notebook holds the data of the suite, the compiled SQL of each case that
returns rows, and the expected rows, so a person can run the suite on a workspace without this
repository. Every object that it creates is a temporary view, so a run leaves nothing in the
workspace. Each case runs twice: over the data of the suite, and over metric views that
`deploy` writes for the same data.

    uv run python tests/wide_table_notebook.py [output]

writes the notebook, by default to `wide_table_compliance.ipynb`. The notebook is not in the
repository: it changes with each change of the suite or of the compiler.
"""

import json
import sys
from pathlib import Path
from typing import Any

import sqlglot
import yaml
from conftest import (
    WIDE_TABLE,
    WIDE_TABLE_CASES,
    WideTableCase,
    needs_json_names,
    wide_table_case,
)
from sqlglot import exp

from ossie_databricks import compile_ossie_wide_table_query, deploy_ossie_model_to_databricks

_INTRO = """\
# Apache Ossie wide table compliance suite on Databricks

<!-- Licensed to the Apache Software Foundation (ASF) under the Apache License, Version 2.0. -->

This notebook runs the cases of the Apache Ossie wide table compliance suite
(`compliance/wide_table` of [apache/ossie](https://github.com/apache/ossie)) that return rows.
It holds everything that it needs: the data of the suite, the Databricks SQL that
`compile_ossie_wide_table_query` writes for each case, and the expected rows of the suite.

The cases that return rows in the JSON result binding (`executeJson`) are not in it: this
converter skips them, because the spec does not require engines to support that binding.

**Do not edit this notebook.** `databricks/tests/wide_table_notebook.py` of
[apache/ossie-converters](https://github.com/apache/ossie-converters) writes it.

To run it:

1. Import the notebook into a Databricks workspace.
2. Attach it to compute with Databricks Runtime 19.12 or later.
3. Run all cells. The last cell fails if a case fails.

Every object that the notebook creates is a temporary view: the data, named `retail_*` and
`stores_*`, and the metric views. They exist only in the session of the notebook, so a run
needs no catalog or schema, and leaves nothing in the workspace.

Each case runs twice:

- **data**: each dataset of the model reads the data of the suite.
- **metric views**: each dataset reads a metric view, named `mv_*`, that
  `deploy_ossie_model_to_databricks` wrote for the same data, and evaluates the measures of
  that view with `MEASURE()`.

Both runs have the same final query and the same expected rows. The suite compares rows as
multisets, and compares numbers by value: an approximate number is rounded to 2 decimal places
(`compliance/query/README.md`, "Comparing results").

The cases of the suite that raise an error have no SQL to run: the compiler raises the error.
`databricks/tests/test_query.py` checks them.
"""

_SETUP = """\
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

RESULTS = []


def canonical(value):
    \"\"\"A value in the form that the suite compares: a number by value, a NULL as None.\"\"\"
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float):
        # Halves away from zero, as the suite rounds an approximate number.
        value = Decimal(repr(value)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return str(value)
    return number if number.is_finite() else str(value)


def multiset(rows):
    return Counter(tuple(canonical(value) for value in row) for row in rows)


def run_case(name, views, query, columns, expected):
    \"\"\"Run a case over each kind of source, and record whether it gives the expected rows.\"\"\"
    for source, statements in views.items():
        try:
            for statement in statements:
                spark.sql(statement)
            result = spark.sql(query)
            rows = [tuple(row) for row in result.collect()]
            names = [column.lower() for column in result.columns]
            passed = names == [column.lower() for column in columns] and multiset(
                rows
            ) == multiset(expected)
            detail = "" if passed else f"expected {columns} {expected}, got {names} {rows}"
        except Exception as error:
            passed, detail = False, f"{type(error).__name__}: {error}"
        RESULTS.append((name, source, passed, detail))
        print(f"{'PASS' if passed else 'FAIL'}  {name} over {source}  {detail}")
"""

_SUMMARY = """\
failed = [result for result in RESULTS if not result[2]]
print(f"{len(RESULTS) - len(failed)} of {len(RESULTS)} runs passed")
for name, source, _, detail in failed:
    print(f"FAIL  {name} over {source}  {detail}")
assert not failed, f"{len(failed)} runs failed"
"""


def notebook() -> str:
    """The notebook, as the text of an `.ipynb` file."""
    cases = [
        case
        for case in map(wide_table_case, WIDE_TABLE_CASES)
        if case.error is None and not needs_json_names(case)
    ]
    data = sorted({case.data for case in cases})
    models = {case.model_path: case.model for case in cases}
    over_data = {path: _over_data(model) for path, model in models.items()}
    deployed = {path: _deploy(model) for path, model in over_data.items()}

    cells = [_markdown(_INTRO), _code(_SETUP)]
    cells.append(
        _markdown("## Data\n\nThe tables of `" + "`, `".join(data) + "`, as temporary views.")
    )
    cells.append(_code(_run_all([s for name in data for s in _data_statements(name)])))
    cells.append(
        _markdown(
            "## Metric views\n\nThe metric view of each dataset of each model, as "
            "`deploy_ossie_model_to_databricks` writes it."
        )
    )
    cells.append(_code(_run_all([s for _, views in deployed.values() for s in views])))
    cells.append(_markdown("## Cases"))
    for case in cases:
        cells += _case_cells(case, over_data[case.model_path], deployed[case.model_path][0])
    cells += [_markdown("## Summary"), _code(_SUMMARY)]
    document = {
        "cells": cells,
        "metadata": {"language_info": {"name": "python"}},
        "nbformat": 4,
        "nbformat_minor": 4,
    }
    return json.dumps(document, indent=1) + "\n"


def _view(table: exp.Table) -> str:
    """The name of the temporary view that holds a table of the suite."""
    return f"{table.db}_{table.name}"


def _data_statements(data: str) -> list[str]:
    """The Databricks statements that create a temporary view for each table of `<data>.sql`."""
    columns: dict[str, list[str]] = {}
    rows: dict[str, str] = {}
    text = (WIDE_TABLE / data / f"{data}.sql").read_text(encoding="utf-8")
    for statement in sqlglot.parse(text, read="duckdb"):
        if isinstance(statement, exp.Create) and statement.kind == "TABLE":
            columns[_view(statement.this.this)] = [
                f"CAST({column.name} AS {column.kind.sql(dialect='databricks')}) AS {column.name}"
                for column in statement.this.expressions
                if isinstance(column, exp.ColumnDef)
            ]
        elif isinstance(statement, exp.Insert):
            rows[_view(statement.this)] = statement.expression.sql(dialect="databricks")
    statements = []
    for view, casts in columns.items():
        names = ", ".join(cast.rsplit(" AS ", 1)[1] for cast in casts)
        # A table without rows has one row of NULLs, which the LIMIT removes.
        source = (
            f"{rows[view]} AS t({names})"
            if view in rows
            else f"VALUES ({', '.join(['NULL'] * len(casts))}) AS t({names}) LIMIT 0"
        )
        statements.append(
            f"CREATE OR REPLACE TEMPORARY VIEW {view} AS\nSELECT {', '.join(casts)}\nFROM {source}"
        )
    return statements


def _over_data(model: dict[str, Any]) -> dict[str, Any]:
    """The model, with each dataset on the temporary view of its table."""
    model = json.loads(json.dumps(model))
    for dataset in model["datasets"]:
        dataset["source"] = _view(exp.to_table(dataset["source"]))
    return model


def _deploy(model: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The model on the metric views of `deploy`, and the statements that create the views.

    `deploy` writes a Unity Catalog metric view, named after its dataset. The notebook creates
    it as a temporary view. Two models of the suite have a dataset of the same name, so each
    view takes the name `mv_<model>_<dataset>`.
    """
    result = deploy_ossie_model_to_databricks(model, catalog="c", schema="s")
    assert not result.warnings, result.warnings
    files = result.value
    deployed = yaml.safe_load(files[f"{model['name']}.ossie.yaml"])
    statements = []
    for dataset in deployed["datasets"]:
        assert dataset["source"] == f"c.s.{dataset['name']}"
        dataset["source"] = f"mv_{model['name']}_{dataset['name']}"
        definition = files[f"metric_views/{dataset['name']}.yaml"].split("\n", 1)[1]
        statements.append(
            f"CREATE OR REPLACE TEMPORARY VIEW {dataset['source']} "
            f"WITH METRICS LANGUAGE YAML AS $$\n{definition}$$"
        )
    return deployed, statements


def _case_cells(
    case: WideTableCase, data: dict[str, Any], views: dict[str, Any]
) -> list[dict[str, Any]]:
    title, *rest = case.comment
    query = json.dumps(case.query, indent=2)
    # The question and the sections of the specification are paragraphs of their own.
    body = "\n".join(
        f"\n{line}" if line.startswith(("Question:", "Spec:")) else line for line in rest
    )
    description = f"### {title}\n{body}\n\n```json\n{query}\n```"
    compiled = {
        "data": compile_ossie_wide_table_query(data, case.query),
        "metric views": compile_ossie_wide_table_query(views, case.query),
    }
    assert not any(result.warnings for result in compiled.values())
    final = {result.value[-1] for result in compiled.values()}
    assert len(final) == 1, f"{case.name}: the final query depends on the sources"
    lines = [f'run_case(\n    "{case.name}",\n    views={{']
    for source, result in compiled.items():
        lines.append(f'        "{source}": [')
        lines += [f"            {_literal(statement)}," for statement in result.value[:-1]]
        lines.append("        ],")
    lines += [
        "    },",
        f"    query={_literal(final.pop())},",
        f"    columns={case.columns!r},",
        f"    expected={case.rows!r},",
        ")",
    ]
    return [_markdown(description), _code("\n".join(lines) + "\n")]


def _run_all(statements: list[str]) -> str:
    lines = [f"    {_literal(statement)}," for statement in statements]
    return "for statement in [\n" + "\n".join(lines) + "\n]:\n    spark.sql(statement)\n"


def _literal(text: str) -> str:
    """`text` as a raw Python string literal."""
    assert '"""' not in text and not text.endswith(('"', "\\")), text
    return f'r"""{text}"""'


def _markdown(text: str) -> dict[str, Any]:
    return {"cell_type": "markdown", "metadata": {}, "source": text.splitlines(keepends=True)}


def _code(text: str) -> dict[str, Any]:
    return {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": text.splitlines(keepends=True),
    }


if __name__ == "__main__":
    output = Path(sys.argv[1] if len(sys.argv) > 1 else "wide_table_compliance.ipynb")
    output.write_text(notebook(), encoding="utf-8")
    print(f"wrote {output}")
