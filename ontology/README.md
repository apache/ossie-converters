<!--
  Licensed to the Apache Software Foundation (ASF) under one
  or more contributor license agreements.  See the NOTICE file
  distributed with this work for additional information
  regarding copyright ownership.  The ASF licenses this file
  to you under the Apache License, Version 2.0 (the
  "License"); you may not use this file except in compliance
  with the License.  You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

  Unless required by applicable law or agreed to in writing,
  software distributed under the License is distributed on an
  "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
  KIND, either express or implied.  See the License for the
  specific language governing permissions and limitations
  under the License.
-->

# Ossie Ontology Converters

Converters between Ossie and Spec ontology formats.

The Palantir → Ossie converter ([`palantir/`](../palantir/README.md)), the
Ossie → RelationalAI converter ([`relationalai/`](../relationalai/README.md)),
the LinkML ↔ Ossie converters ([`linkml/`](../linkml/README.md)), the OWL ↔
Ossie converters ([`owl/`](../owl/README.md)), the Ossie → SHACL converter
([`shacl/`](../shacl/README.md)) and the RDFS ↔ Ossie converters
([`rdfs/`](../rdfs/README.md)) are built on this package but live in their own
directories.

| Converter               | Direction |
|-------------------------|-----------|
| `ossie_to_spec`         | Ossie model → Spec YAML |
| `spec_to_ossie`         | Spec YAML → Ossie model |

## Prerequisites

- [uv](https://docs.astral.sh/uv/) — Python package and dependency manager

Install uv if you don't have it:

```bash
brew install uv
```

## Setup

```bash
cd ontology
uv sync
```

## Generating / updating the lock file

`uv.lock` is produced by uv from `pyproject.toml`. Run this whenever you add or
change a dependency:

```bash
uv lock
uv sync
```

## Usage

The package is importable as `ossie_ontology` after installation:

```python
from ossie_ontology.converter.ossie_to_spec.converter import OssieToSpecConverter
from ossie_ontology.converter.spec_to_ossie.converter import SpecToOssieConverter
```

The Spec side uses the shared `ossie.models` types (`OssieOntologyModel`,
`OssieMappingDocument`, and `OssieSemanticModel`) from the `apache-ossie`
package (resolved from the `ossie/` submodule). Read and write them with their
own `from_ossie_yaml(text)` and `to_ossie_yaml()` methods (or the `_json`
variants).

For standalone three-document bundles (`*.ontology.yaml`,
`*.semantic_model.yaml`, `*.mapping.yaml`), load from a mapping file with
`OssieParser().parse_mapping(Path("flights.mapping.yaml"))` (or attach mapping
files to an ontology with `OssieParser().parse(ontology_path, mapping_paths=[...])`),
convert pre-loaded DTOs with `SpecToOssieConverter().convert(ontology_doc, mappings=[(mapping_doc, semantic_model_doc)])`,
and export split documents with `OssieToSpecConverter.convert_documents(model)`.

`ossie_ontology.spec`, which held the converter's own copy of these models, is
deprecated. It still re-exports the shared models under their old names
(`OssieSpec` is `OssieOntologyModel`, `ConceptComponent` is
`OssieConceptComponent`, and so on), and each name raises a
`DeprecationWarning` naming its `ossie.models` replacement. Only the names carry
over: `load_yaml` / `dump_yaml` are now `from_ossie_yaml` / `to_ossie_yaml`, and
the models follow `ossie.models` (frozen, absent lists are `None`). The module
will be removed once nothing in progress imports it.

`OssieParser` parses and validates `derived_by` and `requires` expressions into
an AST by default. To keep formulas as raw text instead, pass the plain
`FormulaFactory` and `MappingFormulaFactory` from `ossie_ontology.model`.
`SpecToOssieConverter` takes the same argument and defaults the same way.

## Running the tests

```bash
uv run pytest
```

Regenerate pytest snapshots after an intentional output change:

```bash
uv run pytest --snapshot-update
```
