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

# Limitations (v1)

## Product / licensing

- Metabase **Serialization** and **Remote Sync** are Pro/Enterprise features.
  This converter never invokes them. Inputs are files you already have (or
  hand-authored fixtures / compact bundles).
- The converter does not depend on Metabase application code (AGPL). It is a
  clean-room mapping over documented entity shapes.

## Entities not converted

- Dashboards, Collection entity YAML, questions (`type: question`), documents
- Segments, glossary entries, transforms, data apps, actions, snippets
- Card `type: model` bodies (reported as skipped)
- Users, permissions, credentials, settings

Export preserves `collection_id` / `creator_id` on metric Cards and Measures when
they were present on import, but does not emit Collection definition files.

## Expression fidelity

- Only single-stage MBQL aggregations without filters, joins, breakouts, or
  expressions are mapped to SQL. Mapped ops (Metabase expression-list names):
  Count, Sum, Average, Min, Max, Distinct, StandardDeviation, Variance.
- Conditional aggregates (CountIf, SumIf, DistinctIf), Median, Percentile,
  CumulativeCount/Sum, Share, and multi-stage queries are **not** mapped; they
  emit a `MEASURE_NOT_CONVERTIBLE` / `METRIC_NOT_CONVERTIBLE` issue and are
  omitted from the Ossie document.
- Native SQL with `{{template tags}}` is refused.
- Mapped aggregates are emitted as top-level portable `sql`. Export reads
  top-level `sql`, then `ANSI_SQL` for interop. An `OSSIE_SQL_2026` entry in
  `nonportable_dialects` is opaque (apache/ossie#868) and is skipped like any
  other vendor dialect.
- Model-root metric Cards use `dataset.field` qualification; dataset-scoped
  measures keep unqualified field names.
- No claim of query-result equivalence with Metabase’s engine.
- No claim of lossless round-trip for arbitrary Metabase content.

## Naming

- Dataset names are slugified from table names (and non-`PUBLIC` schemas).
- Metric names are slugified (`Order Count` → `order_count`).
- Export synthesizes NanoID-shaped `entity_id` values when none were preserved
  under `METABASE` extensions.
