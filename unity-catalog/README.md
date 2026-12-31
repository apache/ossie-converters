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

This package converts Apache Ossie semantic models into
[Unity Catalog Open Source](https://github.com/unitycatalog/unitycatalog)
`v0.8.0` artifacts: catalog, schema, table, and metric-view payloads.

The existing [`databricks/`](../databricks/README.md) converter compiles Ossie
queries and Databricks metric views. This converter targets the open-source
Unity Catalog REST APIs shipped in `v0.8.0`. It does not reuse the Databricks
query compiler.

Unity Catalog `/knowledge` (domains, pages, snippets, and Turtle) is not in
OSS `v0.8.0`. Ontology and mapping conversion will follow once Unity Catalog
releases those APIs.

## Architecture

```
Ossie semantic model
         │
         ▼
Rust converter library
         │
         ▼
catalog payloads
catalogs, schemas, tables, METRIC_VIEW YAML
         │
         ▼
offline bundle  or  REST deploy
```

The Rust crate is the single converter implementation. The native
`ossie-unity-catalog` CLI is the supported command-line surface. The Python
package is an importable PyO3/maturin API over that library: it translates
arguments, results, warnings, and errors, and it does not install a console
script.

## Mapping

| Ossie | Unity Catalog OSS | Notes |
|---|---|---|
| Semantic model | Catalog + schema | Model name and version stay on catalog properties. Relationships stay on `ossie.relationships`. |
| Dataset | Metric view source | The metric view reads the dataset `source` directly. A string source or a `kind: table` source is accepted; other source kinds are rejected. An `EXTERNAL` table is created only with `--include-dataset-tables`, and that flag requires `--storage-location`. When that stub is emitted, the metric view `source` and `view_dependencies` use the stub's `catalog.schema.table` name. A SQL `source` becomes a `VIEW`. |
| Field | Metric-view dimension | Spark `version: "0.1"` members contain only `name` and `expr`. Column `type_name`, `type_text`, and `type_json` follow the Ossie field datatype when it is known. Descriptions stay on the metric-view columns. `display_name` and `extended_metadata` stay on the `ossie.fields` records and round-trip. |
| Dataset metric | Metric view measure | Metric-view YAML uses Unity Catalog OSS / Spark `version: "0.1"`. Measure columns use the Ossie metric datatype when it is known. Measures that are not aggregate expressions, that name a column outside every aggregate, or that use a window function are omitted with `UNSUPPORTED_MEASURE`. |
| Model metric | Model metric view | Spark 4.2 metric views use `version: "0.1"` and reject `joins`. A model metric that reads one dataset is emitted on that dataset source. Cross-dataset metrics are omitted with `CROSS_DATASET_METRIC` and deferred to a follow-up. Model metrics that name no dataset, use a window function, or leave a column outside every aggregate are omitted with `UNSUPPORTED_MEASURE`. `view_dependencies` lists the source as a three-part `catalog.schema.table` name. |
| Semantic relationship | Catalog property `ossie.relationships` | Join columns stay structured so names that contain `=` or `,` round-trip. |

## Open source today and Databricks managed features

| Capability | Unity Catalog OSS `v0.8.0` | Databricks managed |
|---|---|---|
| Catalogs, schemas, tables, comments | Yes, `api/all.yaml` | Yes |
| Metric views | Yes, table type `METRIC_VIEW` | Yes, Databricks metric-view YAML `1.1` via `databricks/` |
| Query compiler / wide-table SQL | Not in this package | `databricks/` |
| Domains, pages, snippets, Turtle | Not in `v0.8.0` | Unity Ontology |

## Layout

The Rust crate is self-contained in `unity-catalog/rust/`. The Python package is
a PyO3/maturin binding over that crate.

```text
unity-catalog/
├── README.md
├── python/          # pyproject.toml, importable API, tests/, uv.lock
├── rust/            # Cargo.toml, Cargo.lock, src/, tests/
└── fixtures/        # shared inputs and case descriptors
```

`unity-catalog/rust/tests/fixtures.rs` runs every case in `fixtures/cases.yaml`
against the native `ossie-unity-catalog` CLI.

## Setup

Build the native CLI:

```bash
git submodule update --init
cd unity-catalog/rust
cargo build --release --locked
export PATH="$PWD/target/release:$PATH"
```

A Rust toolchain is required to build the CLI. Install `ossie-unity-catalog` on
`PATH` before running conversion commands or the interop harness.

The Python package is the importable API. Building it also compiles the Rust
crate:

```bash
cd unity-catalog/python
uv sync
```

## Convert offline

```bash
ossie-unity-catalog to-unity-catalog \
  -i ../../ossie/compliance/wide_table/retail/retail_model.ossie.yaml \
  -o /tmp/retail-uc

ossie-unity-catalog from-unity-catalog \
  -i /tmp/retail-uc \
  -o /tmp/retail.ossie.yaml
```

`from-unity-catalog` defaults to `--source-mode governed`. Pass
`--source-mode bypass-metric-view-governance` to restore the underlying tables
and expressions. That mode always warns, because querying the sources directly
can expose columns the metric view omitted.

The output directory contains `bundle.json`, OpenAPI payloads, and metric-view
YAML.

## Metric views and dataset sources

Each dataset metric view sets `source` to the Ossie dataset `source`, the same
choice the Databricks converter makes. Field expressions name columns of that
source, including renamed columns such as `sql: o_id` for a field named
`order_id`. The view therefore reads the table that already holds those
columns. With `--include-dataset-tables`, the metric view reads the stub
table this converter emits in the target catalog and schema, and
`view_dependencies` names that same stub. Model-scoped metrics that read one
dataset use that dataset source. A measure column of the source dataset is
rewritten to the metric-view `source` alias. Cross-dataset model metrics are
omitted with `CROSS_DATASET_METRIC`. Measures that Spark 4.2 cannot query,
including window functions, a column outside every aggregate, and a
model-scoped `COUNT(*)` that names no dataset, are omitted with
`UNSUPPORTED_MEASURE`. `view_dependencies` lists the source as a
Unity Catalog three-part name: a 1-part or 2-part source is qualified with the
target catalog and schema, a 3-part source is kept, a SQL source depends on the
`VIEW` this converter emits, and a stubbed dataset depends on the stub.
Conversion fails when a source cannot be resolved to a `catalog.schema.table`
name, and deploy rejects a metric view whose dependencies are missing or not
three-part. Spark 4.2 rejects metric-view `joins` and any `version` other than
`"0.1"`, so this converter does not emit either. Cross-dataset model metrics
are reported as unsupported and left for a follow-up.

Spark 4.2.0 reads metric-view `version: "0.1"` members with only `name` and
`expr`. The converter writes that shape. Descriptions are stored on the
metric-view columns and restored from there. Field `display_name` and
`extended_metadata` are stored on the structured `ossie.fields` records and
restored from those records. They are omitted from the records when the
source field does not set them. Synonyms stay on dataset table properties.

Every table column, including metric-view columns, carries a Spark
`StructField` in `type_json`: `name`, `type`, `nullable`, and `metadata`.
When the Ossie field or metric declares a datatype, the metric-view column
uses the matching Unity Catalog type. Unknown datatypes fall back to
`STRING`. Metric-view payloads include at least one `view_dependencies`
entry. If a table create fails, deploy deletes every table this deploy
created, in reverse order, then the schema, then the catalog, so the next
run does not stop on a leftover catalog. The returned error keeps the
original create failure and adds rollback details when cleanup also fails.

## Dataset tables

By default the converter does not create `EXTERNAL` Parquet tables for dataset
sources. The source tables are assumed to already exist in Unity Catalog under
the names the Ossie model uses, and the metric views read those tables.

Pass `--include-dataset-tables` when those tables do not exist yet, for example
in a sandbox, a demo, or an offline round trip. The flag is a fallback: it
stubs an `EXTERNAL` table per dataset so deploy has a table payload to create.
Those stubs land in the target catalog and schema, including when `--schema`
is omitted and the schema defaults to the model name. Metric-view `source`
and `view_dependencies` use the stub names so deploy can resolve every
dependency.
Unity Catalog OSS rejects an `EXTERNAL` table without `storage_location`, so
`--include-dataset-tables` requires `--storage-location`. Conversion fails
with that requirement when the flag is set and the location is missing.
Offline conversion without `--include-dataset-tables` can omit
`--storage-location`. Reverse conversion does not need the stubs, because
dataset fields, sources, and keys are also stored on the metric-view
properties.

## Reverse source modes

`from-unity-catalog --source-mode governed` is the default. The restored
dataset `source` is the metric view itself
(`<catalog>.<schema>.<metric_view_name>`), so Unity Catalog permissions,
exposed columns, and the metric-view `filter` stay in force. Dimensions become
identifier references to the exposed metric-view columns. A field that is not
a metric-view dimension, such as a `SNOWFLAKE`-only expression omitted at
export, keeps its dialect entries and does not get a fabricated portable
`sql` that names a missing column. The converter warns `FIELD_UNEXPOSED`.
Each metric always gets a `SPARK` `MEASURE(source.<measure>)` entry, matching
Apache Spark 4.2 `MEASURE()` and the Unity Catalog OSS tutorial. When the
measure reads only exposed dimensions, the converter also writes portable
`sql` in terms of those dimension names, including qualified inputs such as
`SUM(source.amount)`. When a measure reads a column that is not exposed, the
converter omits portable `sql`, keeps `MEASURE()`, and warns
`METRIC_UNEXPOSED_INPUTS`. Measures with `window:` or `COUNT_IF(...)` stay
non-portable: portable `sql` is omitted, `MEASURE()` is kept, and the
converter warns `METRIC_NOT_PORTABLE`. Governed mode does not wrap the source
in `SELECT * ... WHERE`. Model-scoped metric views become governed datasets
whose `source` is the model metric view, so the current definition and
`filter` stay in force. Bypass mode instead round-trips the original Ossie
document from `ossie.*` properties.

Governed reverse also imports metric views created directly in Apache Spark
that have no `ossie.*` properties. The restored dataset `source` is the metric
view, dimensions become identifier fields, and measures keep `MEASURE()`.
`inputs/spark_tutorial_metric_view` is the Unity Catalog OSS tutorial view
used to exercise that import independently of the exporter.

`from-unity-catalog --source-mode bypass-metric-view-governance` restores the
underlying table or SQL for migration. The converter always warns
`BYPASS_METRIC_VIEW_GOVERNANCE`, even when the metric view has no filter,
because querying the underlying sources can expose omitted columns. A dataset
metric-view `filter` is applied by rewriting the dataset `source` to
`SELECT * FROM <source> WHERE <filter>`, or
`SELECT * FROM (<source>) AS _mv WHERE <filter>` when the source is already a
SQL query. The converter warns that the filter was applied through that
`SELECT * ... WHERE` wrapper. Ossie `dataset.source` accepts a table name or a
query, and the pinned validator accepts both forms. Re-export treats the
wrapped `SELECT` as a SQL dataset source and emits a `VIEW`; it does not
reconstruct metric-view `filter`. A model-scoped metric-view filter has no
dataset source to wrap, so bypass import warns and restores the original
model metrics from `ossie.metrics`.

The library reverse functions take the same `source_mode` argument.

## Dialects, names, and keys

At export, a metric-view expression uses portable `sql`, or a Spark-runnable
dialect (`SPARK` or `ANSI_SQL`). `DATABRICKS` expressions are not treated as
Spark-runnable. Any other dialect, such as `DAX`,
`TABLEAU`, or `HOLISTICS_SQL`, is left out of the metric view with a warning.
The converter does not copy that vendor text into `expr` and does not invent
an expression from the member name. The original expression and dialect stay
on the bundle. At import, a non-portable entry is restored under
`nonportable_dialects` with its original dialect, never as portable `sql`.

Two fields on the same dataset that normalize to the same Unity Catalog column
name, such as `item id` and `item_id`, stop conversion. The error names both
original field names.

Primary keys and relationship join columns are stored as ordered structured
data. Keys that contain `=` or `,`, such as `buyer=key` or `acct,id`,
round-trip unchanged.

## Spec validation

`tests/test_spec_round_trip.py` converts every semantic model in this
repository that currently passes the pinned `ossie/validation/validate.py`
check, reverses the bundle through the Python binding in governed and
`bypass-metric-view-governance` mode, and runs `validate.py` again on each
restored document. Bypass reverse of the shared fixtures also checks that
dataset sources and expressions round-trip. CI fails if the converter emits an
Ossie document the pinned spec rejects.

```bash
ossie-unity-catalog to-unity-catalog \
  -i ../../ossie/compliance/wide_table/retail/retail_model.ossie.yaml \
  -o /tmp/retail-uc \
  --include-dataset-tables \
  --storage-location file:///tmp/ossie
```

## Deploy to a local Unity Catalog server

```bash
export UC_TOKEN=...   # omit when the server runs without authorization
ossie-unity-catalog deploy -i /tmp/retail-uc --uri http://localhost:8080
```

`deploy` creates the catalog, schema, and tables. A failed create rolls back
tables first, then the schema and catalog.

## Python API

```python
from ossie_unity_catalog import convert_ossie_to_unity_catalog, convert_unity_catalog_to_ossie

bundle = convert_ossie_to_unity_catalog("retail_model.ossie.yaml").value
model = convert_unity_catalog_to_ossie(bundle, source_mode="governed").value
bypassed = convert_unity_catalog_to_ossie(
    bundle, source_mode="bypass-metric-view-governance"
).value
```

The library reverse functions take the same `source_mode` argument as the CLI.
`--include-dataset-tables` maps to `ConvertOptions.include_dataset_tables` and
still requires `storage_location`.

## Tests

```bash
cd unity-catalog/python
uv run ruff check
uv run ruff format --check
uv run pytest
cargo fmt --manifest-path ../rust/Cargo.toml --check
cargo clippy --manifest-path ../rust/Cargo.toml --all-targets --locked -- -D warnings
cargo test --manifest-path ../rust/Cargo.toml --locked
cargo build --release --locked --manifest-path ../rust/Cargo.toml
```

The suite converts the shared fixtures in `unity-catalog/fixtures/`, round-trips
Ossie → Unity Catalog → Ossie, and validates payloads against the vendored
Unity Catalog OSS `v0.8.0` `api/all.yaml` in `unity-catalog/rust/openapi/`.
That file is the single vendored copy from tag `v0.8.0` at commit
`9b024ca1ec65aaedbc49d3d6df4db7e57d1c00d7`; `openapi/PROVENANCE` records the
SHA-256 checksum that the tests verify. Conversion validates those payloads
in the shared Rust export path.
