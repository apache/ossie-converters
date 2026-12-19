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

"""Payloads match Unity Catalog OpenAPI schemas and the knowledge vocabulary."""

from rdflib import RDF, Graph, Namespace

from ossie_unity_catalog import ConvertOptions, convert_ossie_to_unity_catalog
from ossie_unity_catalog.validate import load_openapi, validate_bundle, vocabulary_terms

UC = Namespace("https://unitycatalog.io/ns/knowledge#")


def test_retail_bundle_matches_openapi(retail_model, openapi_path):
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    ).value
    validate_bundle(bundle, load_openapi(openapi_path))


def test_flights_ontology_matches_openapi(flights_ontology, openapi_path):
    bundle = convert_ossie_to_unity_catalog(flights_ontology).value
    validate_bundle(bundle, load_openapi(openapi_path))


def test_exported_turtle_uses_declared_vocabulary(retail_model, vocabulary_path):
    bundle = convert_ossie_to_unity_catalog(
        retail_model, options=ConvertOptions(storage_location="file:///tmp/ossie")
    ).value
    declared = vocabulary_terms(vocabulary_path)
    graph = Graph()
    graph.parse(data=bundle["turtle"], format="turtle")
    used = set()
    for predicate in graph.predicates():
        text = str(predicate)
        if text.startswith(str(UC)):
            used.add(text[len(str(UC)) :])
    for obj in graph.objects():
        text = str(obj)
        if text.startswith(str(UC)):
            used.add(text[len(str(UC)) :])
    # rdf:type objects and predicates must be declared in the vocabulary file.
    missing = sorted(term for term in used if term not in declared)
    assert missing == []
    assert (None, RDF.type, UC.ExportPage) in graph or any(graph.subjects(RDF.type, UC.ExportPage))
