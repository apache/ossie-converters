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

"""Apache Ossie -> Solid semantic model."""

import warnings

import pytest
import yaml
from conftest import (
    by_name,
    convert_quietly,
    example,
    fixture,
    solid_model_of,
)

from ossie_solid import ConversionError, convert_ossie_to_solid, convert_solid_to_ossie

# The one warning a model in portable SQL always gets: Solid's YAML import needs the
# warehouse, and ANSI_SQL names none.
NO_WAREHOUSE = ("[model] ANSI_SQL names no warehouse, so 'source_system' was left out; "
                "Solid's YAML import needs it. Pass --dialect to name the warehouse, or "
                "add it before importing")


@pytest.fixture(scope="module")
def from_fixture():
    """The TPC-DS Apache Ossie fixture exported back to Solid."""
    solid, _ = convert_quietly(convert_ossie_to_solid, fixture("tpcds_ossie.yaml"))
    return solid_model_of(solid)


@pytest.fixture(scope="module")
def from_example():
    """The repository's hand-authored TPC-DS model exported to Solid.

    It carries no SOLID stash, so this exercises every fallback path.
    """
    solid, _ = convert_quietly(
        convert_ossie_to_solid, example("tpcds_semantic_model.yaml")
    )
    return solid_model_of(solid)


def test_key_order_matches_solids_own_export_template(from_fixture):
    assert list(from_fixture) == [
        "name",
        "business_context",
        "model_llm_description",
        "tables",
        "metrics",
        "relationships",
        "example_queries",
        "benchmark_questions",
    ]


def test_structured_custom_instructions_take_solids_place_in_the_key_order():
    ossie, _ = convert_quietly(convert_solid_to_ossie, fixture("databricks_solid.yaml"))
    solid, _ = convert_quietly(convert_ossie_to_solid, ossie)
    model = solid_model_of(solid)
    assert list(model)[:4] == [
        "name", "business_context", "custom_instructions", "model_llm_description"]
    # Solid writes the structured list instead of the free text, never both.
    assert "custom_instructions" not in model["business_context"]


def test_edited_instructions_replace_the_structured_entries_with_a_warning():
    ossie, _ = convert_quietly(convert_solid_to_ossie, fixture("databricks_solid.yaml"))
    model = yaml.safe_load(ossie)
    model["ai_context"]["instructions"] = "Late means not shipped within two days."
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(model))
    restored = solid_model_of(solid)
    assert "custom_instructions" not in restored
    assert restored["business_context"]["custom_instructions"] == (
        "Late means not shipped within two days.")
    assert any("structured custom instructions recorded at import were not restored"
               in w for w in warnings_)


def test_table_key_order_matches_solids_own_export_template(from_fixture):
    assert list(by_name(from_fixture["tables"])["tpcds.public.store_sales"]) == [
        "name",
        "description",
        "manual_description",
        "synonyms",
        "primary_key",
        "quality_rank",
        "indexes",
        "dimensions",
        "facts",
    ]


# --- datasets ---------------------------------------------------------------------


def test_the_dataset_source_becomes_the_table_name(from_fixture):
    assert "tpcds.public.store_sales" in by_name(from_fixture["tables"])


def test_a_composite_primary_key_is_rejoined_into_one_scalar(from_fixture):
    table = by_name(from_fixture["tables"])["tpcds.public.store_sales"]
    assert table["primary_key"] == "ss_item_sk, ss_ticket_number"


def test_quality_rank_is_always_emitted_even_when_unknown(from_example):
    # The repository example has no SOLID stash, so no rank is known.
    assert all(t["quality_rank"] == "" for t in from_example["tables"])


def test_facts_is_always_emitted_even_when_empty(from_fixture):
    table = by_name(from_fixture["tables"])["tpcds.public.date_dim"]
    assert table["facts"] == []


def test_a_duplicate_dataset_name_is_rejected():
    # Relationships and metrics resolve datasets by name, so accepting a duplicate
    # would join against whichever one came last.
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    duplicate = dict(ossie["datasets"][0], source="tpcds.archive.store_sales")
    ossie["datasets"].append(duplicate)
    with pytest.raises(ConversionError, match="more than once"):
        convert_ossie_to_solid(yaml.safe_dump(ossie))


def test_dataset_names_that_differ_only_in_case_are_rejected():
    # Stripping `orders.` and `ORDERS.` would otherwise collapse two tables' columns
    # into one bare name with no warning.
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    duplicate = dict(ossie["datasets"][0], name="STORE_SALES",
                     source="tpcds.archive.store_sales")
    ossie["datasets"].append(duplicate)
    with pytest.raises(ConversionError, match="differ only in case"):
        convert_ossie_to_solid(yaml.safe_dump(ossie))


def test_unique_keys_are_dropped_with_a_warning():
    _, warnings_ = convert_quietly(
        convert_ossie_to_solid, example("tpcds_semantic_model.yaml")
    )
    assert any("unique_keys have no Solid equivalent" in w for w in warnings_)


def test_foreign_vendor_extensions_are_dropped_with_a_warning():
    _, warnings_ = convert_quietly(
        convert_ossie_to_solid, example("tpcds_semantic_model.yaml")
    )
    assert any("DBT, SALESFORCE" in w for w in warnings_)


# --- fields -----------------------------------------------------------------------


def test_the_dimension_block_decides_the_fact_dimension_split(from_fixture):
    table = by_name(from_fixture["tables"])["tpcds.public.store_sales"]
    assert "ss_customer_sk" in by_name(table["dimensions"])
    assert "ss_net_profit" in by_name(table["facts"])


def test_without_dimension_metadata_the_split_falls_back_to_solids_type_rule():
    # An Apache Ossie model whose fields carry no `dimension` block: numeric fields
    # become facts and the rest dimensions, which is how Solid itself splits them.
    ossie = yaml.safe_load(example("tpcds_semantic_model.yaml"))
    for dataset in ossie["datasets"]:
        for field in dataset["fields"]:
            field.pop("dimension", None)
    solid, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    table = by_name(solid_model_of(solid)["tables"])["tpcds.public.store_sales"]
    assert "ss_quantity" in by_name(table["facts"])
    assert "ss_customer_sk" in by_name(table["facts"])  # Integer -> fact
    table = by_name(solid_model_of(solid)["tables"])["tpcds.public.customer"]
    assert "c_email_address" in by_name(table["dimensions"])  # String -> dimension


def _split(fields, **dataset):
    """Export one dataset holding `fields`; return (dimension names, fact names)."""
    ossie = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [{"name": "orders", "source": "db.s.orders", "fields": [
            {"expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL",
                                          "expression": f["name"]}]}, **f}
            for f in fields
        ], **dataset}],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    table = solid_model_of(solid)["tables"][0]
    return ([c["name"] for c in table.get("dimensions") or []],
            [c["name"] for c in table["facts"]]), warnings_


def test_a_time_only_dimension_block_does_not_turn_other_fields_into_facts():
    # The Microsoft and Omni converters mark only temporal fields with a block, so
    # its absence elsewhere says nothing; the datatype decides those.
    split, _ = _split([
        {"name": "region", "datatype": "String"},
        {"name": "placed_at", "datatype": "DateTime", "dimension": {"is_time": True}},
        {"name": "amount", "datatype": "Decimal"},
    ])
    assert split == (["region", "placed_at"], ["amount"])


def test_an_untyped_field_follows_a_producer_that_marks_its_dimensions():
    # GoodData and OrionBelt put a block on every dimension, time or not, and carry no
    # datatype, so there the unmarked fields are the measures.
    split, _ = _split([
        {"name": "customer_sk", "dimension": {"is_time": False}},
        {"name": "sold_on", "dimension": {"is_time": True}},
        {"name": "quantity"},
    ])
    assert split == (["customer_sk", "sold_on"], ["quantity"])


def test_an_untyped_field_is_a_dimension_when_only_time_fields_are_marked():
    # With no datatype and no convention to read, an unmarked field cannot be shown to
    # be numeric, which leaves it a dimension, as an untyped column is in Solid.
    split, _ = _split([
        {"name": "order_key"},
        {"name": "ordered_on", "dimension": {"is_time": True}},
    ])
    assert split == (["order_key", "ordered_on"], [])


def test_a_block_on_a_temporal_field_counts_as_time_only_by_the_spec_default():
    # `dimension: {}` on a DateTime field defaults to is_time: true, so it is no sign
    # that the producer marks its other dimensions.
    split, _ = _split([
        {"name": "placed_at", "datatype": "DateTime", "dimension": {}},
        {"name": "order_key"},
    ])
    assert split == (["placed_at", "order_key"], [])


def _role_edit(edit):
    """Import the TPC-DS fixture, apply `edit` to the Apache Ossie model, export."""
    ossie, _ = convert_quietly(convert_solid_to_ossie, fixture("tpcds_solid.yaml"))
    model = yaml.safe_load(ossie)
    fields = {f["name"]: f for f in model["datasets"][0]["fields"]}
    edit(fields)
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(model))
    table = solid_model_of(solid)["tables"][0]
    return by_name(table.get("dimensions") or []), by_name(table["facts"]), warnings_


def test_the_stashed_role_survives_a_tool_dropping_the_dimension_block():
    # The block is optional, and a tool that does not read it may drop it; that is not
    # an edit, as a dropped `datatype` is not.
    def drop_blocks(fields):
        for field in fields.values():
            field.pop("dimension", None)

    dimensions, facts, warnings_ = _role_edit(drop_blocks)
    assert "ss_customer_sk" in dimensions
    assert "ss_net_profit" in facts
    assert not any("dimension block" in w for w in warnings_)


def test_a_dimension_block_added_in_ossie_wins_over_the_stashed_role():
    def mark(fields):
        fields["ss_net_profit"]["dimension"] = {"is_time": False}

    dimensions, facts, warnings_ = _role_edit(mark)
    assert "ss_net_profit" in dimensions and "ss_net_profit" not in facts
    assert any("'store_sales.ss_net_profit' was given a dimension block" in w
               for w in warnings_)


