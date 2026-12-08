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

"""End-to-end composite foreign key (semantido v0.6.0 grouped foreign keys).

A real model whose child has a multi-column ``ForeignKeyConstraint`` converts
to a single multi-column Ossie relationship and regenerates as one
``ForeignKeyConstraint`` — not split into per-column keys.
"""

from sqlalchemy import Column, ForeignKeyConstraint, Integer
from sqlalchemy.orm import DeclarativeBase

from semantido import SemanticBase, semantic_table

from ossie_semantido.ossie_to_semantido import ossie_to_semantido_source
from ossie_semantido.semantido_to_ossie import semantic_layer_to_ossie


class _Base(SemanticBase, DeclarativeBase):
    """Isolated base; unique table names keep the shared registry clean."""


@semantic_table(description="Composite-keyed parent.")
class OcVariant(_Base):
    __tablename__ = "oc_variant"

    id = Column(Integer, primary_key=True)
    variant_id = Column(Integer, primary_key=True)


@semantic_table(description="Child joined to the parent by a composite key.")
class OcLine(_Base):
    __tablename__ = "oc_line"

    pk = Column(Integer, primary_key=True)
    product_id = Column(Integer)
    variant_id = Column(Integer)

    __table_args__ = (
        ForeignKeyConstraint(
            ["product_id", "variant_id"],
            ["oc_variant.id", "oc_variant.variant_id"],
        ),
    )


def _document():
    # The registry is process-global, so other test modules' tables may also be
    # present; callers filter to this module's own tables.
    layer = _Base.sync_semantic_layer()
    return semantic_layer_to_ossie(layer, model_name="oc").output


def test_composite_fk_becomes_one_multicolumn_relationship():
    rels = [r for r in (_document().relationships or []) if r.from_dataset == "oc_line"]
    assert len(rels) == 1
    rel = rels[0]
    assert rel.to == "oc_variant"
    assert rel.from_columns == ["product_id", "variant_id"]
    assert rel.to_columns == ["id", "variant_id"]


def test_composite_fk_round_trips_to_foreign_key_constraint():
    source = ossie_to_semantido_source(_document()).output
    compile(source, "<generated>", "exec")
    assert (
        "ForeignKeyConstraint(['product_id', 'variant_id'], "
        "['oc_variant.id', 'oc_variant.variant_id'])" in source
    )
