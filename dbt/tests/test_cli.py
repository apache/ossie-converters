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

"""End-to-end tests for the ossie-dbt CLI entry point."""

import json
from pathlib import Path

import pytest
import yaml

from ossie_dbt import cli
from tests.helpers import _ossie_dataset, _ossie_doc, _ossie_field, _ossie_metric, _ossie_relationship


def _run_cli(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["ossie-dbt", *argv])
    cli.main()


@pytest.mark.parametrize("parts", [["shop", "public", "orders"], ["public.orders"]])
def test_export_rejects_structured_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], parts: list[str],
) -> None:
    model = _ossie_doc(datasets=[_ossie_dataset("users"), _ossie_dataset("orders")])
    raw = model.model_dump(mode="json", by_alias=True, exclude_none=True)
    raw["datasets"][1]["source"] = {"kind": "table", "identifier": parts}
    path = tmp_path / "model.json"
    path.write_text(json.dumps(raw))
    output = tmp_path / "manifest.json"
    with pytest.raises(SystemExit) as error:
        _run_cli(["ossie-to-msi", "-i", str(path), "-o", str(output)], monkeypatch)
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert message.strip() == "Error: Dataset 'orders' requires a source string for dbt export"
    assert not output.exists()


def test_ossie_to_msi_writes_valid_manifest_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ossie-to-msi must serialize the manifest to JSON without crashing.

    Regression test for the CLI calling the pydantic v2 ``.model_dump_json()``
    on ``PydanticSemanticManifest``, which subclasses ``pydantic.v1.BaseModel``
    and only exposes ``.json()``. Before the fix this raised ``AttributeError``
    on every input, including the repository's own example model.
    """
    document = _ossie_doc(
        datasets=[
            _ossie_dataset(
                name="orders",
                fields=[_ossie_field("order_id"), _ossie_field("amount")],
                primary_key=["order_id"],
            )
        ],
        metrics=[_ossie_metric("total_amount", "SUM(orders.amount)")],
    )
    input_path = tmp_path / "model.yaml"
    output_path = tmp_path / "semantic_manifest.json"
    input_path.write_text(document.to_ossie_yaml())

    _run_cli(["ossie-to-msi", "-i", str(input_path), "-o", str(output_path)], monkeypatch)

    assert output_path.exists()
    manifest = json.loads(output_path.read_text())
    assert "semantic_models" in manifest
    assert "metrics" in manifest


def test_ossie_to_msi_warns_when_a_join_becomes_one_to_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    document = _ossie_doc(
        datasets=[
            _ossie_dataset(name, fields=[_ossie_field("id")], primary_key=["id"])
            for name in ("profile", "account")
        ],
        relationships=[_ossie_relationship("owner", "profile", "account", ["id"], ["id"])],
    )
    source = tmp_path / "model.yaml"
    output = tmp_path / "manifest.json"
    source.write_text(document.to_ossie_yaml())

    _run_cli(["ossie-to-msi", "-i", str(source), "-o", str(output)], monkeypatch)

    assert capsys.readouterr().err.count("[WARNING] RELATIONSHIP_CARDINALITY_CHANGED: owner ") == 1
    assert [m["entities"][0]["type"] for m in json.loads(output.read_text())["semantic_models"]] == [
        "primary", "primary"
    ]


def test_ossie_to_msi_names_the_unmatched_relationship(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    document = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("buyer_id")]),
            _ossie_dataset("customers", fields=[_ossie_field("id")], primary_key=["id"]),
        ],
        relationships=[_ossie_relationship("buyer", "orders", "customers", ["buyer_id"], ["id"])],
    )
    source = tmp_path / "model.yaml"
    output = tmp_path / "manifest.json"
    source.write_text(document.to_ossie_yaml())

    _run_cli(["ossie-to-msi", "-i", str(source), "-o", str(output)], monkeypatch)

    assert "[WARNING] RELATIONSHIP_ENTITY_MISMATCH: buyer " in capsys.readouterr().err
    assert len(json.loads(output.read_text())["semantic_models"]) == 2


def test_ossie_to_msi_warns_about_a_dropped_metric(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bare COUNT(*) over several datasets is skipped, and the CLI says so on stderr."""
    document = _ossie_doc(
        datasets=[
            _ossie_dataset("customers", fields=[_ossie_field("customer_id")]),
            _ossie_dataset("orders", fields=[_ossie_field("order_id")]),
        ],
        metrics=[_ossie_metric("order_count", "COUNT(*)")],
    )
    input_path = tmp_path / "model.yaml"
    output_path = tmp_path / "semantic_manifest.json"
    input_path.write_text(document.to_ossie_yaml())

    _run_cli(["ossie-to-msi", "-i", str(input_path), "-o", str(output_path)], monkeypatch)

    assert "ROW_COUNT_METRIC_DROPPED: order_count was dropped" in capsys.readouterr().err
    assert json.loads(output_path.read_text())["metrics"] == []


