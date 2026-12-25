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

"""Literal join predicates must not become portable column relationships."""

import pytest
from _util import by_name, expr_of, model_of, parse, stash_of

from ossie_cube import (ConversionError, IssueType, convert_cube_to_ossie,
                        convert_cube_view_to_ossie, convert_ossie_to_cube)
from ossie_cube._common import dump_yaml


def _files(join_sql, member_sql=None):
    orders = {"name": "orders", "sql_table": "example_db.public.orders",
              "dimensions": [{"name": "id", "sql": "id", "type": "number",
                              "primary_key": True}],
              "joins": [{"name": "users", "relationship": "many_to_one", "sql": join_sql}]}
    if member_sql is not None:
        orders["dimensions"].append({"name": "flag", "sql": member_sql, "type": "boolean"})
    return {"model.yml": dump_yaml({"cubes": [orders, {
        "name": "users", "sql_table": "example_db.public.users",
        "dimensions": [{"name": "id", "sql": "id", "type": "number", "primary_key": True}],
    }]})}


def _assert_parked(files, **kwargs):
    ossie, issues = convert_cube_to_ossie(files, **kwargs)
    model = model_of(ossie)
    assert not model.get("relationships")
    orders = by_name(model["datasets"])["orders"]
    assert {f["name"] for f in orders["fields"]} <= {"id", "flag"}
    assert stash_of(orders)["extra_joins"][0]["join"] == parse(files["model.yml"])["cubes"][0]["joins"][0]
    assert any("does not resolve to two local fields or source columns" in i.detail
               for i in issues.of_type(IssueType.PARKED_IN_META))
    back, _ = convert_ossie_to_cube(ossie)
    restored = parse(back["model.yml"])["cubes"][0]["joins"]
    assert restored == parse(files["model.yml"])["cubes"][0]["joins"]

    # A portable handoff loses the native join, rather than acquiring a false key.
    def strip_extensions(node):
        if isinstance(node, dict):
            return {k: strip_extensions(v) for k, v in node.items() if k != "nonportable_extensions"}
        if isinstance(node, list):
            return [strip_extensions(v) for v in node]
        return node

    portable, _ = convert_ossie_to_cube(dump_yaml(strip_extensions(model)), base_cube="orders")
    assert all(not cube.get("joins") for text in portable.values()
               for cube in parse(text).get("cubes", []))


@pytest.mark.parametrize("literal", [
    "true", "TRUE", "FaLsE", "NULL", "CURRENT_DATE", "CURRENT_TIMESTAMP", "CURRENT_USER",
    "SESSION_USER", "USER", "LOCALTIME", "LOCALTIMESTAMP", "CURRENT_SCHEMA",
    "CURRENT_ROLE", "SYSTEM_USER", "CURRENT_CATALOG", "CURRENT_PATH", "CURRENT_TIME",
])
@pytest.mark.parametrize("reverse", [False, True])
def test_a_literal_predicate_parks_the_whole_join(literal, reverse):
    predicate = f"{literal} = {{users}}.active" if reverse else f"{{users}}.active = {literal}"
    _assert_parked(_files("{CUBE}.user_id = {users}.id AND " + predicate))


@pytest.mark.parametrize("literal", [
    "true", "false", "NULL", "CURRENT_DATE", "CURRENT_TIMESTAMP",
    "SESSION_USER", "USER", "LOCALTIME", "LOCALTIMESTAMP",
])
@pytest.mark.parametrize("reference", ["{CUBE.flag}", "{flag}"])
def test_a_member_reading_a_literal_is_not_a_join_column(literal, reference):
    _assert_parked(_files(reference + " = {users}.id", member_sql=literal))


@pytest.mark.parametrize("column,dialect", [
    ("user_id", None), ("{CUBE}.user_id", None),
    ("comment", None), ("if", None), ("qualify", None), ("pivot", None),
    ("unpivot", None), ("merge", None), ("__ossie_unit_8__", None),
    ("list", "SNOWFLAKE"), ("end", "BIGQUERY"), ("user", "BIGQUERY"),
    ("session_user", "BIGQUERY"), ("localtime", "BIGQUERY"),
])
def test_real_column_equalities_remain_portable(column, dialect):
    ossie, _ = convert_cube_to_ossie(_files(column + " = {users}.id"), source_dialect=dialect)
    model = model_of(ossie)
    rel = model["relationships"][0]
    physical = column.rsplit(".", 1)[-1]
    assert rel["from_columns"] == [physical]
    assert rel["to_columns"] == ["id"]
    _assert_portable_join(model, physical)


def _join_field_expression(model):
    rel = model["relationships"][0]
    dataset = by_name(model["datasets"])[rel["from"]]
    expression = by_name(dataset["fields"])[rel["from_columns"][0]]["expression"]
    return expression.get("sql") or expression["nonportable_dialects"][0]["expression"]


