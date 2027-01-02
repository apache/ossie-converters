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

"""Deploy real CLI output. Each test owns a fresh memory schema on the server."""

import json
import os
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
import sqlglot
import yaml
from sqlglot import exp

ROOT = Path(__file__).resolve().parents[2]
SCOTT = ROOT / "ossie/compliance/query/scott"
pytestmark = pytest.mark.live


class PrestoQueryError(RuntimeError):
    """The server rejected a statement submitted by a live test."""


@pytest.fixture
def database():
    port = os.environ.get("PRESTODB_PORT")
    if not port:
        pytest.skip("set PRESTODB_PORT to run against the PrestoDB test service")
    endpoint = f"http://{os.environ.get('PRESTODB_HOST', '127.0.0.1')}:{int(port)}/v1/statement"
    headers = {
        "X-Presto-User": "ossie-converter-tests",
        "X-Presto-Catalog": "memory",
        "X-Presto-Schema": "default",
    }

    def query(sql):
        request = Request(endpoint, data=sql.encode("utf-8"), headers=headers)
        rows = []
        while True:
            with urlopen(request, timeout=60) as response:
                page = json.load(response)
            if "error" in page:
                raise PrestoQueryError(f"{page['id']}: {page['error']['message']}")
            rows.extend(page.get("data", []))
            if not page.get("nextUri"):
                return rows
            request = Request(page["nextUri"], headers=headers)

    schema = "ossie_test_" + uuid4().hex
    db = f"memory.{schema}"
    query(f"CREATE SCHEMA {db}")
    try:
        yield query, schema
    finally:
        objects = query(
            "SELECT table_name, table_type FROM memory.information_schema.tables "
            f"WHERE table_schema = '{schema}' ORDER BY table_type DESC"
        )
        for name, kind in objects:
            object_type = "VIEW" if kind == "VIEW" else "TABLE"
            quoted = '"' + name.replace('"', '""') + '"'
            query(f"DROP {object_type} {db}.{quoted}")
        query(f"DROP SCHEMA {db}")


def generate(tmp_path, model, schema, catalog="memory", *, options=()):
    src, out = tmp_path / "model.yaml", tmp_path / "views.sql"
    src.write_text(yaml.safe_dump(model, allow_unicode=True), encoding="utf-8")
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "ossie_prestodb.cli",
            "-i",
            str(src),
            "-o",
            str(out),
            "--catalog",
            catalog,
            "--schema",
            schema,
            *map(str, options),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    # SQLGlot's tokenizer locates real terminators even inside quoted identifiers
    # and strings. Submit the original CLI bytes between them to the server.
    from sqlglot import Dialect, TokenType

    sql = out.read_text(encoding="utf-8")
    start = 0
    statements = []
    for token in Dialect.get_or_raise("presto").tokenize(sql):
        if token.token_type == TokenType.SEMICOLON:
            statements.append(sql[start : token.start].strip())
            start = token.end + 1
    assert not sql[start:].strip()
    return statements, run.stderr


