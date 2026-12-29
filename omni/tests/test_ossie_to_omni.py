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

"""Unit tests for the Ossie -> Omni exporter."""

import warnings

import pytest

from ossie_omni import ConversionError, convert_ossie_to_omni
from ossie_omni._common import dump_yaml
from _util import REPO_ROOT, load_fixture, load_fixture_dir, parse, parse_files


def export(ossie_yaml, **kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return convert_ossie_to_omni(ossie_yaml, **kwargs)


def minimal(**model_overrides):
    model = {
        "name": "m",
        "datasets": [{"name": "orders", "source": "db.sch.orders",
                      "fields": [_field("amount")]}],
    }
    model.update(model_overrides)
    return dump_yaml({"version": "0.3.0.dev0", **model})


def _field(name, expr=None, dialect="ANSI_SQL", **extra):
    f = {"name": name,
         "expression": {"nonportable_dialects": [{"dialect": dialect,
                                      "expression": expr or name}]}}
    f.update(extra)
    return f


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("ref", ["amount", "AMOUNT"])
def test_declared_field_wins_over_another_dimensions_column(reverse, ref):
    fields = [_field("amount", "tax"), _field("tax", "amount")]
    if reverse:
        fields.reverse()
    files = export(minimal(datasets=[{
        "name": "orders", "source": "sch.orders", "fields": fields, "primary_key": ["amount"],
    }], metrics=[{"name": "total", "expression": {"sql": f"SUM(orders.{ref})"}}]))
    view = parse(files["views/orders.view.yaml"])
    assert view["measures"]["total"] == {"sql": "${amount}", "aggregate_type": "sum"}
    assert view["dimensions"]["amount"] == {"sql": "tax", "primary_key": True}
    assert view["dimensions"]["tax"] == {"sql": "amount"}


@pytest.mark.parametrize("field,ref,expected", [
    ("straße", "STRASSE", "stra_e"),
    ("straße", "straße", "stra_e"),
    ("amount", '"AMOUNT"', "amount"),
    ("Net.Amount", '"Net.Amount"', "net_amount"),
    ('order"id', '"order""id"', "order_id"),
])
def test_aggregate_resolves_sql_identifiers_before_sanitizing(field, ref, expected):
    files = export(minimal(datasets=[{
        "name": "orders", "source": "sch.orders",
        "fields": [_field(field, "tax"), _field("tax", "STRASSE")],
    }], metrics=[{"name": "total", "expression": {"sql": f"SUM(orders.{ref})"}}]))
    view = parse(files["views/orders.view.yaml"])
    assert view["measures"]["total"]["sql"] == "${" + expected + "}"
    assert view["dimensions"][expected]["sql"] == "tax"


def test_quoted_lowercase_name_does_not_bind_to_a_regular_field():
    files = export(minimal(metrics=[{
        "name": "total", "expression": {"sql": 'SUM(orders."amount")'}}]))
    assert parse(files["views/orders.view.yaml"])["measures"]["total"]["sql"] == 'orders."amount"'


def test_primary_key_matches_the_declared_field_case_insensitively():
    files = export(minimal(datasets=[{
        "name": "orders", "source": "sch.orders", "primary_key": ["AMOUNT"],
        "fields": [_field("amount", "tax"), _field("tax", "AMOUNT")],
    }]))
    dims = parse(files["views/orders.view.yaml"])["dimensions"]
    assert dims["amount"]["primary_key"]
    assert "primary_key" not in dims["tax"]


def test_join_uses_case_insensitive_field_names_on_both_sides():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "sch.orders", "fields": [_field("amount", "tax")]},
        {"name": "users", "source": "sch.users", "fields": [_field("id", "raw_id")]},
    ], relationships=[{"name": "buyer", "from": "orders", "to": "users",
                       "from_columns": ["AMOUNT"], "to_columns": ["ID"]}]))
    assert parse(files["relationships.yaml"])[0]["on_sql"] == "${orders.amount} = ${users.id}"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("ref,expected", [("masse", "masse"), ("maße", "ma_e")])
def test_exact_reference_wins_over_folded_collisions(reverse, ref, expected):
    fields = [_field("masse", "price"), _field("maße", "tax")]
    if reverse:
        fields.reverse()
    files = export(minimal(datasets=[
        {"name": "orders", "source": "sch.orders", "fields": fields, "primary_key": [ref]},
        {"name": "items", "source": "sch.items", "fields": [_field("id")]},
    ], metrics=[{"name": "total", "expression": {"sql": f"SUM(orders.{ref})"}}],
        relationships=[{"name": "buyer", "from": "orders", "to": "items",
                        "from_columns": [ref], "to_columns": ["id"]}]), base_view="orders")
    view = parse(files["views/orders.view.yaml"])
    assert view["dimensions"][expected]["primary_key"] is True
    assert view["measures"]["total"]["sql"] == "${" + expected + "}"
    assert parse(files["relationships.yaml"])[0]["on_sql"] == "${orders." + expected + "} = ${items.id}"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("reference", ["key", "metric", "join"])
