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

"""The scripts the converter writes meet the structural constraints that PhoenixAI checks when
it creates the views (tests/ddl.py says which, and where each one is registered in RULES.md).

The documents are the test models and the pinned upstream documents of test_goldens.py and
test_examples.py, and the documents of the name-collision, case-twin and composite-reference
cases of test_convert.py. Each is
converted with a view database; a document with a query source is also converted without one (its
dataset is left out, with what depends on it) and with the helper views in the database of the
Semantic Views (they share the names). Reordering a document's arrays does not change its script
(test_order_independence.py), so the reordered documents need no check of their own.
"""

import pytest
import yaml
from ddl import problems
from test_convert import (
    SUFFIXED,
    _colliding_names,
    case_twins,
    composite_reference,
    dataset,
    field,
    metric,
    model,
    relationship,
)
from test_examples import EXPECTED, OSSIE
from test_goldens import CASES, model_text

from ossie_phoenixai import WarningCode, convert_ossie_to_phoenixai

DOCUMENTS = {
    **{name: (lambda name=name: model_text(name)) for name in CASES},
    **{
        name: (lambda name=name: (OSSIE / name).read_text(encoding="utf-8"))
        for name, expected in EXPECTED.items()
        if isinstance(expected, list)
    },
    **{
        f"names.suffix: {case}": (lambda case=case: yaml.safe_dump(_colliding_names(case)))
        for case in SUFFIXED
    },
    "names.fold: case twins": lambda: yaml.safe_dump(case_twins()),
    "rel.foreign-reference: key fields in another order": lambda: yaml.safe_dump(
        composite_reference(["customer", "tenant"], ["customer", "tenant"])
    ),
    "rel.target-key: a field named twice": lambda: yaml.safe_dump(
        composite_reference(["tenant", "other"], ["customer", "customer"])
    ),
}
VIEW_DATABASE = {"database": "osi_base", "view_database": "osi_views"}
MORE_OPTIONS = [{}, {"database": "osi_base", "view_database": "osi_base"}]

STRUCTURE = (
    "ddl.well-formed",
    "conv.statement-order",
    "source.query",
    "base.own-source",
    "keys.primary",
    "rel.foreign-reference",
    "combine.references",
    "combine.order",
    "names.suffix",
)


@pytest.mark.parametrize("name", sorted(DOCUMENTS))
@pytest.mark.rule(*STRUCTURE)
def test_the_script_meets_the_structural_constraints(name):
    text = DOCUMENTS[name]()
    result = convert_ossie_to_phoenixai(text, **VIEW_DATABASE)
    assert problems(result.sql) == []
    if "CREATE VIEW " in result.sql:
        for options in MORE_OPTIONS:
            assert problems(convert_ossie_to_phoenixai(text, **options).sql) == [], options


@pytest.mark.rule("ddl.well-formed", "deps.left-out")
def test_a_script_with_elements_left_out_meets_them_too():
    untranslated = "TRY_CAST(amount AS INT)"
    document = model(
        [
            dataset(
                "orders",
                [field(n) for n in ("order_id", "customer_id", "product_id", "amount")]
                + [field("bad", untranslated)],
                primary_key=["order_id"],
                metrics=[metric("revenue", "SUM(amount)"), metric("bad_sum", "SUM(bad)")],
            ),
            dataset(
                "customers",
                [field("customer_id"), field("region")],
                primary_key=["customer_id"],
                metrics=[metric("customer_count", "COUNT(customer_id)")],
            ),
            dataset(
                "products", [field("product_id")], source="products", primary_key=["product_id"]
            ),
            dataset(
                "items",
                [field("item_id"), field("order_id"), field("code", untranslated)],
                primary_key=["code"],
            ),
        ],
        [
            relationship(
                "orders_customer", "orders", "customers", ["customer_id"], ["customer_id"]
            ),
            relationship("orders_product", "orders", "products", ["product_id"], ["product_id"]),
            relationship("items_order", "items", "orders", ["order_id"], ["order_id"]),
            relationship("bad_customer", "orders", "customers", ["bad"], ["customer_id"]),
        ],
        [
            metric("ratio", "SUM(orders.amount) / COUNT(customers.region)"),
            metric("per_product", "SUM(orders.amount) / COUNT(products.product_id)"),
            metric("bad_ratio", "AGG(orders.bad_sum) / AGG(customers.customer_count)"),
            metric("eu", "SUM(orders.amount) FILTER (WHERE customers.region = 'EU')"),
        ],
    )
    result = convert_ossie_to_phoenixai(yaml.safe_dump(document))
    assert {
        WarningCode.NOT_TRANSLATED,
        WarningCode.DEPENDENCY_OMITTED,
        WarningCode.SOURCE_UNSUPPORTED,
        WarningCode.KEY_DROPPED,
        WarningCode.METRIC_UNDEFINED_BY_SPEC,
    } <= {warning.code for warning in result.warnings}
    assert problems(result.sql) == []


@pytest.mark.meta
def test_the_checks_catch_a_broken_script():
    sql = convert_ossie_to_phoenixai(model_text("sales"), **VIEW_DATABASE).sql
    statements = sql.split(";\n\n")
    customers = next(i for i, s in enumerate(statements) if "`sales__customers` (" in s)
    orders = next(i for i, s in enumerate(statements) if "`sales__orders` (" in s)
    statements[customers], statements[orders] = statements[orders], statements[customers]
    broken = {
        "plat.foreign-target": ";\n\n".join(statements),
        "plat.reads-published-names": sql.replace("`customer_count_per_order__part1` AS", "`x` AS"),
        "plat.entity-fields-are-dimensions": sql.replace("grain: `item_id`", "grain: `x`"),
        "ddl.well-formed": sql.replace(";\n\n", " -- a comment;\n\n", 1),
    }
    for constraint, script in broken.items():
        assert any(f"({constraint})" in problem for problem in problems(script)), constraint
