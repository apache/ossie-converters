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

"""Ontology concepts, properties, and relationships become typed pages."""

from ossie_unity_catalog import convert_ossie_to_unity_catalog


def test_flights_ontology_emits_typed_pages(flights_ontology):
    bundle = convert_ossie_to_unity_catalog(flights_ontology).value
    assert bundle["source_kind"] == "ontology"
    classes = {page["display_name"] for page in bundle["pages"] if page["page_type"] == "CLASS"}
    assert {"Airport", "Flight", "City"} <= classes
    properties = [page for page in bundle["pages"] if page["page_type"] == "PROPERTY"]
    assert any(page["display_name"] == "name" for page in properties)
    relationships = [page for page in bundle["pages"] if page["page_type"] == "RELATIONSHIP"]
    assert any(page["display_name"] == "city" for page in relationships)
    city = next(page for page in relationships if page["display_name"] == "city")
    assert city["cardinality"] == "MANY_TO_ONE"
    defaults = [page for page in bundle["pages"] if page["page_type"] == "DEFAULT"]
    assert defaults
    assert bundle["snippets"]


def test_flights_mapping_grounds_classes_to_tables(
    flights_mapping, flights_model, flights_ontology
):
    bundle = convert_ossie_to_unity_catalog(
        flights_mapping,
        semantic_model=flights_model,
        ontology=flights_ontology,
    ).value
    assert bundle["tables"]
    mappings = [link for link in bundle["page_links"] if link["category"] == "DATA_MAPPING"]
    assert mappings
