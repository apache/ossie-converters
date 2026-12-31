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

# Apache Ossie Unity Catalog converter (Python)

Importable PyO3/maturin API over the Rust Unity Catalog converter. The
supported CLI is the native `ossie-unity-catalog` binary documented in
[`../README.md`](../README.md). This package does not install a console
script.

## Binding behavior

Python translates arguments, results, warnings, and errors. Parsing,
conversion, OpenAPI validation, serialization, and deployment run in Rust.
Metric views read each dataset `source` directly. A string source or a
`kind: table` source is accepted; other source kinds are rejected. The source
tables are assumed to already exist in Unity Catalog. `include_dataset_tables`
is off by default and stubs `EXTERNAL` tables only when those sources do not
exist yet, such as in a sandbox, a demo, or an offline round trip. That option
requires `storage_location`. When stubs are emitted, metric-view `source` and
`view_dependencies` use the stub `catalog.schema.table` names. Model-scoped
metric views stay on Spark `version: "0.1"` and do not emit `joins`.
Cross-dataset model metrics are omitted with `CROSS_DATASET_METRIC`.
Measures that are not valid Spark 4.2 aggregates are omitted with
`UNSUPPORTED_MEASURE`.
Metric-view columns keep known Ossie datatypes, and `view_dependencies` uses
three-part `catalog.schema.table` names.

Metric-view `version: "0.1"` members contain only `name` and `expr`. Export
uses portable SQL or a Spark-runnable dialect (`SPARK`, `ANSI_SQL`) and
warns when it omits any other dialect, including `DATABRICKS`. Import restores
those dialects under `nonportable_dialects` and writes `MEASURE()` as `SPARK`.
Field names that normalize to the same Unity Catalog column are rejected.
Composite keys are stored as structured data so names containing `=` or `,`
round-trip. Field `display_name` and `extended_metadata` round-trip through
the `ossie.fields` records. A field with no description stays without a
description. `convert_unity_catalog_to_ossie(..., source_mode="governed")`
is the default and reads the metric view itself, including model-scoped views
and Spark metric views that have no `ossie.*` properties.
`source_mode="bypass-metric-view-governance"` restores underlying tables,
always warns, and wraps a dataset metric-view `filter` as a
`SELECT * ... WHERE` dataset source. Conversion targets Unity Catalog OSS
`v0.8.0` catalogs, schemas, tables, and metric views. `/knowledge` conversion
will follow once Unity Catalog releases those APIs.

OpenAPI validation uses the single vendored Unity Catalog OSS `v0.8.0`
document in `../rust/openapi/all.yaml`. `../rust/openapi/PROVENANCE` records
the upstream tag, commit, and SHA-256 checksum.

`tests/test_client.py`, `tests/test_compliance.py`, `tests/test_openapi.py`,
and `tests/test_packaging.py` exercise the transport callback, compliance
fixtures, OpenAPI provenance, and installed wheel and sdist builds. Packaging
tests assert that the wheel and sdist expose the importable API and do not
install an `ossie-unity-catalog` console script.
`tests/test_spec_round_trip.py` revalidates every restored semantic
model with the pinned `ossie/validation/validate.py`.

```python
from ossie_unity_catalog import (
    ConvertOptions,
    convert_ossie_to_unity_catalog,
    convert_unity_catalog_to_ossie,
)

bundle = convert_ossie_to_unity_catalog(
    "retail_model.ossie.yaml",
    options=ConvertOptions(
        include_dataset_tables=True,
        storage_location="file:///tmp/ossie",
    ),
).value
governed = convert_unity_catalog_to_ossie(bundle, source_mode="governed").value
bypassed = convert_unity_catalog_to_ossie(bundle, source_mode="bypass-metric-view-governance").value
```

```bash
uv sync
uv run ruff check
uv run ruff format --check
uv run pytest
uv run --with jsonschema --with pyyaml --with sqlglot pytest tests/test_spec_round_trip.py
```
