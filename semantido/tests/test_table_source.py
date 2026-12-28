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

"""Dataset sources with quoted names, in both directions."""

import re
import sqlite3
from pathlib import Path

import pytest
import semantido
from ossie import OssieSemanticModel
from semantido.generators import semantic_bridge
from semantido.generators.semantic_layer import SemanticLayer, Table
from sqlalchemy.exc import NoReferencedTableError
from sqlalchemy.orm import DeclarativeBase

from ossie_semantido.constants import VENDOR_NAME
from ossie_semantido.ossie_to_semantido import (
    _parse_source,
    ossie_to_semantido_source,
)
from ossie_semantido.semantido_to_ossie import semantic_layer_to_ossie


def _document(sources, relationships=(), columns=None, references=None):
    def field(name):
        return {"name": name, "datatype": "Integer", "expression": {"sql": name}}

    def fields(dataset):
        names = (columns or {}).get(dataset, ["id", "k", "k2"])
        found = {name: field(name) for name in names}
        if references and dataset == "line":
            found["k"]["nonportable_extensions"] = [
                {"vendor_name": VENDOR_NAME, "data": {"references": references}}
            ]
        return list(found.values())

    return OssieSemanticModel.model_validate(
        {
            "name": "m",
            "datasets": [
                {
                    "name": name,
                    "source": source,
                    "description": name,
                    "primary_key": [fields(name)[0]["name"]],
                    "fields": fields(name),
                }
                for name, source in sources.items()
            ],
            "relationships": [
                {
                    "name": f"{from_dataset}_{to}",
                    "from": from_dataset,
                    "to": to,
                    "from_columns": from_columns,
                    "to_columns": to_columns,
                }
                for from_dataset, to, from_columns, to_columns in relationships
            ],
        }
    )


def _reported(result, issue_type):
    return [i.element_name for i in result.issues if i.issue_type.value == issue_type]


def _description(mapper):
    return getattr(mapper.class_, "__semantic_description__", "")


@pytest.fixture
def load(monkeypatch):
    """Run a generated module against its own base and return the synced layer.

    Where tables share a name, semantido keeps one. ``reverse`` changes which.
    """

    def _load(source, reverse=False):
        class Base(semantido.SemanticBase, DeclarativeBase):
            pass

        def _sorted(items, key=None):
            if key is None:
                return sorted(items)
            items = sorted(items, key=lambda m: _description(m), reverse=reverse)
            return sorted(items, key=key)

        _load.registry = Base.registry
        monkeypatch.setattr(semantic_bridge, "sorted", _sorted, raising=False)
        monkeypatch.setattr(semantido, "SemanticDeclarativeBase", Base)
        exec(compile(source, "<generated>", "exec"), {"__name__": "generated"})
        return Base.sync_semantic_layer()

    def _targets(child):
        """Every foreign key column of a dataset, with the dataset and column it finds."""
        tables = {_description(m): m.local_table for m in _load.registry.mappers}
        descriptions = {table: name for name, table in tables.items()}
        return sorted(
            (key.parent.name, descriptions[key.column.table], key.column.name)
            for key in tables[child].foreign_keys
        )

    _load.targets = _targets
    return _load