def test_casefold_collision_cannot_pick_a_field_by_declaration_order(reverse, reference):
    fields = [_field("straße", "tax"), _field("strasse", "amount")]
    if reverse:
        fields.reverse()
    orders = {"name": "orders", "source": "sch.orders", "fields": fields}
    model = {"datasets": [orders]}
    if reference == "key":
        orders["primary_key"] = ["STRASSE"]
    elif reference == "metric":
        model["metrics"] = [{"name": "total", "expression": {"sql": "SUM(orders.STRASSE)"}}]
    else:
        model["datasets"].append({"name": "items", "source": "sch.items", "fields": [_field("id")]})
        model["relationships"] = [{"name": "buyer", "from": "orders", "to": "items",
                                   "from_columns": ["STRASSE"], "to_columns": ["id"]}]
    with pytest.raises(ConversionError, match="ambiguous field name 'STRASSE'"):
        export(minimal(**model), base_view="orders")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("ref", ['"MASSE"', "MASSE"])
def test_sql_collision_prefers_the_declared_uppercase_spelling(reverse, ref):
    fields = [_field("MASSE", "price"), _field("maße", "tax")]
    if reverse:
        fields.reverse()
    files = export(minimal(
        datasets=[{"name": "orders", "source": "sch.orders", "fields": fields}],
        metrics=[{"name": "total", "expression": {"sql": f"SUM(orders.{ref})"}}],
    ))
    view = parse(files["views/orders.view.yaml"])
    assert view["measures"]["total"]["sql"] == "${MASSE}"
    assert view["dimensions"]["MASSE"]["sql"] == "price"


def test_unused_folded_collision_does_not_block_export():
    fields = [_field("masse", "price"), _field("maße", "tax")]
    files = export(minimal(datasets=[{"name": "orders", "source": "sch.orders", "fields": fields}]))
    assert set(parse(files["views/orders.view.yaml"])["dimensions"]) == {"masse", "ma_e"}


def test_case_variant_of_a_primary_key_is_not_an_extra_unique_key():
    model = minimal(datasets=[{
        "name": "orders", "source": "sch.orders", "fields": [_field("amount")],
        "primary_key": ["AMOUNT"], "unique_keys": [["Amount"]],
    }])
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        convert_ossie_to_omni(model)


def test_legacy_column_fallback_requires_a_unique_dimension():
    fields = [_field("first", "raw"), _field("second", "raw"), _field("third", "other")]
    files = export(minimal(datasets=[{
        "name": "orders", "source": "sch.orders", "fields": fields, "primary_key": ["raw"],
    }], metrics=[{"name": ref, "expression": {"sql": f"SUM(orders.{ref})"}}
                 for ref in ("raw", "other")]))
    view = parse(files["views/orders.view.yaml"])
    assert view["measures"]["raw"]["sql"] == "${raw}"
    assert view["measures"]["other"]["sql"] == "${third}"
    assert view["dimensions"]["raw"] == {"hidden": True, "primary_key": True}


def test_relationship_and_key_use_the_sanitized_field_name():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "sch.orders", "fields": [_field("user key", "fk")]},
        {"name": "users", "source": "sch.users", "fields": [_field("user id", "pk")],
         "primary_key": ["user id"]},
    ], relationships=[{"name": "buyer", "from": "orders", "to": "users",
                       "from_columns": ["user key"], "to_columns": ["user id"]}]))
    assert parse(files["relationships.yaml"])[0]["on_sql"] == "${orders.user_key} = ${users.user_id}"
    assert parse(files["views/users.view.yaml"])["dimensions"]["user_id"]["primary_key"]


@pytest.mark.parametrize("key", [True, False])
def test_dropped_field_cannot_silently_bind_to_a_physical_column(key):
    files = minimal(datasets=[{
        "name": "orders", "source": "sch.orders",
        "fields": [_field("amount", dialect="UNKNOWN"), _field("tax", "amount")],
        "primary_key": ["amount"] if key else [],
    }], metrics=[] if key else [{"name": "total", "expression": {"sql": "SUM(orders.amount)"}}])
    with pytest.raises(ConversionError, match="field 'amount' has no usable expression"):
        export(files)


# --- fixtures ---------------------------------------------------------------

def test_fixtureA_export_matches_expected():
    files = export(load_fixture("fixtureA_ossie.yaml"))
    assert parse_files(files) == parse_files(load_fixture_dir("fixtureA_omni"))


def test_tpcds_export_matches_expected():
    with open(REPO_ROOT / "examples" / "tpcds_semantic_model.yaml") as fh:
        files = export(fh.read())
    assert parse_files(files) == parse_files(load_fixture_dir("tpcds_omni"))


# --- structure --------------------------------------------------------------

def test_three_part_source_splits_into_catalog_schema_table():
    files = export(minimal())
    view = parse(files["views/orders.view.yaml"])
    assert view["catalog"] == "db"
    assert view["schema"] == "sch"
    assert "table_name" not in view  # table matches the view name


