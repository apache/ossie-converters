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

from ossie_metabase.mbql import (
    AggregateFailure,
    SimpleAggregate,
    extract_native_sql,
    extract_simple_aggregate_from_mbql,
)


def test_count_aggregate():
    query = {
        "lib/type": "mbql/query",
        "database": "Shop DB",
        "stages": [
            {
                "lib/type": "mbql.stage/mbql",
                "source-table": ["Shop DB", "PUBLIC", "ORDERS"],
                "aggregation": [["count", {}]],
            }
        ],
    }
    result = extract_simple_aggregate_from_mbql(query)
    assert isinstance(result, SimpleAggregate)
    assert result.sql == "COUNT(*)"
    assert result.op == "count"


def test_sum_field_aggregate():
    query = {
        "lib/type": "mbql/query",
        "database": "Shop DB",
        "stages": [
            {
                "lib/type": "mbql.stage/mbql",
                "source-table": ["Shop DB", "PUBLIC", "ORDERS"],
                "aggregation": [
                    [
                        "sum",
                        {},
                        [
                            "field",
                            {"base-type": "type/Float"},
                            ["Shop DB", "PUBLIC", "ORDERS", "TOTAL"],
                        ],
                    ]
                ],
            }
        ],
    }
    result = extract_simple_aggregate_from_mbql(query)
    assert isinstance(result, SimpleAggregate)
    assert result.sql == "SUM(TOTAL)"
    assert result.field_name == "TOTAL"


def test_filtered_aggregate_refused():
    query = {
        "lib/type": "mbql/query",
        "database": "Shop DB",
        "stages": [
            {
                "lib/type": "mbql.stage/mbql",
                "source-table": ["Shop DB", "PUBLIC", "ORDERS"],
                "filters": [["!=", ["field", {}, ["Shop DB", "PUBLIC", "ORDERS", "TOTAL"]], 0]],
                "aggregation": [["count", {}]],
            }
        ],
    }
    result = extract_simple_aggregate_from_mbql(query)
    assert isinstance(result, AggregateFailure)
    assert "filters" in result.reason


def test_native_sql_extracted():
    query = {
        "lib/type": "mbql/query",
        "database": "Shop DB",
        "native": {"query": "SELECT SUM(total) FROM orders"},
    }
    result = extract_native_sql(query)
    assert result == "SELECT SUM(total) FROM orders"


def test_native_template_refused():
    query = {"native": {"query": "SELECT * FROM orders WHERE id = {{id}}"}}
    result = extract_native_sql(query)
    assert isinstance(result, AggregateFailure)


def test_distinct_aggregate():
    query = {
        "lib/type": "mbql/query",
        "database": "Shop DB",
        "stages": [
            {
                "lib/type": "mbql.stage/mbql",
                "source-table": ["Shop DB", "PUBLIC", "ORDERS"],
                "aggregation": [
                    [
                        "distinct",
                        {},
                        [
                            "field",
                            {"base-type": "type/Integer"},
                            ["Shop DB", "PUBLIC", "ORDERS", "CUSTOMER_ID"],
                        ],
                    ]
                ],
            }
        ],
    }
    result = extract_simple_aggregate_from_mbql(query)
    assert isinstance(result, SimpleAggregate)
    assert result.sql == "COUNT(DISTINCT CUSTOMER_ID)"
    assert result.op == "distinct"


def test_count_where_refused():
    query = {
        "lib/type": "mbql/query",
        "database": "Shop DB",
        "stages": [
            {
                "lib/type": "mbql.stage/mbql",
                "source-table": ["Shop DB", "PUBLIC", "ORDERS"],
                "aggregation": [
                    [
                        "count-where",
                        {},
                        [">", {}, ["field", {}, ["Shop DB", "PUBLIC", "ORDERS", "TOTAL"]], 100],
                    ]
                ],
            }
        ],
    }
    result = extract_simple_aggregate_from_mbql(query)
    assert isinstance(result, AggregateFailure)
    assert "CountIf" in result.reason or "count-where" in result.reason


def test_native_pmbql_stage():
    query = {
        "lib/type": "mbql/query",
        "database": "Shop DB",
        "stages": [
            {
                "lib/type": "mbql.stage/native",
                "native": "SELECT COUNT(*) FROM ORDERS",
            }
        ],
    }
    result = extract_native_sql(query)
    assert result == "SELECT COUNT(*) FROM ORDERS"