def test_scott_rows_and_a01(database, tmp_path, record_property):
    import duckdb

    query, schema = database
    fixture = (SCOTT / "scott.sql").read_text(encoding="utf-8")
    with duckdb.connect() as oracle:
        oracle.execute(fixture)
        # Independent oracle for every source column, the renamed column and the
        # calculation. Normalize the driver's DATE and DECIMAL wire representation.
        expected = oracle.execute("SELECT *, sal + COALESCE(comm,0) FROM scott.emp ORDER BY empno").fetchall()
    expected = [[str(v) if isinstance(v, (date, Decimal)) else v for v in row] for row in expected]

    statements = sqlglot.parse(fixture, read="duckdb")
    (definition,) = [
        s.this
        for s in statements
        if isinstance(s, exp.Create) and isinstance(s.this, exp.Schema) and s.this.this.name == "emp"
    ]
    (values,) = [s.expression for s in statements if isinstance(s, exp.Insert) and s.this.name == "emp"]
    cols = [col for col in definition.expressions if isinstance(col, exp.ColumnDef)]
    types = ", ".join(f"{c.name} {c.kind.sql(dialect='presto')}" for c in cols)
    raw = f"memory.{schema}.source_emp"
    query(f"CREATE TABLE {raw} ({types})")
    query(f"INSERT INTO {raw} {values.sql(dialect='presto')}")

    scott = yaml.safe_load((SCOTT / "scott_model.ossie.yaml").read_text(encoding="utf-8"))
    (employee,) = [d for d in scott["datasets"] if d["name"] == "emp"]
    employee.update(source=raw)
    employee["fields"][1]["name"] = "employee_name"
    employee["fields"].append(
        {
            "name": "salary_plus_commission",
            "datatype": "Decimal",
            "expression": {"sql": "sal + COALESCE(comm, 0)"},
        }
    )
    model = {"version": scott["version"], "name": "payroll", "datasets": [employee]}
    ddl, diagnostics = generate(tmp_path, model, schema)
    (statement,) = ddl
    query(statement)
    view = f"memory.{schema}.emp"
    columns = query(f"SHOW COLUMNS FROM {view}")
    assert [col[0] for col in columns] == [field["name"] for field in employee["fields"]]
    assert columns[5][1] == "decimal(7,2)"
    assert query(f"SELECT * FROM {view} ORDER BY empno") == expected
    totals = query(f"SELECT SUM(sal), COUNT(*) FROM {view}")
    assert len(expected) == 14 and totals == [["29025.00", 14]]
    assert "omitted primary key emp" in diagnostics and "omitted metric emp.sum_sal" in diagnostics
    record_property("scott", json.dumps({"checked_rows": len(expected), "a01": totals, "ddl": statement}))


def test_canonical_tpcds_across_catalogs(database, tmp_path, record_property):
    query, schema = database
    model = yaml.safe_load((ROOT / "ossie/examples/tpcds_semantic_model.yaml").read_text(encoding="utf-8"))
    # The official model names tpcds.public. The PrestoDB generator exposes tiny.
    for ds in model["datasets"]:
        assert ds["source"] == "tpcds.public." + ds["name"]
        ds["source"] = "tpcds.tiny." + ds["name"]
    ddl, _ = generate(tmp_path, model, schema)
    counts = {}
    for ds, statement in zip(model["datasets"], ddl, strict=True):
        query(statement)
        name = ds["name"]
        view = f"memory.{schema}.{name}"
        assert [r[0] for r in query(f"SHOW COLUMNS FROM {view}")] == [f["name"] for f in ds["fields"]]
        (count,) = query(f"SELECT COUNT(*) FROM {view}")
        assert [count] == query(f"SELECT COUNT(*) FROM {ds['source']}") and count[0] > 0
        counts[name] = count[0]
    customer = next(ds for ds in model["datasets"] if ds["name"] == "customer")
    full = next(f["name"] for f in customer["fields"] if "||" in f["expression"]["sql"])
    actual = query(f'SELECT c_customer_sk, "{full}" FROM memory.{schema}.customer ORDER BY 1 LIMIT 20')
    control = query(
        "SELECT c_customer_sk, c_first_name || ' ' || c_last_name "
        "FROM tpcds.tiny.customer ORDER BY 1 LIMIT 20"
    )
    assert actual == control and len(actual) == 20
    record_property("tpcds", json.dumps(counts))


