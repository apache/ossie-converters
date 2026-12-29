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

"""Safety of the generated Python: identifier sanitization, repr-escaping,
class-name casing/collisions, a synthesized primary key, enum validation,
computed-expression reporting, and registry hardening."""

import pytest
import semantido
from sqlalchemy import create_engine, select
from sqlalchemy.orm import DeclarativeBase

from ossie import OssieSemanticModel

from ossie_semantido.converter_issues import ConverterIssueType
from ossie_semantido.ossie_to_semantido import _emit_registry, ossie_to_semantido_source


def _expr(expression: str) -> dict:
    return {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": expression}]}


def _field(name, datatype="Integer", expression=None, extension=None):
    field = {"name": name, "expression": expression or _expr(name)}
    if datatype is not None:
        field["datatype"] = datatype
    if extension is not None:
        field["nonportable_extensions"] = [
            {"vendor_name": "SEMANTIDO", "data": extension}
        ]
    return field


def _doc(name, source, fields, primary_key=("id",)):
    dataset = {"name": name, "source": source, "fields": fields}
    if primary_key is not None:
        dataset["primary_key"] = list(primary_key)
    return OssieSemanticModel.model_validate({"name": "m", "datasets": [dataset]})


def _issues_of(result, kind):
    return {i.element_name for i in result.issues if i.issue_type is kind}


def test_awkward_identifiers_are_sanitized_and_originals_preserved():
    document = _doc(
        "t",
        "t",
        [
            _field("order-id"),
            _field("class", datatype="String"),
            _field("2020", datatype="String"),
        ],
        primary_key=["order-id"],
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")

    # Hyphen -> underscore (PK), keyword gets a trailing underscore, a leading
    # digit is prefixed; the real column name is carried as the first argument.
    assert "order_id = Column('order-id', Integer, primary_key=True)" in result.output
    assert "class_ = Column('class', String)" in result.output
    assert "_2020 = Column('2020', String)" in result.output

    sanitized = _issues_of(result, ConverterIssueType.IDENTIFIER_SANITIZED)
    assert "t.order-id -> order_id" in sanitized
    assert "t.class -> class_" in sanitized


@pytest.fixture
def load_models(monkeypatch):
    # Each generated module needs its own SQLAlchemy registry and tables.
    class Base(semantido.SemanticBase, DeclarativeBase):
        pass

    monkeypatch.setattr(semantido, "SemanticDeclarativeBase", Base)

    def load(document):
        result = ossie_to_semantido_source(document)
        namespace = {}
        exec(compile(result.output, "<generated>", "exec"), namespace)
        return result, namespace

    return load


@pytest.mark.parametrize("reverse", [False, True])
def test_colliding_columns_preserve_values_and_keys(load_models, reverse):
    names = ["gross.weight", 'gross"weight', "gross_weight", "gross_weight_2"]
    if reverse:
        names.reverse()
    fields = []
    for name in names:
        quoted = '"' + name.replace('"', '""') + '"'
        fields.append(
            dict(_field(name, expression=_expr(quoted)), description=f"About {name}")
        )
    document = _doc("parcel", "parcel", fields, primary_key=["gross.weight"])
    result, models = load_models(document)
    parcel = models["Parcel"]
    table = parcel.__table__
    assert list(table.columns.keys()) == names
    assert list(table.primary_key.columns.keys()) == ["gross.weight"]

    # Neither a generated base nor its first suffix may steal an authored name.
    attrs = {p.columns[0].name: p.key for p in parcel.__mapper__.column_attrs}
    assert attrs["gross_weight"] == "gross_weight"
    assert attrs["gross_weight_2"] == "gross_weight_2"
    assert _issues_of(result, ConverterIssueType.IDENTIFIER_SANITIZED) == {
        f"parcel.{name} -> {attrs[name]}" for name in ("gross.weight", 'gross"weight')
    }
    for name, attr in attrs.items():
        assert getattr(parcel, attr + "_description") == f"About {name}"

    with create_engine("sqlite://").begin() as conn:
        table.create(conn)
        conn.execute(table.insert(), dict(zip(names, [71, 13, 29, 41])))
        columns = [getattr(parcel, attrs[name]) for name in names]
        assert conn.execute(select(*columns)).one() == (71, 13, 29, 41)


@pytest.mark.parametrize(
    "names",
    [
        ["class", "class_"],
        ["1st", "_1st"],
        ["金額", "重量"],
        ["Column", "units"],
        ["units", "units_description"],
        ["units_description", "units"],
    ],
)
def test_column_attributes_do_not_shadow_each_other_or_metadata(load_models, names):
    fields = [_field("id")] + [dict(_field(n), description=n) for n in names]
    _, models = load_models(_doc("item", "item", fields))
    item = models["Item"]
    assert list(item.__table__.columns.keys()) == ["id", *names]
    for prop in item.__mapper__.column_attrs:
        if prop.key != "id":
            assert getattr(item, prop.key + "_description") == prop.columns[0].name


def test_columns_leave_mapper_and_implicit_metadata_available(load_models):
    names = [
        "metadata",
        "registry",
        "units",
        "units_synonyms",
        "units_is_time_dimension",
    ]
    fields = [_field("id")] + [_field(n) for n in names]
    _, models = load_models(_doc("stock", "stock", fields))
    stock = models["Stock"]
    base = models["SemanticDeclarativeBase"]
    assert stock.metadata is base.metadata
    assert stock.registry is base.registry
    assert list(stock.__table__.columns.keys()) == ["id", *names]
    table = base.sync_semantic_layer().tables["stock"]
    units = next(column for column in table.columns if column.name == "units")
    assert not units.synonyms
    assert not units.is_time_dimension


@pytest.mark.parametrize("method", ["get_semantic_bridge", "sync_semantic_layer"])
def test_columns_preserve_semantic_base_methods(load_models, method):
    fields = [_field("id"), _field(method), _field(method + "_2")]
    result, models = load_models(_doc("stock", "stock", fields))
    stock = models["Stock"]
    assert list(stock.__table__.columns.keys()) == ["id", method, method + "_2"]
    assert _issues_of(result, ConverterIssueType.IDENTIFIER_SANITIZED) == {
        f"stock.{method} -> {method}_3"
    }
    assert stock.get_semantic_bridge() is not None
    table = stock.sync_semantic_layer().tables["stock"]
    assert [c.name for c in table.columns] == ["id", method + "_3", method + "_2"]


def test_time_dimension_follows_the_renamed_attribute(load_models):
    document = _doc(
        "events",
        "events",
        [_field("id"), _field("event-date", "Date"), _field("event_date")],
    )
    data = document.model_dump()
    data["datasets"][0]["nonportable_extensions"] = [
        {"vendor_name": "SEMANTIDO", "data": {"time_dimension": "event-date"}}
    ]
    _, models = load_models(OssieSemanticModel.model_validate(data))
    layer = models["SemanticDeclarativeBase"].sync_semantic_layer()
    table = layer.tables["events"]
    assert table.time_dimension == "event_date_2"
    assert models["Events"].event_date_2.property.columns[0].name == "event-date"
    assert [c.name for c in table.columns if c.is_time_dimension] == ["event_date_2"]


def test_column_attributes_are_scoped_to_each_dataset(load_models):
    document = _doc("left", "left_table", [_field("id"), _field("a-b"), _field("a b")])
    document.datasets.extend(
        _doc("right", "right_table", [_field("id"), _field("a b")]).datasets
    )
    _, models = load_models(document)
    assert list(models["Left"].__mapper__.column_attrs.keys()) == ["id", "a_b", "a_b_2"]
    assert list(models["Right"].__mapper__.column_attrs.keys()) == ["id", "a_b"]


def test_foreign_key_value_is_repr_escaped():
    # A quote in the authored reference must not break or inject into the source.
    document = _doc(
        "t",
        "t",
        [
            _field("id"),
            _field("ref", extension={"references": 'evil".id'}),
        ],
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    assert 'ForeignKey(\'evil".id\')' in result.output


def test_class_name_preserves_casing_and_avoids_collision():
    document = OssieSemanticModel.model_validate(
        {
            "name": "m",
            "datasets": [
                {
                    "name": n,
                    "source": n,
                    "primary_key": ["id"],
                    "fields": [_field("id")],
                }
                for n in ("LEI_data", "a_b", "A_b")
            ],
        }
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")

    assert "class LEIData(" in result.output  # tail casing kept, not "LeiData"
    assert "class AB(" in result.output
    assert "class AB_2(" in result.output  # collision disambiguated


def test_schema_is_derived_from_source():
    document = _doc("orders", "analytics.public.orders", [_field("id")])
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    assert "__tablename__ = 'orders'" in result.output
    assert "__table_args__ = ({\"schema\": 'public'},)" in result.output


def test_missing_primary_key_is_synthesized_and_reported():
    document = _doc(
        "t", "t", [_field("a"), _field("b", datatype="String")], primary_key=None
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    assert "a = Column(Integer, primary_key=True)" in result.output
    assert _issues_of(result, ConverterIssueType.MISSING_PRIMARY_KEY) == {"t:a"}


def test_missing_dataset_description_is_synthesized_and_reported():
    # description is optional on an Ossie dataset but required by
    # semantic_table(); a description-less dataset must still produce a module
    # that imports, not a missing-argument TypeError.
    document = _doc("desc_less", "DESC_LESS_TBL", [_field("id")])
    result = ossie_to_semantido_source(document)
    exec(compile(result.output, "<generated>", "exec"), {})  # import must succeed
    assert _issues_of(result, ConverterIssueType.MISSING_DESCRIPTION) == {"desc_less"}


def test_unknown_privacy_level_reported_not_emitted():
    document = _doc(
        "t",
        "t",
        [
            _field("id"),
            _field(
                "secret",
                datatype="String",
                extension={"privacy_level": "TOP_SECRET", "data_type": "VARCHAR"},
            ),
        ],
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    assert "PrivacyLevel." not in result.output
    assert _issues_of(result, ConverterIssueType.UNKNOWN_PRIVACY_LEVEL) == {
        "t.secret:TOP_SECRET"
    }


def test_unknown_time_grain_reported_not_emitted():
    document = _doc(
        "t",
        "t",
        [
            _field("id"),
            _field(
                "ts",
                datatype="DateTime",
                extension={"time_grain": "FORTNIGHT", "data_type": "TIMESTAMP"},
            ),
        ],
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    assert "TimeGrain." not in result.output
    assert _issues_of(result, ConverterIssueType.UNKNOWN_TIME_GRAIN) == {
        "t.ts:FORTNIGHT"
    }


def test_computed_expression_is_reported():
    document = _doc(
        "t",
        "t",
        [
            _field("id"),
            _field("email_lower", datatype="String", expression=_expr("LOWER(email)")),
        ],
    )
    result = ossie_to_semantido_source(document)
    assert _issues_of(result, ConverterIssueType.NON_ANSI_EXPRESSION_DROPPED) == {
        "t.email_lower"
    }


def test_qualified_column_and_computed_suffix_are_distinct():
    document = _doc(
        "t",
        "t",
        [
            _field("id"),
            _field("金額", expression=_expr("売上.金額")),
            _field("x$1", expression=_expr("t.x$1")),
            _field("subtotal", expression=_expr("1 + 売上.subtotal")),
            _field("a.b", expression=_expr('"table.name"."a.b"')),
            _field("a`b", expression=_expr("`t`.`a``b`")),
            _field("amount", expression=_expr("1 + t.amount")),
            _field("other", expression=_expr('"a.other"')),
        ],
    )
    result = ossie_to_semantido_source(document)
    assert _issues_of(result, ConverterIssueType.NON_ANSI_EXPRESSION_DROPPED) == {
        "t.amount", "t.other", "t.subtotal"
    }


def test_portable_sql_only_expression_is_handled():
    # A field may carry only the top-level portable `sql` and no dialects at
    # all; reading it must not require a dialects list to iterate.
    document = _doc(
        "t",
        "t",
        [
            _field("id", expression={"sql": "id"}),
            _field("email_lower", datatype="String", expression={"sql": "LOWER(email)"}),
        ],
    )
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    # A bare column ref stays a plain Column; a computed one is still reported.
    assert "id = Column(Integer, primary_key=True)" in result.output
    assert _issues_of(result, ConverterIssueType.NON_ANSI_EXPRESSION_DROPPED) == {
        "t.email_lower"
    }


def _dialects(*entries):
    return {
        "nonportable_dialects": [
            {"dialect": dialect, "expression": expression}
            for dialect, expression in entries
        ]
    }


def test_ossie_sql_2026_entry_alone_is_opaque():
    # An OSSIE_SQL_2026 entry in nonportable_dialects is opaque (apache/ossie#868):
    # with no top-level sql and no ANSI_SQL entry the field has no readable form.
    document = _doc(
        "t",
        "t",
        [
            _field("id", expression={"sql": "id"}),
            _field(
                "amount",
                expression=_dialects(("OSSIE_SQL_2026", "amount")),
            ),
        ],
    )
    result = ossie_to_semantido_source(document)
    assert _issues_of(result, ConverterIssueType.NON_ANSI_EXPRESSION_DROPPED) == {
        "t.amount"
    }


def test_ossie_sql_2026_entry_does_not_override_the_ansi_entry():
    # The opaque OSSIE_SQL_2026 entry is not read, so a plain ANSI_SQL entry
    # decides and nothing is dropped.
    document = _doc(
        "t",
        "t",
        [
            _field("id", expression={"sql": "id"}),
            _field(
                "email_lower",
                datatype="String",
                expression=_dialects(
                    ("ANSI_SQL", "email_lower"), ("OSSIE_SQL_2026", "LOWER(email)")
                ),
            ),
        ],
    )
    result = ossie_to_semantido_source(document)
    assert _issues_of(result, ConverterIssueType.NON_ANSI_EXPRESSION_DROPPED) == set()


def test_top_level_sql_is_authoritative_over_dialect_entries():
    # Guard: a plain top-level sql decides, whatever the dialect entries say.
    document = _doc(
        "t",
        "t",
        [
            _field("id", expression={"sql": "id"}),
            _field(
                "amount",
                expression={
                    "sql": "amount",
                    "nonportable_dialects": [
                        {"dialect": "OSSIE_SQL_2026", "expression": "LOWER(amount)"},
                        {"dialect": "ANSI_SQL", "expression": "LOWER(amount)"},
                    ],
                },
            ),
        ],
    )
    result = ossie_to_semantido_source(document)
    assert _issues_of(result, ConverterIssueType.NON_ANSI_EXPRESSION_DROPPED) == set()


# --- registry hardening ----------------------------------------------------


def test_registry_unknown_relation_kind_reported():
    issues = []
    _emit_registry(
        {
            "concepts": {
                "a": {"definition": "A", "relations": [{"relation": "bogus", "concept": "b"}]},
                "b": {"definition": "B"},
            }
        },
        issues,
    )
    assert any(
        i.issue_type is ConverterIssueType.REGISTRY_RELATION_UNKNOWN_KIND for i in issues
    )


def test_registry_self_relation_reported():
    issues = []
    _emit_registry(
        {
            "concepts": {
                "a": {"definition": "A", "relations": [{"relation": "same_as", "concept": "a"}]}
            }
        },
        issues,
    )
    assert any(
        i.issue_type is ConverterIssueType.REGISTRY_RELATION_UNRESOLVED
        and i.element_name == "a:same_as:a"
        for i in issues
    )


def test_registry_unknown_mapping_helper_reported():
    issues = []
    _emit_registry(
        {
            "concepts": {
                "a": {
                    "definition": "A",
                    "mappings": [
                        {"relation": "board_match", "source": "x", "target": "y"}
                    ],
                }
            }
        },
        issues,
    )
    assert any(
        i.issue_type is ConverterIssueType.REGISTRY_MAPPING_UNKNOWN for i in issues
    )