def test_table_name_emitted_when_it_differs():
    files = export(minimal(datasets=[{"name": "orders", "source": "sch.raw_orders"}]))
    view = parse(files["views/orders.view.yaml"])
    assert view == {"schema": "sch", "table_name": "raw_orders"}


def test_subquery_source_becomes_sql_view():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "SELECT * FROM t"}]))
    assert parse(files["views/orders.view.yaml"])["sql"] == "SELECT * FROM t"


@pytest.mark.parametrize("source", [
    {"kind": "table", "identifier": ["orders"]},
    {"kind": "table", "identifier": ["db", "public", "orders"]},
    {"kind": "table", "identifier": ["db.sales.orders"]},
    ["db.sales.orders"],
    {},
])
def test_non_string_source_names_the_dataset_without_dumping_the_source(source):
    with pytest.raises(ConversionError) as error:
        export(minimal(datasets=[{"name": "line_items", "source": source, "fields": [_field("id")]}]))
    assert str(error.value) == "Dataset 'line_items' requires a source string for Omni export"


def test_one_part_source_rejected():
    with pytest.raises(ConversionError, match="no schema part"):
        export(minimal(datasets=[{"name": "orders", "source": "orders"}]))


def test_field_same_named_bare_column_gets_no_sql():
    files = export(minimal())
    assert parse(files["views/orders.view.yaml"])["dimensions"]["amount"] == {}


def test_field_renamed_bare_column_gets_sql():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("total", "amount")]}]))
    dims = parse(files["views/orders.view.yaml"])["dimensions"]
    assert dims["total"] == {"sql": "amount"}


def test_complex_expression_emitted_verbatim():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("full_name", "first || ' ' || last")]}]))
    dims = parse(files["views/orders.view.yaml"])["dimensions"]
    assert dims["full_name"]["sql"] == "first || ' ' || last"


def test_is_time_maps_to_default_timeframes():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("created_at", dimension={"is_time": True})]}]))
    dims = parse(files["views/orders.view.yaml"])["dimensions"]
    assert dims["created_at"]["timeframes"] == [
        "raw", "date", "week", "month", "quarter", "year"]


@pytest.mark.parametrize("datatype", ["Date", "Time", "DateTime", "DateTimeTz"])
def test_temporal_datatype_auto_detected_as_time_dimension(datatype):
    # With no explicit dimension.is_time, a temporal datatype defaults to a
    # time dimension and receives the default timeframes.
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("event_time", datatype=datatype,
                           dimension={"is_time": None})]}]))
    dims = parse(files["views/orders.view.yaml"])["dimensions"]
    assert dims["event_time"]["timeframes"] == [
        "raw", "date", "week", "month", "quarter", "year"]


def test_non_temporal_datatype_is_not_a_time_dimension():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("amount", datatype="Integer",
                           dimension={"is_time": None})]}]))
    assert "timeframes" not in parse(
        files["views/orders.view.yaml"])["dimensions"]["amount"]


def test_explicit_is_time_false_overrides_temporal_datatype():
    # An explicit is_time: false opts a temporal-typed column out of
    # time-dimension treatment regardless of datatype.
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("audit_ts", datatype="DateTimeTz",
                           dimension={"is_time": False})]}]))
    assert "timeframes" not in parse(
        files["views/orders.view.yaml"])["dimensions"]["audit_ts"]


def test_single_primary_key_marks_dimension():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders", "primary_key": ["id"],
         "fields": [_field("id")]}]))
    assert parse(files["views/orders.view.yaml"])["dimensions"]["id"][
        "primary_key"] is True


def test_composite_primary_key_uses_compound_key():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "primary_key": ["id", "line"], "fields": [_field("id")]}]))
    view = parse(files["views/orders.view.yaml"])
    assert view["custom_compound_primary_key_sql"] == ["id", "line"]
    # The uncovered key column materialized as a hidden dimension.
    assert view["dimensions"]["line"] == {"hidden": True}


def test_field_metadata_maps():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("amount", label="Amount", description="The amount",
                           ai_context={"synonyms": ["value"],
                                       "instructions": "Prefer this."})]}]))
    dim = parse(files["views/orders.view.yaml"])["dimensions"]["amount"]
    assert dim["label"] == "Amount"
    assert dim["description"] == "The amount"
    assert dim["synonyms"] == ["value"]
    assert dim["ai_context"] == "Prefer this."


def test_relationship_becomes_join_entry():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("user_id")]},
        {"name": "users", "source": "db.sch.users", "fields": [_field("id")]},
    ], relationships=[
        {"name": "r", "from": "orders", "to": "users",
         "from_columns": ["user_id"], "to_columns": ["id"]}]))
    rels = parse(files["relationships.yaml"])
    assert rels == [{
        "join_from_view": "orders", "join_to_view": "users",
        "on_sql": "${orders.user_id} = ${users.id}",
        "relationship_type": "many_to_one"}]