def test_quoted_names_nulls_decimal_and_redeployment(database, tmp_path):
    query, schema = database
    raw = f'memory.{schema}."raw.table"'
    query(f"""CREATE TABLE {raw} AS SELECT * FROM (VALUES
         (DECIMAL '0.10', DECIMAL '0.20', CAST(NULL AS VARCHAR)),
         (DECIMAL '0.10', CAST(NULL AS DECIMAL(2,2)), '東京'))
         t("retail price", "rebate", "label")""")
    model = {
        "name": "shop",
        "version": "0.3.0.dev0",
        "datasets": [
            {
                "source": raw,
                "name": "select",
                "fields": [
                    {"name": 'net "price"', "expression": {"sql": '"retail price" + COALESCE(rebate, 0.00)'}},
                    {"name": "標籤", "expression": {"sql": "label || ';'"}},
                    {"name": "MixedCase", "expression": {"sql": "rebate"}},
                    {"name": "capitalized", "expression": {"sql": "UPPER(label || 'abc')"}},
                ],
            }
        ],
    }
    ddl, diagnostics = generate(tmp_path, model, schema)
    query(ddl[0])
    view = f'memory.{schema}."select"'
    assert query(f"SHOW COLUMNS FROM {view}")[2][0] == "mixedcase"
    assert "lowercase metadata" in diagnostics
    sql = f'SELECT "net ""price""", "標籤" FROM {view} ORDER BY 1'
    assert query(sql) == [["0.10", "東京;"], ["0.30", None]]
    assert query(f'SELECT capitalized FROM {view} ORDER BY "net ""price"""') == [["東京ABC"], [None]]
    with pytest.raises(PrestoQueryError, match="(?i)already exists"):
        query(ddl[0])
    assert query(sql) == [["0.10", "東京;"], ["0.30", None]]


def test_null_strings_keep_varchar_through_view_and_outer_expression(database, tmp_path):
    query, schema = database
    raw = f"memory.{schema}.raw"
    query(f"CREATE TABLE {raw} AS SELECT 'abc' AS label")
    expressions = {
        "typed": "UPPER(NULL)",
        "prefix": "NULL || label",
        "suffix": "label || (NULL)",
        "nested": "UPPER(COALESCE(NULL, NULL) || label || NULL)",
        "control": "UPPER('a''b;--' || COALESCE(NULL, label))",
    }
    fields = [{"name": name, "expression": {"sql": sql}} for name, sql in expressions.items()]
    dataset = {"source": raw, "name": "strings", "fields": fields}
    deploy_model(query, tmp_path, {"name": "demo", "version": "0.3.0.dev0", "datasets": [dataset]}, schema)
    view = f"memory.{schema}.strings"
    columns = query(f"SHOW COLUMNS FROM {view}")
    assert [c[0] for c in columns] == list(expressions)
    assert all(c[1].startswith("varchar") for c in columns)
    assert query(f"SELECT *, COALESCE(prefix, 'empty') FROM {view}") == [
        [None, None, None, None, "A'B;--ABC", "empty"]
    ]


def test_read_only_tpcds_destination(database, tmp_path):
    query, schema = database
    model = {
        "name": "test",
        "version": "0.3.0.dev0",
        "datasets": [
            {
                "source": "tpcds.tiny.customer",
                "name": schema,
                "fields": [{"name": "id", "expression": {"sql": "c_customer_sk"}}],
            }
        ],
    }
    ddl, _ = generate(tmp_path, model, "tiny", catalog="tpcds")
    with pytest.raises(PrestoQueryError, match="(?i)does not support creating views"):
        query(ddl[0])


@pytest.mark.parametrize("extra_qualifier", [False, True])
def test_structured_table_parts_and_literal_dots_bind_different_tables(database, tmp_path, extra_qualifier):
    query, schema = database
    db = f"memory.{schema}"
    query(f"CREATE TABLE {db}.customer AS SELECT DECIMAL '1.25' AS amount")
    query(f"""CREATE TABLE {db}."{schema}.customer" AS SELECT DECIMAL '9.50' AS amount""")
    fields = [{"name": "amount", "datatype": "Decimal", "expression": {"sql": "amount"}}]
    model = {
        "name": "shop",
        "version": "0.3.0.dev0",
        "datasets": [
            {"name": name, "source": {"kind": "table", "identifier": parts}, "fields": fields}
            for name, parts in [
                ("qualified", ["memory", schema, "customer"] if extra_qualifier else [schema, "customer"]),
                ("dotted", [schema, f"{schema}.customer"] if extra_qualifier else [f"{schema}.customer"]),
            ]
        ],
    }
    checks, _ = generate(tmp_path, model, schema, options=["--check-types"])
    assert [query(check) for check in checks] == [[[True]], [[True]]]
    deploy_model(query, tmp_path, model, schema)
    assert query(f"SELECT q.amount, d.amount FROM {db}.qualified q CROSS JOIN {db}.dotted d") == [
        ["1.25", "9.50"]
    ]


