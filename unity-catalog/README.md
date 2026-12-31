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

# Apache Ossie converter for Unity Catalog Open Source

This package converts Apache Ossie semantic models and ontologies into
[Unity Catalog Open Source](https://github.com/unitycatalog/unitycatalog)
artifacts: catalog, schema, table, and metric-view payloads, plus the Unity
Ontology layer of domains, typed pages, snippets, and Turtle.

The existing [`databricks/`](../databricks/README.md) converter compiles Ossie
queries and Databricks metric views. This converter targets the open-source
Unity Catalog REST APIs and the ontology branch vocabulary. It does not reuse
the Databricks query compiler.

## Architecture

```
Ossie semantic model / ontology / mapping
                 │
                 ▼
        ossie_unity_catalog.convert
           │              │
           ▼              ▼
   catalog payloads    Unity Ontology
   catalogs, schemas,  domains, CLASS /
   tables, METRIC_VIEW PROPERTY /
   YAML, domain tags   RELATIONSHIP pages,
                       snippets, Turtle
           │              │
           └──────┬───────┘
                  ▼
     offline bundle  or  REST / MCP deploy
```

## Mapping

| Ossie | Unity Catalog OSS | Notes |
|---|---|---|
| Semantic model | Catalog + schema + domain | Domain ID is a slug of the model name. Domain membership is a tag whose key matches the domain `tag_key`. |
| Dataset | Table or view + CLASS page | Three-part `source` names are preserved in table properties. A SQL `source` becomes a `VIEW`. |
| Field | Column + PROPERTY page | Column types follow Ossie `datatype`. The PROPERTY page maps to the table and column. |
| Dataset metric | Metric view measure + PROPERTY page | Metric-view YAML uses Unity Catalog OSS / Spark `version: "0.1"`. |
| Model metric | Model metric view + PROPERTY page on the model class | Cross-dataset SQL is kept as the measure expression and reported. |
| Semantic relationship | RELATIONSHIP page | Cardinality maps `ManyToOne` → `MANY_TO_ONE`, and the same for the other Ossie values. Join columns are stored in the page body. |
| Ontology entity type | CLASS page | `extends` becomes a `CHILD_OF` link. |
| Ontology relationship to a value type | PROPERTY page | Datatype follows the built-in value type the concept extends. |
| Ontology relationship to an entity type | RELATIONSHIP page | Ossie `ManyToOne` / `OneToOne` map to Unity Ontology cardinalities. |
| `requires` and unary relationships | DEFAULT page | Business rules stay readable for curators and MCP search. |
| Description, expression, synonyms, `ai_context` | Page body + snippet | Snippets are the learned layer for MCP consumption. |

## Open source today and Databricks managed features

| Capability | Unity Catalog OSS | Databricks managed |
|---|---|---|
| Catalogs, schemas, tables, comments, tags | Yes, `api/all.yaml` | Yes |
| Domains as tag-backed containers | Yes, `/domains` on the ontology branch | Yes, including subdomains |
| Pages, typed CLASS / PROPERTY / RELATIONSHIP pages | Yes, `/knowledge/pages` | Yes, Unity Ontology pages |
| Snippets and source sync | Yes, `/knowledge/sources` | Yes, learned snippets |
| Turtle export / RDF import vocabulary | Yes, `GET /knowledge/export?format=TURTLE` | Export story differs by workspace |
| Metric views | Yes, Spark `CREATE VIEW ... WITH METRICS`, table type `METRIC_VIEW` | Yes, Databricks metric-view YAML `1.1` via `databricks/` |
| Query compiler / wide-table SQL | Not in this package | `databricks/` |
| Certification, Genie Agents, Unity Search | No | Databricks Unity Ontology |
| MCP ontology tools | Yes, `/api/2.1/unity-catalog/mcp/ontology` | Databricks MCP endpoints |

Unity Catalog `main` does not yet expose the ontology APIs. Use the
`ontology` branch of `unitycatalog/unitycatalog` for domains, pages, snippets,
and Turtle export.

## Dual-language layout

This converter is the reference proposal for a dual-language port. Python stays
the reference implementation. Rust implements the same conversion contract.
Both languages read one fixture suite.

```text
unity-catalog/
├── README.md
├── python/          # pyproject.toml, src/, tests/, uv.lock
├── rust/            # Cargo.toml, src/, tests/; member of the root Cargo workspace
└── fixtures/        # shared inputs and case descriptors
```

Parity means both CLIs, given the same fixture and flags, produce the same exit
code, the same output file tree, and canonically equal JSON, YAML, and Turtle.
`unity-catalog/python/tests/test_parity.py` runs that comparison.

## Setup

```bash
git submodule update --init
cd unity-catalog/python
uv sync
cargo build --manifest-path ../../Cargo.toml
```

## Convert offline

```bash
uv run ossie-unity-catalog to-unity-catalog \
  -i ../../ossie/compliance/wide_table/retail/retail_model.ossie.yaml \
  -o /tmp/retail-uc \
  --storage-location file:///tmp/ossie

uv run ossie-unity-catalog from-unity-catalog \
  -i /tmp/retail-uc \
  -o /tmp/retail.ossie.yaml

uv run ossie-unity-catalog export-turtle \
  -i ../../ossie/examples/flights.ontology.yaml \
  -o /tmp/flights.ttl
```

A mapping document can be converted with its companions:

```bash
uv run ossie-unity-catalog to-unity-catalog \
  -i ../../ossie/examples/flights.mapping.yaml \
  --model ../../ossie/examples/flights.semantic_model.yaml \
  --ontology ../../ossie/examples/flights.ontology.yaml \
  -o /tmp/flights-uc
```

The output directory contains `bundle.json`, OpenAPI payloads, metric-view
YAML, and `ontology.ttl`.

## Deploy to a local Unity Catalog server

```bash
export UC_TOKEN=...   # omit when the server runs without authorization
uv run ossie-unity-catalog deploy -i /tmp/retail-uc --uri http://localhost:8080
uv run ossie-unity-catalog pull -o /tmp/export.ttl --uri http://localhost:8080
```

`deploy` creates the catalog, schema, tables, tags, domain, pages, page links,
and a snippet sync. Pages stay drafts unless `--publish` is set.

## Python

```python
from ossie_unity_catalog import convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie

bundle = convert_ossie_to_unity_catalog("retail_model.ossie.yaml").value
model = convert_unity_catalog_to_ossie(bundle).value
```

## Tests

```bash
uv run ruff check
uv run ruff format --check
uv run pytest
cargo test --workspace
```

The suite converts the shared fixtures in `unity-catalog/fixtures/`, round-trips
Ossie → Unity Catalog → Ossie, checks Turtle against the vendored knowledge
vocabulary, and validates payloads against the vendored ontology-branch
`api/all.yaml`. `tests/test_parity.py` and `rust/tests/parity.rs` compare both
CLIs on every case in `fixtures/cases.yaml`.
