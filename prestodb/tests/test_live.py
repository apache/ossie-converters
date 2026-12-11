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
from uuid import uuid4

import pytest
import sqlglot
import yaml
from sqlglot import exp

ROOT = Path(__file__).resolve().parents[2]
SCOTT = ROOT / "ossie/compliance/query/scott"
pytestmark = pytest.mark.live


@pytest.fixture
def database():
    port = os.environ.get("PRESTODB_PORT")
    if not port:
        pytest.skip("set PRESTODB_PORT to run against the PrestoDB test service")
    import prestodb

    conn = prestodb.dbapi.connect(
        host=os.environ.get("PRESTODB_HOST", "127.0.0.1"),
        port=int(port),
        user="ossie-converter-tests",
        catalog="memory",
        schema="default",
    )

    def query(sql):
        cursor = conn.cursor()
        cursor.execute(sql)
        return cursor.fetchall()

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
        conn.close()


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
    import prestodb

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
    with pytest.raises(prestodb.exceptions.PrestoQueryError, match="(?i)already exists"):
        query(ddl[0])
    assert query(sql) == [["0.10", "東京;"], ["0.30", None]]


def test_read_only_tpcds_destination(database, tmp_path):
    import prestodb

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
    with pytest.raises(prestodb.exceptions.PrestoQueryError, match="(?i)does not support creating views"):
        query(ddl[0])


def test_source_binding_and_decimal_overflow(database, tmp_path):
    import prestodb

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
    with pytest.raises(prestodb.exceptions.PrestoQueryError, match="(?i)absent.*cannot be resolved"):
        query(ddl[0])
    field["expression"]["sql"] = "amount + 1"
    ddl, _ = generate(tmp_path, model, schema)
    query(ddl[0])
    assert query(f"SELECT * FROM {view}") == []
    query(f"INSERT INTO {src} VALUES (NULL)")
    assert query(f"SELECT * FROM {view}") == [[None]]
    query(f"INSERT INTO {src} VALUES (DECIMAL '{'9' * 38}')")
    with pytest.raises(prestodb.exceptions.PrestoQueryError, match="(?i)overflow"):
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
    import prestodb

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
        with pytest.raises(prestodb.exceptions.PrestoQueryError, match="pay.n requires an exact Decimal"):
            query(check)
    else:
        assert query(check) == [[True]]
    comm = "NULL" if commission is None else f"CAST('{commission}' AS {commission_type})"
    query(f"INSERT INTO {raw} VALUES (CAST('{salary}' AS {salary_type}), {comm})")
    select = f"SELECT n FROM memory.{schema}.pay"
    if expected is None:
        with pytest.raises(prestodb.exceptions.PrestoQueryError, match="pay.n requires an exact Decimal"):
            query(select)
    else:
        assert query(select) == [[expected]]