def test_a_computed_dimension_keeps_its_expression_until_it_is_made_plain():
    solid = yaml.safe_load(fixture("tpcds_solid.yaml"))
    solid["semantic_model"]["tables"][0]["dimensions"][0]["expression"] = (
        "CAST(ss_sold_date_sk AS VARCHAR)")
    name = solid["semantic_model"]["tables"][0]["dimensions"][0]["name"]
    ossie, _ = convert_quietly(convert_solid_to_ossie, yaml.safe_dump(solid))

    back, warnings_ = convert_quietly(convert_ossie_to_solid, ossie)
    column = by_name(solid_model_of(back)["tables"][0]["dimensions"])[name]
    assert column["expression"] == "CAST(ss_sold_date_sk AS VARCHAR)"
    assert not any("computed field" in w for w in warnings_)

    # Edited back to a plain reference in Apache Ossie: the edit wins.
    model = yaml.safe_load(ossie)
    model["datasets"][0]["fields"][0]["expression"]["nonportable_dialects"][0]["expression"] = name
    back, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(model))
    assert "expression" not in by_name(solid_model_of(back)["tables"][0]["dimensions"])[name]


def test_an_expression_added_to_a_plain_dimension_in_ossie_is_dropped_with_a_warning():
    # Solid dimensions are catalog columns. Only one that already carried an
    # expression in Solid keeps one.
    def compute(fields):
        fields["ss_customer_sk"]["expression"]["nonportable_dialects"][0]["expression"] = (
            "ss_customer_sk + 1")

    dimensions, _, warnings_ = _role_edit(compute)
    assert "expression" not in dimensions["ss_customer_sk"]
    assert any("'store_sales.ss_customer_sk' is a computed field" in w for w in warnings_)


def test_a_metric_whose_columns_share_a_name_keeps_its_qualifiers():
    ossie = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [
            {"name": name, "source": f"db.s.{name}", "fields": [
                {"name": "amount",
                 "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL",
                                              "expression": "amount"}]}},
            ]}
            for name in ("orders", "returns")
        ],
        "metrics": [{"name": "net", "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL",
             "expression": "SUM(orders.amount) - SUM(returns.amount)"}]}}],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    metric = solid_model_of(solid)["metrics"][0]
    assert metric["expression"] == "SUM(orders.amount) - SUM(returns.amount)"
    assert metric["tables"] == ["db.s.orders", "db.s.returns"]
    assert any("'net': the dataset qualifiers could not be removed safely (ambiguous)"
               in w for w in warnings_)


def test_the_stashed_raw_type_wins_over_the_portable_datatype(from_fixture):
    table = by_name(from_fixture["tables"])["tpcds.public.store_sales"]
    assert by_name(table["facts"])["ss_sales_price"]["type"] == "NUMBER(7,2)"


def test_without_a_stash_the_type_is_derived_from_the_datatype(from_example):
    table = by_name(from_example["tables"])["tpcds.public.store_sales"]
    # The example is ANSI_SQL, so the ANSI type names are used, with a scale so the
    # column is still a decimal: a bare DECIMAL has a scale of 0.
    assert by_name(table["facts"])["ss_sales_price"]["type"] == "DECIMAL(38,9)"


def test_a_field_with_no_datatype_gets_an_empty_type_and_a_warning():
    solid, warnings_ = convert_quietly(
        convert_ossie_to_solid, example("tpcds_semantic_model.yaml")
    )
    table = by_name(solid_model_of(solid)["tables"])["tpcds.public.date_dim"]
    assert by_name(table["dimensions"])["d_quarter_name"]["type"] == ""
    assert any("d_quarter_name" in w and "no datatype" in w for w in warnings_)


def test_an_expression_only_fact_round_trips_as_an_expression(from_fixture):
    table = by_name(from_fixture["tables"])["tpcds.public.store_sales"]
    fact = by_name(table["facts"])["ss_discount_pct"]
    assert fact["expression"] == "1 - (ss_sales_price / NULLIF(ss_list_price, 0))"
    assert "type" not in fact


def test_a_computed_dimension_drops_its_expression_with_a_warning():
    _, warnings_ = convert_quietly(
        convert_ossie_to_solid, example("tpcds_semantic_model.yaml")
    )
    assert any("customer_full_name" in w and "computed field" in w for w in warnings_)


def test_a_field_label_is_dropped_with_a_warning():
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    ossie["datasets"][0]["fields"][0]["label"] = "filter"
    _, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert any("label 'filter'" in w for w in warnings_)


# --- metrics ----------------------------------------------------------------------


def test_a_qualified_metric_is_written_back_with_bare_columns(from_fixture):
    metric = by_name(from_fixture["metrics"])["TOTAL_SALES"]
    assert metric["expression"] == "SUM(ss_ext_sales_price)"
    assert metric["tables"] == ["tpcds.public.store_sales"]


def test_the_owning_tables_are_recovered_from_the_expression_without_a_stash(
    from_example,
):
    metric = by_name(from_example["metrics"])["customer_lifetime_value"]
    assert metric["tables"] == ["tpcds.public.store_sales", "tpcds.public.customer"]


def test_metric_key_order_matches_solids_own_export_template(from_fixture):
    assert list(by_name(from_fixture["metrics"])["TOTAL_SALES"]) == [
        "name",
        "description",
        "expression",
        "synonyms",
        "tables",
    ]


# --- relationships ----------------------------------------------------------------


def test_a_flipped_relationship_is_restored_to_solids_left_right_order(from_fixture):
    relationship = from_fixture["relationships"][0]
    assert relationship["left_table"] == "tpcds.public.date_dim"
    assert relationship["right_table"] == "tpcds.public.store_sales"


def test_relationship_order_is_preserved(from_fixture):
    assert [r["right_table"] for r in from_fixture["relationships"]] == [
        "tpcds.public.store_sales",
        "tpcds.public.customer",
        "tpcds.public.item",
        "tpcds.public.store",
    ]


def test_a_relationship_naming_an_undeclared_dataset_is_dropped_with_a_warning():
    """One dangling relationship is one construct Solid cannot hold, so it is dropped,
    like a join on an undeclared field, rather than failing the whole model."""
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    name = ossie["relationships"][0]["name"]
    ossie["relationships"][0]["to"] = "nope"
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert len(solid_model_of(solid)["relationships"]) == len(ossie["relationships"]) - 1
    assert any(f"'{name}' joins nope, which is not declared in 'datasets', so it was "
               f"dropped" in w for w in warnings_), warnings_


def test_a_relationship_whose_columns_do_not_pair_up_is_dropped_with_a_warning():
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    name = ossie["relationships"][0]["name"]
    ossie["relationships"][0]["to_columns"] = ossie["relationships"][0]["to_columns"] * 2
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert len(solid_model_of(solid)["relationships"]) == len(ossie["relationships"]) - 1
    assert any(f"'{name}' has 1 from_columns but 2 to_columns, which must correspond "
               f"positionally, so it was dropped" in w for w in warnings_), warnings_


# --- dialect selection ------------------------------------------------------------


def test_the_dialect_recorded_at_import_is_reused(from_fixture):
    # NUMBER(7,2) is a Snowflake type name; reading it back proves the SNOWFLAKE
    # dialect recorded in the stash was used.
    table = by_name(from_fixture["tables"])["tpcds.public.store_sales"]
    assert by_name(table["facts"])["ss_sales_price"]["type"] == "NUMBER(7,2)"


def test_an_explicit_dialect_overrides_the_stash():
    ossie, _ = convert_quietly(convert_solid_to_ossie, fixture("databricks_solid.yaml"))
    solid, _ = convert_quietly(convert_ossie_to_solid, ossie, dialect="DATABRICKS")
    assert solid_model_of(solid)["name"] == "orders_analytics"


def test_forcing_a_dialect_the_model_does_not_carry_is_an_error():
    # The TPC-DS fixture is SNOWFLAKE-only, with no ANSI_SQL fallback to read.
    with pytest.raises(
        ConversionError,
        match="No field has a DATABRICKS, ANSI_SQL or OSSIE_SQL_2026 expression",
    ):
        convert_ossie_to_solid(fixture("tpcds_ossie.yaml"), dialect="DATABRICKS")


def test_an_unsupported_dialect_is_rejected():
    with pytest.raises(ConversionError, match="Unsupported dialect"):
        convert_ossie_to_solid(fixture("tpcds_ossie.yaml"), dialect="ORACLE")


def test_a_dialect_listed_twice_with_different_sql_is_rejected():
    # Which of the two is read would otherwise come down to list order.
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    by_name(ossie["metrics"])["TOTAL_SALES"]["expression"]["nonportable_dialects"].append(
        {"dialect": "SNOWFLAKE", "expression": "AVG(store_sales.ss_ext_sales_price)"})
    with pytest.raises(ConversionError,
                       match="TOTAL_SALES.*SNOWFLAKE dialect more than once"):
        convert_ossie_to_solid(yaml.safe_dump(ossie))


def test_an_exact_repeat_of_a_dialect_is_read_once():
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    dialects = by_name(ossie["metrics"])["TOTAL_SALES"]["expression"]["nonportable_dialects"]
    dialects.append(dict(dialects[0]))
    solid, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    metric = by_name(solid_model_of(solid)["metrics"])["TOTAL_SALES"]
    assert metric["expression"] == "SUM(ss_ext_sales_price)"


def test_a_missing_dialect_expression_falls_back_to_ansi_with_a_warning():
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    field = ossie["datasets"][0]["fields"][0]
    field["expression"]["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": "ss_sold_date_sk"}
    ]
    _, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert any("no SNOWFLAKE expression" in w for w in warnings_)


# --- edits made in Apache Ossie ----------------------------------------------------
#
# A stashed value that stands in for a live Apache Ossie field is used only while that
# field still holds what import wrote; once it is edited in Apache Ossie, the edit wins.


def _export_edited(edit, solid_yaml=None):
    """Import a Solid model (the TPC-DS fixture by default), apply `edit` to the Apache
    Ossie model, and export it back. Returns (Solid model, [warnings])."""
    ossie, _ = convert_quietly(
        convert_solid_to_ossie, solid_yaml or fixture("tpcds_solid.yaml"))
    ossie = yaml.safe_load(ossie)
    edit(ossie)
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    return solid_model_of(solid), warnings_


