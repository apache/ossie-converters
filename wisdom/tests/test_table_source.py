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

"""Dataset sources with quoted names, in both directions."""

import json
import sqlite3
from pathlib import Path

import pytest

from ossie import (
    OssieDataset,
    OssieDialect,
    OssieDialectExpression,
    OssieExpression,
    OssieField,
    OssieSemanticModel,
)
from ossie_wisdom import OssieToWisdomConverter, WisdomToOssieConverter


def _export(dialect, source):
    expression = OssieExpression(
        nonportable_dialects=[OssieDialectExpression(dialect=OssieDialect(dialect), expression="id")]
    )
    dataset = OssieDataset(name="t", source=source, fields=[OssieField(name="id", expression=expression)])
    return OssieToWisdomConverter().convert(OssieSemanticModel(name="m", datasets=[dataset]))


def _location(export):
    location = export["tables"][0]["zsheet_json"]["location"]
    return location["database"], location["schema"], location["dbTable"]


def _import(export):
    return WisdomToOssieConverter().convert(export).output.datasets[0].source


@pytest.mark.parametrize(
    ("dialect", "source", "location", "imported"),
    [
        ("ANSI_SQL", 'commerce.sales."cube"', ("commerce", "sales", "cube"), "commerce.sales.cube"),
        ("SNOWFLAKE", 'db.s."ORDERS"', ("db", "s", "ORDERS"), "db.s.ORDERS"),
        ("DATABRICKS", "c.s.`Orders`", ("c", "s", "Orders"), "c.s.Orders"),
        ("ANSI_SQL", "[dbo].[Orders]", ("", "dbo", "Orders"), "dbo.Orders"),
        ("ANSI_SQL", "[db].[dbo].[order items]", ("db", "dbo", "order items"), 'db.dbo."order items"'),
        ("ANSI_SQL", '"my db".s."order.items"', ("my db", "s", "order.items"), '"my db".s."order.items"'),
        # Wisdom has three levels, so the last two names become one.
        ("ANSI_SQL", "a.b.c.d", ("a", "b", "c.d"), 'a.b."c.d"'),
        ("BIGQUERY", "`my-proj`.`s`.`my table`", ("my-proj", "s", "my table"), "`my-proj.s.my table`"),
        ("BIGQUERY", "s.`a``b`", ("", "s", "a`b"), "s.a`b"),
        ("DATABRICKS", 's."order"', ("", "s", "order"), "s.order"),
        ("ANSI_SQL", '"my db".orders', ("", "my db", "orders"), '"my db".orders'),
        ("ANSI_SQL", '"orders archived"', ("", "", "orders archived"), '"orders archived"'),
        # Quotes around these change nothing, or the text is not valid without them.
        ("ANSI_SQL", "s.#temp", ("", "s", "#temp"), 's."#temp"'),
        ("ANSI_SQL", 's."oops', ("", "s", '"oops'), 's."""oops"'),
        ("ANSI_SQL", "s.[a.b", ("s", "[a", "b"), 's."[a".b'),
        ("BIGQUERY", "`my-proj.s.t`", ("my-proj", "s", "t"), "my-proj.s.t"),
        ("BIGQUERY", "`my-proj.s`.t", ("my-proj", "s", "t"), "my-proj.s.t"),
    ],
)
def test_names_are_unchanged_after_three_round_trips(dialect, source, location, imported):
    for _ in range(3):
        export = _export(dialect, source).output
        assert _location(export) == location
        source = _import(export)
        assert source == imported


