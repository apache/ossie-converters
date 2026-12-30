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


"""Generated models must not shadow imports used by other models."""

import ast

import pytest
import semantido
from sqlalchemy import create_engine, select
from sqlalchemy.orm import DeclarativeBase

from ossie import OssieSemanticModel
from ossie_semantido.ossie_to_semantido import (
    _IMPORTED_NAMES,
    ossie_to_semantido_source,
)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name,symbol", [
    ("column", "Column"), ("Column", "Column"), ("integer", "Integer"),
    ("string", "String"), ("semantic_declarative_base", "SemanticDeclarativeBase"),
    ("privacy_level", "PrivacyLevel"), ("time_grain", "TimeGrain"),
])
def test_model_names_leave_imports_available(monkeypatch, reverse, name, symbol):
    class Base(semantido.SemanticBase, DeclarativeBase):
        pass

    monkeypatch.setattr(semantido, "SemanticDeclarativeBase", Base)
    datasets = [
        {
            "name": n, "source": f"{n}_raw", "primary_key": ["id"],
            "fields": [
                {"name": "id", "datatype": "Integer", "expression": {"sql": "id"}},
                {"name": "note", "datatype": "String", "expression": {"sql": "note"}},
            ],
        }
        for n in (name, "parcel")
    ]
    if reverse:
        datasets.reverse()
    model = OssieSemanticModel.model_validate({"name": "shop", "datasets": datasets})
    namespace = {}
    exec(compile(ossie_to_semantido_source(model).output, "<models>", "exec"), namespace)
    assert namespace[symbol] is not namespace[f"{symbol}_2"]
    assert namespace["SemanticDeclarativeBase"] is Base
    assert namespace[f"{symbol}_2"].__tablename__ == f"{name}_raw"
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        for dataset in datasets:
            table = Base.metadata.tables[dataset["source"]]
            connection.execute(table.insert().values(id=1, note=dataset["name"]))
            assert connection.execute(select(table.c.note)).scalar_one() == dataset["name"]


def test_every_import_is_reserved_from_class_names():
    """A module using every optional import imports exactly the reserved names."""
    semantido_ext = {"vendor_name": "SEMANTIDO"}
    registry = {
        "namespace": "shop",
        "sources": {"schema": {"namespace": "https://schema.org/", "version": "29.0"}},
        "concepts": {"sku": {"definition": "Stock keeping unit."}},
    }
    fields = [
        {"name": n, "datatype": "Integer", "expression": {"sql": n}}
        for n in ("id", "variant_id", "parent_id", "parent_variant_id", "owner_id")
    ]
    model = OssieSemanticModel.model_validate(
        {
            "name": "shop",
            "nonportable_extensions": [
                {**semantido_ext, "data": {"concept_registry": registry}}
            ],
            "datasets": [
                {
                    "name": "parent",
                    "source": "parent",
                    "primary_key": ["id", "variant_id"],
                    "fields": fields[:2],
                },
                {
                    "name": "child",
                    "source": "child",
                    "primary_key": ["id"],
                    "fields": fields,
                    "nonportable_extensions": [
                        {**semantido_ext, "data": {"unique_keys": [["variant_id"]]}}
                    ],
                },
            ],
            "relationships": [
                {
                    "name": "child_parent",
                    "from": "child",
                    "to": "parent",
                    "from_columns": ["parent_id", "parent_variant_id"],
                    "to_columns": ["id", "variant_id"],
                },
                {
                    "name": "child_owner",
                    "from": "child",
                    "to": "parent",
                    "from_columns": ["owner_id"],
                    "to_columns": ["id"],
                },
            ],
        }
    )
    tree = ast.parse(ossie_to_semantido_source(model).output)
    imported = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert imported == _IMPORTED_NAMES