def test_source_binding_and_decimal_overflow(database, tmp_path):
    query, schema = database
    src = f"memory.{schema}.amounts"
    query(f"CREATE TABLE {src} (amount DECIMAL(38,0))")
    field = {"name": "next_amount", "expression": {"sql": "absent + 1"}}
    model = {
        "name": "limits",
        "version": "0.3.0.dev0",
        "datasets": [{"source": src, "name": "projection", "fields": [field]}],
    }
    view = f"memory.{schema}.projection"
    ddl, _ = generate(tmp_path, model, schema)
    with pytest.raises(PrestoQueryError, match="(?i)absent.*cannot be resolved"):
        query(ddl[0])
    field["expression"]["sql"] = "amount + 1"
    ddl, _ = generate(tmp_path, model, schema)
    query(ddl[0])
    assert query(f"SELECT * FROM {view}") == []
    query(f"INSERT INTO {src} VALUES (NULL)")
    assert query(f"SELECT * FROM {view}") == [[None]]
    query(f"INSERT INTO {src} VALUES (DECIMAL '{'9' * 38}')")
    with pytest.raises(PrestoQueryError, match="(?i)overflow"):
        query(f"SELECT * FROM {view}")


@pytest.mark.parametrize(
    ("salary_type", "commission_type", "salary", "commission", "expected"),
    [
        ("INTEGER", "INTEGER", "100", "20", 120),
        ("DECIMAL(8,2)", "DECIMAL(8,2)", "0.10", "0.20", "0.30"),
        ("DECIMAL(8,2)", "DECIMAL(9,4)", "0.10", "0.2050", "0.3050"),
        ("DECIMAL(8,2)", "DECIMAL(8,2)", "0.10", None, "0.10"),
        ("DOUBLE", "DOUBLE", "0.10", "0.20", None),
        ("DECIMAL(8,2)", "DOUBLE", "0.10", "0.20", None),
        ("REAL", "REAL", "0.10", None, None),
    ],
)
def test_declared_decimal_on_empty_and_populated_sources(
    database, tmp_path, salary_type, commission_type, salary, commission, expected
):
    query, schema = database
    raw = f"memory.{schema}.payroll"
    query(f"CREATE TABLE {raw} (salary {salary_type}, commission {commission_type})")
    model = {
        "name": "payroll",
        "version": "0.3.0.dev0",
        "datasets": [
            {
                "name": "pay",
                "source": raw,
                "fields": [
                    {
                        "name": "n",
                        "datatype": "Decimal",
                        "expression": {"sql": "salary + COALESCE(commission,0)"},
                    }
                ],
            }
        ],
    }
    (check,), _ = generate(tmp_path, model, schema, options=["--check-types"])
    (ddl,), _ = generate(tmp_path, model, schema)
    query(ddl)
    if expected is None:
        with pytest.raises(PrestoQueryError, match="pay.n requires an exact Decimal"):
            query(check)
    else:
        assert query(check) == [[True]]
    comm = "NULL" if commission is None else f"CAST('{commission}' AS {commission_type})"
    query(f"INSERT INTO {raw} VALUES (CAST('{salary}' AS {salary_type}), {comm})")
    select = f"SELECT n FROM memory.{schema}.pay"
    if expected is None:
        with pytest.raises(PrestoQueryError, match="pay.n requires an exact Decimal"):
            query(select)
    else:
        assert query(select) == [[expected]]


def deploy_model(query, tmp_path, model, schema):
    statements, _ = generate(tmp_path, model, schema)
    for statement in statements:
        query(statement)


def metric_query(query, tmp_path, model, schema, statement):
    path = tmp_path / "metric.sql"
    path.write_text(statement, encoding="utf-8")
    (compiled,), _ = generate(tmp_path, model, schema, options=["--query", path])
    return query(compiled)


