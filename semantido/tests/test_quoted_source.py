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

"""Quoted identifiers in a dataset source survive both directions."""

from ossie import OssieSemanticModel
from semantido.generators import semantic_layer

from ossie_semantido.ossie_to_semantido import ossie_to_semantido_source
from ossie_semantido.semantido_to_ossie import semantic_layer_to_ossie


def _document(*sources: str) -> OssieSemanticModel:
    return OssieSemanticModel.model_validate(
        {
            "version": "0.3.0.dev0",
            "name": "shop",
            "datasets": [
                {
                    "name": f"t{i}",
                    "source": source,
                    "primary_key": ["id"],
                    "fields": [
                        {"name": "id", "datatype": "Integer", "expression": {"sql": "id"}}
                    ],
                }
                for i, source in enumerate(sources)
            ],
        }
    )


def test_export_unquotes_source_parts_and_keeps_a_dot_inside_them():
    source = ossie_to_semantido_source(
        _document('commerce.sales."cube"', 'commerce.sales."order.items"')
    ).output
    assert "__tablename__ = 'cube'" in source
    assert "__tablename__ = 'order.items'" in source
    assert '"schema": \'sales\'' in source
    assert '"schema": \'"order\'' not in source


def test_import_quotes_a_source_part_that_needs_it():
    table = semantic_layer.Table(
        name="order.items",
        description="Order items.",
        schema="sales",
        primary_key=["id"],
        columns=[
            semantic_layer.Column("id", "INTEGER", "id", semantic_layer.PrivacyLevel.PUBLIC)
        ],
    )
    layer = semantic_layer.SemanticLayer(tables={table.name: table})
    document = semantic_layer_to_ossie(layer, model_name="shop").output
    assert document.datasets[0].source == 'sales."order.items"'


def test_plain_source_stays_unquoted():
    source = ossie_to_semantido_source(_document("commerce.sales.orders")).output
    assert "__tablename__ = 'orders'" in source
    assert '"schema": \'sales\'' in source


def test_roundtrip_keeps_the_quoted_source():
    source = ossie_to_semantido_source(_document('commerce.sales."order.items"')).output
    namespace: dict = {}
    exec(compile(source, "<generated>", "exec"), namespace)  # noqa: S102
    layer = namespace["SemanticDeclarativeBase"].sync_semantic_layer(
        concept_registry=namespace.get("CONCEPT_REGISTRY")
    )
    back = semantic_layer_to_ossie(layer, model_name="shop").output
    # Other tests define classes on the shared base, so find ours by source.
    assert 'sales."order.items"' in [dataset.source for dataset in back.datasets]


def test_roundtrip_keeps_quotes_that_case_or_a_keyword_needs():
    for source in ('sales."Orders"', 'sales."index"'):
        generated = ossie_to_semantido_source(_document(source)).output
        namespace: dict = {}
        exec(compile(generated, "<generated>", "exec"), namespace)  # noqa: S102
        layer = namespace["SemanticDeclarativeBase"].sync_semantic_layer(
            concept_registry=namespace.get("CONCEPT_REGISTRY")
        )
        back = semantic_layer_to_ossie(layer, model_name="shop").output
        assert source in [dataset.source for dataset in back.datasets]
