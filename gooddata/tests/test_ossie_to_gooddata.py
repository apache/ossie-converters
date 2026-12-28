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

"""Tests for Ossie → GoodData conversion."""

from __future__ import annotations

import warnings
from copy import deepcopy

import pytest

from ossie_gooddata.ossie_to_gooddata import (
    _convert_to_attribute,
    _convert_to_fact,
    ossie_to_gooddata,
)


def _field_with_extension(datatype: str | None, extension_type: str) -> dict:
    field = {
        "name": "value",
        "nonportable_extensions": [
            {
                "vendor_name": "GOODDATA",
                "data": {"source_column_data_type": extension_type},
            }
        ],
    }
    if datatype is not None:
        field["datatype"] = datatype
    return field


def _direct_field(name: str, **properties) -> dict:
    return {
        "name": name,
        "expression": {
            "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": name}],
        },
        **properties,
    }


@pytest.mark.parametrize(
    ("ossie_type", "gooddata_type"),
    [
        ("String", "STRING"),
        ("Integer", "INT"),
        ("Decimal", "NUMERIC"),
        ("Boolean", "BOOLEAN"),
        ("Date", "DATE"),
        ("DateTime", "TIMESTAMP"),
        ("DateTimeTz", "TIMESTAMP_TZ"),
    ],
)
def test_ossie_datatypes_become_native_source_types(ossie_type: str, gooddata_type: str):
    """Verify portable Ossie types map on both attributes and facts."""
    field = {"name": "value", "datatype": ossie_type}

    assert _convert_to_attribute(field, "orders").source_column_data_type == gooddata_type
    assert _convert_to_fact(field, "orders").source_column_data_type == gooddata_type


def test_float_becomes_numeric_with_loss_warning():
    """Verify approximate Float values use GoodData's single numeric type."""
    with pytest.warns(UserWarning, match="exact/approximate distinction"):
        fact = _convert_to_fact({"name": "value", "datatype": "Float"}, "orders")

    assert fact.source_column_data_type == "NUMERIC"


@pytest.mark.parametrize(
    ("converter", "default"),
    [(_convert_to_attribute, "STRING"), (_convert_to_fact, "NUMERIC")],
)
def test_time_uses_role_default_with_warning(converter, default: str):
    """Verify time-only fields retain the converter's existing role default."""
    with pytest.warns(UserWarning, match="no native GoodData source column type"):
        converted = converter({"name": "value", "datatype": "Time"}, "orders")

    assert converted.source_column_data_type == default


def test_opaque_restores_exact_gooddata_extension_type():
    """Verify Opaque can round-trip an otherwise unknown GoodData type."""
    field = {
        "name": "value",
        "datatype": "Opaque",
        "nonportable_extensions": [
            {
                "vendor_name": "GOODDATA",
                "data": {"source_column_data_type": "CUSTOM_TYPE"},
            }
        ],
    }

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        fact = _convert_to_fact(field, "orders")

    assert fact.source_column_data_type == "CUSTOM_TYPE"


def test_opaque_without_extension_uses_role_default_with_warning():
    """Verify Opaque does not fabricate a native source type."""
    with pytest.warns(UserWarning, match="without an exact GoodData source type"):
        attribute = _convert_to_attribute({"name": "value", "datatype": "Opaque"}, "orders")

    assert attribute.source_column_data_type == "STRING"


def test_extension_type_takes_precedence_over_portable_mapping():
    """Verify an exact GoodData extension wins, with a conflict warning."""
    field = _field_with_extension("Integer", "CUSTOM_TYPE")

    with pytest.warns(UserWarning, match="Preserving the extension value"):
        attribute = _convert_to_attribute(field, "orders")

    assert attribute.source_column_data_type == "CUSTOM_TYPE"


