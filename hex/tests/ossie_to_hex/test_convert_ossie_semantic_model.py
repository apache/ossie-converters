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

import pytest
from inline_snapshot import snapshot
from ossie import (
    OssieAIContextObject,
    OssieDataset,
    OssieMetric,
    OssieNonportableExtension,
    OssieRelationship,
    OssieSemanticModel,
)

from ossie_hex.hex import HexModel, HexRelationType, HexResource
from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.convert_ossie_semantic_model import (
    convert_ossie_semantic_model,
)
from ossie_hex.ossie_to_hex.load_ossie_namespace import load_ossie_namespace
from tests.ossie_to_hex.utils import Quick
from tests.utils import problems_snapshot


def _models(resources: list[HexResource]) -> list[HexModel]:
    return [resource for resource in resources if isinstance(resource, HexModel)]


def _model_by_id(resources: list[HexResource], id: str) -> HexModel | None:
    return next(
        resource
        for resource in resources
        if resource.id == id and isinstance(resource, HexModel)
    )


def _measure_ids(model: HexModel) -> list[str]:
    return [measure.id for measure in model.measures]


def _relation_ids(model: HexModel) -> list[str]:
    return [relation.id for relation in model.relations]


@pytest.fixture
def order_customer() -> OssieRelationship:
    return Quick.relationship(
        "order_customer", "orders", "customers", ["customer_id"], ["id"]
    )


@pytest.fixture
def sales_per_customer() -> OssieMetric:
    return Quick.metric(
        "sales_per_customer",
        "Decimal",
        "SUM(orders.amount) / COUNT(DISTINCT customers.id)",
    )


@pytest.fixture
def orders() -> OssieDataset:
    return Quick.dataset(
        "orders",
        "public.orders",
        [
            ("amount", "Integer", "amount"),
            ("customer_id", "String", "customer_id"),
        ],
    )


@pytest.fixture
def customers() -> OssieDataset:
    return Quick.dataset(
        "customers",
        "public.customers",
        [("id", "String", "id")],
    )


@pytest.fixture
def ctx() -> ExportContext:
    ctx = ExportContext()
    ctx._set_dialects(None, "duckdb")
    return ctx


def test_preserves_name(ctx: ExportContext, orders: OssieDataset) -> None:
    name = "sales"
    semantic_model = OssieSemanticModel(name=name, datasets=[orders])

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    assert result.name == name
    assert problems_snapshot(ctx.problems) == snapshot("")


def test_warns_about_description(ctx: ExportContext, orders: OssieDataset) -> None:
    description = "Sales are important."
    semantic_model = OssieSemanticModel(
        name="sales", datasets=[orders], description=description
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    convert_ossie_semantic_model(semantic_model, ctx=ctx)

    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_warns_about_ai_context(ctx: ExportContext, orders: OssieDataset) -> None:
    ai_context = OssieAIContextObject(synonyms=("bar", "baz"))
    semantic_model = OssieSemanticModel(
        name="sales", datasets=[orders], ai_context=ai_context
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    convert_ossie_semantic_model(semantic_model, ctx=ctx)

    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_warns_about_custom_extensions(
    ctx: ExportContext, orders: OssieDataset
) -> None:
    custom_extension = OssieNonportableExtension(vendor_name="foo", data={"foo": "bar"})
    semantic_model = OssieSemanticModel(
        name="sales", datasets=[orders], nonportable_extensions=[custom_extension]
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    convert_ossie_semantic_model(semantic_model, ctx=ctx)

    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_assigns_model_metric_and_relationship(
    ctx: ExportContext,
    orders: OssieDataset,
    customers: OssieDataset,
    order_customer: OssieRelationship,
    sales_per_customer: OssieMetric,
) -> None:
    """Assigns a model-scoped metric and relationship to the correct Hex model.

    Does not
      - assign metric more than once
      - assign to a model not referenced by the metric
      - assign relationship more than once for a single metric
    """
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders, customers],
        relationships=[order_customer],
        metrics=[sales_per_customer],
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    assert len(result.resources) == 2
    orders_model = _model_by_id(result.resources, "orders")
    customers_model = _model_by_id(result.resources, "customers")
    assert orders_model is not None
    assert customers_model is not None
    assert len(customers_model.measures) == 0
    assert len(orders_model.measures) == 1
    measure = orders_model.measures[0]
    assert measure.id == "sales_per_customer"
    assert measure.func_sql == snapshot(
        "SUM(${amount}) / COUNT(DISTINCT ${order_customer.id})"
    )

    assert len(customers_model.relations) == 0
    assert len(orders_model.relations) == 1
    relation = orders_model.relations[0]
    assert relation.id == "order_customer"
    assert relation.target == "customers"
    assert relation.type == HexRelationType.MANY_TO_ONE
    assert relation.join_sql == snapshot("${customer_id} = ${order_customer.id}")

    assert not ctx.problems


def test_assignment_prefers_from_to_direction(
    ctx: ExportContext,
    orders: OssieDataset,
    customers: OssieDataset,
    order_customer: OssieRelationship,
    sales_per_customer: OssieMetric,
) -> None:
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[customers, orders],  # different dataset order
        relationships=[order_customer],
        metrics=[sales_per_customer],
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    assert len(result.resources) == 2
    customers_model = _model_by_id(result.resources, "customers")
    orders_model = _model_by_id(result.resources, "orders")
    assert customers_model is not None
    assert orders_model is not None
    assert _measure_ids(customers_model) == snapshot([])
    assert _measure_ids(orders_model) == snapshot(["sales_per_customer"])

    assert _relation_ids(customers_model) == snapshot([])
    assert _relation_ids(orders_model) == snapshot(["order_customer"])


def test_drops_model_metric_that_no_dataset_can_resolve(
    ctx: ExportContext,
    orders: OssieDataset,
    customers: OssieDataset,
    sales_per_customer: OssieMetric,
) -> None:
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders, customers],
        relationships=[],
        metrics=[sales_per_customer],
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    models = _models(result.resources)
    assert all(model.measures == [] for model in models)
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Cannot assign metric. Unable to find a relationship between referenced datasets: orders, customers."
    )


