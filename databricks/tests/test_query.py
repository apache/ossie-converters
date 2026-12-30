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

"""The wide table (Layer 3) compliance cases of apache/ossie (compliance/wide_table).

Each case compiles from its portable model, and from the same model with each field and dataset
metric in Databricks SQL only. Both give the same statements. A case that raises an error
raises its code. The statements of a case that returns rows are in
`fixtures/expected/query/<case>.yaml`. A case that depends on the column names of the JSON
result binding (`executeJson`) is skipped with its reason; see `needs_json_names`.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import sqlglot
import yaml
from conftest import (
    JSON_BINDING_SKIP,
    WIDE_TABLE,
    WIDE_TABLE_CASES,
    WideTableCase,
    assert_golden,
    databricks_only,
    needs_json_names,
    warnings_of,
    wide_table_case,
    wide_table_cases,
)
from sqlglot import exp
from sqlglot.executor import execute

from ossie_databricks import (
    ConversionError,
    QueryError,
    compile_ossie_wide_table_query,
    deploy_ossie_model_to_databricks,
)

CASES = WIDE_TABLE_CASES
RETAIL = WIDE_TABLE / "retail" / "retail.sql"
VIEW = re.compile(
    r"CREATE OR REPLACE TEMPORARY VIEW (\S+) WITH METRICS LANGUAGE YAML AS \$\$\n(.*)\$\$",
    re.DOTALL,
)


def _case(path: Path) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """The model, the query, and the expected error code of an `ost` script."""
    case = wide_table_case(path)
    return case.model, case.query, case.error


def _case_param(case: WideTableCase):
    """A case of the suite, which is skipped with its reason if `needs_json_names`."""
    if needs_json_names(case):
        return pytest.param(case, id=case.name, marks=pytest.mark.skip(reason=JSON_BINDING_SKIP))
    return pytest.param(case, id=case.name)


@pytest.mark.parametrize(
    ("binding", "error", "skipped"),
    [
        ("executeLower", None, False),
        ("executeLower", "E_NAME_NOT_FOUND", False),
        ("executeLower", "E_NAME_COLLISION", False),
        ("executeJson", None, True),
        ("executeJson", "E_NAME_COLLISION", True),
        ("executeJson", "E_CROSS_DATASET_FILTER", False),
    ],
)
def test_json_names_rule(binding, error, skipped):
    """A JSON-binding case that returns rows or raises the binding's name collision is skipped.

    A JSON-binding case that raises an error of Section 8 runs, and so does every SQL-binding case.
    """
    case = WideTableCase(
        name="synthetic",
        comment=[],
        data="retail",
        model_path="",
        model={},
        query={},
        binding=binding,
        error=error,
        columns=[],
        rows=[],
    )
    assert needs_json_names(case) is skipped


@pytest.mark.parametrize(
    "case", [_case_param(case) for path in CASES for case in wide_table_cases(path)]
)
def test_case(case):
    model, query, code = case.model, case.query, case.error
    models = (model, databricks_only(model, model_metrics=False))
    if code:
        for each in models:
            with pytest.raises(QueryError) as error:
                compile_ossie_wide_table_query(each, query)
            assert error.value.code == code
        return
    portable, databricks = (compile_ossie_wide_table_query(m, query) for m in models)
    assert databricks.value == portable.value
    golden = {"statements": portable.value, "warnings": warnings_of(portable)}
    assert_golden(f"query/{case.name}", golden)


@pytest.mark.parametrize(
    "expression",
    [
        "orders.amount",
        "NOT (orders.amount)",
        "orders.amount AND TRUE",
        "CASE WHEN orders.amount > 100 THEN 1 ELSE 0 END",
        "CASE WHEN TRUE THEN TRUE ELSE orders.amount END",
        "CASE WHEN TRUE THEN orders.amount ELSE FALSE END",
        "TRUE AND orders.amount",
        "COALESCE(FALSE, orders.amount)",
        "IF(TRUE, FALSE, orders.amount)",
        "CASE WHEN orders.amount THEN TRUE END",
        "COALESCE(orders.amount, FALSE)",
        "IF(TRUE, orders.amount, FALSE)",
        "ABS(orders.amount)",
        "CASE WHEN orders.amount THEN 1 ELSE 0 END = 1",
        "IF(orders.amount, 1, 0) = 1",
        "CASE WHEN orders.amount + 1 THEN 1 ELSE 0 END = 1",
        "CASE WHEN orders.amount > 0 THEN TRUE WHEN orders.amount THEN TRUE END",
        "(orders.amount AND TRUE) = TRUE",
        "(NOT orders.amount) = FALSE",
        "NULLIF(orders.amount, 0)",
        "CAST(orders.amount AS STRING)",
        "LOWER(orders.customer_id)",
    ],
)
def test_nonboolean_filter(expression):
    model, _, _ = _case(CASES[0])
    query = {"metrics": ["orders.total_revenue"], "filters": [expression]}
    with pytest.raises(QueryError, match="filter is not a boolean expression") as error:
        compile_ossie_wide_table_query(model, query)
    assert error.value.code == "E_INVALID_QUERY"


@pytest.mark.parametrize(
    "expression",
    [
        "ISNAN(orders.amount)",
        "NOT IS_NAN(orders.amount)",
        "TRUE AND ISNAN(orders.amount)",
        "CASE WHEN ISNAN(orders.amount) THEN TRUE ELSE FALSE END",
        "COALESCE(ISNAN(orders.amount), FALSE)",
    ],
)
def test_unsupported_boolean_function_reaches_translation(expression):
    model, _, _ = _case(CASES[0])
    with pytest.raises(ConversionError, match="no verified translation for IS_NAN"):
        compile_ossie_wide_table_query(model, {**REVENUE_BY_REGION, "filters": [expression]})


@pytest.mark.parametrize(
    "expression",
    [
        "orders.enabled",
        "orders.implicit_flag",
        "CASE WHEN orders.implicit_flag THEN TRUE ELSE FALSE END",
        "CASE WHEN orders.enabled THEN 1 ELSE 0 END = 1",
        "IF(orders.enabled, 1, 0) = 1",
        "CASE orders.amount WHEN 100 THEN 1 ELSE 0 END = 1",
        "CASE orders.amount WHEN IF(orders.enabled, 1, 2) THEN TRUE ELSE FALSE END",
        "NULLIF(orders.enabled, FALSE)",
        "orders.customer_id LIKE 'C%'",
        "orders.amount BETWEEN 1 AND 100",
        "NOT orders.enabled",
        "orders.enabled AND orders.amount > 1",
        "CASE WHEN orders.amount > 100 THEN TRUE ELSE FALSE END",
        "CASE orders.amount WHEN 0 THEN FALSE ELSE orders.enabled END",
        "COALESCE(orders.enabled, FALSE)",
        "orders.amount IS NOT NULL",
        "CAST(orders.amount AS BOOLEAN)",
        "TRUE",
    ],
)
def test_boolean_filter(expression):
    model, _, _ = _case(CASES[0])
    _orders(model)["fields"].append(
        {"name": "enabled", "datatype": "Boolean", "expression": {"sql": "amount > 0"}}
    )
    _orders(model)["fields"].append({"name": "implicit_flag", "expression": {"sql": "amount > 0"}})
    query = {"metrics": ["orders.total_revenue"], "filters": [expression]}
    assert compile_ossie_wide_table_query(model, query).value


@pytest.mark.parametrize(
    ("expression", "code"),
    [
        ("SUM(orders.amount)", "E_AGGREGATE_IN_WHERE"),
        ("COUNT(*)", "E_AGGREGATE_IN_WHERE"),
        ("SUM(orders.amount) > 0", "E_AGGREGATE_IN_WHERE"),
        ("orders.total_revenue", "E_AGGREGATE_IN_WHERE"),
        ("ROW_NUMBER() OVER ()", "E_WINDOW_IN_WHERE"),
        ("orders.missing", "E_NAME_NOT_FOUND"),
    ],
)
def test_boolean_filter_preserves_specific_errors(expression, code):
    model, _, _ = _case(CASES[0])
    query = {"metrics": ["orders.total_revenue"], "filters": [expression]}
    with pytest.raises(QueryError) as error:
        compile_ossie_wide_table_query(model, query)
    assert error.value.code == code


def test_consecutive_filter_examples(tmp_path):
    first = next(path for path in CASES if path.name.startswith("a01_"))
    text = first.read_text(encoding="utf-8").split('executeLower("')[0]
    path = tmp_path / "filters.ost"
    text = text.replace(
        "retail/retail_model.ossie.yaml", str(WIDE_TABLE / "retail/retail_model.ossie.yaml")
    )
    for expression in ("orders.amount", "NOT orders.amount"):
        query = {"metrics": ["orders.total_revenue"], "filters": [expression]}
        text += f'executeLower("retail_model", {json.dumps(query)});\n'
        text += f"> error: E_INVALID_QUERY: filter is not a boolean expression: {expression}\n"
    path.write_text(text, encoding="utf-8")
    cases = wide_table_cases(path)
    assert [(case.query["filters"], case.error) for case in cases] == [
        (["orders.amount"], "E_INVALID_QUERY"),
        (["NOT orders.amount"], "E_INVALID_QUERY"),
    ]


def test_query_text_is_json():
    model, query, _ = _case(CASES[0])
    compiled = compile_ossie_wide_table_query(model, json.dumps(query))
    assert compiled.value == compile_ossie_wide_table_query(model, query).value
    with pytest.raises(QueryError, match="E_INVALID_QUERY: duplicate key"):
        compile_ossie_wide_table_query(model, '{"metrics": [], "metrics": []}')


def _orders(model: dict[str, Any]) -> dict[str, Any]:
    return next(dataset for dataset in model["datasets"] if dataset["name"] == "orders")


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _value(branch: str, column: str) -> str:
    """A component of `branch`, which takes its value over no rows where the branch has no row."""
    return (
        f"CASE WHEN b_{branch}.present IS NULL THEN e_{branch}.{column} "
        f"ELSE b_{branch}.{column} END"
    )


def _composite_model() -> dict[str, Any]:
    """The retail model, with a metric of two datasets and a metric of one dataset metric."""
    model, _, _ = _case(CASES[0])
    model["metrics"] += [
        {
            "name": "lines",
            "expression": {"sql": "COUNT(orders.order_id) + COUNT(returns.return_id)"},
        },
        {"name": "returns_twice", "expression": {"sql": "AGG(returns.return_count) * 2"}},
    ]
    return model


def _retail_tables() -> dict[str, Any]:
    """The tables of the retail fixture, as rows for the Python executor of sqlglot."""
    tables: dict[str, Any] = {}
    columns: dict[str, list[str]] = {}
    for statement in sqlglot.parse(RETAIL.read_text(encoding="utf-8"), read="duckdb"):
        if isinstance(statement, exp.Create) and statement.kind == "TABLE":
            table = statement.this.this
            columns[table.sql()] = [
                c.name for c in statement.this.expressions if isinstance(c, exp.ColumnDef)
            ]
            tables.setdefault(table.db, {})[table.name] = []
        elif isinstance(statement, exp.Insert):
            table = statement.this
            tables[table.db][table.name] += [
                dict(zip(columns[table.sql()], [v.to_py() for v in row.expressions], strict=True))
                for row in statement.expression.expressions
            ]
    return tables


def _rows(model: dict[str, Any], query: dict[str, Any]) -> tuple[tuple[str, ...], list[tuple]]:
    """The header and the sorted rows of a query on the retail fixture.

    The Python executor of sqlglot runs the statements. It has no metric views, so each view
    becomes a table of its dimensions, and `MEASURE(d.m)` becomes the expression of measure `m`
    over the columns of `d`. This is exact for a branch, as its joins are many-to-one. The
    executor has no `IS NOT DISTINCT FROM`, so the comparison is written out.
    """
    *views, final = compile_ossie_wide_table_query(model, query).value
    sources, tables, measures = _retail_tables(), {}, {}
    for view in views:
        name, body = VIEW.fullmatch(view).groups()
        definition = yaml.safe_load(body)
        dimensions = ", ".join(f"{d['expr']} AS {d['name']}" for d in definition["dimensions"])
        select = f"SELECT {dimensions} FROM {definition['source']}"
        result = execute(select, dialect="databricks", tables=sources)
        tables[name] = [dict(zip(result.columns, row, strict=True)) for row in result.rows]
        measures[name.split("__", 1)[1]] = {
            m["name"]: sqlglot.parse_one(m["expr"], read="databricks")
            for m in definition["measures"]
        }

    def emulate(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Anonymous) and node.name.upper() == "MEASURE":
            reference = node.expressions[0]
            tree = measures[reference.table][reference.name].copy()
            for column in tree.find_all(exp.Column):
                column.set("table", exp.to_identifier(reference.table))
            return tree
        if isinstance(node, exp.NullSafeEQ):
            left, right = node.this, node.expression
            both = exp.and_(left.copy().is_(exp.null()), right.copy().is_(exp.null()))
            return exp.paren(exp.or_(left.copy().eq(right.copy()), both))
        return node

    plan = sqlglot.parse_one(final, read="databricks").transform(emulate)
    result = execute(plan, tables=tables)
    return result.columns, sorted(result.rows)


def test_missing_branch_takes_empty_input_values():
    """A key that one branch lacks takes the value of each component over no rows (Section 5.2).

    The `e_` row of each branch evaluates its measures over no rows, so a count of a missing
    branch is 0, also inside a composite metric, and a SUM is NULL.
    """
    model = _composite_model()
    query = {
        "dimensions": ["customers.region"],
        "metrics": ["orders.total_revenue", "lines", "returns_twice"],
    }
    *views, final = compile_ossie_wide_table_query(model, query).value
    final = _flat(final)

    assert "- name: c1\n  expr: COUNT(order_id)\n" in views[1]
    assert (
        "e_orders AS ( SELECT MEASURE(orders.total_revenue) AS total_revenue, "
        "MEASURE(orders.c1) AS c1 FROM retail_model__orders AS orders WHERE FALSE )"
    ) in final
    assert f"{_value('orders', 'total_revenue')} AS total_revenue," in final
    assert f"{_value('orders', 'c1')} + {_value('returns', 'c2')} AS lines," in final
    assert f"{_value('returns', 'c3')} * 2 AS returns_twice" in final
    assert final.endswith("CROSS JOIN e_orders CROSS JOIN e_returns")


def test_missing_branch_rows():
    """A count is 0 for a key that its branch lacks, also inside a metric of two datasets.

    The FULL JOIN of the branches pads a key that one branch lacks with NULL. NORTH has returns
    and no orders, and WEST has orders and no returns (Appendix B.1). Without dimensions, a
    filter that keeps no returns gives each measure of returns over no rows.
    """
    model = _composite_model()
    metrics = ["orders.total_revenue", "returns.return_count", "lines", "returns_twice"]
    header = ("region", "total_revenue", "return_count", "lines", "returns_twice")

    by_region = {"dimensions": ["customers.region"], "metrics": metrics}
    assert _rows(model, by_region) == (
        header,
        [("EAST", 350, 1, 4, 2), ("NORTH", None, 1, 1, 2), ("WEST", 300, 0, 1, 0)],
    )
    west = {"metrics": metrics, "filters": ["customers.region = 'WEST'"]}
    assert _rows(model, west) == (header[1:], [(300, 0, 1, 0)])


def test_opaque_dataset_metrics():
    """Only the view of its dataset reads a dataset metric, so it may be any Databricks SQL."""
    model, _, _ = _case(CASES[0])
    _orders(model)["metrics"] += [
        {
            "name": name,
            "expression": {"nonportable_dialects": [{"dialect": "DATABRICKS", "expression": sql}]},
        }
        for name, sql in (("custom", "my_agg(amount)"), ("customers", "COLLECT_SET(customer_id)"))
    ]
    query = {
        "dimensions": ["customers.region"],
        "metrics": ["orders.custom", "orders.customers", "returns.return_count"],
    }
    *views, final = compile_ossie_wide_table_query(model, query).value

    assert "  expr: my_agg(amount)\n" in views[1]
    assert "  expr: COLLECT_SET(customer_id)\n" in views[1]
    assert "MY_AGG" not in final.upper() and "COLLECT_SET" not in final.upper()
    assert f"{_value('orders', 'custom')} AS custom," in _flat(final)
    assert f"{_value('orders', 'customers')} AS customers," in _flat(final)


def test_deployed_model():
    """A deployed model gives the same query: only its views change, to read the metric views."""
    model, query, _ = _case(CASES[0])
    files = deploy_ossie_model_to_databricks(model, catalog="main", schema="sales").value
    *views, final = compile_ossie_wide_table_query(
        files[f"{model['name']}.ossie.yaml"], query
    ).value

    assert "source: main.sales.orders\n" in views[1]
    assert "  expr: MEASURE(source.total_revenue)\n" in views[1]
    assert final == compile_ossie_wide_table_query(model, query).value[-1]


def _expression(sql: str | None, databricks: str | None) -> dict[str, Any]:
    expression: dict[str, Any] = {}
    if sql is not None:
        expression["sql"] = sql
    if databricks is not None:
        expression["nonportable_dialects"] = [{"dialect": "DATABRICKS", "expression": databricks}]
    return expression


REVENUE_BY_REGION = {"dimensions": ["customers.region"], "metrics": ["orders.total_revenue"]}


def test_databricks_entry_comes_first():
    """A query takes each field and dataset metric as `deploy` does: `DATABRICKS`, then `sql`."""
    model, _, _ = _case(CASES[0])
    orders = _orders(model)
    orders["fields"][2]["expression"] = _expression("amount", "amount * 100")
    orders["metrics"][0]["expression"] = _expression("SUM(amount)", "SUM(amount * 100)")
    # A Databricks function with no portable form is kept, with or without `sql`.
    orders["metrics"] += [
        {
            "name": "large",
            "expression": _expression("COUNT_IF(amount > 100)", "COUNT_IF(amount > 100)"),
        },
        {"name": "regions", "expression": _expression(None, "COLLECT_SET(customer_id)")},
    ]
    model["metrics"].append(
        {"name": "largest", "expression": _expression("MAX(orders.amount)", "MIN(orders.amount)")}
    )
    query = {**REVENUE_BY_REGION, "metrics": ["orders.total_revenue", "largest"]}
    *views, _ = compile_ossie_wide_table_query(model, query).value

    assert "- name: amount\n  expr: amount * 100\n" in views[1]
    assert "- name: total_revenue\n  expr: SUM(amount * 100)\n" in views[1]
    assert "- name: large\n  expr: COUNT_IF(amount > 100)\n" in views[1]
    assert "- name: regions\n  expr: COLLECT_SET(customer_id)\n" in views[1]
    # A model-scoped metric has no Databricks object. The compiler takes its `sql` apart,
    # and does not read its `DATABRICKS` entry.
    assert "- name: c1\n  expr: MAX(amount)\n" in views[1]
    model["metrics"][-1]["expression"] = _expression(None, "MIN(orders.amount)")
    with pytest.raises(ConversionError, match="largest has no sql"):
        compile_ossie_wide_table_query(model, query)
    model["metrics"].pop()

    # The temporary view of a dataset is the metric view that `deploy` writes for it.
    deployed = deploy_ossie_model_to_databricks(model, catalog="main", schema="sales").value
    measures = yaml.safe_load(VIEW.fullmatch(views[1]).group(2))["measures"]
    assert measures[:-1] == yaml.safe_load(deployed["metric_views/orders.yaml"])["measures"]


def test_measure_entry_reads_the_governed_measure():
    """A `MEASURE()` entry evaluates the measure of a metric view source, not a restatement.

    A model-scoped metric evaluates that dataset metric with `AGG`.
    """
    model, _, _ = _case(CASES[0])
    orders = _orders(model)
    orders["source"] = "main.sales.orders"
    orders["metrics"][0]["expression"] = _expression("SUM(amount)", "MEASURE(source.total_revenue)")
    model["metrics"].append(
        {
            "name": "revenue",
            "expression": {"sql": "AGG(orders.total_revenue)"},
        }
    )
    query = {**REVENUE_BY_REGION, "metrics": ["orders.total_revenue", "revenue"]}
    *views, final = compile_ossie_wide_table_query(model, query).value

    assert "- name: total_revenue\n  expr: MEASURE(source.total_revenue)\n" in views[1]
    # The model-scoped metric reads the dataset metric, and adds no measure to the view.
    assert "name: c1" not in views[1]
    assert "MEASURE(orders.total_revenue) AS revenue" in _flat(final)


def test_expression_without_a_verified_translation():
    """A query cannot keep a `sql` expression that has no verified Databricks form."""
    model, _, _ = _case(CASES[0])
    # The query does not name the metric, but the view of `orders` would hold it.
    _orders(model)["metrics"].append(
        {"name": "large", "expression": {"sql": "COUNT_IF(amount > 100)"}}
    )
    with pytest.raises(ConversionError, match=r"metrics\[large\].*COUNT_IF") as error:
        compile_ossie_wide_table_query(model, REVENUE_BY_REGION)
    assert not isinstance(error.value, QueryError)
    # A query that does not read `orders` compiles.
    compile_ossie_wide_table_query(model, {"metrics": ["returns.total_returns"]})

    model, _, _ = _case(CASES[0])
    model["metrics"].append(
        {"name": "large", "expression": {"sql": "COUNT_IF(orders.amount > 100)"}}
    )
    with pytest.raises(ConversionError, match="COUNT_IF"):
        compile_ossie_wide_table_query(model, {"metrics": ["large"]})
    with pytest.raises(ConversionError, match="MY_UDF"):
        compile_ossie_wide_table_query(
            model, {**REVENUE_BY_REGION, "filters": ["MY_UDF(orders.amount) > 0"]}
        )


def test_dialect_entry_is_not_read_as_databricks_sql():
    """An entry of another dialect has the meaning of that dialect, so it is not translated."""
    model, _, _ = _case(CASES[0])
    field = _orders(model)["fields"][2]
    entries = (
        ("OSSIE_SQL_2026", "amount"),
        ("ANSI_SQL", "amount"),
        ("SNOWFLAKE", "amount"),
        ("DAX", "[amount]"),
    )
    for dialect, text in entries:
        field["expression"] = {"nonportable_dialects": [{"dialect": dialect, "expression": text}]}
        match = rf"fields\[amount\]: no DATABRICKS entry and no sql; the {dialect} text is not read"
        with pytest.raises(ConversionError, match=match):
            compile_ossie_wide_table_query(model, REVENUE_BY_REGION)


def test_names_that_are_one_name_on_databricks():
    """Databricks compares names without regard to case; Ossie does so for regular names only."""
    model, _, _ = _case(CASES[0])
    orders = _orders(model)
    orders["fields"] += [
        {"name": "net amount", "expression": {"sql": "amount"}},
        {"name": "Net Amount", "expression": {"sql": "amount * 2"}},
    ]
    with pytest.raises(ConversionError, match="net amount and Net Amount are one name"):
        compile_ossie_wide_table_query(model, REVENUE_BY_REGION)
    orders["fields"].pop()

    query = {
        "dimensions": [
            {"field": "customers.region", "alias": '"Region"'},
            {"field": 'orders."net amount"', "alias": '"region"'},
        ],
        "metrics": ["orders.total_revenue"],
    }
    with pytest.raises(ConversionError, match="output names Region and region are one name"):
        compile_ossie_wide_table_query(model, query)

    model["datasets"] += [{**orders, "name": name} for name in ("order lines", "Order Lines")]
    query = {"metrics": ['"order lines".total_revenue', '"Order Lines".total_revenue']}
    with pytest.raises(QueryError):
        # The output names are equal in Ossie too.
        compile_ossie_wide_table_query(model, query)
    query["metrics"][1] = {"metric": query["metrics"][1], "alias": "other"}
    with pytest.raises(ConversionError, match="datasets order lines and Order Lines are one"):
        compile_ossie_wide_table_query(model, query)


def test_names_that_are_one_name_in_ossie():
    """Ossie compares regular names without regard to case, so a reference matches both."""
    model, _, _ = _case(CASES[0])
    model["datasets"].append({**_orders(model), "name": "ORDERS", "source": "other.orders"})
    with pytest.raises(ConversionError, match="datasets orders and ORDERS are one name in Ossie"):
        compile_ossie_wide_table_query(model, REVENUE_BY_REGION)
    model["datasets"].pop()

    model["metrics"] += [
        {"name": "net", "expression": {"sql": "SUM(orders.amount)"}},
        {"name": "NET", "expression": {"sql": "SUM(orders.amount) * 2"}},
    ]
    with pytest.raises(ConversionError, match="metrics net and NET are one name in Ossie"):
        compile_ossie_wide_table_query(model, {"metrics": ["net"]})


def test_generated_names():
    """A generated name is in quotes when Databricks needs them, and hides no other name."""
    model, _, _ = _case(CASES[0])
    orders = _orders(model)
    orders["fields"].append({"name": "order", "expression": {"sql": "amount"}})
    query = {"dimensions": ['orders."ORDER"'], "metrics": ["orders.total_revenue"]}
    *_, final = compile_ossie_wide_table_query(model, query).value
    assert "SELECT orders.`order` AS `ORDER`, MEASURE(orders.total_revenue)" in _flat(final)
    orders["fields"].pop()

    # A temporary view of the query would hide a source of the same name.
    orders["source"] = "Retail_Model__customers"
    with pytest.raises(ConversionError, match="the source of dataset orders has the name"):
        compile_ossie_wide_table_query(model, REVENUE_BY_REGION)
    orders["source"] = "retail.orders"

    # The branch of `_orders` would hide the view of `orders` in the model `b`.
    model["name"] = "b"
    returns = next(d for d in model["datasets"] if d["name"] == "returns")
    returns["name"] = "_orders"
    for relationship in model["relationships"]:
        if relationship["from"] == "returns":
            relationship["from"] = "_orders"
    query = {
        "dimensions": ["customers.region"],
        "metrics": ["orders.total_revenue", "_orders.total_returns"],
    }
    with pytest.raises(ConversionError, match="relations b__orders and b__orders are one name"):
        compile_ossie_wide_table_query(model, query)


def test_names_keep_their_ossie_meaning_in_a_metric_view():
    """A name of a field expression is a source column; a name of a dataset metric is a field."""
    model, _, _ = _case(CASES[0])
    orders = _orders(model)
    # In a dimension, `amount` is the dimension of that name, also in another case.
    orders["fields"].append({"name": "double_amount", "expression": {"sql": "AMOUNT * 2"}})
    orders["metrics"].append(
        {"name": "raw_total", "expression": {"sql": "SUM(source.amount) + SUM(Amount)"}}
    )
    *views, _ = compile_ossie_wide_table_query(model, REVENUE_BY_REGION).value
    assert "- name: double_amount\n  expr: source.AMOUNT * 2\n" in views[1]
    assert "- name: raw_total\n  expr: SUM(source.amount) + SUM(Amount)\n" in views[1]

    # Ossie permits a field of this name, but Databricks reads `source` as the source of the view.
    orders["metrics"].pop()
    orders["fields"][-1]["name"] = "Source"
    with pytest.raises(ConversionError, match=r"fields\[Source\]: Databricks reads this name"):
        compile_ossie_wide_table_query(model, REVENUE_BY_REGION)


def test_model_metric_aggregates_fields():
    """An aggregate of a model-scoped metric reads fields; `AGG` evaluates a dataset metric."""
    model, _, _ = _case(CASES[0])
    model["metrics"].append(
        {"name": "wrong", "expression": {"sql": "SUM(orders.total_revenue)"}},
    )
    with pytest.raises(ConversionError, match="orders.total_revenue.*is a metric, not a field"):
        compile_ossie_wide_table_query(model, {"metrics": ["wrong"]})


def test_structured_source_on_an_intermediate_dataset():
    model, _, _ = _case(CASES[0])
    model["datasets"].append(
        {
            "name": "regions",
            "source": "retail.regions",
            "primary_key": ["region"],
            "fields": [{"name": "region", "expression": {"sql": "region"}}],
        }
    )
    model["relationships"].append(
        {
            "name": "customers_to_regions",
            "from": "customers",
            "to": "regions",
            "from_columns": ["region"],
            "to_columns": ["region"],
        }
    )
    query = {"dimensions": ["regions.region"], "metrics": ["orders.total_revenue"]}
    customers = next(d for d in model["datasets"] if d["name"] == "customers")
    customers["source"] = {"kind": "table", "identifier": ["retail", "customers"]}

    # Neither the metric nor the dimension names customers, but the join reads it.
    with pytest.raises(ConversionError, match="Dataset 'customers' requires a source string"):
        compile_ossie_wide_table_query(model, query)


def test_query_source():
    """A dataset that the query reads has a table, a view or a metric view as its source."""
    model, _, _ = _case(CASES[0])
    orders = _orders(model)
    orders["source"] = "SELECT * FROM retail.orders WHERE amount > 0;"
    with pytest.raises(ConversionError, match="the source of dataset orders is a query"):
        compile_ossie_wide_table_query(model, REVENUE_BY_REGION)
    # A dataset that the query does not read is not checked.
    compile_ossie_wide_table_query(model, {"metrics": ["returns.total_returns"]})

    orders["source"] = "`my-catalog`.sales.`order lines`"
    *views, _ = compile_ossie_wide_table_query(model, REVENUE_BY_REGION).value
    assert "source: '`my-catalog`.sales.`order lines`'\n" in views[1]


def test_ordered_set_aggregate_in_model_metric():
    """WITHIN GROUP and FILTER are clauses of one aggregate, which is one component."""
    model, _, _ = _case(CASES[0])
    model["metrics"] += [
        {
            "name": "median_amount",
            "expression": {
                "sql": "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY orders.amount) "
                "FILTER (WHERE orders.amount > 0)"
            },
        },
        {
            "name": "mixed",
            "expression": {
                "sql": "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY orders.amount) "
                "FILTER (WHERE returns.amount > 0)"
            },
        },
    ]
    query = {"dimensions": ["customers.region"], "metrics": ["median_amount"]}
    *views, final = compile_ossie_wide_table_query(model, query).value

    assert (
        "- name: c1\n  expr: PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount) "
        "FILTER(WHERE amount > 0)\n"
    ) in views[1]
    assert "MEASURE(orders.c1) AS median_amount" in _flat(final)
    with pytest.raises(QueryError) as error:
        compile_ossie_wide_table_query(model, {"metrics": ["mixed"]})
    assert error.value.code == "E_AMBIGUOUS_MEASURE_GRAIN"


def test_approx_percentile_is_an_aggregate():
    """sqlglot keeps APPROX_PERCENTILE as a plain call; it is an aggregate all the same."""
    model, _, _ = _case(CASES[0])
    model["metrics"].append(
        {"name": "p95", "expression": {"sql": "APPROX_PERCENTILE(orders.amount, 0.95)"}}
    )
    query = {"dimensions": ["customers.region"], "metrics": ["p95"]}
    *views, final = compile_ossie_wide_table_query(model, query).value

    assert "- name: c1\n  expr: APPROX_PERCENTILE(amount, 0.95)\n" in views[1]
    assert "MEASURE(orders.c1) AS p95" in _flat(final)
    query = {**REVENUE_BY_REGION, "filters": ["APPROX_PERCENTILE(orders.amount, 0.5) > 0"]}
    with pytest.raises(QueryError) as error:
        compile_ossie_wide_table_query(model, query)
    assert error.value.code == "E_AGGREGATE_IN_WHERE"


def test_expressions_keep_their_translation_in_the_query():
    """The query prints an expression as `translate` does, not as stock sqlglot does.

    The stock Databricks printer writes `CURRENT_DATE()` as `CURRENT_DATE`, which a column of
    that name captures, and an exact percentile as `PERCENTILE_APPROX`.
    """
    model, _, _ = _case(CASES[0])
    model["metrics"].append(
        {
            "name": "median_share",
            "expression": {
                "sql": "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY orders.amount) "
                "/ NULLIF(TRUNC(SUM(orders.amount), 2), 0)"
            },
        }
    )
    query = {
        "metrics": ["median_share"],
        "filters": ["CAST(orders.order_id AS DATE) < CURRENT_DATE"],
    }
    *views, final = compile_ossie_wide_table_query(model, query).value

    assert "expr: PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount)\n" in views[0]
    assert "PERCENTILE_APPROX" not in "".join(views) + final
    assert "CASE WHEN MEASURE(orders.c2) < 0 THEN CEIL(MEASURE(orders.c2), 2)" in _flat(final)
    assert "WHERE CAST(orders.order_id AS DATE) < CURRENT_DATE()" in _flat(final)


def test_source_qualifier_stays_a_source_column_when_dataset_is_named_source():
    # The same view as `deploy`: `gross` reads the source column, not the field `amount`.
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "source",
                "source": "main.raw.orders",
                "fields": [{"name": "amount", "expression": {"sql": "net_amount"}}],
                "metrics": [
                    {"name": "net", "expression": {"sql": "SUM(amount)"}},
                    {"name": "gross", "expression": {"sql": "SUM(source.amount)"}},
                ],
            }
        ],
    }
    query = {"metrics": ["source.net", "source.gross"]}
    view = compile_ossie_wide_table_query(model, json.dumps(query)).value[0]
    assert "- name: net\n  expr: SUM(amount)\n- name: gross\n  expr: SUM(source.amount)\n" in view
