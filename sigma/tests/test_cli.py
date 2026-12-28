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
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from ossie_sigma.cli import main


_SAMPLE_OSSIE_YAML = """\
version: 0.3.0.dev0
name: sales
datasets:
  - name: orders
    source: db.public.orders
    fields:
      - name: amount
        datatype: Decimal
        expression:
          nonportable_dialects:
            - dialect: ANSI_SQL
              expression: amount
      - name: created_at
        datatype: Date
        expression:
          nonportable_dialects:
            - dialect: ANSI_SQL
              expression: created_at
metrics:
  - name: total_amount
    expression:
      nonportable_dialects:
        - dialect: ANSI_SQL
          expression: SUM(orders.amount)
"""


def _write_model(tmp_path: Path) -> Path:
    model_path = tmp_path / "model.yaml"
    model_path.write_text(_SAMPLE_OSSIE_YAML, encoding="utf-8")
    return model_path


def test_cli_ossie_to_sigma_without_format_defaults(tmp_path: Path) -> None:
    model_path = _write_model(tmp_path)
    out_path = tmp_path / "out.json"

    main(["ossie-to-sigma", "-i", str(model_path), "-o", str(out_path)])

    spec = json.loads(out_path.read_text(encoding="utf-8"))
    element = spec["pages"][0]["elements"][0]
    col_formats = {c["formula"].strip("[]").split("/")[-1]: c.get("format") for c in element["columns"]}
    assert col_formats == {"amount": {"kind": "number"}, "created_at": None}
    assert "format" not in element["metrics"][0]


def test_cli_ossie_to_sigma_with_format_defaults(tmp_path: Path) -> None:
    model_path = _write_model(tmp_path)
    out_path = tmp_path / "out.json"
    defaults_path = tmp_path / "formats.json"
    defaults_path.write_text(
        json.dumps({"number": {"displayNullAs": "-"}, "datetime": {"formatString": "%Y-%m-%d"}}),
        encoding="utf-8",
    )

    main(
        [
            "ossie-to-sigma",
            "-i",
            str(model_path),
            "-o",
            str(out_path),
            "--format-defaults",
            str(defaults_path),
        ]
    )

    spec = json.loads(out_path.read_text(encoding="utf-8"))
    element = spec["pages"][0]["elements"][0]
    col_formats = {c["formula"].strip("[]").split("/")[-1]: c.get("format") for c in element["columns"]}
    assert col_formats == {
        "amount": {"kind": "number", "displayNullAs": "-"},
        "created_at": {"kind": "datetime", "formatString": "%Y-%m-%d"},
    }
    assert element["metrics"][0]["format"] == {"kind": "number", "displayNullAs": "-"}


@pytest.mark.parametrize(
    "file_content",
    [
        None,  # missing file
        "{not json",
        '{"date": {"formatString": "%Y-%m-%d"}}',
    ],
)
def test_cli_ossie_to_sigma_invalid_format_defaults_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], file_content: str | None
) -> None:
    model_path = _write_model(tmp_path)
    out_path = tmp_path / "out.json"
    defaults_path = tmp_path / "formats.json"
    if file_content is not None:
        defaults_path.write_text(file_content, encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        main(
            [
                "ossie-to-sigma",
                "-i",
                str(model_path),
                "-o",
                str(out_path),
                "--format-defaults",
                str(defaults_path),
            ]
        )

    assert exc_info.value.code != 0
    assert "invalid --format-defaults" in capsys.readouterr().err
    assert not out_path.exists()


def test_cli_ossie_to_sigma_rejects_duplicate_ossie_yaml_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model_path = tmp_path / "duplicate-expression.yaml"
    model_path.write_text(
        "metrics:\n"
        "  - name: total_amount\n"
        "    expression:\n"
        "      sql: SUM(sales.amount)\n"
        "      sql: MAX(sales.amount)\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "out.json"

    with pytest.raises(SystemExit) as error:
        main(["ossie-to-sigma", "-i", str(model_path), "-o", str(out_path)])

    captured = capsys.readouterr()
    assert error.value.code == 1
    assert "not valid Ossie YAML" in captured.err
    assert "duplicate key 'sql'" in captured.err
    assert not out_path.exists()


def test_export_rejects_python_relationship_key(tmp_path: Path) -> None:
    source = Path(__file__).resolve().parents[2] / "ossie/examples/renamed_fields.yaml"
    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    relationship = document["relationships"][0]
    relationship["from_dataset"] = relationship.pop("from")
    model = tmp_path / "model.yaml"
    model.write_text(yaml.safe_dump(document), encoding="utf-8")
    output = tmp_path / "out.json"

    with pytest.raises(ValidationError, match=r"relationships\.0\.from"):
        main(["ossie-to-sigma", "-i", str(model), "-o", str(output)])
    assert not output.exists()


@pytest.mark.parametrize("kind", [None, "warehouse-table", "sql"])
def test_export_rejects_structured_source_before_restoring_native_source(tmp_path, capsys, kind):
    model = yaml.safe_load(_SAMPLE_OSSIE_YAML)
    orders = model["datasets"][0]
    orders["source"] = {"kind": "table", "identifier": ["db", "public", "new.orders"]}
    if kind:
        source = (
            {"kind": "sql", "sql": "SELECT 1"}
            if kind == "sql"
            else {"kind": kind, "path": ["db", "public", "old_orders"]}
        )
        orders["nonportable_extensions"] = [{"vendor_name": "SIGMA", "data": {"source": source}}]
    path = tmp_path / "model.yaml"
    path.write_text(yaml.safe_dump(model))
    output = tmp_path / "out.json"
    with pytest.raises(SystemExit) as error:
        main(["ossie-to-sigma", "-i", str(path), "-o", str(output)])
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert message.strip() == "Error: Dataset 'orders' requires a source string for Sigma export"
    assert not output.exists()
