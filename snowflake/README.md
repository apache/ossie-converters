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

# Apache Ossie to Snowflake Converter

Converts Ossie YAML semantic models to [Snowflake Cortex Analyst](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-analyst) semantic model YAML. Pure offline conversion — no Snowflake connection required.

> **Note:** This converter is under active development. It handles common cases but has not been thoroughly tested against all edge cases — use with caution in production.

Ossie documents contain one model directly at the root, with `version`, `name`,
`datasets`, and optional model properties. Legacy `semantic_model` wrappers
(arrays or objects) are rejected.

## Setup

```bash
uv sync
```

## Usage

```bash
uv run ossie-snowflake -i input.yaml -o output.yaml
```

## Expression dialects

The exporter prefers a `SNOWFLAKE` entry, the portable `sql`, an `ANSI_SQL`
entry, and a tagged `OSSIE_SQL_2026` entry, in that order. The portable `sql`
is the `OSSIE_SQL_2026` expression: it may stand alone, with no dialect
entries, and it wins over the legacy `ANSI_SQL` and `OSSIE_SQL_2026` entries.
The exporter then translates supported `BIGQUERY` field and metric expressions
to Snowflake SQL using SQLGlot. Untranslatable expressions are skipped with a
warning.

## Data Type Mapping

The exporter maps the optional logical `datatype` on Ossie fields to Snowflake
`data_type` as follows:

| Ossie | Snowflake |
|---|---|
| `String` | `VARCHAR` |
| `Integer` | `NUMBER(38,0)` |
| `Decimal` | `NUMBER` |
| `Float` | `FLOAT` |
| `Boolean` | `BOOLEAN` |
| `Date` | `DATE` |
| `Time` | `TIME` |
| `DateTime` | `TIMESTAMP_NTZ` |
| `DateTimeTz` | `TIMESTAMP_TZ` |

An omitted datatype remains unspecified. `Opaque` has no portable Snowflake
mapping, so the exporter omits `data_type` and emits a warning.

## Tests

```bash
uv run pytest
```

## Limitations

Some Ossie concepts (e.g., `ai_context` on relationships) do not have a native counterpart in the Snowflake semantic model. These are dropped during conversion and the converter will emit warnings so you know what was left behind.

Snowflake metric result types are inferred from their expressions, so Ossie
metric `datatype` values are not emitted as `data_type` properties.

Dataset-scoped metrics (`datasets[].metrics`) are emitted as table-level
`tables[].metrics`, scoped to that logical table. Model-root metrics stay on
the view-level `metrics` list. A column qualified by the dataset or source
table name is unqualified, and so is a `source.column` reference, unless a
field of the same name has a different expression. A qualifier that names
another table, or `AGG(source.measure)`, skips the metric with a warning. In a
model-root metric, `AGG(dataset.metric)` becomes `dataset.metric`, the
table-level metric of that name; if that metric was not exported, the
model-root metric is skipped with a warning.

A unique key that repeats the dataset's primary key, with its columns in any
order, is not emitted as a `unique_keys` entry: Snowflake semantic views
declare a column as `PRIMARY KEY` or `UNIQUE`, not both.

Successful BigQuery-to-Snowflake expression translations emit a warning for each
field or metric. A translation that parses successfully can still change results,
including failed-cast behavior and NULL handling; review the generated SQL before use.
Existing Snowflake, ANSI_SQL and OSSIE_SQL_2026 alternatives retain their precedence
and do not produce this translation warning.