def test_ossie_to_msi_warns_when_a_filter_dimension_is_a_time_grain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    document = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("customer"), _ossie_field("amount")]),
            _ossie_dataset(
                "customers", fields=[_ossie_field("customer"), _ossie_field("year")], primary_key=["customer"]
            ),
        ],
        relationships=[_ossie_relationship("buyer", "orders", "customers", ["customer"], ["customer"])],
        metrics=[
            _ossie_metric("sales", "SUM(CASE WHEN customers.year = 2024 THEN orders.amount END)"),
            _ossie_metric("total", "SUM(orders.amount)"),
        ],
    )
    source = tmp_path / "model.yaml"
    output = tmp_path / "manifest.json"
    source.write_text(document.to_ossie_yaml())

    _run_cli(["ossie-to-msi", "-i", str(source), "-o", str(output)], monkeypatch)

    stderr = capsys.readouterr().err
    assert "FILTER_DIMENSION_NAME_CONFLICT: sales was dropped" in stderr
    assert "fiscal_year" in stderr
    assert [m["name"] for m in json.loads(output.read_text())["metrics"]] == ["total"]


def test_ossie_to_msi_warns_only_for_the_relationship_missing_an_entity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    document = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("buyer_id"), _ossie_field("store_id")]),
            _ossie_dataset("customers", fields=[_ossie_field("buyer_id")]),
            _ossie_dataset("stores", fields=[_ossie_field("store_id")], unique_keys=[["store_id"]]),
        ],
        relationships=[
            _ossie_relationship("buyer", "orders", "customers", ["buyer_id"], ["buyer_id"]),
            _ossie_relationship("store", "orders", "stores", ["store_id"], ["store_id"]),
        ],
    )
    input_path = tmp_path / "model.yaml"
    output_path = tmp_path / "manifest.json"
    input_path.write_text(document.to_ossie_yaml())

    _run_cli(["ossie-to-msi", "-i", str(input_path), "-o", str(output_path)], monkeypatch)

    stderr = capsys.readouterr().err
    assert stderr.count("[WARNING]") == 1
    assert "MISSING_RELATIONSHIP_ENTITY: buyer" in stderr
    assert json.loads(output_path.read_text())["semantic_models"][1]["entities"] == []


@pytest.fixture
def missing_primary_entity_source(tmp_path: Path) -> Path:
    source = tmp_path / "orders.yaml"
    source.write_text(
        """version: 0.3.0.dev0
name: shop
datasets:
  - name: orders
    source: sales.orders
    primary_key: [order_id]
    fields:
      - {name: order_id, expression: {sql: order_id}}
      - {name: customer_id, expression: {sql: customer_id}}
      - {name: amount, expression: {sql: amount}}
  - name: customers
    source: sales.customers
    primary_key: [customer_id]
    fields:
      - name: customer_id
        expression:
          nonportable_dialects: [{dialect: OSSIE_SQL_2026, expression: customer_id}]
      - {name: region, expression: {sql: region}}
relationships:
  - {name: buyer, from: orders, to: customers, from_columns: [customer_id], to_columns: [customer_id]}
metrics:
  - {name: total, expression: {sql: SUM(orders.amount)}}
"""
    )

    return source


@pytest.mark.parametrize("existing", [False, True])
def test_strict_primary_entity_fails_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    missing_primary_entity_source: Path, existing: bool,
) -> None:
    output = tmp_path / "manifest.json"
    if existing:
        output.write_bytes(b"previous manifest")
    with pytest.raises(SystemExit) as exc:
        _run_cli(
            ["ossie-to-msi", "--strict-primary-entity", "-i", str(missing_primary_entity_source), "-o", str(output)],
            monkeypatch,
        )
    assert exc.value.code == 1
    stderr = capsys.readouterr().err
    assert stderr.count("MISSING_PRIMARY_ENTITY: customers") == 1
    assert "UNSUPPORTED_FIELD_EXPRESSION: customer_id" in stderr
    assert "Written to" not in stderr
    if existing:
        assert output.read_bytes() == b"previous manifest"
    else:
        assert not output.exists()


