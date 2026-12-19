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

from pathlib import Path

import pytest
import yaml
from ossie.models import OssieSemanticModel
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
    [('SUM("sal")', "sal"), ('COUNT("SaL")', "sal"), ('SUM("NET PAY")', "Net Pay")],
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
        ({"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": 'SUM("SaL")'}]}, "sal", '"sal"'),
    ],
)
def test_metric_binds_the_declared_view_column(expression, field_name, expected):
    sql = _compile_salary_metric(expression, field_name)
    assert f'"e".{expected} AS v0' in sql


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
