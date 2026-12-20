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
| Dataset | Metric view source + CLASS page | The metric view reads the dataset `source` directly. An `EXTERNAL` table is created only with `--include-dataset-tables`. A SQL `source` becomes a `VIEW`. |
| Field | Metric-view dimension + PROPERTY page | Spark `version: "0.1"` members contain only `name` and `expr`. Descriptions stay on the metric-view columns. `display_name` and `extended_metadata` stay on the `ossie.fields` records and round-trip. |
| Dataset metric | Metric view measure + PROPERTY page | Metric-view YAML uses Unity Catalog OSS / Spark `version: "0.1"`. |
| Model metric | Model metric view + PROPERTY page on the model class | The view source and `view_dependencies` come from the datasets named in the metric expressions. |
| Semantic relationship | RELATIONSHIP page | Cardinality maps `ManyToOne` → `MANY_TO_ONE`, and the same for the other Ossie values. The page body keeps a readable `Join:` line and a structured `Join-Keys:` record. |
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

Python stays the reference implementation. Rust implements the same conversion
contract. Both languages read one fixture suite. The Rust crate is
self-contained in `unity-catalog/rust/`.

```text
unity-catalog/
├── README.md
├── python/          # pyproject.toml, src/, tests/, uv.lock
├── rust/            # Cargo.toml, Cargo.lock, src/, tests/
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
cargo build --manifest-path ../rust/Cargo.toml --locked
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

## Metric views and dataset sources

Each dataset metric view sets `source` to the Ossie dataset `source`, the same
choice the Databricks converter makes. Field expressions name columns of that
source, including renamed columns such as `sql: o_id` for a field named
`order_id`. The view therefore reads the table that already holds those
columns. Model-scoped metrics use the source of each dataset named in the
expression, and `view_dependencies` lists those same sources.

Spark 4.2.0 reads metric-view `version: "0.1"` members with only `name` and
`expr`. The converter writes that shape. Descriptions are stored on the
metric-view columns and restored from there. Field `display_name` and
`extended_metadata` are stored on the structured `ossie.fields` records and
restored from those records. They are omitted from the records when the
source field does not set them. Synonyms stay on pages and snippets.

Every table column, including metric-view columns, carries a Spark
`StructField` in `type_json`: `name`, `type`, `nullable`, and `metadata`.
Metric-view payloads include at least one `view_dependencies` entry. If a
table create fails, deploy deletes the catalog and schema that this deploy
created, so the next run does not stop on a leftover catalog.

## Dataset tables

By default the converter does not create `EXTERNAL` Parquet tables for dataset
sources. The source tables are assumed to already exist in Unity Catalog under
the names the Ossie model uses, and the metric views read those tables.

Pass `--include-dataset-tables` when those tables do not exist yet, for example
in a sandbox, a demo, or an offline round trip. The flag is a fallback: it
stubs an `EXTERNAL` table per dataset so deploy has a table payload to create.
`--storage-location` applies only to those stub tables. Reverse conversion
does not need the stubs, because dataset fields, sources, and keys are also
stored on the metric-view properties.

A metric-view `filter` is not an Ossie field. On import, a dataset metric-view
filter is applied by rewriting the dataset `source` to
`SELECT * FROM <source> WHERE <filter>`, or
`SELECT * FROM (<source>) AS _mv WHERE <filter>` when the source is already a
SQL query. The converter warns that the filter was applied through that
`SELECT * ... WHERE` wrapper. Ossie `dataset.source` accepts a table name or a
query, and the pinned validator accepts both forms. Re-export treats the
wrapped `SELECT` as a SQL dataset source and emits a `VIEW`; it does not
reconstruct metric-view `filter`. A model-scoped metric-view filter has no
dataset source to wrap, so import warns and leaves the model metrics unchanged.

## Dialects, names, and keys

At export, a metric-view expression uses portable `sql`, or a Spark-runnable
dialect (`DATABRICKS` or `ANSI_SQL`). Any other dialect, such as `DAX`,
`TABLEAU`, or `HOLISTICS_SQL`, is left out of the metric view with a warning.
The converter does not copy that vendor text into `expr` and does not invent
an expression from the member name. The original expression and dialect stay
on the bundle. At import, a non-portable entry is restored under
`nonportable_dialects` with its original dialect, never as portable `sql`.

Two fields on the same dataset that normalize to the same Unity Catalog column
name, such as `item id` and `item_id`, stop conversion. The error names both
original field names.

Primary keys and relationship join columns are stored as ordered structured
data. The readable `Join:` line stays in the page body for display. Keys that
contain `=` or `,`, such as `buyer=key` or `acct,id`, round-trip unchanged.

## Ontology import

Reverse conversion restores `verbalizes` on every relationship, reading the
first verbalization from the page body and using a fallback such as
`{Airport} has {City}` when the body has none. A unary relationship exported
as a DEFAULT page, such as `Flight.canceled`, comes back as a relationship
without roles rather than as an ontology-level `requires` entry.

Import warns when a construct cannot be restored: value types, and
concept-level constraints that come back on the ontology. `identify_by` and
`derived_by` are restored when the exporter recorded them on the page body.

## Spec validation

`tests/test_spec_round_trip.py` converts every semantic model and ontology in
this repository that currently passes the pinned `ossie/validation/validate.py`
check, reverses the bundle with both the Python and Rust converters, and runs
`validate.py` again on each restored document. CI fails if either port emits
an Ossie document the pinned spec rejects.

```bash
uv run ossie-unity-catalog to-unity-catalog \
  -i ../../ossie/compliance/wide_table/retail/retail_model.ossie.yaml \
  -o /tmp/retail-uc \
  --include-dataset-tables \
  --storage-location file:///tmp/ossie
```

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
cargo test --manifest-path ../rust/Cargo.toml --locked
```

The suite converts the shared fixtures in `unity-catalog/fixtures/`, round-trips
Ossie → Unity Catalog → Ossie, checks Turtle against the vendored knowledge
vocabulary, and validates payloads against the vendored ontology-branch
`api/all.yaml`. `tests/test_parity.py` and `rust/tests/parity.rs` compare both
CLIs on every case in `fixtures/cases.yaml`.
