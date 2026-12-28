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

"""Optional property-based checks without changing the converter dependencies.

Run from bigquery/:
    uv run --with hypothesis==6.177.3 python tests/property_graph_properties.py
"""

from copy import deepcopy
import warnings

from hypothesis import given, settings, strategies as st
import yaml

from ossie_bigquery.bigquery_to_ossie import convert_bigquery_to_ossie
from ossie_bigquery.ossie_to_bigquery import convert_ossie_to_bigquery
from ossie_bigquery.ossie_to_lookml import OssieConversionError


IDENTIFIERS = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=12
).map(lambda name: "m_" + name)
TEXT = st.text(alphabet="abcXYZ 0123'\"\\\n日本語", max_size=60)
CHECKS = settings(max_examples=300, deadline=None, derandomize=True)


def _field(name, expression=None):
    return {"name": name, "expression": {"sql": expression or "source." + name}}


def _model():
    return {
        "version": "0.3.0.dev0",
        "name": "RetailGraph",
        "datasets": [
            {
                "name": "Orders",
                "source": "retail.orders",
                "primary_key": ["id"],
                "fields": [_field("id"), _field("customer_id"), _field("amount")],
            },
            {
                "name": "Customers",
                "source": "retail.customers",
                "primary_key": ["id"],
                "fields": [_field("id")],
            },
        ],
        "relationships": [
            {
                "name": "OrderedBy",
                "from": "Orders",
                "to": "Customers",
                "from_columns": ["customer_id"],
                "to_columns": ["id"],
                "cardinality": "ManyToOne",
            }
        ],
    }


def _export(model):
    return convert_ossie_to_bigquery(yaml.safe_dump(model, allow_unicode=True))


def _import(ddl):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        return yaml.safe_load(convert_bigquery_to_ossie(ddl))


@CHECKS
@given(
    name=IDENTIFIERS,
    offset=st.integers(-10000, 10000),
    collisions=st.integers(0, 15),
    struct_input=st.booleans(),
    raw_metric_first=st.booleans(),
)
def check_input_names_and_round_trip_fixed_point(
    name, offset, collisions, struct_input, raw_metric_first
):
    model = _model()
    orders = model["datasets"][0]
    physical = (
        "source." + name + "_input.amount" if struct_input else "source.amount_usd"
    )
    orders["fields"][2] = _field("amount", physical)
    orders["fields"].extend(
        _field(name + "_input" + (f"_{index}" if index > 1 else ""))
        for index in range(1, collisions + 1)
    )
    if collisions:
        orders["fields"][3] = _field(name + "_input", f"{physical} + {offset}")
    orders["metrics"] = [
        {"name": name, "expression": {"sql": f"SUM(amount + {offset})"}}
    ]
    raw_source = "source." + name + "_input" + (".amount" if struct_input else "")
    orders["metrics"].append(
        {"name": name + "_raw", "expression": {"sql": f"SUM({raw_source})"}}
    )
    if raw_metric_first:
        orders["metrics"].reverse()
    original = deepcopy(model)
    first = _import(_export(model))
    assert {item["name"] for item in first["datasets"][0]["metrics"]} == {
        name,
        name + "_raw",
    }
    field_names = [item["name"].casefold() for item in first["datasets"][0]["fields"]]
    assert len(field_names) == len(set(field_names))
    metric = next(
        item for item in first["datasets"][0]["metrics"] if item["name"] == name
    )
    expression = metric["expression"]["nonportable_dialects"][0]["expression"]
    assert expression != f"SUM({name}_input)"
    normalized = _export(first)
    for _ in range(3):
        assert _export(_import(normalized)) == normalized
    assert model == original


@CHECKS
@given(description=TEXT, instructions=TEXT, examples=st.lists(TEXT, max_size=4))
def check_metadata_survives_repeated_round_trips(description, instructions, examples):
    model = _model()
    metadata = {
        "description": description,
        "ai_context": {"instructions": instructions, "examples": examples},
    }
    model["datasets"][0].update(deepcopy(metadata))
    model["datasets"][0]["fields"][2].update(deepcopy(metadata))
    model["relationships"][0]["ai_context"] = deepcopy(metadata["ai_context"])
    result = _import(_export(model))
    for _ in range(3):
        for entity in [result["datasets"][0], result["datasets"][0]["fields"][2]]:
            assert entity["description"] == description
            assert entity["ai_context"] == metadata["ai_context"]
        assert result["relationships"][0]["ai_context"] == metadata["ai_context"]
        result = _import(_export(result))


