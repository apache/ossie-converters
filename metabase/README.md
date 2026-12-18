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

# Apache Ossie ↔ Metabase converter

Offline conversion between an [Apache Ossie](https://github.com/apache/ossie)
semantic model and Metabase semantic entities expressed in the
[Metabase Representation Format](https://www.metabase.com/docs/latest/installation-and-operation/serialization)
(tables, fields, measures, metric cards) or a compact single-file companion
bundle documented in [docs/bundle-format.md](docs/bundle-format.md).

Tracked as [issue #377](https://github.com/apache/ossie-converters/issues/377).

This package does **not** call Metabase, require a Metabase license, or depend
on Metabase application code (AGPL). Fixtures are hand-authored. Metabase
Serialization / Remote Sync are Pro/Enterprise product features; this converter
reads and writes files that match the published entity shapes.

If your metrics are authored in dbt/MetricFlow and Metabase is only the UI, use
the existing `dbt/` converter instead.

## Installation

```bash
# from a checkout of this directory:
pip install -e .
# or
uv sync
```

Runtime dependency: `PyYAML`. Python 3.11+.

## Usage

### Command line

```bash
ossie-metabase import -i path/to/metabase_export_dir [-o model.yaml] [--name shop]
ossie-metabase import -i path/to/bundle.yaml [-o model.yaml]

ossie-metabase export -i model.yaml -o path/to/out_dir [--database "Shop DB"]
ossie-metabase export -i model.yaml -o bundle.yaml --bundle [--database "Shop DB"]
```

Issues (skipped entities, measures/metrics that could not be mapped) are printed
to stderr. With no `-o` on import, the Ossie document goes to stdout.

### Python API

```python
from ossie_metabase import metabase_to_ossie, ossie_to_metabase

ossie_yaml, issues = metabase_to_ossie("path/to/export_or_bundle", model_name="shop")
files, issues = ossie_to_metabase(ossie_yaml, database="Shop DB")  # path -> yaml text
```

## What goes where (v1)

| Metabase | Ossie |
|----------|--------|
| Table (`serdes/meta: Table`) | `dataset` (`source` from db/schema/table) |
| Field | `field` (`datatype`, `dimension.is_time` when justified) |
| `semantic_type: type/PK` (Entity key) | `dataset.primary_key` |
| `semantic_type: type/FK` (Foreign key) + `fk_target_field_id` | `relationships` (`cardinality: ManyToOne`) |
| Measure with a simple Count/Sum/Average/Min/Max/Distinct/StandardDeviation/Variance | dataset-scoped `metric` with SQL aggregate |
| Card `type: metric` with simple MBQL aggregate or plain native SQL | root `metric` (`dataset.field` in the expression) |
| Metabase-only attributes | `nonportable_extensions` with `vendor_name: METABASE` |

## Out of scope (v1)

See [LIMITATIONS.md](LIMITATIONS.md). In short: dashboards, questions, segments,
glossary, transforms, full MBQL, template tags, query-result equivalence, and
any use of the Pro Serialization CLI in CI.

## Development

```bash
uv sync
uv run pytest
```

Tests validate every imported Ossie document against the pinned `ossie`
submodule schema (`core-spec/ossie-schema.json`).
