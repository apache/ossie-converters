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

"""Tests for standalone mapping document (`OssieMappingDocument`) support across
`OssieParser`, `SpecToOssieConverter`, and `OssieToSpecConverter`."""

from __future__ import annotations

from pathlib import Path

import pytest
from ossie.models import (
    OssieDocumentReference,
    OssieMappingDocument,
    OssieOntologyModel,
    OssieSemanticModel,
)

from ossie_ontology.converter.ossie_to_spec.converter import OssieToSpecConverter
from ossie_ontology.converter.spec_to_ossie.converter import SpecToOssieConverter
from ossie_ontology.model import CustomExtension, FormulaFactory, MappingFormulaFactory
from ossie_ontology.parser import OssieParser

_EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "ossie" / "examples"

_ONTOLOGY_YAML = """
version: 0.3.0.dev0
name: SalesOntology
concepts:
  - name: Order
    type: EntityType
    identify_by: [id]
    relationships:
      - name: id
        roles:
          - concept: OrderId
        multiplicity: OneToOne
        verbalizes: ['{Order} has {OrderId}']
  - name: OrderId
    type: ValueType
    extends: [Integer]
"""

_SEMANTIC_MODEL_YAML = """
version: 0.3.0.dev0
name: sales_model
datasets:
  - name: ORDERS
    source: sales.public.orders
    primary_key: [id]
    fields:
      - name: id
        expression:
          sql: order_id
        datatype: Integer
    metrics:
      - name: order_count
        expression:
          sql: COUNT(id)
        datatype: Integer
"""

_MAPPING_YAML = """
version: 0.3.0.dev0
name: sales_mapping
description: Maps sales_model onto SalesOntology
ontology_ref:
  name: SalesOntology
  iri: ./sales.ontology.yaml
semantic_model_ref:
  name: sales_model
  iri: ./sales.semantic_model.yaml
concept_mappings:
  - concept: Order
    object_mappings:
      - referent_mappings:
          - relationship: id
            expression: ORDERS.id
nonportable_extensions:
  - vendor_name: SNOWFLAKE
    data:
      schema: PUBLIC
      strict: true
"""


def _write_bundle(directory: Path) -> tuple[Path, Path, Path]:
    ont_path = directory / "sales.ontology.yaml"
    sm_path = directory / "sales.semantic_model.yaml"
    map_path = directory / "sales.mapping.yaml"
    ont_path.write_text(_ONTOLOGY_YAML, encoding="utf-8")
    sm_path.write_text(_SEMANTIC_MODEL_YAML, encoding="utf-8")
    map_path.write_text(_MAPPING_YAML, encoding="utf-8")
    return ont_path, sm_path, map_path


def test_parse_mapping_loads_three_file_bundle_and_sets_spec(tmp_path: Path):
    ont_path, _, map_path = _write_bundle(tmp_path)

    parser = OssieParser()
    model = parser.parse_mapping(map_path)

    assert parser.spec() == OssieParser.load_data(ont_path)
    assert model.name == "SalesOntology"
    assert len(model.ontology_mappings) == 1
    mapping = model.ontology_mappings[0]
    assert mapping.name == "sales_mapping"
    assert mapping.description == "Maps sales_model onto SalesOntology"
    assert mapping.version == "0.3.0.dev0"
    assert mapping.ontology_iri == "./sales.ontology.yaml"
    assert mapping.semantic_model_iri == "./sales.semantic_model.yaml"
    assert mapping.nonportable_extensions == [
        CustomExtension(vendor_name="SNOWFLAKE", data={"schema": "PUBLIC", "strict": True})
    ]
    assert mapping.semantic_model.name == "sales_model"
    field = mapping.semantic_model.lookup_dataset("ORDERS").field("id")
    assert field is not None and field.expression.sql == "order_id"


