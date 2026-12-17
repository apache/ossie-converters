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

"""Bounded assertions for expressions, dataset bindings, key roles, and table identity."""

import json
import re
from pathlib import Path

import lkml
import sqlglot
import yaml
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .manifest import ManifestError, UniqueLoader

_DIALECTS = {
    "ANSI_SQL": None,
    "OSSIE_SQL_2026": None,
    "DATABRICKS": "databricks",
    "SNOWFLAKE": "snowflake",
    "BIGQUERY": "bigquery",
    "CLICKHOUSE": "clickhouse",
    "POSTGRES": "postgres",
    "REDSHIFT": "redshift",
    "TRINO": "trino",
}


def _check(checks, path, expected, actual, error=None):
    checks.append(
        {
            "path": path,
            "expected": expected,
            "actual": actual,
            "grade": "FAIL" if error or actual != expected else "OK",
            "error": error,
        }
    )


def _result(checks):
    return {
        "grade": "FAIL" if any(check["grade"] == "FAIL" for check in checks) else "OK",
        "checks": checks,
    }


def _table(source):
    if not isinstance(source, str) or not source.strip():
        raise ValueError("missing physical source reference")
    tables = sqlglot.Dialect.get_or_raise("databricks").parse_into(exp.Table, source)
    if len(tables) != 1 or not isinstance(tables[0], exp.Table):
        raise ValueError("expected exactly one physical table reference")
    return tables[0]


def table_parts(source):
    table = _table(source)
    if (
        table.args.get("alias")
        or len(table.parts) not in (2, 3)
        or any(not isinstance(part, exp.Identifier) for part in table.parts)
    ):
        raise ValueError("expected a two- or three-part physical table reference")
    return [
        part.name if part.args.get("quoted") else part.name.lower()
        for part in table.parts
    ]


def _expression(sql, dialect, dataset, metric, *, require_qualifier=False):
    if dialect not in _DIALECTS:
        raise ValueError(f"unsupported expression dialect: {dialect}")
    statements = sqlglot.parse(sql, read=_DIALECTS[dialect])
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("expected exactly one SQL expression")
    tree = statements[0]
    if any(isinstance(node, exp.Query) for node in tree.walk()):
        raise ValueError("queries are outside the expression assertion scope")
    if dataset is None:
        return tree.sql(dialect="databricks", normalize=True, identify=True)
    for column in tree.find_all(exp.Column):
        qualifier = column.args.get("table")
        if require_qualifier and qualifier is None:
            raise ValueError(f"unqualified metric reference: {column.sql()}")
        # Ownership follows the same identifier rules as expression comparison:
        # unquoted spellings are case-insensitive; quoted names must match exactly.
        owned = qualifier is None or (
            qualifier.name == dataset
            if qualifier.args.get("quoted")
            else qualifier.name.lower() == dataset.lower()
        )
        if len(column.parts) > 2 or not owned:
            raise ValueError(f"unexpected dataset qualifier: {column.sql()}")
        column.set("table", exp.to_identifier(dataset) if metric else None)
    return tree.sql(dialect="databricks", normalize=True, identify=True)


