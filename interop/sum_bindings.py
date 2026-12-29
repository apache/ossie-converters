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

"""Resolve direct sums on one table, independently of converter metadata."""

import re

import sqlglot
import yaml
from sqlglot import exp

from .manifest import UniqueLoader


def _index(items, key="name"):
    result = {}
    for item in items:
        name = item[key]
        if not isinstance(name, str) or not name or name in result:
            raise ValueError(f"missing or duplicate {key}: {name!r}")
        result[name] = item
    return result


def _physical_column(sql):
    (column,) = sqlglot.parse(sql)
    if (
        not isinstance(column, exp.Column)
        or len(column.parts) != 1
        or not isinstance(column.this, exp.Identifier)
    ):
        raise ValueError(f"expected a physical column: {sql!r}")
    return column.name if column.this.quoted else column.name.lower()


def _matches(identifier, name):
    if identifier.quoted:
        return identifier.name == name
    return identifier.name.lower() == name.lower()


def ossie(data):
    (dataset,) = data["datasets"]
    if dataset.get("metrics") or data.get("relationships"):
        raise ValueError("expected one dataset with model-level metrics")
    fields = _index(dataset["fields"])
    bindings = {}
    for name, metric in _index(data["metrics"]).items():
        (tree,) = sqlglot.parse(metric["expression"]["sql"])
        if not isinstance(tree, exp.Sum) or not isinstance(tree.this, exp.Column):
            raise TypeError(f"{name}: expected SUM(dataset.field)")
        ref = tree.this
        if (
            len(ref.parts) != 2
            or not isinstance(ref.this, exp.Identifier)
            or not _matches(ref.args["table"], dataset["name"])
        ):
            raise ValueError(f"{name}: unexpected dataset reference {ref.sql()}")
        # Reimport can rename fields. Resolve exactly one current logical name.
        matches = [item for key, item in fields.items() if _matches(ref.this, key)]
        if len(matches) != 1:
            raise ValueError(
                f"{name}: expected one field for {ref.sql()}, found {len(matches)}"
            )
        field = matches[0]
        bindings[name] = (tree.key, _physical_column(field["expression"]["sql"]))
    return dataset["source"], bindings


def dbt(data):
    (model,) = data["semantic_models"]
    bindings = {}
    for name, metric in _index(data["metrics"]).items():
        params = metric["type_params"]
        agg = params["metric_aggregation_params"]
        if (
            metric["type"] != "simple"
            or metric.get("filter")
            or params.get("input_measures")
            or params.get("join_to_timespine")
            or agg.get("non_additive_dimension")
            or agg["semantic_model"] != model["name"]
        ):
            raise ValueError(f"{name}: expected a simple metric on {model['name']}")
        # expr already names the physical column, even for aliased dimensions.
        bindings[name] = (agg["agg"].lower(), _physical_column(params["expr"]))
    return model, bindings


def _tml(path, kind):
    (file,) = path.glob(f"*.{kind}.tml")
    return yaml.load(file.read_text(encoding="utf-8"), Loader=UniqueLoader)[kind]


def thoughtspot(path):
    table = _tml(path, "table")
    model = _tml(path, "model")
    (owner,) = model["model_tables"]
    if owner["name"] != table["name"] or owner.get("joins") or model.get("joins"):
        raise ValueError("expected a model over the single TML Table")
    parts = [table[key] for key in ("db", "schema", "db_table")]
    if any(not re.fullmatch(r"[A-Za-z_]\w*", part) for part in parts):
        raise ValueError("expected simple TML table identifiers")
    fields = _index(table["columns"])
    formulas = _index(model["formulas"], "id")
    measures = _index(
        c for c in model["columns"] if c["properties"]["column_type"] == "MEASURE"
    )
    bindings = {}
    for name, measure in measures.items():
        expr = formulas[measure["formula_id"]]["expr"]
        call = re.fullmatch(
            r"\s*([A-Za-z]+)\s*\(\s*\[([^:\]]+)::([^\]]+)\]\s*\)\s*", expr
        )
        if not call or call[2] != table["name"]:
            raise ValueError(f"{name}: expected one local TML aggregate, got {expr!r}")
        function = call[1].lower()
        if measure["properties"]["aggregation"].lower() != function:
            raise ValueError(f"{name}: inconsistent TML aggregation")
        bindings[name] = (function, fields[call[3]]["db_column_name"])
    return parts, bindings