@pytest.mark.parametrize(
    ("dialect", "source", "location"),
    [
        ("SNOWFLAKE", 'commerce.sales."order.items"', ("commerce", "sales", "order.items")),
        ("DATABRICKS", "c.s.`a.b`", ("c", "s", "a.b")),
        ("ANSI_SQL", '"sales ops"."order.items"', ("", "sales ops", "order.items")),
        ("ANSI_SQL", '"sales.eu"."order items"', ("", "sales.eu", "order items")),
        ("ANSI_SQL", '"sales.eu"."a""b"', ("", "sales.eu", 'a"b')),
        ("ANSI_SQL", '"a b.c"."d.e"', ("", "a b.c", "d.e")),
        ("ANSI_SQL", 's."""x"""', ("", "s", '"""x"""')),
        ("ANSI_SQL", 's."[x]"', ("", "s", '"[x]"')),
        # The brackets belong to the name. With a dot in another name, the location is split as before.
        ("ANSI_SQL", '"sales.eu"."[a]"', ('"sales', 'eu"', '"[a]"')),
        # Without quotes, these would look like a query or a function call, so the location keeps them.
        ("ANSI_SQL", '"select"."order.items"', ('"select"', '"order', 'items"')),
        ("ANSI_SQL", '"SELECT x.y"', ("", '"SELECT x', 'y"')),
        ("ANSI_SQL", 's."orders (old)"', ("", "s", '"orders (old)"')),
        # Without quotes, PostgreSQL reads a name as lower case and Snowflake as upper case.
        ("ANSI_SQL", 'sales."Orders"', ("", "sales", '"Orders"')),
        ("ANSI_SQL", '"Sales"."order.items"', ("", '"Sales"', '"order.items"')),
        ("SNOWFLAKE", 'db.s."Orders"', ("db", "s", '"Orders"')),
        ("SNOWFLAKE", 'db.s."orders"', ("db", "s", '"orders"')),
        # Some databases reject these keywords without quotes, and the import does not add them.
        ("ANSI_SQL", 'sales."index"', ("", "sales", '"index"')),
        ("ANSI_SQL", '"order".orders', ("", '"order"', "orders")),
        ("SNOWFLAKE", '"ORDER".PUBLIC.ORDERS', ('"ORDER"', "PUBLIC", "ORDERS")),
        # The table name needs its quotes.
        ("ANSI_SQL", 'sales."orders archived"', ("", "sales", "orders archived")),
        ("ANSI_SQL", 's."Orders for 2024"', ("", "s", "Orders for 2024")),
        ("ANSI_SQL", 'sales."order"', ("", "sales", "order")),
        ("SNOWFLAKE", 'db.s."ORDER"', ("db", "s", "ORDER")),
        ("ANSI_SQL", '"sales.eu"."order"', ("", "sales.eu", "order")),
        ("ANSI_SQL", '"user"', ("", "", "user")),
        ("ANSI_SQL", 's."select"', ("", "s", "select")),
        ("ANSI_SQL", 's."a""b"', ("", "s", 'a"b')),
        ("SNOWFLAKE", 'db.s."2024_sales"', ("db", "s", "2024_sales")),
        ("DATABRICKS", "c.s.`order-items`", ("c", "s", "order-items")),
        ("BIGQUERY", "`my-proj.s.events_*`", ("my-proj", "s", "events_*")),
        ("BIGQUERY", "`order`", ("", "", "order")),
        ("DATABRICKS", "parquet.`/data/*.parquet`", ("", "parquet", "/data/*.parquet")),
        ("DATABRICKS", "delta.`s3://bucket/orders.v1`", ("", "delta", "s3://bucket/orders.v1")),
        # These work without quotes.
        ("SNOWFLAKE", "db.s.user", ("db", "s", "user")),
        ("SNOWFLAKE", "db.s.Orders", ("db", "s", "Orders")),
        ("ANSI_SQL", "sales.index", ("", "sales", "index")),
        # Quotes would change the case that PostgreSQL or Snowflake reads.
        ("ANSI_SQL", "sales.ORDER", ("", "sales", "ORDER")),
        ("ANSI_SQL", 'sales."ORDER"', ("", "sales", '"ORDER"')),
        ("ANSI_SQL", "Sales$1.orders", ("", "Sales$1", "orders")),
        ("SNOWFLAKE", "db.s.a$b", ("db", "s", "a$b")),
        # The accent is a character of its own here.
        ("ANSI_SQL", "sales.A\u0301", ("", "sales", "A\u0301")),
        ("ANSI_SQL", 'sales."A\u0301"', ("", "sales", '"A\u0301"')),
        ("ANSI_SQL", 'A\u0301."Orders"', ("", "A\u0301", '"Orders"')),
        ("ANSI_SQL", "A\u0301.a$b", ("", "A\u0301", "a$b")),
        ("ANSI_SQL", '"s".a\u00a0', ("", '"s"', "a\u00a0")),
        # PostgreSQL allows a digit outside ASCII as the first character.
        ("ANSI_SQL", "sales.\u0661A", ("", "sales", "\u0661A")),
        ("ANSI_SQL", 'sales."\u0661A"', ("", "sales", '"\u0661A"')),
        ("ANSI_SQL", 'sales."1A"', ("", "sales", "1A")),
        ("SNOWFLAKE", 'db.s."a\u0301"', ("db", "s", "a\u0301")),
        # Quotes would change what these mean in PostgreSQL, SQLite, Oracle or Databricks.
        ("ANSI_SQL", 's.U&"x"', ("", "s", 'U&"x"')),
        ("ANSI_SQL", "sales.'order.items'", ("sales", "'order", "items'")),
        ("ANSI_SQL", """sales."'x'\"""", ("", "sales", """"'x'\"""")),
        ("ANSI_SQL", "sales.a$b", ("", "sales", "a$b")),
        ("ANSI_SQL", 'sales."a$b"', ("", "sales", '"a$b"')),
        ("ANSI_SQL", "sales.orders@remote", ("", "sales", "orders@remote")),
        ("DATABRICKS", "sales.orders@v3", ("", "sales", "orders@v3")),
        ("DATABRICKS", "sales.`orders@v3`", ("", "sales", "`orders@v3`")),
        ("DATABRICKS", "sales.`user@home`", ("", "sales", "user@home")),
        ("ANSI_SQL", "db.default.orders", ("db", "default", "orders")),
        ("DATABRICKS", "main.default.order", ("main", "default", "order")),
        ("BIGQUERY", "p.s.order", ("p", "s", "order")),
        ("BIGQUERY", "p.s.2024_sales", ("p", "s", "2024_sales")),
        ("ANSI_SQL", "my-proj.s.order", ("my-proj", "s", "order")),
        ("ANSI_SQL", "s.t AS o", ("", "s", "t AS o")),
        ("ANSI_SQL", "s.fn(1)", ("", "s", "fn(1)")),
        ("ANSI_SQL", "s3://bucket/orders", ("", "", "s3://bucket/orders")),
        ("ANSI_SQL", "sales.{{ table }}", ("", "sales", "{{ table }}")),
        ("SNOWFLAKE", "@db.s.stage", ("@db", "s", "stage")),
        ("BIGQUERY", 'p.s."Orders"', ("p", "s", '"Orders"')),
        ("BIGQUERY", r"s.`a\`b`", ("", "s", r"`a\`b`")),
        # Without quotes, or not a table reference: split on every dot.
        ("ANSI_SQL", "s. t", ("", "s", " t")),
        ("ANSI_SQL", "a .b", ("", "a ", "b")),
        ("ANSI_SQL", "  orders", ("", "", "  orders")),
        ("ANSI_SQL", "SELECT(1)", ("", "", "SELECT(1)")),
        ("ANSI_SQL", "SELECT-1", ("", "", "SELECT-1")),
        ("BIGQUERY", "SELECT-1.5-2", ("", "SELECT-1", "5-2")),
        ("ANSI_SQL", "/* report */ SELECT * FROM a.b", ("", "/* report */ SELECT * FROM a", "b")),
        ("ANSI_SQL", "SELECT o.id FROM db.s.t", ("SELECT o", "id FROM db", "s.t")),
        ("ANSI_SQL", 'SELECT-1."x"', ("", "SELECT-1", '"x"')),
        ("BIGQUERY", "select-1.`x`", ("", "select-1", "`x`")),
        ("ANSI_SQL", 'selected."a.b"', ("", "selected", "a.b")),
        ("ANSI_SQL", "SELECT.1-0.2-0.3", ("SELECT", "1-0", "2-0.3")),
        ("ANSI_SQL", "SELECT.5-0.2-0.1 AS x", ("SELECT", "5-0", "2-0.1 AS x")),
        ("ANSI_SQL", 'SELECT/**/a/**/FROM/**/s."t"', ("", "SELECT/**/a/**/FROM/**/s", '"t"')),
        # BigQuery quotes names with backticks only, and its names contain no dots.
        ("BIGQUERY", "[a.b]", ("", "[a", "b]")),
        ("BIGQUERY", '"a.b"', ("", '"a', 'b"')),
        ("BIGQUERY", "p.s.INFORMATION_SCHEMA.TABLES", ("p", "s", "INFORMATION_SCHEMA.TABLES")),
    ],
)
def test_source_is_unchanged_after_three_round_trips(dialect, source, location):
    for _ in range(3):
        export = _export(dialect, source).output
        assert _location(export) == location
        assert _import(export) == source


