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

from collections import Counter
from pathlib import Path

import pytest
import yaml
from ossie.models import OssieSemanticModel
from ossie_prestodb import query as query_module
from ossie_prestodb.cli import main
from ossie_prestodb.query import compile_query

SCOTT = Path(__file__).resolve().parents[2] / "ossie/compliance/query/scott/scott_model.ossie.yaml"
JOIN = "FROM scott_model.emp e JOIN scott_model.dept d ON e.deptno = d.deptno"
COUNT = "AGG(e.emp_count) AS employees"


@pytest.mark.parametrize(
    "query",
    [
        f"SELECT SUM(e.sal) AS total {JOIN}",
        f"SELECT SUM(DISTINCT e.sal) AS total {JOIN}",
        f"SELECT AGG(e.avg_sal) AS average {JOIN}",
        f"SELECT AGG(d.missing) AS count {JOIN}",
        f"SELECT AGG(e.emp_count) {JOIN}",
        f"SELECT e.job, {COUNT} {JOIN}",
        f"SELECT {COUNT} {JOIN} WHERE d.deptno > 0",
        f"SELECT {COUNT} {JOIN} GROUP BY ROLLUP(e.job)",
        f"SELECT {COUNT} {JOIN} JOIN scott_model.dept other ON e.deptno = other.deptno",
        f"SELECT {COUNT} {JOIN.replace('JOIN', 'LEFT SEMI JOIN')}",
        f"SELECT {COUNT} {JOIN.replace('JOIN', 'LEFT INNER JOIN')}",
        f"SELECT {COUNT} {JOIN.replace('JOIN', 'RIGHT INNER JOIN')}",
        f"SELECT {COUNT} {JOIN.replace('JOIN', 'FULL INNER JOIN')}",
        f"SELECT {COUNT} {JOIN.replace('scott_model.emp', 'wrong.emp')}",
        f"SELECT {COUNT} {JOIN.replace('e.deptno = d.deptno', 'e.sal > d.deptno')}",
        f"SELECT {COUNT} {JOIN.replace('e.deptno = d.deptno', 'e.deptno = e.deptno')}",
        f"SELECT {COUNT} {JOIN}; SELECT 1",
    ],
)
def test_query_rejects_unsupported_shapes(query):
    model = OssieSemanticModel.from_ossie_yaml(SCOTT.read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        compile_query(model, query, "memory", "analytics")


@pytest.mark.parametrize("kind", ["INNER", "LEFT OUTER", "RIGHT OUTER", "FULL OUTER"])
def test_explicit_join_kind_preserves_the_join_side(kind):
    model = OssieSemanticModel.from_ossie_yaml(SCOTT.read_text(encoding="utf-8"))
    join = JOIN.replace("JOIN", f"{kind} JOIN")
    sql = compile_query(model, f"SELECT {COUNT} {join}; /* done */", "memory", "analytics")
    assert f"\n  {kind.split()[0]} JOIN " in sql


def test_query_cli_preserves_files_then_retries(tmp_path, capsys):
    source = tmp_path / "query.sql"
    out = tmp_path / "result.sql"
    args = [
        "-i", str(SCOTT), "--query", str(source), "-o", str(out),
        "--catalog", "memory", "--schema", "s",
    ]
    sql = f'SELECT AGG(e.emp_count) AS "a;""b" {JOIN}; -- end'
    out.write_bytes(b"previous")
    for bad in (sql + "\nSELECT 2", sql.replace("JOIN", "LEFT INNER JOIN")):
        source.write_text(bad, encoding="utf-8")
        with pytest.raises(SystemExit) as error:
            main(args)
        assert error.value.code == 1
        assert "Traceback" not in capsys.readouterr().err
        assert out.read_bytes() == b"previous"
    source.write_text(sql, encoding="utf-8-sig")
    original = source.read_bytes()
    with pytest.raises(SystemExit):
        main([*args, "-o", str(source)])
    assert source.read_bytes() == original
    assert main(args) == 0
    assert 'AS "a;""b"' in out.read_text(encoding="utf-8")
    assert set(tmp_path.iterdir()) == {source, out}


@pytest.mark.parametrize("key", [None, ["absent"]])
def test_measured_relation_requires_a_declared_projected_key(key):
    model = OssieSemanticModel.from_ossie_yaml(SCOTT.read_text(encoding="utf-8"))
    datasets = [d.model_copy(update={"primary_key": key}) if d.name == "emp" else d for d in model.datasets]
    with pytest.raises(ValueError, match="primary key|unknown field"):
        compile_query(
            model.model_copy(update={"datasets": datasets}), f"SELECT {COUNT} {JOIN}", "memory", "analytics"
        )


def test_metric_ignores_opaque_ossie_dialect():
    doc = yaml.safe_load(SCOTT.read_text(encoding="utf-8"))
    emp = next(ds for ds in doc["datasets"] if ds["name"] == "emp")
    metric = next(m for m in emp["metrics"] if m["name"] == "emp_count")
    opaque = {"dialect": "OSSIE_SQL_2026", "expression": "COUNT(job)"}
    ansi = {"dialect": "ANSI_SQL", "expression": "COUNT(*)"}
    query = f"SELECT {COUNT} {JOIN}"

    metric["expression"] = {"nonportable_dialects": [opaque]}
    with pytest.raises(ValueError, match=r"e\.emp_count: expected portable"):
        compile_query(OssieSemanticModel.model_validate(doc), query, "memory", "analytics")

    metric["expression"] = {"nonportable_dialects": [opaque, ansi]}
    sql = compile_query(OssieSemanticModel.model_validate(doc), query, "memory", "analytics")
    assert "COUNT(*) FILTER" in sql


def _compile_salary_metric(expression, field_name):
    doc = yaml.safe_load(SCOTT.read_text(encoding="utf-8"))
    emp = next(ds for ds in doc["datasets"] if ds["name"] == "emp")
    salary = next(f for f in emp["fields"] if f["name"] == "sal")
    salary["name"] = field_name
    metric = next(m for m in emp["metrics"] if m["name"] == "sum_sal")
    metric["expression"] = expression
    query = f"SELECT AGG(e.sum_sal) AS total {JOIN}"
    return compile_query(OssieSemanticModel.model_validate(doc), query, "memory", "analytics")


@pytest.mark.parametrize(
    ("formula", "field_name"),
    [
        ('SUM("sal")', "sal"),
        ('COUNT("SaL")', "sal"),
        ('SUM("NET PAY")', "Net Pay"),
        ('SUM("$PRICE")', "$price"),
        ('SUM("a$b")', "a$b"),
        ('SUM("région")', "région"),
        ('SUM("e\u0301")', "e\u0301"),
        ('SUM("select")', "select"),
        ('SUM("A.B")', "a.b"),
        ('SUM("BILL")', '"Bill"'),
        ('SUM("Bill")', '"Bill"'),
    ],
)
def test_portable_metric_rejects_mismatched_quoted_field(formula, field_name):
    with pytest.raises(ValueError, match=r'e\.sum_sal: unknown field "'):
        _compile_salary_metric({"sql": formula}, field_name)


@pytest.mark.parametrize(
    ("expression", "field_name", "expected"),
    [
        ({"sql": "SUM(SaL)"}, "sal", '"sal"'),
        ({"sql": 'SUM("SAL")'}, "Sal", '"Sal"'),
        ({"sql": 'COUNT("Net Pay")'}, "Net Pay", '"Net Pay"'),
        ({"sql": 'SUM("Net ""Pay""")'}, 'Net "Pay"', '"Net ""Pay"""'),
        ({"sql": 'SUM("$price")'}, "$price", '"$price"'),
        ({"sql": 'SUM("A$B")'}, "a$b", '"a$b"'),
        ({"sql": 'SUM("RÉGION")'}, "région", '"région"'),
        ({"sql": 'SUM("_A٣")'}, "_a٣", '"_a٣"'),
        ({"sql": 'SUM("٣a")'}, "٣a", '"٣a"'),
        ({"sql": 'SUM("A\u0903")'}, "a\u0903", '"a\u0903"'),
        ({"sql": 'SUM("a²")'}, "a²", '"a²"'),
        ({"sql": 'SUM("E\u0301")'}, "e\u0301", '"e\u0301"'),
        ({"sql": 'SUM("a.b")'}, "a.b", '"a.b"'),
        ({"sql": 'SUM("SELECT")'}, "select", '"select"'),
        ({"sql": 'SUM("name /*note*/")'}, "name /*note*/", '"name /*note*/"'),
        ({"sql": 'SUM("""Bill""")'}, '"Bill"', '"""Bill"""'),
        ({"sql": 'SUM("""Net """"Pay""""""")'}, '"Net ""Pay"""', '"""Net """"Pay"""""""'),
        ({"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": 'SUM("SaL")'}]}, "sal", '"sal"'),
    ],
)
def test_metric_binds_the_declared_view_column(expression, field_name, expected):
    sql = _compile_salary_metric(expression, field_name)
    assert f'"e".{expected} AS v0' in sql


