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

"""One test per mapping rule of the converter, on small models."""

import copy
import re

import pytest
import yaml
from ddl import contract, names, problems

from ossie_phoenixai import ConversionError, WarningCode, convert_ossie_to_phoenixai


def field(name, sql=None, **extra):
    return {"name": name, "expression": {"sql": sql or name}, **extra}


def dataset(name, fields, source=None, **extra):
    return {"name": name, "source": source or f"db.{name}", "fields": fields, **extra}


def model(datasets, relationships=None, metrics=None, **extra):
    document = {"version": "0.3.0.dev0", "name": "m", "datasets": datasets, **extra}
    if relationships:
        document["relationships"] = relationships
    if metrics:
        document["metrics"] = metrics
    return document


def relationship(name, start, end, from_columns, to_columns, **extra):
    return {
        "name": name,
        "from": start,
        "to": end,
        "from_columns": from_columns,
        "to_columns": to_columns,
        **extra,
    }


def metric(name, sql, **extra):
    return {"name": name, "expression": {"sql": sql}, **extra}


def convert(document, **options):
    return convert_ossie_to_phoenixai(yaml.safe_dump(document), **options)


def view(result, name):
    """The statement that creates the view `name`."""
    for statement in result.sql.split(";\n\n"):
        if f".`{name}` " in statement.split("\n")[0]:
            return statement.rstrip(";\n")
    raise AssertionError(f"no view {name} in:\n{result.sql}")


def codes(result):
    return [warning.code for warning in result.warnings]


ORDERS = dataset(
    "orders",
    [field("order_id"), field("customer_id"), field("amount")],
    primary_key=["order_id"],
    metrics=[metric("revenue", "SUM(amount)")],
)
CUSTOMERS = dataset(
    "customers",
    [field("customer_id"), field("region")],
    primary_key=["customer_id"],
    metrics=[metric("customer_count", "COUNT(customer_id)")],
)
ORDERS_CUSTOMER = relationship(
    "orders_customer", "orders", "customers", ["customer_id"], ["customer_id"]
)


def two_datasets(metrics=None, **extra):
    return model(
        [copy.deepcopy(ORDERS), copy.deepcopy(CUSTOMERS)], [ORDERS_CUSTOMER], metrics, **extra
    )


# -- base views ---------------------------------------------------------------------------------


@pytest.mark.shape("conv.ddl-layout", "conv.description-format")
def test_a_dataset_is_a_base_view_with_its_fields_keys_grain_and_metrics():
    result = convert(
        model(
            [
                dataset(
                    "orders",
                    [
                        field("order_id", description="Order", label="Id"),
                        field("day", "order_day", dimension={"is_time": True}, datatype="Date"),
                    ],
                    primary_key=["order_id"],
                    description="One row per order",
                    metrics=[metric("revenue", "SUM(source.amount)", description="Revenue")],
                )
            ],
            description="Shop",
            ai_context={"synonyms": ["store"], "instructions": "Use it", "zone": {"b": 1, "a": 2}},
        )
    )
    assert result.warnings == []
    assert result.sql == (
        "CREATE SEMANTIC VIEW `default_catalog`.`ossie`.`m__orders` (\n"
        '  description: \'One row per order\\nossie.model: "m", ossie.dataset: "orders"\\n\\n'
        '[model m]\\nShop\\nossie.ai_context.instructions: "Use it"\\n'
        'ossie.ai_context.synonyms: ["store"]\\nossie.ai_context.zone: {"a":2,"b":1}\'\n'
        "  reaggregate: true\n"
        "  entities:\n"
        "    `order_id` PRIMARY\n"
        "  dimensions:\n"
        "    `day` description: 'ossie.dimension.is_time: true\\nossie.datatype: \"Date\"',\n"
        "    `order_id` description: 'Order\\nossie.label: \"Id\"'\n"
        "  metrics:\n"
        "    `revenue` description: 'Revenue'\n"
        ") AS\n"
        "grain: `order_id`\n"
        "SELECT\n"
        "  dimensions:\n"
        "    `orders`.`order_day` AS `day`,\n"
        "    `orders`.`order_id` AS `order_id`\n"
        "  metrics:\n"
        "    SUM(`orders`.`amount`) AS `revenue`\n"
        "FROM `default_catalog`.`db`.`orders` AS `orders`;\n"
    )


@pytest.mark.rule("desc.properties")
@pytest.mark.shape("conv.description-format")
def test_display_names_and_extended_metadata_are_labeled_description_lines():
    document = model(
        [
            dataset(
                "orders",
                [
                    field(
                        "order_id",
                        description="Order",
                        display_name="Order ID",
                        label="Id",
                        extended_metadata={"default_aggregation": "none", "hidden": True},
                    ),
                    field(
                        "day",
                        "order_day",
                        datatype="Date",
                        extended_metadata={
                            "default_time_granularity": "auto",
                            "group_labels": ["Time", "Calendar"],
                        },
                    ),
                ],
                primary_key=["order_id"],
                metrics=[
                    metric(
                        "refunds",
                        "SUM(source.amount)",
                        display_name="Total Refunds",
                        extended_metadata={
                            "desired_direction": "lower_is_better",
                            "group_labels": ["Revenue"],
                            "hidden": False,
                        },
                    )
                ],
            )
        ]
    )
    result = convert(document)
    assert result.warnings == []
    ddl = view(result, "m__orders")
    # A field's: display_name before label, extended_metadata in the specification's order.
    assert (
        '    `day` description: \'ossie.datatype: "Date"\\n'
        'ossie.extended_metadata.group_labels: ["Time","Calendar"]\\n'
        'ossie.extended_metadata.default_time_granularity: "auto"\',\n'
    ) in ddl
    assert (
        '    `order_id` description: \'Order\\nossie.display_name: "Order ID"\\n'
        'ossie.label: "Id"\\nossie.extended_metadata.hidden: true\\n'
        'ossie.extended_metadata.default_aggregation: "none"\'\n'
    ) in ddl
    # A metric's.
    assert (
        '    `refunds` description: \'ossie.display_name: "Total Refunds"\\n'
        'ossie.extended_metadata.group_labels: ["Revenue"]\\n'
        "ossie.extended_metadata.hidden: false\\n"
        'ossie.extended_metadata.desired_direction: "lower_is_better"\'\n'
    ) in ddl


def _members(ddl):
    """The dimension and metric lines of a statement's contract, by published name."""
    _, sections, _ = contract(ddl)
    return {
        line.split(" ")[0].strip("`"): line for line in sections["dimensions"] + sections["metrics"]
    }


@pytest.mark.rule("desc.ossie-name")
def test_a_member_published_under_another_name_has_its_ossie_name():
    # The model-scoped metric x is computed in the base view of orders, whose field x is
    # therefore prefixed there; orders and customers share customer_id and a metric revenue.
    document = two_datasets([metric("x", "SUM(orders.amount)")])
    orders, customers = document["datasets"]
    orders["fields"].append(field("x", "amount"))
    orders["fields"][1]["description"] = "Customer"
    customers["metrics"].append(metric("revenue", "COUNT(region)"))
    result = convert(document)
    base, main = _members(view(result, "m__orders")), _members(view(result, "m"))
    # Prefixed in the base view.
    assert base["orders__x"] == "`orders__x` description: 'ossie.name: \"orders.x\"'"
    # Published under the Ossie name: no line, and an existing description is kept as it is.
    assert base["x"] == "`x`" and base["revenue"] == "`revenue`"
    assert base["customer_id"] == "`customer_id` description: 'Customer'"
    # Prefixed in the main view only; the line follows the description.
    assert main["orders__customer_id"] == (
        "`orders__customer_id` description: 'Customer\\nossie.name: \"orders.customer_id\"'"
    )
    assert main["customers__customer_id"] == (
        "`customers__customer_id` description: 'ossie.name: \"customers.customer_id\"'"
    )
    assert main["orders__x"] == "`orders__x` description: 'ossie.name: \"orders.x\"'"
    assert main["orders__revenue"] == (
        "`orders__revenue` description: 'ossie.name: \"orders.revenue\"'"
    )
    assert main["customers__revenue"] == (
        "`customers__revenue` description: 'ossie.name: \"customers.revenue\"'"
    )
    assert main["x"] == "`x`" and main["region"] == "`region`"


@pytest.mark.rule("desc.ossie-name")
def test_a_suffixed_member_has_its_ossie_name_and_the_model_metric_keeps_its_name():
    # A model-scoped and a dataset-scoped metric `revenue` computed in the same base view: the
    # model-scoped one keeps the name, the dataset-scoped one is suffixed there.
    result = convert(two_datasets([metric("revenue", "SUM(orders.amount)")]))
    base, main = _members(view(result, "m__orders")), _members(view(result, "m"))
    assert base["revenue__2"] == "`revenue__2` description: 'ossie.name: \"orders.revenue\"'"
    assert base["revenue"] == "`revenue`"
    assert main["orders__revenue"] == (
        "`orders__revenue` description: 'ossie.name: \"orders.revenue\"'"
    )
    assert main["revenue"] == "`revenue`"