@pytest.mark.parametrize(
    ("dialect", "source", "location"),
    [
        ("DATABRICKS", "`my-catalog`.sales.orders", ("my-catalog", "sales", "orders")),
        ("DATABRICKS", "main.`my-schema`.orders", ("main", "my-schema", "orders")),
        ("DATABRICKS", "main.sales.`my-orders`", ("main", "sales", "my-orders")),
        ("DATABRICKS", "`my-catalog`.`my-schema`.`my-orders`", ("my-catalog", "my-schema", "my-orders")),
        ("DATABRICKS", "`my-catalog`.sales.`order items`", ("my-catalog", "sales", "order items")),
        ("DATABRICKS", "`my-catalog`.default.order", ("my-catalog", "default", "order")),
        ("BIGQUERY", "my-project-123.sales.orders", ("my-project-123", "sales", "orders")),
        ("BIGQUERY", "`my-project-123.sales.my-orders`", ("my-project-123", "sales", "my-orders")),
        ("SNOWFLAKE", '"my-db".sales.orders', ("my-db", "sales", "orders")),
        ("SNOWFLAKE", 'db."my-schema".orders', ("db", "my-schema", "orders")),
        ("SNOWFLAKE", '"my-db"."my-schema"."my-orders"', ("my-db", "my-schema", "my-orders")),
        ("ANSI_SQL", 'db."my-schema".orders', ("db", "my-schema", "orders")),
        ("ANSI_SQL", 'db.sales."my-orders"', ("db", "sales", "my-orders")),
        ("ANSI_SQL", '"my-db"."my-schema"."my-orders"', ("my-db", "my-schema", "my-orders")),
        # ANSI_SQL can be a portable model for any database, so these keep what they have.
        ("ANSI_SQL", '"my-db".sales.orders', ('"my-db"', "sales", "orders")),
        ("ANSI_SQL", "my-project-123.sales.orders", ("my-project-123", "sales", "orders")),
        ("ANSI_SQL", "`my-project-123.sales.orders`", ("`my-project-123", "sales", "orders`")),
        ("ANSI_SQL", "`my-catalog`.sales.orders", ("`my-catalog`", "sales", "orders")),
        ("ANSI_SQL", "delta.`/data/orders`", ("", "delta", "`/data/orders`")),
    ],
)
def test_hyphens_and_portable_sources_are_unchanged(dialect, source, location):
    returned = source
    for _ in range(3):
        result = _export(dialect, returned)
        assert _location(result.output) == location
        assert not [i for i in result.issues if i.issue_type.value == "SOURCE_NOT_PRESERVED"]
        returned = _import(result.output)
        assert returned == source