@pytest.mark.parametrize("name", ["$PRICE", "٣A", "A²"])
def test_irregular_portable_field_reference_needs_quotes(name):
    with pytest.raises(ValueError, match="e.sum_sal: expected a regular or quoted"):
        _compile_salary_metric({"sql": f"SUM({name})"}, name)


def test_stored_quotes_in_model_dataset_key_and_metric():
    dataset = {
        "name": '"orders"',
        "source": "raw",
        "primary_key": ['"id"'],
        "fields": [
            {"name": '"id"', "expression": {"sql": "key_col"}},
            {"name": "id", "expression": {"sql": "amount"}},
        ],
        "metrics": [{"name": '"total"', "expression": {"sql": "SUM(id)"}}],
    }
    model = OssieSemanticModel.model_validate(
        {"name": '"shop"', "version": "0.3.0.dev0", "datasets": [dataset]}
    )
    table = '"""shop"""."""orders"""'
    statement = (
        f'SELECT AGG(a."""total""") AS n FROM {table} a JOIN {table} b '
        'ON a."""id""" = b."""id"""'
    )
    sql = compile_query(model, statement, "memory", "s")
    assert 'FROM "memory"."s"."""orders""" AS "a"' in sql
    assert 'PARTITION BY "a"."""id"""' in sql
    assert 'ON "a"."""id""" = "b"."""id"""' in sql
    assert '"a"."id" AS v0' in sql
    with pytest.raises(ValueError, match="unknown or ambiguous dataset metric"):
        compile_query(model, statement.replace('"""total"""', 'total'), "memory", "s")