def _assert_portable_join(model, physical):
    def strip(node):
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if k != "nonportable_extensions"}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    back, _ = convert_ossie_to_cube(dump_yaml(strip(model)), base_cube="orders")
    restored, _ = convert_cube_to_ossie(back)
    restored_model = model_of(restored)
    assert _join_field_expression(restored_model) == physical
    rel = restored_model["relationships"][0]
    datasets = by_name(restored_model["datasets"])
    assert all(name in by_name(datasets[rel[side]]["fields"])
               for side in ("from", "to") for name in rel[side + "_columns"])


def test_a_quoted_keyword_is_preserved_as_a_computed_member():
    # Declared fields can carry quoted column expressions without reading TRUE.
    ossie, _ = convert_cube_to_ossie(_files("{flag} = {users}.id", member_sql='"true"'))
    model = model_of(ossie)
    assert model["relationships"][0]["from_columns"] == ["flag"]
    assert _join_field_expression(model) == '"true"'
    _assert_portable_join(model, '"true"')


@pytest.mark.parametrize("literal,dialect", [
    ("LOCALTIME", "SNOWFLAKE"), ("LOCALTIMESTAMP", "SNOWFLAKE"),
    ("CURRENT_DATETIME", "BIGQUERY"),
])
def test_niladic_values_use_the_requested_warehouse_dialect(literal, dialect):
    _assert_parked(_files("{users}.active = " + literal), source_dialect=dialect)


@pytest.mark.parametrize("keyword,dialect", [
    ("true", None), ("NULL", None), ("CURRENT_DATE", None),
    ("user", None), ("end", "BIGQUERY"),
])
@pytest.mark.parametrize("reference", ["{%s}", "{CUBE.%s}", "{orders.%s}"])
def test_explicit_keyword_named_member_chains_remain_columns(keyword, dialect, reference):
    model = parse(_files("{flag} = {users}.id", member_sql=reference % keyword)["model.yml"])
    model["cubes"][0]["dimensions"].append({
        "name": keyword, "sql": "{CUBE}.user_id", "type": "number"})
    files = {"model.yml": dump_yaml(model)}
    ossie, _ = convert_cube_to_ossie(files, source_dialect=dialect)
    assert model_of(ossie)["relationships"][0]["from_columns"] == ["flag"]
    assert _join_field_expression(model_of(ossie)) == "user_id"
    back, _ = convert_ossie_to_cube(ossie)
    assert parse(back["model.yml"])["cubes"][0]["joins"] == model["cubes"][0]["joins"]


@pytest.mark.parametrize("keyword", ["true", "NULL", "CURRENT_DATE"])
def test_bare_sql_literals_do_not_read_same_named_members(keyword):
    model = parse(_files("{flag} = {users}.id", member_sql=keyword)["model.yml"])
    model["cubes"][0]["dimensions"].append({
        "name": keyword, "sql": "{CUBE}.user_id", "type": "number"})
    ossie, issues = convert_cube_to_ossie({"model.yml": dump_yaml(model)})
    assert not model_of(ossie).get("relationships")
    assert issues.of_type(IssueType.PARKED_IN_META)


def test_explicit_self_referencing_join_member_is_parked():
    _assert_parked(_files("{flag} = {users}.id", member_sql="{flag}"))


@pytest.mark.parametrize("column,dialect", [
    ("__ossie_unit_8__", None), ("comment", None), ("pivot", None),
    ("list", "SNOWFLAKE"), ("end", "BIGQUERY"),
])
def test_members_reading_keyword_or_sentinel_columns_remain_portable(column, dialect):
    ossie, _ = convert_cube_to_ossie(
        _files("{flag} = {users}.id", member_sql=column), source_dialect=dialect)
    model = model_of(ossie)
    assert model["relationships"][0]["from_columns"] == ["flag"]
    assert _join_field_expression(model) == column
    _assert_portable_join(model, column)


@pytest.mark.parametrize("column,dialect", [
    ("values", "DATABRICKS"), ("minus", "DATABRICKS"), ("asc", "BIGQUERY"),
])
def test_join_endpoint_detection_accepts_columns_that_parse_as_commands(column, dialect):
    from ossie_cube.cube_to_ossie import _column_of, _ref_target

    # Isolate join resolution from the pre-existing expression validation / key
    # quoting limitations for these spellings, which this PR does not change.
    cubes = by_name(parse(_files("{flag} = {users}.id", member_sql=column)["model.yml"])["cubes"])
    assert _column_of(cubes, "orders", "flag", source_dialect=dialect) == column
    assert _ref_target(column, "orders", "users", cubes, dialect) == ("orders", column, True)


def _project(files, dialect=None):
    model = parse(files["model.yml"])
    model["views"] = [{"name": "sales", "cubes": [
        {"join_path": "orders", "includes": ["id"]},
        {"join_path": "orders.users", "includes": [{"name": "id", "alias": "user_id"}]},
    ]}]
    return convert_cube_view_to_ossie({"model.yml": dump_yaml(model)}, "sales",
                                      source_dialect=dialect)