@pytest.mark.parametrize(
    "case_name",
    [
        "b04_one_side_counted_once",
        "b05_manager_counted_once",
        "b10_left_join_null_padding",
        "b11_right_join_keeps_non_managers",
    ],
)
def test_official_metric_queries_with_generated_views(database, tmp_path, record_property, case_name):
    query, schema = database
    model = yaml.safe_load((SCOTT / "scott_model.ossie.yaml").read_text(encoding="utf-8"))
    model["datasets"] = [d for d in model["datasets"] if d["name"] in {"emp", "dept", "pet"}]
    model["relationships"] = [
        r for r in model["relationships"] if {r["from"], r["to"]} <= {"emp", "dept", "pet"}
    ]
    fixture = sqlglot.parse((SCOTT / "scott.sql").read_text(encoding="utf-8"), read="duckdb")
    for dataset in model["datasets"]:
        table = dataset["name"]
        physical = f"memory.{schema}.raw_{table}"
        dataset["source"] = physical
        (definition,) = [
            s.this
            for s in fixture
            if isinstance(s, exp.Create) and isinstance(s.this, exp.Schema) and s.this.this.name == table
        ]
        (rows,) = [s.expression for s in fixture if isinstance(s, exp.Insert) and s.this.name == table]
        types = ", ".join(
            f"{col.name} {col.kind.sql(dialect='presto')}"
            for col in definition.expressions
            if isinstance(col, exp.ColumnDef)
        )
        query(f"CREATE TABLE {physical} ({types})")
        query(f"INSERT INTO {physical} {rows.sql(dialect='presto')}")
    deploy_model(query, tmp_path, model, schema)
    case = (SCOTT.parent / f"{case_name}.ost").read_text(encoding="utf-8")
    evidence = []
    for command in case.split("executeExpand(")[1:]:
        statement = command.split(");", 1)[0]
        grid = [
            [value.strip() for value in line.strip("|").split("|")]
            for line in command.splitlines()
            if line.startswith("| ")
        ]
        expected = grid[1:]
        assert expected
        path = tmp_path / "semantic.sql"
        path.write_text(statement, encoding="utf-8")
        (sql,), _ = generate(tmp_path, model, schema, options=["--query", path])
        actual = [["" if cell is None else str(cell) for cell in row] for row in query(sql)]
        assert actual == expected
        evidence.append({"rows": actual, "sql": sql})
    assert evidence
    record_property(case_name, json.dumps(evidence))


@pytest.mark.parametrize("structured", [False, True])
def test_self_join_uses_each_alias_key_and_logical_fields(database, tmp_path, structured):
    query, schema = database
    raw = f"memory.{schema}.staff"
    query(f"""CREATE TABLE {raw} AS SELECT * FROM (VALUES
        (1, NULL, 70, 999), (2, 1, 10, 888), (3, 1, 10, 777), (4, 2, 0, 666))
        t(person_id, manager_id, price, amount)""")
    fields = {
        "id": "person_id", "boss": "manager_id", "amount": "price",
        "_ossie_key_count": "amount", "_ossie_key_count_": "manager_id",
    }
    dataset = {
        "source": {"kind": "table", "identifier": ["memory", schema, "staff"]} if structured else raw,
        "name": "people",
        "primary_key": ["ID"],
        "fields": [{"name": name, "expression": {"sql": sql}} for name, sql in fields.items()],
        "metrics": [
            {"name": "total", "expression": {"sql": 'SUM("AMOUNT")'}},
            {"name": "other", "expression": {"sql": "SUM(_ossie_key_count)"}},
        ],
    }
    model = {"name": "demo", "version": "0.3.0.dev0", "datasets": [dataset]}
    deploy_model(query, tmp_path, model, schema)
    statement = """SELECT m.id, AGG(m.total) AS g0, AGG(e.total) AS take0, AGG(m.other) AS v1
                   FROM demo.people m LEFT OUTER JOIN demo.people e ON (m.id = e.boss)
                   GROUP BY m.id ORDER BY g0 DESC, m.id"""
    assert metric_query(query, tmp_path, model, schema, statement) == [
        [1, 70, 20, 999], [2, 10, 0, 888], [3, 10, None, 777], [4, 0, None, 666]
    ]