@pytest.mark.parametrize("instructions", ["Always filter to completed sales.", None])
def test_edited_or_removed_instructions_win_over_the_stashed_markup(instructions):
    def edit(ossie):
        if instructions is None:
            del ossie["ai_context"]["instructions"]
        else:
            ossie["ai_context"]["instructions"] = instructions

    solid, warnings_ = _export_edited(edit)
    assert solid["business_context"].get("custom_instructions") == instructions
    assert any("ai_context.instructions was" in w for w in warnings_)


@pytest.mark.parametrize("has_llm_description", [True, False])
def test_an_edited_description_replaces_the_one_it_was_written_from(
        has_llm_description):
    # Import writes the LLM description to `description`, or the customer one when
    # there is no LLM one; the edit lands in whichever that was.
    original = yaml.safe_load(fixture("tpcds_solid.yaml"))["semantic_model"]
    if not has_llm_description:
        del original["model_llm_description"]
    customer = original["business_context"]["model_description"].strip()

    solid, warnings_ = _export_edited(
        lambda ossie: ossie.update(description="Edited."),
        yaml.safe_dump({"semantic_model": original}))
    if has_llm_description:
        assert solid["model_llm_description"] == "Edited."
        assert solid["business_context"]["model_description"] == customer
    else:
        assert "model_llm_description" not in solid
        assert solid["business_context"]["model_description"] == "Edited."
    assert any("description was edited" in w for w in warnings_)


@pytest.mark.parametrize(
    "datatype, expected", [("String", "TEXT"), (None, "NUMBER(7,2)")])
def test_an_edited_datatype_wins_over_the_stashed_raw_type(datatype, expected):
    # A removed datatype is not an edit: a tool that does not know the field may drop
    # it, and that should not wipe the warehouse type.
    def edit(ossie):
        store_sales = by_name(ossie["datasets"])["store_sales"]
        field = by_name(store_sales["fields"])["ss_sales_price"]
        if datatype is None:
            del field["datatype"]
        else:
            field["datatype"] = datatype

    solid, warnings_ = _export_edited(edit)
    table = by_name(solid["tables"])["tpcds.public.store_sales"]
    assert by_name(table["facts"])["ss_sales_price"]["type"] == expected
    assert any("datatype was changed" in w for w in warnings_) == (datatype is not None)


def test_an_edited_metric_is_not_bound_to_its_stashed_tables():
    # ROW_COUNT is `COUNT(*)`, so import stashed its table. Edited to read another
    # dataset, it must bind to that one rather than to the stashed table.
    def edit(ossie):
        dialects = by_name(ossie["metrics"])["ROW_COUNT"]["expression"]["nonportable_dialects"]
        dialects[0]["expression"] = "COUNT(DISTINCT customer.c_customer_id)"

    solid, warnings_ = _export_edited(edit)
    assert by_name(solid["metrics"])["ROW_COUNT"]["tables"] == ["tpcds.public.customer"]
    assert any("ROW_COUNT" in w and "edited in Apache Ossie" in w for w in warnings_)


# --- input validation --------------------------------------------------------------


def test_an_unknown_spec_version_is_read_with_a_warning():
    # Rejecting every version but the known ones would make every document fail the
    # day the spec releases one.
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    ossie["version"] = "0.2.0"
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert solid_model_of(solid)["tables"]
    assert any("declares Apache Ossie v0.2.0, which this converter does not know" in w
               for w in warnings_)


def test_a_document_with_no_version_is_rejected():
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    del ossie["version"]
    with pytest.raises(ConversionError, match="missing required 'version'"):
        convert_ossie_to_solid(yaml.safe_dump(ossie))


def test_a_solid_document_is_rejected():
    with pytest.raises(ConversionError, match="Did you mean `ossie-solid import`"):
        convert_ossie_to_solid(fixture("tpcds_solid.yaml"))


def test_keys_outside_the_spec_are_dropped_with_a_warning():
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    ossie["datasets"][0]["fields"][0]["grain"] = "day"
    ossie["metrics"][0]["ai_context"] = {"instructions": "Exclude refunds.",
                                         "owner": "finance"}
    _, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert any("'grain' is not part of Apache Ossie" in w for w in warnings_)
    assert any("ai_context.owner has no Solid equivalent" in w for w in warnings_)
    assert any("ai_context.instructions has no Solid equivalent" in w for w in warnings_)


def test_model_level_synonyms_are_dropped_with_a_warning():
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    ossie["ai_context"]["synonyms"] = ["retail"]
    _, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert any("ai_context.synonyms has no Solid equivalent at the model level" in w
               for w in warnings_)


def _wrapped(document, extra_models=()):
    """`document` in the legacy layout: its model inside a `semantic_model` list."""
    model = {k: v for k, v in document.items() if k != "version"}
    return {"version": document["version"],
            "semantic_model": [model, *extra_models]}


def test_a_legacy_wrapped_document_is_read_with_a_warning():
    flat = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    solid, warnings_ = convert_quietly(
        convert_ossie_to_solid, yaml.safe_dump(_wrapped(flat), sort_keys=False)
    )
    assert any("legacy wrapped 'semantic_model' format" in w for w in warnings_)
    expected, _ = convert_quietly(convert_ossie_to_solid, fixture("tpcds_ossie.yaml"))
    assert solid == expected


def test_extra_models_in_a_legacy_wrapper_are_dropped_with_a_warning():
    flat = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    second = {k: v for k, v in flat.items() if k != "version"}
    second["name"] = "second_model"
    ossie = _wrapped(flat, extra_models=[second])
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert any("holds 2 semantic models" in w for w in warnings_)
    assert solid_model_of(solid)["name"] == "tpcds_retail_model"


@pytest.mark.parametrize(
    "wrapper", [[], {"name": "m"}, "m"], ids=["empty", "mapping", "string"]
)
def test_a_legacy_wrapper_that_is_not_a_non_empty_list_is_rejected(wrapper):
    ossie = {"version": "0.3.0.dev0", "semantic_model": wrapper}
    with pytest.raises(ConversionError, match="not a non-empty list"):
        convert_ossie_to_solid(yaml.safe_dump(ossie))


def test_a_legacy_wrapper_entry_that_is_not_a_mapping_is_rejected():
    ossie = {"version": "0.3.0.dev0", "semantic_model": ["m"]}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(ConversionError, match="must be a mapping"):
            convert_ossie_to_solid(yaml.safe_dump(ossie))


# --- constructs Solid's format cannot hold -----------------------------------------


def test_a_metric_datatype_is_dropped_with_a_warning():
    """Solid types a metric by evaluating its formula, so a declared type has no slot."""
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    ossie["metrics"][0]["datatype"] = "Decimal"
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert any("datatype 'Decimal' has no Solid equivalent" in w for w in warnings_)
    assert "datatype" not in solid_model_of(solid)["metrics"][0]


def test_a_relationship_annotation_is_dropped_with_a_warning():
    """A Solid relationship carries only its tables and join keys."""
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    ossie["relationships"][0]["ai_context"] = {
        "instructions": "join only on settled sales",
        "synonyms": ["sold on"],
    }
    _, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    dropped = [w for w in warnings_ if "no Solid equivalent" in w and "relationship" in w]
    assert len(dropped) == 1
    assert "ai_context.instructions" in dropped[0]
    assert "ai_context.synonyms" in dropped[0]


def test_the_one_to_one_note_import_writes_is_not_reported_as_a_loss():
    """That note is this converter's own marker, not a user annotation.

    Import adds it where Apache Ossie's from/to direction is arbitrary; dropping it on
    the way back loses nothing, so it must not be reported as a dropped annotation.
    """
    solid = yaml.safe_load(fixture("tpcds_solid.yaml"))
    # Make both ends of the first join unique on their join columns -> a one-to-one.
    join = solid["semantic_model"]["relationships"][0]
    tables = {t["name"]: t for t in solid["semantic_model"]["tables"]}
    tables[join["left_table"]]["primary_key"] = ", ".join(join["join_keys"]["left"])
    tables[join["right_table"]]["primary_key"] = ", ".join(join["join_keys"]["right"])

    ossie, _ = convert_quietly(convert_solid_to_ossie, yaml.safe_dump(solid))
    annotated = [
        r for r in yaml.safe_load(ossie)["relationships"]
        if (r.get("ai_context") or {}).get("instructions")
    ]
    assert annotated, "expected import to annotate the one-to-one"

    _, warnings_ = convert_quietly(convert_ossie_to_solid, ossie)
    assert not [w for w in warnings_ if "ai_context.instructions" in w], warnings_


# --- OSSIE_SQL_2026 ----------------------------------------------------------------


def _one_field_model(dialects, metric_dialects=None):
    """A minimal Apache Ossie document: one dataset `a` holding one Decimal field `amt`
    whose expression carries `nonportable_dialects`, plus a metric `total` when `metric_dialects`
    is given."""
    model = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [{
            "name": "a",
            "source": "db.s.a",
            "fields": [{
                "name": "amt",
                "datatype": "Decimal",
                "expression": {"nonportable_dialects": dialects},
            }],
        }],
    }
    if metric_dialects is not None:
        model["metrics"] = [
            {"name": "total", "expression": {"nonportable_dialects": metric_dialects}}
        ]
    return model


def test_an_ossie_sql_2026_only_model_is_read_as_portable_sql():
    """OSSIE_SQL_2026 is the spec's portable dialect, so it is read like ANSI_SQL,
    without being reported as a dialect this converter cannot read."""
    ossie = _one_field_model(
        [{"dialect": "OSSIE_SQL_2026", "expression": "amt"}],
        metric_dialects=[{"dialect": "OSSIE_SQL_2026", "expression": "SUM(a.amt)"}],
    )
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert warnings_ == [NO_WAREHOUSE]
    model = solid_model_of(solid)
    assert model["tables"][0]["facts"][0]["name"] == "amt"
    assert model["metrics"][0]["expression"] == "SUM(amt)"
    assert model["metrics"][0]["tables"] == ["db.s.a"]


