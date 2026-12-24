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

"""Editing a key must override its imported representation."""

import pytest

from ossie_omni import convert_omni_to_ossie, convert_ossie_to_omni
from ossie_omni._common import dump_yaml, load_yaml


def _model(sql="${a.mass}=${b.mass}", kind="many_to_one", **aliases):
    views = {
        f"views/{name}.view.yaml": dump_yaml({
            "schema": "public", "table_name": name,
            "dimensions": {"mass": {}, "fee": {}, "id": {}},
            "custom_compound_primary_key_sql": [f"${{{name}.mass}}", f"${{{name}.fee}}"],
        }) for name in ("a", "b")
    }
    views["relationships.yaml"] = dump_yaml([{
        "join_from_view": "a", "join_to_view": "b", "on_sql": sql,
        "relationship_type": kind, **aliases,
    }])
    return load_yaml(convert_omni_to_ossie(views))


def _export(model):
    files = convert_ossie_to_omni(dump_yaml(model))
    return {name: load_yaml(text) for name, text in files.items()}


@pytest.mark.parametrize("key", [None, ["fee"], ["fee", "id"], ["fee", "mass"]])
def test_edited_compound_key(key):
    model = _model()
    a = next(ds for ds in model["datasets"] if ds["name"] == "a")
    if key:
        a["primary_key"] = key
    else:
        del a["primary_key"]
    views = _export(model)
    assert views["views/b.view.yaml"]["custom_compound_primary_key_sql"] == ["${b.mass}", "${b.fee}"]
    view = views["views/a.view.yaml"]
    assert view.get("custom_compound_primary_key_sql") == (key if key and len(key) > 1 else None)
    assert [k for k, v in view["dimensions"].items() if v.get("primary_key")] == (
        ["fee"] if key == ["fee"] else []
    )


@pytest.mark.parametrize("sql", ["${a.mass} = ${b.mass}", "${a.mass}=${b.mass}", "${b.mass} = ${a.mass}"])
@pytest.mark.parametrize("kind", ["many_to_one", "one_to_many"])
def test_editing_one_endpoint_is_independent_of_the_original_spacing_and_order(sql, kind):
    model = _model(sql, kind)
    assert _export(model)["relationships.yaml"][0]["on_sql"] == sql
    rel = model["relationships"][0]
    rel["from_columns"] = ["fee"]
    entry = _export(model)["relationships.yaml"][0]
    assert entry["relationship_type"] == kind
    assert entry["on_sql"] == ("${a.fee} = ${b.mass}" if kind == "many_to_one" else "${a.mass} = ${b.fee}")


def test_edit_preserves_aliases_and_all_join_pairs():
    model = _model("${lhs.mass}=${rhs.mass}", join_from_view_as="lhs", join_to_view_as="rhs")
    model["relationships"][0].update(from_columns=["fee", "id"], to_columns=["id", "fee"])
    files = _export(model)
    join = files["relationships.yaml"][0]
    assert join["on_sql"] == "${lhs.fee} = ${rhs.id} AND ${lhs.id} = ${rhs.fee}"
    again = load_yaml(convert_omni_to_ossie({name: dump_yaml(v) for name, v in files.items()}))
    assert again["relationships"][0]["from_columns"] == ["fee", "id"]
    assert again["relationships"][0]["to_columns"] == ["id", "fee"]


def test_legacy_stash_without_the_imported_columns_still_round_trips():
    model = _model()
    for obj in model["datasets"] + model["relationships"]:
        for ext in obj.get("nonportable_extensions", []):
            ext["data"].pop("imported_primary_key", None)
            ext["data"].pop("imported_join", None)
    files = _export(model)
    assert files["relationships.yaml"][0]["on_sql"] == "${a.mass}=${b.mass}"
    assert files["views/a.view.yaml"]["custom_compound_primary_key_sql"] == ["${a.mass}", "${a.fee}"]
    model["datasets"][0]["primary_key"] = ["fee", "id"]
    model["relationships"][0].update(from_columns=["fee"], to_columns=["fee"])
    edited = _export(model)
    assert edited["relationships.yaml"][0]["on_sql"] == "${a.fee} = ${b.fee}"
    assert edited["views/a.view.yaml"]["custom_compound_primary_key_sql"] == ["fee", "id"]