@pytest.mark.parametrize(
    ("datatype", "extension_type", "expected_type", "warning_pattern"),
    [
        ("Float", "BOOLEAN", "BOOLEAN", "maps lossily.*NUMERIC"),
        ("Float", "NUMERIC", "NUMERIC", "exact/approximate distinction"),
        ("Time", "TIMESTAMP", "TIMESTAMP", "no native GoodData source column type"),
        ("FutureOssieType", "STRING", "STRING", "unrecognized Ossie datatype"),
    ],
)
def test_extension_warning_for_lossy_or_conflicting_portable_types(
    datatype: str,
    extension_type: str,
    expected_type: str,
    warning_pattern: str,
):
    """Verify exact extension precedence does not hide portable type loss."""
    with pytest.warns(UserWarning, match=warning_pattern) as caught:
        attribute = _convert_to_attribute(
            _field_with_extension(datatype, extension_type),
            "orders",
        )

    assert len(caught) == 1
    assert attribute.source_column_data_type == expected_type


@pytest.mark.parametrize(
    ("datatype", "extension_type", "expected_type"),
    [
        ("Integer", " int ", "INT"),
        ("String", "string", "STRING"),
        ("Opaque", "custom_type", "CUSTOM_TYPE"),
        (None, " boolean ", "BOOLEAN"),
    ],
)
def test_extension_type_is_normalized_without_spurious_warning(
    datatype: str | None,
    extension_type: str,
    expected_type: str,
):
    """Verify extension values are canonicalized before GoodData emission."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        attribute = _convert_to_attribute(
            _field_with_extension(datatype, extension_type),
            "orders",
        )

    assert attribute.source_column_data_type == expected_type


@pytest.mark.parametrize("converter", [_convert_to_attribute, _convert_to_fact])
def test_omitted_datatype_keeps_role_default_without_warning(converter):
    """Verify models without datatype retain the converter's old behavior."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        converter({"name": "value"}, "orders")


@pytest.mark.parametrize("date_kind", [None, "explicit", "legacy"])
def test_export_rejects_structured_source_before_date_conversion(date_kind):
    dataset = {
        "name": "events",
        "source": {"kind": "table", "identifier": ["shop", "public.events"]},
        "fields": [_direct_field("day_value", datatype="Date", dimension={"is_time": bool(date_kind)})],
    }
    if date_kind == "explicit":
        dataset["nonportable_extensions"] = [
            {"vendor_name": "GOODDATA", "data": {"date_dimension": True}}
        ]
    with pytest.raises(ValueError, match="^Dataset 'events' requires a source string for GoodData export$"):
        ossie_to_gooddata({"name": "model", "datasets": [dataset]})


def test_temporal_datatype_does_not_turn_regular_dataset_into_date_instance():
    """Verify a temporal role does not imply GoodData's special date dataset kind."""
    model = {
        "name": "events",
        "datasets": [
            {
                "name": "event_times",
                "source": "analytics.event_times",
                "fields": [
                    _direct_field(
                        "occurred_at",
                        datatype="DateTimeTz",
                        dimension={},
                        description="Event occurrence time",
                    )
                ],
            },
            {
                "name": "observations",
                "source": "analytics.observations",
                "fields": [_direct_field("event_time", dimension={})],
            },
        ],
        "relationships": [
            {
                "name": "observation_event_time",
                "from": "observations",
                "to": "event_times",
                "from_columns": ["event_time"],
                "to_columns": ["occurred_at"],
            }
        ],
    }

    result = ossie_to_gooddata(model)

    assert result.ldm.date_instances == []
    event_times = next(ds for ds in result.ldm.datasets if ds.id == "event_times")
    assert len(event_times.attributes) == 1
    assert event_times.attributes[0].description == "Event occurrence time"
    assert event_times.attributes[0].source_column_data_type == "TIMESTAMP_TZ"
    observations = next(ds for ds in result.ldm.datasets if ds.id == "observations")
    target = observations.references[0].sources[0].target
    assert target.type == "attribute"
    assert target.id == "attr.event_times.occurred_at"


def test_legacy_all_explicit_time_fields_still_create_date_instance():
    """Verify the converter's pre-datatype date-dataset heuristic remains compatible."""
    model = {
        "name": "calendar",
        "datasets": [
            {
                "name": "calendar_dates",
                "source": "analytics.calendar_dates",
                "fields": [
                    _direct_field("date_label", dimension={"is_time": True})
                ],
            }
        ],
    }

    result = ossie_to_gooddata(model)

    assert result.ldm.datasets == []
    assert [date_instance.id for date_instance in result.ldm.date_instances] == ["calendar_dates"]


