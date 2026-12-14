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


"""Converter from OssieOntology (runtime semantic model) to SHACL shapes.

There is no SHACL code here. The ontology goes through LinkML, with both steps
done by `ohi_linkml` – the `neverblink-linkml` distribution, a natively
compiled LinkML implementation: Ossie -> LinkML (`load_ossie`), then
LinkML -> SHACL (`Schema.shacl`)."""

from __future__ import annotations

import json
import warnings
from typing import Literal

import ohi_linkml

from ossie.models import OssieOntologyModel
from ossie_ontology.converter.ossie_to_spec.converter import OssieToSpecConverter
from ossie_ontology.model import OssieOntology


class OssieToShaclConverter:
    """Converts an Ossie ontology into SHACL shapes, returned as RDF text.

    Every entity type becomes a `sh:NodeShape` targeting its class, and each of
    its relationships a property shape with the counts, datatype or class, and
    value ranges that LinkML could carry over.

    Only the ontology crosses over, and only what LinkML can hold: datasets,
    join paths and metrics (`ontology_mappings`) are dropped, and so are
    `derived_by` rules and the expressions LinkML cannot express. Everything
    that is dropped is reported with `warnings.warn` (one `UserWarning` per
    kind). The mapping is documented at
    https://linkml.ohi.dev/docs/importers/ossie/ and
    https://linkml.ohi.dev/docs/generators/shacl/

    Shapes are open by default: data may have properties beyond those in the
    ontology. Pass `closed=True` to reject them.

        shapes_ttl = OssieToShaclConverter.convert(model)
    """

    @staticmethod
    def convert(
        model: OssieOntology,
        schema_id: str | None = None,
        output_format: Literal["ttl", "nt"] = "ttl",
        closed: bool = False,
    ) -> str:
        """Convert a runtime model.

        *schema_id* is the base IRI of the shapes, classes and properties. An
        Ossie ontology carries no IRI of its own, so leaving it unset yields a
        placeholder built from the ontology's name. *output_format* is `ttl`
        (Turtle) or `nt` (N-Triples). *closed* makes every shape closed.
        """
        return OssieToShaclConverter._convert_spec(
            OssieToSpecConverter.convert(model), schema_id, output_format, closed
        )

    @staticmethod
    def convert_spec(
        spec: OssieOntologyModel,
        schema_id: str | None = None,
        output_format: Literal["ttl", "nt"] = "ttl",
        closed: bool = False,
    ) -> str:
        """Convert a spec DTO, skipping the runtime model.

        The shorter path when a document was read straight off disk and never
        needed to be built out into an OssieOntology.
        """
        return OssieToShaclConverter._convert_spec(spec, schema_id, output_format, closed)

    @staticmethod
    def _convert_spec(
        spec: OssieOntologyModel,
        schema_id: str | None,
        output_format: Literal["ttl", "nt"],
        closed: bool,
    ) -> str:
        # Called straight from both public methods, so stacklevel=3 always points
        # the warnings at the caller's code rather than at this module.
        # The schema's own lint warnings (no tree_root class, missing
        # descriptions, ...) are left out: they are about the LinkML in the
        # middle, which the caller never sees. A document that cannot be
        # imported raises SchemaConversionError.
        document = _linkml_compatible_json(spec.to_ossie_json())
        with ohi_linkml.load_ossie(document, schema_id=schema_id) as schema:
            # One line per kind of thing LinkML has no place for, e.g. `derived_by`.
            for warning in schema.not_imported["warnings"]:
                warnings.warn(warning, UserWarning, stacklevel=3)
            return schema.shacl(format=output_format, open=not closed)


def _linkml_compatible_json(document_json: str) -> str:
    """Adapt the current Ossie ontology keys for the LinkML loader.

    `neverblink-linkml` up to 0.19.0 reads ontology concepts from `ontology`
    and names each concept with `concept`. apache/ossie#850 renamed those two
    fields to `concepts` and `name`. A role's `concept` still refers to a
    concept, so it is left as it is. JSON is valid YAML, so preserve the
    document while adapting only those keys at the boundary.

    TODO: NeverBlink-OSS/ohi#581 makes the LinkML importer read both shapes.
    Remove this adapter once `neverblink-linkml` is bumped to a release with it.
    """
    document = json.loads(document_json)
    concepts = document.pop("concepts", None)
    if concepts is None:
        return document_json

    document["ontology"] = [
        {
            "concept": concept["name"],
            **{key: value for key, value in concept.items() if key != "name"},
        }
        for concept in concepts
    ]
    return json.dumps(document)
