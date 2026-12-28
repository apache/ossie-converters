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

"""Round trips after editing imported primary and relationship keys."""

import pytest
import yaml
from ossie import OssieSemanticModel

from ossie_sigma.ossie_to_sigma import OssieToSigmaConverter
from ossie_sigma.sigma_to_ossie import SigmaToOssieConverter


def _editable_keys(target="b-mass", *, unique_keys=None):
    def table(name):
        return {
            "id": f"table-{name}", "name": name, "kind": "table",
            "source": {"kind": "warehouse-table", "connectionId": "db", "path": ["db", "public", name]},
            "columns": [{"id": f"{name}-{field}", "name": field, "formula": f"[{name}/{raw}]"}
                        for field, raw in (("mass", "weight"), ("fee", "cost"))],
            "uniqueKeys": [f"{name}-mass"],
        }

    a, b, c = map(table, "abc")
    if unique_keys is not None:
        a["uniqueKeys"] = unique_keys
    a["relationships"] = [{
        "id": "r", "name": "buyer", "targetElementId": "table-b",
        "keys": [{"sourceColumnId": "a-mass", "targetColumnId": target}],
    }]
    spec = {"name": "shop", "kind": "data-model", "schemaVersion": 1,
            "pages": [{"id": "p", "name": "page", "elements": [a, b, c]}]}
    return yaml.safe_load(SigmaToOssieConverter().convert(spec).output.to_ossie_yaml())


def _export_keys(doc):
    model = OssieSemanticModel.model_validate(doc)
    spec = OssieToSigmaConverter().convert(model).output
    return {e["name"]: e for e in spec["pages"][0]["elements"]}


@pytest.mark.parametrize("key", [None, ["fee"], ["fee", "mass"]])
def test_primary_key_edit_survives_the_native_snapshot(key):
    doc = _editable_keys()
    ds = doc["datasets"][0]
    if key:
        ds["primary_key"] = key
    else:
        ds.pop("primary_key")
    result = _export_keys(doc)
    assert result["a"].get("uniqueKeys") == ([f"a-{name}" for name in key] if key else None)
    assert result["b"]["uniqueKeys"] == ["b-mass"]


@pytest.mark.parametrize("raw", [
    ["missing"],
    ["a-mass", "missing"],
    ["missing", "a-mass"],
])
@pytest.mark.parametrize("legacy", [False, True])
def test_unresolved_dataset_key_before_and_after_an_edit(raw, legacy):
    doc = _editable_keys(unique_keys=raw)
    ds = doc["datasets"][0]
    assert not ds.get("primary_key")
    if legacy:
        # Earlier imports stored only the native IDs, with no modeled key to compare.
        del ds["nonportable_extensions"][0]["data"]["imported_primary_key"]

    assert _export_keys(doc)["a"]["uniqueKeys"] == raw
    ds["primary_key"] = ["fee"]
    result = _export_keys(doc)
    assert result["a"]["uniqueKeys"] == (raw if legacy else ["a-fee"])
    assert result["b"]["uniqueKeys"] == ["b-mass"]


@pytest.mark.parametrize("edited", [None, ["fee"], ["fee", "mass"]])
def test_legacy_dataset_key_can_be_edited_when_all_saved_ids_resolve(edited):
    doc = _editable_keys(unique_keys=["a-mass", "a-fee"])
    ds = doc["datasets"][0]
    del ds["nonportable_extensions"][0]["data"]["imported_primary_key"]
    assert _export_keys(doc)["a"]["uniqueKeys"] == ["a-mass", "a-fee"]
    if edited:
        ds["primary_key"] = edited
    else:
        del ds["primary_key"]
    assert _export_keys(doc)["a"].get("uniqueKeys") == (
        [f"a-{field}" for field in edited] if edited else None
    )


@pytest.mark.parametrize("left,right", [(True, False), (False, True), (True, True)])
def test_join_edit_survives_reordering_and_removing_old_fields(left, right):
    doc = _editable_keys()
    rel = doc["relationships"][0]
    for ds, key, change in zip(doc["datasets"], ("from_columns", "to_columns"), (left, right)):
        if change:
            rel[key] = ["fee"]
            ds["primary_key"] = ["fee"]
            ds["fields"] = [f for f in ds["fields"] if f["name"] == "fee"]
    doc["datasets"].reverse()
    join = _export_keys(doc)["a"]["relationships"][0]
    assert join["keys"] == [{"sourceColumnId": "a-fee" if left else "a-mass",
                             "targetColumnId": "b-fee" if right else "b-mass"}]


def test_source_edit_preserves_unresolved_target_reference():
    doc = _editable_keys("inode-file/UNMODELED")
    doc["relationships"][0]["from_columns"] = ["fee"]
    join = _export_keys(doc)["a"]["relationships"][0]
    assert join["keys"] == [{"sourceColumnId": "a-fee", "targetColumnId": "inode-file/UNMODELED"}]


@pytest.mark.parametrize("side", ["from", "to"])
def test_moving_an_endpoint_resolves_the_same_field_on_its_new_table(side):
    doc = _editable_keys()
    doc["relationships"][0][side] = "c"
    source, target = ("c", "b") if side == "from" else ("a", "c")
    join = _export_keys(doc)[source]["relationships"][0]
    assert join["targetElementId"] == f"table-{target}"
    assert join["keys"] == [{"sourceColumnId": f"{source}-mass", "targetColumnId": f"{target}-mass"}]


def test_legacy_document_uses_known_ids_but_keeps_unresolved_references():
    doc = _editable_keys("inode-file/UNMODELED")
    ds = doc["datasets"][0]
    rel = doc["relationships"][0]
    for obj in (ds, rel):
        data = obj["nonportable_extensions"][0]["data"]
        for key in list(data):
            if key.startswith("imported_"):
                del data[key]
    ds["primary_key"] = ["fee"]
    rel["from_columns"] = ["fee"]
    element = _export_keys(doc)["a"]
    assert element["uniqueKeys"] == ["a-fee"]
    assert element["relationships"][0]["keys"] == [
        {"sourceColumnId": "a-fee", "targetColumnId": "inode-file/UNMODELED"}
    ]