def test_does_not_choose_between_parallel_relationships(
    ctx: ExportContext,
    customers: OssieDataset,
    sales_per_customer: OssieMetric,
) -> None:
    orders = Quick.dataset(
        "orders",
        "public.orders",
        [
            ("amount", "Integer", "amount"),
            ("billing_customer_id", "String", "billing_customer_id"),
            ("shipping_customer_id", "String", "shipping_customer_id"),
        ],
    )
    billing_customer = Quick.relationship(
        "billing_customer", "orders", "customers", ["billing_customer_id"], ["id"]
    )
    shipping_customer = Quick.relationship(
        "shipping_customer", "orders", "customers", ["shipping_customer_id"], ["id"]
    )
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders, customers],
        relationships=[billing_customer, shipping_customer],
        metrics=[sales_per_customer],
    )
    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    assert len(result.resources) == 2
    orders_model = _model_by_id(result.resources, "orders")
    customers_model = _model_by_id(result.resources, "customers")
    assert orders_model is not None
    assert customers_model is not None
    orders_relation_ids = _relation_ids(orders_model)
    customers_relation_ids = _relation_ids(customers_model)
    assert orders_relation_ids == snapshot(["billing_customer", "shipping_customer"])
    assert customers_relation_ids == snapshot([])

    assert problems_snapshot(ctx.problems) == snapshot(
        "[WARNING] Ambiguous metric assignment. Multiple relationships found between referenced datasets: orders, customers. Possible relationships: billing_customer, shipping_customer."
    )


def test_drops_model_metric_without_a_dataset_reference(
    ctx: ExportContext,
    orders: OssieDataset,
) -> None:
    row_count = Quick.metric("row_count", "Integer", "COUNT(*)")
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders],
        metrics=[row_count],
    )
    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    models = _models(result.resources)
    assert all(model.measures == [] for model in models)
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Referencing no datasets is not supported."
    )


def test_reports_model_metric_with_more_than_two_dataset_references(
    ctx: ExportContext,
    orders: OssieDataset,
    customers: OssieDataset,
) -> None:
    stores = Quick.dataset(
        "stores",
        "public.stores",
        [("id", "String", "id")],
    )
    metric = Quick.metric(
        "three_dataset_metric",
        "Integer",
        "orders.amount + customers.id + stores.id",
    )
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders, customers, stores],
        metrics=[metric],
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    models = _models(result.resources)
    assert all(model.measures == [] for model in models)
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Referencing more than two datasets is not supported. Found 3: orders, customers, stores."
    )


def test_fully_processes_unassigned_model_metric(
    ctx: ExportContext,
    orders: OssieDataset,
) -> None:
    metric = Quick.metric("row_count", "Integer", "COUNT(*)")
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders],
        metrics=[metric],
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    models = _models(result.resources)
    assert all(model.measures == [] for model in models)
    assert problems_snapshot(ctx.problems) == snapshot(
        "[ERROR] Referencing no datasets is not supported."
    )


