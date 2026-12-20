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


"""Regression tests for review findings on the Unity Catalog converter."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import yaml
from rdflib import RDF, BNode, Graph

from ossie_unity_catalog import (
    ConvertOptions,
    convert_ossie_to_unity_catalog,
    convert_unity_catalog_to_ossie,
)
from ossie_unity_catalog.client import UnityCatalogClient, deploy_bundle
from ossie_unity_catalog.errors import UnityCatalogApiError
from ossie_unity_catalog.knowledge import clip_utf8_bytes
from ossie_unity_catalog.names import uc_ident
from ossie_unity_catalog.reverse import bundle_to_ossie
from ossie_unity_catalog.turtle import UC, export_turtle, import_turtle
from ossie_unity_catalog.yaml_emit import dump_yaml

PYTHON_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = PYTHON_ROOT.parent / "fixtures" / "inputs"
STORAGE = ConvertOptions(storage_location="file:///tmp/ossie")


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


CALC_MODEL = """
version: 0.3.0.dev0
name: calc
datasets:
  - name: orders
    source: sales.public.orders
    fields:
      - name: amount
        datatype: Decimal
        expression:
          sql: amount
      - name: gross
        datatype: Decimal
        expression:
          sql: amount * 1.2
      - name: "true"
        datatype: String
        expression:
          sql: flag
      - name: "null"
        datatype: String
        expression:
          sql: missing
"""

SPACED_MODEL = """
version: 0.3.0.dev0
name: Sales  Model
datasets:
  - name: Order  Lines
    source: sales.public.lines
    fields:
      - name: id
        datatype: String
        expression:
          sql: id
"""

QUOTED_CONSTRAINTS = """
version: 0.3.0.dev0
name: Quoted
concepts:
  - name: Route
    type: EntityType
    requires:
      - 'say "hi" to \\\\ backslash'
      - "line one\\nline two"
      - Route.legs > 0