def test_basic_conversion(ossie_tpcds_dict: dict):
    """Verify basic structure of Ossie → GoodData conversion."""
    result = ossie_to_gooddata(ossie_tpcds_dict, data_source_id="tpcds")

    # 4 regular datasets (date_dim becomes a date instance)
    assert len(result.ldm.datasets) == 4
    assert len(result.ldm.date_instances) == 1


def test_dataset_ids(ossie_tpcds_dict: dict):
    """Verify dataset IDs are preserved."""
    result = ossie_to_gooddata(ossie_tpcds_dict)
    ids = {ds.id for ds in result.ldm.datasets}
    assert "store_sales" in ids
    assert "customer" in ids
    assert "item" in ids
    assert "store" in ids


def test_date_dimension_detected(ossie_tpcds_dict: dict):
    """Verify Ossie dataset with date_dimension extension becomes a GoodData date instance."""
    result = ossie_to_gooddata(ossie_tpcds_dict)

    assert len(result.ldm.date_instances) == 1
    di = result.ldm.date_instances[0]
    assert di.id == "date_dim"
    assert "DAY" in di.granularities
    assert "YEAR" in di.granularities


def test_dimension_fields_become_attributes(ossie_tpcds_dict: dict):
    """Verify Ossie fields with dimension metadata become GoodData attributes."""
    result = ossie_to_gooddata(ossie_tpcds_dict)

    customer = next(ds for ds in result.ldm.datasets if ds.id == "customer")
    # c_customer_sk, c_first_name, c_last_name are all dimensions
    assert len(customer.attributes) == 3
    assert len(customer.facts) == 0


def test_non_dimension_fields_become_facts(ossie_tpcds_dict: dict):
    """Verify Ossie fields without dimension become GoodData facts."""
    result = ossie_to_gooddata(ossie_tpcds_dict)

    store_sales = next(ds for ds in result.ldm.datasets if ds.id == "store_sales")
    # 4 dimension fields -> attributes, 4 non-dimension -> facts
    assert len(store_sales.attributes) == 4
    assert len(store_sales.facts) == 4


def test_maql_expression_detection(ossie_tpcds_dict: dict):
    """Verify MAQL expressions are used to detect fact vs attribute."""
    result = ossie_to_gooddata(ossie_tpcds_dict)

    store_sales = next(ds for ds in result.ldm.datasets if ds.id == "store_sales")
    fact_ids = {f.id for f in store_sales.facts}
    assert any("ss_quantity" in fid for fid in fact_ids)
    assert any("ss_net_profit" in fid for fid in fact_ids)


def test_grain_from_primary_key(ossie_tpcds_dict: dict):
    """Verify primary_key columns become grain attributes."""
    result = ossie_to_gooddata(ossie_tpcds_dict)

    store_sales = next(ds for ds in result.ldm.datasets if ds.id == "store_sales")
    grain_ids = {g.id for g in store_sales.grain}
    # ss_item_sk and ss_ticket_number are primary key -> grain
    assert len(grain_ids) == 2


@pytest.mark.parametrize(
    "primary_key",
    [["customer_id"], ["customer_id", "customer_id"]],
    ids=["single-key", "repeated-key"],
)
@pytest.mark.parametrize(
    "field",
    [
        {
            "name": "customer_key",
            "expression": {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "customer_id"}]},
            "dimension": {},
        },
        {
            "name": "customer_key",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "ANSI_SQL", "expression": "customer_id"},
                    {"dialect": "MAQL", "expression": "{label/customers.customer_key}"},
                ]
            },
        },
    ],
    ids=["dimension", "maql-attribute"],
)
def test_grain_uses_source_column_for_aliased_attribute(field: dict, primary_key: list[str]):
    """Verify physical primary keys select aliased GoodData grain attributes."""
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "customers",
                "source": "db.s.customers",
                "primary_key": primary_key,
                "fields": [field],
            }
        ],
    }

    customer = ossie_to_gooddata(model).ldm.datasets[0]

    assert customer.attributes[0].source_column == "customer_id"
    assert [grain.id for grain in customer.grain] == ["attr.customers.customer_key"]


