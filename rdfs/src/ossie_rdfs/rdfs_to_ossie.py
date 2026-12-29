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


"""Converter from an RDFS vocabulary to OssieOntology (runtime semantic model).

`ohi_linkml` – the `neverblink-linkml` distribution – reads the vocabulary
into a LinkML schema (`load_owl`, which reads RDFS as well as OWL) and emits
an Ossie document from that (`Schema.ossie`). This module feeds the document
through the existing spec -> model conversion from `apache-ossie-ontology`,
so the result is the same OssieOntology every other Ossie converter produces.

Pairs with ossie_to_rdfs.OssieToRdfsConverter for the other direction."""

from __future__ import annotations

import warnings
from pathlib import Path

import ohi_linkml

from ossie.models import OssieOntologyModel
from ossie_ontology.converter.spec_to_ossie.converter import SpecToOssieConverter
from ossie_ontology.model import FormulaFactory, MappingFormulaFactory, OssieOntology


class RdfsToOssieConverter:
    """Converts an RDFS vocabulary, as Turtle or N-Triples, to OssieOntology.

    Every `rdfs:Class` becomes an entity type, with `extends` from
    `rdfs:subClassOf`. Every `rdf:Property` becomes a relationship of the
    concept in its `rdfs:domain`, with its `rdfs:range` as the role's concept
    (`Any` when the range says nothing, such as `rdfs:Literal`). RDFS cannot
    say that a property has one value, so relationships get no multiplicity.
    `rdfs:label` and `rdfs:comment` fill the verbalization and description.

    The conversion has two steps, and only losses in the first are reported.
    RDFS -> LinkML reports what it does not read, such as individuals, with
    `warnings.warn` (one `UserWarning` per kind). LinkML -> Ossie then drops,
    without any warning, every property with no `rdfs:domain`, since an Ossie
    relationship belongs to a concept. The mapping is documented at
    https://linkml.ohi.dev/docs/importers/owl/ and
    https://linkml.ohi.dev/docs/generators/ossie/

    Takes the same *formula_factory* / *mapping_formula_factory* as
    SpecToOssieConverter, because it hands the spec -> model step to it. Left
    unset, SpecToOssieConverter's defaults apply and every formula is parsed.

        model = RdfsToOssieConverter().convert_file("vocabulary.ttl")
        model = RdfsToOssieConverter().convert(vocabulary_ttl)
    """

    def __init__(self, formula_factory: FormulaFactory | None = None,
                 mapping_formula_factory: MappingFormulaFactory | None = None):
        # Left as given so SpecToOssieConverter applies its own default (the
        # parsing factories).
        self._formula_factory = formula_factory
        self._mapping_formula_factory = mapping_formula_factory

    def convert(
        self,
        document: str,
        name: str | None = None,
        metadata_language: str = "en",
    ) -> OssieOntology:
        """Convert a vocabulary held in memory, as Turtle or N-Triples.

        *name* names the ontology. By default it is the vocabulary's
        `rdfs:label` if that is a usable name, else the prefix of most of its
        terms. *metadata_language* picks the language of labels and comments in
        vocabularies that carry translations. Where a label or comment has no
        text in that language, text in another language or without a language
        tag is used instead, so nothing is dropped for its language.
        """
        return self.to_model(self._to_spec(document, name, metadata_language))

    def convert_file(
        self,
        path: str | Path,
        name: str | None = None,
        metadata_language: str = "en",
    ) -> OssieOntology:
        """Read a vocabulary from disk, as Turtle or N-Triples, and convert it.
        The options are those of `convert`."""
        document = Path(path).read_text(encoding="utf-8")
        return self.to_model(self._to_spec(document, name, metadata_language))

    def convert_to_spec(
        self,
        document: str,
        name: str | None = None,
        metadata_language: str = "en",
    ) -> OssieOntologyModel:
        """Convert a vocabulary, stopping at the spec DTO.

        The shorter path when the caller only wants to write the Ossie document
        out rather than build the runtime model; `to_model` builds it later.
        """
        return self._to_spec(document, name, metadata_language)

    def to_model(self, spec: OssieOntologyModel) -> OssieOntology:
        """Build the runtime model from a spec DTO, such as one from
        `convert_to_spec`, with this converter's formula factories. Raises if
        the document is not valid Ossie."""
        return SpecToOssieConverter(
            formula_factory=self._formula_factory,
            mapping_formula_factory=self._mapping_formula_factory,
        ).convert(spec)

    @staticmethod
    def _to_spec(document: str, name: str | None, metadata_language: str) -> OssieOntologyModel:
        # Called straight from every public method, so stacklevel=3 always
        # points the warnings at the caller's code rather than at this module.
        # No input format is passed: ohi's Turtle reader also reads N-Triples.
        with ohi_linkml.load_owl(document, config={"name": name} if name else None) as schema:
            # One line per kind of thing the import does not read, e.g. individuals.
            for warning in schema.not_imported["warnings"]:
                warnings.warn(warning, UserWarning, stacklevel=3)
            # "schema" keeps what the vocabulary defines, and leaves out the
            # LinkML built-in types it imports (Int8, Float16, ...).
            return OssieOntologyModel.from_ossie_yaml(schema.ossie(
                pruning_mode="schema",
                format="yaml",
                metadata_language=metadata_language,
                # The concepts under `concepts`, each named by `name` (apache/ossie#850).
                ossie_version="v0_3_0_dev0_2",
            ))