@pytest.fixture
def identifier_checks(monkeypatch):
    calls = Counter()
    original = query_module._stored_key

    def record(name):
        calls[name] += 1
        return original(name)

    monkeypatch.setattr(query_module, "_stored_key", record)
    return calls


def test_portable_field_names_are_normalized_once_per_query(identifier_checks):
    model = OssieSemanticModel.from_ossie_yaml(SCOTT.read_text(encoding="utf-8"))
    join = "FROM scott_model.emp e JOIN scott_model.emp m ON e.mgr = m.empno"
    measures = "AGG(e.sum_sal) AS pay, AGG(e.comm_count) AS commissions, AGG(m.sum_sal) AS manager_pay"
    sql = compile_query(model, f"SELECT {measures} {join}", "memory", "analytics")
    assert '"e"."sal" AS v0' in sql and '"e"."comm" AS v1' in sql and '"m"."sal" AS v2' in sql
    # Both aliases index the same dataset, sharing normalization within this query.
    assert identifier_checks["empno"] == identifier_checks["ename"] == 1

    with pytest.raises(ValueError, match="e.avg_sal"):
        compile_query(model, f"SELECT {measures}, AGG(e.avg_sal) AS bad {join}", "memory", "analytics")
    assert identifier_checks["empno"] == identifier_checks["ename"] == 2
    assert compile_query(model, f"SELECT {measures} {join}", "memory", "analytics") == sql
    assert identifier_checks["empno"] == identifier_checks["ename"] == 3