@pytest.mark.rule("det.options")
def test_catalog_and_database_name_the_views():
    result = convert(model([copy.deepcopy(ORDERS)]), catalog="cat", database="base")
    assert result.sql.startswith("CREATE SEMANTIC VIEW `cat`.`base`.`m__orders` (")


@pytest.mark.rule("desc.escaping")
def test_markers_and_literals_are_escaped_as_the_server_reads_them():
    document = model(
        [dataset("o", [field("id", description="it's a\\b\nc\t\x1a")], primary_key=["id"])]
    )
    document["name"] = "mé"
    ddl = view(convert(document), "mé__o")
    assert 'description: \'ossie.model: "mé", ossie.dataset: "o"\'' in ddl
    assert "`id` description: 'it\\'s a\\\\b\\nc\\t\\Z'" in ddl


@pytest.mark.rule("M1", "keys.keyless")
def test_a_dataset_without_a_key_takes_all_its_fields_as_grain_and_one_unique_entity():
    ddl = view(convert(model([dataset("t", [field("b"), field("a")])])), "m__t")
    assert "    [`a`, `b`] UNIQUE\n" in ddl
    assert "grain: [`a`, `b`]" in ddl


@pytest.mark.rule("M1", "keys.rows-not-deduplicated")
def test_a_base_view_aggregates_every_source_row_even_without_a_key():
    # Identical source rows share the identity of a keyless dataset (all its fields), so they
    # are one view row; its metrics must still read each of them, as Ossie counts each one.
    document = model(
        [
            dataset(
                "t",
                [field("a"), field("amount")],
                metrics=[metric("total", "SUM(amount)"), metric("n", "COUNT(*)")],
            )
        ]
    )
    ddl = view(convert(document), "m__t")
    _, sections, grain = contract(ddl)
    assert sections["entities"] == ["[`a`, `amount`] UNIQUE"] and names(grain) == ["a", "amount"]
    definition = ddl.split("\n) AS\n", 1)[1]
    assert "SUM(`t`.`amount`) AS `total`" in definition and "COUNT(*) AS `n`" in definition
    # The metrics read the source itself: no DISTINCT and no subquery removes repeated rows.
    assert definition.endswith("FROM `default_catalog`.`db`.`t` AS `t`")
    assert "DISTINCT" not in definition and definition.count("SELECT") == 1


@pytest.mark.rule("M1", "keys.unique", "keys.grain-choice")
def test_without_a_primary_key_the_grain_is_the_unique_key_of_fewest_fields():
    ddl = view(
        convert(
            model(
                [
                    dataset(
                        "t",
                        [field("a"), field("b"), field("c")],
                        unique_keys=[["a", "b"], ["c"], ["b", "a"]],
                    )
                ]
            )
        ),
        "m__t",
    )
    # [b, a] repeats [a, b]: it is declared once.
    assert "    [`a`, `b`] UNIQUE,\n    `c` UNIQUE\n  dimensions" in ddl
    assert "grain: `c`" in ddl


@pytest.mark.rule("M1", "keys.primary", "keys.unique")
def test_a_unique_key_with_the_primary_keys_fields_is_declared_once_as_primary():
    document = model(
        [dataset("t", [field("a"), field("b")], primary_key=["a"], unique_keys=[["a"], ["b"]])]
    )
    _, sections, grain = contract(view(convert(document), "m__t"))
    assert sections["entities"] == ["`a` PRIMARY", "`b` UNIQUE"]
    assert grain == "`a`"


@pytest.mark.rule("keys.grain-choice", "conv.public-names")
def test_unique_keys_of_as_many_fields_are_ordered_by_field_name_for_the_grain():
    document = model([dataset("t", [field("a"), field("b")], unique_keys=[["b"], ["a"]])])
    assert "grain: `a`" in view(convert(document), "m__t")
    # A metric `a` of the view renames the field `a` to `t__a` there; the grain is still the
    # key on field `a`.
    document["metrics"] = [metric("a", "COUNT(t.b)")]
    assert "grain: `t__a`" in view(convert(document), "m__t")


@pytest.mark.rule("keys.dropped", "deps.left-out")
def test_a_key_on_a_field_that_is_left_out_is_dropped():
    result = convert(
        model([dataset("t", [field("a", "TRY_CAST(x AS INT)"), field("b")], primary_key=["a"])])
    )
    assert codes(result) == [
        WarningCode.NOT_TRANSLATED,
        WarningCode.KEY_DROPPED,
        WarningCode.KEY_DROPPED,
    ]
    assert "grain: `b`" in view(result, "m__t")


@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        pytest.param(
            {"sql": "ROW_NUMBER() OVER (ORDER BY b)"},
            "aggregate or window function",
            marks=pytest.mark.rule("fields.row-level"),
        ),
        # The validator rejects a qualified reference in an OSSIE_SQL_2026 field expression, but
        # it does not read a STARROCKS entry, which the converter prefers.
        pytest.param(
            {"sql": "b", "nonportable_dialects": [{"dialect": "STARROCKS", "expression": "u.b"}]},
            "'u.b' is not a column of the dataset's source",
            marks=pytest.mark.rule("fields.own-source"),
        ),
    ],
)
def test_a_field_that_aggregates_or_reads_another_dataset_is_left_out(expression, reason):
    a = {"name": "a", "expression": expression}
    result = convert(model([dataset("t", [a, field("b")]), dataset("u", [field("b")])]))
    assert codes(result) == [WarningCode.UNSUPPORTED_REFERENCE]
    assert reason in result.warnings[0].message
    assert "`a`" not in view(result, "m__t")


# -- relationships and the main view ------------------------------------------------------------


@pytest.mark.rule(
    "M3",
    "rel.foreign-reference",
    "main.component",
    "combine.references",
    "conv.public-names",
    "conv.statement-order",
)
def test_a_component_of_several_datasets_has_a_main_view_over_full_outer_semantic_joins():
    result = convert(
        two_datasets(
            [metric("revenue_per_customer", "AGG(orders.revenue) / AGG(customers.customer_count)")]
        )
    )
    assert result.warnings == []
    orders = view(result, "m__orders")
    assert (
        "    `customer_id` FOREIGN REFERENCES "
        "`default_catalog`.`ossie`.`m__customers`.[`customer_id`]\n"
    ) in orders
    main = view(result, "m")
    assert 'ossie.model: "m", ossie.component: ["customers","orders"]' in main
    assert main.endswith(
        "FROM `default_catalog`.`ossie`.`m__customers` AS `customers`\n"
        "FULL OUTER JOIN `default_catalog`.`ossie`.`m__orders` AS `orders` WITH SEMANTIC ON "
        "`orders`.`customer_id` = `customers`.`customer_id`"
    )
    # Both datasets have a customer_id field: each is published as <dataset>__<field>.
    assert "`customers`.`customer_id` AS `customers__customer_id`" in main
    assert "`orders`.`customer_id` AS `orders__customer_id`" in main
    assert "`revenue` / `customer_count` AS `revenue_per_customer`" in main
    # The view a FOREIGN REFERENCES entity names is created first.
    assert result.sql.index("`m__customers` (") < result.sql.index("`m__orders` (")


@pytest.mark.rule("main.component", "conv.view-names")
def test_a_component_of_one_dataset_has_no_main_view_and_does_not_rename_it():
    document = model(
        [copy.deepcopy(ORDERS), copy.deepcopy(CUSTOMERS), dataset("z", [field("a"), field("b")])],
        [ORDERS_CUSTOMER],
    )
    result = convert(document)
    # z is a component of its own; it has no main view, and the one main view keeps the
    # model's name, as without z.
    main = view(result, "m")
    assert "AS `customers`\nFULL OUTER JOIN" in main and "AS `orders` WITH SEMANTIC" in main
    assert "`z`" not in main
    assert "`m__z` (" in result.sql
    assert "__component__" not in result.sql


@pytest.mark.rule("main.component", "conv.view-names")
def test_several_components_of_several_datasets_have_one_main_view_each():
    document = model(
        [
            copy.deepcopy(ORDERS),
            copy.deepcopy(CUSTOMERS),
            dataset("events", [field("eid"), field("a")], primary_key=["eid"]),
            dataset("sessions", [field("sid"), field("eid")], primary_key=["sid"]),
        ],
        [ORDERS_CUSTOMER, relationship("session_event", "sessions", "events", ["eid"], ["eid"])],
    )
    result = convert(document)
    first = view(result, "m__component__customers")
    assert "AS `customers`\nFULL OUTER JOIN" in first and "AS `orders` WITH SEMANTIC" in first
    assert "`events`" not in first
    second = view(result, "m__component__events")
    assert "AS `events`\nFULL OUTER JOIN" in second and "AS `sessions` WITH SEMANTIC" in second
    assert "`ossie`.`m` (" not in result.sql


