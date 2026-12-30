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

import copy
import json
import os
import re
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from ossie_databricks import _ossie
from ossie_databricks.expressions import DATABRICKS, OSSIE, parse, translate

FIXTURES = Path(__file__).parent / "fixtures"
_LICENSE = (Path(__file__).parent.parent / "pyproject.toml").read_text().split("\n\n")[0]


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def ossie_root() -> Path:
    return Path(_ossie._validator().__file__).resolve().parents[1]


class WideTableCase(NamedTuple):
    """A case of the wide table compliance suite (`compliance/wide_table/<name>.ost`)."""

    name: str
    # The lines of the comment that describes the case: its title, question, and rule.
    comment: list[str]
    # The data that the case connects to: `retail` or `stores`.
    data: str
    # The path of the model, relative to the suite.
    model_path: str
    model: dict[str, Any]
    query: dict[str, Any]
    # The call that runs the case: `executeLower` (SQL result binding) or `executeJson`.
    binding: str
    # The code that the case raises, or None for a case that returns rows.
    error: str | None
    # The header and the rows of the expected result; a NULL is None. Empty for a case with
    # the JSON result binding, whose expected result is JSON, which this reader does not parse.
    columns: list[str]
    rows: list[tuple[str | None, ...]]


WIDE_TABLE = ossie_root() / "compliance" / "wide_table"
WIDE_TABLE_CASES = sorted(WIDE_TABLE.glob("*.ost"))

# apache/ossie#881 lets the columns of a query have equal names, and removes
# E_NAME_COLLISION. The compiler still rejects equal output names with that code,
# so these cases, which return rows upstream, raise it here.
NAME_COLLISION_CASES = frozenset(
    {"a25_duplicate_output_names", "a26_duplicate_names_across_branches"}
)

# apache/ossie#778 added the cases with `executeJson`: the JSON result binding (spec 3.8.2),
# where a column is named by its reference. The spec does not require engines to support both
# name bindings (Chris, ossie-converters#481), so this converter skips the cases that depend on
# JSON names.
JSON_BINDING = "executeJson"
JSON_BINDING_SKIP = (
    "depends on the column names of the JSON result binding (apache/ossie#778, spec 3.8.2): the "
    "spec does not require engines to support it, so this converter skips it "
    "(ossie-converters#481)"
)
# The error that the JSON result binding raises for equal names (spec 3.8.2). It is not an error
# of Section 8.
JSON_NAME_COLLISION = "E_NAME_COLLISION"


def needs_json_names(case: WideTableCase) -> bool:
    """Whether a case depends on the column names of the JSON result binding.

    Those are the `executeJson` cases that return rows (a27, a28) or raise the binding's
    `E_NAME_COLLISION` (e29, e30). The compiler raises that code for e29 and e30 only because it
    still rejects equal SQL output names (see `NAME_COLLISION_CASES`), so they would pass for the
    wrong reason. The other `executeJson` cases raise an error of Section 8, which does not depend
    on the binding (e31), so they run.
    """
    return case.binding == JSON_BINDING and case.error in (None, JSON_NAME_COLLISION)


def wide_table_case(path: Path) -> WideTableCase:
    return wide_table_cases(path)[0]


def wide_table_cases(path: Path) -> list[WideTableCase]:
    """Read every execution, including consecutive error cases without a blank line."""
    text = path.read_text(encoding="utf-8")
    model_path = re.search(r'modelFile\("[^"]*", "([^"]+)"\);', text).group(1)
    runs = re.findall(
        r'(executeLower|executeJson)\("[^"]*", (\{.*?\})\);\n(.*?)'
        r"(?=\n(?:\n|executeLower|executeJson)|\Z)",
        text,
        re.DOTALL,
    )
    assert runs, path
    return [
        _read_case(path, text, model_path, binding, query, expected, index)
        for index, (binding, query, expected) in enumerate(runs)
    ]


def _read_case(path, text, model_path, binding, query, expected, index):
    error = re.match(r"> error: (E_[A-Z_]+):", expected)
    code = "E_NAME_COLLISION" if path.stem in NAME_COLLISION_CASES else error and error.group(1)
    returns_table = code is None and binding != JSON_BINDING
    table = [
        [cell.strip() or None for cell in line.strip("|").split("|")]
        for line in expected.splitlines()
        if line.startswith("|") and not line.startswith(("|_}", "|}"))
    ]
    comment = re.search(r"# -{70,}\n((?:#.*\n)+?)# -{70,}\n", text).group(1)
    return WideTableCase(
        name=path.stem if index == 0 else f"{path.stem}_{index + 1}",
        comment=[line.removeprefix("#").removeprefix(" ") for line in comment.splitlines()],
        data=re.search(r'connect\("([^"]+)"\);', text).group(1),
        model_path=model_path,
        model=yaml.safe_load((path.parent / model_path).read_text(encoding="utf-8")),
        query=json.loads(query),
        binding=binding,
        error=code,
        columns=table[0] if returns_table else [],
        rows=[tuple(row) for row in table[1:]] if returns_table else [],
    )


def assert_golden(name: str, value: Any) -> None:
    """Compare `value` with `fixtures/expected/<name>.yaml`; UPDATE_GOLDEN=1 rewrites it."""
    path = FIXTURES / "expected" / f"{name}.yaml"
    if os.environ.get("UPDATE_GOLDEN"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{_LICENSE}\n\n{_ossie.dump(value)}", encoding="utf-8")
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == value


def warnings_of(result) -> list[str]:
    return [str(warning) for warning in result.warnings]


def databricks_only(model: dict[str, Any], model_metrics: bool = True) -> dict[str, Any]:
    """The model with each expression written only as a DATABRICKS entry.

    Without `model_metrics`, a model-scoped metric keeps its expression: Databricks has no
    object for it, and the query compiler reads its OSSIE_SQL_2026 expression only.
    """
    model = copy.deepcopy(model)
    owners = list(model.get("metrics") or []) if model_metrics else []
    for dataset in model["datasets"]:
        owners += [*dataset.get("fields", []), *dataset.get("metrics", [])]
    for owner in owners:
        # The portability fixtures write some expressions as an OSSIE_SQL_2026 or an ANSI_SQL
        # entry, in the language of `sql`.
        expression = owner["expression"]
        text = expression.get("sql") or next(
            entry["expression"]
            for entry in expression["nonportable_dialects"]
            if entry["dialect"] in (OSSIE, "ANSI_SQL")
        )
        databricks = translate(parse(text, OSSIE), DATABRICKS)
        owner["expression"] = {
            "nonportable_dialects": [{"dialect": DATABRICKS, "expression": databricks}]
        }
    return model