@pytest.mark.parametrize(
    ("source", "schema", "table"),
    [
        ('commerce.sales."cube"', "sales", "cube"),
        ("`commerce`.`sales`.`cube`", "sales", "cube"),
        ("[commerce].[sales].[order.items]", "sales", "order.items"),
        ('commerce.sales."order.items"', "sales", "order.items"),
        ('"my-schema"."my-table"', "my-schema", "my-table"),
        ('"select".sales."order.items"', "sales", "order.items"),
        # Without quotes, or not a table reference: split on every dot.
        ("s. t", "s", " t"),
        ("a .b", "a ", "b"),
        ("  orders", None, "  orders"),
        ("SELECT(1)", None, "SELECT(1)"),
        ('SELECT-1."x"', "SELECT-1", '"x"'),
        ('select-a."x"', "select-a", '"x"'),
        ('selected."x"', "selected", "x"),
        ('select * from "x"."y"', 'select * from "x"', '"y"'),
        ('SELECT/**/a/**/FROM/**/s."t"', "SELECT/**/a/**/FROM/**/s", '"t"'),
        ('s."oops', "s", '"oops'),
        ("s.[a.b", "[a", "b"),
        # A name that contains quotes around it keeps the outer ones.
        ('s."""x"""', "s", '"""x"""'),
        # Converting back could not restore these quotes, so they stay as before.
        ('s."orders (old)"', "s", '"orders (old)"'),
        ('s."order items"', "s", '"order items"'),
        ("s.[a]]b]", "s", "[a]]b]"),
        ('"sales.eu".orders', 'eu"', "orders"),
    ],
)
def test_generated_table_and_schema(source, schema, table):
    output = ossie_to_semantido_source(_document({"t": source})).output
    assert f"__tablename__ = {table!r}\n" in output
    table_args = f'__table_args__ = ({{"schema": {schema!r}}},)'
    assert (table_args in output) == bool(schema)


@pytest.mark.parametrize(
    "source",
    [
        's."order.items"',
        's."order"',
        's."orders archived"',
        's."a""b"',
        '"my-schema".orders',
        's."my-table"',
        '"my-schema"."my-table"',
        '"my-db"."order.items"',
        'select."order.items"',
        's."orders (old)"',
        's."""x"""',
        's."[x]"',
        "s. t",
        "a .b",
        "  orders",
        "s.orders ",
        "SELECT(1)",
        'SELECT-1."x"',
        "/* report */ SELECT * FROM a.b",
        "s3://bucket/orders",
        "s.fn(1)",
        "s.orders AS o",
        "s.orders o",
        "s.orders NOT INDEXED",
        "s.orders /* live */",
        "default.orders",
    ],
)
def test_source_is_unchanged_after_three_round_trips(load, source):
    document = _document({"t": source})
    for _ in range(3):
        layer = load(ossie_to_semantido_source(document).output)
        document = semantic_layer_to_ossie(layer, "m").output
        assert document.datasets[0].source == source


@pytest.mark.parametrize(
    ("source", "reported"),
    [
        ('s."Orders"', ["t"]),
        ('"sales.eu".orders', ["t"]),
        ("s.`order.items`", ["t"]),
        ("s.order", ["t"]),
        ('"select".orders', ["t"]),
        ("s.my-orders", ["t"]),
        # More than the database name is lost.
        ('db.."Orders"', ["t"]),
        ("server.db.sales.orders", ["t"]),
        ("select * from db.sales.orders", ["t"]),
        ('select * from sales."order.items"', ["t"]),
        ("(select * from a.b.c)", ["t"]),
        ('sales."order.items" o', ["t"]),
        # semantido never returns the database name.
        ("db.sales.orders", []),
        ("my-project.sales.orders", []),
        ('my-project.sales."order.items"', []),
        ('"commerce".sales.orders', []),
        ('s."order.items"', []),
        ("s.orders", []),
        ('select * from "x"."y"', []),
    ],
)
def test_source_that_comes_back_differently_is_reported(source, reported):
    result = ossie_to_semantido_source(_document({"t": source}))
    assert _reported(result, "SOURCE_NOT_PRESERVED") == reported


def test_query_still_runs_after_a_round_trip(load):
    query = 'SELECT-1."x"'
    layer = load(ossie_to_semantido_source(_document({"t": query})).output)
    returned = semantic_layer_to_ossie(layer, "m").output.datasets[0].source
    connection = sqlite3.connect(":memory:")
    assert connection.execute(returned).fetchall() == [(-1.0,)]