@pytest.mark.parametrize(
    ("dialect", "source", "reported"),
    [
        ("SNOWFLAKE", 'db.s."ORDERS"', ["t"]),
        ("SNOWFLAKE", 'db.s."Orders"', []),
        ("ANSI_SQL", 'sales."index"', []),
        ("ANSI_SQL", '"my db".s."order.items"', []),
        ("BIGQUERY", "`my-proj.s.t`", ["t"]),
        ("ANSI_SQL", "sales.orders archived", ["t"]),
        ("ANSI_SQL", "sales.order", ["t"]),
        ("ANSI_SQL", "a.b.c.d", ["t"]),
        ("SNOWFLAKE", 'db.."x.y"', ["t"]),
        ("ANSI_SQL", ".a.b.c", ["t"]),
        ("ANSI_SQL", "..a.b", ["t"]),
        ("SNOWFLAKE", 'db.s."order.items"', []),
        ("SNOWFLAKE", "db.s.Orders", []),
        ("ANSI_SQL", 'select * from "x"."y"', []),
    ],
)
def test_source_that_comes_back_differently_is_reported(dialect, source, reported):
    issues = _export(dialect, source).issues
    assert [i.element_name for i in issues if i.issue_type.value == "SOURCE_NOT_PRESERVED"] == reported


def test_query_still_runs_after_a_round_trip():
    connection = sqlite3.connect(":memory:")
    for query, value in [('SELECT-1."x"', -1.0), ("SELECT.1-0.2-0.3", -0.4)]:
        returned = _import(_export("ANSI_SQL", query).output)
        assert connection.execute(returned).fetchall() == [(pytest.approx(value),)]


