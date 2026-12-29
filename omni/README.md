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

# Ossie <-> Omni converter

Conversion between an Ossie semantic model and an
[Omni](https://docs.omni.co/modeling) semantic model, in both directions.

There are two ways to convert:

- **Through Omni (recommended).** Omni translates its own models to and from
  Ossie. `ossie-omni pull` and `ossie-omni push` call the endpoints that do it.
  Omni reads the model the way it runs it, with the column types and the
  warehouse's dialect, so this is the reference translation. It needs a
  running Omni and an API key. See [Through Omni](#through-omni).
- **Offline (frozen).** `ossie-omni export` and `ossie-omni import` translate
  model files in Python, with no Omni connection. This translation is frozen:
  it still works, and it gets no new features. Where the two disagree, Omni's
  own translation is right. See [Offline (frozen)](#offline-frozen).

An Omni model only runs in Omni, so translating it where it runs loses the
least. The offline translation stays for working with the files alone, and for
this repository's interoperability checks.

Everything from here to [Usage](#usage), and from [Mapping](#mapping) on,
describes the offline translation.

An Omni model is a *directory* of YAML files rather than a single document, so
the offline translation maps one Ossie YAML document to/from the Omni model
layout:

```
model.yaml                  # model-wide config (restored verbatim from a prior import)
relationships.yaml          # top-level list of join definitions
views/<name>.view.yaml      # one per Ossie dataset
topics/<name>.topic.yaml    # one generated topic per Ossie model (or restored originals)
```

Import also accepts the layout Omni's API/IDE emits (`omni models yaml-get`,
git sync): view/topic files in per-schema or arbitrary folders
(`DELIGHTED/response.view`), bare `.view`/`.topic` suffixes, and
schema-qualified view names (`delighted__response`) taken from each file's
`# Reference this view as ...` header (falling back to the file's basename).
Original file paths are preserved through a round trip.

- **Export** (`ossie-omni export`): Ossie -> Omni files. Datasets become views,
  relationships become `relationships.yaml` joins, dataset-scoped metrics become
  measures on their owning view, model-scoped metrics become measures on the
  view they reference, and the model becomes a topic (rooted at the
  fact/FK-sink dataset, or `--base-view`).
- **Import** (`ossie-omni import`): Omni files -> Ossie. Omni features Ossie has no
  native field for are preserved in `nonportable_extensions[OMNI]`, so
  **Omni -> Ossie -> Omni is lossless**.

On **export** (Ossie -> Omni), Ossie features with no Omni slot -- `unique_keys`,
relationship `ai_context`, dataset-level `ai_context` synonyms, model-level
`ai_context` synonyms/examples, foreign-vendor `nonportable_extensions`, fields and
metrics without a usable dialect -- are **dropped with a warning**. On
**import** (Omni -> Ossie), Omni-only features (formats, timeframes, hidden/tags,
topic curation, the model file, ...) are instead **preserved** in
`nonportable_extensions[OMNI]`. Any input that breaks a
[requirement](#requirements) **raises a `ConversionError`** -- the converter
never silently drops a field or produces an invalid result.

Ossie documents contain one model directly at the root, with `version`, `name`,
`datasets`, and optional model properties. Legacy `semantic_model` wrappers
(arrays or objects) are rejected.

## Installation

```bash
pip install ossie-omni          # once published to PyPI
# or, from a checkout of this directory:
pip install -e .
```

The only runtime dependency is `PyYAML`. Python 3.9+.

## Usage

### Through Omni

Omni does the translation itself. It exports a model as an Ossie model, and
imports one into a branch, at `/api/unstable/models/{modelId}/ossie`. `pull` and
`push` call those endpoints:

```bash
export OMNI_API_KEY=...   # the key is read from the environment, never from a flag
ossie-omni pull --url https://<org>.omni.co --model-id <id> -o model.yaml [--report report.json]
                [--scope topics|all|topic] [--topic orders] [--extensions full|none]
                [--format yaml|json] [--spec-version 0.3.0.dev0] [--branch-id <id>]
ossie-omni push --url https://<org>.omni.co --model-id <id> -i model.yaml [--report answer.json]
                [--save --branch-id <id>] [--on-conflict fail|replace|skip] [--files dir/]
```

`pull` writes the Ossie model Omni exports, and with `--report` Omni's account of
what is not portable, what was left out, and which access rules the Ossie model
does not carry. `push` is a dry run unless `--save` is given: Omni says which
files it would write (`--files` saves them) and writes nothing. A save goes to a
branch, never to the shared model. When the model already says something else of
an object, Omni refuses the import unless `--on-conflict` says otherwise; the
command names each such object, and a refused save exits with status 1. With
`push`, `--report` holds Omni's whole answer: the files, the report and the
validation issues.

How the two ways differ:

| | `pull` / `push` | `import` / `export` (frozen) |
|---|---|---|
| Needs | A running Omni, an API key, and the IDE permission on the model | Only the model's files |
| Works from | The resolved model: column types, the warehouse's dialect, SQL views rendered for the warehouse | The files as written |
| Reports | Omni's report, with a code per item | Warnings on stderr |

The two do not write the same `OMNI` extension layout. Take a model back into
Omni the same way it came out. The endpoints are marked unstable in Omni and may
change.

### Offline (frozen)

The offline translation is frozen in favor of [Through Omni](#through-omni).
It still works, and it gets no new features.

```bash
ossie-omni export -i model.yaml -o omni_model/ [--base-view orders] [--dialect SNOWFLAKE]
ossie-omni import -i omni_model/ [-o model.yaml] [--name my_model] [--topic orders]
```

`export` writes the Omni files into the `-o` directory. `import` reads a model
directory (the [local-editor / git layout](https://docs.omni.co/guides/modeling/local-development),
`.yaml`-suffixed or bare `.view`/`.topic` names both work); with no `-o` the
Ossie YAML goes to stdout. `--base-view` picks the dataset the generated topic is
rooted at (default: the FK-sink dataset). `--topic` picks which topic's
description/AI context map onto the Ossie model when there are several.

### Python API (frozen)

These functions are the offline translation.

```python
from ossie_omni import convert_ossie_to_omni, convert_omni_to_ossie

files = convert_ossie_to_omni(ossie_yaml_str)          # -> {relative filename: YAML str}
ossie_yaml = convert_omni_to_ossie(files)              # {relative filename: YAML str} -> str
```

## Mapping

Each row maps in both directions; the **Notes** flag where a behavior is
specific to **export** (Ossie -> Omni) or **import** (Omni -> Ossie).

| Ossie | Omni | Notes |
|---|---|---|
| `name` | topic file name | Import: the mapped topic's name (override with `--name`). |
| `model.description` / `ai_context.instructions` | topic `description` / `ai_context` | Import: taken from the sole topic, or `--topic`. |
| dataset | `views/<name>.view.yaml` | Import: a stashed original path (`DELIGHTED/response.view`) is restored on export. |
| `dataset.source` `catalog.schema.table` / `schema.table` | view `catalog` + `schema` + `table_name` | Export requires a string source. `table_name` left implicit when it matches the file name; a part that is not a plain identifier is double-quoted (`"Omni Views".upload`). |
| `dataset.source` `SELECT ...` | view `sql:` | A SQL-defined view. |
| `dataset.description` / `ai_context.instructions` | view `description` / `ai_context` | |
| `dataset.primary_key` (single) | `primary_key: true` on the matching dimension | Export: a key column no field covers becomes a hidden dimension. |
| `dataset.primary_key` (composite) | view `custom_compound_primary_key_sql` | Import: `${view.field}` entries resolve to plain field names (original list stashed); multiple `primary_key: true` dimensions also form a composite key. |
| field | dimension | Export: an already-valid Omni identifier (incl. `_fivetran_id`, `..._day_`, camelCase) passes through; anything else sanitizes to `[a-z][a-z0-9_]*`. A case-insensitive collision is an error. |
| `field.expression` | dimension `sql` | Export: a bare column named like the field emits `{}` (the schema-layer default); import translates `${field}`/`${view.field}`/`${TABLE}.col` references and stashes the original `sql`. |
| `field.dimension.is_time` | dimension `timeframes` | Export: the Omni default list; import stashes the exact list. |
| `field.label` / `description` | `label` / `description` | |
| `field.ai_context` synonyms / instructions | `synonyms` / `ai_context` | |
| relationship | `relationships.yaml` entry | `from` -> `join_from_view`, `to` -> `join_to_view`, columns -> `on_sql` equi-join. Which side is the many side follows `cardinality` (absent means `ManyToOne`: `from` is the many side). Declared `join_type`/`relationship_type` (even Omni defaults; `one_to_one` rides in `cardinality` instead) and any `on_sql` the rebuild would not reproduce (aliases, `and` casing, spacing) are stashed verbatim. |
| `relationship.cardinality` | `relationship_type` | Import writes portable `OneToOne` only, with no stashed copy (`many_to_one` is the default reading, `one_to_many` is the endpoint flip, `assumed_many_to_one`/`many_to_many` stay stash-only). A `one_to_one` join whose `from` columns are not a declared key draws the spec validator's key-coverage warning. Export prefers portable (`ManyToOne`/`OneToMany`/`OneToOne`) over a stashed type and warns when it replaces a different one (`ManyToOne` over a stashed `many_to_many`), reversing the portable value when restoring a stashed `one_to_many` orientation; without portable, a stashed type (incl. `assumed_`/`many_to_many`) is restored, else an imported join omits the type (Omni's default) and fresh Ossie gets `many_to_one`. |
| `relationship.name` | -- | Regenerated as `<from>_to_<to>` on import (suffixed `_2`, `_3`, ... when several joins share a view pair). |
| `dataset.metrics[]` | measure on the owning dataset's view | Export: unqualified declared fields (`SUM(net_amount)`) reference the corresponding Omni dimensions, including computed fields. `COUNT(*)` stays on its owning view even when another view is the topic base. |
| model-root `metrics[]` | measure on the view its expression references (else the base view) | `AGG(view.field)` <-> `aggregate_type` + `sql: ${field}`; `COUNT(*)` <-> `aggregate_type: count`; anything else <-> a raw-`sql` measure. |
| window measure (`window:`) | `fn(...) OVER (PARTITION BY ... ORDER BY ... frame)` | `partition_by`, `order_by` (`desc`, `null_sort` -> `NULLS FIRST/LAST`) and `offset_start`/`offset_end` (negative = `PRECEDING`, `0` = `CURRENT ROW`, positive = `FOLLOWING`; `offset_type: range` -> `RANGE`, else `ROWS`) become the `OVER` clause; ranking and offset functions (`RANK`, `ROW_NUMBER`, `LAG`, ...) get no frame, in either direction. Export reads a trailing `OVER (...)` back into `window:` only when the function's arguments are view-qualified metrics or there are none (`RANK()`), because Omni needs measures there, and the clause is plain fields (a dataset-scoped metric's own fields, unqualified); a field, a bare name or `COUNT(*)` as an argument, or anything else, stays a raw-`sql` measure with a warning. The measure lands on the view its function references, else on the view its window fields belong to, else on the base view. |
| `metric.description` / `ai_context` | measure `description` / `synonyms` / `ai_context` | |
| `nonportable_extensions[OMNI]` | everything Omni-only | Import stashes; export restores -- keeping `Omni -> Ossie -> Omni` lossless. |

**Stashed on import** (and restored on export): the model file (verbatim),
topics (verbatim, minus the natively-mapped description/AI context), original
file paths, view extras (`label`, `hidden`, `tags`, view-level `filters:`,
...), dimension extras (`format`, `group_label`, exact `timeframes`, original
`sql`, ...), present-but-empty metadata (`description: ''`), join extras
(declared `join_type`/`relationship_type`, `reversible`, `where_sql`, aliases,
non-canonical `on_sql`), joins Ossie cannot represent (non-equi/range joins,
joins touching a query or extends-only view -- restored at their original
positions), fields/measures whose sql uses Omni template (`{{...}}`) syntax,
non-reconstructible measures (filtered, `percentile`/`list`/`*_distinct_on`,
raw-SQL), and files with no Ossie form (query views, extends-only views,
unrecognized files).

Keys and join endpoints refer to declared fields. When several names fold to
the same spelling, an exact match wins. A reference that still matches more
than one field raises an error. Unused names do not block export.

A simple aggregate over a qualified field uses its dimension even when another dimension reads a physical
column with that name. For legacy keys and aggregates, a physical column alone
selects a dimension only when the match is unique. Import keeps a bare column
distinct from a dimension reference. If a dimension shadows the column and
there is no unique matching field, import warns and preserves the original
measure for re-export.

**Expression dialects.** Omni runs SQL on the model's database connection.
When placing measures and rewriting references, export skips SQL comments and
quoted text. Backslash escapes in single-quoted warehouse strings follow the
selected expression dialect, including when export falls back to ANSI SQL.

Import emits `ANSI_SQL`. Export first uses an exact `--dialect` match (or
top-level `expression.sql` when no target is specified), then `ANSI_SQL`.
It can also translate top-level SQL, `DATABRICKS`, `SNOWFLAKE`, and `BIGQUERY`
expressions into the selected warehouse dialect or SQLGlot's generic SQL.
An `OSSIE_SQL_2026` entry in `nonportable_dialects` is opaque and is ignored
even when `--dialect OSSIE_SQL_2026` is selected.
Export warns when it translates warehouse SQL to generic SQL without a
warehouse target. This includes exports with no `--dialect` and exports
with `--dialect ANSI_SQL` or `--dialect OSSIE_SQL_2026`. Pass `--dialect`
for the Omni connection to get SQL for that warehouse.
A field or metric with no usable expression is dropped with a warning.

Import records the key fields and join endpoints with the original compound
key and join SQL. Export preserves the original spelling while those values
match. Editing the columns or removing the key overrides the saved form.
For older files, export recovers the original values from the saved key and join SQL.

## Requirements

Conversion raises a `ConversionError` (rather than guessing or emitting
something invalid) when an input breaks one of these:

- a dataset `source` has no schema part (Omni views require `schema`);
- the relationship graph gives no unambiguous base view for the generated topic
  (multiple FK sinks or a cycle) and `--base-view` is not given;
- two names sanitize to the same Omni identifier, case-insensitively (never
  silently merged); two view files resolve to the same canonical view name;
- a dataset-scoped metric collides with a field on the same view, or uses a
  qualified field reference instead of its own declared fields;
- a measure has an unknown `aggregate_type`; an import directory has no
  convertible view files; the input YAML is malformed.

## Notes and limitations

- Exported `on_sql` references columns as `${view.column}`. Omni resolves these
  against the schema layer, which auto-generates a dimension per physical
  column, so the reference is valid even when the Ossie model declares no field
  for the column.
- `dimension: {is_time: false}` is equivalent to omitting `dimension` and is
  normalized away on a round trip.
- One generated topic per Ossie model; multi-path (aliased) join fan-out and
  Omni query views, extends-only views, non-equi joins, composite topics,
  access grants/filters, and templated filters are stash-and-restore only (no
  Ossie semantics).
- A model containing *only* query/extends views (e.g. a pure GA4-export model)
  has nothing to convert and is rejected.
- Ossie metric order is regrouped by view on import (order is not semantic).
- Window measures: the `OVER` clause is added to the portable expression, so
  other Ossie consumers see the window. A window on a `sql` that is not a single
  function call (`${a} - LAG(${a})`) is not translated; the expression omits it
  and the original measure is preserved in the stash. `RANGE` frames with
  offsets are outside the frame forms the Ossie spec lists and are emitted with
  a warning. A timeframe on a window field (`created_at[month]`) is flattened to
  the base field with a warning, as in measure `sql`. References to other
  measures inside a window measure are written as for other raw-`sql`
  measures, not as `AGG(...)`: `${view.measure}` becomes `view.measure`, and a
  same-view `${measure}` (the form Omni's own examples use) becomes a bare
  `measure`. Without the stash, export cannot place a bare name on a view, so
  such a measure comes back as raw `sql` with a warning.
- Import retains the existing model-root metric representation, qualifying
  same-view fields and stashing placement when needed. Importing exported
  dataset-scoped metrics therefore normalizes their Ossie placement, while the
  resulting Omni measures survive a subsequent export.

## Development

```bash
pip install -e ".[dev]"
python3 -m pytest tests/
```

Example-based unit tests plus Hypothesis property-based round-trip tests
(`test_roundtrip_properties.py`, which fall back to a seeded-random sweep if
`hypothesis` is not installed).

## Future effort

Both the Ossie specification and Omni's model YAML are still evolving. As either
side adds or changes fields, this converter will be updated to track them --
extending the mapping and coverage in both directions (query views, composite
topics, measure filters as first-class Ossie once the spec grows a slot for
them) to keep the conversion current.
