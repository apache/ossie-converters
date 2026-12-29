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

"""Access to the Ossie checkout: its validator, its YAML loader, and its dialect table.

The package reuses `validation/validate.py` instead of re-implementing Ossie's checks. The
validator comes from `$OSSIE_REPO`, the installed bundle, or the source checkout.
"""

import difflib
import importlib.util
import os
import sys
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml
from sqlglot import exp

from ossie_databricks.result import ConversionError


@cache
def _validator() -> ModuleType:
    here = Path(__file__).resolve()
    candidates = [
        os.environ.get("OSSIE_REPO"),
        here.parent / "_vendor" / "ossie",
        here.parents[3] / "ossie",
    ]
    for root in filter(None, candidates):
        script = Path(root) / "validation" / "validate.py"
        if script.is_file():
            spec = importlib.util.spec_from_file_location("ossie_validate", script)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return module
    raise ConversionError(
        "cannot find an apache/ossie checkout: set OSSIE_REPO to its root directory"
    )


def load(source: str | Mapping[str, Any]) -> dict[str, Any]:
    """Read a YAML document, rejecting duplicate keys as the Ossie validator does."""
    if isinstance(source, Mapping):
        return dict(source)
    try:
        data = yaml.load(source, Loader=_validator().UniqueKeyLoader)
    except yaml.YAMLError as error:
        raise ConversionError(f"invalid YAML: {error}") from error
    if not isinstance(data, dict):
        raise ConversionError("the document is not a YAML mapping")
    return data


class _Dumper(yaml.SafeDumper):
    """Writes multi-line text, such as a query source, as a block."""


_Dumper.add_representer(
    str,
    lambda dumper, text: dumper.represent_scalar(
        "tag:yaml.org,2002:str", text, style="|" if "\n" in text else None
    ),
)


def dump(data: Mapping[str, Any]) -> str:
    return yaml.dump(dict(data), Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)


@cache
def _schema() -> dict[str, Any]:
    module = _validator()
    schema = module.load_schema_or_report(module.default_schema_path())
    if schema is None:
        raise ConversionError("the Ossie checkout has no readable core-spec/ossie-schema.json")
    return schema


def spec_version() -> str:
    return _schema()["properties"]["version"]["const"]


def validate(model: Mapping[str, Any]) -> list[str]:
    """The errors that the Ossie validator reports for `model`. Its warnings are left out."""
    module = _validator()
    return [
        str(error)
        for error in module.validate_document(dict(model), _schema())
        if not isinstance(error, module.ValidationWarning)
    ]


def check(model: Mapping[str, Any], what: str) -> None:
    errors = validate(model)
    if errors:
        raise ConversionError(f"{what} is not a valid Ossie model:\n  " + "\n  ".join(errors))


def unknown_dialect_message(dialect: str) -> str | None:
    """Why a dialect name the Ossie validator does not know is not read, or None for a known one.

    As in the validator, only a close match is suggested, so a new dialect gets no spurious hint.
    """
    known = _validator().KNOWN_DIALECTS
    if dialect in known:
        return None
    message = f"{dialect} is not a dialect Ossie knows"
    suggestion = difflib.get_close_matches(dialect, known, n=1, cutoff=0.8)
    return message + (f"; did you mean {suggestion[0]}?" if suggestion else "")


def sql_expression_tree(text: str, dialect: str) -> exp.Expression | None:
    """Parse only SQL dialects understood by the Ossie validator."""
    module = _validator()
    if dialect not in module.SQLGLOT_DIALECTS:
        return None
    return module.parse_tree(text, dialect, "dataset metric")


def _databricks_measure_argument_problem(
    arg: exp.Expression | None,
    fields: dict[str, set[str]],
    dataset_metrics: dict[str, set[str]],
    model_metrics: dict[str, str],
) -> str | None:
    """Why a MEASURE argument is not a single dataset.metric reference."""
    expected = "MEASURE takes a single dataset.metric reference to a dataset-scoped metric"
    if not isinstance(arg, exp.Column) or isinstance(arg.this, exp.Star) or arg.db:
        return f"MEASURE({arg.sql() if arg else ''}): {expected}"
    name, table = arg.name.casefold(), (arg.table or "").casefold()
    written = arg.sql(dialect="databricks")
    if not arg.table:
        if name in model_metrics:
            return (
                f"MEASURE({written}) names the model-scoped metric "
                f"'{model_metrics[name]}'; {expected}"
            )
        return f"MEASURE({written}) is not qualified; {expected}"
    if table not in fields:
        return f"MEASURE({written}) references unknown dataset '{arg.table}'"
    if name in dataset_metrics.get(table, set()):
        return None
    if name in fields[table]:
        return f"MEASURE({written}) names a field, and fields are never measures; {expected}"
    return (
        f"MEASURE({written}): '{arg.name}' is not a dataset-scoped metric of dataset '{arg.table}'"
    )


def model_metric_reference_problems(model: Mapping[str, Any]) -> list[str]:
    """Core reference diagnostics against the members exposed by generated views.

    The core checker recognizes measure evaluation only through portable AGG.
    Check native MEASURE arguments against that same measure namespace, then
    check the remaining expression against dimensions without widening it.
    """
    module = _validator()
    fields = module.declared_fields(model, "DATABRICKS")
    measures = module.declared_dataset_metrics(model, "DATABRICKS")
    metric_names = {
        metric["name"].casefold(): metric["name"] for metric in model.get("metrics") or []
    }
    problems = []
    for metric in model.get("metrics") or []:
        for expression in module.read_expressions(metric, "model_metric"):
            text = expression.text
            if expression.dialect == "DATABRICKS":
                context = expression.context(model.get("name", "<unnamed>"))
                tree = module.parse_tree(text, expression.dialect, context)
                if tree is None:
                    continue  # Input SQL validation already reports parse errors.
                for call in tree.find_all(exp.Anonymous):
                    if call.name.upper() != "MEASURE" or (
                        isinstance(call.parent, exp.Dot) and call.parent.expression is call
                    ):
                        continue
                    argument = call.expressions[0] if len(call.expressions) == 1 else None
                    problem = _databricks_measure_argument_problem(
                        argument, fields, measures, metric_names
                    )
                    if problem:
                        problems.append(f"[Reference] {context}: {problem}")
                    # Mask only the checked argument. Keep function syntax so
                    # FILTER/OVER still parse and their field references are checked.
                    call.set("expressions", [exp.Literal.number(0)])
                text = tree.sql(dialect="databricks")
            if expression.dialect == module.PORTABLE_DIALECT:
                probe_expression = {"sql": text}
            else:
                entry = {"dialect": expression.dialect, "expression": text}
                probe_expression = {"nonportable_dialects": [entry]}
            probe_metric = {**metric, "expression": probe_expression}
            probe = {**model, "metrics": [probe_metric]}
            problems.extend(str(finding) for finding in module.validate_metric_references(probe))
    return problems


def key_reference_problems(model: Mapping[str, Any]) -> list[str]:
    """Missing fields in primary/unique keys or either end of a relationship."""
    module = _validator()
    return [
        str(finding)
        for finding in module.validate_references(dict(model))
        if not isinstance(finding, module.ValidationWarning)
    ]