def test_duplicate_source_columns_are_rejected():
    """Verify ambiguous grain and relationship targets fail instead of being misassigned."""
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "customers",
                "primary_key": ["customer_id"],
                "fields": [
                    _direct_field("customer_id", dimension={}),
                    {
                        "name": "customer_key",
                        "expression": {
                            "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "customer_id"}]
                        },
                        "dimension": {},
                    },
                ],
            },
            {
                "name": "orders",
                "fields": [_direct_field("customer_id", dimension={})],
            },
        ],
        "relationships": [
            {
                "name": "orders_customer",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
            }
        ],
    }

    with pytest.raises(
        ValueError,
        match="Dataset 'customers': source column 'customer_id' maps to multiple attributes",
    ):
        ossie_to_gooddata(model)


def test_attribute_and_facts_sharing_source_column_are_permitted():
    """Facts sharing a source column do not make grain or reference targets ambiguous."""
    fact = _direct_field("customer_id")
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "customers",
                "primary_key": ["customer_id"],
                "fields": [
                    _direct_field("customer_id", dimension={}),
                    {**fact, "name": "customer_count"},
                    {**fact, "name": "customer_total"},
                ],
            },
            {
                "name": "orders",
                "fields": [_direct_field("customer_id", dimension={})],
            },
        ],
        "relationships": [
            {
                "name": "orders_customer",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
            }
        ],
    }

    customers, orders = ossie_to_gooddata(model).ldm.datasets

    assert len(customers.attributes) == 1
    assert len(customers.facts) == 2
    assert [grain.id for grain in customers.grain] == ["attr.customers.customer_id"]
    assert orders.references[0].sources[0].target.id == "attr.customers.customer_id"


def test_relationships_become_references(ossie_tpcds_dict: dict):
    """Verify Ossie relationships become GoodData references."""
    result = ossie_to_gooddata(ossie_tpcds_dict)

    store_sales = next(ds for ds in result.ldm.datasets if ds.id == "store_sales")
    assert len(store_sales.references) == 4

    ref_targets = {ref.identifier.id for ref in store_sales.references}
    assert "date_dim" in ref_targets
    assert "customer" in ref_targets
    assert "item" in ref_targets
    assert "store" in ref_targets


def test_source_column_from_ansi_sql(ossie_tpcds_dict: dict):
    """Verify source columns are extracted from ANSI_SQL expressions."""
    result = ossie_to_gooddata(ossie_tpcds_dict)

    customer = next(ds for ds in result.ldm.datasets if ds.id == "customer")
    source_cols = {a.source_column for a in customer.attributes}
    assert "c_customer_sk" in source_cols
    assert "c_first_name" in source_cols


def test_data_source_table_id(ossie_tpcds_dict: dict):
    """Verify source string is parsed into dataSourceTableId."""
    result = ossie_to_gooddata(ossie_tpcds_dict, data_source_id="tpcds")

    store_sales = next(ds for ds in result.ldm.datasets if ds.id == "store_sales")
    assert store_sales.data_source_table_id is not None
    assert store_sales.data_source_table_id.data_source_id == "tpcds"
    assert "store_sales" in store_sales.data_source_table_id.path


@pytest.mark.parametrize("wrapper", [None, [], {}, [{"name": "old", "datasets": []}]])
def test_rejects_legacy_wrapper_even_with_root_model(ossie_tpcds_dict: dict, wrapper):
    document = {**ossie_tpcds_dict, "semantic_model": wrapper}

    with pytest.raises(ValueError, match="at the root"):
        ossie_to_gooddata(document)


@pytest.mark.parametrize("document", [None, [], {}, {"name": "sales"}])
def test_rejects_missing_root_model(document):
    with pytest.raises(ValueError, match="mapping|name and datasets"):
        ossie_to_gooddata(document)


