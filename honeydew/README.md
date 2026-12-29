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

# Apache Ossie ↔ Honeydew Converter

Bidirectional converter between [Apache Ossie](https://github.com/apache/ossie/blob/main/core-spec/spec.md) semantic models
and [Honeydew](https://honeydew.ai/docs) [workspace YAML](https://honeydew.ai/docs/yaml-schema).

Honeydew documents this integration from its own side under
[Apache Ossie (OSI)](https://honeydew.ai/docs/integration/apache-ossie-osi).

Ossie documents contain one model directly at the root, with `version`, `name`,
`datasets`, and optional model properties. Legacy `semantic_model` wrappers
(arrays or objects) are rejected.

## Overview

| Direction | Input | Output |
|-----------|-------|--------|
| `ossie-to-honeydew` | Single Ossie YAML file | Honeydew workspace directory |
| `honeydew-to-ossie` | Honeydew workspace directory | Single Ossie YAML file |

### Ossie → Honeydew mapping

Export expects a string in each dataset’s `source`. A structured table source stops conversion before any workspace files are written.

| Ossie concept | Honeydew concept |
|-------------|-----------------|
| `name` | `workspace.yml name` |
| `dataset` | Entity + dataset files under `schema/<entity>/` |
| `dataset.source` | `dataset.sql` |
| `dataset.primary_key` | `entity.keys` |
| Simple column field | Source Attribute (`dataset.attributes` entry) |
| Computed field expression | Calculated Attribute (`calculated_attribute` YAML) |
| `field.ai_context` | AI Metadata on the attribute or entity |
| `relationship` (from → to) | `entity.relations` on the "from" entity (`rel_type` follows Ossie cardinality) |
| `metric` (model root) | `metric` YAML (assigned to entity by expression parse or `HONEYDEW` entity hint) |
| `datasets[].metrics` | `metric` YAML on the declaring entity |

### Honeydew → Ossie mapping

| Honeydew concept | Ossie concept |
|-----------------|-------------|
| `workspace.name` | `name` |
| Entity + primary dataset | `dataset` |
| `entity.keys` | `dataset.primary_key` (and `dataset.unique_keys`) |
| `dataset.attributes` (columns) | `fields` with `ANSI_SQL` expression = column name |
| `calculated_attribute` SQL | `fields` with `ANSI_SQL` expression + `HONEYDEW` custom extension |
| `entity.relations` (`many-to-one`) | `relationship` with `from` = this entity |
| `entity.relations` (`one-to-many`) | `relationship` with `from` = target entity |
| `metric.sql` (with `ossie` `dataset_scoped` metadata) | `datasets[].metrics` entry |
| `metric.sql` (otherwise) | model-root `metric` with `HONEYDEW` entity hint |

## Requirements

- Python 3.12+
- PyYAML 6.0+

## Setup

```bash
uv sync
```

## Usage

```bash
# Ossie YAML → Honeydew workspace directory
uv run ossie-honeydew ossie-to-honeydew -i input.yaml -o output_dir/

# Honeydew workspace directory → Ossie YAML
uv run ossie-honeydew honeydew-to-ossie -i workspace_dir/ -o output.yaml
```

## Tests

```bash
uv run pytest
```

## Limitations

- **One source dataset per entity**: Honeydew entities can have multiple source dataset files; the converter always generates exactly one, because an Ossie `dataset` block describes a single table or SQL query.
- **Datatype inference**: an Ossie field's `datatype` maps to the Honeydew datatype (`String`→`string`, `Integer`→`number`, `Decimal`/`Float`→`float`, `Boolean`→`bool`, `Date`→`date`, `Time`→`time`, `DateTime`/`DateTimeTz`→`timestamp`). Honeydew has no exact-decimal or timezone-aware type, so `Decimal` and `DateTimeTz` are approximated. Fields that omit `datatype` (or declare `Opaque`) fall back to inference from the `dimension.is_time` flag (`timestamp`) and the presence/absence of the `dimension` key (`string` vs `number`). On the return trip the Honeydew datatype becomes the Ossie `dimension` shape, not a `datatype` — so `Ossie → Honeydew → Ossie` does not preserve the declared `datatype`. Ossie `metric.datatype` is not read; Honeydew metrics are always emitted as `number`.
- **SQL expressions**: The Ossie-to-Honeydew converter prefers `expression.sql`, then `ANSI_SQL`. It ignores opaque `OSSIE_SQL_2026` entries and warns when a field or metric has only that entry. Honeydew uses the selected SQL for both metric placement and export. When only other dialects have usable SQL, the converter uses the first usable expression and warns. Calculated attributes and metrics imported from Honeydew carry `ANSI_SQL` expressions with Honeydew's `entity.attribute` references.
- **Dataset-scoped metrics**: `datasets[].metrics` are exported as Honeydew metrics on the declaring entity. Unqualified field names and `source.column` (including Ossie double-quoted forms such as `"amount"` and `"source"."amount"`) are rewritten to Honeydew's `entity.attribute` form (string literals, comments, and identifiers after `AS` such as `CAST(... AS date)` are left alone). An `ossie` metadata `dataset_scoped` flag records the scope; import restores `datasets[].metrics` and de-qualifies `entity.attr` back to bare field names or `source.column` so Metric Scoping stays valid. When `col` is a calculated field, import restores `source.col` so a round-trip of `SUM(source.amount)` does not become bare `SUM(amount)`. Model-root metrics are still assigned by expression parse or a `HONEYDEW` entity hint. A model-root metric and a dataset-scoped metric that share a name on the same entity warn and keep the later definition. A field and a dataset metric that share a name on the same dataset also warn. Unqualified names that are not declared fields of the dataset warn. Rewriting `source.col` when `col` is a calculated field also warns, because Honeydew may resolve `entity.col` to that calculated attribute.
- **Perspectives and domains**: Not converted (no Ossie equivalent).
- **Connection expressions** (`connection_expr`): Preserved in `HONEYDEW` custom extensions on the Ossie relationship and restored on the return trip.
- **`ai_context`**: Ossie `ai_context` fields (synonyms, instructions) are stored in Honeydew `metadata` for round-trip recovery. Instructions are also merged into `description` for human readability.
- **`unique_keys`**: A Honeydew entity's `keys` uniquely identify its rows — Honeydew enforces this and validates that relations join to those keys — so they are emitted as the Ossie dataset's `primary_key` *and* a `unique_keys` entry. This surfaces the join-target cardinality for Ossie consumers (e.g. a many-to-one relation's `to_columns` are always covered by the target's `unique_keys`). A unique key over the primary key's columns, in any order, is not stored back in Honeydew `metadata` on the return trip, so `Honeydew → Ossie → Honeydew` stays clean; `Ossie → Honeydew → Ossie` normalizes by surfacing the primary key as a unique key.

### Relationship cardinality

Export maps Ossie `ManyToOne` (the default) and `OneToMany` to Honeydew
`many-to-one` and `one-to-many`, keeping the owning entity, target entity and
column-pair order. Import continues to normalize one-to-many relations into
an equivalent many-to-one Ossie relationship with endpoints and keys reversed.

`OneToOne` fails explicitly: [Honeydew does not support one-to-one relations](https://honeydew.ai/docs/modeling/relations).
Choose a many-to-one direction or model a combined entity if that loss of
constraint is acceptable. Unknown and malformed cardinalities also fail rather
than silently becoming many-to-one.
