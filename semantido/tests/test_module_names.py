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

import pytest
import semantido
from sqlalchemy import create_engine, select
from sqlalchemy.orm import DeclarativeBase

from ossie import OssieSemanticModel
from ossie_semantido.ossie_to_semantido import ossie_to_semantido_source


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