def check_document(data, category, oracle, *, input_stage=False, native_dialect=None):
    if category == "portable-sql":
        return _check_portable_sql(
            data, oracle, input_stage=input_stage, native_dialect=native_dialect
        )
    checks = []
    if category == "sources":
        try:
            expected = sorted(table_parts(source) for source in oracle["sources"])
            actual = sorted(table_parts(ds.get("source")) for ds in data["datasets"])
            _check(checks, "datasets.sources", expected, actual)
        except (ValueError, SqlglotError) as error:
            _check(checks, "datasets.sources", oracle["sources"], None, str(error))
        return _result(checks)
    datasets = {ds["name"]: ds for ds in data["datasets"]}
    _check(checks, "datasets.names", sorted(oracle["datasets"]), sorted(datasets))
    if category == "keys":
        for name, expected in oracle["datasets"].items():
            actual = datasets.get(name, {})
            _check(
                checks,
                f"datasets.{name}.primary_key",
                sorted(expected["primary_key"]),
                sorted(actual.get("primary_key") or []),
            )
            _check(
                checks,
                f"datasets.{name}.unique_keys",
                sorted(sorted(key) for key in expected["unique_keys"]),
                sorted(sorted(key) for key in actual.get("unique_keys") or []),
            )
            # These fixtures explicitly expose their key columns. A copied key
            # declaration must not hide the loss of those field definitions.
            required = set(expected["primary_key"]) | {
                col for key in expected["unique_keys"] for col in key
            }
            fields = {field["name"] for field in actual.get("fields") or []}
            _check(
                checks,
                f"datasets.{name}.key_fields",
                sorted(required),
                sorted(required & fields),
            )
        return _result(checks)
    dataset = next(iter(oracle["datasets"]))
    metrics = {metric["name"]: metric for metric in data.get("metrics") or []}
    _check(checks, "metrics.names", sorted(oracle["metrics"]), sorted(metrics))
    elements = []
    for name, fields in oracle["datasets"].items():
        actual_fields = {
            field["name"]: field for field in datasets.get(name, {}).get("fields") or []
        }
        _check(checks, f"datasets.{name}.fields", sorted(fields), sorted(actual_fields))
        elements += [
            (f"datasets.{name}.fields.{field}", sql, actual_fields.get(field), False)
            for field, sql in fields.items()
        ]
    elements += [
        (f"metrics.{name}", sql, metrics.get(name), True)
        for name, sql in oracle["metrics"].items()
    ]
    for path, expected_sql, element, metric in elements:
        expression = (element or {}).get("expression", {})
        dialects = list(expression.get("nonportable_dialects") or [])
        # The primary `sql` slot is the OSSIE_SQL_2026 form. A converter may fill it instead
        # of leaving an OSSIE_SQL_2026 dialect entry, so treat it as one for the comparison.
        if expression.get("sql"):
            dialects.append({"dialect": "OSSIE_SQL_2026", "expression": expression["sql"]})
        if input_stage:
            _check(
                checks,
                path + ".nonportable_dialects",
                [oracle["dialect"]],
                [item["dialect"] for item in dialects],
            )
        try:
            expected = _expression(expected_sql, oracle["dialect"], dataset, metric)
            if not input_stage and native_dialect is not None:
                dialects = [
                    item for item in dialects if item["dialect"] != native_dialect
                ]
            if not dialects:
                _check(
                    checks, path + ".expression", expected, None, "missing expression"
                )
            for index, item in enumerate(dialects):
                actual = _expression(
                    item["expression"], item["dialect"], dataset, metric
                )
                _check(checks, f"{path}.expression[{index}]", expected, actual)
        except (ValueError, SqlglotError) as error:
            _check(checks, path + ".expression", expected_sql, None, str(error))
    return _result(checks)


def _check_portable_sql(data, oracle, *, input_stage, native_dialect):
    checks = []
    datasets = {dataset["name"]: dataset for dataset in data["datasets"]}
    _check(checks, "datasets.names", sorted(oracle["datasets"]), sorted(datasets))
    input_form = oracle["input_form"] if input_stage else None
    for name, expected in oracle["datasets"].items():
        actual = datasets.get(name, {})
        path = f"datasets.{name}"
        try:
            _check(
                checks,
                path + ".source",
                table_parts(expected["source"]),
                table_parts(actual.get("source")),
            )
        except (ValueError, SqlglotError) as error:
            _check(
                checks,
                path + ".source",
                expected["source"],
                actual.get("source"),
                str(error),
            )
        fields = {field["name"]: field for field in actual.get("fields") or []}
        _check(checks, path + ".fields", sorted(expected["fields"]), sorted(fields))
        for field, sql in expected["fields"].items():
            _check_portable_expression(
                checks,
                f"{path}.fields.{field}",
                fields.get(field),
                sql,
                name,
                input_form=input_form,
                native_dialect=native_dialect,
            )

    metrics = [(None, metric) for metric in data.get("metrics") or []]
    for name, dataset in datasets.items():
        metrics.extend((name, metric) for metric in dataset.get("metrics") or [])
    _check(
        checks,
        "metrics.names",
        sorted(oracle["metrics"]),
        sorted(metric["name"] for _, metric in metrics),
    )
    by_name = {metric["name"]: (scope, metric) for scope, metric in metrics}
    for name, expected in oracle["metrics"].items():
        scope, metric = by_name.get(name, (None, None))
        path = f"metrics.{name}"
        if scope is not None:
            _check(checks, path + ".dataset", expected["dataset"], scope)
        _check_portable_expression(
            checks,
            path,
            metric,
            expected["sql"],
            expected["dataset"],
            input_form=input_form,
            native_dialect=native_dialect,
            metric=True,
            require_qualifier=scope is None,
        )
    return _result(checks)