@pytest.mark.parametrize("property_name", ["dialects", "vendors"])
@pytest.mark.parametrize("value", [None, [], ["legacy"]])
def test_removed_root_metadata_is_rejected(ossie_tpcds_dict: dict, property_name, value):
    document = {**ossie_tpcds_dict, property_name: value}
    with pytest.raises(ValueError, match="Root dialects and vendors"):
        ossie_to_gooddata(document)


@pytest.mark.parametrize("reverse", [False, True])
def test_keys_use_field_names_before_source_columns(reverse):
    def field(name, column):
        result = _direct_field(column, dimension={})
        result["name"] = name
        result["expression"]["sql"] = column
        return result

    fields = [field("CustID", "customer_key"), field("Other", "CustID")]
    model = {
        "name": "store",
        "datasets": [
            {"name": "sales", "fields": [field("SaleFK", "customer_fk")]},
            {"name": "customer", "primary_key": ["CustID"], "fields": fields[::-1] if reverse else fields},
        ],
        "relationships": [
            {"name": "r", "from": "sales", "to": "customer", "from_columns": ["SaleFK"], "to_columns": ["CustID"]}
        ],
    }
    sales, customer = ossie_to_gooddata(model).ldm.datasets
    reference = sales.references[0].sources[0]
    assert reference.column == "customer_fk"
    assert reference.target.id == "attr.customer.CustID"
    assert [item.id for item in customer.grain] == ["attr.customer.CustID"]


def test_composite_target_without_dimensions_keeps_pair_order():
    model = {
        "name": "store",
        "datasets": [
            {"name": "sales", "fields": [_direct_field("site"), {**_direct_field("cust_id"), "name": "buyer"}]},
            {"name": "customer", "fields": [_direct_field("id"), _direct_field("region"), _direct_field("amount")]},
        ],
        "relationships": [
            {
                "name": "r",
                "from": "sales",
                "to": "customer",
                "from_columns": ["site", "buyer"],
                "to_columns": ["region", "id"],
            }
        ],
    }
    sales, customer = ossie_to_gooddata(model).ldm.datasets
    assert [(s.column, s.target.id) for s in sales.references[0].sources] == [
        ("site", "attr.customer.region"),
        ("cust_id", "attr.customer.id"),
    ]
    assert [fact.source_column for fact in customer.facts] == ["amount"]
    model["relationships"][0]["to_columns"][1] = "missing"
    with pytest.raises(ValueError, match="missing"):
        ossie_to_gooddata(model)


@pytest.mark.parametrize("convert", [_convert_to_attribute, _convert_to_fact])
@pytest.mark.parametrize("ansi", [False, True])
@pytest.mark.parametrize(("sql", "expected"), [
    ("  raw_weight  ", "raw_weight"),
    ("金額", "金額"),
    ('"gross.weight"', "gross.weight"),
    ('"gross""weight"', 'gross"weight'),
    ('" gross weight "', " gross weight "),
    ('"NULL"', "NULL"),
])
def test_physical_source_column(convert, ansi, sql, expected):
    expression = _direct_field(sql)["expression"] if ansi else {"sql": sql}
    field = {"name": "weight", "expression": expression}
    assert convert(field, "items").source_column == expected


@pytest.mark.parametrize("ansi", [False, True])
@pytest.mark.parametrize("sql", [
    "weight + 1", "SUM(weight)", "t.weight", '"t"."weight"', "'weight'",
    "42", "NULL", "true", "CURRENT_DATE", '""', '"broken', "   ",
])
def test_reject_non_column_source(ansi, sql):
    expression = _direct_field(sql)["expression"] if ansi else {"sql": sql}
    field = {"name": "gross", "expression": expression}
    with pytest.raises(ValueError, match="gross.*single column"):
        ossie_to_gooddata({"name": "m", "datasets": [{"name": "items", "fields": [field]}]})