@CHECKS
@given(
    name=IDENTIFIERS,
    cardinality=st.sampled_from(["ManyToOne", "OneToMany"]),
    alias=st.booleans(),
)
def check_relationship_direction_survives_round_trips(name, cardinality, alias):
    model = _model()
    relationship = model["relationships"][0]
    relationship["name"] = name
    if alias:
        model["datasets"][0]["fields"][1]["name"] = "buyer_id"
        relationship["from_columns"] = ["buyer_id"]
    if cardinality == "OneToMany":
        relationship["from"], relationship["to"] = (
            relationship["to"],
            relationship["from"],
        )
        relationship["from_columns"], relationship["to_columns"] = (
            relationship["to_columns"],
            relationship["from_columns"],
        )
    relationship["cardinality"] = cardinality
    expected = (relationship["from"], relationship["to"], cardinality)
    normalized = _export(_import(_export(model)))
    for _ in range(3):
        result = _import(normalized)
        actual = result["relationships"][0]
        assert (actual["from"], actual["to"], actual["cardinality"]) == expected
        assert _export(result) == normalized


@CHECKS
@given(name=IDENTIFIERS, upper=st.booleans())
def check_graph_wide_measure_collisions_are_rejected(name, upper):
    model = _model()
    for index, dataset in enumerate(model["datasets"]):
        dataset["metrics"] = [
            {
                "name": name.upper() if index and upper else name,
                "expression": {"sql": "COUNT(*)"},
            }
        ]
    try:
        _export(model)
    except OssieConversionError as error:
        assert "unique across the graph" in str(error)
    else:
        raise AssertionError("Duplicate graph-wide measures were accepted")


@CHECKS
@given(
    name=IDENTIFIERS,
    offset=st.integers(-10000, 10000),
    dialect=st.sampled_from([None, "ANSI_SQL", "BIGQUERY"]),
)
def check_single_dataset_root_metrics_preserve_their_owner(name, offset, dialect):
    model = _model()
    sql = f"SUM(Orders.amount + {offset})"
    expression = (
        {"sql": sql}
        if dialect is None
        else {"nonportable_dialects": [{"dialect": dialect, "expression": sql}]}
    )
    model["metrics"] = [{"name": name, "expression": expression}]
    result = _import(_export(model))
    assert result["datasets"][0]["metrics"][0]["name"] == name
    assert not result["datasets"][1].get("metrics")
    assert "metrics" not in result
    normalized = _export(result)
    assert _export(_import(normalized)) == normalized


@CHECKS
@given(
    parts=st.lists(
        st.text(alphabet="abcXYZ012_- 日本語", min_size=1, max_size=12),
        min_size=1,
        max_size=3,
    )
)
def check_structured_sources_preserve_table_identity(parts):
    model = _model()
    quoted = ".".join(f"`{part}`" for part in parts)
    model["datasets"][0]["source"] = quoted
    expected = _export(model)
    model["datasets"][0]["source"] = {"kind": "table", "identifier": parts}
    original = deepcopy(model)
    assert _export(model) == expected
    result = _import(expected)
    assert result["datasets"][0]["source"] == quoted
    normalized = _export(result)
    assert _export(_import(normalized)) == normalized
    assert model == original


if __name__ == "__main__":
    for check in [
        check_input_names_and_round_trip_fixed_point,
        check_metadata_survives_repeated_round_trips,
        check_relationship_direction_survives_round_trips,
        check_graph_wide_measure_collisions_are_rejected,
        check_single_dataset_root_metrics_preserve_their_owner,
        check_structured_sources_preserve_table_identity,
    ]:
        check()
        print(f"PASS: {check.__name__} (300 generated examples)")
