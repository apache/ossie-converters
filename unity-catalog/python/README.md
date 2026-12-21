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

Python reference implementation of the Unity Catalog Open Source converter.
Setup, conversion commands, and the dual-language layout are documented in
[`../README.md`](../README.md).

## Behavior shared with the Rust port

Metric views read each dataset `source` directly. A string source or a
`kind: table` source is accepted; other source kinds are rejected. The source
tables are assumed to already exist in Unity Catalog. `--include-dataset-tables` is off
by default and stubs `EXTERNAL` tables only when those sources do not exist
yet, such as in a sandbox, a demo, or an offline round trip.

Metric-view `version: "0.1"` members contain only `name` and `expr`. Export
uses portable SQL or a Spark-runnable dialect (`DATABRICKS`, `ANSI_SQL`) and
warns when it omits any other dialect. Import restores those dialects under
`nonportable_dialects`. Field names that normalize to the same Unity Catalog
column are rejected. Composite keys are stored as structured data so names
containing `=` or `,` round-trip. Field `display_name` and `extended_metadata`
round-trip through the `ossie.fields` records. A field with no description
stays without a description. `from-unity-catalog --source-mode governed` is
the default and reads the metric view itself. `--source-mode unpacked`
restores underlying tables and wraps a dataset metric-view `filter` as a
`SELECT * ... WHERE` dataset source, with a warning that the SQL was
rewritten. Conversion targets Unity Catalog OSS `v0.8.0` catalogs, schemas,
tables, and metric views. `/knowledge` conversion will follow once Unity
Catalog releases those APIs.

`tests/test_server_rules.py` covers the server create rules, dataset sources,
the `0.1` member shape, dialect handling, column collisions, and delimited
keys. `tests/test_spec_round_trip.py` revalidates every restored semantic
model with the pinned `ossie/validation/validate.py`.

```bash
uv run pytest
uv run --with jsonschema --with pyyaml --with sqlglot pytest tests/test_spec_round_trip.py
```