def test_validate_only_the_selected_source():
    field = _direct_field('"a.b"')
    field["expression"]["sql"] = "weight + 1"
    assert _convert_to_fact(field, "items").source_column == "a.b"
    field["expression"]["nonportable_dialects"][0]["expression"] = "weight + 1"
    field["expression"]["sql"] = "weight"
    with pytest.raises(ValueError, match="single column"):
        _convert_to_fact(field, "items")
    assert _convert_to_fact({"name": "a.b"}, "items").source_column == "a.b"


@pytest.mark.parametrize("sql", [None, "", 42])
def test_missing_sql_preserves_raw_field_name(sql):
    field = {"name": "a.b", "expression": {"sql": sql}}
    assert _convert_to_fact(field, "items").source_column == "a.b"


def test_reference_uses_decoded_column_name():
    model = {
        "name": "shop",
        "datasets": [
            {"name": "sales", "fields": [{"name": "buyer", "expression": {"sql": '"buyer.id"'}}]},
            {"name": "customer", "fields": [{**_direct_field('"raw.id"'), "name": "id"}], "primary_key": ["id"]},
        ],
        "relationships": [
            {"name": "r", "from": "sales", "to": "customer", "from_columns": ["buyer"], "to_columns": ["id"]}
        ],
    }
    sales, customer = ossie_to_gooddata(model).ldm.datasets
    assert sales.references[0].sources[0].column == "buyer.id"
    assert customer.attributes[0].source_column == "raw.id"


@pytest.mark.parametrize("kind", ["label", "fact"])
@pytest.mark.parametrize("name", ["gross.weight", 'gross"weight', "gross weight", "current_date"])
def test_native_gooddata_columns_keep_their_raw_names(kind, name):
    field = _direct_field(name)
    field["expression"]["nonportable_dialects"].append(
        {"dialect": "MAQL", "expression": f"{{{kind}/items.weight}}"}
    )
    convert = _convert_to_attribute if kind == "label" else _convert_to_fact
    assert convert(field, "items").source_column == name


def test_maql_does_not_override_an_ansi_calculation():
    field = _direct_field("weight + 1")
    field["name"] = "gross"
    field["expression"]["nonportable_dialects"].append({"dialect": "MAQL", "expression": "{fact/items.gross}"})
    with pytest.raises(ValueError, match="gross.*single column"):
        _convert_to_fact(field, "items")


def test_key_names_use_unambiguous_case_insensitive_matches():
    model = {
        "name": "shop",
        "datasets": [
            {"name": "sales", "fields": [{**_direct_field("raw_fk"), "name": "Buyer"}]},
            {"name": "customer", "fields": [{**_direct_field("raw_pk"), "name": "Id"}], "primary_key": ["ID"]},
        ],
        "relationships": [
            {"name": "r", "from": "sales", "to": "customer", "from_columns": ["buyer"], "to_columns": ["id"]}
        ],
    }
    sales, customer = ossie_to_gooddata(model).ldm.datasets
    reference = sales.references[0].sources[0]
    assert reference.column == "raw_fk"
    assert reference.target.id == "attr.customer.Id"
    assert [key.id for key in customer.grain] == ["attr.customer.Id"]
    model["datasets"][1]["fields"].append(_direct_field("iD"))
    sales, customer = ossie_to_gooddata(model).ldm.datasets
    assert sales.references[0].sources[0].target.id == "attr.customer.Id"
    assert [key.id for key in customer.grain] == ["attr.customer.Id"]


