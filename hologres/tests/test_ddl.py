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

import pytest

from ossie_hologres import render_ddl


def test_sales_ddl(sales):
    with pytest.warns(UserWarning, match="demo"):
        ddl = render_ddl(sales, schema="mart")
    assert ddl.startswith('CREATE SEMANTIC VIEW "mart"."sales"')
    assert '"o" AS "retail"."orders" PRIMARY KEY ("order_id")' in ddl
    assert '"order_customer" AS "o"("customer_id") REFERENCES "c"("customer_id")' in ddl
    assert '"c"."city_dim" AS "c"."city" COMMENT = \'客户城市\'' in ddl
    assert '"o"."total" AS SUM("o"."amount") COMMENT = \'订单金额\'' in ddl
    assert ddl.endswith("COMMENT = '销售分析';\n")
    assert "demo" not in ddl


def test_quoted_identifiers_and_comments():
    view = {
        "name": 'a"b',
        "description": "client's view",
        "tables": [
            {
                "name": "order",
                "base_table": {"schema": "a.b", "table": 'select"t'},
                "dimensions": [
                    {"name": "城市", "expr": '''"order"."City"''', "description": "it's"}
                ],
            }
        ],
    }
    sql = render_ddl(view, schema='test"schema')
    assert 'CREATE SEMANTIC VIEW "test""schema"."a""b"' in sql
    assert '"order" AS "a.b"."select""t"' in sql
    assert '"order"."城市" AS "order"."City" COMMENT = \'it\'\'s\'' in sql
    assert "COMMENT = 'client''s view'" in sql
    assert "METRICS" not in sql and "RELATIONSHIPS" not in sql


def test_reject_multiple_databases(sales):
    sales["tables"][1]["base_table"]["database"] = "another"
    with pytest.raises(ValueError, match="database"):
        render_ddl(sales)


@pytest.mark.parametrize(
    "expr",
    [
        "o.status; DROP TABLE orders",
        "c.city",
        "SUM(o.amount)",
        "SELECT 1",
        "BEGIN",
        "COMMIT",
        "VALUES (1)",
        "GEN_RANDOM_UUID()",
        "ROW_NUMBER()",
    ],
)
def test_ddl_validates_raw_native_input(sales, expr):
    sales["tables"][0]["dimensions"][0]["expr"] = expr
    with pytest.raises(ValueError, match="status_dim"):
        render_ddl(sales)
