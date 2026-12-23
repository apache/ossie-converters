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


import json
import sys
from pathlib import Path

import pytest
import yaml

from ossie_wisdom.cli import main


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (None, "cannot read"),
        (b"\xff", "cannot read"),
        ("[]", "document:"),
        ("datasets: [", "cannot read"),
        ("name: !!bool abc", "cannot read"),
        ("name: !!timestamp abc", "cannot read"),
        ("name: !!int '+'", "cannot read"),
        ("name: !!float '_'", "cannot read"),
        (
            "version: 0.3.0.dev0\nname: shop\ndatasets:\n"
            "- name: orders\n  source: {kind: table, identifer: [ORDERS]}",
            "datasets.0.source.identifier: Field required",
        ),
        (
            "version: 0.3.0.dev0\nname: shop\ndatasets:\n"
            "- name: orders\n  source: {kind: table, identifier: [sales, 42]}",
            "datasets.0.source.identifier.1: Input should be a valid string",
        ),
        (
            "version: 0.3.0.dev0\nname: shop\ndatasets:\n"
            "- name: first\n  source: null\n- name: second\n  source: {kind: table}",
            "datasets.0.source: expected a non-empty string or a table source",
        ),
        ("name: 2025-13-01", "cannot read"),
        (
            "name: shop\nversion: 0.3.0.dev0\ndatasets: [{name: orders, source: null}]",
            "datasets.0.source:",
        ),
    ],
)
def test_invalid_input_preserves_output(tmp_path, monkeypatch, capsys, text, message):
    src = tmp_path / "shop.yaml"
    out = tmp_path / "output"
    if text is not None:
        src.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    out.write_bytes(b"previous export")
    monkeypatch.setattr(
        sys, "argv", ["ossie-wisdom", "ossie-to-wisdom", "-i", str(src), "-o", str(out)]
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    err = capsys.readouterr().err
    assert str(src) in err and message in err
    assert "Traceback" not in err and "input_value" not in err
    assert out.read_bytes() == b"previous export"


@pytest.mark.parametrize("case", ["missing", "duplicate", "conflicting"])
def test_export_rejects_python_relationship_key(
    tmp_path, monkeypatch, capsys, case: str
) -> None:
    source = Path(__file__).resolve().parents[2] / "ossie/examples/renamed_fields.yaml"
    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    relationship = document["relationships"][0]
    relationship["from_dataset"] = relationship[
        "to" if case == "conflicting" else "from"
    ]
    if case == "missing":
        del relationship["from"]
    src = tmp_path / "shop.yaml"
    src.write_text(yaml.safe_dump(document), encoding="utf-8")

    out = tmp_path / "output"
    monkeypatch.setattr(
        sys, "argv", ["ossie-wisdom", "ossie-to-wisdom", "-i", str(src), "-o", str(out)]
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    key = "from" if case == "missing" else "from_dataset"
    assert f"relationships.0.{key}:" in err
    assert not out.exists()

    src.write_bytes(source.read_bytes())
    main()
    graph = json.loads(out.read_text(encoding="utf-8"))["domain"]["zsheet_json"][
        "relationshipGraph"
    ]
    join = graph["relationships"][0]["properties"]["joinCondition"]
    assert join["leftColumn"]["zsheetRef"]["name"] == "orders"
    assert join["rightColumn"]["zsheetRef"]["name"] == "customers"