@pytest.mark.parametrize(
    ("sources", "tables"),
    [
        # semantido keeps one table per table name, so quotes keep these apart as before.
        (('a."orders"', "b.orders"), ["'\"orders\"'", "'orders'"]),
        (('a."orders"', "orders"), ["'\"orders\"'", "'orders'"]),
        # SQLAlchemy sees both of these as a.b.c.
        (('"a.b".c', 'a."b.c"'), ["'c'", "'c\"'"]),
        (("a.b", '"a.b"'), ["'b'", "'b\"'"]),
        (('a."orders"', "b.lines"), ["'orders'", "'lines'"]),
    ],
)
def test_quotes_stay_where_two_tables_would_become_one(load, sources, tables):
    output = ossie_to_semantido_source(_document(dict(zip("xy", sources)))).output
    assert re.findall("__tablename__ = (.*)", output) == tables
    assert len(load(output).tables) == 2


@pytest.mark.parametrize(
    ("schema", "table", "source"),
    [
        ("db.sales", "orders", "db.sales.orders"),
        ("my-project.sales", "orders", "my-project.sales.orders"),
        ("sales", "order.items", 'sales."order.items"'),
        # Quotes would not help: the next export reads schema sales in any case.
        ("db.sales", "order.items", "db.sales.order.items"),
    ],
)
def test_schema_with_database(schema, table, source):
    layer = SemanticLayer({table: Table(table, "", [], ["id"], schema=schema)}, [])
    assert semantic_layer_to_ossie(layer, "m").output.datasets[0].source == source


def test_query_does_not_affect_other_datasets():
    sources = {"x": "SELECT 1", "y": 's."order.items"'}
    output = ossie_to_semantido_source(_document(sources)).output
    assert "__tablename__ = 'order.items'" in output


def test_foreign_keys_to_a_table_name_with_a_dot(load):
    relationships = [
        ("line", "parent", ["k"], ["id"]),
        ("line", "parent", ["k", "k2"], ["id", "k"]),
        ("line", "third", ["k2"], ["id"]),
    ]
    sources = {"line": "s.line", "parent": 's."order.header"', "third": "s.header"}
    source = ossie_to_semantido_source(_document(sources, relationships)).output
    document = semantic_layer_to_ossie(load(source), "m").output
    found = [
        (rel.to, rel.from_columns, rel.to_columns) for rel in document.relationships
    ]
    assert sorted(found) == [
        ("header", ["k2"], ["id"]),
        ("order.header", ["k"], ["id"]),
        ("order.header", ["k", "k2"], ["id", "k"]),
    ]


@pytest.mark.parametrize("columns", [["k"], ["k", "k2"]])
@pytest.mark.parametrize("child", ["lines", "s.lines"])
@pytest.mark.parametrize(
    ("target", "other", "found"),
    [
        ('a."orders"', "orders", '"orders"'),
        ("a.orders", '"orders"', "orders"),
        ('a."orders"', "b.orders", '"orders"'),
    ],
)
def test_foreign_key_is_not_redirected(load, target, other, found, child, columns):
    sources = {"line": child, "parent": target, "other": other}
    relationships = [("line", "parent", columns, ["id", "k"][: len(columns)])]
    output = ossie_to_semantido_source(_document(sources, relationships)).output
    document = semantic_layer_to_ossie(load(output), "m").output
    assert [rel.to for rel in document.relationships] == [found]


@pytest.mark.parametrize(
    "target", ['"sales.eu".orders', 'db.s."order.items"', '"my-db"."order.items"']
)
def test_foreign_key_still_finds_its_table_after_three_round_trips(load, target):
    document = _document(
        {"line": "s.lines", "parent": target}, [("line", "parent", ["k"], ["id"])]
    )
    for _ in range(3):
        layer = load(ossie_to_semantido_source(document).output)
        document = semantic_layer_to_ossie(layer, "m").output
        (relationship,) = document.relationships
        assert relationship.to in {d.name for d in document.datasets} - {"lines"}