@pytest.mark.parametrize("names", [("cust", "Cust"), ("maße", "masse"), ("masse", "maße")])
@pytest.mark.parametrize("reverse_source", [False, True])
@pytest.mark.parametrize("reverse_target", [False, True])
@pytest.mark.parametrize("upper", [False, True])
def test_reference_and_grain_use_first_declaration_per_dataset(names, reverse_source, reverse_target, upper):
    ref = names[0].upper() if upper else names[1]

    def fields(prefix, reverse):
        items = [{**_direct_field(f"{prefix}_{i}"), "name": name} for i, name in enumerate(names)]
        return items[::-1] if reverse else items

    model = {
        "name": "shop",
        "datasets": [
            {"name": "sales", "fields": fields("fk", reverse_source)},
            {"name": "buyers", "fields": fields("pk", reverse_target), "primary_key": [ref]},
        ],
        "relationships": [
            {"name": "r", "from": "sales", "to": "buyers", "from_columns": [ref], "to_columns": [ref]}
        ],
    }
    sales, buyers = ossie_to_gooddata(model).ldm.datasets
    reference = sales.references[0].sources[0]
    assert reference.column == ("fk_1" if reverse_source else "fk_0")
    assert reference.target.id == f"attr.buyers.{names[int(reverse_target)]}"
    assert [key.id for key in buyers.grain] == [reference.target.id]
    assert [a.source_column for a in buyers.attributes] == ["pk_1" if reverse_target else "pk_0"]


def test_primary_key_without_dimension_becomes_an_attribute():
    dataset = {
        "name": "buyers",
        "fields": [{**_direct_field("raw_id"), "name": "id"}, _direct_field("amount")],
        "primary_key": ["id"],
    }
    result = ossie_to_gooddata({"name": "shop", "datasets": [dataset]}).ldm.datasets[0]
    assert [a.source_column for a in result.attributes] == ["raw_id"]
    assert [item.id for item in result.grain] == ["attr.buyers.id"]
    assert [fact.source_column for fact in result.facts] == ["amount"]


def test_legacy_physical_relationship_keys_still_resolve():
    model = {
        "name": "shop",
        "datasets": [
            {"name": "buyer", "fields": [{**_direct_field("Raw_ID", dimension={}), "name": "id"}]},
            {"name": "orders", "fields": [{**_direct_field("Raw_FK"), "name": "customer"}]},
        ],
        "relationships": [
            {"name": "buyer_link", "from": "orders", "to": "buyer", "from_columns": ["Raw_FK"], "to_columns": ["Raw_ID"]}
        ],
    }
    source = ossie_to_gooddata(model).ldm.datasets[1].references[0].sources[0]
    assert (source.column, source.target.id) == ("Raw_FK", "attr.buyer.id")


def test_reference_to_target_without_dimension_with_only_portable_sql():
    model = {
        "name": "shop",
        "datasets": [
            {"name": "Sales", "fields": [{"name": "CustomerKey", "expression": {"sql": "customer_key"}}]},
            {"name": "Customer", "fields": [{"name": "CustomerKey", "expression": {"sql": "customer_key"}}]},
        ],
        "relationships": [
            {"name": "r", "from": "Sales", "to": "Customer", "from_columns": ["CustomerKey"], "to_columns": ["CustomerKey"]}
        ],
    }
    sales, customer = ossie_to_gooddata(model).ldm.datasets
    assert sales.references[0].sources[0].target.id == "attr.Customer.CustomerKey"
    assert [attr.id for attr in customer.attributes] == ["attr.Customer.CustomerKey"]


@pytest.mark.parametrize("key_first", [False, True])
def test_key_over_a_dimension_column_uses_that_attribute(key_first):
    fields = [{**_direct_field("cid"), "name": "id"}, {**_direct_field("cid", dimension={}), "name": "label"}]
    model = {
        "name": "shop",
        "datasets": [
            {"name": "sales", "fields": [{**_direct_field("c_fk"), "name": "cust"}]},
            {"name": "customer", "primary_key": ["id"], "fields": fields if key_first else fields[::-1]},
        ],
        "relationships": [
            {"name": "r", "from": "sales", "to": "customer", "from_columns": ["cust"], "to_columns": ["id"]}
        ],
    }
    sales, customer = ossie_to_gooddata(model).ldm.datasets
    assert [(s.column, s.target.id) for s in sales.references[0].sources] == [("c_fk", "attr.customer.label")]
    assert [a.id for a in customer.attributes] == ["attr.customer.label"]
    assert [g.id for g in customer.grain] == ["attr.customer.label"]
    assert [f.id for f in customer.facts] == ["fact.customer.id"]