def test_assigns_relationship_not_used_by_a_model_metric(
    ctx: ExportContext,
    orders: OssieDataset,
    customers: OssieDataset,
    order_customer: OssieRelationship,
) -> None:
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders, customers],
        relationships=[order_customer],
        metrics=[],
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    models = _models(result.resources)
    assert _relation_ids(models[0]) == snapshot(["order_customer"])
    assert _relation_ids(models[1]) == snapshot([])
    assert not ctx.problems


def test_join_on_aliased_field(ctx: ExportContext, customers: OssieDataset) -> None:
    orders = Quick.dataset(
        "orders", "public.orders", [("customer", "String", "customer_id")]
    )
    order_customer = Quick.relationship(
        "order_customer", "orders", "customers", ["customer"], ["id"]
    )
    semantic_model = OssieSemanticModel(
        name="sales", datasets=[orders, customers], relationships=[order_customer]
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    orders_model = _model_by_id(result.resources, "orders")
    assert orders_model is not None
    assert orders_model.dimensions[0].expr_sql == "customer_id"
    relation = orders_model.relations[0]
    assert relation.join_sql == snapshot("${customer} = ${order_customer.id}")
    assert not ctx.problems


def test_missing_join_field_prevents_metric_assignment(
    ctx: ExportContext,
    orders: OssieDataset,
    customers: OssieDataset,
    sales_per_customer: OssieMetric,
) -> None:
    relationship = Quick.relationship(
        "order_customer", "orders", "customers", ["customer_id"], ["missing"]
    )
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders, customers],
        relationships=[relationship],
        metrics=[sales_per_customer],
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    assert all(
        not model.relations and not model.measures
        for model in _models(result.resources)
    )
    assert problems_snapshot(ctx.problems) == snapshot("""\
[ERROR] Unable to resolve field customers.missing to a Hex ID

[ERROR] Cannot assign metric. Unable to find a relationship between referenced datasets: orders, customers.\
""")


def test_key_and_metric_use_final_dimension_id(ctx: ExportContext) -> None:
    orders = Quick.dataset(
        "orders",
        "public.orders",
        [("Amount", "Integer", "amount")],
        primary_key=["AMOUNT"],
    )
    amount = Quick.metric("amount", "Integer", "SUM(ORDERS.AMOUNT)")
    sales = Quick.semantic_model("sales", [orders], [amount], [])

    load_ossie_namespace(sales, ctx=ctx)
    project = convert_ossie_semantic_model(sales, ctx=ctx)

    model = _model_by_id(project.resources, "orders")
    assert model is not None
    assert model.dimensions[0].id == "amount_2"
    assert model.dimensions[0].unique is True
    assert model.measures[0].func_sql == "SUM(${amount_2})"
    assert [p.code for p in ctx.problems] == ["identifier-collision"]


def test_relationship_columns_with_different_case(
    ctx: ExportContext, orders: OssieDataset, customers: OssieDataset
) -> None:
    relationship = Quick.relationship(
        "order_customer", "orders", "customers", ["CUSTOMER_ID"], ["ID"]
    )
    sales = Quick.semantic_model("sales", [orders, customers], [], [relationship])

    load_ossie_namespace(sales, ctx=ctx)
    project = convert_ossie_semantic_model(sales, ctx=ctx)

    model = _model_by_id(project.resources, "orders")
    assert model is not None
    relation = model.relations[0]
    assert relation.join_sql == snapshot("${customer_id} = ${order_customer.id}")
    assert not ctx.problems


def test_dataset_and_assigned_metrics_use_final_dimension_id(
    ctx: ExportContext,
) -> None:
    local_total = Quick.metric("total", "Integer", "SUM(AMOUNT)")
    orders = Quick.dataset(
        "orders",
        "public.orders",
        [("Amount", "Integer", "order_amount")],
        metrics=[local_total],
    )
    amount = Quick.metric("amount", "Integer", "MAX(orders.Amount)")
    sales = Quick.semantic_model("sales", [orders], [amount], [])

    load_ossie_namespace(sales, ctx=ctx)
    project = convert_ossie_semantic_model(sales, ctx=ctx)

    model = _model_by_id(project.resources, "orders")
    assert model is not None
    assert model.dimensions[0].id == "amount_2"
    assert [(m.id, m.func_sql) for m in model.measures] == [
        ("total", "SUM(${amount_2})"),
        ("amount", "MAX(${amount_2})"),
    ]
    assert [(p.code, p.cause_path) for p in ctx.problems] == [
        ("identifier-collision", ["datasets", "orders", "fields", "Amount"]),
    ]


