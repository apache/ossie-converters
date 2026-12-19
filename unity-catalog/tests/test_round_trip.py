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

"""Ossie → Unity Catalog → Ossie, and Turtle round trips."""

import yaml

from ossie_unity_catalog import (
    ConvertOptions,
    convert_ossie_to_unity_catalog,
    convert_unity_catalog_to_ossie,
    import_turtle,
)


def test_semantic_model_round_trip_preserves_datasets_fields_and_metrics(retail_model):
    original = yaml.safe_load(retail_model.read_text(encoding="utf-8"))
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    ).value
    restored = convert_unity_catalog_to_ossie(bundle).value
    assert restored["name"] == original["name"]
    assert {dataset["name"] for dataset in restored["datasets"]} == {
        dataset["name"] for dataset in original["datasets"]
    }
    original_orders = next(item for item in original["datasets"] if item["name"] == "orders")
    restored_orders = next(item for item in restored["datasets"] if item["name"] == "orders")
    assert {field["name"] for field in restored_orders["fields"]} == {
        field["name"] for field in original_orders["fields"]
    }
    assert {metric["name"] for metric in restored_orders.get("metrics") or []} == {
        metric["name"] for metric in original_orders.get("metrics") or []
    }
    assert {rel["name"] for rel in restored.get("relationships") or []} == {
        rel["name"] for rel in original.get("relationships") or []
    }


def test_turtle_round_trip_preserves_typed_pages(retail_model):
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    ).value
    imported = import_turtle(bundle["turtle"])
    original_classes = {
        page["display_name"] for page in bundle["pages"] if page["page_type"] == "CLASS"
    }
    imported_classes = {
        page["display_name"] for page in imported["pages"] if page["page_type"] == "CLASS"
    }
    assert original_classes == imported_classes
    original_props = {
        page["display_name"] for page in bundle["pages"] if page["page_type"] == "PROPERTY"
    }
    imported_props = {
        page["display_name"] for page in imported["pages"] if page["page_type"] == "PROPERTY"
    }
    assert original_props == imported_props


def test_ontology_round_trip_preserves_entity_types(flights_ontology):
    bundle = convert_ossie_to_unity_catalog(flights_ontology).value
    restored = convert_unity_catalog_to_ossie(bundle).value
    names = {concept["name"] for concept in restored["concepts"]}
    assert {"Airport", "Flight", "City", "Runway"} <= names
    airport = next(concept for concept in restored["concepts"] if concept["name"] == "Airport")
    rel_names = {rel["name"] for rel in airport.get("relationships") or []}
    assert "city" in rel_names