@pytest.mark.parametrize("table", ["orders archived", "order", 'a"b', "order.items", "2024", "a-b", "cube", "index"])
def test_source_still_names_the_same_table(table):
    connection = sqlite3.connect(":memory:")
    connection.execute("ATTACH DATABASE ':memory:' AS sales")
    connection.execute("CREATE TABLE sales.orders AS SELECT 99 AS id")
    source = 'sales."{}"'.format(table.replace('"', '""'))
    connection.execute(f"CREATE TABLE {source} AS SELECT 42 AS id")
    returned = _import(_export("ANSI_SQL", source).output)
    assert connection.execute(f"SELECT id FROM {returned}").fetchall() == [(42,)]


def test_sqlite_name_in_single_quotes_is_unchanged():
    connection = sqlite3.connect(":memory:")
    connection.execute("ATTACH DATABASE ':memory:' AS sales")
    source = "sales.'index'"
    connection.execute(f"CREATE TABLE {source} AS SELECT 42 AS id")
    for _ in range(3):
        source = _import(_export("ANSI_SQL", source).output)
        assert connection.execute(f"SELECT id FROM {source}").fetchall() == [(42,)]


def test_empty_name_is_left_out_as_before():
    assert _import(_export("ANSI_SQL", "db..t").output) == "db.t"
    assert _import(_export("ANSI_SQL", "db..a.b").output) == 'db."a.b"'
    source = 'db.."x.y"'
    for _ in range(3):
        source = _import(_export("SNOWFLAKE", source).output)
        assert source == 'db."x.y"'


def test_export_with_quotes_in_its_names_is_imported_as_before():
    # Written by the converter before it removed quotes, from the same six sources.
    export = json.loads((Path(__file__).parent / "fixtures" / "export_with_quotes.json").read_text())
    result = WisdomToOssieConverter().convert(export)
    assert [dataset.source for dataset in result.output.datasets] == [
        'sales."cube"',
        'sales."order.items"',
        '"sales"."cube"',
        "sales.[cube]",
        "sales.`cube`",
        'commerce.sales."order.items"',
    ]
    assert [i.element_name for i in result.issues if i.issue_type.value == "LOCATION_AMBIGUOUS"] == [
        dataset.name for dataset in result.output.datasets
    ]

    connection = sqlite3.connect(":memory:")
    connection.execute("ATTACH DATABASE ':memory:' AS sales")
    connection.execute("CREATE TABLE sales.cube AS SELECT 42 AS id")
    connection.execute('CREATE TABLE sales."""cube""" AS SELECT 99 AS id')
    query = f"SELECT id FROM {result.output.datasets[0].source}"
    assert connection.execute(query).fetchall() == [(42,)]


@pytest.mark.parametrize(
    ("dialect", "source", "reported"),
    [
        ("ANSI_SQL", 's."""x"""', ["t"]),
        ("ANSI_SQL", 'db.s."order.items"', ["t"]),
        ("DATABRICKS", "a.b.c.d", ["t"]),
        # The location has only a table name, sales.cube, which can also be a whole path.
        ("ANSI_SQL", '"sales.cube"', ["t"]),
        ("ANSI_SQL", "..sales.cube", ["t"]),
        ("ANSI_SQL", 'sales."orders archived"', ["t"]),
        ("ANSI_SQL", 'sales."order"', ["t"]),
        ("ANSI_SQL", '"sales.eu".orders', ["t"]),
        ("BIGQUERY", "`p.s.my table`", ["t"]),
        ("BIGQUERY", "`p.s.events_*`", ["t"]),
        ("ANSI_SQL", 's."order.items"', ["t"]),
        ("ANSI_SQL", 'commerce.sales."cube"', []),
        ("ANSI_SQL", 'select * from "x"."y"', []),
        ("BIGQUERY", "p.s.INFORMATION_SCHEMA.TABLES", []),
    ],
)
def test_location_that_can_stand_for_two_tables_is_reported(dialect, source, reported):
    issues = WisdomToOssieConverter().convert(_export(dialect, source).output).issues
    assert [i.element_name for i in issues if i.issue_type.value == "LOCATION_AMBIGUOUS"] == reported