def test_stored_quotes_and_portable_names_survive_deployment(database, tmp_path):
    query, schema = database
    raw = f"memory.{schema}.raw_orders"
    query(f"CREATE TABLE {raw} AS SELECT 1 AS k, 10 AS a, 17 AS b, 23 AS c, 31 AS d")
    fields = {'"id"': "k", "Bill": "a", '"Bill"': "b", "$price": "c", "select": "d"}
    dataset = {
        "name": '"orders"',
        "source": raw,
        "primary_key": ['"id"'],
        "fields": [{"name": name, "expression": {"sql": sql}} for name, sql in fields.items()],
        "metrics": [
            {"name": '"total"', "expression": {"sql": 'SUM("""Bill""")'}},
            {"name": "total", "expression": {"sql": "SUM(Bill)"}},
            {"name": "price", "expression": {"sql": 'SUM("$price")'}},
            {"name": "chosen", "expression": {"sql": 'SUM("SELECT")'}},
        ],
    }
    model = {"name": "demo", "version": "0.3.0.dev0", "datasets": [dataset]}
    deploy_model(query, tmp_path, model, schema)
    statement = (
        'SELECT AGG(a."""total""") AS x, AGG(a.total) AS y, AGG(b.price) AS p, AGG(b.chosen) AS s '
        'FROM demo."""orders""" a JOIN demo."""orders""" b ON a."""id""" = b."""id"""'
    )
    assert metric_query(query, tmp_path, model, schema, statement) == [[17, 10, 23, 31]]


