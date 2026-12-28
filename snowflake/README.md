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

# Apache Ossie ↔ Snowflake Converter

Converts between Ossie YAML semantic models and [Snowflake Cortex Analyst](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-analyst) semantic model YAML. Conversion is offline and does not require a Snowflake connection.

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
# Snowflake Cortex Analyst YAML -> Ossie YAML
uv run ossie-snowflake snowflake-to-ossie -i cortex_analyst.yaml -o semantic_model.yaml

# Ossie YAML -> Snowflake Cortex Analyst YAML
uv run ossie-snowflake ossie-to-snowflake -i semantic_model.yaml -o cortex_analyst.yaml
```

The original bare `-i` / `-o` form remains an alias for `ossie-to-snowflake`.

### Creating a Snowflake semantic view

The output of `ossie-to-snowflake` is Snowflake-native YAML. It can be loaded by
[`SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML`](https://docs.snowflake.com/en/sql-reference/stored-procedures/system_create_semantic_view_from_yaml)
to create a semantic view over existing source tables:

```sql
CALL SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML(
  'MY_DB.MY_SCHEMA',
  $$
  # Paste the generated Snowflake YAML here.
  $$,
  TRUE
);
```

With `TRUE`, the procedure verifies the YAML without creating the view. Omit
that argument to create it. The schema and source tables must already exist and
be accessible to your role.

`SYSTEM$CREATE_SEMANTIC_VIEW_FROM_OSSIE_YAML` is a different procedure: in the
tested Snowflake 10.44.109 it accepts Ossie `0.1.1`, while this repository uses
`0.3.0.dev0`. For a current Ossie model,
convert it with `ossie-to-snowflake` and use the native YAML procedure above.
See the [dbt-to-Snowflake workflow](../dbt/README.md#publishing-to-a-snowflake-semantic-view)
for a path tested with dbt v2's new Semantic Layer YAML and live Snowflake.

## Expression dialects

The exporter prefers a `SNOWFLAKE` entry, top-level `sql`, then `ANSI_SQL`.
It ignores opaque `OSSIE_SQL_2026` entries in `nonportable_dialects`. If none
of the preferred forms is available, it translates supported `BIGQUERY` SQL
with SQLGlot. Fields and metrics without usable SQL are skipped with a warning.

## Data Type Mapping

The exporter maps the optional logical `datatype` on Ossie fields to Snowflake
`data_type`; the importer uses the same mappings in reverse where possible:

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

On import, Snowflake types without an Ossie equivalent become `Opaque`, with the
concrete Snowflake type retained in a `SNOWFLAKE` `nonportable_extensions` entry.
The exporter currently warns and drops nonportable extensions, so that concrete
type is preserved in the Ossie document but is not restored by a round trip.

## Import mapping

When exporting to Snowflake, supply a string source. Structured table sources are unsupported.

Snowflake `tables[].base_table` becomes `datasets[].source`. Dimensions,
time dimensions, and facts become fields. Most table metrics move to the
model level. Counts such as `COUNT(*)` stay on the dataset when possible.
Synonyms and custom instructions become `ai_context`, and column
uniqueness becomes a dataset `unique_keys` entry. Selected
Snowflake-only properties (`sample_values`, `cortex_search_service`, `is_enum`,
`filters`, `verified_queries`, and `module_custom_instructions`) are retained in
`nonportable_extensions`; known unsupported properties such as `tags`, `labels`,
`access_modifier`, and relationship join types are reported with warnings.

Expressions proven to use standard SQL are labelled `ANSI_SQL`. Expressions
that cannot be verified as portable retain the `SNOWFLAKE` dialect and produce
a warning, so other vendor converters do not mistake them for portable SQL.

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
Snowflake, top-level `sql` and ANSI_SQL expressions retain their precedence
and do not produce this translation warning.

On import, most table-level metrics move to model scope with their column
references qualified by the table name. A count whose arguments read no
column, such as `COUNT(*)` or `COUNT(1)`, needs its table to determine which
rows to count. The importer keeps the whole metric on that dataset, including
expressions such as `SUM(amount) / NULLIF(COUNT(*), 0)`. Query it as
`customers.customer_count` in a wide table query. A `COUNT(customer_id)`
still moves to model scope and counts only non-NULL values.

If the count conflicts with a field name, is used by a sibling metric, or
cannot be expressed using local fields alone, the importer warns and keeps
the previous model-level output. Such a count still lacks a home dataset
for wide table queries. Counts inside a subquery or window do not by
themselves change the scope. Duplicate names after lifting produce a warning.

Legacy Snowflake `join_type` and `relationship_type` annotations are currently
dropped with a warning. The importer does not translate them into Ossie
cardinality.

### Relationship cardinality

`ManyToOne` (also the default when `cardinality` is absent) keeps the Ossie
`from` table on the left. `OneToMany` reverses both tables and every join-column
pair, so Snowflake receives the foreign-key side as `left_table`. `OneToOne`
keeps the declared direction and warns that Snowflake infers this constraint
from keys on both tables. The converter does not invent or modify table keys.
Invalid cardinalities are rejected.

The [semantic-view YAML specification](https://docs.snowflake.com/en/user-guide/views-semantic/semantic-view-yaml-spec)
defines `left_table` as the foreign-key table and infers relationship types;
the converter therefore does not emit the legacy `relationship_type` property.