def test_missing_primary_entity_keeps_the_model_and_unrelated_metric(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    missing_primary_entity_source: Path,
) -> None:
    source = missing_primary_entity_source
    output = tmp_path / "manifest.json"
    _run_cli(["ossie-to-msi", "-i", str(source), "-o", str(output)], monkeypatch)

    stderr = capsys.readouterr().err
    assert stderr.count("MISSING_PRIMARY_ENTITY: customers") == 1
    assert "UNSUPPORTED_FIELD_EXPRESSION: customer_id" in stderr
    assert "MISSING_RELATIONSHIP_ENTITY: buyer" in stderr
    manifest = json.loads(output.read_text())
    assert [m["name"] for m in manifest["semantic_models"]] == ["orders", "customers"]
    assert [m["name"] for m in manifest["metrics"]] == ["total"]


@pytest.mark.parametrize("options", [[], ["--strict-primary-entity"]])
def test_ossie_to_msi_reports_unsupported_metric(
    options: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    document = _ossie_doc(
        datasets=[_ossie_dataset(name="orders")],
        metrics=[_ossie_metric("gross_margin", "SUM(revenue) - SUM(cost)")],
    )
    input_path = tmp_path / "model.yaml"
    output_path = tmp_path / "semantic_manifest.json"
    input_path.write_text(document.to_ossie_yaml())

    _run_cli(["ossie-to-msi", *options, "-i", str(input_path), "-o", str(output_path)], monkeypatch)

    assert json.loads(output_path.read_text())["metrics"] == []
    assert (
        "[WARNING] UNSUPPORTED_METRIC_EXPRESSION: gross_margin was dropped during conversion"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize("buyer_field", ["buyer_id", "Buyer_Id"])
def test_foreign_pair_warning_explains_key_requirement_after_name_matching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], buyer_field: str
) -> None:
    document = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field("buyer_id")]),
            _ossie_dataset("buyers", fields=[_ossie_field(buyer_field)]),
            _ossie_dataset("people", fields=[_ossie_field("buyer_id")], primary_key=["buyer_id"]),
        ],
        relationships=[
            _ossie_relationship("order_person", "orders", "people", ["buyer_id"], ["buyer_id"]),
            _ossie_relationship("buyer", "orders", "buyers", ["buyer_id"], [buyer_field]),
            _ossie_relationship("buyer_person", "buyers", "people", [buyer_field], ["buyer_id"]),
        ],
    )
    source = tmp_path / "model.yaml"
    manifest = tmp_path / "manifest.json"
    returned = tmp_path / "returned.yaml"
    source.write_text(document.to_ossie_yaml(), encoding="utf-8")
    _run_cli(["ossie-to-msi", "-i", str(source), "-o", str(manifest)], monkeypatch)
    warning = capsys.readouterr().err
    assert warning.count("FOREIGN_ENTITY_RELATIONSHIP_LOSS: buyer ") == 1
    assert "names differ only in case" in warning
    assert "PRIMARY or UNIQUE" in warning

    _run_cli(["msi-to-ossie", "-i", str(manifest), "-o", str(returned)], monkeypatch)
    links = yaml.safe_load(returned.read_text(encoding="utf-8"))["relationships"]
    assert {(link["from"], link["to"]) for link in links} == {("orders", "people"), ("buyers", "people")}