@pytest.mark.shape("conv.description-format")
def test_a_main_view_description_says_where_its_results_differ_from_layer_3():
    note = (
        "Unlike Ossie Layer 3, this view also returns groups that no row of a metric\\'s "
        "dataset reaches, with that metric NULL (0 for a count); the other groups have the "
        "same values."
    )
    result = convert(two_datasets(description="Orders and customers"))
    # After the model's own description, before the markers; base views do not have it.
    assert (
        f"  description: 'Orders and customers\\n{note}\\n"
        'ossie.model: "m", ossie.component: ["customers","orders"]'
    ) in view(result, "m")
    assert "Layer 3" not in view(result, "m__orders")
    assert "Layer 3" not in view(result, "m__customers")
    result = convert(two_datasets())
    assert f"  description: '{note}\\nossie.model: " in view(result, "m")


@pytest.mark.rule("rel.cardinality")
def test_one_to_many_puts_the_foreign_key_on_the_to_side():
    document = model(
        [copy.deepcopy(CUSTOMERS), copy.deepcopy(ORDERS)],
        [
            relationship(
                "customer_orders",
                "customers",
                "orders",
                ["customer_id"],
                ["customer_id"],
                cardinality="OneToMany",
            )
        ],
    )
    result = convert(document)
    assert "FOREIGN REFERENCES `default_catalog`.`ossie`.`m__customers`.[`customer_id`]" in view(
        result, "m__orders"
    )
    # The JOIN condition keeps the document's direction.
    assert "ON `customers`.`customer_id` = `orders`.`customer_id`" in view(result, "m")


@pytest.mark.parametrize(
    ("b_keys", "many", "one"),
    [
        # b.id is a key of b: a (the from side) references b.
        ({"primary_key": ["id"]}, "m__a", "m__b"),
        # b.id is no key of b, a.id is a's primary key: b references a.
        ({"unique_keys": [["code"]]}, "m__b", "m__a"),
    ],
)
@pytest.mark.rule("rel.cardinality")
def test_one_to_one_references_the_to_side_or_else_the_from_side(b_keys, many, one):
    document = model(
        [
            dataset("a", [field("id"), field("b_id")], primary_key=["id"]),
            dataset("b", [field("id"), field("code")], **b_keys),
        ],
        [relationship("ab", "a", "b", ["id"], ["id"], cardinality="OneToOne")],
    )
    result = convert(document)
    assert result.warnings == []
    reference = f"`id` FOREIGN REFERENCES `default_catalog`.`ossie`.`{one}`.[`id`]"
    assert reference in view(result, many)
    assert "FOREIGN" not in view(result, one)


@pytest.mark.rule("rel.target-key")
def test_a_relationship_whose_target_is_not_a_declared_key_is_left_out():
    document = two_datasets()
    document["datasets"][1]["primary_key"] = ["region"]
    result = convert(document)
    assert codes(result) == [WarningCode.RELATIONSHIP_OMITTED]
    assert "FOREIGN" not in result.sql
    assert "`m__orders` (" in result.sql and "`m__customers` (" in result.sql


def composite_reference(from_columns, to_columns):
    """orders references the key [tenant, customer] of customers by the columns given."""
    return model(
        [
            dataset(
                "orders",
                [field("order_id"), field("tenant"), field("customer"), field("other")],
                primary_key=["order_id"],
            ),
            dataset(
                "customers",
                [field("tenant"), field("customer"), field("name")],
                primary_key=["tenant", "customer"],
            ),
        ],
        [relationship("r", "orders", "customers", from_columns, to_columns)],
    )


@pytest.mark.rule("rel.foreign-reference", "rel.target-key")
def test_a_relationship_is_written_in_the_order_of_the_key_it_references():
    # The relationship names the key's fields in another order; FOREIGN REFERENCES must name
    # the key as it is declared, with the referencing fields in the same order.
    result = convert(composite_reference(["customer", "tenant"], ["customer", "tenant"]))
    assert result.warnings == []
    assert (
        "[`tenant`, `customer`] FOREIGN REFERENCES "
        "`default_catalog`.`ossie`.`m__customers`.[`tenant`, `customer`]"
    ) in view(result, "m__orders")
    assert (
        "ON `orders`.`tenant` = `customers`.`tenant` AND `orders`.`customer` = "
        "`customers`.`customer`"
    ) in view(result, "m")
    assert problems(result.sql) == []


@pytest.mark.rule("rel.target-key")
def test_a_relationship_that_names_a_field_twice_is_left_out():
    # tenant = customer and other = customer: the referenced fields cover no key field by field.
    result = convert(composite_reference(["tenant", "other"], ["customer", "customer"]))
    assert codes(result) == [WarningCode.RELATIONSHIP_OMITTED]
    assert "names a field twice" in result.warnings[0].message
    assert "FOREIGN" not in result.sql and problems(result.sql) == []
    result = convert(composite_reference(["tenant", "tenant"], ["tenant", "customer"]))
    assert codes(result) == [WarningCode.RELATIONSHIP_OMITTED]


@pytest.mark.rule("rel.target-key")
def test_a_relationship_to_a_dataset_without_a_key_is_left_out():
    document = two_datasets()
    del document["datasets"][1]["primary_key"]
    result = convert(document)
    assert codes(result) == [WarningCode.RELATIONSHIP_OMITTED]
    assert "FOREIGN" not in result.sql and "JOIN" not in result.sql


@pytest.mark.rule("rel.tree")
def test_a_relationship_that_closes_a_cycle_is_left_out():
    document = two_datasets()
    document["relationships"].append(
        relationship("z_again", "orders", "customers", ["customer_id"], ["customer_id"])
    )
    result = convert(document)
    assert codes(result) == [WarningCode.RELATIONSHIP_OMITTED]
    assert "'z_again'" in result.warnings[0].message


@pytest.mark.rule("M3", "rel.tree")
def test_a_relationship_that_closes_a_cycle_of_three_datasets_is_left_out():
    document = model(
        [
            dataset("a", [field("id"), field("b_id")], primary_key=["id"]),
            dataset("b", [field("id"), field("c_id")], primary_key=["id"]),
            dataset("c", [field("id"), field("a_id")], primary_key=["id"]),
        ],
        [
            relationship("r1", "a", "b", ["b_id"], ["id"]),
            relationship("r2", "b", "c", ["c_id"], ["id"]),
            relationship("r3", "c", "a", ["a_id"], ["id"]),
        ],
    )
    result = convert(document)
    assert codes(result) == [WarningCode.RELATIONSHIP_OMITTED]
    assert "'r3'" in result.warnings[0].message
    assert "FOREIGN" not in view(result, "m__c")
    assert result.sql.count("FULL OUTER JOIN") == 2


@pytest.mark.rule("rel.tree")
def test_a_relationship_of_a_dataset_to_itself_is_left_out():
    document = model(
        [dataset("e", [field("id"), field("boss_id")], primary_key=["id"])],
        [relationship("boss", "e", "e", ["boss_id"], ["id"])],
    )
    result = convert(document)
    assert codes(result) == [WarningCode.RELATIONSHIP_OMITTED]
    assert "FOREIGN" not in result.sql


@pytest.mark.rule("rel.foreign-reference", "base.fields")
def test_a_relationship_on_a_field_expression_joins_on_its_dimension():
    document = model(
        [
            dataset("a", [field("id"), field("b_key", "UPPER(b_code)")], primary_key=["id"]),
            dataset("b", [field("code")], primary_key=["code"]),
        ],
        [relationship("ab", "a", "b", ["b_key"], ["code"])],
    )
    result = convert(document)
    assert codes(result) == []
    # The base view computes the expression as a dimension; the entity and the JOIN name it.
    base = view(result, "m__a")
    assert "UPPER(`a`.`b_code`) AS `b_key`" in base
    assert "`b_key` FOREIGN REFERENCES `default_catalog`.`ossie`.`m__b`.[`code`]" in base
    assert "WITH SEMANTIC ON `a`.`b_key` = `b`.`code`" in view(result, "m")


@pytest.mark.rule("M1", "base.own-source", "agg.home-base-view")
def test_a_base_view_reads_only_its_own_source():
    # Every component reads one dataset (Layer 3, Section 5.2), so no base view joins another.
    document = two_datasets([metric("ratio", "SUM(orders.amount) / COUNT(customers.region)")])
    result = convert(document)
    for name, source in (("orders", "`db`.`orders`"), ("customers", "`db`.`customers`")):
        ddl = view(result, f"m__{name}")
        assert "JOIN" not in ddl
        assert ddl.endswith(f"FROM `default_catalog`.{source} AS `{name}`")