"""

SYNONYM = "a" * 199 + "\u00e9"


def test_calculated_field_sql_survives_reverse(tmp_path: Path):
    model = _write(tmp_path / "calc.yaml", CALC_MODEL)
    bundle = convert_ossie_to_unity_catalog(model, options=STORAGE).value
    restored = bundle_to_ossie(bundle).value
    fields = {field["name"]: field for field in restored["datasets"][0]["fields"]}
    assert fields["gross"]["expression"]["sql"] == "amount * 1.2"
    assert fields["amount"]["expression"]["sql"] == "amount"
    assert fields["true"]["expression"]["sql"] == "flag"
    assert set(fields) == {"amount", "gross", "true", "null"}


def test_yaml_strings_that_look_typed_are_quoted(tmp_path: Path):
    model = _write(tmp_path / "calc.yaml", CALC_MODEL)
    bundle = convert_ossie_to_unity_catalog(model, options=STORAGE).value
    view = next(view for view in bundle["metric_views"] if view["name"] == "orders_metrics")
    text = dump_yaml(view["yaml"])
    assert 'version: "0.1"' in text
    assert 'name: "true"' in text
    assert 'name: "null"' in text
    loaded = yaml.safe_load(text)
    assert loaded["version"] == "0.1"
    assert [item["name"] for item in loaded["dimensions"]] == ["amount", "gross", "true", "null"]
    for value in ["0.1", "true", "null", "123", "yes", "2026-12-19", " x", ""]:
        assert yaml.safe_load(dump_yaml({"k": value}))["k"] == value


def test_flights_mapping_grounds_properties_to_real_columns():
    bundle = convert_ossie_to_unity_catalog(
        FIXTURES / "flights.mapping.yaml",
        options=STORAGE,
        semantic_model=FIXTURES / "flights.semantic_model.yaml",
        ontology=FIXTURES / "flights.ontology.yaml",
    ).value
    columns = {}
    for table in bundle["tables"]:
        if table.get("table_type") != "METRIC_VIEW":
            full = f"{table['catalog_name']}.{table['schema_name']}.{table['name']}"
            columns[full] = {column["name"] for column in table["columns"]}
    for view in bundle["metric_views"]:
        properties = (view.get("table") or {}).get("properties") or {}
        source = properties.get("ossie.source")
        if not source:
            continue
        fields = json.loads(properties.get("ossie.fields") or "[]")
        columns[source] = {uc_ident(field["name"]) for field in fields}
        # Mapped expressions name the source column, which may differ from the field name.
        for field in fields:
            expression = (field.get("expression") or {}).get("sql")
            if isinstance(expression, str) and expression.isidentifier():
                columns[source].add(expression)
    grounded = {}
    for page in bundle["pages"]:
        if page["page_type"] != "PROPERTY":
            continue
        table = (page.get("data_mapping") or {}).get("asset_id")
        if page.get("column") is not None:
            assert table is not None
            assert page["column"] in columns[table], page["display_name"]
        grounded.setdefault(page["display_name"], set()).add(page.get("column"))
    assert grounded["serial_number"] == {"serial_nr"}
    assert grounded["tailnum"] == {"tail_nr"}
    assert grounded["geometry"] == {"shape"}
    assert grounded["average_departure_delay"] == {None}


def test_repeated_constraints_get_distinct_ids():
    bundle = convert_ossie_to_unity_catalog(FIXTURES / "flights.ontology.yaml").value
    defaults = [page for page in bundle["pages"] if page["page_type"] == "DEFAULT"]
    names = [page["name"] for page in defaults]
    assert len(names) == len(set(names))
    displays = sorted(page["display_name"] for page in defaults)
    assert "Flights constraint" in displays and "Flights constraint 2" in displays
    external = [item["external_id"] for item in bundle["snippets"]]
    assert len(external) == len(set(external))
    graph = Graph()
    graph.parse(data=bundle["turtle"], format="turtle")
    subjects = {str(subject) for subject in graph.subjects() if ":pages/" in str(subject)}
    assert len(subjects) == len({page["name"] for page in bundle["pages"]})


def test_snippet_bodies_are_clipped_on_utf8_byte_boundary():
    body = "\u00e9" * 20000
    clipped = clip_utf8_bytes(body, 32768)
    assert len(clipped.encode("utf-8")) <= 32768
    assert clipped == "\u00e9" * 16384
    assert clip_utf8_bytes("abc", 32768) == "abc"


def test_runs_of_invalid_identifier_characters_collapse(tmp_path: Path):
    model = _write(tmp_path / "spaced.yaml", SPACED_MODEL)
    bundle = convert_ossie_to_unity_catalog(
        model,
        options=ConvertOptions(storage_location="file:///tmp/ossie", include_dataset_tables=True),
    ).value
    assert bundle["schema"]["name"] == "Sales_Model"
    assert [
        table["name"] for table in bundle["tables"] if table["table_type"] != "METRIC_VIEW"
    ] == ["Order_Lines"]


def test_long_unicode_synonym_is_clipped_by_characters(tmp_path: Path):
    model = _write(
        tmp_path / "syn.yaml",
        "version: 0.3.0.dev0\nname: syn\ndatasets:\n  - name: orders\n"
        "    source: sales.public.orders\n    ai_context:\n      synonyms: ['"
        + SYNONYM
        + "']\n    fields:\n      - name: id\n        expression:\n          sql: id\n",
    )
    bundle = convert_ossie_to_unity_catalog(model, options=STORAGE).value
    synonyms = [
        synonym
        for page in bundle["pages"]
        if page["display_name"] == "orders"
        for synonym in page.get("synonyms") or []
    ]
    assert synonyms == [SYNONYM[:200]]


def test_quoted_constraints_keep_their_text(tmp_path: Path):
    ontology = _write(tmp_path / "quoted.ontology.yaml", QUOTED_CONSTRAINTS)
    bundle = convert_ossie_to_unity_catalog(ontology).value
    bodies = sorted(page["body"] for page in bundle["pages"] if page["page_type"] == "DEFAULT")
    expected = yaml.safe_load(QUOTED_CONSTRAINTS)["concepts"][0]["requires"]
    assert bodies == sorted(expected)


def test_published_pages_and_escaped_text_survive_turtle_import(retail_model):
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie", publish=True)
    ).value
    assert all(page["state"] == "PUBLISHED" for page in bundle["pages"])
    turtle = bundle["turtle"].replace(
        'skos:scopeNote "', 'skos:scopeNote "back\\\\slash\\r\\nliteral \\\\n ', 1
    )
    imported = import_turtle(turtle)
    assert all(page["state"] == "PUBLISHED" for page in imported["pages"])
    assert any(
        "back\\slash\r\nliteral \\n " in (page.get("body") or "") for page in imported["pages"]
    )
    assert export_turtle(bundle)


class RecordingTransport:
    def __init__(self, **options) -> None:
        self.calls: list[dict] = []
        self.pages = 0
        self.options = options
        self.merge_calls = 0

    def __call__(self, method, url, headers, body):
        parsed = urlparse(url)
        payload = json.loads(body.decode("utf-8")) if body else None
        self.calls.append(
            {"method": method, "path": parsed.path, "query": parsed.query, "body": payload}
        )
        path = parsed.path
        if path.endswith("/metastore_summary"):
            return 200, {}, json.dumps({"metastore_id": "meta-1"}).encode()
        if path.endswith("/knowledge/export"):
            query = parse_qs(parsed.query)
            token = (query.get("page_token") or [None])[0]
            pages = self.options.get("export_pages")
            if pages is None:
                return 200, {}, b"[] a <https://unitycatalog.io/ns/knowledge#ExportPage> .\n"
            index = int(token) if token else 0
            return 200, {}, pages[index].encode("utf-8")
        if path.endswith("/knowledge/pages") and method == "POST":
            self.pages += 1
            response = dict(payload)
            response["name"] = f"pages/server-{self.pages}"
            return 200, {}, json.dumps(response).encode()
        if path.endswith("/knowledge/sources") and method == "POST":
            response = {"name": "sources/src-1"}
            if "max_merge_items" in self.options:
                response["max_merge_items"] = self.options["max_merge_items"]
            return 200, {}, json.dumps(response).encode()
        if path.endswith("/runs") and method == "POST":
            return 200, {}, json.dumps({"run_id": "1"}).encode()
        if path.endswith("/merge"):
            self.merge_calls += 1
            outcomes = self.options.get("outcomes")
            results = []
            for index, _ in enumerate(payload["items"]):
                outcome = "CREATED"
                if outcomes and self.merge_calls <= len(outcomes):
                    outcome = outcomes[self.merge_calls - 1][index]
                results.append({"outcome": outcome})
            return 200, {}, json.dumps({"results": results}).encode()
        if path.endswith("/finish"):
            return 200, {}, json.dumps({"run_id": "1", "state": "FINISHED"}).encode()
        return 200, {}, json.dumps(payload or {"ok": True}).encode()


def _bundle(retail_model):
    return convert_ossie_to_unity_catalog(retail_model, options=STORAGE).value


def test_deploy_links_class_tables_before_creating_properties(retail_model):
    bundle = _bundle(retail_model)
    transport = RecordingTransport()
    deploy_bundle(UnityCatalogClient("http://localhost:8080", transport=transport), bundle)
    events = []
    for call in transport.calls:
        if call["method"] == "POST" and call["path"].endswith("/knowledge/pages"):
            events.append(("page", call["body"]["page_type"]))
        elif "/asset-link-categories/" in call["path"]:
            category = call["path"].split("/asset-link-categories/")[1].split("/")[0]
            events.append(("link", category))
    first_property = next(i for i, event in enumerate(events) if event == ("page", "PROPERTY"))
    last_class = max(i for i, event in enumerate(events) if event == ("page", "CLASS"))
    mappings = [i for i, event in enumerate(events) if event == ("link", "DATA_MAPPING")]
    assert mappings, "fixture should map classes to tables"
    assert last_class < min(mappings)
    assert max(mappings) < first_property


def test_deploy_batches_snippets_within_max_merge_items(retail_model):
    bundle = _bundle(retail_model)
    transport = RecordingTransport(max_merge_items=4)
    deploy_bundle(UnityCatalogClient("http://localhost:8080", transport=transport), bundle)
    merges = [call for call in transport.calls if call["path"].endswith("/merge")]
    assert len(bundle["snippets"]) > 4
    assert sum(len(call["body"]["items"]) for call in merges) == len(bundle["snippets"])
    assert all(len(call["body"]["items"]) <= 4 for call in merges)
    assert transport.calls[-1]["path"].endswith("/finish")


def test_deploy_fails_when_a_snippet_merge_item_fails(retail_model):
    bundle = _bundle(retail_model)
    count = len(bundle["snippets"])
    outcomes = [["CREATED"] * (count - 1) + ["FAILED"]]
    transport = RecordingTransport(outcomes=outcomes)
    with pytest.raises(UnityCatalogApiError, match="FAILED"):
        deploy_bundle(UnityCatalogClient("http://localhost:8080", transport=transport), bundle)
    assert not transport.calls[-1]["path"].endswith("/finish")


def test_deploy_retries_not_attempted_snippet_items(retail_model):
    bundle = _bundle(retail_model)
    count = len(bundle["snippets"])
    transport = RecordingTransport(outcomes=[["NOT_ATTEMPTED"] * count])
    deploy_bundle(UnityCatalogClient("http://localhost:8080", transport=transport), bundle)
    merges = [call for call in transport.calls if call["path"].endswith("/merge")]
    assert len(merges) == 2


PAGE_ONE = """
@prefix uc: <https://unitycatalog.io/ns/knowledge#> .
uc:d a uc:ExportPage ; uc:nextPageToken "1" .
_:link a uc:DataMapping .
"""
PAGE_TWO = """
@prefix uc: <https://unitycatalog.io/ns/knowledge#> .
[] a uc:ExportPage .
_:link a uc:RelatedAssets .
"""


def test_pull_follows_export_page_tokens_without_merging_blank_nodes():
    transport = RecordingTransport(export_pages=[PAGE_ONE, PAGE_TWO])
    client = UnityCatalogClient("http://localhost:8080", transport=transport)
    turtle = client.export_turtle('domain = "domains/retail_model"')
    exports = [call for call in transport.calls if call["path"].endswith("/knowledge/export")]
    assert len(exports) == 2
    assert "page_token=1" in exports[1]["query"]
    assert all("filter=" in call["query"] for call in exports)
    graph = Graph()
    graph.parse(data=turtle, format="turtle")

    links = {
        subject
        for subject, obj in graph.subject_objects(RDF.type)
        if isinstance(subject, BNode) and obj in (UC.DataMapping, UC.RelatedAssets)
    }
    assert len(links) == 2


def test_installed_wheel_cli_converts_outside_the_checkout(tmp_path: Path, retail_model):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    dist = tmp_path / "dist"
    subprocess.run(
        [uv, "build", "--out-dir", str(dist)], cwd=PYTHON_ROOT, check=True, capture_output=True
    )
    wheel = next(dist.glob("*.whl"))
    venv = tmp_path / "venv"
    subprocess.run([uv, "venv", str(venv)], check=True, capture_output=True)
    python = venv / "bin" / "python"
    subprocess.run(
        [uv, "pip", "install", "--python", str(python), str(wheel)], check=True, capture_output=True
    )
    completed = subprocess.run(
        [
            str(venv / "bin" / "ossie-unity-catalog"),
            "to-unity-catalog",
            "-i",
            str(retail_model),
            "-o",
            str(tmp_path / "out"),
            "--storage-location",
            "file:///tmp/ossie",
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / "out" / "bundle.json").is_file()


def _buyer_field(model: dict) -> dict:
    buyers = next(dataset for dataset in model["datasets"] if dataset["name"] == "buyers")
    return next(field for field in buyers["fields"] if field["name"] == "buyer")


def _validate_ossie(path: Path) -> None:
    validator = Path(__file__).resolve().parents[3] / "ossie" / "validation" / "validate.py"
    if not validator.is_file():
        pytest.skip("ossie submodule is not initialized")
    uv = shutil.which("uv")
    if uv:
        command = [uv, "run", str(validator), str(path)]
    else:
        command = [sys.executable, str(validator), str(path)]
    completed = subprocess.run(command, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_field_display_name_round_trips(tmp_path: Path):
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "buyers",
                "source": "sales.public.buyers",
                "fields": [
                    {
                        "name": "buyer",
                        "datatype": "String",
                        "description": "Buyer identifier",
                        "display_name": "Buyer label",
                        "expression": {"sql": "buyer"},
                    }
                ],
            }
        ],
    }
    source = tmp_path / "display.yaml"
    source.write_text(yaml.safe_dump(model), encoding="utf-8")
    _validate_ossie(source)
    bundle = convert_ossie_to_unity_catalog(model).value
    records = json.loads(bundle["metric_views"][0]["table"]["properties"]["ossie.fields"])
    buyer_record = next(record for record in records if record["name"] == "buyer")
    assert buyer_record["display_name"] == "Buyer label"
    assert "extended_metadata" not in buyer_record
    for member in bundle["metric_views"][0]["yaml"]["dimensions"]:
        assert set(member) == {"name", "expr"}
    restored = convert_unity_catalog_to_ossie(bundle).value
    buyer = _buyer_field(restored)
    assert buyer["display_name"] == "Buyer label"
    assert buyer["description"] == "Buyer identifier"
    assert "extended_metadata" not in buyer
    output = tmp_path / "display-restored.yaml"
    output.write_text(dump_yaml(restored), encoding="utf-8")
    _validate_ossie(output)


def test_field_extended_metadata_round_trips(tmp_path: Path):
    metadata = {
        "hidden": True,
        "group_labels": ["Buyer", "CRM"],
        "default_aggregation": "none",
    }
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "buyers",
                "source": "sales.public.buyers",
                "fields": [
                    {
                        "name": "buyer",
                        "datatype": "String",
                        "description": "Buyer identifier",
                        "expression": {"sql": "buyer"},
                        "extended_metadata": metadata,
                    },
                    {
                        "name": "region",
                        "datatype": "String",
                        "expression": {"sql": "region"},
                    },
                ],
            }
        ],
    }
    source = tmp_path / "extended.yaml"
    source.write_text(yaml.safe_dump(model), encoding="utf-8")
    _validate_ossie(source)
    bundle = convert_ossie_to_unity_catalog(model).value
    records = json.loads(bundle["metric_views"][0]["table"]["properties"]["ossie.fields"])
    buyer_record = next(record for record in records if record["name"] == "buyer")
    region_record = next(record for record in records if record["name"] == "region")
    assert buyer_record["extended_metadata"] == metadata
    assert "display_name" not in buyer_record
    assert "display_name" not in region_record
    assert "extended_metadata" not in region_record
    restored = convert_unity_catalog_to_ossie(bundle).value
    buyer = _buyer_field(restored)
    region = next(field for field in restored["datasets"][0]["fields"] if field["name"] == "region")
    assert buyer["extended_metadata"] == metadata
    assert "display_name" not in buyer
    assert "display_name" not in region
    assert "extended_metadata" not in region
    output = tmp_path / "extended-restored.yaml"
    output.write_text(dump_yaml(restored), encoding="utf-8")
    _validate_ossie(output)


def test_field_display_name_and_extended_metadata_round_trip_together(tmp_path: Path):
    source = FIXTURES / "field_metadata.ossie.yaml"
    original = yaml.safe_load(source.read_text(encoding="utf-8"))
    _validate_ossie(source)
    bundle = convert_ossie_to_unity_catalog(source).value
    restored = convert_unity_catalog_to_ossie(bundle).value
    original_buyer = _buyer_field(original)
    restored_buyer = _buyer_field(restored)
    assert restored_buyer["display_name"] == original_buyer["display_name"]
    assert restored_buyer["extended_metadata"] == original_buyer["extended_metadata"]
    region = next(field for field in restored["datasets"][0]["fields"] if field["name"] == "region")
    assert "display_name" not in region
    assert "extended_metadata" not in region
    output = tmp_path / "together-restored.yaml"
    output.write_text(dump_yaml(restored), encoding="utf-8")
    _validate_ossie(output)