def test_portable_field_cache_preserves_spelling_and_dataset_scope():
    doc = yaml.safe_load(SCOTT.read_text(encoding="utf-8"))
    for dataset, name in [("emp", "Net Pay"), ("dept", "NET PAY")]:
        ds = next(ds for ds in doc["datasets"] if ds["name"] == dataset)
        ds["fields"].append({"name": name, "expression": {"sql": "deptno"}})
        ds["metrics"].append({"name": "total", "expression": {"sql": f'SUM("{name}")'}})
    model = OssieSemanticModel.model_validate(doc)
    sql = compile_query(model, f"SELECT AGG(e.total) AS a, AGG(d.total) AS b {JOIN}", "memory", "s")
    assert '"e"."Net Pay" AS v0' in sql
    assert '"d"."NET PAY" AS v1' in sql


def test_count_star_and_ansi_skip_portable_field_lookup(monkeypatch):
    lookups = []
    resolve = query_module.Relation.semantic_column

    def record(self, ref, *args):
        lookups.append(ref.sql())
        return resolve(self, ref, *args)

    monkeypatch.setattr(query_module.Relation, "semantic_column", record)
    model = OssieSemanticModel.from_ossie_yaml(SCOTT.read_text(encoding="utf-8"))
    assert "COUNT(*) FILTER" in compile_query(model, f"SELECT {COUNT} {JOIN}", "memory", "s")
    ansi = {"dialect": "ANSI_SQL", "expression": 'SUM("SaL")'}
    assert '"e"."sal" AS v0' in _compile_salary_metric({"nonportable_dialects": [ansi]}, "sal")
    # Only the joins need semantic lookup. Neither measure resolves a portable argument.
    assert lookups == ["e.deptno", "d.deptno"] * 2


def test_ambiguous_metric_is_not_resolved_by_order():
    doc = yaml.safe_load(SCOTT.read_text(encoding="utf-8"))
    emp = next(ds for ds in doc["datasets"] if ds["name"] == "emp")
    emp["metrics"].append({"name": "EMP_COUNT", "expression": {"sql": "COUNT(job)"}})
    for _ in range(2):
        with pytest.raises(ValueError, match="ambiguous dataset metric"):
            compile_query(OssieSemanticModel.model_validate(doc), f"SELECT {COUNT} {JOIN}", "a", "b")
        emp["metrics"].reverse()


def test_ambiguous_portable_metric_field_is_not_resolved_by_order():
    doc = yaml.safe_load(SCOTT.read_text(encoding="utf-8"))
    emp = next(ds for ds in doc["datasets"] if ds["name"] == "emp")
    emp["fields"].extend(
        [
            {"name": "Straße", "expression": {"sql": "sal"}},
            {"name": "STRASSE", "expression": {"sql": "comm"}},
        ]
    )
    metric = next(m for m in emp["metrics"] if m["name"] == "sum_sal")
    metric["expression"] = {"sql": "SUM(strasse)"}
    for _ in range(2):
        with pytest.raises(ValueError, match="ambiguous field"):
            model = OssieSemanticModel.model_validate(doc)
            compile_query(model, f"SELECT AGG(e.sum_sal) AS total {JOIN}", "a", "b")
        emp["fields"].reverse()


@pytest.mark.parametrize(
    "sql", ['SUM("sal")', "SUM(sal + comm)", "SUM(DISTINCT sal)", " ", "COUNT(*) FILTER (WHERE FALSE)"]
)
def test_invalid_portable_metric_cannot_fall_back_to_ansi(sql):
    ansi = {"dialect": "ANSI_SQL", "expression": "COUNT(*)"}
    with pytest.raises(ValueError, match="e.sum_sal"):
        _compile_salary_metric({"sql": sql, "nonportable_dialects": [ansi]}, "sal")


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        ("e.job", "ranked.g0 ASC NULLS LAST"),
        ("e.job DESC", "ranked.g0 DESC NULLS FIRST"),
        ("e.job DESC NULLS LAST", "ranked.g0 DESC NULLS LAST"),
        ("employees ASC NULLS FIRST", '"employees" ASC NULLS FIRST'),
        ("employees DESC, e.job", '"employees" DESC NULLS FIRST, ranked.g0 ASC NULLS LAST'),
    ],
)
def test_query_null_order(order, expected):
    model = OssieSemanticModel.from_ossie_yaml(SCOTT.read_text(encoding="utf-8"))
    query = f"SELECT e.job, {COUNT} {JOIN} GROUP BY e.job ORDER BY {order}"
    assert compile_query(model, query, "memory", "analytics").endswith(f"ORDER BY {expected};\n")