def test_ansi_sql_is_preferred_over_ossie_sql_2026():
    ossie = _one_field_model([], metric_dialects=[
        {"dialect": "OSSIE_SQL_2026", "expression": "SUM(a.amt)"},
        {"dialect": "ANSI_SQL", "expression": "MAX(a.amt)"},
    ])
    ossie["datasets"][0]["fields"][0]["expression"]["nonportable_dialects"] = [
        {"dialect": "ANSI_SQL", "expression": "amt"}
    ]
    solid, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert solid_model_of(solid)["metrics"][0]["expression"] == "MAX(amt)"


def test_a_vendor_dialect_falling_back_to_ossie_sql_2026_names_it():
    """The fallback warning names the dialect actually read, not ANSI_SQL."""
    ossie = _one_field_model(
        [{"dialect": "OSSIE_SQL_2026", "expression": "amt"}],
        metric_dialects=[{"dialect": "OSSIE_SQL_2026", "expression": "SUM(a.amt)"}],
    )
    _, warnings_ = convert_quietly(
        convert_ossie_to_solid, yaml.safe_dump(ossie), dialect="SNOWFLAKE"
    )
    assert any(
        "'a.amt' has no SNOWFLAKE expression; the OSSIE_SQL_2026 one was used" in w
        for w in warnings_
    )
    assert any(
        "'total' has no SNOWFLAKE expression; the OSSIE_SQL_2026 one was used" in w
        for w in warnings_
    )


def test_a_vendor_dialect_beside_ossie_sql_2026_is_still_resolved():
    """OSSIE_SQL_2026 does not vote, so a model's one vendor dialect still wins."""
    ossie = _one_field_model([
        {"dialect": "OSSIE_SQL_2026", "expression": "amt"},
        {"dialect": "SNOWFLAKE", "expression": "amt"},
    ])
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert warnings_ == []
    # The Decimal column is typed in Snowflake's vocabulary, not ANSI's `DECIMAL`, and
    # with a scale: a bare NUMBER is NUMBER(38,0), an integer.
    assert solid_model_of(solid)["tables"][0]["facts"][0]["type"] == "NUMBER(38,9)"


# --- non-SQL dialects --------------------------------------------------------------


def test_a_non_sql_dialect_never_becomes_the_resolved_dialect():
    """MDX/TABLEAU/MAQL are in Apache Ossie's enum but are not SQL.

    Resolving to one would hand a non-SQL formula to the expression rewriter, and to
    Solid, as though it were SQL. The ANSI_SQL form is read instead.
    """
    ossie = _one_field_model([
        {"dialect": "TABLEAU", "expression": "[Amount]"},
        {"dialect": "ANSI_SQL", "expression": "amt"},
    ])
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert any("not SQL this converter can read" in w for w in warnings_)
    column = solid_model_of(solid)["tables"][0]["facts"][0]
    # The ANSI_SQL form was read, so the column is a plain reference to itself and no
    # Tableau formula leaked into the Solid model.
    assert "expression" not in column
    assert column["name"] == "amt"


def test_a_model_with_no_field_in_sql_is_an_error():
    """Each field only in a non-SQL language is dropped; with every one gone, there is
    nothing to convert, which is a clear failure rather than an empty Solid model."""
    ossie = _one_field_model([
        {"dialect": "MDX", "expression": "[Measures].[Amt]"},
    ])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(
            ConversionError, match="No field has a ANSI_SQL or OSSIE_SQL_2026 expression"
        ):
            convert_ossie_to_solid(yaml.safe_dump(ossie))


def test_a_field_or_metric_only_in_a_non_sql_language_is_dropped_with_what_names_it():
    """Better dropped with a warning than a Tableau formula in a SQL field. A key or
    join naming a dropped field goes too: Solid would not have the column."""
    ossie = _one_field_model([{"dialect": "ANSI_SQL", "expression": "amt"}],
                             metric_dialects=[{"dialect": "MDX", "expression": "[M]"}])
    ossie["datasets"][0]["fields"].append(
        {"name": "region", "expression": {"nonportable_dialects": [
            {"dialect": "TABLEAU", "expression": "[Region]"}]}})
    ossie["datasets"][0]["primary_key"] = ["region"]
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    model = solid_model_of(solid)
    assert [c["name"] for c in model["tables"][0]["facts"]] == ["amt"]
    assert "primary_key" not in model["tables"][0]
    assert "metrics" not in model
    for expected in (("'a.region' has no ANSI_SQL or OSSIE_SQL_2026 expression, which is "
                     "SQL Solid can run, so it was dropped"),
                     "'total' has no ANSI_SQL or OSSIE_SQL_2026 expression",
                     "primary_key names region, which was dropped from the table"):
        assert any(expected in w for w in warnings_), (expected, warnings_)


def test_a_hand_edited_stash_dialect_is_rejected():
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    for ext in ossie["nonportable_extensions"]:
        if ext["vendor_name"] == "SOLID":
            ext["data"]["dialect"] = "MAQL"
    with pytest.raises(ConversionError, match="Unsupported dialect"):
        convert_ossie_to_solid(yaml.safe_dump(ossie))


# --- spec versions -----------------------------------------------------------------


def test_the_released_0_1_1_spec_is_read_with_a_warning():
    """0.1.1 is the only released spec version, so models in the wild declare it.

    A 0.1.1 document wraps its model in a `semantic_model` list and otherwise differs
    from 0.3.0.dev0 only by additive fields, so it is read rather than rejected -- but
    the version gap is reported, since the missing `datatype` is what leaves a
    column's Solid `type` empty.
    """
    ossie = _wrapped(yaml.safe_load(fixture("tpcds_ossie.yaml")))
    ossie["version"] = "0.1.1"
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert any("declares Apache Ossie v0.1.1" in w for w in warnings_)
    assert any("predates the `datatype` field" in w for w in warnings_)
    # The model still converts in full: the stashed raw types carry the column types.
    assert solid_model_of(solid)["tables"][0]["facts"][0]["type"]


def test_reading_an_older_spec_still_writes_the_current_one():
    solid = yaml.safe_load(fixture("tpcds_solid.yaml"))
    ossie, _ = convert_quietly(convert_solid_to_ossie, yaml.safe_dump(solid))
    aged = yaml.safe_load(ossie)
    aged["version"] = "0.1.1"
    back, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(aged))
    again, _ = convert_quietly(convert_solid_to_ossie, back)
    assert yaml.safe_load(again)["version"] == "0.3.0.dev0"


# --- regressions from a review of the round-4 changes ---------------------------------


def _metric_fact_edit(edit):
    """Edit the tpcds expression-only fact `ss_discount_pct` in Apache Ossie, export."""
    def apply(fields):
        edit(fields["ss_discount_pct"])
    _, facts, warnings_ = _role_edit(apply)
    return facts["ss_discount_pct"], warnings_


def test_a_datatype_given_to_a_metric_fact_in_ossie_becomes_its_type():
    column, _ = _metric_fact_edit(lambda f: f.update(datatype="Float"))
    assert column["type"] == "FLOAT"
    assert "expression" in column


def test_a_metric_fact_made_a_plain_reference_in_ossie_becomes_a_column():
    def plain(field):
        field["expression"]["nonportable_dialects"][0]["expression"] = "ss_discount_pct"
    column, warnings_ = _metric_fact_edit(plain)
    assert "expression" not in column
    assert any("is now a plain reference to the column" in w for w in warnings_)


def test_a_computed_dimension_with_no_type_gets_none_back():
    solid = yaml.safe_load(fixture("bigquery_solid.yaml"))
    dimension = solid["semantic_model"]["tables"][0]["dimensions"][-1]
    assert dimension["name"] == "started_month"
    del dimension["type"]
    ossie, _ = convert_quietly(convert_solid_to_ossie, yaml.safe_dump(solid))
    back, warnings_ = convert_quietly(convert_ossie_to_solid, ossie)
    restored = by_name(solid_model_of(back)["tables"][0]["dimensions"])["started_month"]
    assert "type" not in restored
    assert not any("started_month" in w for w in warnings_)


def test_a_quoted_name_with_an_escaped_quote_is_not_a_computed_field():
    ossie = {"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "t", "source": "db.s.t", "fields": [
            {"name": 'a"b', "datatype": "String", "expression": {"nonportable_dialects": [
                {"dialect": "SNOWFLAKE", "expression": '"a""b"'}]}}]}]}
    _, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert not any("computed field" in w for w in warnings_)


def test_is_time_is_not_reported_lost_when_only_the_datatype_was_dropped():
    # The stashed type still implies the datatype, so a re-import restores is_time.
    def drop_datatypes(fields):
        for field in fields.values():
            field.pop("datatype", None)
    _, _, warnings_ = _role_edit(drop_datatypes)
    assert not any("dimension.is_time" in w for w in warnings_)


def test_a_flipped_flag_that_is_not_true_does_not_flip():
    ossie, _ = convert_quietly(convert_solid_to_ossie, fixture("tpcds_solid.yaml"))
    model = yaml.safe_load(ossie)
    relationship = model["relationships"][0]
    relationship["nonportable_extensions"] = [
        {"vendor_name": "SOLID", "data": {"_v": 1, "flipped": "no"}}]
    solid, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(model))
    first = solid_model_of(solid)["relationships"][0]
    source = {d["name"]: d["source"] for d in model["datasets"]}[relationship["from"]]
    assert first["left_table"] == source


@pytest.mark.parametrize("datatype", [["String"], {"name": "String"}])
def test_a_datatype_of_the_wrong_kind_beside_an_empty_dimension_block_is_rejected(
        datatype):
    ossie = {"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "t", "source": "db.s.t", "fields": [
            {"name": "a", "dimension": {}, "datatype": datatype,
             "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "a"}]}}]}]}
    with pytest.raises(ConversionError, match="datatype must be a string"):
        convert_ossie_to_solid(yaml.safe_dump(ossie))


# --- dataset-scoped metrics ---------------------------------------------------------


def _with_dataset_metrics(dataset_metrics, model_metrics=()):
    def metric(name, sql):
        return {"name": name,
                "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}}

    def field(name):
        return {"name": name, "datatype": "Decimal",
                "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": name}]}}

    ossie = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [
            {"name": "orders", "source": "db.s.orders",
             "fields": [field("amount"), field("qty")],
             "metrics": [metric(n, sql) for n, sql in dataset_metrics]},
            {"name": "returns", "source": "db.s.returns", "fields": [field("refund")]},
        ],
        "metrics": [metric(n, sql) for n, sql in model_metrics],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    return by_name(solid_model_of(solid).get("metrics") or []), warnings_