def _check_portable_expression(
    checks,
    path,
    element,
    expected_sql,
    dataset,
    *,
    input_form,
    native_dialect,
    metric=False,
    require_qualifier=False,
):
    expression = (element or {}).get("expression") or {}
    dialects = expression.get("nonportable_dialects") or []
    primary = expression.get("sql")
    try:
        expected = _expression(expected_sql, "OSSIE_SQL_2026", dataset, metric)
        if input_form:
            expected_tags = (
                ["OSSIE_SQL_2026"] if input_form == "sql-with-conflicts" else []
            )
            tags = [item["dialect"] for item in dialects]
            _check(checks, path + ".nonportable_dialects", expected_tags, tags)
            if tags and tags == expected_tags and primary is not None:
                legacy = _expression(
                    dialects[0]["expression"], "OSSIE_SQL_2026", None, metric
                )
                primary_sql = _expression(primary, "OSSIE_SQL_2026", None, metric)
                _check(checks, path + ".conflict", True, legacy != primary_sql)

        # The primary SQL is authoritative even when a legacy entry differs.
        if primary is not None:
            variants = [("sql", "OSSIE_SQL_2026", primary)]
        elif input_form:
            variants = []
        else:
            variants = [
                (f"nonportable_dialects[{index}]", item["dialect"], item["expression"])
                for index, item in enumerate(dialects)
                if item["dialect"] != native_dialect
            ]
        if not variants:
            _check(
                checks, path + ".expression", expected, None, "missing SQL expression"
            )
        for suffix, dialect, sql in variants:
            actual = _expression(
                sql, dialect, dataset, metric, require_qualifier=require_qualifier
            )
            _check(checks, f"{path}.expression.{suffix}", expected, actual)
    except (ValueError, SqlglotError) as error:
        _check(checks, path + ".expression", expected_sql, None, str(error))


def check_lookml_portable_sql(path: Path, oracle):
    """Check generated LookML directly for the portable SQL fixture's bounded shape."""
    try:
        native = lkml.load(path.read_text(encoding="utf-8"))
        datasets = []
        for view in native.get("views", []):
            name = view["name"]

            def expression(sql, dataset=name):
                # These fixtures use physical dimensions and direct field references.
                def reference(match):
                    member = match.group(1)
                    if member == "TABLE":
                        return dataset
                    return member if "." in member else f"{dataset}.{member}"

                sql = re.sub(r"\$\{([^}]+)\}", reference, sql)
                return {"nonportable_dialects": [{"dialect": "BIGQUERY", "expression": sql}]}

            table = sqlglot.parse_one(view["sql_table_name"], read="bigquery", into=exp.Table)
            fields = [
                {"name": field["name"], "expression": expression(field["sql"])}
                for field in view.get("dimensions", [])
            ]
            metrics = []
            for measure in view.get("measures", []):
                sql = measure["sql"]
                if measure.get("type") == "sum":
                    sql = f"SUM({sql})"
                elif measure.get("type") != "number":
                    raise ValueError(f"unsupported fixture measure type: {measure.get('type')}")
                metrics.append({"name": measure["name"], "expression": expression(sql)})
            datasets.append({
                "name": name,
                "source": table.sql(dialect="databricks"),
                "fields": fields,
                "metrics": metrics,
            })
        if len({dataset["name"] for dataset in datasets}) != len(datasets):
            raise ValueError("duplicate LookML view names")
        return check_document({"datasets": datasets}, "portable-sql", oracle)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError, SqlglotError) as error:
        checks = []
        _check(checks, "native.lookml", "portable SQL fixture", None, str(error))
        return _result(checks)