# -- metrics --------------------------------------------------------------------------------------


@pytest.mark.rule("M4", "agg.home-base-view", "combine.placement")
def test_a_metric_whose_aggregates_belong_to_one_dataset_is_whole_in_its_base_view():
    result = convert(two_datasets([metric("big_orders", "COUNT(orders.order_id) / 2")]))
    assert "COUNT(`orders`.`order_id`) / 2 AS `big_orders`" in view(result, "m__orders")
    assert "`orders`.`big_orders` AS `big_orders`" in view(result, "m")


@pytest.mark.rule("M2", "M4", "agg.home-base-view", "combine.placement", "conv.helper-names")
def test_a_metric_that_combines_datasets_has_helper_aggregates():
    result = convert(
        two_datasets([metric("ratio", "SUM(orders.amount) / COUNT(DISTINCT customers.region)")])
    )
    assert (
        "`ratio__part1` description: 'Ossie helper: aggregate 1 of metric \\'ratio\\', "
        "SUM(orders.amount)'"
    ) in view(result, "m__orders")
    assert "COUNT(DISTINCT `customers`.`region`) AS `ratio__part2`" in view(result, "m__customers")
    assert "`orders`.`ratio__part1` / `customers`.`ratio__part2` AS `ratio`" in view(result, "m")


@pytest.mark.rule("M3", "main.identity")
def test_a_main_view_row_is_one_combination_of_all_its_dimensions():
    result = convert(
        two_datasets([metric("ratio", "AGG(orders.revenue) / COUNT(customers.region)")])
    )
    _, sections, grain = contract(view(result, "m"))
    dimensions = [line.split(" ")[0] for line in sections["dimensions"]]
    assert len(dimensions) == 5
    (entity,) = sections["entities"]
    assert entity.endswith(" UNIQUE")
    assert names(entity) == names(grain) == [d.strip("`") for d in dimensions]


@pytest.mark.rule("M5", "views.reaggregate", "views.no-contract-types")
def test_every_view_reaggregates_and_its_contract_has_no_types():
    document = two_datasets([metric("ratio", "SUM(orders.amount) / COUNT(customers.region)")])
    document["datasets"][0]["fields"][2]["datatype"] = "Decimal"
    result = convert(document)
    statements = [s for s in result.sql.split(";\n\n") if "SEMANTIC VIEW" in s]
    assert len(statements) == 3
    for statement in statements:
        items, sections, _ = contract(statement.rstrip(";\n"))
        assert items["reaggregate"] == "true"
        for line in sections["dimensions"] + sections["metrics"]:
            # A name, then at most a description: no type.
            assert re.fullmatch(r"`[^`]+`( description: '.*')?", line), line


@pytest.mark.rule("combine.order")
def test_a_metric_is_listed_after_the_metrics_it_reads():
    document = model(
        [copy.deepcopy(ORDERS)], metrics=[metric("a_ratio", "AGG(orders.revenue) / AGG(orders.n)")]
    )
    document["datasets"][0]["metrics"].append(metric("n", "COUNT(order_id)"))
    _, sections, _ = contract(view(convert(document), "m__orders"))
    assert sections["metrics"] == ["`n`", "`revenue`", "`a_ratio`"]


@pytest.mark.rule(
    "M4", "agg.dataset-scoped", "combine.placement", "combine.window-dimensions", "combine.window"
)
def test_a_window_metric_of_a_component_of_several_datasets_is_only_in_its_base_view():
    # In the main view, the FULL OUTER JOIN adds a group for a customer without orders, whose
    # SUM(amount) is NULL; RANK() ... DESC NULLS FIRST would rank it first and shift the rank
    # of every real group. So the window is computed over the rows of orders alone.
    document = two_datasets()
    document["datasets"][0]["metrics"].append(
        metric("rank", "RANK() OVER (PARTITION BY customer_id ORDER BY SUM(amount) DESC)")
    )
    result = convert(document)
    assert [(w.code, w.path) for w in result.warnings] == [
        (WarningCode.WINDOW_NOT_IN_MAIN_VIEW, "datasets[0].metrics[1]")
    ]
    assert "grouped only by the fields of 'orders'" in result.warnings[0].message
    assert (
        "RANK() OVER (PARTITION BY `customer_id` ORDER BY SUM(`orders`.`amount`) DESC "
        "NULLS FIRST) AS `rank`"
    ) in view(result, "m__orders")
    main = view(result, "m")
    assert "`rank`" not in main and "__part" not in result.sql
    assert problems(result.sql) == []


@pytest.mark.rule("combine.window")
def test_a_model_scoped_metric_that_reads_a_window_metric_stays_with_it_or_is_left_out():
    document = two_datasets(
        [
            # Reads the window and an aggregate of its dataset only: computed where they are.
            metric("share", "AGG(orders.running) / AGG(orders.revenue)"),
            # Also reads customers: no view computes both, so it is left out.
            metric("per_customer", "AGG(orders.running) / AGG(customers.customer_count)"),
        ]
    )
    document["datasets"][0]["metrics"].append(
        metric("running", "SUM(SUM(amount)) OVER (ORDER BY order_id)")
    )
    result = convert(document)
    assert [(w.code, w.path) for w in result.warnings] == [
        (WarningCode.WINDOW_NOT_IN_MAIN_VIEW, "datasets[0].metrics[1]"),
        (WarningCode.UNSUPPORTED_METRIC, "metrics[1]"),
        (WarningCode.WINDOW_NOT_IN_MAIN_VIEW, "metrics[0]"),
    ]
    assert "reads a window metric" in result.warnings[1].message
    orders = view(result, "m__orders")
    assert "`running` / `revenue` AS `share`" in orders
    main = view(result, "m")
    assert "`share`" not in main and "`running`" not in main and "`revenue`" in main
    assert "per_customer" not in result.sql
    assert problems(result.sql) == []


# Layer 3 (wide_table_semantics.md, Section 5.2) rejects a query that names a model-scoped
# metric of these shapes, so the converter leaves them out.
@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("SUM(orders.amount) OVER (ORDER BY orders.order_id)", "E_DEFERRED_WINDOWED_METRIC"),
        ("RANK() OVER (ORDER BY SUM(orders.amount))", "E_DEFERRED_WINDOWED_METRIC"),
        (
            "SUM(AGG(orders.revenue)) OVER (PARTITION BY customers.region)",
            "E_DEFERRED_WINDOWED_METRIC",
        ),
        ("SUM(orders.amount * customers.customer_id)", "E_AMBIGUOUS_MEASURE_GRAIN"),
        (
            "SUM(orders.amount) FILTER (WHERE customers.region = 'west')",
            "E_AMBIGUOUS_MEASURE_GRAIN",
        ),
        ("COUNT(*)", "E_AMBIGUOUS_MEASURE_GRAIN"),
        ("COUNT(*) FILTER (WHERE orders.amount > 1)", "E_AMBIGUOUS_MEASURE_GRAIN"),
        ("SUM(orders.amount) * orders.amount", "E_UNAGGREGATED_FINER_GRAIN_REFERENCE"),
    ],
)
@pytest.mark.rule("M2", "agg.layer3-rejected")
def test_a_model_scoped_metric_that_layer_3_rejects_is_left_out(sql, error):
    result = convert(two_datasets([metric("x", sql), metric("y", "AGG(orders.revenue) * 2")]))
    assert [(w.code, w.path) for w in result.warnings] == [
        (WarningCode.METRIC_UNDEFINED_BY_SPEC, "metrics[0]")
    ]
    assert error in result.warnings[0].message
    assert "wide_table_semantics.md Section 5.2" in result.warnings[0].message
    assert "`x`" not in result.sql and "`y`" in result.sql


@pytest.mark.rule("agg.layer3-rejected")
def test_count_star_is_left_out_of_a_model_scoped_metric_even_in_a_model_of_one_dataset():
    result = convert(model([copy.deepcopy(ORDERS)], metrics=[metric("n", "COUNT(*)")]))
    assert codes(result) == [WarningCode.METRIC_UNDEFINED_BY_SPEC]