def test_a_dataset_scoped_metric_is_bound_to_the_dataset_that_declares_it():
    metrics, warnings_ = _with_dataset_metrics([("total_qty", "SUM(qty)")])
    assert metrics["total_qty"] == {
        "name": "total_qty", "expression": "SUM(qty)", "tables": ["db.s.orders"]}
    assert warnings_ == [NO_WAREHOUSE]


def test_a_dataset_scoped_metric_sharing_a_model_metrics_name_is_renamed():
    metrics, warnings_ = _with_dataset_metrics(
        [("total", "SUM(amount)")], model_metrics=[("total", "SUM(returns.refund)")])
    assert metrics["total"]["tables"] == ["db.s.returns"]
    assert metrics["orders_total"]["tables"] == ["db.s.orders"]
    assert any("'orders.total' shares its name with another metric, so it was renamed "
               "to 'orders_total'" in w for w in warnings_)


def test_a_dataset_scoped_metric_reading_another_dataset_is_reported():
    metrics, warnings_ = _with_dataset_metrics(
        [("net", "SUM(amount) - SUM(returns.refund)")])
    assert metrics["net"]["tables"] == ["db.s.orders", "db.s.returns"]
    assert any("may read only its own dataset's fields" in w for w in warnings_)


def _struct_field_model(metric_sql):
    """`orders` has a struct field `customer`; a second dataset is also named
    `customer`. The metric is declared on `orders`."""
    def field(name):
        return {"name": name,
                "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": name}]}}

    ossie = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [
            {"name": "orders", "source": "db.s.orders",
             "fields": [field("customer"), field("amount")],
             "metrics": [{"name": "buyers", "expression": {"nonportable_dialects": [
                 {"dialect": "ANSI_SQL", "expression": metric_sql}]}}]},
            {"name": "customer", "source": "db.s.customer", "fields": [field("id")]},
        ],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    return by_name(solid_model_of(solid)["metrics"])["buyers"], warnings_


def test_a_scoped_metrics_struct_path_reads_its_own_field_not_a_same_named_dataset():
    """Metric Scoping rule 1: a dataset-scoped metric reads only its own dataset's
    fields, so `customer.id` is a field access into `orders.customer`."""
    metric, warnings_ = _struct_field_model("COUNT(DISTINCT customer.id)")
    assert metric == {"name": "buyers", "expression": "COUNT(DISTINCT customer.id)",
                      "tables": ["db.s.orders"]}
    assert not [w for w in warnings_ if "buyers" in w], warnings_


def test_a_scoped_metric_qualified_by_its_own_dataset_still_reads_the_struct():
    metric, _ = _struct_field_model("COUNT(DISTINCT orders.customer.id)")
    assert metric["expression"] == "COUNT(DISTINCT customer.id)"
    assert metric["tables"] == ["db.s.orders"]


def test_a_scoped_metric_keeps_a_qualifier_its_own_dataset_would_shadow():
    """Stripping `returns.` would leave `SUM(amount) - SUM(amount)`, since the
    scoped dataset has an `amount` too."""
    def field(name):
        return {"name": name, "datatype": "Decimal",
                "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": name}]}}

    ossie = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [
            {"name": "orders", "source": "db.s.orders", "fields": [field("amount")],
             "metrics": [{"name": "net", "expression": {"nonportable_dialects": [
                 {"dialect": "ANSI_SQL",
                  "expression": "SUM(amount) - SUM(returns.amount)"}]}}]},
            {"name": "returns", "source": "db.s.returns", "fields": [field("amount")]},
        ],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    metric = by_name(solid_model_of(solid)["metrics"])["net"]
    assert metric["expression"] == "SUM(amount) - SUM(returns.amount)"
    assert metric["tables"] == ["db.s.orders", "db.s.returns"]
    assert any("'orders.net': the dataset qualifiers could not be removed safely "
               "(ambiguous)" in w for w in warnings_), warnings_


def test_a_qualifier_the_stashed_tables_would_shadow_is_kept():
    """Import stashes `tables` for a metric whose expression does not name them all.
    If `orders.amount` is then written in Apache Ossie, stripping it would leave an
    `amount` that `returns`, also bound, has as well."""
    ossie, _ = convert_quietly(convert_solid_to_ossie, yaml.safe_dump({
        "semantic_model": {
            "name": "m",
            "tables": [
                {"name": "db.s.orders", "facts": [{"name": "amount", "type": "NUMBER"}]},
                {"name": "db.s.returns", "facts": [{"name": "amount", "type": "NUMBER"}]},
            ],
            "metrics": [{"name": "rev", "expression": "SUM(amount)",
                         "tables": ["db.s.orders", "db.s.returns"]}],
        }}), dialect="SNOWFLAKE")
    model = yaml.safe_load(ossie)
    metric = model["metrics"][0]
    assert metric["expression"]["nonportable_dialects"][0]["expression"] == "SUM(amount)"
    metric["expression"]["nonportable_dialects"][0]["expression"] = "SUM(orders.amount)"

    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(model))
    exported = by_name(solid_model_of(solid)["metrics"])["rev"]
    assert exported["expression"] == "SUM(orders.amount)"
    assert exported["tables"] == ["db.s.orders", "db.s.returns"]
    assert any("'rev': the dataset qualifiers could not be removed safely" in w
               for w in warnings_), warnings_


# --- query-backed sources -----------------------------------------------------------


_QUERY = "SELECT * FROM public.users WHERE deleted_at IS NULL"


