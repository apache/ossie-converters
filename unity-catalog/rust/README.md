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

# Apache Ossie Unity Catalog converter (Rust)

Rust is the single converter implementation. The supported CLI is the native
binary `ossie-unity-catalog`. The Python package binds this crate through PyO3
as an importable API and does not install a console script.
Setup, conversion commands, and the converter layout are documented in
[`../README.md`](../README.md).

```bash
cargo build --release --locked
export PATH="$PWD/target/release:$PATH"
ossie-unity-catalog to-unity-catalog \
  -i ../fixtures/inputs/retail_model.ossie.yaml \
  -o /tmp/retail-uc
```

## Converter behavior

Metric views read each dataset `source` directly. A string source or a
`kind: table` source is accepted; other source kinds are rejected. The source
tables are assumed to already exist in Unity Catalog. `--include-dataset-tables` is off
by default and stubs `EXTERNAL` tables only when those sources do not exist
yet, such as in a sandbox, a demo, or an offline round trip. That flag
requires `--storage-location`, because Unity Catalog OSS `EXTERNAL` tables
need `storage_location`. When stubs are emitted, metric-view `source` and
`view_dependencies` use the stub `catalog.schema.table` names. Model-scoped
metric views stay on Spark `version: "0.1"` and do not emit `joins`.
Cross-dataset model metrics are omitted with `CROSS_DATASET_METRIC`.
Measures that are not valid Spark 4.2 aggregates are omitted with
`UNSUPPORTED_MEASURE`.
Metric-view columns keep the Ossie field or metric datatype when it is known,
and `view_dependencies` uses three-part `catalog.schema.table` names.

Metric-view `version: "0.1"` members contain only `name` and `expr`. Export
uses portable SQL or a Spark-runnable dialect (`SPARK`, `ANSI_SQL`) and
warns when it omits any other dialect, including `DATABRICKS`. Import restores
those dialects under `nonportable_dialects` and writes `MEASURE()` as `SPARK`.
Field names that normalize to the same Unity Catalog column are rejected.
Composite keys are stored as structured data so names containing `=` or `,`
round-trip. Field `display_name` and `extended_metadata` round-trip through
the `ossie.fields` records. A field with no description stays without a
description. `from-unity-catalog --source-mode governed` is the default and
reads the metric view itself, including model-scoped views and Spark metric
views that have no `ossie.*` properties. `--source-mode
bypass-metric-view-governance` restores underlying tables, always warns, and
wraps a dataset metric-view `filter` as a `SELECT * ... WHERE` dataset source.
Conversion targets Unity Catalog OSS `v0.8.0` catalogs, schemas, tables, and
metric views. `/knowledge` conversion will follow once Unity Catalog releases
those APIs.

Export validates `CreateCatalog`, `CreateSchema`, and `CreateTable` payloads
against the vendored Unity Catalog OSS `v0.8.0` OpenAPI document in
`openapi/all.yaml`. `openapi/PROVENANCE` records the upstream tag, commit,
and SHA-256 checksum.
`tests/server_rules.rs` covers the server create rules, dataset sources, the
`0.1` member shape, dialect handling, column collisions, and delimited keys.
`tests/fixtures.rs` runs every shared fixture case. The Python suite
`tests/test_spec_round_trip.py` reverses the same documents through the
binding and revalidates them with the pinned `ossie/validation/validate.py`.

```bash
cargo fmt --check
cargo clippy --all-targets --locked -- -D warnings
cargo test --locked
cargo check --features python --locked
cargo build --release --locked
```
