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

"""A malformed Ossie document is reported, not crashed on.

`to-aml` reads documents this converter did not write, so its input is a
boundary rather than a known shape. The CLI catches `ConversionError`, `OSError`
and `UnicodeDecodeError`, so anything else reaches the user as a traceback.

Two sibling reviews asked for exactly this. apache/ossie#407 found a converter
that checked `datasets` was present but not that it was a list of mappings, and
apache/ossie#297 found several direct `element["id"]` reads that raised
`KeyError` on a hand-edited document.
"""
from __future__ import annotations

import pytest

from ossie_holistics import ossie_to_aml
from ossie_holistics.errors import ConversionError

VERSION = "0.3.0.dev0"
EXPRESSION = {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "x"}]}


def document(**overrides):
    base = {"version": VERSION, "name": "m", "datasets": [{"name": "d", "source": "s"}]}
    base.update(overrides)
    return base


MALFORMED = {
    "datasets is a mapping": document(datasets={"a": {}}),
    "datasets is a string": document(datasets="nope"),
    "datasets is empty": document(datasets=[]),
    "datasets is absent": {"version": VERSION, "name": "m"},
    "a dataset is a string": document(datasets=["nope"]),
    "a dataset has no name": document(datasets=[{"source": "s"}]),
    "a dataset name is not a string": document(datasets=[{"name": 7, "source": "s"}]),
    "fields is a mapping": document(datasets=[{"name": "d", "source": "s", "fields": {}}]),
    "a field has no name": document(
        datasets=[{"name": "d", "source": "s", "fields": [{"expression": EXPRESSION}]}]
    ),
    "a metric has no name": document(metrics=[{"expression": EXPRESSION}]),
    "a metric is a string": document(metrics=["nope"]),
    "the document is a list": [],
    "the document has no name": {"version": VERSION, "datasets": [{"name": "d", "source": "s"}]},
    "an expression is a string": document(
        datasets=[{"name": "d", "source": "s", "fields": [{"name": "x", "expression": "SUM(x)"}]}]
    ),
    "a dialect entry is a string": document(
        datasets=[
            {
                "name": "d",
                "source": "s",
                "fields": [{"name": "x", "expression": {"nonportable_dialects": ["ANSI_SQL"]}}],
            }
        ]
    ),
    "sql is a number": document(
        datasets=[{"name": "d", "source": "s", "fields": [{"name": "x", "expression": {"sql": 7}}]}]
    ),
    "nonportable_dialects is a string": document(
        datasets=[
            {
                "name": "d",
                "source": "s",
                "fields": [{"name": "x", "expression": {"nonportable_dialects": "ANSI_SQL"}}],
            }
        ]
    ),
}


def joined(from_columns, to_columns):
    """Two datasets and one relationship pairing the column lists given."""
    column = {"name": "id", "expression": EXPRESSION}
    return document(
        datasets=[
            {"name": "orders", "source": "db.orders", "fields": [column]},
            {"name": "users", "source": "db.users", "fields": [column]},
        ],
        relationships=[
            {
                "name": "r",
                "from": "orders",
                "to": "users",
                "from_columns": from_columns,
                "to_columns": to_columns,
            }
        ],
    )


@pytest.mark.parametrize("payload", MALFORMED.values(), ids=list(MALFORMED))
def test_a_malformed_document_raises_conversion_error(payload):
    with pytest.raises(ConversionError):
        ossie_to_aml.convert(payload, "ANSI_SQL", data_source_name="probe")


@pytest.mark.parametrize(
    "from_columns,to_columns",
    [([], []), (["id"], []), ([], ["id"]), (["a", "b", "c"], ["a", "b"])],
    ids=["both empty", "no to_columns", "no from_columns", "unequal lengths"],
)
def test_relationship_columns_must_pair_up(from_columns, to_columns):
    """AML joins a column to a column, so the two lists have to line up.

    An unequal pair has no reading: a three-column key against two target
    columns would join on a condition nobody wrote.
    """
    with pytest.raises(ConversionError, match="from_columns"):
        ossie_to_aml.convert(
            joined(from_columns, to_columns), "ANSI_SQL", data_source_name="probe"
        )


def test_a_dataset_sharing_the_model_name_is_moved_aside():
    """Ossie keeps the two in separate namespaces and AML has one.

    A document naming both the semantic model and a dataset `orders` would
    emit `Dataset orders` beside `Model orders`, which AML rejects as a
    duplicate. The dataset is the safe side to move, since nothing references
    it by name.
    """
    payload = document(
        name="orders",
        datasets=[{"name": "orders", "source": "db.orders", "fields": [
            {"name": "id", "expression": EXPRESSION}
        ]}],
    )
    result = ossie_to_aml.convert(payload, "ANSI_SQL", data_source_name="probe")

    raised = [i for i in result.issues.issues if i.code == ossie_to_aml.ISSUE_DATASET_RENAMED]
    assert len(raised) == 1
    text = next(t for name, t in result.files if name.endswith(".dataset.aml"))
    assert "Dataset orders_dataset {" in text
    assert "Model orders {" in next(t for name, t in result.files if name.endswith("orders.model.aml"))