def _with_query_source(**extra):
    def field(name):
        return {"name": name, "datatype": "Decimal",
                "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": name}]}}

    ossie = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [
            {"name": "orders", "source": "db.s.orders",
             "fields": [field("user_id"), field("amount")]},
            {"name": "users", "source": _QUERY, "primary_key": ["id"],
             "fields": [field("id")], **extra},
        ],
        "relationships": [{"name": "orders_users", "from": "orders", "to": "users",
                           "from_columns": ["user_id"], "to_columns": ["id"]}],
        "metrics": [
            {"name": "revenue", "expression": {"nonportable_dialects": [
                {"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]}},
            {"name": "buyers", "expression": {"nonportable_dialects": [
                {"dialect": "ANSI_SQL", "expression": "COUNT(DISTINCT users.id)"}]}},
        ],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    return solid_model_of(solid), warnings_


def test_a_query_backed_dataset_is_dropped_with_a_warning():
    model, warnings_ = _with_query_source()
    assert [t["name"] for t in model["tables"]] == ["db.s.orders"]
    assert any("'users': source is a SQL query, not a table" in w for w in warnings_)


def test_a_relationship_to_a_query_backed_dataset_is_dropped_with_it():
    model, warnings_ = _with_query_source()
    assert "relationships" not in model
    assert any("'orders_users' joins users, whose source is a SQL query" in w
               for w in warnings_), warnings_


def test_a_metric_reading_a_query_backed_dataset_is_dropped_with_it():
    model, warnings_ = _with_query_source()
    assert list(by_name(model["metrics"])) == ["revenue"]
    assert any("'buyers' reads users, whose source is a SQL query" in w
               for w in warnings_), warnings_


def test_a_query_backed_datasets_own_metrics_are_dropped_with_it():
    model, warnings_ = _with_query_source(metrics=[
        {"name": "n", "expression": {"nonportable_dialects": [
            {"dialect": "ANSI_SQL", "expression": "COUNT(id)"}]}}])
    assert "n" not in by_name(model["metrics"])
    assert any("the dataset and its 1 dataset-scoped metric were dropped" in w
               for w in warnings_), warnings_


@pytest.mark.parametrize(("source", "table"), [
    ("db.s.orders", "db.s.orders"),
    ("orders", "orders"),
    # Solid names a table by its unquoted catalog.schema.table.
    ('"DB"."S"."ORDERS"', "DB.S.ORDERS"),
    ("`ecommerce`.`sales`.`order_items`", "ecommerce.sales.order_items"),
    ("db.s.order", "db.s.order"),
    ("c.s.select", "c.s.select"),
])
def test_a_table_name_is_not_taken_for_a_query(source, table):
    ossie = {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [{"name": "t", "source": source, "fields": [
            {"name": "x", "expression": {"nonportable_dialects": [
                {"dialect": "ANSI_SQL", "expression": "x"}]}}]}],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert solid_model_of(solid)["tables"][0]["name"] == table
    assert not [w for w in warnings_ if "SQL query" in w]


def test_a_model_whose_every_source_is_a_query_is_rejected():
    ossie = {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [{"name": "u", "source": _QUERY, "fields": [
            {"name": "x", "expression": {"nonportable_dialects": [
                {"dialect": "ANSI_SQL", "expression": "x"}]}}]}],
    }
    with pytest.raises(ConversionError, match="Every dataset's source is a SQL query"):
        convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))


# --- top-level expression.sql (apache/ossie#617) -------------------------------------


def test_an_expression_given_only_as_top_level_sql_is_read():
    ossie = _one_field_model([], metric_dialects=[])
    ossie["datasets"][0]["fields"][0]["expression"] = {"sql": "amt"}
    ossie["metrics"][0]["expression"] = {"sql": "SUM(a.amt)"}
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    model = solid_model_of(solid)
    assert model["tables"][0]["facts"][0]["name"] == "amt"
    assert model["metrics"][0] == {
        "name": "total", "expression": "SUM(amt)", "tables": ["db.s.a"]}
    assert warnings_ == [NO_WAREHOUSE]


def test_top_level_sql_is_authoritative_over_an_ossie_sql_2026_entry():
    ossie = _one_field_model([{"dialect": "OSSIE_SQL_2026", "expression": "amt"}],
                             metric_dialects=[
                                 {"dialect": "OSSIE_SQL_2026", "expression": "MAX(a.amt)"}])
    ossie["metrics"][0]["expression"]["sql"] = "SUM(a.amt)"
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert solid_model_of(solid)["metrics"][0]["expression"] == "SUM(amt)"
    assert any("the top-level sql and the OSSIE_SQL_2026 entry in nonportable_dialects differ" in w
               for w in warnings_), warnings_


def test_a_vendor_dialect_is_still_preferred_over_top_level_sql():
    ossie = _one_field_model([{"dialect": "SNOWFLAKE", "expression": "amt"}],
                             metric_dialects=[
                                 {"dialect": "SNOWFLAKE", "expression": "MAX(a.amt)"}])
    ossie["metrics"][0]["expression"]["sql"] = "SUM(a.amt)"
    solid, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert solid_model_of(solid)["metrics"][0]["expression"] == "MAX(amt)"


def test_a_top_level_sql_that_is_not_a_string_is_rejected():
    ossie = _one_field_model([], metric_dialects=[])
    ossie["datasets"][0]["fields"][0]["expression"] = {"sql": "amt"}
    ossie["metrics"][0]["expression"] = {"sql": ["SUM(a.amt)"]}
    with pytest.raises(ConversionError, match="expression sql must be a string"):
        convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))


# --- a field is not always its column -------------------------------------------------


def _ansi(sql):
    return {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}


def _alias_model():
    """`orders.cust` reads `customer_id`, and keys, a join and both kinds of metric
    name the field."""
    return {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [
            {"name": "orders", "source": "db.s.orders", "primary_key": ["oid"],
             "fields": [
                 {"name": "oid", "datatype": "Integer", "expression": _ansi("order_id")},
                 {"name": "cust", "datatype": "Integer",
                  "expression": _ansi("customer_id")},
             ],
             "metrics": [{"name": "buyers_here",
                          "expression": _ansi("COUNT(DISTINCT cust)")}]},
            {"name": "customers", "source": "db.s.customers", "primary_key": ["id"],
             "fields": [{"name": "id", "datatype": "Integer", "expression": _ansi("id")}]},
        ],
        "relationships": [{"name": "r", "from": "orders", "to": "customers",
                           "from_columns": ["cust"], "to_columns": ["id"]}],
        "metrics": [{"name": "buyers", "expression": _ansi("COUNT(DISTINCT orders.cust)")}],
    }


def test_a_field_over_another_column_is_exported_as_that_column():
    solid, warnings_ = convert_quietly(convert_ossie_to_solid,
                                       yaml.safe_dump(_alias_model()))
    model = solid_model_of(solid)
    orders = model["tables"][0]
    assert [(c["name"], c.get("synonyms")) for c in orders["facts"]] == [
        ("order_id", ["oid"]), ("customer_id", ["cust"])]
    assert orders["primary_key"] == "order_id"
    assert model["relationships"][0]["join_keys"] == {
        "left": ["customer_id"], "right": ["id"]}
    metrics = by_name(model["metrics"])
    assert metrics["buyers"]["expression"] == "COUNT(DISTINCT customer_id)"
    assert metrics["buyers_here"]["expression"] == "COUNT(DISTINCT customer_id)"
    assert any("'orders.cust' reads the column customer_id; Solid names a column by "
               "its catalog name" in w for w in warnings_), warnings_
    assert not [w for w in warnings_ if "computed field" in w]


def test_a_field_over_a_column_another_field_already_is_is_listed_once():
    ossie = _alias_model()
    ossie["datasets"][0]["fields"].append(
        {"name": "customer_id", "datatype": "Integer", "expression": _ansi("customer_id")})
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    model = solid_model_of(solid)
    names = [c["name"] for c in model["tables"][0]["facts"]]
    assert names == ["order_id", "customer_id"]
    assert model["relationships"][0]["join_keys"]["left"] == ["customer_id"]
    assert any("'orders.cust' reads the column customer_id, which another field "
               "already exports" in w for w in warnings_), warnings_


def test_a_field_named_for_a_column_it_does_not_read_leaves_that_column_free():
    """`customer_id` is renamed over `legacy_id`, so it exports `legacy_id`; the
    `customer_id` column is `cust`'s, and both are listed."""
    ossie = _alias_model()
    ossie["datasets"][0]["fields"].append(
        {"name": "customer_id", "datatype": "Integer", "expression": _ansi("legacy_id")})
    ossie["metrics"].append(
        {"name": "legacy_buyers", "expression": _ansi("COUNT(DISTINCT orders.customer_id)")})
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    model = solid_model_of(solid)
    assert [(c["name"], c.get("synonyms")) for c in model["tables"][0]["facts"]] == [
        ("order_id", ["oid"]), ("customer_id", ["cust"]), ("legacy_id", ["customer_id"])]
    assert model["relationships"][0]["join_keys"]["left"] == ["customer_id"]
    metrics = by_name(model["metrics"])
    assert metrics["buyers"]["expression"] == "COUNT(DISTINCT customer_id)"
    assert metrics["legacy_buyers"]["expression"] == "COUNT(DISTINCT legacy_id)"
    assert not [w for w in warnings_ if "already exports" in w], warnings_


@pytest.mark.parametrize(("expression", "column"), [
    # Quoted, the name is case-sensitive on Snowflake: `"Amount"` is not `amount`.
    ('"Amount"', "Amount"),
    # As a bare `amount` folds to it, `"AMOUNT"` is the same column.
    ('"AMOUNT"', "amount"),
    ("amount", "amount"),
])
def test_a_quoted_column_matches_its_field_only_as_the_dialect_folds_it(
        expression, column):
    ossie = {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [{"name": "orders", "source": "DB.S.ORDERS", "fields": [
            {"name": "amount", "datatype": "Decimal", "expression": {"nonportable_dialects": [
                {"dialect": "SNOWFLAKE", "expression": expression}]}}]}],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert solid_model_of(solid)["tables"][0]["facts"][0]["name"] == column
    assert any("reads the column" in w for w in warnings_) is (column != "amount")


def _marked_model(field):
    """A model that marks its dimensions (one field opts out of time with the spec's
    own `is_time: false`), so an unmarked, untyped field is read as a fact."""
    return {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [{"name": "orders", "source": "db.s.orders", "fields": [
            {"name": "created_at", "datatype": "DateTime", "dimension": {"is_time": False},
             "expression": _ansi("created_at")},
            field,
        ]}],
    }


def test_an_untyped_scalar_computed_field_is_dropped_not_made_a_metric():
    """Only an aggregate becomes a table-scoped metric. A scalar computed field has no
    Solid form: a Solid column is a warehouse column, and Solid's YAML import rejects a
    whole model that names one the warehouse lacks."""
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(
        _marked_model({"name": "customer_name",
                       "expression": _ansi("first_name || ' ' || last_name")})))
    table = solid_model_of(solid)["tables"][0]
    assert table["facts"] == []
    assert [c["name"] for c in table["dimensions"]] == ["created_at"]
    assert ("[field] 'orders.customer_name' is a computed field (`first_name || ' ' || "
            "last_name`); a Solid column is a warehouse column, so it was dropped"
            in warnings_)


def test_an_untyped_aggregate_field_is_still_a_table_scoped_metric():
    solid, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(
        _marked_model({"name": "revenue", "expression": _ansi("SUM(amount)")})))
    fact = solid_model_of(solid)["tables"][0]["facts"][0]
    assert fact == {"name": "revenue", "expression": "SUM(amount)"}


# --- every name must resolve ----------------------------------------------------------


def _keyed_model(primary_key=("id",), from_columns=("manager_id",)):
    def field(name):
        return {"name": name, "datatype": "Integer", "expression": _ansi(name)}

    return {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [{"name": "employees", "source": "db.s.employees",
                      "primary_key": list(primary_key),
                      "fields": [field("id"), field("manager_id")]}],
        "relationships": [{"name": "manager", "from": "employees", "to": "employees",
                           "from_columns": list(from_columns), "to_columns": ["id"]}],
    }


def test_a_primary_key_naming_an_undeclared_field_is_dropped_with_a_warning():
    solid, warnings_ = convert_quietly(convert_ossie_to_solid,
                                       yaml.safe_dump(_keyed_model(primary_key=["idd"])))
    assert "primary_key" not in solid_model_of(solid)["tables"][0]
    assert any("'employees': primary_key names idd, which is not a declared field"
               in w for w in warnings_), warnings_


def test_a_join_on_an_undeclared_field_is_dropped_with_a_warning():
    solid, warnings_ = convert_quietly(
        convert_ossie_to_solid, yaml.safe_dump(_keyed_model(from_columns=["GHOST"])))
    assert "relationships" not in solid_model_of(solid)
    assert any("'manager' joins on employees.GHOST, which is not a declared field"
               in w for w in warnings_), warnings_


def test_declared_keys_match_ignoring_case_as_the_spec_validator_does():
    solid, warnings_ = convert_quietly(
        convert_ossie_to_solid, yaml.safe_dump(_keyed_model(primary_key=["ID"])))
    model = solid_model_of(solid)
    assert model["tables"][0]["primary_key"] == "ID"
    assert model["relationships"]
    assert not [w for w in warnings_ if "declared field" in w]


@pytest.mark.parametrize("source", ["orders", "public.orders"])
def test_a_source_that_is_not_catalog_schema_table_is_reported(source):
    ossie = {"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "orders", "source": source,
         "fields": [{"name": "x", "datatype": "Integer", "expression": _ansi("x")}]}]}
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    assert solid_model_of(solid)["tables"][0]["name"] == source
    assert any(f"source {source} is not a catalog.schema.table name" in w
               for w in warnings_), warnings_


