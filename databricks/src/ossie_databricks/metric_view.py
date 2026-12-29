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

"""Metric view definitions: build one from an Ossie dataset, and read one.

Name resolution in metric view expressions:
https://docs.databricks.com/aws/en/metric-views/data-modeling/
"""

import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from sqlglot import exp

from ossie_databricks import _ossie
from ossie_databricks.expressions import (
    DATABRICKS,
    OSSIE,
    Untranslatable,
    has_window,
    measure_names,
    parse,
    translate,
)
from ossie_databricks.result import ConversionError, Result, WarningCode

VERSION = "1.1"

# Metric view limits for agent metadata.
_MAX_SYNONYMS = 10
_MAX_TEXT = 255

# In a metric view expression, `source` qualifies a column of the source.
_SOURCE = "source"

_REGULAR = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")

Rename = Callable[[exp.Column], exp.Expression | None]


def renamed(tree: exp.Expression, rename: Rename) -> exp.Expression:
    def visit(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            return rename(node) or node
        return node

    return tree.transform(visit)


def name_key(name: str) -> str:
    """The normalized form of a name of the model, which has no quotes (Layer 1)."""
    return name.upper() if _REGULAR.fullmatch(name) else name


def one_name_on_databricks(names: Iterable[str]) -> list[str]:
    """Each pair of names that Databricks reads as one name, as `<first> and <second>`.

    Ossie compares a name that is not a regular identifier with regard to case. Databricks
    compares every name without regard to case.
    """
    seen: dict[str, str] = {}
    pairs = []
    for name in names:
        first = seen.setdefault(name.lower(), name)
        if first is not name:
            pairs.append(f"{first} and {name}")
    return pairs


def _entries(expression: Mapping[str, Any]) -> dict[str, str]:
    return {
        entry["dialect"]: entry["expression"]
        for entry in expression.get("nonportable_dialects") or []
    }


def from_dataset(dataset: Mapping[str, Any], result: Result) -> dict[str, Any]:
    """The metric view of an Ossie dataset: each field is a dimension, each metric a measure.

    The expression of a dimension or a measure is the `DATABRICKS` entry, as it is written, or
    else `sql`, the portable expression, translated. Another entry of `nonportable_dialects` is
    not read: its meaning is the meaning of its dialect. Raises `ConversionError` when
    Databricks cannot evaluate a field or a metric, or cannot give its names their Ossie
    meaning. So the metric view is never incomplete, and never has an expression with another
    meaning.

    Names: in Ossie each name of a field expression is a column of the source, and an
    unqualified name of a dataset metric is a field (the Ossie validator checks that it is
    one). In this metric view each field is a dimension, a measure reads a dimension before a
    source column of the same name, and a name of a dimension that is also another member is
    written `source.<column>`.
    """
    if not isinstance(dataset["source"], str):
        raise ConversionError(
            f"Dataset {dataset['name']!r} requires a source string for Databricks export"
        )
    view: dict[str, Any] = {
        "version": VERSION,
        "source": dataset["source"].strip().removesuffix(";").rstrip(),
    }
    if dataset.get("description"):
        view["comment"] = dataset["description"]
    fields = dataset.get("fields") or []
    metrics = dataset.get("metrics") or []
    # Databricks compares names without regard to case.
    members = {item["name"].lower() for item in [*fields, *metrics]}
    problems = [
        f"{pair} are one name on Databricks"
        for pair in one_name_on_databricks(item["name"] for item in [*fields, *metrics])
    ]

    def dimension_input(own: str) -> Rename:
        # In Ossie each name of a field expression is a column of the source. In a dimension,
        # a name is an earlier dimension first.
        def rename(column: exp.Column) -> exp.Expression | None:
            if column.table or column.name.lower() not in members - {own.lower()}:
                return None
            return exp.Column(this=column.this.copy(), table=exp.to_identifier(_SOURCE))

        return rename

    def measure_input(column: exp.Column) -> exp.Expression | None:
        # Inside a metric view the dataset is implicit. An unqualified name of a dataset
        # metric is a field of the dataset, which the Ossie validator checks. A measure reads
        # the name in the same way, because each field is a dimension of the view. The `source`
        # qualifier is a source column even when the dataset is named `source` (spec rule 2).
        if column.table.lower() == _SOURCE:
            return None
        return exp.column(column.name) if column.table == dataset["name"] else None

    def expr(obj: Mapping[str, Any], kind: str, rename: Rename) -> str | None:
        path = f"{kind}[{obj['name']}]"
        entries = _entries(obj["expression"])
        try:
            if DATABRICKS in entries:
                return entries[DATABRICKS]
            if obj["expression"].get("sql"):
                tree = parse(obj["expression"]["sql"], OSSIE)
                return translate(renamed(tree, rename), DATABRICKS)
        except Untranslatable as error:
            problems.append(f"{path}: {error}")
            return None
        unread = ", ".join(entries)
        problems.append(
            f"{path}: no DATABRICKS entry and no sql"
            + (f"; the {unread} text is not read as Databricks SQL" if unread else "")
        )
        return None

    dimensions, measures = [], []
    for kind, objects, rename, items in (
        ("fields", fields, dimension_input, dimensions),
        ("metrics", metrics, lambda own: measure_input, measures),
    ):
        for obj in objects:
            if obj["name"].lower() == _SOURCE:
                problems.append(
                    f"{kind}[{obj['name']}]: Databricks reads this name as the source of the view"
                )
            text = expr(obj, kind, rename(obj["name"]))
            if text is not None:
                path = f"datasets[{dataset['name']}].{kind}[{obj['name']}]"
                items.append(_item(obj, text, path, result))
    if problems:
        raise ConversionError(
            f"dataset {dataset['name']} has no metric view:\n  " + "\n  ".join(problems)
        )
    if dimensions:
        view["dimensions"] = dimensions
    if measures:
        view["measures"] = measures
    return view


def _item(obj: Mapping[str, Any], expr: str, path: str, result: Result) -> dict[str, Any]:
    item: dict[str, Any] = {"name": obj["name"], "expr": expr}
    if obj.get("description"):
        item["comment"] = obj["description"]
    title = obj.get("display_name")
    if title:
        item["display_name"] = title[:_MAX_TEXT]
        if len(title) > _MAX_TEXT:
            result.warn(
                WarningCode.DISPLAY_NAME_TRUNCATED,
                path,
                f"a metric view keeps only the first {_MAX_TEXT} characters of the display name",
            )
    ai_context = obj.get("ai_context")
    synonyms = ai_context.get("synonyms") if isinstance(ai_context, dict) else None
    if synonyms:
        kept = [synonym[:_MAX_TEXT] for synonym in synonyms[:_MAX_SYNONYMS]]
        if kept != synonyms:
            result.warn(
                WarningCode.SYNONYMS_TRUNCATED,
                path,
                f"a metric view keeps at most {_MAX_SYNONYMS} synonyms of {_MAX_TEXT} characters",
            )
        item["synonyms"] = kept
    return item


def load(definition: str | Mapping[str, Any]) -> dict[str, Any]:
    view = _ossie.load(definition)
    # YAML reads `version: 1.1` as a number.
    if str(view.get("version")) != VERSION:
        raise ConversionError(
            f"metric view version {view.get('version')!r} is not supported; only {VERSION} is"
        )
    if not isinstance(view.get("source"), str):
        raise ConversionError("a metric view needs a source")
    for parameter in view.get("parameters") or []:
        if "default" not in parameter:
            raise ConversionError(
                f"the parameter {parameter['name']} has no default, so the metric view has no "
                "value without one"
            )
    return view


def parameter_values(view: Mapping[str, Any]) -> dict[str, exp.Expression]:
    """Each parameter default as a literal."""
    values = {}
    for parameter in view.get("parameters") or []:
        default = parameter["default"]
        if isinstance(default, bool):
            values[parameter["name"]] = exp.Boolean(this=default)
        elif isinstance(default, int | float):
            values[parameter["name"]] = exp.Literal.number(default)
        else:
            values[parameter["name"]] = exp.Literal.string(str(default))
    return values


def portable_sql(text: str, rename: Rename) -> str:
    """The OSSIE_SQL_2026 form of a Databricks expression, with its columns renamed."""
    tree = parse(text, DATABRICKS)
    if measure_names(tree):
        raise Untranslatable("it reads another measure")
    if has_window(tree):
        raise Untranslatable("it has a window function")
    return translate(renamed(tree, rename), OSSIE)