@pytest.mark.parametrize(
    ("source", "reference", "expected"),
    [
        ("orders", "orders", "orders"),
        ('"orders"', '"orders"', "orders"),
        ("db.s.orders", "s.orders.id", "s.orders.id"),
        ("db.s.orders", "db.s.orders.id", "db.s.orders.id"),
        ('db.s."orders"', 's."orders".id', "s.orders.id"),
        # Earlier versions named this table items" in schema "order.
        ('db.s."order.items"', '"order.items".id', "s.order.items.id"),
        ("s.orders", "elsewhere.id", "elsewhere.id"),
    ],
)
def test_reference_in_the_extension_names_the_generated_table(
    source, reference, expected
):
    document = _document({"line": "s.lines", "parent": source}, references=reference)
    output = ossie_to_semantido_source(document).output
    assert f"ForeignKey({expected!r})" in output


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other_columns", [["id", "k"], ["k", "k2"]])
@pytest.mark.parametrize(
    "columns", [["k"], ["k", "k2"], None], ids=["single", "composite", "extension"]
)
@pytest.mark.parametrize(
    ("parent", "other"),
    [
        # Without quotes, the next export would take the second source for eu.orders.
        ('"eu.orders"', '"sales.eu".orders'),
        ('"sales.eu".orders', '"eu.orders"'),
        ('a."orders"', "orders"),
        ("a.orders", '"orders"'),
        ('a."order"', "a.order"),
        ("a.order", 'b."order"'),
        ('b."c"""', '"a.b.c"'),
        # The other table does not get in the way here.
        ('s."order.header"', "s.header"),
        ('b."c.d"', "b.c.d"),
    ],
)
def test_foreign_key_keeps_its_table_and_column_over_three_round_trips(
    load, parent, other, columns, other_columns, reverse
):
    table, schema = _parse_source(parent, keep_quotes=True)
    reference = f"{schema}.{table}.id" if schema else f"{table}.id"
    document = _document(
        {"line": "s.lines", "parent": parent, "other": other},
        [("line", "parent", columns, ["id", "k"][: len(columns)])] if columns else [],
        {"parent": ["id", "k"], "other": other_columns},
        None if columns else reference,
    )
    pairs = list(zip(columns or ["k"], ["id", "k"]))
    for trip in range(3):
        layer = load(ossie_to_semantido_source(document).output, reverse)
        assert len(load.registry.mappers) == 3
        # semantido also gives the columns of a composite key as references, so from the
        # second export on, each of them has a key of its own as well.
        repeated = 2 if trip and len(pairs) == 2 else 1
        expected = [(name, "parent", target) for name, target in pairs] * repeated
        assert load.targets("line") == sorted(expected)

        document = semantic_layer_to_ossie(layer, "m").output
        names = {dataset.description: dataset.name for dataset in document.datasets}
        found = [(r.to, r.from_columns, r.to_columns) for r in document.relationships]
        keys = [([name], [target]) for name, target in pairs]
        if len(pairs) == 2:
            keys = [(["k", "k2"], ["id", "k"])] + (keys if trip else [])
        assert sorted(found) == sorted((names["parent"], *key) for key in keys)


@pytest.mark.parametrize(
    "sources",
    [
        ("a.order", 'a."order"'),
        ("a.b", '"a.b"'),
        # Keeping the quotes in only the last two would give two tables sales.items".
        ('sales."items"""', 'a."foo.sales.items"', '"a.foo.sales".items'),
        # The next export reads schema b in the first one, which gives b.c twice.
        ('"x.b".c', "`b.c`", '"order.c"'),
    ],
)
def test_no_table_is_lost_over_three_round_trips(load, sources):
    document = _document(dict(zip("xyz", sources)))
    for _ in range(3):
        layer = load(ossie_to_semantido_source(document).output)
        assert len(layer.tables) == len(sources)
        document = semantic_layer_to_ossie(layer, "m").output