def test_two_datasets_over_one_table_become_one_solid_table():
    """A date table joined twice under two names, as LookML and Cube models do."""
    def field(name):
        return {"name": name, "datatype": "Integer", "expression": _ansi(name)}

    ossie = {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [
            {"name": "orders", "source": "db.s.orders",
             "fields": [field("order_date_id"), field("ship_date_id")]},
            {"name": "order_date", "source": "db.s.date_dim", "primary_key": ["date_id"],
             "fields": [field("date_id"), field("year")]},
            {"name": "ship_date", "source": "DB.S.DATE_DIM", "primary_key": ["date_id"],
             "fields": [field("date_id"), field("quarter")]},
        ],
        "relationships": [
            {"name": "ordered", "from": "orders", "to": "order_date",
             "from_columns": ["order_date_id"], "to_columns": ["date_id"]},
            {"name": "shipped", "from": "orders", "to": "ship_date",
             "from_columns": ["ship_date_id"], "to_columns": ["date_id"]},
        ],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    model = solid_model_of(solid)
    assert [t["name"] for t in model["tables"]] == ["db.s.orders", "db.s.date_dim"]
    assert [c["name"] for c in model["tables"][1]["facts"]] == [
        "date_id", "year", "quarter"]
    assert [r["join_keys"]["left"] for r in model["relationships"]] == [
        ["order_date_id"], ["ship_date_id"]]
    assert any("'ship_date' reads the same table as 'order_date', DB.S.DATE_DIM; Solid "
               "lists a table once" in w for w in warnings_), warnings_


def test_a_key_naming_an_alias_field_in_another_case_still_names_its_column():
    """Keys and join columns match fields ignoring case, as the spec's validator does,
    so `CUST` is the field `cust`, and so the column it reads."""
    ossie = _alias_model()
    ossie["datasets"][0]["primary_key"] = ["CUST"]
    ossie["relationships"][0]["from_columns"] = ["Cust"]
    solid, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    model = solid_model_of(solid)
    assert model["tables"][0]["primary_key"] == "customer_id"
    assert model["relationships"][0]["join_keys"]["left"] == ["customer_id"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("ref", ["masse", "maße", "MASSE"])
def test_key_and_both_join_endpoints_use_the_first_declaration(reverse, ref):
    doc = _keyed_model(primary_key=["id", ref])
    fields = doc["datasets"][0]["fields"]
    fields.extend([
        {"name": "masse", "datatype": "Integer", "expression": _ansi("price")},
        {"name": "maße", "datatype": "Integer", "expression": _ansi("tax")},
    ])
    if reverse:
        fields.reverse()
    doc["relationships"][0].update(from_columns=["manager_id", ref], to_columns=["id", "maße"])
    solid, messages = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(doc))
    model = solid_model_of(solid)
    table = model["tables"][0]
    expected = "tax" if reverse else "price"
    assert table["primary_key"] == "id, " + expected
    assert model["relationships"][0]["join_keys"] == {
        "left": ["manager_id", expected], "right": ["id", expected]}
    assert not any("ambiguous" in w for w in messages)


@pytest.mark.parametrize("names,ref", [
    (("cust", "Cust"), "cust"),
    (("maße", "masse"), "MASSE"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_keys_and_both_metric_scopes_read_the_same_alias(names, ref, reverse):
    doc = _alias_model()
    orders = doc["datasets"][0]
    orders["fields"][1:] = [
        {"name": name, "datatype": "Integer", "expression": _ansi(column)}
        for name, column in zip(names, ("legacy_id", "customer_id"))
    ]
    if reverse:
        orders["fields"].reverse()
    orders["primary_key"] = [ref]
    doc["relationships"][0]["from_columns"] = [ref]
    orders["metrics"][0]["expression"] = _ansi(f"COUNT(DISTINCT {ref})")
    doc["metrics"][0]["expression"] = _ansi(f"COUNT(DISTINCT orders.{ref})")
    model, _ = _export(doc)
    column = "customer_id" if reverse else "legacy_id"
    assert model["tables"][0]["primary_key"] == column
    assert model["relationships"][0]["join_keys"]["left"] == [column]
    assert {m["name"]: m["expression"] for m in model["metrics"]} == {
        "buyers": f"COUNT(DISTINCT {column})", "buyers_here": f"COUNT(DISTINCT {column})"}


@pytest.mark.parametrize("names,ref", [
    (("customer_id", "Customer_ID"), "CUSTOMER_ID"),
    (("cust", "CUST"), "Cust"),
])
def test_matching_fields_reading_the_same_column_keep_the_key_and_join(names, ref):
    doc = _keyed_model(primary_key=[ref], from_columns=[ref])
    doc["datasets"][0]["fields"].extend(
        {"name": name, "datatype": "Integer", "expression": _ansi("customer_id")}
        for name in names)
    model, messages = _export(doc)
    assert model["tables"][0]["primary_key"].lower() == "customer_id"
    assert model["relationships"][0]["join_keys"]["left"][0].lower() == "customer_id"
    assert not any("ambiguous" in w for w in messages)


@pytest.mark.parametrize("first,second,expected", [
    ("cust", "other_id", "cust"),
    ("cust", "amount + 1", "cust"),
    ("customer_id", "amount + 1", "customer_id"),
    ("amount + 1", "customer_id", None),
])
def test_shadowed_fields_do_not_change_metric_or_key_resolution(first, second, expected):
    doc = _alias_model()
    orders = doc["datasets"][0]
    orders["primary_key"] = ["Cust"]
    orders["fields"][1]["expression"] = _ansi(first)
    orders["fields"].append({"name": "Cust", "datatype": "Integer", "expression": _ansi(second)})
    model, messages = _export(doc)
    if expected is None:
        assert "primary_key" not in model["tables"][0]
        assert "relationships" not in model
        assert "metrics" not in model
        assert any("orders.cust" in w and "metric was dropped" in w for w in messages)
    else:
        assert model["tables"][0]["primary_key"].lower() == expected
        assert model["relationships"][0]["join_keys"]["left"] == [expected]
        assert [m["expression"] for m in model["metrics"]] == [f"COUNT(DISTINCT {expected})"] * 2


def test_metric_resolves_the_field_before_checking_for_dropped_columns():
    doc = _alias_model()
    doc["datasets"][0]["fields"].append(
        {"name": "customer_id", "datatype": "Integer", "expression": _ansi("id + 1")})
    model, _ = _export(doc)
    assert [m["expression"] for m in model["metrics"]] == ["COUNT(DISTINCT customer_id)"] * 2


@pytest.mark.parametrize("first,second", [("maße", "masse"), ("masse", "maße")])
@pytest.mark.parametrize("sql", ["plain", "computed", "alias"])
def test_unicode_field_resolution_agrees_across_keys_and_formulas(first, second, sql):
    doc = _alias_model()
    orders = doc["datasets"][0]
    column = {"plain": first, "computed": "a + 1", "alias": "legacy_id"}[sql]
    orders["fields"][1:] = [
        {"name": first, "datatype": "Integer", "expression": _ansi(column)},
        {"name": second, "datatype": "Integer", "expression": _ansi("other_id")},
    ]
    orders["primary_key"] = [second]
    doc["relationships"][0]["from_columns"] = [second]
    orders["metrics"][0]["expression"] = _ansi(f"MAX({second})")
    doc["metrics"][0]["expression"] = _ansi(f"MAX(orders.{second})")
    model, _ = _export(doc)
    if sql == "computed":
        assert "primary_key" not in model["tables"][0]
        assert "relationships" not in model
        assert "metrics" not in model
    else:
        assert model["tables"][0]["primary_key"] == column
        assert model["relationships"][0]["join_keys"]["left"] == [column]
        sql_name = '"maße"' if column == "maße" else column
        assert [m["expression"] for m in model["metrics"]] == [f"MAX({sql_name})"] * 2


@pytest.mark.parametrize("other", ["tax", "tax + 1"])
def test_plain_field_wins_over_a_folded_alias_even_when_the_alias_was_dropped(other):
    doc = _keyed_model(primary_key=["masse"], from_columns=["masse"])
    doc["datasets"][0]["fields"].extend([
        {"name": "masse", "datatype": "Integer", "expression": _ansi("masse")},
        {"name": "maße", "datatype": "Integer", "expression": _ansi(other)},
    ])
    solid, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(doc))
    model = solid_model_of(solid)
    assert model["tables"][0]["primary_key"] == "masse"
    assert model["relationships"][0]["join_keys"]["left"] == ["masse"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name", ["masse", "maße"])
def test_alias_resolution_is_local_to_each_table_after_roundtrip(reverse, name):
    doc = _alias_model()
    doc.pop("metrics")
    left, right = doc["datasets"]
    left.pop("metrics")
    for dataset, columns in [(left, ("price", "tax")), (right, ("buyer_id", "region"))]:
        dataset["fields"] = [
            {"name": field, "datatype": "Integer", "expression": _ansi(column)}
            for field, column in zip(("masse", "maße"), columns)
        ]
        dataset["primary_key"] = [name]
    if reverse:
        left["fields"].reverse()
    else:
        right["fields"].reverse()
    doc["relationships"][0].update(from_columns=[name], to_columns=[name])
    first, _ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(doc))
    imported, _ = convert_quietly(convert_solid_to_ossie, first)
    second, _ = convert_quietly(convert_ossie_to_solid, imported)
    expected = "tax" if reverse else "price"
    target = "buyer_id" if reverse else "region"
    for text in (first, second):
        model = solid_model_of(text)
        assert [t["primary_key"] for t in model["tables"]] == [expected, target]
        assert model["relationships"][0]["join_keys"] == {"left": [expected], "right": [target]}


def test_dropped_exact_field_does_not_fall_back_to_a_folded_alias():
    doc = _keyed_model(primary_key=["masse"], from_columns=["masse"])
    doc["datasets"][0]["fields"].extend([
        {"name": "masse", "datatype": "Integer", "expression": _ansi("price + 1")},
        {"name": "maße", "datatype": "Integer", "expression": _ansi("tax")},
    ])
    solid, messages = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(doc))
    model = solid_model_of(solid)
    assert "primary_key" not in model["tables"][0]
    assert "relationships" not in model
    assert any("employees.masse" in w and "dropped" in w for w in messages)


def test_every_relationship_to_a_query_backed_dataset_is_dropped_not_just_the_first():
    """The dropped datasets were once shadowed by a later local of the same name, so
    only the first relationship checked against them."""
    def field(name):
        return {"name": name, "datatype": "Integer", "expression": _ansi(name)}

    ossie = {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [
            {"name": "orders", "source": "db.s.orders", "fields": [field("id"), field("uid")]},
            {"name": "items", "source": "db.s.items", "fields": [field("oid")]},
            {"name": "users", "source": _QUERY, "fields": [field("id")]},
        ],
        "relationships": [
            {"name": "first", "from": "items", "to": "orders", "from_columns": ["oid"],
             "to_columns": ["id"],
             "ai_context": {"instructions": "annotated, so the old local was non-empty"}},
            {"name": "second", "from": "orders", "to": "users", "from_columns": ["uid"],
             "to_columns": ["id"]},
        ],
    }
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    relationships = solid_model_of(solid)["relationships"]
    assert [(r["left_table"], r["right_table"]) for r in relationships] == [
        ("db.s.items", "db.s.orders")]
    assert any("'second' joins users, whose source is a SQL query" in w
               for w in warnings_), warnings_


@pytest.mark.parametrize("source", [
    "select * from `ecommerce`.`users`",          # Holistics: BigQuery quoting, lower case
    "(SELECT id FROM db.s.users)",
    "WITH u AS (SELECT 1) SELECT * FROM u",
])
def test_a_query_in_any_dialects_quoting_is_recognized(source):
    from ossie_solid.expressions import is_query
    assert is_query(source, "ANSI_SQL")


# --- what Solid's YAML import requires ------------------------------------------------
#
# solid-server reads a Solid export back in (data_server/.../yaml_import). It rejects a
# whole model unless it names a `source_system`, and unless every table, column, key
# and join column it names is in the warehouse catalog.


@pytest.mark.parametrize(("dialect", "source_system"), [
    ("SNOWFLAKE", "snowflake"), ("DATABRICKS", "databricks"), ("BIGQUERY", "big_query")])
def test_a_model_not_from_solid_names_its_warehouse(dialect, source_system):
    ossie = _one_field_model([{"dialect": dialect, "expression": "amt"}])
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    model = solid_model_of(solid)
    # Where solid-server's export template writes it: after the name.
    assert list(model)[:2] == ["name", "source_system"]
    assert model["source_system"] == source_system
    assert not any("source_system" in w for w in warnings_)


def test_a_solid_export_without_a_source_system_does_not_gain_one():
    """Solid exports from before `source_system` existed round-trip as Solid wrote them;
    the stash, not the dialect, says what the model had."""
    solid_text = fixture("tpcds_solid.yaml")
    assert "source_system" not in yaml.safe_load(solid_text)["semantic_model"]
    ossie, _ = convert_quietly(convert_solid_to_ossie, solid_text)
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, ossie)
    assert "source_system" not in solid_model_of(solid)
    assert not any("source_system" in w for w in warnings_)


def _computed_model(metrics=(), dataset_metrics=(), primary_key=("id",),
                    from_columns=("cid",)):
    """`orders.label` is computed; `customers.id` a column. Keys, a join and metrics
    can be pointed at either."""
    def field(name, sql=None):
        return {"name": name, "datatype": "String", "expression": _ansi(sql or name)}

    def metric(name, sql):
        return {"name": name, "expression": _ansi(sql)}

    return {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [
            {"name": "orders", "source": "db.s.orders", "primary_key": list(primary_key),
             "fields": [field("id"), field("cid"), field("label", "UPPER(status)")],
             "metrics": [metric(n, sql) for n, sql in dataset_metrics]},
            {"name": "customers", "source": "db.s.customers", "primary_key": ["id"],
             "fields": [field("id")]},
        ],
        "relationships": [{"name": "r", "from": "orders", "to": "customers",
                           "from_columns": list(from_columns), "to_columns": ["id"]}],
        "metrics": [metric(n, sql) for n, sql in metrics],
    }


def _export(ossie):
    solid, warnings_ = convert_quietly(convert_ossie_to_solid, yaml.safe_dump(ossie))
    return solid_model_of(solid), warnings_


def test_a_computed_field_is_left_out_of_the_table():
    model, warnings_ = _export(_computed_model())
    names = [c["name"] for t in model["tables"] for role in ("dimensions", "facts")
             for c in t.get(role) or []]
    assert "label" not in names
    assert "[field] 'orders.label' is a computed field (`UPPER(status)`); a Solid column " \
           "is a warehouse column, so it was dropped" in warnings_


def test_a_key_on_a_computed_field_is_dropped_with_it():
    model, warnings_ = _export(_computed_model(primary_key=("label",)))
    assert "primary_key" not in model["tables"][0]
    assert any("'orders': primary_key names label, which was dropped from the table, "
               "so the key was dropped" in w for w in warnings_), warnings_


def test_a_join_on_a_computed_field_is_dropped_with_it():
    model, warnings_ = _export(_computed_model(from_columns=("label",)))
    assert "relationships" not in model
    assert any("orders.label, which was dropped from the table" in w
               for w in warnings_), warnings_


@pytest.mark.parametrize(("metrics", "dataset_metrics", "label"), [
    ([("labels", "COUNT(DISTINCT orders.label)")], [], "labels"),
    ([], [("labels", "COUNT(DISTINCT label)")], "orders.labels"),
], ids=["model-scoped", "dataset-scoped"])
def test_a_metric_reading_a_computed_field_is_dropped_with_it(
        metrics, dataset_metrics, label):
    """Solid's formula would read a column the warehouse does not have."""
    model, warnings_ = _export(_computed_model(
        metrics=[*metrics, ("buyers", "COUNT(DISTINCT orders.cid)")],
        dataset_metrics=dataset_metrics))
    assert [m["name"] for m in model["metrics"]] == ["buyers"]
    assert (f"[metric] '{label}' reads orders.label, which was dropped from the table, "
            f"so the metric was dropped") in warnings_


def test_a_solid_column_given_a_computed_expression_stays_a_column():
    """A field import made from a Solid column is a warehouse column whatever its
    expression has become, so only the expression is dropped."""
    ossie = yaml.safe_load(fixture("tpcds_ossie.yaml"))
    store_sales = next(d for d in ossie["datasets"] if d["name"] == "store_sales")
    field = next(f for f in store_sales["fields"] if f["name"] == "ss_customer_sk")
    field["expression"] = _ansi("ss_customer_sk + 0")
    model, warnings_ = _export(ossie)
    table = next(t for t in model["tables"] if t["name"].endswith("store_sales"))
    assert "ss_customer_sk" in [c["name"] for c in table["dimensions"]]
    assert any("'store_sales.ss_customer_sk' is a computed field (`ss_customer_sk + 0`); "
               "it was a column of the Solid table" in w for w in warnings_), warnings_


@pytest.mark.parametrize("alias_first", [False, True])
def test_an_alias_is_kept_when_the_same_named_field_is_dropped_as_computed(alias_first):
    """If `customer_id` is dropped as computed, an alias `cust` reading `customer_id`
    must still export `customer_id` rather than being dropped as a duplicate."""
    computed = {"name": "customer_id", "datatype": "String",
                "expression": _ansi("TRIM(customer_id)")}
    alias = {"name": "cust", "datatype": "String", "expression": _ansi("customer_id")}
    fields = [alias, computed] if alias_first else [computed, alias]
    ossie = {"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "orders", "source": "db.s.orders", "fields": fields}]}
    model, warnings_ = _export(ossie)
    dims = model["tables"][0]["dimensions"]
    assert [c["name"] for c in dims] == ["customer_id"]
    assert dims[0]["synonyms"] == ["cust"]
    assert not any("which another field already exports" in w for w in warnings_)


def test_an_alias_is_kept_when_the_same_named_field_is_an_unedited_undeclared_key():
    """An unedited `undeclared` key column is omitted from the Solid table, so an alias
    field reading that column should still export it."""
    undeclared = {
        "name": "customer_id",
        "expression": _ansi("customer_id"),
        "nonportable_extensions": [{"vendor_name": "SOLID", "data": {"undeclared": True}}],
    }
    alias = {"name": "cust", "datatype": "String", "expression": _ansi("customer_id")}
    ossie = {"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "orders", "source": "db.s.orders", "primary_key": ["customer_id"],
         "fields": [undeclared, alias]}]}
    model, warnings_ = _export(ossie)
    dims = model["tables"][0]["dimensions"]
    assert [c["name"] for c in dims] == ["customer_id"]
    assert dims[0]["synonyms"] == ["cust"]
    assert not any("which another field already exports" in w for w in warnings_)