def test_composite_relationship_joins_with_and():
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders"},
        {"name": "users", "source": "db.sch.users"},
    ], relationships=[
        {"name": "r", "from": "orders", "to": "users",
         "from_columns": ["a", "b"], "to_columns": ["c", "d"]}]))
    on_sql = parse(files["relationships.yaml"])[0]["on_sql"]
    assert on_sql == "${orders.a} = ${users.c} AND ${orders.b} = ${users.d}"


def _two_ds_rel(**rel_extra):
    return minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders",
         "fields": [_field("user_id")]},
        {"name": "users", "source": "db.sch.users", "fields": [_field("id")]},
    ], relationships=[{
        "name": "r", "from": "orders", "to": "users",
        "from_columns": ["user_id"], "to_columns": ["id"], **rel_extra}])


@pytest.mark.parametrize(("cardinality", "expected"), [
    ("ManyToOne", "many_to_one"),
    ("OneToMany", "one_to_many"),
    ("OneToOne", "one_to_one"),
])
def test_portable_cardinality_exports(cardinality, expected):
    files = export(_two_ds_rel(cardinality=cardinality))
    entry = parse(files["relationships.yaml"])[0]
    assert entry["relationship_type"] == expected
    assert (entry["join_from_view"], entry["join_to_view"]) == ("orders", "users")


def test_portable_cardinality_overrides_stash():
    files = export(_two_ds_rel(
        cardinality="OneToOne",
        nonportable_extensions=_stash_ext({"relationship_type": "many_to_one"})))
    assert parse(files["relationships.yaml"])[0]["relationship_type"] == "one_to_one"


@pytest.mark.parametrize(("cardinality", "expected"), [
    ("ManyToOne", "one_to_many"),
    ("OneToMany", "many_to_one"),
    ("OneToOne", "one_to_one"),
])
def test_portable_cardinality_reverses_when_restoring_one_to_many(
        cardinality, expected):
    # Import flipped users->orders (one_to_many) to orders->users; export flips
    # back and maps portable cardinality relative to the restored orientation.
    files = export(_two_ds_rel(
        cardinality=cardinality,
        nonportable_extensions=_stash_ext({"relationship_type": "one_to_many"})))
    entry = parse(files["relationships.yaml"])[0]
    assert entry["relationship_type"] == expected
    assert (entry["join_from_view"], entry["join_to_view"]) == ("users", "orders")
    assert entry["on_sql"] == "${users.id} = ${orders.user_id}"


@pytest.mark.parametrize("value", [["OneToMany"], "ManyToMany", None])
def test_invalid_portable_cardinality_rejected(value):
    with pytest.raises(ConversionError, match="cardinality"):
        export(_two_ds_rel(cardinality=value))


@pytest.mark.parametrize(("cardinality", "stashed", "expected"), [
    ("ManyToOne", "many_to_many", "many_to_one"),
    ("ManyToOne", "assumed_many_to_one", "many_to_one"),
    ("ManyToOne", "one_to_one", "many_to_one"),
    ("OneToOne", "many_to_one", "one_to_one"),
    ("OneToMany", "one_to_many", "many_to_one"),
])
def test_portable_cardinality_warns_when_replacing_stashed_type(
        cardinality, stashed, expected):
    doc = _two_ds_rel(cardinality=cardinality,
                      nonportable_extensions=_stash_ext({"relationship_type": stashed}))
    with warnings.catch_warnings(record=True) as ws:
        warnings.simplefilter("always")
        files = convert_ossie_to_omni(doc)
    assert parse(files["relationships.yaml"])[0]["relationship_type"] == expected
    assert [str(w.message) for w in ws] == [
        f"[relationship 'r'] cardinality {cardinality} replaces the stashed "
        f"relationship_type '{stashed}' with '{expected}'"]


@pytest.mark.parametrize(("cardinality", "stashed"), [
    ("ManyToOne", "many_to_one"),
    ("OneToOne", "one_to_one"),
    ("ManyToOne", "one_to_many"),
    ("OneToMany", None),
])
def test_portable_cardinality_agreeing_with_stash_does_not_warn(cardinality, stashed):
    stash = {} if stashed is None else {"relationship_type": stashed}
    doc = _two_ds_rel(cardinality=cardinality, nonportable_extensions=_stash_ext(stash))
    with warnings.catch_warnings(record=True) as ws:
        warnings.simplefilter("always")
        convert_ossie_to_omni(doc)
    assert not [w for w in ws if "replaces the stashed" in str(w.message)]


def test_stash_only_one_to_one_still_restored():
    # Imports before portable cardinality stashed one_to_one with no key.
    files = export(_two_ds_rel(
        nonportable_extensions=_stash_ext({"relationship_type": "one_to_one"})))
    assert parse(files["relationships.yaml"])[0]["relationship_type"] == "one_to_one"