@pytest.mark.parametrize("reverse", [False, True])
def test_source_is_reported_if_a_dropped_table_had_the_only_quotes(load, reverse):
    sources = {"a": "x.t", "b": '"y".t', "c": 'z."t"', "line": "s.order"}
    exported = ossie_to_semantido_source(_document(sources))
    layer = load(exported.output, reverse)
    returned = {ds.source for ds in semantic_layer_to_ossie(layer, "m").output.datasets}
    assert returned & {"s.order", 's."order"'}
    assert "line" in _reported(exported, "SOURCE_NOT_PRESERVED")


def test_source_that_keeps_its_text_is_not_reported():
    sources = {"a": 'x."t"', "b": 'y."t"', "line": "s.lines", "query": "SELECT 1"}
    result = ossie_to_semantido_source(_document(sources))
    assert _reported(result, "SOURCE_NOT_PRESERVED") == []


@pytest.mark.parametrize("character", ["\n", "\r", "\0"])
def test_line_break_in_a_name_does_not_end_the_comment(load, character):
    data = _document({"x": 's."Orders"'}).model_dump(
        by_alias=True, exclude_none=True, mode="json"
    )
    data["datasets"][0]["name"] = f"x{character}raise SystemExit"
    result = ossie_to_semantido_source(OssieSemanticModel.model_validate(data))
    assert "#   SOURCE_NOT_PRESERVED: x raise SystemExit\n" in result.output
    load(result.output)


def test_schema_that_is_lost_because_the_quotes_stay_is_reported():
    sources = {"a": '"orders (old)"', "b": 'sales."order.items"', "c": "x.y.z"}
    result = ossie_to_semantido_source(_document(sources))
    assert _reported(result, "SOURCE_NOT_PRESERVED") == ["b"]


@pytest.mark.parametrize(
    ("parent", "other", "reference", "column"),
    [
        ("s.orders", "s.orders.id", "s.orders.id", "id"),
        ('s."orders"', 's."orders".id', 's."orders".id', "id"),
        ('db.s."orders"', 's."orders"."id"', 's."orders".id', "id"),
        ('s."order.items"', "s.order.items.id", 's."order.items".id', "id"),
        ("orders", "orders.id", "orders.id", "id"),
        # Without a column, SQLAlchemy takes the one with the name of the key.
        ("orders", "orders.k", "orders", "k"),
        ('"orders"', "s.lines.orders", '"orders"', "k"),
    ],
)
def test_reference_is_not_mistaken_for_the_source_of_another_table(
    load, parent, other, reference, column
):
    # The quotes in the first source make the export rename tables.
    sources = {"line": 's."order"', "parent": parent, "other": other}
    document = _document(sources, references=reference)
    for _ in range(3):
        layer = load(ossie_to_semantido_source(document).output)
        assert load.targets("line") == [("k", "parent", column)]
        document = semantic_layer_to_ossie(layer, "m").output
        names = {dataset.description: dataset.name for dataset in document.datasets}
        (relationship,) = document.relationships
        assert relationship.to == names["parent"]
        assert relationship.to_columns == [column]


