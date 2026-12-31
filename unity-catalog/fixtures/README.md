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

# Shared Unity Catalog converter fixtures

`inputs/` holds the Ossie documents the converter reads.
`cases.yaml` lists the native `ossie-unity-catalog` commands the Rust fixture
regression test runs.
The Unity Catalog OSS `v0.8.0` OpenAPI document used to check emitted
payloads lives once, in `../rust/openapi/all.yaml`, with provenance in
`../rust/openapi/PROVENANCE`. `/knowledge` fixtures will follow once Unity
Catalog releases those APIs.

The shared cases convert with the default settings: metric views read each
dataset `source`, and `EXTERNAL` dataset tables are omitted unless a case
passes `--include-dataset-tables`. The retail model keeps its rejected
query metrics in the Ossie document; conversion omits those measures from
the Spark metric view and warns `UNSUPPORTED_MEASURE` or
`CROSS_DATASET_METRIC`. `inputs/field_metadata.ossie.yaml` checks
that field `display_name` and `extended_metadata` survive the round trip.
`inputs/composite_keys.ossie.yaml` checks that fields with no
description, including `buyer=key` and `acct,id`, stay without a description.
`inputs/filtered_metric_view/bundle.json` is a Unity Catalog bundle whose
`orders_metrics` view sets `filter: amount > 100`. Default reverse
(`--source-mode governed`) reads that metric view;
`--source-mode bypass-metric-view-governance` restores the predicate on the
dataset source and always warns.
`inputs/spark_tutorial_metric_view/bundle.json` is the Unity Catalog OSS
tutorial metric view with no `ossie.*` properties, so reverse import can be
checked independently of the exporter.
`inputs/unexposed_metric_view/bundle.json` exposes `region` and keeps
`secret_total` over the unexposed `secret_amount` column, so governed reverse
emits `MEASURE()` without leaking that column.
`inputs/dialect_only_field/bundle.json` keeps a `SNOWFLAKE`-only `order_week`
field that the metric view does not expose. Governed reverse restores that
dialect expression and does not invent `sql: order_week`.
`inputs/qualified_measure/bundle.json` measures `SUM(source.amount)` over an
exposed `amount` dimension, so governed reverse writes portable
`SUM(amount)` and does not warn `METRIC_UNEXPOSED_INPUTS`.
`inputs/nonportable_measures/bundle.json` has a `window:` measure and a
`count_if(...)` measure. Governed reverse keeps `MEASURE()` only and warns
`METRIC_NOT_PORTABLE`. Spec validation of restored
Ossie documents uses the pinned `ossie` submodule, not a second copy of those
schemas. Reverse cases in `cases.yaml` cover both source modes.