def _native_documents(path, native_format):
    paths = (
        [path]
        if path.is_file()
        else sorted(
            item
            for item in path.rglob("*")
            if item.is_file() and item.suffix in (".yaml", ".yml")
        )
    )
    for item in paths:
        text = item.read_text(encoding="utf-8")
        yield (
            json.loads(text)
            if native_format == "dbt"
            else yaml.load(text, Loader=UniqueLoader)
        )


def check_native_sources(path: Path, native_format, oracle):
    checks, actual = [], []
    try:
        expected = sorted(table_parts(source) for source in oracle["sources"])
        for data in _native_documents(path, native_format):
            if native_format == "cube":
                actual += [
                    table_parts(cube.get("sql_table"))
                    for cube in data.get("cubes") or []
                ]
            elif native_format == "ossie":
                actual += [
                    table_parts(dataset.get("source"))
                    for dataset in data.get("datasets") or []
                ]
            elif native_format == "databricks":

                def walk(node):
                    yield table_parts(node.get("source"))
                    for join in node.get("joins") or []:
                        yield from walk(join)

                actual += list(walk(data))
            elif native_format == "dbt":
                for model in data.get("semantic_models") or []:
                    relation = model["node_relation"]
                    raw = [
                        relation.get(key)
                        for key in ("database", "schema_name", "alias")
                    ]
                    source = relation.get("relation_name") or ".".join(
                        value for value in raw if value
                    )
                    parts = table_parts(source)
                    actual.append(parts)
                    expected_slots = ([None] if len(parts) == 2 else []) + parts
                    for key, value, wanted in zip(
                        ("database", "schema_name", "alias"), raw, expected_slots
                    ):
                        try:
                            if value is None or value == "":
                                atom = None
                            else:
                                table = _table(value)
                                if (
                                    table.args.get("alias")
                                    or len(table.parts) != 1
                                    or not isinstance(table.parts[0], exp.Identifier)
                                ):
                                    raise ValueError(
                                        "native catalog/schema/table slot is not one identifier"
                                    )
                                part = table.parts[0]
                                atom = (
                                    part.name
                                    if part.args.get("quoted")
                                    else part.name.lower()
                                )
                            _check(
                                checks,
                                f"semantic_models.{model['name']}.node_relation.{key}",
                                wanted,
                                atom,
                            )
                        except (ValueError, SqlglotError) as error:
                            _check(
                                checks,
                                f"semantic_models.{model['name']}.node_relation.{key}",
                                wanted,
                                value,
                                str(error),
                            )
            else:
                raise ValueError(f"unsupported native source format: {native_format}")
        _check(checks, "native.sources", expected, sorted(actual))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        yaml.YAMLError,
        ManifestError,
        SqlglotError,
    ) as error:
        _check(checks, "native.sources", oracle["sources"], actual, str(error))
    return _result(checks)