@pytest.mark.parametrize("ref", ["strasse", "STRASSE", '"STRASSE"'])
def test_semantic_references_keep_stored_spelling(ref):
    dataset = {
        "name": "Straße",
        "source": "raw",
        "primary_key": ["Straße"],
        "fields": [{"name": "Straße", "expression": {"sql": "k"}}],
        "metrics": [{"name": "Maße", "expression": {"sql": "SUM(strasse)"}}],
    }
    model = OssieSemanticModel.model_validate(
        {"name": "Straße", "version": "0.3.0.dev0", "datasets": [dataset]}
    )
    statement = (
        f'SELECT a.{ref}, AGG(a."MASSE") AS n FROM {ref}.{ref} a JOIN {ref}.{ref} b '
        f'ON a.{ref} = b.{ref} GROUP BY a.{ref} ORDER BY a.{ref}'
    )
    sql = compile_query(model, statement, "memory", "s")
    assert '"memory"."s"."Straße" AS "a"' in sql
    assert '"a"."Straße" AS g0' in sql and '"a"."Straße" AS v1' in sql
    assert 'ON "a"."Straße" = "b"."Straße"' in sql
    assert "ORDER BY ranked.g0" in sql
    assert compile_query(model, statement.replace('"MASSE"', "masse"), "memory", "s") == sql


@pytest.mark.parametrize(
    ("old", "new", "detail"),
    [
        ("scott_model.", '"scott_model".', "expected dataset in model"),
        (".emp ", '."emp" ', "unknown or ambiguous dataset"),
        ("e.emp_count", 'e."emp_count"', "unknown or ambiguous dataset metric"),
        ("e.deptno", 'e."deptno"', "unknown field"),
        ("SELECT e.job", 'SELECT e."job"', "unknown field"),
        ("GROUP BY e.job", 'GROUP BY e."job"', "unknown field"),
        ("ORDER BY e.job", 'ORDER BY e."job"', "unknown field"),
    ],
)
def test_quoted_semantic_references_are_exact(old, new, detail):
    model = OssieSemanticModel.from_ossie_yaml(SCOTT.read_text(encoding="utf-8"))
    sql = f"SELECT e.job, {COUNT} {JOIN} GROUP BY e.job ORDER BY e.job"
    assert compile_query(model, sql.replace(old, new.upper()), "memory", "s")
    with pytest.raises(ValueError, match=detail):
        compile_query(model, sql.replace(old, new), "memory", "s")


def test_ambiguous_grouping_field_is_not_resolved_by_order():
    doc = yaml.safe_load(SCOTT.read_text(encoding="utf-8"))
    emp = next(ds for ds in doc["datasets"] if ds["name"] == "emp")
    emp["fields"].extend([
        {"name": "Straße", "expression": {"sql": "sal"}},
        {"name": "STRASSE", "expression": {"sql": "comm"}},
    ])
    for _ in range(2):
        model = OssieSemanticModel.model_validate(doc)
        with pytest.raises(ValueError, match="ambiguous field"):
            compile_query(model, f"SELECT {COUNT} {JOIN} GROUP BY e.strasse", "a", "b")
        emp["fields"].reverse()


def test_irregular_grouping_name_requires_quotes_and_exact_spelling():
    doc = yaml.safe_load(SCOTT.read_text(encoding="utf-8"))
    emp = next(ds for ds in doc["datasets"] if ds["name"] == "emp")
    emp["fields"].append({"name": "$PRICE", "expression": {"sql": "sal"}})
    model = OssieSemanticModel.model_validate(doc)
    prefix = f"SELECT {COUNT} {JOIN} GROUP BY e."
    assert '"e"."$PRICE" AS g0' in compile_query(model, prefix + '"$PRICE"', "a", "b")
    with pytest.raises(ValueError, match="regular or quoted"):
        compile_query(model, prefix + "$PRICE", "a", "b")
    with pytest.raises(ValueError, match="unknown field"):
        compile_query(model, prefix + '"$price"', "a", "b")