def test_converts_dataset_metric_alongside_model_metric(
    ctx: ExportContext,
    orders: OssieDataset,
    customers: OssieDataset,
    order_customer: OssieRelationship,
    sales_per_customer: OssieMetric,
) -> None:
    total_amount = Quick.metric(
        "total_amount",
        "Decimal",
        "SUM(amount) - SUM(source.discount)",
    )
    semantic_model = OssieSemanticModel(
        name="sales",
        datasets=[orders.model_copy(update={"metrics": [total_amount]}), customers],
        relationships=[order_customer],
        metrics=[sales_per_customer],
    )

    load_ossie_namespace(semantic_model, ctx=ctx)
    result = convert_ossie_semantic_model(semantic_model, ctx=ctx)

    orders_model = _model_by_id(result.resources, "orders")
    assert orders_model is not None
    assert [(m.id, m.func_sql) for m in orders_model.measures] == snapshot(
        [
            ("total_amount", "SUM(${amount}) - SUM(discount)"),
            (
                "sales_per_customer",
                "SUM(${amount}) / COUNT(DISTINCT ${order_customer.id})",
            ),
        ]
    )
    assert not ctx.problems


def test_agg_uses_final_measure_id(ctx: ExportContext) -> None:
    total = Quick.metric("Order Count", "Integer", "COUNT(*)")
    orders = Quick.dataset(
        "orders",
        "public.orders",
        [("order_count", "Integer", "quantity")],
        metrics=[total],
    )
    doubled = Quick.metric("doubled", "Integer", 'AGG(orders."Order Count") * 2')
    sales = Quick.semantic_model("sales", [orders], [doubled], [])

    load_ossie_namespace(sales, ctx=ctx)
    project = convert_ossie_semantic_model(sales, ctx=ctx)

    model = _model_by_id(project.resources, "orders")
    assert model is not None
    assert [(m.id, m.func_sql) for m in model.measures] == [
        ("order_count_2", "COUNT(*)"),
        ("doubled", "${order_count_2} * 2"),
    ]


def test_agg_uses_the_assigned_relation_for_a_remote_measure(
    ctx: ExportContext, order_customer: OssieRelationship
) -> None:
    order_count = Quick.metric("total", "Integer", "COUNT(*)")
    orders = Quick.dataset(
        "orders",
        "public.orders",
        [("customer_id", "String", "customer_id")],
        metrics=[order_count],
    )
    customer_count = Quick.metric("total", "Integer", "COUNT(*)")
    customers = Quick.dataset(
        "customers",
        "public.customers",
        [("id", "String", "id")],
        metrics=[customer_count],
    )
    ratio = Quick.metric("ratio", "Decimal", "AGG(orders.total) / AGG(customers.total)")
    sales = Quick.semantic_model(
        "sales", [orders, customers], [ratio], [order_customer]
    )

    load_ossie_namespace(sales, ctx=ctx)
    project = convert_ossie_semantic_model(sales, ctx=ctx)

    model = _model_by_id(project.resources, "orders")
    assert model is not None
    assert [(m.id, m.func_sql) for m in model.measures] == [
        ("total", "COUNT(*)"),
        ("ratio", "${total} / ${order_customer.total}"),
    ]
    assert not ctx.problems


def test_agg_and_field_references_use_final_relation_id(
    ctx: ExportContext, order_customer: OssieRelationship
) -> None:
    orders = Quick.dataset(
        "orders",
        "public.orders",
        [
            ("customer_id", "String", "customer_id"),
            ("order_customer", "Integer", "amount"),
        ],
    )
    total = Quick.metric("total", "Integer", "COUNT(*)")
    customers = Quick.dataset(
        "customers", "public.customers", [("id", "String", "id")], metrics=[total]
    )
    ratio = Quick.metric(
        "ratio", "Decimal", "SUM(orders.order_customer) / AGG(customers.total)"
    )
    sales = Quick.semantic_model(
        "sales", [orders, customers], [ratio], [order_customer]
    )

    load_ossie_namespace(sales, ctx=ctx)
    project = convert_ossie_semantic_model(sales, ctx=ctx)

    model = _model_by_id(project.resources, "orders")
    assert model is not None
    assert model.relations[0].id == "order_customer_2"
    assert model.measures[0].func_sql == snapshot(
        "SUM(${order_customer}) / ${order_customer_2.total}"
    )
    assert [p.code for p in ctx.problems] == ["identifier-collision"]