@pytest.mark.rule("M2", "agg.home-base-view")
def test_a_filter_on_the_arguments_dataset_is_kept():
    result = convert(
        two_datasets([metric("x", "SUM(orders.amount) FILTER (WHERE orders.amount > 1)")])
    )
    assert codes(result) == []
    assert "SUM(`orders`.`amount`) FILTER(WHERE `orders`.`amount` > 1) AS `x`" in view(
        result, "m__orders"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "RANK() OVER (ORDER BY SUM(amount))",
        "COUNT(*)",
        "COUNT(*) FILTER (WHERE amount > 1)",
        "SUM(amount) / NULLIF(COUNT(*), 0)",
    ],
)
@pytest.mark.rule("agg.dataset-scoped", "combine.references")
def test_a_dataset_scoped_metric_of_the_same_shapes_is_kept(sql):
    # A dataset-scoped metric is one component of its dataset, and a model-scoped metric
    # may read it through AGG.
    document = two_datasets([metric("y", "AGG(orders.x) / AGG(customers.customer_count)")])
    document["datasets"][0]["metrics"].append(metric("x", sql))
    result = convert(document)
    if "OVER" in sql:
        # A window metric is computed in its base view only (combine.window).
        assert codes(result) == [
            WarningCode.WINDOW_NOT_IN_MAIN_VIEW,
            WarningCode.UNSUPPORTED_METRIC,
        ]
        assert "AS `x`" in view(result, "m__orders") and "`y`" not in result.sql
        return
    assert codes(result) == []
    assert "`x`" in view(result, "m")
    assert "`x` / `customer_count` AS `y`" in view(result, "m")


@pytest.mark.rule("agg.source-measure")
def test_agg_of_a_source_measure_reads_it_as_a_source_metric():
    document = model(
        [
            dataset(
                "o",
                [field("id")],
                source="cat.db.order_metrics",
                primary_key=["id"],
                metrics=[metric("revenue_per_order", "AGG(source.revenue) / COUNT(DISTINCT id)")],
            )
        ]
    )
    assert "`o`.`revenue` / COUNT(DISTINCT `o`.`id`) AS `revenue_per_order`" in view(
        convert(document), "m__o"
    )


@pytest.mark.rule("conv.public-names")
def test_dataset_metrics_of_the_same_name_are_published_with_their_dataset_name():
    document = two_datasets()
    document["datasets"][1]["metrics"].append(metric("revenue", "COUNT(region)"))
    main = view(convert(document), "m")
    assert "`orders`.`revenue` AS `orders__revenue`" in main
    assert "`customers`.`revenue` AS `customers__revenue`" in main


@pytest.mark.rule("conv.public-names")
def test_a_field_named_like_a_metric_of_its_view_is_renamed():
    document = model(
        [dataset("t", [field("total"), field("id")], primary_key=["id"])],
        metrics=[metric("total", "SUM(t.total)")],
    )
    ddl = view(convert(document), "m__t")
    assert "`t`.`total` AS `t__total`" in ddl
    assert "SUM(`t`.`total`) AS `total`" in ddl


@pytest.mark.rule("metric.one-component")
def test_a_metric_across_components_is_left_out():
    document = model(
        [copy.deepcopy(ORDERS), dataset("z", [field("a")])],
        metrics=[metric("x", "SUM(orders.amount) / COUNT(z.a)")],
    )
    result = convert(document)
    assert codes(result) == [WarningCode.UNSUPPORTED_METRIC]
    assert "different relationship components" in result.warnings[0].message


@pytest.mark.rule("deps.left-out")
def test_an_untranslatable_metric_is_left_out_and_so_are_its_dependents():
    document = two_datasets([metric("both", "AGG(orders.median) + AGG(customers.customer_count)")])
    document["datasets"][0]["metrics"].append(metric("median", "MEDIAN(amount)"))
    result = convert(document)
    assert codes(result) == [WarningCode.NOT_TRANSLATED, WarningCode.DEPENDENCY_OMITTED]
    assert "`both`" not in result.sql and "`median`" not in result.sql
    assert "`revenue`" in result.sql


@pytest.mark.rule("deps.left-out")
def test_a_metric_that_reads_a_left_out_field_is_left_out():
    document = two_datasets([metric("x", "SUM(orders.bad)")])
    document["datasets"][0]["fields"].append(field("bad", "TRY_CAST(a AS INT)"))
    result = convert(document)
    assert codes(result) == [WarningCode.NOT_TRANSLATED, WarningCode.DEPENDENCY_OMITTED]
    assert "`x`" not in result.sql and "`bad`" not in result.sql
    assert "`revenue`" in result.sql and "`amount`" in result.sql


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SUM(SUM(orders.amount))", "nests aggregate"),
        ("orders.amount", "outside any aggregate"),
        ("SUM(orders.nope)", "is not a field"),
        ("SUM(nope.amount)", "names no dataset"),
    ],
)
@pytest.mark.rule("agg.unplaceable")
def test_a_metric_that_cannot_be_placed_is_left_out(sql, reason):
    result = convert(two_datasets([metric("x", sql), metric("y", "AGG(orders.revenue) * 2")]))
    assert len(result.warnings) == 1 and reason in result.warnings[0].message
    assert result.warnings[0].path == "metrics[0]"
    assert "`x`" not in result.sql and "`y`" in result.sql


@pytest.mark.rule("agg.unplaceable")
def test_a_metric_that_nests_a_window_is_left_out():
    document = two_datasets()
    document["datasets"][0]["metrics"].append(
        metric("w", "RANK() OVER (ORDER BY ROW_NUMBER() OVER (ORDER BY SUM(amount)))")
    )
    result = convert(document)
    assert codes(result) == [WarningCode.UNSUPPORTED_METRIC]
    assert "nests a window" in result.warnings[0].message
    assert "`w`" not in result.sql and "`revenue`" in result.sql


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(amount) - LAG(amount) OVER (ORDER BY order_id)",
        "SUM(amount) OVER (ORDER BY order_id)",
        "LAG(order_id, 1) OVER (ORDER BY order_id)",
    ],
)
@pytest.mark.rule("agg.unplaceable", "combine.window-dimensions")
def test_a_window_function_that_reads_a_field_outside_an_aggregate_is_left_out(sql):
    # A window runs over aggregated rows: its function reads aggregates and metrics, and
    # fields only in PARTITION BY and ORDER BY, where they are the view's dimensions.
    document = model([copy.deepcopy(ORDERS)])
    document["datasets"][0]["metrics"].append(metric("w", sql))
    document["datasets"][0]["metrics"].append(
        metric("kept", "LAG(SUM(amount), 1) OVER (PARTITION BY customer_id ORDER BY order_id)")
    )
    result = convert(document)
    assert [(w.code, w.path) for w in result.warnings] == [
        (WarningCode.UNSUPPORTED_REFERENCE, "datasets[0].metrics[1]")
    ]
    assert "in the arguments of a window function" in result.warnings[0].message
    assert "AS `w`" not in result.sql and "AS `kept`" in result.sql


@pytest.mark.rule("combine.window-dimensions")
def test_a_window_over_a_source_column_is_left_out():
    document = model(
        [
            dataset(
                "t",
                [field("id")],
                primary_key=["id"],
                metrics=[
                    metric("x", "SUM(COUNT(*)) OVER (ORDER BY source.day)"),
                    metric("n", "COUNT(*)"),
                ],
            )
        ]
    )
    result = convert(document)
    assert codes(result) == [WarningCode.UNSUPPORTED_REFERENCE]
    assert "`x`" not in result.sql and "COUNT(*) AS `n`" in result.sql


# -- expressions, sources, extensions -------------------------------------------------------------


@pytest.mark.rule("expr.source-order", "expr.starrocks-verbatim")
def test_a_starrocks_expression_is_preferred_and_kept_as_written():
    document = model(
        [
            dataset(
                "t",
                [
                    {
                        "name": "day",
                        "expression": {
                            "sql": "CAST(ts AS DATE)",
                            "nonportable_dialects": [
                                {"dialect": "STARROCKS", "expression": "to_date(ts)"}
                            ],
                        },
                    }
                ],
            )
        ]
    )
    assert "to_date(`t`.`ts`) AS `day`" in view(convert(document), "m__t")


@pytest.mark.rule("expr.starrocks-verbatim")
def test_an_unreadable_starrocks_expression_falls_back_to_the_portable_one():
    document = model(
        [
            dataset(
                "t",
                [
                    {
                        "name": "day",
                        "expression": {
                            "sql": "CAST(ts AS DATE)",
                            "nonportable_dialects": [{"dialect": "STARROCKS", "expression": "("}],
                        },
                    }
                ],
            )
        ]
    )
    result = convert(document)
    assert codes(result) == [WarningCode.NOT_TRANSLATED]
    assert "CAST(`t`.`ts` AS DATE) AS `day`" in result.sql


def starrocks_metric(name, starrocks, portable=None):
    expression = {"nonportable_dialects": [{"dialect": "STARROCKS", "expression": starrocks}]}
    if portable is not None:
        expression["sql"] = portable
    return {"name": name, "expression": expression}