@pytest.mark.parametrize(
    "sources",
    [
        ("sales.items", "order.items", 'sales."order.items"'),
        ("orders", "s.orders", '"s.orders"'),
        # The table that is dropped first makes the quotes stay in the first export.
        ("x", "orders.x", 's."orders.x"'),
    ],
)
def test_key_to_a_dropped_table_does_not_move_to_another_one(load, sources):
    # semantido keeps one of the first two, because their table names are the same.
    document = _document(
        dict(zip(["line", "parent", "other"], sources)),
        [("line", "parent", ["k"], ["id"])],
    )
    layer = load(ossie_to_semantido_source(document).output, reverse=True)
    assert load.targets("line") == [("k", "parent", "id")]
    document = semantic_layer_to_ossie(layer, "m").output
    assert {ds.description for ds in document.datasets} == {"line", "other"}
    with pytest.raises(RuntimeError) as error:
        load(ossie_to_semantido_source(document).output)
    assert isinstance(error.value.__cause__, NoReferencedTableError)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("from_columns", "to_columns"), [(["k"], ["id"]), (["k", "k2"], ["id", "k"])]
)
@pytest.mark.parametrize(
    ("source", "to"),
    [
        ('s."order"', 's."order"'),
        ("s.`order`", "s.`order`"),
        ("s.[order]", "s.[order]"),
        ('db.s."order"', 's."order"'),
        ('db.s."order"', 'db.s."order"'),
        ('s."order.items"', 's."order.items"'),
        ('s."order.items"', '"order.items"'),
    ],
)
def test_relationship_can_name_a_table_instead_of_a_dataset(
    load, source, to, from_columns, to_columns, reverse
):
    document = _document(
        {"line": "s.lines", "parent": source, "other": 'x."orders"'},
        [("line", to, from_columns, to_columns)],
    )
    expected = [(a, "parent", b) for a, b in zip(from_columns, to_columns)]
    for _ in range(3):
        layer = load(ossie_to_semantido_source(document).output, reverse=reverse)
        assert sorted(set(load.targets("line"))) == expected
        document = semantic_layer_to_ossie(layer, "m").output


@pytest.mark.parametrize("to", ['s."order"', "s.order", "order"])
def test_dataset_name_wins_over_a_table_name(load, to):
    sources = {"line": "s.lines", to: "x.orders", "other": 's."order"'}
    document = _document(sources, [("line", to, ["k"], ["id"])])
    output = ossie_to_semantido_source(document).output
    assert "__tablename__ = 'order'" in output
    load(output)
    assert load.targets("line") == [("k", to, "id")]


def test_relationship_does_not_find_a_table_by_its_new_name_only(load):
    sources = {"line": "s.lines", "parent": 's."order"'}
    document = _document(sources, [("line", "s.order", ["k"], ["id"])])
    with pytest.raises(RuntimeError) as error:
        load(ossie_to_semantido_source(document).output)
    assert isinstance(error.value.__cause__, NoReferencedTableError)


def test_relationship_column_with_a_dot_is_part_of_the_table_name(load):
    sources = {"line": "s.lines", "parent": 's."order"'}
    document = _document(sources, [("line", "s", ["k"], ['"order".id'])])
    load(ossie_to_semantido_source(document).output)
    assert load.targets("line") == [("k", "parent", "id")]


@pytest.mark.parametrize("source", ["s.orders", 's."orders"'])
@pytest.mark.parametrize("reference", [["s.orders.id"], {"table": "orders"}, 1, True])
def test_reference_that_is_not_text_is_written_as_it_is(source, reference):
    document = _document({"line": "s.lines", "parent": source}, references=reference)
    output = ossie_to_semantido_source(document).output
    assert f"ForeignKey({reference!r})" in output


def test_reference_to_a_source_is_not_mistaken_for_a_name_with_a_dot():
    sources = {"line": "s.lines", "parent": "x.b.c", "other": 'x."b.c"'}
    document = _document(sources, references="x.b.c.id")
    # The table in the third source is x.b.c for SQLAlchemy.
    assert "ForeignKey('b.c.id')" in ossie_to_semantido_source(document).output


def test_quotes_stay_where_two_tables_have_the_same_name_with_and_without_them():
    sources = {"x": 'a."order.items"', "y": 'b."order.items"'}
    output = ossie_to_semantido_source(_document(sources)).output
    assert re.findall("__tablename__ = (.*)", output) == ["'items\"'", "'items\"'"]


def test_quotes_stay_next_to_a_query_that_is_cut_to_quoted_names(load):
    sources = {"x": 's."order.items"', "y": 'SELECT 1 FROM a."b"."c"'}
    result = ossie_to_semantido_source(_document(sources))
    assert _reported(result, "SOURCE_NOT_PRESERVED") == ["x", "y"]
    back = semantic_layer_to_ossie(load(result.output), "m").output
    assert {ds.source for ds in back.datasets} == {'"order.items"', '"b"."c"'}