def test_convert_documents_round_trips_standalone_bundle_with_extensions(tmp_path: Path):
    ont_path, sm_path, map_path = _write_bundle(tmp_path)
    orig_ont = OssieParser.load_data(ont_path)
    orig_sm = OssieParser.load_semantic_model_data(sm_path)
    orig_map = OssieParser.load_mapping_data(map_path)

    model = SpecToOssieConverter().convert(orig_ont, mappings=[(orig_map, orig_sm)])
    exported_ont, pairs = OssieToSpecConverter.convert_documents(model)

    assert exported_ont.ontology_mappings is None
    assert exported_ont.model_copy(
        update={"concepts": sorted(exported_ont.concepts, key=lambda c: c.name)}
    ) == orig_ont.model_copy(
        update={"concepts": sorted(orig_ont.concepts, key=lambda c: c.name)}
    )
    assert pairs == [(orig_map, orig_sm)]

    # JSON serialization round-trip also preserves references and extensions.
    reloaded_map = OssieMappingDocument.from_ossie_json(pairs[0][0].to_ossie_json())
    assert reloaded_map == orig_map


def test_convert_documents_splits_embedded_document_and_supports_iri_overrides():
    embedded = OssieOntologyModel.from_ossie_yaml(
        f"""
{_ONTOLOGY_YAML}
ontology_mappings:
  - name: sales_embedded
    semantic_model:
      version: 0.3.0.dev0
      name: sales_model
      datasets:
        - name: ORDERS
          source: sales.public.orders
          fields:
            - name: id
              expression:
                sql: order_id
              datatype: Integer
    concept_mappings:
      - concept: Order
        object_mappings:
          - referent_mappings:
              - relationship: id
                expression: ORDERS.id
"""
    )

    model = SpecToOssieConverter().convert(embedded)
    ont_doc, pairs = OssieToSpecConverter.convert_documents(
        model,
        ontology_iri="./sales.ontology.yaml",
        semantic_model_iris={"sales_model": "./sales.semantic_model.yaml"},
    )

    assert ont_doc.ontology_mappings is None
    assert len(pairs) == 1
    map_doc, sm_doc = pairs[0]
    assert map_doc.name == "sales_embedded"
    assert map_doc.ontology_ref == OssieDocumentReference(
        name="SalesOntology", iri="./sales.ontology.yaml"
    )
    assert map_doc.semantic_model_ref == OssieDocumentReference(
        name="sales_model", iri="./sales.semantic_model.yaml"
    )
    assert sm_doc.name == "sales_model"

    # Passing None explicitly clears stored IRIs for catalog-only exports.
    reparsed = SpecToOssieConverter().convert(ont_doc, mappings=[(map_doc, sm_doc)])
    _, cleared_pairs = OssieToSpecConverter.convert_documents(
        reparsed,
        ontology_iri=None,
        semantic_model_iris={"sales_model": None},
    )
    assert cleared_pairs[0][0].ontology_ref == OssieDocumentReference(name="SalesOntology", iri=None)
    assert cleared_pairs[0][0].semantic_model_ref == OssieDocumentReference(name="sales_model", iri=None)


def test_catalog_references_without_iri_work_in_memory_and_with_path_overrides(tmp_path: Path):
    ont_doc = OssieOntologyModel.from_ossie_yaml(_ONTOLOGY_YAML)
    sm_doc = OssieSemanticModel.from_ossie_yaml(_SEMANTIC_MODEL_YAML)
    map_doc = OssieMappingDocument.from_ossie_yaml(_MAPPING_YAML).model_copy(
        update={
            "ontology_ref": OssieDocumentReference(name="SalesOntology"),
            "semantic_model_ref": OssieDocumentReference(
                name="sales_model", iri="https://catalog.example.com/models/sales"
            ),
        }
    )

    # Pure in-memory DTO conversion needs no filesystem paths.
    in_memory = SpecToOssieConverter().convert(ont_doc, mappings=[(map_doc, sm_doc)])
    assert len(in_memory.ontology_mappings) == 1
    assert in_memory.ontology_mappings[0].ontology_iri is None
    assert in_memory.ontology_mappings[0].semantic_model_iri == "https://catalog.example.com/models/sales"

    # File-based parsing succeeds when explicit path overrides supply the locations.
    ont_path, sm_path, map_path = _write_bundle(tmp_path)
    map_path.write_text(map_doc.to_ossie_yaml(), encoding="utf-8")
    from_files = OssieParser().parse_mapping(
        map_path, ontology_path=ont_path, semantic_model_path=sm_path
    )
    assert len(from_files.ontology_mappings) == 1
    assert from_files.ontology_mappings[0].semantic_model.name == "sales_model"