# sqlglot builds these calls without a position in the text, so the converter could not
# splice the metric's aggregates or quote them in a description.
@pytest.mark.parametrize(
    "starrocks",
    [
        "max_by(orders.amount, orders.order_id) / count(customers.region)",
        "string_agg(orders.order_id, ',') / count(customers.region)",
        "group_concat(orders.order_id SEPARATOR ',') + count(customers.region)",
    ],
)
@pytest.mark.rule("expr.starrocks-verbatim")
def test_a_starrocks_expression_whose_aggregates_cannot_be_located_falls_back(starrocks):
    portable = "SUM(orders.amount) / COUNT(customers.region)"
    result = convert(two_datasets([starrocks_metric("x", starrocks, portable)]))
    assert codes(result) == [WarningCode.NOT_TRANSLATED]
    assert "cannot locate" in result.warnings[0].message
    assert "`orders`.`x__part1` / `customers`.`x__part2` AS `x`" in view(result, "m")
    # Without a portable form, the metric is left out; nothing else is.
    result = convert(two_datasets([starrocks_metric("x", starrocks)]))
    assert codes(result) == [WarningCode.NOT_TRANSLATED, WarningCode.NO_EXPRESSION]
    assert "`x`" not in result.sql and "`revenue`" in result.sql


@pytest.mark.rule("expr.source-order")
def test_an_expression_only_in_another_dialect_is_left_out():
    document = model(
        [
            dataset(
                "t",
                [
                    field("a"),
                    {
                        "name": "b",
                        "expression": {
                            "nonportable_dialects": [{"dialect": "SNOWFLAKE", "expression": "b"}]
                        },
                    },
                ],
            )
        ]
    )
    result = convert(document)
    assert codes(result) == [WarningCode.NO_EXPRESSION]
    ddl = view(result, "m__t")
    assert "`t`.`a` AS `a`" in ddl and "`b`" not in ddl


