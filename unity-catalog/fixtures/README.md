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

`inputs/` holds the Ossie documents both language ports convert.
`cases.yaml` lists the CLI commands the parity suites run.
`vendor/unitycatalog/` holds the Unity Catalog OSS `v0.8.0` OpenAPI document
used to check emitted payloads. `/knowledge` fixtures will follow once Unity
Catalog releases those APIs.

The shared cases convert with the default settings: metric views read each
dataset `source`, and `EXTERNAL` dataset tables are omitted unless a case
passes `--include-dataset-tables`. `inputs/field_metadata.ossie.yaml` checks
that field `display_name` and `extended_metadata` survive the round trip in
both ports. `inputs/composite_keys.ossie.yaml` checks that fields with no
description, including `buyer=key` and `acct,id`, stay without a description.
`inputs/filtered_metric_view/bundle.json` is a Unity Catalog bundle whose
`orders_metrics` view sets `filter: amount > 100`. Default reverse
(`--source-mode governed`) reads that metric view; `--source-mode unpacked`
restores the predicate on the dataset source.
`inputs/unexposed_metric_view/bundle.json` exposes `region` and keeps
`secret_total` over the unexposed `secret_amount` column, so governed reverse
emits `MEASURE()` without leaking that column. Spec validation of restored
Ossie documents uses the pinned `ossie` submodule, not a second copy of those
schemas. Reverse cases in `cases.yaml` cover both source modes.