def test_a_primary_key_listing_an_alias_and_its_column_is_deduplicated():
    ossie = {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [{
            "name": "orders", "source": "db.s.orders",
            "primary_key": ["cust", "customer_id"],
            "fields": [
                {"name": "cust", "datatype": "Integer",
                 "expression": _ansi("customer_id")},
                {"name": "customer_id", "datatype": "Integer",
                 "expression": _ansi("customer_id")},
            ],
        }],
    }
    model, _ = _export(ossie)
    assert model["tables"][0]["primary_key"] == "customer_id"


@pytest.mark.parametrize("names", [("maße", "masse"), ("Cust", "cust")])
@pytest.mark.parametrize("reverse", [True, False])
def test_warning_names_dropped_declaration_on_both_join_sides(names, reverse):
    first, ref = names
    doc = _keyed_model(primary_key=["id", ref], from_columns=[ref])
    doc["relationships"][0]["to_columns"] = [ref]
    fields = [{"name": first, "datatype": "Integer", "expression": _ansi("price * 2")},
              {"name": ref, "datatype": "Integer", "expression": _ansi("price")}]
    doc["datasets"][0]["fields"].extend(fields[::-1] if reverse else fields)
    model, messages = _export(doc)
    if reverse:
        assert model["tables"][0]["primary_key"] == "id, price"
        assert model["relationships"][0]["join_keys"] == {"left": ["price"], "right": ["price"]}
    else:
        assert "primary_key" not in model["tables"][0]
        assert "relationships" not in model
        assert any(f"primary_key names {first}, which was dropped" in w for w in messages)
        assert any(w.count(f"employees.{first}, which was dropped") == 2 for w in messages)


def test_join_warning_uses_each_tables_dropped_spelling():
    doc = _keyed_model(from_columns=["MASSE"])
    doc["datasets"][0]["fields"].append(
        {"name": "maße", "datatype": "Integer", "expression": _ansi("tax * 2")}
    )
    doc["datasets"].append({
        "name": "departments", "source": "db.s.departments",
        "fields": [
            {"name": "id", "datatype": "Integer", "expression": _ansi("id")},
            {"name": "Masse", "datatype": "Integer", "expression": _ansi("price * 2")},
        ],
    })
    doc["relationships"][0].update({"to": "departments", "to_columns": ["masse"]})
    model, messages = _export(doc)
    assert "relationships" not in model
    assert any("employees.maße, which was dropped" in w and "departments.Masse, which was dropped" in w
               for w in messages)