@pytest.mark.rule("expr.source-order")
def test_an_ossie_sql_entry_is_opaque_like_any_other_dialect():
    # apache/ossie#868: only the top-level `sql` is portable; an OSSIE_SQL_2026 entry in
    # nonportable_dialects has no meaning in Ossie, so the converter does not read it.
    expression = {"nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "a || b"}]}
    result = convert(model([dataset("t", [field("a"), {"name": "ab", "expression": expression}])]))
    assert codes(result) == [WarningCode.NO_EXPRESSION]
    ddl = view(result, "m__t")
    assert "`t`.`a` AS `a`" in ddl and "`ab`" not in ddl


@pytest.mark.rule("expr.source-order")
def test_an_ansi_sql_expression_is_read_as_the_portable_language_with_a_warning():
    document = model(
        [
            dataset(
                "t",
                [
                    {
                        "name": "a",
                        "expression": {
                            "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "a"}]
                        },
                    }
                ],
            )
        ]
    )
    result = convert(document)
    assert codes(result) == [WarningCode.ANSI_SQL_READ_AS_OSSIE]
    assert "`t`.`a` AS `a`" in result.sql


@pytest.mark.rule("expr.source-order")
def test_the_portable_sql_is_read_before_an_ansi_sql_entry_and_ansi_warns_once():
    def ansi(text):
        return {"dialect": "ANSI_SQL", "expression": text}

    document = model(
        [
            dataset(
                "t",
                [
                    {
                        "name": "a",
                        "expression": {"sql": "a + 1", "nonportable_dialects": [ansi("a + 2")]},
                    },
                    {"name": "b", "expression": {"nonportable_dialects": [ansi("b + 2")]}},
                    {"name": "c", "expression": {"nonportable_dialects": [ansi("c + 2")]}},
                ],
            )
        ]
    )
    result = convert(document)
    assert codes(result) == [WarningCode.ANSI_SQL_READ_AS_OSSIE]
    ddl = view(result, "m__t")
    assert "`t`.`a` + 1 AS `a`" in ddl and "`t`.`a` + 2" not in ddl
    assert "`t`.`b` + 2 AS `b`" in ddl and "`t`.`c` + 2 AS `c`" in ddl


@pytest.mark.parametrize(
    ("source", "relation"),
    [
        ("db.t", "`default_catalog`.`db`.`t`"),
        ("cat.db.t", "`cat`.`db`.`t`"),
        ('`my db`."T"', "`default_catalog`.`my db`.`T`"),
        ({"kind": "table", "identifier": ["db", "t"]}, "`default_catalog`.`db`.`t`"),
        ({"kind": "table", "identifier": ["cat", "my db", "a.b"]}, "`cat`.`my db`.`a.b`"),
        ({"kind": "table", "identifier": ["db", "SELECT 1"]}, "`default_catalog`.`db`.`SELECT 1`"),
    ],
)
@pytest.mark.rule("source.table", "conv.defaults")
def test_a_table_source_is_named_in_full(source, relation):
    ddl = view(convert(model([dataset("t", [field("a")], source=source)])), "m__t")
    assert f"FROM {relation} AS `t`" in ddl


@pytest.mark.parametrize(
    "source",
    [
        "t",
        "a.b.c.d",
        "not a name",
        {"kind": "table", "identifier": ["db.t"]},
        {"kind": "table", "identifier": ["a", "b", "c", "d"]},
    ],
)
@pytest.mark.rule("source.unsupported", "deps.left-out")
def test_a_source_that_names_no_database_is_left_out(source):
    document = model([dataset("t", [field("a")], source=source), dataset("u", [field("a")])])
    result = convert(document)
    assert codes(result) == [WarningCode.SOURCE_UNSUPPORTED]
    assert "`m__t`" not in result.sql


@pytest.mark.rule("source.query", "conv.view-names", "conv.statement-order")
def test_a_query_source_is_a_helper_view_with_its_tables_named_in_full():
    query = "WITH v AS (SELECT a FROM db.t) SELECT a FROM v JOIN cat.db.u ON TRUE;"
    document = model([dataset("t", [field("a")], source=query)])
    result = convert(document, view_database="views")
    assert result.sql.startswith(
        "CREATE VIEW `default_catalog`.`views`.`m__t__src` AS\n"
        "WITH v AS (SELECT a FROM `default_catalog`.`db`.`t`) SELECT a FROM v JOIN cat.db.u "
        "ON TRUE;\n\n"
    )
    assert "FROM `default_catalog`.`views`.`m__t__src` AS `t`" in result.sql


@pytest.mark.rule("source.query")
def test_a_query_source_may_start_with_a_comment():
    document = model([dataset("t", [field("id")], source="-- the ids\nSELECT id FROM db.t")])
    result = convert(document, view_database="views")
    assert result.warnings == []
    assert result.sql.startswith(
        "CREATE VIEW `default_catalog`.`views`.`m__t__src` AS\n"
        "-- the ids\nSELECT id FROM `default_catalog`.`db`.`t`;\n\n"
    )


@pytest.mark.rule("source.query", "ddl.well-formed")
def test_a_query_source_that_ends_in_a_comment_keeps_its_statement_end():
    document = model([dataset("t", [field("id")], source="SELECT id FROM db.t -- note")])
    result = convert(document, view_database="views")
    assert result.warnings == []
    assert result.sql.startswith(
        "CREATE VIEW `default_catalog`.`views`.`m__t__src` AS\n"
        "SELECT id FROM `default_catalog`.`db`.`t` -- note\n;\n\n"
        "CREATE SEMANTIC VIEW `default_catalog`.`ossie`.`m__t` ("
    )
    # The CREATE SEMANTIC VIEW after it is a statement of its own.
    assert problems(result.sql) == []


@pytest.mark.rule("source.query-needs-view-database")
def test_a_query_source_without_a_view_database_is_left_out():
    document = model([dataset("t", [field("a")], source="SELECT a FROM db.t"), ORDERS])
    result = convert(document)
    assert codes(result) == [WarningCode.SOURCE_UNSUPPORTED]
    assert "--view-database" in result.warnings[0].message


@pytest.mark.rule("source.query-needs-view-database")
def test_a_query_source_reading_an_unqualified_table_is_left_out():
    document = model([dataset("t", [field("a")], source="SELECT a FROM t"), ORDERS])
    result = convert(document, view_database="views")
    assert codes(result) == [WarningCode.SOURCE_UNSUPPORTED]
    assert "m__t" not in result.sql and "`m__orders` (" in result.sql


@pytest.mark.rule("desc.extensions-warned")
def test_nonportable_extensions_are_ignored_with_a_warning():
    document = two_datasets()
    document["nonportable_extensions"] = [{"vendor_name": "PHOENIXAI", "data": {"x": 1}}]
    document["datasets"][0]["fields"][0]["nonportable_extensions"] = [
        {"vendor_name": "DBT", "data": {}}
    ]
    result = convert(document)
    assert [(w.code, w.path) for w in result.warnings] == [
        (WarningCode.NONPORTABLE_EXTENSION_IGNORED, "nonportable_extensions"),
        (
            WarningCode.NONPORTABLE_EXTENSION_IGNORED,
            "datasets[0].fields[0].nonportable_extensions",
        ),
    ]


# -- the whole model ------------------------------------------------------------------------------


@pytest.mark.rule("deps.left-out")
def test_a_relationship_to_a_dataset_left_out_is_left_out_and_nothing_else():
    document = two_datasets()
    document["datasets"][1]["source"] = "customers"
    result = convert(document)
    assert codes(result) == [
        WarningCode.SOURCE_UNSUPPORTED,
        WarningCode.DEPENDENCY_OMITTED,
        WarningCode.DEPENDENCY_OMITTED,
    ]
    assert "customers" not in result.sql
    assert "FOREIGN" not in result.sql and "`revenue`" in view(result, "m__orders")


@pytest.mark.rule("deps.invalid-document")
def test_an_invalid_document_raises():
    document = two_datasets()
    document["datasets"][0]["primary_key"] = ["nope"]
    with pytest.raises(ConversionError, match="not a valid Ossie model"):
        convert(document)


@pytest.mark.rule("deps.invalid-document")
def test_a_document_that_is_not_a_mapping_raises():
    with pytest.raises(ConversionError, match="not a YAML mapping"):
        convert_ossie_to_phoenixai("- a\n")


@pytest.mark.rule("deps.invalid-document")
def test_a_model_with_nothing_to_convert_raises():
    # The error lists the warnings that say why each dataset is left out.
    document = model(
        [dataset("t", [field("a")], source="t"), dataset("u", [field("a", "TRY_CAST(a AS INT)")])]
    )
    with pytest.raises(ConversionError) as error:
        convert(document)
    lines = str(error.value).splitlines()
    assert lines[0] == "model 'm' has no dataset that can be converted:"
    assert [line.split(":")[0] for line in lines[1:]] == [
        "  [SOURCE_UNSUPPORTED] at datasets[0].source",
        "  [NOT_TRANSLATED] at datasets[1].fields[0].expression",
        "  [DATASET_OMITTED] at datasets[1]",
    ]
    assert lines[3].endswith(
        "dataset 'u' has no field that converts, so its Semantic View would have no dimension"
    )


# The metric left out sorts before its reader, or after it.
@pytest.mark.parametrize("bad", ["bad", "zbad"])
@pytest.mark.rule("deps.left-out")
def test_a_metric_that_reads_a_metric_left_out_while_binding_is_left_out_with_a_warning(bad):
    document = two_datasets([metric("double", f"AGG(orders.{bad}) * 2")])
    document["datasets"][0]["metrics"].append(metric(bad, "amount + 1"))
    result = convert(document)
    assert codes(result) == [WarningCode.UNSUPPORTED_REFERENCE, WarningCode.DEPENDENCY_OMITTED]
    assert "`double`" not in result.sql


@pytest.mark.rule("names.fold", "keys.primary")
def test_names_match_as_the_validator_folds_them():
    document = model([dataset("t", [field("Straße"), field("b")], primary_key=["STRASSE"])])
    result = convert(document)
    assert result.warnings == []
    assert "`Straße` PRIMARY" in result.sql


# Names that Ossie reads as one identifier but the validator lets through, since it rejects only
# a name repeated exactly: a regular identifier is compared upper-cased in OSSIE_SQL_2026.
@pytest.mark.parametrize(
    ("document", "names"),
    [
        (
            model([dataset("t", [field("amount"), field("AMOUNT", "amount * 2")])]),
            "'amount' and 'AMOUNT'",
        ),
        (
            model(
                [dataset("orders", [field("id")]), dataset("Orders", [field("x")], source="db.o")]
            ),
            "'orders' and 'Orders'",
        ),
        (
            model([dataset("t", [field("total")], metrics=[metric("TOTAL", "SUM(total)")])]),
            "'total' and 'TOTAL'",
        ),
        (
            model(
                [dataset("t", [field("a")])],
                metrics=[metric("rev", "SUM(t.a)"), metric("Rev", "SUM(t.a)")],
            ),
            "'rev' and 'Rev'",
        ),
        (model([dataset("t", [field("Straße"), field("STRASSE", "s")])]), "'Straße' and 'STRASSE'"),
    ],
)
@pytest.mark.rule("names.fold")
def test_two_names_that_ossie_reads_as_one_identifier_raise(document, names):
    with pytest.raises(ConversionError, match=f"{names} are one identifier in OSSIE_SQL_2026"):
        convert(document)


def case_twins():
    """Names that differ only in case and need quotes: two identifiers in Ossie, one name to
    StarRocks."""
    return model(
        [
            dataset(
                "t",
                [field("id"), field("my col", '"my col"'), field("My Col", '"My Col"')],
                primary_key=["id"],
                metrics=[metric("low", 'SUM("my col")'), metric("high", 'SUM("My Col")')],
            ),
            dataset("my ds", [field("id"), field("t_id")], source="db.a", primary_key=["id"]),
            dataset("My Ds", [field("id"), field("t_id")], source="db.b", primary_key=["id"]),
        ],
        [
            relationship("r1", "my ds", "t", ["t_id"], ["id"]),
            relationship("r2", "My Ds", "t", ["t_id"], ["id"]),
        ],
        [metric("x", 'COUNT("my ds".id) + 2 * COUNT("My Ds".id)')],
    )


@pytest.mark.rule("names.fold", "names.suffix")
def test_names_that_differ_only_in_case_and_need_quotes_are_two_elements():
    result = convert(case_twins())
    # Both convert; the later in name order is suffixed where StarRocks folds them together.
    assert [(w.code, w.path) for w in result.warnings] == [
        (WarningCode.NAME_SUFFIXED, "datasets[1]"),
        (WarningCode.NAME_SUFFIXED, "datasets[0].fields[1]"),
        (WarningCode.NAME_SUFFIXED, "datasets[0].fields[1]"),
        (WarningCode.NAME_SUFFIXED, "datasets[1].fields[0]"),
        (WarningCode.NAME_SUFFIXED, "datasets[1].fields[1]"),
    ]
    base = view(result, "m__t")
    assert "`t`.`My Col` AS `My Col`" in base and "`t`.`my col` AS `my col__2`" in base
    # A quoted reference names the field spelled as written.
    assert "SUM(`t`.`My Col`) AS `high`" in base and "SUM(`t`.`my col`) AS `low`" in base
    assert "FROM `default_catalog`.`db`.`a` AS `my ds`" in view(result, "m__my ds__2")
    assert "FROM `default_catalog`.`db`.`b` AS `My Ds`" in view(result, "m__My Ds")
    main = view(result, "m")
    assert "`my ds`.`x__part1` + 2 * `My Ds`.`x__part2` AS `x`" in main
    assert "WITH SEMANTIC ON `my ds`.`t_id` = `t`.`id`" in main
    assert "WITH SEMANTIC ON `My Ds`.`t_id` = `t`.`id`" in main


def _starrocks(name, text):
    return {
        "name": name,
        "expression": {"nonportable_dialects": [{"dialect": "STARROCKS", "expression": text}]},
    }


# Keys, relationship columns and expressions of other dialects compare names case-folded, as
# the validator does; a name that folds like two fields names neither.
@pytest.mark.parametrize(
    ("change", "where"),
    [
        (lambda d: d["datasets"][0].update(primary_key=["my col"]), "at datasets[0].primary_key"),
        (
            lambda d: d["relationships"][0].update(to_columns=["MY COL"]),
            "at relationships[0]",
        ),
        (
            lambda d: d["datasets"][0]["metrics"].append(_starrocks("s", "sum(`MY COL`)")),
            "'`MY COL`'",
        ),
    ],
)
@pytest.mark.rule("names.fold")
def test_a_case_folded_name_that_folds_like_two_fields_raises(change, where):
    document = case_twins()
    change(document)
    with pytest.raises(
        ConversionError, match=re.escape(where) + r".* names (fields )?\['My Col', 'my col'\]"
    ):
        convert(document)


@pytest.mark.rule("names.fold")
def test_a_quoted_reference_matches_a_name_as_written():
    # "amount" is not the regular identifier amount, which compares as AMOUNT.
    document = two_datasets(
        [metric("quoted", 'SUM(orders."amount")'), metric("upper", 'SUM(orders."AMOUNT")')]
    )
    result = convert(document)
    assert [(w.code, w.path) for w in result.warnings] == [
        (WarningCode.UNSUPPORTED_REFERENCE, "metrics[0]")
    ]
    assert "is not a field of dataset 'orders'" in result.warnings[0].message
    assert "SUM(`orders`.`amount`) AS `upper`" in view(result, "m__orders")


def _colliding_names(case):
    """A model in which a generated name is taken; see SUFFIXED below."""
    if case == "views":
        # Two components of several datasets, so the main views are named after their first
        # datasets; the base view of component__customers takes m__component__customers first.
        return model(
            [
                copy.deepcopy(ORDERS),
                copy.deepcopy(CUSTOMERS),
                dataset("component__customers", [field("k"), field("a")], primary_key=["k"]),
                dataset("zz", [field("zid"), field("k")], primary_key=["zid"]),
            ],
            [
                ORDERS_CUSTOMER,
                relationship("zz_component", "zz", "component__customers", ["k"], ["k"]),
            ],
        )
    if case == "base metrics":
        return two_datasets([metric("revenue", "SUM(orders.amount)")])
    if case == "base helper":
        document = two_datasets([metric("x", "SUM(orders.amount) / COUNT(customers.region)")])
        document["datasets"][0]["metrics"].append(metric("x__part1", "SUM(amount)"))
        return document
    if case == "base field":
        return model(
            [dataset("t", [field("a"), field("t__a"), field("id")], primary_key=["id"])],
            metrics=[metric("a", "SUM(t.id)")],
        )
    if case == "main metrics":
        document = two_datasets([metric("orders__revenue", "AGG(orders.revenue) * 2")])
        document["datasets"][1]["metrics"].append(metric("revenue", "COUNT(region)"))
        return document
    if case == "main fields":
        document = two_datasets()
        document["datasets"][0]["fields"].append(field("orders__customer_id", "customer_id"))
        return document
    if case == "taken twice":
        return model(
            [
                dataset(
                    "t",
                    [field("a"), field("t__a"), field("t__a__2"), field("id")],
                    primary_key=["id"],
                )
            ],
            metrics=[metric("a", "SUM(t.id)")],
        )
    if case == "helper view":
        # With the view database the views' database, the helper view of t's query source
        # would be named like the base Semantic View of the dataset t__src.
        return model(
            [
                dataset("t", [field("a")], source="SELECT a FROM db.t"),
                dataset("t__src", [field("b")], source="db.x"),
            ]
        )
    assert case == "main field and metric"
    document = two_datasets([metric("region", "COUNT(orders.amount)")])
    document["datasets"][1]["fields"].append(field("customers__region", "region"))
    return document


# Per case: the warning's path, the name taken and its suffixed form, and (view, text) pairs
# that show the suffixed name where the object is defined and where it is read.
SUFFIXED = {
    "views": (
        "datasets[1]",
        "m__component__customers",
        "m__component__customers__2",
        [
            (None, "CREATE SEMANTIC VIEW `default_catalog`.`ossie`.`m__component__customers__2` ("),
            ("m__component__customers", "FROM `default_catalog`.`db`.`component__customers`"),
        ],
    ),
    "base metrics": (
        "datasets[0].metrics[0]",
        "revenue",
        "revenue__2",
        [
            ("m__orders", "SUM(`orders`.`amount`) AS `revenue__2`"),
            ("m", "`orders`.`revenue__2` AS `orders__revenue`"),
            ("m", "`orders`.`revenue` AS `revenue`"),
        ],
    ),
    "base helper": (
        "metrics[0]",
        "x__part1",
        "x__part1__2",
        [
            ("m__orders", "SUM(`orders`.`amount`) AS `x__part1__2`"),
            ("m__orders", "SUM(`orders`.`amount`) AS `x__part1`"),
            ("m", "`orders`.`x__part1__2` / `customers`.`x__part2` AS `x`"),
        ],
    ),
    "base field": (
        "datasets[0].fields[0]",
        "t__a",
        "t__a__2",
        [("m__t", "`t`.`a` AS `t__a__2`"), ("m__t", "`t`.`t__a` AS `t__a`")],
    ),
    "taken twice": (
        "datasets[0].fields[0]",
        "t__a",
        "t__a__3",
        [
            ("m__t", "`t`.`a` AS `t__a__3`"),
            ("m__t", "`t`.`t__a` AS `t__a`"),
            ("m__t", "`t`.`t__a__2` AS `t__a__2`"),
        ],
    ),
    "main metrics": (
        "datasets[0].metrics[0]",
        "orders__revenue",
        "orders__revenue__2",
        [
            ("m", "`orders`.`revenue` AS `orders__revenue__2`"),
            ("m", "`orders`.`orders__revenue` AS `orders__revenue`"),
        ],
    ),
    "main fields": (
        "datasets[0].fields[1]",
        "orders__customer_id",
        "orders__customer_id__2",
        [
            ("m", "`orders`.`customer_id` AS `orders__customer_id__2`"),
            ("m", "`orders`.`orders__customer_id` AS `orders__customer_id`"),
            ("m", "`orders__customer_id__2`, `order_id`, `orders__customer_id`] UNIQUE"),
        ],
    ),
    "main field and metric": (
        "datasets[1].fields[1]",
        "customers__region",
        "customers__region__2",
        [
            ("m", "`customers`.`region` AS `customers__region__2`"),
            ("m", "`customers`.`customers__region` AS `customers__region`"),
            ("m", "`orders`.`region` AS `region`"),
        ],
    ),
    "helper view": (
        "datasets[0]",
        "m__t__src",
        "m__t__src__2",
        [
            (None, "CREATE VIEW `default_catalog`.`ossie`.`m__t__src__2` AS"),
            ("m__t", "FROM `default_catalog`.`ossie`.`m__t__src__2` AS `t`"),
            ("m__t__src", "FROM `default_catalog`.`db`.`x` AS `t__src`"),
        ],
    ),
}


@pytest.mark.parametrize("case", sorted(SUFFIXED))
@pytest.mark.rule("names.suffix", "conv.public-names", "conv.view-names")
def test_a_generated_name_that_is_taken_gets_a_numeric_suffix(case):
    path, taken, suffixed, shows = SUFFIXED[case]
    options = {"view_database": "ossie"} if case == "helper view" else {}
    result = convert(_colliding_names(case), **options)
    assert [(w.code, w.path) for w in result.warnings] == [(WarningCode.NAME_SUFFIXED, path)]
    assert f"is named '{suffixed}'" in result.warnings[0].message
    assert f"'{taken}' is the name of" in result.warnings[0].message
    for name, text in shows:
        assert text in (result.sql if name is None else view(result, name)), (name, text)


@pytest.mark.rule("expr.starrocks-verbatim", "ddl.well-formed")
def test_a_starrocks_expression_that_ends_in_a_comment_does_not_swallow_the_ddl():
    document = model(
        [
            dataset(
                "t",
                [
                    {
                        "name": "a",
                        "expression": {
                            "sql": "amount",
                            "nonportable_dialects": [
                                {"dialect": "STARROCKS", "expression": "amount + 1 -- note"}
                            ],
                        },
                    },
                    field("id"),
                ],
                metrics=[metric("s", "SUM(a)")],
            )
        ]
    )
    result = convert(document)
    assert result.warnings == []
    # The comment ends at a newline, before the alias and before the closing parenthesis.
    assert "`t`.`amount` + 1 -- note\n AS `a`," in result.sql
    assert "SUM((`t`.`amount` + 1 -- note\n)) AS `s`" in result.sql


@pytest.mark.rule("expr.starrocks-verbatim")
def test_a_starrocks_expression_with_a_statement_separator_falls_back():
    document = model(
        [
            dataset(
                "t",
                [
                    {
                        "name": "magnitude",
                        "expression": {
                            "sql": "ABS(amount)",
                            "nonportable_dialects": [
                                {"dialect": "STARROCKS", "expression": "ABS(amount);"}
                            ],
                        },
                    }
                ],
            )
        ]
    )
    result = convert(document)
    assert codes(result) == [WarningCode.NOT_TRANSLATED]
    assert "statement separator" in result.warnings[0].message
    assert (
        "ABS(`t`.`amount`) AS `magnitude`" in result.sql
        and ";" not in result.sql.split("FROM")[0].split("SELECT")[1]
    )


@pytest.mark.rule("source.query", "source.unsupported")
def test_a_table_named_like_a_cte_of_another_query_is_not_that_cte():
    # The outer x is not the CTE, which only the subquery declares: it names no database.
    query = "SELECT x.id FROM x CROSS JOIN (WITH x AS (SELECT id FROM db.t) SELECT id FROM x) q"
    document = model([dataset("t", [field("id")], source=query), dataset("u", [field("b")])])
    result = convert(document, view_database="v")
    assert codes(result) == [WarningCode.SOURCE_UNSUPPORTED]
    assert "table 'x' names no database" in result.warnings[0].message
    assert "m__t__src" not in result.sql
    # Inside the query that declares it, x is the CTE and stays as written.
    ok = "WITH x AS (SELECT a FROM db.t) SELECT a FROM (SELECT a FROM x) q"
    result = convert(model([dataset("t", [field("a")], source=ok)]), view_database="v")
    assert result.warnings == []
    assert (
        "SELECT a FROM `default_catalog`.`db`.`t`) SELECT a FROM (SELECT a FROM x) q" in result.sql
    )