def test_parse_ontology_attaches_multiple_standalone_mappings_and_decodes_uri_paths(tmp_path: Path):
    ont_path, sm_path, map_path = _write_bundle(tmp_path)
    second_sm_path = tmp_path / "archive sales.semantic_model.json"
    second_sm = OssieSemanticModel.from_ossie_yaml(_SEMANTIC_MODEL_YAML).model_copy(
        update={"name": "archive_sales"}
    )
    second_sm_path.write_text(second_sm.to_ossie_json(), encoding="utf-8")

    second_map_path = tmp_path / "archive.mapping.json"
    second_map = OssieMappingDocument.from_ossie_yaml(_MAPPING_YAML).model_copy(
        update={
            "name": "archive_mapping",
            "ontology_ref": OssieDocumentReference(name="SalesOntology"),
            "semantic_model_ref": OssieDocumentReference(
                name="archive_sales", iri="./archive%20sales.semantic_model.json"
            ),
        }
    )
    second_map_path.write_text(second_map.to_ossie_json(), encoding="utf-8")

    model = OssieParser().parse(ont_path, mapping_paths=[map_path, second_map_path])
    assert [m.name for m in model.ontology_mappings] == ["sales_mapping", "archive_mapping"]
    assert [m.semantic_model.name for m in model.ontology_mappings] == ["sales_model", "archive_sales"]


def test_split_flights_example_matches_embedded_flights_runtime_model():
    split_mapping = _EXAMPLES_DIR / "flights.mapping.yaml"
    embedded_flights = _EXAMPLES_DIR / "flights.yaml"
    if not split_mapping.is_file() or not embedded_flights.is_file():
        pytest.skip("upstream flights examples not present")

    split_model = OssieParser().parse_mapping(split_mapping)
    embedded_model = OssieParser().parse(embedded_flights)

    assert split_model.name == embedded_model.name
    assert {c.name for c in split_model.ontology.concepts()} == {
        c.name for c in embedded_model.ontology.concepts()
    }
    assert {r.full_name for r in split_model.ontology.relationships} == {
        r.full_name for r in embedded_model.ontology.relationships
    }
    assert len(split_model.ontology_mappings) == 1
    split_om = split_model.ontology_mappings[0]
    embedded_om = embedded_model.ontology_mappings[0]
    assert split_om.semantic_model.name == embedded_om.semantic_model.name
    assert [d.name for d in split_om.semantic_model.datasets] == [
        d.name for d in embedded_om.semantic_model.datasets
    ]
    assert [cm.concept.name for cm in split_om.concept_mappings] == [
        cm.concept.name for cm in embedded_om.concept_mappings
    ]

    _, pairs = OssieToSpecConverter.convert_documents(split_model)
    assert pairs == [
        (
            OssieParser.load_mapping_data(split_mapping),
            OssieParser.load_semantic_model_data(_EXAMPLES_DIR / "flights.semantic_model.yaml"),
        )
    ]


@pytest.mark.parametrize("example_name", ["people", "sap_business_partner"])
def test_split_people_and_sap_examples_round_trip(example_name: str):
    mapping_path = _EXAMPLES_DIR / f"{example_name}.mapping.yaml"
    if not mapping_path.is_file():
        pytest.skip(f"upstream {example_name} example not present")

    parser = OssieParser(
        formula_factory=FormulaFactory(),
        mapping_formula_factory=MappingFormulaFactory(),
    )
    model = parser.parse_mapping(mapping_path)
    ont_doc, pairs = OssieToSpecConverter.convert_documents(model)
    assert len(pairs) == 1
    map_doc, sm_doc = pairs[0]
    assert sm_doc == OssieParser.load_semantic_model_data(
        _EXAMPLES_DIR / f"{example_name}.semantic_model.yaml"
    )

    reparsed = SpecToOssieConverter(
        formula_factory=FormulaFactory(),
        mapping_formula_factory=MappingFormulaFactory(),
    ).convert(ont_doc, mappings=[(map_doc, sm_doc)])
    _, pairs_again = OssieToSpecConverter.convert_documents(reparsed)
    assert pairs_again == pairs