def test_joined_sum_keys_outer_groups_and_bad_data(database, tmp_path):
    query, schema = database
    db = f"memory.{schema}"
    query(f"""CREATE TABLE {db}.raw_orders AS SELECT * FROM (VALUES
        (1, 1, DECIMAL '100.00'), (1, 2, DECIMAL '100.00'), (2, 1, CAST(NULL AS DECIMAL(5,2))),
        (3, 1, DECIMAL '30.55')) AS t(shop_id,id,price)""")
    query(f"""CREATE TABLE {db}.raw_items AS SELECT * FROM (VALUES
        (11,1,1,'A'), (12,1,1,'A'), (13,1,2,'A'), (14,2,1,NULL), (15,9,9,'B')) AS t(id,shop_id,order_id,category)""")

    def field(name, sql):
        return {"name": name, "expression": {"sql": sql}}

    model = {
        "version": "0.3.0.dev0",
        "name": "sales",
        "datasets": [
            {
                "name": "orders",
                "source": f"{db}.raw_orders",
                "primary_key": ["shop_id", "id"],
                "fields": [
                    field("shop_id", "shop_id"),
                    field("id", "id"),
                    {**field("amount", "price"), "datatype": "Decimal"},
                ],
                "metrics": [
                    {**field("revenue", "SUM(amount)"), "datatype": "Decimal"},
                    field("order_count", "COUNT(*)"),
                    field("priced", "COUNT(amount)"),
                ],
            },
            {
                "name": "items",
                "source": f"{db}.raw_items",
                "primary_key": ["id"],
                "fields": [field(n, n) for n in ("shop_id", "order_id", "id", "category")],
                "metrics": [field("lines", "COUNT(*)")],
            },
        ],
    }
    deploy_model(query, tmp_path, model, schema)
    join = "FROM sales.orders o FULL JOIN sales.items i ON o.shop_id=i.shop_id AND o.id=i.order_id"
    metrics = (
        "AGG(o.revenue) AS revenue, AGG(o.order_count) AS orders, "
        "AGG(o.priced) AS priced, AGG(i.lines) AS lines"
    )
    grouped = f"SELECT i.category, {metrics} {join} GROUP BY i.category ORDER BY i.category NULLS LAST"
    assert metric_query(query, tmp_path, model, schema, grouped) == [
        ["A", "200.00", 2, 2, 3],
        ["B", None, 0, 0, 1],
        [None, "30.55", 2, 1, 1],
    ]
    assert metric_query(query, tmp_path, model, schema, f"SELECT {metrics} {join}") == [["230.55", 4, 3, 5]]
    # Two equally priced orders survive; one order with two items counts once.
    inner_join = join.replace("FULL JOIN", "INNER JOIN")
    assert metric_query(query, tmp_path, model, schema, f"SELECT {metrics} {inner_join}") == [
        ["200.00", 3, 2, 4]
    ]
    for side, expected in [("LEFT", ["230.55", 4, 3, 4]), ("RIGHT", ["200.00", 3, 2, 5])]:
        assert metric_query(
            query, tmp_path, model, schema, f"SELECT {metrics} {join.replace('FULL JOIN', side + ' JOIN')}"
        ) == [expected]

    no_matches = inner_join.replace("o.shop_id=i.shop_id", "o.shop_id=i.id")
    assert metric_query(query, tmp_path, model, schema, f"SELECT {metrics} {no_matches}") == [[None, 0, 0, 0]]

    # A Decimal metric also enforces precision when its argument is not a Decimal field.
    query(f"CREATE TABLE {db}.approx_source AS SELECT 1 AS id, DOUBLE '0.10' AS price")
    approx, items = model["datasets"]
    approx = {
        **approx,
        "name": "approx",
        "source": f"{db}.approx_source",
        "primary_key": ["id"],
        "fields": [field("id", "id"), field("amount", "price")],
    }
    approx_model = {**model, "datasets": [approx]}
    deploy_model(query, tmp_path, approx_model, schema)
    with pytest.raises(PrestoQueryError, match="approx.revenue requires an exact Decimal"):
        metric_query(
            query,
            tmp_path,
            {**model, "datasets": [approx, items]},
            schema,
            "SELECT AGG(o.revenue) AS revenue FROM sales.approx o JOIN sales.items i ON o.id=i.order_id",
        )

    # A real source row with a NULL key must be distinguished from an unmatched outer row.
    query(f"INSERT INTO {db}.raw_orders VALUES (4, NULL, DECIMAL '10.00')")
    with pytest.raises(PrestoQueryError, match="orders: NULL or duplicate primary key"):
        metric_query(query, tmp_path, model, schema, grouped)
    # Inner join drops the NULL key above, but both rows of the duplicated matching key contribute.
    query(f"INSERT INTO {db}.raw_orders VALUES (1, 1, DECIMAL '5.00')")
    with pytest.raises(PrestoQueryError, match="orders: NULL or duplicate primary key"):
        metric_query(query, tmp_path, model, schema, f"SELECT {metrics} {inner_join}")


def test_unicode_semantic_references_bind_the_exported_column(database, tmp_path):
    query, schema = database
    raw = f"memory.{schema}.raw_orders"
    query(f"CREATE TABLE {raw} AS SELECT * FROM (VALUES (1, 17), (2, 31)) AS t(k, amount)")
    dataset = {
        "name": "Straße",
        "source": raw,
        "primary_key": ["id"],
        "fields": [
            {"name": "id", "expression": {"sql": "k"}},
            {"name": "Größe", "expression": {"sql": "amount"}},
        ],
        "metrics": [{"name": "Maße", "expression": {"sql": "SUM(grösse)"}}],
    }
    model = {"name": "demo", "version": "0.3.0.dev0", "datasets": [dataset]}
    deploy_model(query, tmp_path, model, schema)
    statement = (
        'SELECT a.GRÖSSE, AGG(a.masse) AS n FROM demo.strasse a JOIN demo."STRASSE" b '
        'ON a.grösse = b."GRÖSSE" GROUP BY a."GRÖSSE" ORDER BY a.grösse'
    )
    assert metric_query(query, tmp_path, model, schema, statement) == [[17, 17], [31, 31]]