def check_metric_view_chain(ossie, views, import_stderr, expectations):
    """Each measure of an Ossie document against the metric views it must reach.

    `ossie` is the parsed model after import, `views` maps a metric view name to its parsed
    YAML, `import_stderr` is the import stage's diagnostics text, and `expectations` is the
    chain's oracle. A declared `lost` measure is a known loss: it is listed, not failed, while
    it stays absent. Once a metric view carries it, the chain fails until the oracle changes.
    """
    checks = []
    entries = expectations["measures"]
    ossie_measures = {}
    for metric in ossie.get("metrics") or []:
        ossie_measures.setdefault(metric["name"], metric)
    for dataset in ossie.get("datasets") or []:
        for metric in dataset.get("metrics") or []:
            ossie_measures.setdefault(metric["name"], metric)
    view_measures = {
        view: {measure["name"]: measure for measure in doc.get("measures") or []}
        for view, doc in views.items()
    }
    _check(checks, "measures.names", sorted(entries), sorted(ossie_measures))
    survivors = sorted(name for name, e in entries.items() if e["outcome"] == "survives")
    in_views = sorted(name for measures in view_measures.values() for name in measures)
    _check(checks, "views.measures", survivors, in_views)
    known_losses = []
    for name, entry in entries.items():
        path = f"measures.{name}"
        table = entry["table"]
        actual_sql = ((ossie_measures.get(name) or {}).get("expression") or {}).get("sql")
        expected_sql = entry.get("sql")
        try:
            expected = (
                None
                if expected_sql is None
                else _expression(expected_sql, "OSSIE_SQL_2026", table, True)
            )
            actual = (
                None
                if actual_sql is None
                else _expression(actual_sql, "OSSIE_SQL_2026", table, True)
            )
            _check(checks, path + ".sql", expected, actual)
        except (ValueError, SqlglotError) as error:
            _check(checks, path + ".sql", expected_sql, actual_sql, str(error))
        found = [view for view, measures in view_measures.items() if name in measures]
        expected_views = [entry["view"]] if entry["outcome"] == "survives" else []
        _check(checks, path + ".views", expected_views, found)
        if entry["outcome"] == "survives":
            measure = view_measures.get(entry["view"], {}).get(name)
            try:
                expected_expr = _expression(expected_sql, "OSSIE_SQL_2026", table, True)
                actual_expr = (
                    None
                    if measure is None
                    else _expression(measure.get("expr"), "DATABRICKS", table, True)
                )
                _check(
                    checks,
                    f"views.{entry['view']}.measures.{name}.expr",
                    expected_expr,
                    actual_expr,
                    None if measure is not None else "measure missing from the metric view",
                )
            except (ValueError, SqlglotError, TypeError) as error:
                _check(
                    checks,
                    f"views.{entry['view']}.measures.{name}.expr",
                    expected_sql,
                    None,
                    str(error),
                )
        elif entry["outcome"] == "refused":
            reported = any(f"measure '{name}'" in line for line in import_stderr.splitlines())
            _check(checks, path + ".reported", True, reported)
        elif not found:
            known_losses.append({"measure": name, "reason": entry["reason"]})
    return {**_result(checks), "known_losses": known_losses}


_REFUSED_ITEM = re.compile(r"^(fields|metrics|datasets)\[(.+?)\]: (.+)$")


def check_export_refusal(exported, stderr, refusal):
    """The export stage's outcome against the refusal its chain declares, if any.

    `exported` is whether the export exited 0 and `stderr` is its diagnostics text. Without a
    declared `refusal` the export must succeed. With one, the export must fail for that dataset
    (`dataset <name> has no metric view:`), each declared field must be refused with the declared
    reason, and no measure or other dataset item may be refused. Other refused fields are
    accepted: they depend on the merge state of the microsoft column change (#564).
    """
    checks = []
    if refusal is None:
        _check(checks, "export.exit", "exported", "exported" if exported else "refused")
        return _result(checks)
    _check(checks, "export.exit", "refused", "exported" if exported else "refused")
    lines = [line.strip() for line in stderr.splitlines()]
    header = f"dataset {refusal['dataset']} has no metric view:"
    heads = [line.removeprefix("error: ") for line in lines]
    _check(checks, "export.dataset", header, header if header in heads else None)
    items = [m.groups() for m in map(_REFUSED_ITEM.match, lines) if m]
    refused_fields = {name: reason for kind, name, reason in items if kind == "fields"}
    _check(
        checks,
        "export.refused_non_fields",
        [],
        sorted(f"{kind}[{name}]" for kind, name, _ in items if kind != "fields"),
    )
    for name, reason in refusal["fields"].items():
        _check(
            checks,
            f"export.fields.{name}",
            reason,
            refused_fields.get(name),
        )
    return _result(checks)