def test_assumed_many_to_one_restored_without_portable():
    files = export(_two_ds_rel(
        nonportable_extensions=_stash_ext(
            {"relationship_type": "assumed_many_to_one"})))
    entry = parse(files["relationships.yaml"])[0]
    assert entry["relationship_type"] == "assumed_many_to_one"
    assert (entry["join_from_view"], entry["join_to_view"]) == ("orders", "users")


def test_topic_generated_with_fk_sink_base_and_join_tree():
    files = export(load_fixture("fixtureA_ossie.yaml"))
    topic = parse(files["topics/sales.topic.yaml"])
    assert topic["base_view"] == "orders"
    assert topic["joins"] == {"customer": {}}
    assert topic["description"] == "Sales orders with customer attributes"
    assert topic["ai_context"] == "Use this model for order analysis."


def test_explicit_base_view_overrides_heuristic():
    files = export(load_fixture("fixtureA_ossie.yaml"), base_view="customer")
    topic = parse(files["topics/sales.topic.yaml"])
    assert topic["base_view"] == "customer"
    assert topic["joins"] == {"orders": {}}


def test_unknown_base_view_rejected():
    with pytest.raises(ConversionError, match="not a dataset"):
        export(minimal(), base_view="nope")


def test_multiple_roots_require_base_view():
    ossie = minimal(datasets=[{"name": "a", "source": "db.s.a"},
                            {"name": "b", "source": "db.s.b"}])
    with pytest.raises(ConversionError, match="--base-view"):
        export(ossie)


@pytest.mark.parametrize("literal", [
    "orders.amount", "orders.unknown", "Joe''s orders.amount", "orders.amount)",
    "users.id", "example.com",
])
def test_dotted_literal_does_not_choose_a_view_or_become_a_reference(literal):
    sql = f"SUM(CASE WHEN users.code = '{literal}' THEN users.id ELSE 0 END)"
    files = export(minimal(datasets=[
        {"name": "orders", "source": "sch.orders", "fields": [_field("amount")]},
        {"name": "users", "source": "sch.users", "fields": [_field("id"), _field("code")]},
    ], metrics=[{"name": "total", "expression": {"sql": sql}}]), base_view="orders")
    assert "measures" not in parse(files["views/orders.view.yaml"])
    assert parse(files["views/users.view.yaml"])["measures"]["total"] == {
        "sql": "CASE WHEN ${users.code} = '" + literal + "' THEN ${users.id} ELSE 0 END",
        "aggregate_type": "sum",
    }


def test_metric_aggregate_becomes_structured_measure():
    files = export(minimal(metrics=[
        {"name": "total", "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]}}]))
    measures = parse(files["views/orders.view.yaml"])["measures"]
    assert measures["total"] == {"sql": "${amount}", "aggregate_type": "sum"}


def test_count_star_becomes_count_measure_on_base_view():
    files = export(minimal(metrics=[
        {"name": "n", "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL", "expression": "COUNT(*)"}]}}]))
    assert parse(files["views/orders.view.yaml"])["measures"]["n"] == {
        "aggregate_type": "count"}


def test_count_distinct_metric():
    files = export(minimal(metrics=[
        {"name": "n", "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL",
             "expression": "COUNT(DISTINCT orders.amount)"}]}}]))
    assert parse(files["views/orders.view.yaml"])["measures"]["n"] == {
        "sql": "${amount}", "aggregate_type": "count_distinct"}


def test_ratio_metric_becomes_raw_sql_measure():
    files = export(minimal(metrics=[
        {"name": "avg_x", "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL",
             "expression": "SUM(orders.amount) / COUNT(*)"}]}}]))
    measure = parse(files["views/orders.view.yaml"])["measures"]["avg_x"]
    assert measure == {"sql": "SUM(${orders.amount}) / COUNT(*)"}


def test_dialect_preference():
    field = {"name": "x", "expression": {"nonportable_dialects": [
        {"dialect": "ANSI_SQL", "expression": "ansi_col"},
        {"dialect": "SNOWFLAKE", "expression": "snow_col"}]}}
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders", "fields": [field]}]),
        dialect="SNOWFLAKE")
    assert parse(files["views/orders.view.yaml"])["dimensions"]["x"][
        "sql"] == "snow_col"


@pytest.mark.parametrize("target", [None, "OSSIE_SQL_2026", "SNOWFLAKE"])
def test_opaque_entries_cannot_supply_field_or_metric_sql(target):
    source = minimal(
        datasets=[{"name": "orders", "source": "db.sch.orders", "fields": [
            _field("amount"), _field("tax", "amount * 0.1", "OSSIE_SQL_2026")
        ]}],
        metrics=[_field("total", "SUM(orders.amount)", "OSSIE_SQL_2026")],
    )
    with pytest.warns(UserWarning, match="no usable SQL expression") as recorded:
        files = convert_ossie_to_omni(source, dialect=target)
    assert len(recorded) == 2
    view = parse(files["views/orders.view.yaml"])
    assert "tax" not in view["dimensions"]
    assert "measures" not in view


