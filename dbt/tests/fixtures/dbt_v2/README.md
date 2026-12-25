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

# dbt v2 publishing fixture

`semantic_manifest.json` was produced by **dbt v2.0.20** from this project.
Only its `node_relation` database/schema/relation name were normalized to
`OSSIE_TEST.PUBLIC.events`. There are no account names or credentials in the fixture.

The project uses the new model-embedded Semantic Layer YAML, with simple metrics
instead of measures. `user_id` and `amount` are used only by metrics. The primary
entity is named `event`, while its physical column is `event_id`.

To regenerate, provide an `ossie_830_e2e` Snowflake profile pointing at a
disposable database/schema and run:

```bash
uvx --from dbt==2.0.20 dbt parse --no-manage-state \
  --project-dir dbt/tests/fixtures/dbt_v2 --profiles-dir /path/to/profiles
```

Copy the resulting `target/semantic_manifest.json` here and normalize the three
`node_relation` values above. The CLI regression test validates the manifest
locally with MetricFlow, exports it through both converters, and reimports the
native Snowflake YAML without credentials. It also covers a same-name primary
entity and another renamed entity.

For live verification, create an `events` table using the SELECT in
`models/events.sql`, in the same database/schema as the profile, and run the
[publishing workflow](../../../README.md#publishing-to-a-snowflake-semantic-view)
with that generated manifest. The semantic-view results should match ordinary
SQL over the source table:

| Metric | Expected value |
| --- | ---: |
| users_count | 2 |
| events_count | 4 |
| total_revenue | 50 |
| paid_revenue | 20 |
| revenue_per_event | 12.5 |

Without a dbt Cloud configuration, dbt v2 reports that it skipped its
service-backed semantic validation. The regression test independently runs
MetricFlow's local manifest validation; the fixture passed with no validation
errors or warnings. Live verification additionally exercises Snowflake's YAML
verification, view creation and metric queries.