def test_an_expression_with_only_sql_is_rendered_from_its_sql():
    """`sql` is `OSSIE_SQL_2026`, a portable body, so it is rendered like one.

    Dropping the field instead would leave the key and the relationship naming
    it pointing at a dimension that is not there.
    """
    payload = document(
        datasets=[
            {"name": "orders", "source": "db.orders", "fields": [
                {"name": "a", "expression": EXPRESSION},
                {"name": "customer_id", "expression": EXPRESSION},
            ]},
            {"name": "customers", "source": "db.customers", "primary_key": ["customer_id"],
             "fields": [{"name": "customer_id", "expression": {"sql": "customer_id"}}]},
        ],
        relationships=[{
            "name": "r", "from": "orders", "to": "customers",
            "from_columns": ["customer_id"], "to_columns": ["customer_id"],
        }],
        metrics=[{"name": "total", "expression": {"sql": "SUM(orders.a)"}}],
    )
    result = ossie_to_aml.convert(payload, "ANSI_SQL", data_source_name="probe")

    codes = {i.code for i in result.issues.issues}
    assert ossie_to_aml.ISSUE_NO_USABLE_DIALECT not in codes
    customers = next(t for name, t in result.files if name.endswith("customers.model.aml"))
    assert "dimension customer_id" in customers
    assert "primary_key: true" in customers
    assert "measure total" in "".join(t for _, t in result.files)


def test_opaque_sql_entry_cannot_be_rendered_into_aml():
    entries = [{"dialect": "OSSIE_SQL_2026", "expression": "wrong_column"}]
    payload = document(datasets=[{"name": "orders", "source": "db.orders", "fields": [
        {"name": "amount", "expression": {"nonportable_dialects": entries}},
    ]}])
    with pytest.raises(ConversionError, match="no usable expression"):
        ossie_to_aml.convert(payload, "BIGQUERY", data_source_name="probe")

    entries.append({"dialect": "BIGQUERY", "expression": "price * 2"})
    result = ossie_to_aml.convert(payload, "BIGQUERY", data_source_name="probe")
    text = next(t for name, t in result.files if name.endswith("orders.model.aml"))
    assert "* 2" in text
    assert "wrong_column" not in text


def test_sql_wins_over_an_ossie_sql_2026_entry():
    payload = document(
        datasets=[{"name": "orders", "source": "db.orders", "fields": [{
            "name": "b",
            "expression": {
                "sql": "orders.b * 2",
                "nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "orders.b"}],
            },
        }]}],
    )
    result = ossie_to_aml.convert(payload, "ANSI_SQL", data_source_name="probe")

    text = next(t for name, t in result.files if name.endswith("orders.model.aml"))
    assert "* 2" in text


def test_an_aggregation_that_does_not_wrap_the_whole_expression_is_kept_whole():
    """`SUM(a) + SUM(b)` starts with `SUM(` and ends with `)` and is not a sum.

    Stripping the wrapper would leave `a) + SUM(b` and re-aggregating it would
    double the aggregate, so the expression is carried whole under `custom`.
    """
    payload = document(
        datasets=[{"name": "orders", "source": "db.orders", "fields": [
            {"name": "a", "expression": EXPRESSION},
            {"name": "b", "expression": EXPRESSION},
        ]}],
        metrics=[{
            "name": "total",
            "expression": {"nonportable_dialects": [
                {"dialect": "ANSI_SQL", "expression": "SUM(orders.a) + SUM(orders.b)"}
            ]},
            "nonportable_extensions": [{
                "vendor_name": "HOLISTICS",
                "data": {"_v": 1, "model": "orders", "aml_name": "total", "aggregation_type": "sum"},
            }],
        }],
    )
    result = ossie_to_aml.convert(payload, "ANSI_SQL", data_source_name="probe")

    raised = [
        i for i in result.issues.issues if i.code == ossie_to_aml.ISSUE_AGGREGATION_NOT_STRIPPED
    ]
    assert len(raised) == 1
    text = next(t for name, t in result.files if name.endswith("orders.model.aml"))
    assert "aggregation_type: 'custom'" in text
    assert "SUM({{ a }}) + SUM({{ b }})" in text


@pytest.mark.parametrize("aml_type", [None, "TableModel", "QueryModel"])
def test_structured_source_cannot_fall_back_to_the_saved_table_name(aml_type):
    payload = document()
    dataset = payload["datasets"][0]
    dataset["name"] = "orders"
    dataset["source"] = {"kind": "table", "identifier": ["shop", "new.orders"]}
    if aml_type:
        dataset["nonportable_extensions"] = [{
            "vendor_name": "HOLISTICS",
            "data": {"_v": 1, "aml_type": aml_type, "table_name": "old_orders"},
        }]
    with pytest.raises(ConversionError, match="^Dataset 'orders' requires a source string for Holistics export$"):
        ossie_to_aml.convert(payload, "ANSI_SQL", data_source_name="probe")