def test_opaque_entry_does_not_shadow_warehouse_translation():
    field = _field("currency", "wrong_column", "OSSIE_SQL_2026")
    field["expression"]["nonportable_dialects"].append(
        {"dialect": "BIGQUERY", "expression": "UPPER(`Currency Code`)"})
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders", "fields": [field]}]),
        dialect="SNOWFLAKE")
    assert parse(files["views/orders.view.yaml"])["dimensions"]["currency"]["sql"] == (
        'UPPER("Currency Code")'
    )


@pytest.mark.parametrize("dialect", ["DATABRICKS", "SNOWFLAKE", "BIGQUERY"])
def test_sql_only_dialect_exports_fields_and_measures(dialect):
    fields = [_field("amount", dialect=dialect),
              _field("discount", "amount * 0.9", dialect)]
    files = export(minimal(
        datasets=[{"name": "orders", "source": "db.sch.orders", "fields": fields}],
        metrics=[_field("total", "SUM(orders.amount)", dialect)],
    ))
    view = parse(files["views/orders.view.yaml"])
    assert view["dimensions"] == {"amount": {}, "discount": {"sql": "amount * 0.9"}}
    assert view["measures"]["total"] == {"sql": "${amount}", "aggregate_type": "sum"}


@pytest.mark.parametrize("target", [None, "ANSI_SQL", "SNOWFLAKE"])
def test_fallback_translates_databricks_identifier_quoting(target):
    field = _field("currency", "UPPER(`Currency Code`)", "DATABRICKS")
    files = export(minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders", "fields": [field]}]),
        dialect=target)
    assert parse(files["views/orders.view.yaml"])["dimensions"]["currency"]["sql"] == (
        'UPPER("Currency Code")'
    )


@pytest.mark.parametrize("target", [None, "ANSI_SQL", "OSSIE_SQL_2026"])
def test_warehouse_fallback_to_generic_sql_warns_for_fields_and_metrics(target):
    source = minimal(
        datasets=[{"name": "orders", "source": "db.sch.orders", "fields": [
            _field("currency", "UPPER(`Currency Code`)", "DATABRICKS")
        ]}],
        metrics=[_field("total", "SUM(orders.amount)", "DATABRICKS")],
    )
    with pytest.warns(UserWarning, match="without a target warehouse") as recorded:
        convert_ossie_to_omni(source, dialect=target)
    assert {str(w.message).split("]")[0] for w in recorded} == {
        "[dataset 'orders': field 'currency'", "[metric 'total'"
    }


@pytest.mark.parametrize(("target", "expected_sql"), [
    ("DATABRICKS", "UPPER(`Currency Code`)"),
    ("SNOWFLAKE", 'UPPER("Currency Code")'),
])
def test_warehouse_target_does_not_warn_about_generic_sql(target, expected_sql):
    source = minimal(datasets=[
        {"name": "orders", "source": "db.sch.orders", "fields": [
            _field("currency", "UPPER(`Currency Code`)", "DATABRICKS")
        ]},
    ])
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        files = convert_ossie_to_omni(source, dialect=target)
    assert not any("generic SQL" in str(w.message) for w in recorded)
    assert parse(files["views/orders.view.yaml"])["dimensions"]["currency"]["sql"] == (
        expected_sql
    )


@pytest.mark.parametrize("with_sibling", [False, True])
def test_export_uses_authoritative_top_level_sql(with_sibling):
    expression = {"sql": "amount * 0.9"}
    if with_sibling:
        expression["nonportable_dialects"] = [{"dialect": "OSSIE_SQL_2026", "expression": "amount"}]
    files = export(minimal(datasets=[{"name": "orders", "source": "db.sch.orders",
                                    "fields": [{"name": "discount", "expression": expression}]}]))
    assert parse(files["views/orders.view.yaml"])["dimensions"]["discount"]["sql"] == (
        "amount * 0.9"
    )


@pytest.mark.parametrize("sql", ["vendor_only(amount)", "amount; SELECT 1"])
def test_untranslatable_warehouse_expression_is_omitted(sql):
    source = minimal(datasets=[{"name": "orders", "source": "db.sch.orders",
                                "fields": [_field("x", sql, "DATABRICKS")]}])
    with pytest.warns(UserWarning, match="no usable SQL expression"):
        files = convert_ossie_to_omni(source)
    assert "dimensions" not in parse(files["views/orders.view.yaml"])


def test_names_are_sanitized():
    files = export(dump_yaml({"version": "0.3.0.dev0", "name": "My Model",
        "datasets": [{"name": "Order Items", "source": "db.sch.t",
                      "fields": [_field("Total Price", "p")]}]}))
    assert "views/order_items.view.yaml" in files
    assert "topics/my_model.topic.yaml" in files
    dims = parse(files["views/order_items.view.yaml"])["dimensions"]
    assert dims == {"total_price": {"sql": "p"}}