def test_datasets_with_the_same_name_keep_their_own_table():
    data = _document({"x": "s.first", "y": "s.second"}).model_dump(
        by_alias=True, exclude_none=True, mode="json"
    )
    data["datasets"][1]["name"] = "x"
    output = ossie_to_semantido_source(OssieSemanticModel.model_validate(data)).output
    assert re.findall("__tablename__ = '(.*)'", output) == ["first", "second"]


def test_quotes_stay_in_all_names_or_in_none(load):
    sources = {"x": 'a."orders"', "y": "b.orders", "z": 's."order items"'}
    result = ossie_to_semantido_source(_document(sources))
    names = re.findall("__tablename__ = \"?'(.*)'", result.output)
    assert names == ['"orders"', "orders", '"order items"']
    back = semantic_layer_to_ossie(load(result.output), "m").output
    assert {d.source for d in back.datasets} == set(sources.values())


def test_relationship_target_is_not_mistaken_for_another_source(load):
    # Without quotes, both sources read b.c.d.
    sources = {"line": "s.lines", "parent": 'b."c.d"', "other": "b.c.d"}
    relationships = [("line", "parent", ["k"], ["id"])]
    output = ossie_to_semantido_source(_document(sources, relationships)).output
    document = semantic_layer_to_ossie(load(output), "m").output
    assert [rel.to for rel in document.relationships] == ["c.d"]


def test_module_with_quotes_in_its_names_is_converted_as_before(load):
    # Generated by the converter before it removed quotes, from these sources.
    module = Path(__file__).parent / "fixtures" / "module_with_quotes.py"
    result = semantic_layer_to_ossie(load(module.read_text()), "m")
    sources = {dataset.name: dataset.source for dataset in result.output.datasets}
    assert sources == {
        "lines": "sales.lines",
        '"cube"': 'sales."cube"',
        # It was split into schema "order and table items", so sales is lost.
        'items"': '"order.items"',
        '"region"': '"sales"."region"',
        "[ledger]": "sales.[ledger]",
        "`daily`": "sales.`daily`",
    }
    assert {rel.to for rel in result.output.relationships} == {'"cube"', 'items"'}

    # The foreign keys in this document still name the tables with their quotes.
    layer = load(ossie_to_semantido_source(result.output).output)
    assert {key.references[0] for key in layer.tables["lines"].foreign_keys} == {
        "sales.cube.id",
        "order.items.id",
    }

    connection = sqlite3.connect(":memory:")
    connection.execute("ATTACH DATABASE ':memory:' AS sales")
    connection.execute("CREATE TABLE sales.cube AS SELECT 42 AS id")
    connection.execute('CREATE TABLE sales."""cube""" AS SELECT 99 AS id')
    query = "SELECT id FROM " + sources['"cube"']
    assert connection.execute(query).fetchall() == [(42,)]


def test_quotes_stay_away_if_one_schema_has_a_dot():
    tables = {
        "order": Table("order", "", [], ["id"], schema="s"),
        "orders": Table("orders", "", [], ["id"], schema="db.sales.eu"),
    }
    result = semantic_layer_to_ossie(SemanticLayer(tables, []), "m")
    assert {d.source for d in result.output.datasets} == {
        "s.order",
        "db.sales.eu.orders",
    }
    assert result.issues == []


def test_added_quotes_are_reported():
    tables = {
        "order": Table("order", "", [], ["id"], schema="s"),
        "orders": Table("orders", "", [], ["id"], schema="s"),
    }
    result = semantic_layer_to_ossie(SemanticLayer(tables, []), "m")
    assert [d.source for d in result.output.datasets] == ['s."order"', "s.orders"]
    assert _reported(result, "SOURCE_QUOTED") == ["order"]