def _keyless_target(**relationship):
    return {
        "name": "shop",
        "datasets": [
            {"name": "sales", "fields": [_direct_field("nation_fk")]},
            {"name": "nation", "fields": [_direct_field("nation_key"), _direct_field("name")]},
        ],
        "relationships": [
            {"name": "r", "from": "sales", "to": "nation", "from_columns": ["nation_fk"], "to_columns": ["nation_key"]}
            | relationship
        ],
    }


def test_target_without_primary_key_uses_the_joined_key_as_grain(recwarn):
    nation = ossie_to_gooddata(_keyless_target()).ldm.datasets[1]
    assert [item.id for item in nation.grain] == ["attr.nation.nation_key"]
    assert not [w for w in recwarn if "GoodData references" in str(w.message)]


def test_one_to_many_infers_only_the_one_side_grain(recwarn):
    model = _keyless_target(cardinality="OneToMany")
    original = deepcopy(model)
    sales, nation = ossie_to_gooddata(model).ldm.datasets
    assert model == original
    assert [item.id for item in sales.grain] == ["attr.sales.nation_fk"]
    assert not sales.references
    assert nation.grain == []
    reference, = nation.references
    assert reference.identifier.id == "sales"
    assert [(s.column, s.target.id) for s in reference.sources] == [("nation_key", "attr.sales.nation_fk")]
    assert not [w for w in recwarn if "GoodData references" in str(w.message)]


@pytest.mark.parametrize("reverse_datasets", [False, True])
def test_one_to_many_matches_inverse_composite_reference(reverse_datasets):
    model = {
        "name": "shop",
        "datasets": [
            {"name": "orders", "fields": [_direct_field("site"), {**_direct_field("cust_id"), "name": "buyer"}]},
            {"name": "customers", "fields": [_direct_field("id"), _direct_field("region")],
             "primary_key": ["id", "region"]},
        ],
        "relationships": [
            {"name": "r", "from": "customers", "to": "orders", "cardinality": "OneToMany",
             "from_columns": ["region", "id"], "to_columns": ["site", "buyer"]}
        ],
    }
    if reverse_datasets:
        model["datasets"].reverse()
    result = ossie_to_gooddata(model)
    model["relationships"] = [
        {"name": "r", "from": "orders", "to": "customers", "cardinality": "ManyToOne",
         "from_columns": ["site", "buyer"], "to_columns": ["region", "id"]}
    ]
    assert result == ossie_to_gooddata(model)
    orders = next(ds for ds in result.ldm.datasets if ds.id == "orders")
    assert [(s.column, s.target.id) for s in orders.references[0].sources] == [
        ("site", "attr.customers.region"),
        ("cust_id", "attr.customers.id"),
    ]


def test_target_joined_on_two_different_keys_gets_no_grain():
    model = _keyless_target()
    model["relationships"].append(
        {"name": "by_name", "from": "sales", "to": "nation", "from_columns": ["nation_fk"], "to_columns": ["name"]}
    )
    with pytest.warns(UserWarning, match="GoodData references point at the grain of 'nation', which is empty"):
        nation = ossie_to_gooddata(model).ldm.datasets[1]
    assert nation.grain == []


def test_reference_to_a_field_outside_the_grain_warns():
    model = _keyless_target(to_columns=["name"])
    model["datasets"][1]["primary_key"] = ["nation_key"]
    with pytest.warns(UserWarning, match=r"joins on \['attr.nation.name'\]"):
        ossie_to_gooddata(model)


def test_one_to_many_from_date_instance_uses_date_target():
    model = {
        "name": "shop",
        "datasets": [
            {"name": "calendar", "fields": [_direct_field("day", dimension={"is_time": True})]},
            {"name": "orders", "fields": [_direct_field("ordered_at")]},
        ],
        "relationships": [
            {"name": "r", "from": "calendar", "to": "orders", "cardinality": "OneToMany",
             "from_columns": ["day"], "to_columns": ["ordered_at"]}
        ],
    }
    result = ossie_to_gooddata(model)
    orders, = result.ldm.datasets
    reference, = orders.references
    source, = reference.sources
    assert (source.column, source.target.type, source.target.id) == ("ordered_at", "date", "calendar")
