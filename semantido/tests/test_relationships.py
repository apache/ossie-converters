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

"""Relationship handling: composite/oriented join parsing and collision-free
naming (semantido -> Ossie), and foreign keys regenerated from relationships
(Ossie -> semantido)."""

from ossie import OssieSemanticModel
from semantido.generators.semantic_layer import (
    Column,
    ForeignKeyInfo,
    Relationship,
    RelationshipType,
    SemanticLayer,
    Table,
)

from ossie_semantido.converter_issues import ConverterIssueType
from ossie_semantido.ossie_to_semantido import ossie_to_semantido_source
from ossie_semantido.semantido_to_ossie import (
    _foreign_key_relationships,
    _parse_join,
    _parse_reference,
)


def _expr(expression: str) -> dict:
    return {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": expression}]}


def _col(name, references=None):
    return Column(
        name=name,
        data_type="INTEGER",
        description="",
        privacy_level=None,
        references=references,
    )


def _fk(columns, references):
    return ForeignKeyInfo(columns=list(columns), references=list(references))


def _table(name, columns, primary_key=("id",), foreign_keys=None):
    return Table(
        name=name,
        description="",
        columns=columns,
        primary_key=list(primary_key),
        foreign_keys=foreign_keys,
    )


def _layer(tables, relationships=()):
    return SemanticLayer(
        tables={t.name: t for t in tables}, relationships=list(relationships)
    )


# --- semantido -> Ossie: join parsing --------------------------------------


def test_parse_single_join_either_orientation():
    assert _parse_join("orders.party_id = party.id", "orders") == (["party_id"], ["id"])
    assert _parse_join("party.id = orders.party_id", "orders") == (["party_id"], ["id"])


def test_parse_composite_join_keeps_arity_and_alignment():
    from_cols, to_cols = _parse_join(
        "o.product_id = p.id AND o.variant_id = p.variant_id", "o"
    )
    assert from_cols == ["product_id", "variant_id"]
    assert to_cols == ["id", "variant_id"]


def test_parse_rejects_non_column_equality():
    assert _parse_join("LOWER(a.x) = b.y", "a") is None
    assert _parse_join("a.x = b.y AND 1 = 1", "a") is None


def test_parse_accepts_schema_qualified_columns():
    # semantido writes schema.table.column for tables in a schema; the parser
    # consumes the qualifier prefix and still yields (table, column).
    assert _parse_join(
        "sales.orders.party_id = sales.party.id", "orders"
    ) == (["party_id"], ["id"])
    assert _parse_join(
        "db.sales.orders.party_id = db.sales.party.id", "orders"
    ) == (["party_id"], ["id"])


# --- semantido -> Ossie: relationships built from foreign-key columns ------


def test_parse_reference_strips_schema():
    assert _parse_reference("party.id") == ("party", "id")
    assert _parse_reference("sales.party.id") == ("party", "id")


def test_foreign_key_column_becomes_one_oriented_relationship():
    layer = _layer(
        [
            _table(
                "orders",
                [_col("id"), _col("party_id", references="party.id")],
                foreign_keys=[_fk(["party_id"], ["party.id"])],
            ),
            _table("party", [_col("id")]),
        ]
    )
    rels = _foreign_key_relationships(layer)
    assert len(rels) == 1
    rel = rels[0]
    # `from` is the key holder (the many side), not the referenced parent.
    assert rel.from_dataset == "orders"
    assert rel.to == "party"
    assert rel.from_columns == ["party_id"]
    assert rel.to_columns == ["id"]
    assert "party_id" in rel.name


def test_two_fks_between_same_pair_stay_distinct():
    # buyer_id and seller_id both target party.id: two keys, not one composite.
    layer = _layer(
        [
            _table(
                "orders",
                [
                    _col("id"),
                    _col("buyer_id", references="party.id"),
                    _col("seller_id", references="party.id"),
                ],
                foreign_keys=[
                    _fk(["buyer_id"], ["party.id"]),
                    _fk(["seller_id"], ["party.id"]),
                ],
            ),
            _table("party", [_col("id")]),
        ]
    )
    rels = _foreign_key_relationships(layer)
    assert len(rels) == 2
    assert {r.name for r in rels} == {
        "orders__party__buyer_id",
        "orders__party__seller_id",
    }
    assert all(len(r.from_columns) == 1 for r in rels)


def test_composite_foreign_key_is_one_multicolumn_relationship():
    # A composite key stays one relationship with aligned column arrays,
    # not two single-column ones.
    layer = _layer(
        [
            _table(
                "line",
                [_col("pk"), _col("product_id"), _col("variant_id")],
                primary_key=("pk",),
                foreign_keys=[
                    _fk(
                        ["product_id", "variant_id"],
                        ["variant.id", "variant.variant_id"],
                    )
                ],
            ),
            _table("variant", [_col("id"), _col("variant_id")], primary_key=("id",)),
        ]
    )
    rels = _foreign_key_relationships(layer)
    assert len(rels) == 1
    rel = rels[0]
    assert rel.from_dataset == "line"
    assert rel.to == "variant"
    assert rel.from_columns == ["product_id", "variant_id"]
    assert rel.to_columns == ["id", "variant_id"]
    assert rel.name == "line__variant__product_id_variant_id"


def test_back_populates_pair_is_not_duplicated_or_reversed():
    # A back_populates pair yields both a MANY_TO_ONE and its ONE_TO_MANY
    # reciprocal over one join; only the key holder (orders) carries the FK.
    layer = _layer(
        [
            _table(
                "orders",
                [_col("id"), _col("party_id", references="party.id")],
                foreign_keys=[_fk(["party_id"], ["party.id"])],
            ),
            _table("party", [_col("id")]),
        ],
        relationships=[
            Relationship(
                from_table="orders",
                to_table="party",
                join_condition="orders.party_id = party.id",
                relationship_type=RelationshipType.MANY_TO_ONE,
                description="The party this order belongs to.",
            ),
            Relationship(
                from_table="party",
                to_table="orders",
                join_condition="party.id = orders.party_id",
                relationship_type=RelationshipType.ONE_TO_MANY,
                description="Orders placed by this party.",
            ),
        ],
    )
    rels = _foreign_key_relationships(layer)
    assert len(rels) == 1
    rel = rels[0]
    assert rel.from_dataset == "orders"
    assert rel.to == "party"
    # The many-side relationship()'s description is the one carried onto the key.
    assert rel.ai_context is not None
    assert rel.ai_context.instructions == "The party this order belongs to."


def test_schema_qualified_join_still_attaches_description():
    # For a table in a schema, the relationship()'s join is schema-qualified;
    # its description must still be carried onto the FK-derived relationship
    # (the relationship itself comes from the foreign key, not the join).
    layer = _layer(
        [
            _table(
                "orders",
                [_col("id"), _col("party_id", references="sales.party.id")],
                foreign_keys=[_fk(["party_id"], ["sales.party.id"])],
            ),
            _table("party", [_col("id")]),
        ],
        relationships=[
            Relationship(
                from_table="orders",
                to_table="party",
                join_condition="sales.orders.party_id = sales.party.id",
                relationship_type=RelationshipType.MANY_TO_ONE,
                description="The party this order belongs to.",
            ),
        ],
    )
    rels = _foreign_key_relationships(layer)
    assert len(rels) == 1
    assert rels[0].from_dataset == "orders"
    assert rels[0].to == "party"
    assert rels[0].ai_context is not None
    assert rels[0].ai_context.instructions == "The party this order belongs to."


def test_foreign_key_without_relationship_is_still_exported():
    # No relationship() attribute at all, only the FK column.
    layer = _layer(
        [
            _table(
                "log",
                [_col("id"), _col("order_id", references="orders.id")],
                foreign_keys=[_fk(["order_id"], ["orders.id"])],
            ),
            _table("orders", [_col("id")]),
        ]
    )
    rels = _foreign_key_relationships(layer)
    assert [r.name for r in rels] == ["log__orders__order_id"]
    assert rels[0].from_dataset == "log"
    assert rels[0].ai_context is None


# --- Ossie -> semantido: foreign keys from relationships -------------------


def test_reverse_emits_single_fk_from_relationship_without_extension():
    document = OssieSemanticModel.model_validate(
        {
            "name": "m",
            "datasets": [
                {
                    "name": "orders",
                    "source": "orders",
                    "primary_key": ["id"],
                    "fields": [
                        {"name": "id", "expression": _expr("id"), "datatype": "Integer"},
                        {
                            "name": "party_id",
                            "expression": _expr("party_id"),
                            "datatype": "Integer",
                        },
                    ],
                },
                {
                    "name": "party",
                    "source": "party",
                    "primary_key": ["id"],
                    "fields": [
                        {"name": "id", "expression": _expr("id"), "datatype": "Integer"}
                    ],
                },
            ],
            "relationships": [
                {
                    "name": "orders__party__party_id",
                    "from": "orders",
                    "to": "party",
                    "from_columns": ["party_id"],
                    "to_columns": ["id"],
                }
            ],
        }
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    assert "party_id = Column(Integer, ForeignKey('party.id'))" in result.output


def test_reverse_emits_composite_foreign_key_constraint():
    document = OssieSemanticModel.model_validate(
        {
            "name": "m",
            "datasets": [
                {
                    "name": "line",
                    "source": "line",
                    "primary_key": ["id"],
                    "fields": [
                        {"name": "id", "expression": _expr("id"), "datatype": "Integer"},
                        {
                            "name": "product_id",
                            "expression": _expr("product_id"),
                            "datatype": "Integer",
                        },
                        {
                            "name": "variant_id",
                            "expression": _expr("variant_id"),
                            "datatype": "Integer",
                        },
                    ],
                },
                {
                    "name": "variant",
                    "source": "variant",
                    "primary_key": ["id", "variant_id"],
                    "fields": [
                        {"name": "id", "expression": _expr("id"), "datatype": "Integer"},
                        {
                            "name": "variant_id",
                            "expression": _expr("variant_id"),
                            "datatype": "Integer",
                        },
                    ],
                },
            ],
            "relationships": [
                {
                    "name": "line__variant__product_id_variant_id",
                    "from": "line",
                    "to": "variant",
                    "from_columns": ["product_id", "variant_id"],
                    "to_columns": ["id", "variant_id"],
                }
            ],
        }
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    assert (
        "ForeignKeyConstraint(['product_id', 'variant_id'], "
        "['variant.id', 'variant.variant_id'])" in result.output
    )


def test_reverse_schema_qualifies_foreign_key_target():
    # A relationship-derived FK must name the target's schema, since the target
    # table is emitted under __table_args__={"schema": ...}; a bare target
    # raises NoReferencedTableError when SQLAlchemy resolves the key.
    document = OssieSemanticModel.model_validate(
        {
            "name": "m",
            "datasets": [
                {
                    "name": "sales",
                    "source": "db.public.sales_tbl",
                    "primary_key": ["sk"],
                    "fields": [
                        {"name": "sk", "expression": _expr("sk"), "datatype": "Integer"},
                        {
                            "name": "day_sk",
                            "expression": _expr("day_sk"),
                            "datatype": "Integer",
                        },
                    ],
                },
                {
                    "name": "day",
                    "source": "db.public.day_tbl",
                    "primary_key": ["d_sk"],
                    "fields": [
                        {
                            "name": "d_sk",
                            "expression": _expr("d_sk"),
                            "datatype": "Integer",
                        }
                    ],
                },
            ],
            "relationships": [
                {
                    "name": "sales__day__day_sk",
                    "from": "sales",
                    "to": "day",
                    "from_columns": ["day_sk"],
                    "to_columns": ["d_sk"],
                }
            ],
        }
    )
    result = ossie_to_semantido_source(document)
    assert "ForeignKey('public.day_tbl.d_sk')" in result.output
    # The key must actually resolve, not just compile.
    namespace: dict = {}
    exec(compile(result.output, "<generated>", "exec"), namespace)
    namespace["SemanticDeclarativeBase"].sync_semantic_layer()


def test_reverse_reports_relationship_with_unknown_source_dataset():
    document = OssieSemanticModel.model_validate(
        {
            "name": "m",
            "datasets": [
                {
                    "name": "orders",
                    "source": "orders",
                    "primary_key": ["id"],
                    "fields": [
                        {"name": "id", "expression": _expr("id"), "datatype": "Integer"}
                    ],
                }
            ],
            "relationships": [
                {
                    "name": "ghost__orders__x",
                    "from": "ghost",
                    "to": "orders",
                    "from_columns": ["x"],
                    "to_columns": ["id"],
                }
            ],
        }
    )
    result = ossie_to_semantido_source(document)
    dropped = {
        i.element_name
        for i in result.issues
        if i.issue_type is ConverterIssueType.RELATIONSHIP_DROPPED
    }
    assert dropped == {"ghost__orders__x"}