def test_sanitization_collision_rejected():
    ossie = minimal(datasets=[{"name": "Orders", "source": "db.s.a"},
                            {"name": "orders", "source": "db.s.b"}])
    with pytest.raises(ConversionError, match="collides"):
        export(ossie)


def test_duplicate_metric_names_rejected():
    metric = {"name": "total", "expression": {"nonportable_dialects": [
        {"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]}}
    with pytest.raises(ConversionError, match="two metrics"):
        export(minimal(metrics=[metric, dict(metric, name="Total")]))


def test_relationship_column_count_mismatch_rejected():
    ossie = minimal(datasets=[{"name": "a", "source": "db.s.a"},
                            {"name": "b", "source": "db.s.b"}],
                  relationships=[{"name": "r", "from": "a", "to": "b",
                                  "from_columns": ["x"], "to_columns": ["y", "z"]}])
    with pytest.raises(ConversionError, match="same length"):
        export(ossie)


def test_unknown_relationship_dataset_rejected():
    ossie = minimal(relationships=[{"name": "r", "from": "orders", "to": "ghost",
                                  "from_columns": ["x"], "to_columns": ["y"]}])
    with pytest.raises(ConversionError, match="unknown dataset"):
        export(ossie)


def test_unsupported_version_rejected():
    with pytest.raises(ConversionError, match="Unsupported Ossie version"):
        export(dump_yaml({"version": "9.9.9", "name": "m"}))


# --- warnings ---------------------------------------------------------------

def _warnings_of(ossie_yaml, **kwargs):
    with warnings.catch_warnings(record=True) as ws:
        warnings.simplefilter("always")
        convert_ossie_to_omni(ossie_yaml, **kwargs)
    return [str(w.message) for w in ws]


def test_unique_keys_warn():
    msgs = _warnings_of(minimal(datasets=[
        {"name": "orders", "source": "db.s.t", "primary_key": ["id"],
         "unique_keys": [["email"]], "fields": [_field("id")]}]))
    assert any("unique_keys" in m for m in msgs)


def test_unique_keys_restating_primary_key_do_not_warn():
    msgs = _warnings_of(minimal(datasets=[
        {"name": "orders", "source": "db.s.t", "primary_key": ["id"],
         "unique_keys": [["id"]], "fields": [_field("id")]}]))
    assert not any("unique_keys" in m for m in msgs)


def test_unique_keys_restating_primary_key_in_another_order_do_not_warn():
    msgs = _warnings_of(minimal(datasets=[
        {"name": "lines", "source": "db.s.t", "primary_key": ["order_id", "line_no"],
         "unique_keys": [["line_no", "order_id"]],
         "fields": [_field("order_id"), _field("line_no")]}]))
    assert not any("unique_keys" in m for m in msgs)


def test_field_without_usable_dialect_warns_and_drops():
    ossie = minimal(datasets=[
        {"name": "orders", "source": "db.s.t",
         "fields": [_field("x", dialect="MDX")]}])
    msgs = _warnings_of(ossie)
    assert any("no usable" in m for m in msgs)
    assert "dimensions" not in parse(export(ossie)["views/orders.view.yaml"])


def test_relationship_ai_context_warns():
    msgs = _warnings_of(minimal(datasets=[
        {"name": "a", "source": "db.s.a"}, {"name": "b", "source": "db.s.b"}],
        relationships=[{"name": "r", "from": "a", "to": "b",
                        "from_columns": ["x"], "to_columns": ["y"],
                        "ai_context": {"synonyms": ["join"]}}]))
    assert any("relationship ai_context" in m for m in msgs)


def test_foreign_vendor_extensions_warn():
    msgs = _warnings_of(minimal(nonportable_extensions=[
        {"vendor_name": "DBT", "data": "{}"}]))
    assert any("foreign-vendor" in m for m in msgs)


@pytest.mark.parametrize(
    "wrapper",
    [[], [{"name": "first"}], [{"name": "first"}, {"name": "second"}], {"name": "first"}, None],
)
def test_legacy_model_wrappers_are_rejected(wrapper):
    document = {"version": "0.3.0.dev0", "semantic_model": wrapper}
    with pytest.raises(ConversionError, match="Legacy 'semantic_model'"):
        export(dump_yaml(document))


@pytest.mark.parametrize("property_name", ["dialects", "vendors"])
@pytest.mark.parametrize("value", [None, [], ["legacy"]])
def test_removed_root_metadata_is_rejected(property_name, value):
    with pytest.raises(ConversionError, match="Root dialects and vendors"):
        export(minimal(**{property_name: value}))


@pytest.mark.parametrize(
    "name_properties",
    [{}, {"name": None}, {"name": 123}, {"name": True}, {"name": []}, {"name": {}}],
    ids=["missing", "null", "number", "boolean", "list", "object"],
)
def test_root_name_must_be_a_string(name_properties):
    document = parse(minimal())
    del document["name"]
    document.update(name_properties)
    with pytest.raises(ConversionError, match="string 'name' at the document root"):
        export(dump_yaml(document))


# --- stashed output paths are untrusted -------------------------------------

def _stash_ext(data):
    import json
    return [{"vendor_name": "OMNI", "data": {"_v": 1, **data}}]


@pytest.mark.parametrize("bad", ["../../pwned.txt", "/etc/pwned", "a/../../b", "C:/x", "\\\\srv\\x", " ",
                                 "views/C:evil.yaml", "a\x00b", "",
                                 # Windows trims trailing spaces/dots: `.. ` opens as `..`.
                                 ".. /secret.yaml", "a/... /b", "views/x.yaml.", "views /x.yaml"])
@pytest.mark.parametrize("where", ["extra_files", "topic_files", "dataset_file"])
def test_stashed_paths_cannot_escape_output_dir(where, bad):
    if where == "extra_files":
        text = minimal(nonportable_extensions=_stash_ext({"extra_files": {bad: "x"}}))
    elif where == "topic_files":
        text = minimal(nonportable_extensions=_stash_ext(
            {"topics": {"t": {}}, "topic_files": {"t": bad}}))
    else:
        document = parse(minimal())
        document["datasets"][0]["nonportable_extensions"] = _stash_ext({"file": bad})
        text = dump_yaml(document)
    with pytest.raises(ConversionError, match="stashed file path"):
        export(text)


def test_stashed_relative_path_is_normalized():
    files = export(minimal(nonportable_extensions=_stash_ext(
        {"extra_files": {"./sub//q.view": "x"}})))
    assert "sub/q.view" in files


@pytest.mark.parametrize("bad", [["a", "b"], [], 0, False])
@pytest.mark.parametrize("where", ["topic_files", "dataset_file"])
def test_stashed_non_string_path_is_rejected(where, bad):
    # Falsy values too: only a missing/null entry falls back to the canonical path.
    if where == "topic_files":
        text = minimal(nonportable_extensions=_stash_ext(
            {"topics": {"t": {}}, "topic_files": {"t": bad}}))
    else:
        document = parse(minimal())
        document["datasets"][0]["nonportable_extensions"] = _stash_ext({"file": bad})
        text = dump_yaml(document)
    with pytest.raises(ConversionError, match="must be a string"):
        export(text)


@pytest.mark.parametrize("where", ["topic_files", "dataset_file"])
def test_stashed_null_path_falls_back_to_canonical(where):
    if where == "topic_files":
        text = minimal(nonportable_extensions=_stash_ext(
            {"topics": {"t": {}}, "topic_files": {"t": None}}))
        expected = "topics/t.topic.yaml"
    else:
        document = parse(minimal())
        document["datasets"][0]["nonportable_extensions"] = _stash_ext({"file": None})
        text = dump_yaml(document)
        expected = "views/orders.view.yaml"
    assert expected in export(text)


@pytest.mark.parametrize("dialect,literal", [
    ("SNOWFLAKE", r"Joe\'s orders.amount)"),
    ("BIGQUERY", r"Joe\'s orders.amount"),
    ("DATABRICKS", r"Joe\'s orders.amount"),
    ("SNOWFLAKE", r"orders.amount\\"),
    ("ANSI_SQL", "orders.amount\\"),
])
def test_measure_uses_selected_expression_escapes(dialect, literal):
    sql = f"SUM(CASE WHEN '{literal}' = users.code THEN users.id ELSE 0 END)"
    expression = {"nonportable_dialects": [{"dialect": dialect, "expression": sql}]}
    files = export(minimal(datasets=[
        {"name": "orders", "source": "sch.orders", "fields": [_field("amount")]},
        {"name": "users", "source": "sch.users", "fields": [_field("id"), _field("code")]},
    ], metrics=[{"name": "total", "expression": expression}]), base_view="orders",
        dialect="SNOWFLAKE" if dialect == "ANSI_SQL" else dialect)
    assert "measures" not in parse(files["views/orders.view.yaml"])
    assert parse(files["views/users.view.yaml"])["measures"]["total"] == {
        "sql": f"CASE WHEN '{literal}' = ${{users.code}} THEN ${{users.id}} ELSE 0 END",
        "aggregate_type": "sum",
    }


def test_dataset_metric_preserves_escaped_literal():
    sql = r"SUM(CASE WHEN 'Joe\'s orders.amount' = code THEN amount ELSE 0 END)"
    files = export(minimal(datasets=[{
        "name": "orders", "source": "sch.orders", "fields": [_field("amount"), _field("code")],
        "metrics": [{"name": "total", "expression": {"nonportable_dialects": [
            {"dialect": "SNOWFLAKE", "expression": sql}]}}],
    }]), dialect="SNOWFLAKE")
    assert parse(files["views/orders.view.yaml"])["measures"]["total"]["sql"] == (
        r"CASE WHEN 'Joe\'s orders.amount' = ${code} THEN ${amount} ELSE 0 END")