@pytest.mark.parametrize("value,dialect", [
    ("USER", None), ("user", "SNOWFLAKE"), ("SESSION_USER", "SNOWFLAKE"),
    ("LOCALTIMESTAMP", "DATABRICKS"), ("TRUE", None),
    ("SESSION_USER()", "BIGQUERY"), ("LOCALTIME", "SNOWFLAKE"), ("USER", "DATABRICKS"),
])
@pytest.mark.parametrize("member", [False, True])
def test_projection_refuses_a_join_filtered_by_a_context_value(value, dialect, member):
    operand = "{flag}" if member else value
    files = _files("{CUBE}.user_id = {users}.id AND {users}.created_by = " + operand,
                   member_sql=value if member else None)
    with pytest.raises(ConversionError, match="has no Ossie relationship form"):
        _project(files, dialect)


@pytest.mark.parametrize("column,dialect", [
    ("{CUBE}.user", None), ("user", "BIGQUERY"),
    ("session_user", "BIGQUERY"), ("localtime", "BIGQUERY"),
])
def test_projection_keeps_a_physical_column_named_like_a_context_value(column, dialect):
    ossie, _, _ = _project(_files(column + " = {users}.id"), dialect)
    assert _join_field_expression(model_of(ossie)) == column.rsplit(".", 1)[-1]


def test_projection_through_a_keyword_column_keeps_its_join():
    ossie, source, _ = _project(_files("{flag} = {users}.id", member_sql="comment"))
    assert source == "orders"
    assert _join_field_expression(model_of(ossie)) == "comment"


@pytest.mark.xfail(strict=True, reason=(
    "Raw keyword support fields need a separate SQL identifier-quoting fix: "
    "https://github.com/apache/ossie-converters/pull/323#discussion_r4698669333"))
def test_raw_keyword_support_field_is_a_quoted_column_not_a_boolean():
    import sqlglot
    from sqlglot import expressions as exp

    ossie, _ = convert_cube_to_ossie(_files("{CUBE}.true = {users}.id"))
    model = model_of(ossie)
    field = by_name(by_name(model["datasets"])["orders"]["fields"])["true"]
    expression = sqlglot.parse_one(expr_of(field))
    assert isinstance(expression, exp.Column)
    assert expression.this.args.get("quoted")


@pytest.mark.parametrize("literal,dialect", [
    ("CURRENT_DATETIME", "BIGQUERY"),
    ("LOCALTIME", "SNOWFLAKE"),
    ("SESSION_USER", None),
])
def test_literal_joins_and_runtime_source_cubes_keep_their_own_diagnostics(literal, dialect):
    files = _files("{CUBE}.user_id = {users}.id AND {users}.active = " + literal)
    original = parse(files["model.yml"])
    runtime = {"name": "runtime_orders", "sql":
               "SELECT * FROM example_db.public.orders WHERE {FILTER_PARAMS.runtime_orders.id.filter('id')}",
               "dimensions": [{"name": "id", "type": "number"}]}
    original["cubes"].append(runtime)
    files["model.yml"] = dump_yaml(original)
    _assert_parked(files, source_dialect=dialect)
    ossie, issues = convert_cube_to_ossie(files, source_dialect=dialect)
    assert set(by_name(model_of(ossie)["datasets"])) == {"orders", "users"}
    [skipped] = issues.of_type(IssueType.TEMPLATED_CUBE_SKIPPED)
    assert "FILTER_PARAMS" in skipped.detail
    back, _ = convert_ossie_to_cube(ossie)
    assert by_name(parse(back["model.yml"])["cubes"])["runtime_orders"] == runtime


@pytest.mark.parametrize("sql", ["LOWER(email)", "COALESCE(customer_id, 0)"])
@pytest.mark.parametrize("chain", [False, True])
def test_computed_declared_fields_remain_portable_after_literal_filtering(sql, chain):
    from _cube_gate import assert_ossie_is_valid

    native = parse(_files("{flag} = {users.id}", member_sql=sql)["model.yml"])
    orders, users = native["cubes"]
    orders["dimensions"][-1]["type"] = "string"
    users["dimensions"][0].update(sql=sql, type="string")
    if chain:
        orders["dimensions"][-1]["sql"] = "{CUBE.CURRENT_DATE}"
        orders["dimensions"].append({"name": "CURRENT_DATE", "sql": sql, "type": "string"})
    out, _ = convert_cube_to_ossie({"model.yml": dump_yaml(native)})
    model = model_of(out)
    assert model["relationships"][0]["from_columns"] == ["flag"]
    assert _join_field_expression(model) == sql
    assert_ossie_is_valid(out, "computed relationship fields combined with literal filtering")
    _assert_portable_join(model, sql)


@pytest.mark.parametrize("value", ["1", "-1", "'fixed'", "CURRENT_TIMESTAMP()"])
def test_literal_valued_members_do_not_become_relationship_endpoints(value):
    _assert_parked(_files("{flag} = {users.id}", member_sql=value))