@pytest.mark.parametrize("other_dialect", ["snowflake", "bigquery", "ansi"])
@pytest.mark.parametrize(
    ("dialect", "location"),
    [
        ("databricks", ("my-catalog", "sales", "my-orders")),
        ("bigquery", ("my-project", "sales", "my-orders")),
        ("snowflake", ("my-db", "sales", "orders")),
        ("ansi", ("", "sales", "order items")),
        ("ansi", ("", "sales", '"cube"')),
    ],
)
def test_table_without_fields_keeps_its_location(dialect, location, other_dialect):
    def table(name, names, connection_id, columns):
        place = dict(zip(("database", "schema", "dbTable"), names), connectionId=connection_id)
        return {"zsheet_json": {"ref": {"name": name}, "location": place, "columns": columns}}

    export = {
        "domain": {"zsheet_json": {"ref": {"name": "m"}}},
        "connections": [{"connection_id": "c", "dialect": dialect}, {"connection_id": "o", "dialect": other_dialect}],
        "tables": [table("t", location, "c", []), table("other", ("a", "b", "c"), "o", [{"name": "id"}])],
    }
    for _ in range(3):
        export = OssieToWisdomConverter().convert(WisdomToOssieConverter().convert(export).output).output
        assert _location(export) == location
        assert export["tables"][0]["zsheet_json"]["location"]["connectionId"] == "et-connection-ansi"


@pytest.mark.parametrize("source", ['sales."order.items"', "`p`.`s`.`t`", "sales.orders o", "sales.order", '"my-db".s.t'])
def test_source_without_fields_is_unchanged_after_three_round_trips(source):
    model = OssieSemanticModel(name="m", datasets=[OssieDataset(name="t", source=source)])
    for _ in range(3):
        export = OssieToWisdomConverter().convert(model)
        assert export.issues == []
        assert ".".join(name for name in _location(export.output) if name) == source
        model = WisdomToOssieConverter().convert(export.output).output
        assert model.datasets[0].source == source


@pytest.mark.parametrize(
    ("content", "source", "connection"),
    [
        # A formula becomes a field with an expression, which carries the dialect.
        ({"formulas": [{"name": "total", "expression": "price * 2"}]}, "main.sales.`my-orders`", "databricks"),
        ({"formulas": [{"name": "total", "expression": ""}]}, "main.sales.my-orders", "ansi"),
        ({"measures": [{"name": "rows", "expression": "COUNT(*)"}]}, "main.sales.my-orders", "ansi"),
    ],
    ids=["formula", "empty-formula", "measure"],
)
def test_databricks_table_without_columns_keeps_its_location(content, source, connection):
    place = {"database": "main", "schema": "sales", "dbTable": "my-orders", "connectionId": "c"}
    export = {
        "domain": {"zsheet_json": {"ref": {"name": "m"}}},
        "connections": [{"connection_id": "c", "dialect": "databricks"}],
        "tables": [{"zsheet_json": {"ref": {"name": "t"}, "location": place, "columns": [], **content}}],
    }
    for _ in range(3):
        model = WisdomToOssieConverter().convert(export).output
        assert model.datasets[0].source == source
        export = OssieToWisdomConverter().convert(model).output
        assert _location(export) == ("main", "sales", "my-orders")
        assert export["tables"][0]["zsheet_json"]["location"]["connectionId"] == f"et-connection-{connection}"


@pytest.mark.parametrize(
    "source",
    [
        # GoogleSQL rejects these without quotes: a digit or a keyword at the start of the path,
        "`2024_data.sales`",
        "`2024_data`",
        "`order.items`",
        "`graph_table`",
        "`graph_table.orders`",
        # a part after a hyphen that is neither a number nor a name,
        "`acme-4f3a.sales.orders`",
        # and a hyphen in a later name, or a digit or a keyword after a hyphen.
        "`my-project.region-us.INFORMATION_SCHEMA.JOBS`",
        "`my-project-123.2024_data.sales`",
        "`new-project.sales.orders`",
        "`my-group.sales.orders`",
        "`graph_table-1.sales.orders`",
        "`my-graph_table.sales.orders`",
        # These work without quotes.
        "my-project-123.sales.orders",
        "project.2024_data.sales",
        "sales.order",
        "sales.graph_table",
    ],
)
def test_bigquery_path_is_unchanged_after_three_round_trips(source):
    returned = source
    for _ in range(3):
        result = _export("BIGQUERY", returned)
        assert "`" not in "".join(_location(result.output))
        assert not [i for i in result.issues if i.issue_type.value == "SOURCE_NOT_PRESERVED"]
        returned = _import(result.output)
        assert returned == source