def test_convert_mapping_rejects_mismatched_reference_names():
    ont_doc = OssieOntologyModel.from_ossie_yaml(_ONTOLOGY_YAML)
    sm_doc = OssieSemanticModel.from_ossie_yaml(_SEMANTIC_MODEL_YAML)
    map_doc = OssieMappingDocument.from_ossie_yaml(_MAPPING_YAML)

    wrong_ont = map_doc.model_copy(
        update={"ontology_ref": OssieDocumentReference(name="OtherOntology")}
    )
    with pytest.raises(ValueError, match="ontology_ref names 'OtherOntology', expected ontology 'SalesOntology'"):
        SpecToOssieConverter().convert(ont_doc, mappings=[(wrong_ont, sm_doc)])

    wrong_sm = map_doc.model_copy(
        update={"semantic_model_ref": OssieDocumentReference(name="other_model")}
    )
    with pytest.raises(ValueError, match="semantic_model_ref names 'other_model', expected semantic model 'sales_model'"):
        SpecToOssieConverter().convert(ont_doc, mappings=[(wrong_sm, sm_doc)])


def test_convert_mapping_rejects_second_mapping_for_same_semantic_model():
    ont_doc = OssieOntologyModel.from_ossie_yaml(_ONTOLOGY_YAML)
    sm_doc = OssieSemanticModel.from_ossie_yaml(_SEMANTIC_MODEL_YAML)
    first = OssieMappingDocument.from_ossie_yaml(_MAPPING_YAML)
    second = first.model_copy(update={"name": "sales_mapping_duplicate_pair"})

    with pytest.raises(
        ValueError,
        match="Semantic model 'sales_model' is already mapped to ontology 'SalesOntology' by mapping 'sales_mapping'",
    ):
        SpecToOssieConverter().convert(ont_doc, mappings=[(first, sm_doc), (second, sm_doc)])

    embedded_ont = OssieOntologyModel.from_ossie_yaml(
        f"""
{_ONTOLOGY_YAML}
ontology_mappings:
  - name: embedded_sales
    semantic_model:
      version: 0.3.0.dev0
      name: sales_model
      datasets:
        - name: ORDERS
          source: sales.public.orders
          fields:
            - name: id
              expression:
                sql: order_id
    concept_mappings: []
"""
    )
    with pytest.raises(
        ValueError,
        match="Semantic model 'sales_model' is already mapped to ontology 'SalesOntology' by mapping 'embedded_sales'",
    ):
        SpecToOssieConverter().convert(embedded_ont, mappings=[(first, sm_doc)])


def test_parse_mapping_rejects_unresolvable_reference_iris(tmp_path: Path):
    _, _, map_path = _write_bundle(tmp_path)
    base_map = OssieMappingDocument.from_ossie_yaml(_MAPPING_YAML)

    no_iri = base_map.model_copy(
        update={"ontology_ref": OssieDocumentReference(name="SalesOntology")}
    )
    map_path.write_text(no_iri.to_ossie_yaml(), encoding="utf-8")
    with pytest.raises(ValueError, match="ontology_ref 'SalesOntology' has no iri"):
        OssieParser().parse_mapping(map_path)

    remote_iri = base_map.model_copy(
        update={
            "semantic_model_ref": OssieDocumentReference(
                name="sales_model", iri="https://example.com/sales.yaml"
            )
        }
    )
    map_path.write_text(remote_iri.to_ossie_yaml(), encoding="utf-8")
    with pytest.raises(ValueError, match="semantic_model_ref iri 'https://example.com/sales.yaml' is not a local path reference"):
        OssieParser().parse_mapping(map_path)

    nul_iri = base_map.model_copy(
        update={
            "semantic_model_ref": OssieDocumentReference(
                name="sales_model", iri="./bad%00name.yaml"
            )
        }
    )
    map_path.write_text(nul_iri.to_ossie_yaml(), encoding="utf-8")
    with pytest.raises(ValueError, match="does not name a valid file path"):
        OssieParser().parse_mapping(map_path)
