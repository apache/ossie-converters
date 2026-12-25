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

"""Opt-in comparison of the original view, exported DDL and a physical baseline."""

import os
import subprocess
from contextlib import ExitStack, contextmanager
from uuid import uuid4

import pytest
import yaml

from ossie_hologres import hologres_to_ossie, ossie_to_hologres, render_ddl

pytestmark = pytest.mark.skipif(
    os.environ.get("OSSIE_HOLOGRES_LIVE") != "1",
    reason="set OSSIE_HOLOGRES_LIVE=1 and configure libpq to use a test database",
)


def _sql(statement: str) -> str:
    result = subprocess.run(
        ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-f", "-"],
        input=statement,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        pytest.fail(result.stderr)
    return result.stdout.strip()


def _read_model(schema, view):
    text = _sql(f"""
        SELECT property_value FROM hologres.hg_semantic_view_properties
        WHERE schema_name = '{schema}' AND view_name = '{view}' AND property_key = 'model_yaml';
    """)
    return yaml.safe_load(text)


def _check_cleanup(schema):
    assert _sql(f"SELECT count(*) FROM pg_namespace WHERE nspname = '{schema}';") == "0"


@contextmanager
def _workspace():
    schema = "ossie_test_" + uuid4().hex
    with ExitStack() as cleanup:
        _sql(f"CREATE SCHEMA {schema};")
        cleanup.callback(_check_cleanup, schema)
        cleanup.callback(_sql, f"DROP SCHEMA {schema};")
        for table in ("orders", "customers"):
            cleanup.callback(_sql, f"DROP TABLE IF EXISTS {schema}.{table};")
        for view in ("sales", "recreated"):
            cleanup.callback(_sql, f"DROP SEMANTIC VIEW IF EXISTS {schema}.{view};")
        yield schema


def test_cleanup_after_error():
    with pytest.raises(RuntimeError, match="interrupted"), _workspace() as schema:
        _sql(f"CREATE TABLE {schema}.orders (id int);")
        raise RuntimeError("interrupted")
    _check_cleanup(schema)


def test_sales_recreation():
    version = _sql("SELECT hg_version();")
    assert "Hologres" in version
    with _workspace() as schema:
        _sql(f"""
            CREATE TABLE {schema}.customers (customer_id int PRIMARY KEY, city text, credit_limit int);
            CREATE TABLE {schema}.orders (order_id int PRIMARY KEY, customer_id int, amount int, status text);
            INSERT INTO {schema}.customers VALUES (1, '杭州', 100), (2, '杭州', 200);
            INSERT INTO {schema}.orders VALUES (1, 1, 10, 'paid'), (2, 1, 20, 'paid'), (3, 2, 30, 'paid');
            CREATE SEMANTIC VIEW {schema}.sales
              TABLES (o AS {schema}.orders PRIMARY KEY (order_id),
                      c AS {schema}.customers PRIMARY KEY (customer_id))
              RELATIONSHIPS (order_customer AS o(customer_id) REFERENCES c)
              DIMENSIONS (o.status_dim AS o.status, c.city_dim AS c.city COMMENT = '客户城市')
              METRICS (o.total AS sum(o.amount) COMMENT = '订单金额',
                       o.order_count AS count(*), c.credit AS sum(c.credit_limit))
              COMMENT = '销售分析';
        """)
        doc = hologres_to_ossie(_read_model(schema, "sales"))
        doc["name"] = "recreated"
        with pytest.warns(UserWarning, match="database"):
            ddl = render_ddl(ossie_to_hologres(doc), schema=schema)
        _sql(ddl)
        assert hologres_to_ossie(_read_model(schema, "recreated")) == doc

        # Aggregate orders first so that customer credits are counted once.
        baseline = _sql(f"""
            SELECT c.city, sum(o.total), sum(o.n), sum(c.credit_limit)
            FROM {schema}.customers c JOIN (
                SELECT customer_id, sum(amount) AS total, count(*) AS n
                FROM {schema}.orders GROUP BY customer_id
            ) o ON o.customer_id = c.customer_id GROUP BY c.city;
        """)
        assert baseline == "杭州|60|3|300"
        for view in ("sales", "recreated"):
            actual = _sql(f"""
                SELECT city_dim, AGG(total), AGG(order_count), AGG(credit)
                FROM {schema}.{view} GROUP BY city_dim;
            """)
            assert actual == baseline


def test_quoted_names_and_aggregates():
    with _workspace() as schema:
        _sql(f"""
            CREATE TABLE {schema}.orders ("Value" int, "group" text);
            INSERT INTO {schema}.orders VALUES (10, 'a'), (20, 'a'), (20, 'a');
        """)
        native = {
            "name": "sales",
            "description": "client's orders",
            "tables": [
                {
                    "name": "t",
                    "base_table": {"schema": schema, "table": "orders"},
                    "dimensions": [{"name": "group_dim", "expr": 'upper(t."group")'}],
                    "metrics": [
                        {"name": "distinct_n", "expr": 'count(distinct t."Value")'},
                        {"name": "smallest", "expr": 'min(t."Value")'},
                        {"name": "largest", "expr": 'max(t."Value")'},
                        {"name": "mean", "expr": 'avg(t."Value")'},
                    ],
                }
            ],
        }
        _sql(render_ddl(ossie_to_hologres(hologres_to_ossie(native)), schema=schema))
        assert _read_model(schema, "sales")["description"] == "client's orders"
        actual = _sql(f"""
            SELECT group_dim, AGG(distinct_n), AGG(smallest), AGG(largest), round(AGG(mean), 1)
            FROM {schema}.sales GROUP BY group_dim;
        """)
        assert actual == "A|2|10|20|16.7"


def test_portable_arithmetic_and_nulls():
    with _workspace() as schema:
        _sql(f"""
            CREATE TABLE {schema}.orders (amount int, other int);
            INSERT INTO {schema}.orders VALUES (5, NULL);
        """)
        doc = {
            "version": "0.3.0.dev0",
            "name": "sales",
            "datasets": [
                {
                    "name": "o",
                    "source": f"{schema}.orders",
                    "metrics": [
                        {"name": "half", "expression": {"sql": "SUM(source.amount / 2)"}},
                        {
                            "name": "largest",
                            "expression": {"sql": "SUM(GREATEST(source.amount, source.other))"},
                        },
                    ],
                }
            ],
        }
        _sql(render_ddl(ossie_to_hologres(doc), schema=schema))
        actual = _sql(f"""
            SELECT round(AGG(half), 1), AGG(largest) IS NULL FROM {schema}.sales;
        """)
        assert actual == "2.5|t"