def test_ossie_to_msi_rejects_duplicate_ossie_yaml_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    input_path = tmp_path / "duplicate-expression.yaml"
    output_path = tmp_path / "semantic_manifest.json"
    input_path.write_text(
        "metrics:\n"
        "  - name: total_amount\n"
        "    expression:\n"
        "      sql: SUM(sales.amount)\n"
        "      sql: MAX(sales.amount)\n",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as error:
        _run_cli(["ossie-to-msi", "-i", str(input_path), "-o", str(output_path)], monkeypatch)

    captured = capsys.readouterr()
    assert error.value.code == 1
    assert "not valid Ossie YAML" in captured.err
    assert "duplicate key 'sql'" in captured.err
    assert not output_path.exists()


def test_postgres_weekday_in_exported_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "model.yml"
    target = tmp_path / "manifest.json"
    source.write_text(
        "version: 0.3.0.dev0\nname: calendar\ndatasets:\n"
        "- name: events\n  source: public.events\n  fields:\n"
        "  - name: weekday\n    datatype: Integer\n    dimension: {}\n"
        "    expression: {sql: 'EXTRACT(DAYOFWEEK FROM event_date)'}\n"
    )
    _run_cli(["ossie-to-msi", "-i", str(source), "-o", str(target), "--dialect", "POSTGRES"], monkeypatch)
    assert json.loads(target.read_text())["semantic_models"][0]["dimensions"][0]["expr"] == "EXTRACT(ISODOW FROM event_date)"


@pytest.mark.parametrize(("text", "location"), [
    ("[]", "document:"),
    ("version: 0.3.0.dev0\nname: shop\ndatasets: [{name: orders}]", "datasets.0.source"),
    ('{"version":"0.3.0.dev0","name":"shop","datasets":[{"name":"orders","source":null}]}', "datasets.0.source"),
    ("name: !!bool abc", "not valid Ossie YAML"),
    ("name: !!timestamp abc", "not valid Ossie YAML"),
    ("name: !!int '+'", "not valid Ossie YAML"),
    ("name: !!float '_'", "not valid Ossie YAML"),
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
    ("name: 2025-13-01", "not valid Ossie YAML"),
    (None, "cannot read"),
])
def test_export_keeps_existing_output_on_invalid_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str | None, location: str,
) -> None:
    model = tmp_path / "model.yaml"
    if text is not None:
        model.write_text(text, encoding="utf-8-sig")
    output = tmp_path / "out.json"
    output.write_bytes(b"previous export")

    with pytest.raises(SystemExit) as error:
        _run_cli(["ossie-to-msi", "-i", str(model), "-o", str(output)], monkeypatch)
    assert error.value.code == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert str(model) in captured.err and location in captured.err
    assert "input_value" not in captured.err
    assert "constrained-str" not in captured.err
    assert "Traceback" not in captured.err
    assert output.read_bytes() == b"previous export"


def test_export_rejects_python_relationship_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    source = Path(__file__).resolve().parents[2] / "ossie/examples/renamed_fields.yaml"
    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    relationship = document["relationships"][0]
    relationship["from_dataset"] = relationship.pop("from")
    model = tmp_path / "model.yaml"
    model.write_text(yaml.safe_dump(document), encoding="utf-8")
    output = tmp_path / "out.json"

    with pytest.raises(SystemExit) as error:
        _run_cli(["ossie-to-msi", "-i", str(model), "-o", str(output)], monkeypatch)
    assert error.value.code == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert str(model) in captured.err
    assert "relationships.0.from: Field required" in captured.err
    assert "Traceback" not in captured.err
    assert not output.exists()


def test_composite_relationship_does_not_repeat_the_component_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = ["tenant_id", "region"]
    document = _ossie_doc(
        datasets=[
            _ossie_dataset("orders", fields=[_ossie_field(k) for k in keys]),
            _ossie_dataset("tenant", fields=[_ossie_field(k) for k in keys], primary_key=["tenant_id"]),
        ],
        relationships=[_ossie_relationship("tenant_region", "orders", "tenant", keys, keys)],
    )
    source = tmp_path / "model.yaml"
    manifest = tmp_path / "manifest.json"
    returned = tmp_path / "returned.yaml"
    source.write_text(document.to_ossie_yaml(), encoding="utf-8")
    _run_cli(["ossie-to-msi", "-i", str(source), "-o", str(manifest)], monkeypatch)
    warning = capsys.readouterr().err
    assert warning.count("COMPOSITE_RELATIONSHIP_LOSS") == 1
    assert "IMPLICIT_ENTITY_RELATIONSHIP" not in warning

    _run_cli(["msi-to-ossie", "-i", str(manifest), "-o", str(returned)], monkeypatch)
    [link] = yaml.safe_load(returned.read_text(encoding="utf-8"))["relationships"]
    assert link["from_columns"] == link["to_columns"] == ["tenant_id"]
