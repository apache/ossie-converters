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

# Ossie to LookML (BigQuery) Converter

Converts Apache Ossie YAML semantic models to [LookML](https://cloud.google.com/looker/docs/what-is-lookml), the semantic modeling language for Looker — Google Cloud's semantic layer over BigQuery. Pure offline conversion — no BigQuery or Looker connection required.

> **Note:** This converter is under active development. It handles common cases but has not been thoroughly tested against all edge cases — use with caution in production.

## Setup

```bash
uv sync
```

## Usage

```bash
uv run ossie-bigquery -i input.yaml -o output.lkml
```

Import a BigQuery Property Graph definition from a local DDL file:

```bash
uv run ossie-bigquery bigquery-to-ossie -i graph.sql -o model.yaml
```

Export an Ossie model to BigQuery Property Graph DDL:

```bash
uv run ossie-bigquery ossie-to-bigquery -i model.yaml -o graph.sql \
  --graph-name my_project.retail.SalesGraph
```

`--graph-name` is optional and defaults to the model's `name`. The command writes
DDL only; execute it separately against existing BigQuery source tables.
Add `--or-replace` to emit `CREATE OR REPLACE PROPERTY GRAPH` when updating an
existing graph. Without this flag, the command emits plain `CREATE`.

The existing Ossie-to-LookML command is also available explicitly:

```bash
uv run ossie-bigquery ossie-to-lookml -i model.yaml -o output.lkml
```

## Tests

```bash
uv run pytest
```

## BigQuery Property Graph to Ossie

`bigquery-to-ossie` reads one `CREATE PROPERTY GRAPH` statement from a file. It
does not connect to BigQuery, so the same fixtures and tests run locally and in
CI without credentials.

| BigQuery graph definition | Ossie output |
|---------------------------|--------------|
| Node table and its `KEY` | Dataset, physical table source, and `primary_key` |
| Named node properties | Fields with `BIGQUERY` expressions |
| `MEASURE(...)` | Dataset-scoped metric on the element's dataset |
| Derived measure using `AGG(other_measure)` | Metric with same-element measures inlined into its expression |
| Edge table on an endpoint with `NO PROPERTIES` | Relationship preserving SOURCE -> DESTINATION: `ManyToOne` when SOURCE owns the edge rows, otherwise `OneToMany` |
| Self-referential edge on a node table | FK-to-node-key relationship, independent of endpoint order |
| Edge table with its own properties, measures, or source table | Edge dataset and `ManyToOne` relationships to its endpoints |
| Default-label or property `description` and `synonyms` options | Dataset, field or metric description and `ai_context.synonyms`; edge-label descriptions use a BIGQUERY extension on relationships |
| Property `extensions` options | `nonportable_extensions` data under vendor `BIGQUERY` |
| Unique `instructions` / JSON string-array `examples` extension pairs | `ai_context.instructions` / `ai_context.examples` |

Dataset-scoped metrics retain the measure grain through the dataset's
`primary_key`. Derived measures are inlined because Ossie dataset metrics cannot
refer to sibling metrics; the importer warns that the named dependency is lost.
Self-referential edges with two foreign-key endpoint columns are rejected because
one Ossie relationship cannot represent both endpoint mappings.
Every imported SQL expression is tagged as `BIGQUERY`. The importer does not
claim that those expressions are portable SQL.

The DDL does not contain the source table's column types. The importer leaves
`datatype` unset. If an element has no explicit `KEY`, it warns that the source
table's primary key is unavailable in DDL and omits `primary_key`. BigQuery's
default `PROPERTIES ARE ALL COLUMNS` also cannot be enumerated from DDL, so only
named properties and key or relationship columns are emitted, with a warning.

Custom graph labels are not represented in v1; their properties are combined on
the dataset and a warning is emitted. BigQuery property extensions are preserved
under `nonportable_extensions` with `vendor_name: BIGQUERY`; their ordered
key-value pairs are kept in `data.extensions`. Measures
that use `COALESCE`, `IFNULL`, `IF`, or `CASE` inside the aggregate are warned:
BigQuery can count the null rows introduced by `GRAPH_EXPAND`, while Ossie
measures exclude them. When a measure references a declared property containing
one of these expressions, no warning is needed: BigQuery evaluates that property
on the element table's rows, so unmatched rows do not contribute.

Ontology and mapping documents, query translation, and lossless round-tripping
are outside this importer.

## Ossie to BigQuery Property Graph

`ossie-to-bigquery` exports physical-table datasets as node tables, equality
relationships as edge tables with `NO PROPERTIES`, and dataset-scoped metrics as
`MEASURE` properties. Each dataset needs an explicit `primary_key` over fields
that select physical columns. Keys and relationship columns are resolved through
field expressions rather than assuming that a field name is a physical column.
Sources can be one-, two-, or three-part table names, either as strings or as
structured table sources:

```yaml
source:
  kind: table
  identifier: [my-project, retail, Sales]
```

Each identifier part is a stored name, not SQL. Parts are quoted for BigQuery
without trimming spaces or changing case. To avoid changing table identity, the
exporter rejects literal dots inside a part and identifiers with more than three
parts. Unsupported source kinds and malformed table sources are also rejected.
Reimporting graph DDL returns a quoted string source; the structured YAML spelling
is not retained.

One-part table names require a default dataset in the BigQuery job that executes
the DDL; the exporter does not invent a dataset or project.

Dataset, field, metric and relationship names must be simple SQL identifiers.
Query sources and computed keys are rejected. BigQuery resource-name sources like
`bigquery.googleapis.com/projects/p/datasets/d/tables/t` are normalized to
`p.d.t` (also accepting `//` and `https://` prefixes). STRUCT paths such as
`address.city` and `source.address.city` are supported in field expressions;
keys must still select top-level source columns.

Expressions use the same BigQuery/ANSI/portable selection and date translation as
the existing LookML exporter. Opaque dialect entries are never treated as SQL.
An unsupported field is an error; an unsupported metric is omitted with a
warning. Supported measure aggregates are `SUM`, `AVG`, `MIN`, `MAX`, and `COUNT`,
including single-input `DISTINCT` and scalar combinations of aggregates.

- `COUNT(*)` becomes a count of a property selecting the first primary-key
  column. Primary-key columns must be non-null and uniquely identify real rows.
- An aggregate `FILTER (WHERE ...)` becomes a conditional input property.
- Scalar aggregate inputs, including `COALESCE`, `IFNULL` and `CASE`, become
  ordinary properties that the measure aggregates. BigQuery evaluates them on
  source rows, so unmatched `GRAPH_EXPAND` rows do not contribute. These generated
  properties use the metric name followed by `_input` and a numeric suffix when
  needed to avoid collisions; they remain visible after reimport. An existing
  same-name pass-through property or matching `_input` property from an earlier
  export is reused. Other computed or renamed fields always get separate input
  properties: undeclared physical columns can otherwise make their names
  ambiguous inside `MEASURE`. Generated names avoid declared fields and metrics across
  the graph, as well as known top-level physical columns, including STRUCT roots.
  Explicit `source` inputs from every metric are reserved before any helper is
  generated, so metric ordering cannot introduce a physical-name collision.
- Measures over source measures (`AGG(source.measure)`), nested aggregates,
  window functions, subqueries and unsupported aggregate functions are warned
  and omitted. A model-root aggregate whose inputs all explicitly qualify one
  dataset (for example, `SUM(orders.amount)`) is placed on that dataset.
  Multi-dataset, unqualified, input-free, and `AGG`-derived root metrics remain
  outside this exporter's placement support and are omitted with a warning.
- Literal `COUNT` inputs are warned and omitted; use `COUNT(*)` to count rows.
  Aggregate calls inside a FILTER predicate are also rejected with a warning.
- Dataset and relationship metadata uses `DEFAULT LABEL OPTIONS`; field and
  metric metadata uses property `OPTIONS`. Descriptions, `ai_context.synonyms`,
  `ai_context.instructions` and `ai_context.examples` are preserved. Instructions
  use an `instructions` extension pair; examples use an `examples` pair containing
  a JSON string array. Opaque and duplicate extension pairs stay in ordered
  BIGQUERY `data.extensions`. Ossie relationships have no portable description
  field, so their native edge-label description uses BIGQUERY `data.description`.
  Conflicting AI and raw extension values are rejected rather than silently
  replacing either value. Other metadata, including field datatypes and model
  descriptions, is reported as unrepresented.
- Measure names must be unique across the graph, ignoring case. A field and a
  measure also cannot share a graph property name.

Relationships must reference the primary key on their one side. `ManyToOne`
and `OneToOne` follow the logical `from` -> `to` direction, with the edge declared
on the `from` table. `OneToMany` retains `from` -> `to` while declaring the edge
on the `to` table. `OneToOne` warns that DDL does not retain its cardinality.
Self-relationships retain the FK-first endpoint order so `GRAPH_EXPAND` does not
follow a self-cycle. Composite keys are supported.
Datasets that originated from graph edge tables become nodes with
relationships: the original graph element roles and labels are not recovered.
The original graph names, relationship names and SQL spelling are not guaranteed
to survive the first round trip. Relationship names are normalized once; later
imports preserve the normalized suffix, including collision numbers. When a key
or foreign key uses a field alias, the importer adds its physical column as a
field once so relationships reference declared fields. Repeated import/export
cycles then keep helper names, relationship names and field inventories stable.

Metrics cannot shadow physical key or relationship columns, including columns
exposed under a different field alias. A declared field that shadows such a
physical column with a different expression is rejected. Graph-wide field versus
measure name collisions are also rejected because BigQuery requires a consistent
type for each property name across elements.

BigQuery also requires properties sharing a name across graph elements to have
compatible types. Column types cannot be checked offline without the source
schema. `GRAPH_EXPAND` has additional topology restrictions, including acyclic
reachable relationships and suitable root nodes; a valid DDL graph does not
necessarily meet those query restrictions. See Google's
[graph schema reference](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/graph-schema-statements),
[measure rules](https://docs.cloud.google.com/bigquery/docs/graph-measures), and
[`GRAPH_EXPAND` restrictions](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/graph-sql-queries#graph_expand).

### Live sandbox validation

The regular `uv run pytest` suite covers export, CLI errors and reimport without
credentials. The explicit live check below creates temporary tables using DDL
and CSV loads, executes generated graph DDL, checks 16 aggregate results across
fanout and unmatched rows, reads canonical DDL from `INFORMATION_SCHEMA`, validates
the imported Ossie model, and reexports it through two further graphs. All 16
results must match on all three graphs, including the distinction between source
columns and computed fields with the same name. The generated DDL bodies must be
identical after initial normalization. It also creates self-referential graphs
in both cardinality directions and a graph with composite keys, validates their canonical-DDL
reimports, and checks two composite-key aggregates. Additional review cases cover
undeclared physical columns shadowing aliases, STRUCT fields, input-name
collisions across metrics, resource-name sources, root-metric placement,
metadata and replacement of existing graphs.
They check aggregates and directed `GRAPH_TABLE` results before and after a
canonical-DDL round trip for `ManyToOne`, `OneToMany`, and `OneToOne`. Both self
graphs are queried with `GRAPH_EXPAND`. Structured sources with one, two and
three name parts, including spaces, Unicode and reserved words in table names,
are also exported through the CLI, executed, queried, and reimported from
canonical DDL with table identity checked. There are 124 aggregate assertions and
nine directed-query assertions in total. The temporary dataset is removed in
`finally` and its absence is verified.
No live BigQuery check runs in CI.

```bash
uv run --with jsonschema python tests/e2e_property_graph.py \
  --project YOUR_SANDBOX_PROJECT --report-dir /tmp/ossie-graph-report
```

This requires an authenticated `bq` CLI and permission to create and delete a
temporary dataset in the chosen project. The `--with` option supplies the pinned
Ossie validator's schema-checking dependency in an isolated environment; it does
not change the converter dependencies.

### Property-based validation

The optional Hypothesis runner generates 300 examples for each of six
properties: stable input names through repeated round trips, metadata escaping,
relationship direction, graph-wide measure-name uniqueness, root-metric
ownership, and structured table-source identity. It runs without credentials and
installs its pinned test tool only for this command; it does not add a project
dependency or skipped pytest tests.

```bash
uv run --with hypothesis==6.177.3 python tests/property_graph_properties.py
```

## Mapping

| Ossie construct | LookML output |
|-----------------|---------------|
| Ossie document (root `name`, `description`, `datasets`, …) | One LookML document: a header comment, the views, then the explores (split into `.view.lkml` / `.model.lkml` files when checking into a Looker project) |
| `dataset` | `view` with `sql_table_name` (3-part sources are backtick-quoted as `` `project.dataset.table` ``, sources that already carry backticks are emitted as-is; subquery sources become a `derived_table`). The dataset `description` (plus `ai_context` synonyms) has no view-level parameter in LookML, so it is kept as a comment in the view and emitted as the explore `description` |
| `dataset.primary_key` | `primary_key: yes` on the key dimension; composite keys (and keys over a `dimension_group`) become a hidden `primary_key` dimension that `CONCAT`s each key field's expression as `CAST(... AS STRING)`, the pattern Looker documents for composite keys |
| `field` | `dimension` typed from `datatype` (see below), with `label` and `description` |
| `field` with a temporal `datatype` (unless it sets `is_time: false`) | `dimension_group` with `type: time`, `datatype: date \| datetime \| timestamp`, and standard timeframes. A trailing `_date` / `_time` / `_datetime` / `_timestamp` is dropped from the group name (so `created_time` becomes `dimension_group: created`, exposing `created_date`, `created_month`, …; `created_at` keeps its name) unless that would collide with another field or a dataset-scoped metric |
| `metric` (model root) | `measure` in the view of the dataset it aggregates (see below) |
| `dataset.metrics` (dataset-scoped) | `measure` in that dataset's view, its single-part names resolved against the dataset's fields (a name that matches none is warned about). Referencing another dataset is an error, as is a metric named like a field of the same dataset (the two share one namespace) |
| `relationship` | `explore` on the declared `from` dataset with `join`s (`relationship` follows `cardinality`, `type: left_outer`); `sql_on` joins `${view.field}` references, composite keys are `AND`-ed |

### Relationship cardinality

Explore joins map Ossie `ManyToOne`, `OneToMany`, and `OneToOne` to LookML
`many_to_one`, `one_to_many`, and `one_to_one`, respectively. When absent,
`cardinality` defaults to `ManyToOne`. The declared direction, aliases, and
join-column pairs are preserved; unsupported cardinalities are rejected.

### Data types

| Ossie `datatype` | LookML |
|------------------|--------|
| `String`, `Time`, omitted | `dimension` `type: string` (LookML has no time-of-day type) |
| `Date`, `DateTime`, `DateTimeTz` with `is_time: false` | `dimension` `type: string` (kept off the time axis, without Looker's date casts or timezone conversion) |
| `Integer`, `Decimal`, `Float` | `dimension` `type: number` |
| `Boolean` | `dimension` `type: yesno` |
| `Date` | `dimension_group` `datatype: date`, timeframes `[raw, date, week, month, quarter, year]` |
| `DateTime` | `dimension_group` `datatype: datetime` with `convert_tz: no` (civil time carries no zone, so Looker must not shift it), timeframes `[raw, time, date, week, month, quarter, year]` |
| `DateTimeTz` | `dimension_group` `datatype: timestamp`, same timeframes |
| `Opaque`, unrecognized | `type: string` with a warning |

`is_time` is a role marker in Ossie, not a type, so only a temporal `datatype` produces a `dimension_group`. An `is_time` field with a scalar `datatype` (TPC-DS marks the integer `d_year` this way) stays a plain dimension. So does `is_time: true` with no `datatype` (TPC-DS marks the integer `d_moy` and the string `d_quarter_name` this way): the spec says not to infer a type from it, and a `dimension_group` would make Looker treat the column as a `TIMESTAMP`. That case is emitted as `type: string` and reported per field. An explicit `is_time: false` always wins, so a temporal field that sets it (an audit `created_at`) is a plain dimension too.

### Names

LookML needs every view, field, measure and join name to be a valid identifier and unique within its scope, so the converter checks that up front instead of emitting a project that fails to load:

- dataset, field, metric and relationship names must be valid LookML names, and duplicates within their scope are an error;
- a `dimension_group` reserves the names of the fields it expands to (`created_date`, `created_raw`, …), so the shortened group name is only used when none of those collide with another field. A group that keeps its full name drops any timeframe another field already uses (`created` next to an integer `created_year` loses `year`) with a warning; a clash on `_raw`, which joins and measures reference, is an error. No two fields of a view can expose the same name;
- a model-root metric named like a field of its home view is emitted as `<name>_measure` with a warning; the hidden helper measures and the synthetic composite `primary_key` dimension pick names no field or declared metric uses.

### Expressions

Every field and metric expression is parsed with [sqlglot](https://github.com/tobymao/sqlglot) in its own dialect (see [Dialect selection](#dialect-selection)), its column references are rewritten to LookML substitutions, and it is written out as BigQuery SQL:

- in a field expression a bare `column` is a source column and becomes `${TABLE}.column`; in a metric a bare name refers to a field (Ossie spec, Name Resolution), so a computed field becomes `${field}` (`SUM(revenue)` over `revenue = price * quantity` is `${revenue}`) while a field that only selects the column of the same name stays `${TABLE}.column`; a quoted identifier keeps its backticks (`` ${TABLE}.`Order ID` ``), and a bare literal or keyword (`NULL`, `TRUE`, `CURRENT_DATE`) is left alone rather than treated as a column;
- `dataset.column` becomes `${dataset.field}`, resolved through the fields the dataset exposes, so a join or metric on a time column lands on the `dimension_group`'s `_raw` timeframe rather than a name that no longer exists;
- a reference to a dataset that is not in the model, or to a column no field exposes, is emitted as-is with a warning naming the field or metric.

Expressions sqlglot cannot read, including tokenizer errors such as an unterminated string, are emitted verbatim with a warning.

### Measures

A metric is placed in the view of the first dataset it qualifies a column with (`SUM(store_sales.ss_ext_sales_price)` lands in `store_sales`); a metric that only uses bare columns is placed in the dataset that exposes them all (the first such dataset, with a warning, when several do). A metric whose bare columns no dataset exposes falls back to the first view with a warning that names the metric.

- A single `SUM` / `AVG` / `MIN` / `MAX` over a row-level expression becomes a native `type: sum` / `average` / `min` / `max` measure; `COUNT(DISTINCT x)` becomes `count_distinct`; `COUNT(*)` and `COUNT(1)` become `type: count`; `COUNT(x)` becomes a native `type: sum` over `IF(x IS NOT NULL, 1, 0)` (with `x` parenthesized when it is an operator expression such as `NOT flag`), so it is not inflated by fanning joins (it is NULL rather than 0 when there are no rows at all).
- An aggregate `FILTER (WHERE c)` is rewritten to the equivalent `IF`, so `SUM(amount) FILTER (WHERE status = 'complete')` stays a native `type: sum` over `IF(status = 'complete', amount, NULL)`. `COUNT(*) FILTER (WHERE c)` and `COUNT(1) FILTER (WHERE c)` become a native `type: sum` over `IF(c, 1, 0)`, which stays correct across fanning joins (it is NULL rather than 0 when there are no rows at all).
- Arithmetic over several aggregates (`SUM(a) / NULLIF(COUNT(DISTINCT b), 0)`) hoists each aggregate into a hidden native measure (`<metric>_sum_1`, `<metric>_count_distinct_2`, …) and emits the metric as `type: number` arithmetic over them, which keeps Looker's symmetric aggregates in play across joins. Looker counts each row of a measure's own view once, so a helper over another dataset's field goes in that dataset's view: in TPC-DS `store_productivity`, `SUM(store.s_number_employees)` becomes a hidden measure of `store` (each store counted once, not once per sales row), referenced as `${store.store_productivity_sum_2}`. A helper over fields of several datasets stays in the metric's view, and so does a filtered aggregate whose value reads no field: in `SUM(orders.amount) FILTER (WHERE customers.region = 'EU') / COUNT(*) FILTER (WHERE customers.region = 'EU')` the count stays in `orders` and counts EU orders, not EU customers.
- Aggregates Looker cannot type natively (`STDDEV`, nested aggregates) and window functions are emitted as `type: number` with the qualified expression inline, with a warning; window functions will not run as a measure and need to be rewritten by hand.
- A metric that references several datasets is emitted in the first one and warned about: it is only valid in explores that join the others.

### Explores

- Every dataset that is the `from` side of a relationship gets an explore. Joins follow the relationship graph transitively, breadth first: with `orders -> customers -> regions`, `explore: orders` joins both `customers` and `regions` (on `${customers.region_id} = ${regions.id}`).
- Two relationships from the same dataset to the same target (`orders.billing_addr` and `orders.shipping_addr` both to `addresses`) are aliased with `join: <relationship name> { from: addresses … }`, so the relationship name must be a valid LookML name. Joins downstream of an alias are aliased as `<alias>_<dataset>` so each path keeps its own copy.
- A dataset reachable by two different paths (a diamond) is joined once; the second path is skipped with a warning. Cycles are cut with a warning.
- A dataset that takes part in no relationship gets a bare `explore: name {}` so it can still be queried; datasets that are only join targets do not get their own explore.
- A join target with no `primary_key` is reported, since Looker needs one for symmetric aggregates on `many_to_one` joins.

## Dialect selection

For each field and metric the converter prefers the `BIGQUERY` dialect expression,
then `ANSI_SQL`, then top-level `expression.sql` (portable `OSSIE_SQL_2026`).
Only that last form gets the portable weekday rewrite. An `OSSIE_SQL_2026`
entry in `nonportable_dialects` is opaque. The converter warns and skips
a field or metric whose only expression is such an entry.

`BIGQUERY` expressions are read as BigQuery. `ANSI_SQL` and `OSSIE_SQL_2026`
use ANSI-style SQL. The portable reader takes the unit first in `DATEDIFF`,
including when the end column is named `day` or `month`.
In `ANSI_SQL`, a call such as `DATEDIFF(week, start_date, day)` could put
the unit first or last. The converter warns and uses top-level `sql` if
available. Otherwise it skips the field or metric. An explicit `BIGQUERY`
expression still takes precedence. Quoting a column resolves the ambiguity:
`DATEDIFF(week, start_date, "day")` reads the column `day` and counts weeks,
while `DATEDIFF("week", start_date, DAY)` counts days if `week` is a field.
If the last argument cannot be a unit, `DATEDIFF("week", start_date, end_date)`
counts Monday boundaries between the two dates.
For example, `"Customer ID"` is an identifier in ANSI and a string literal in
BigQuery, `DATE_TRUNC('month', d)` becomes `DATE_TRUNC(d, MONTH)`,
`DATEADD(day, 7, d)` becomes `DATE_ADD(d, INTERVAL 7 DAY)`, and
`DATEDIFF(day, start, end)` becomes `DATE_DIFF(end, start, DAY)`.
`DATE_TRUNC('week', d)` becomes `DATE_TRUNC(d, WEEK(MONDAY))` and
`DATEDIFF(week, start, end)` becomes `DATE_DIFF(end, start, WEEK(MONDAY))`
because Ossie weeks start Monday and BigQuery `WEEK` starts Sunday.
The operand field's `Date` / `DateTime` / `DateTimeTz` datatype selects
`DATE_ADD`, `DATETIME_ADD` or `TIMESTAMP_ADD` (and the matching DIFF).
`HOUR` / `MINUTE` / `SECOND` map on DateTime and DateTimeTz; they stay as-is
(unit not qualified as a column) on Date or untyped operands.
`TIMESTAMP_ADD` / `TIMESTAMP_DIFF` take no WEEK, MONTH, QUARTER or YEAR.
In a field expression the operand is a source column, so its datatype comes
from a field that just selects that column, not from a computed field of the
same name. A `DATEDIFF` between a Date and a DateTime becomes `DATETIME_DIFF`
with the Date cast to `DATETIME`; mixing either with a DateTimeTz is left
as-is with a warning.
Portable `EXTRACT(DAYOFWEEK FROM d)` and `DATE_PART('dayofweek', d)` map
BigQuery's Sunday-first weekday to Monday = 1 through Sunday = 7.
A portable function with no BigQuery spelling is emitted as-is with a warning.
Blank expressions are ignored, so a blank tagged entry falls back to the next
supported expression. If only unsupported or blank dialect entries remain, the
field/metric is skipped with a warning. An expression with no `nonportable_dialects` and
no nonblank `sql` is an error.

The converter also runs on `ANSI_SQL`-only models — see the canonical [TPC-DS example](../ossie/examples/tpcds_semantic_model.yaml), which the test suite converts and parses back with [lkml](https://github.com/joshtemple/lkml) to check the output is well-formed LookML.

## Input validation

Malformed input is reported as an `OssieConversionError` naming the entity (`Relationship 'o2c': 'from_columns' must contain only non-empty strings`), which the CLI prints as `Error: …` with exit status 1. That covers unparseable YAML, a container of the wrong type (a dataset, field, metric, relationship or dialect entry that is not a mapping; `datasets`, `fields`, `primary_key` or `from_columns` that are not lists), missing names, a name or expression that is not a string (YAML reads `name: 2024` as an int and `name: yes` as a boolean), a dataset without a `source` (Looker would silently use the view name as the table), and unreadable input or output paths.

## Limitations

- **Looker project layout**: the output is one document. Looker expects views in `.view.lkml` files and explores in a `.model.lkml` file that also declares `connection` and `include`; the generated sections are labelled accordingly.
- **Join type**: all joins use `type: left_outer`; Ossie does not carry a join-type hint. Join cardinality is mapped separately from `ManyToOne`, `OneToMany`, or `OneToOne` (see above).
- **Window functions** in metrics cannot be LookML measures (see above).
- **Dropped constructs**: `nonportable_extensions`, `unique_keys`, metric `datatype` (a LookML measure's type comes from its aggregate), relationship-level `ai_context`, and `ai_context` keys other than `synonyms` and `instructions` (such as `examples`) have no LookML counterpart and are dropped with a warning naming the entity. Field `label` is emitted; `description` plus `ai_context.instructions` and synonyms form the LookML description; dataset descriptions are kept as a comment and on the explore.

## Roadmap

Things this converter does not do yet, in rough order of value:

- **LookML to Ossie import**, so a Looker project can be exchanged like the Snowflake and dbt models can. The module is named `ossie_to_lookml.py` and the CLI split out into `cli.py` for that reason; an importer would live beside it as `lookml_to_ossie.py` and reuse `lkml` for parsing.
- **Further `OSSIE_SQL_2026` function mappings**: `DATE_TRUNC`, `DATEADD` and `DATEDIFF` already transpile to BigQuery. Other portable functions (`DATE_PART`, …) still need an explicit BigQuery spelling; unknown functions already warn.
- **Explore-level descriptions and `ai_context`**: relationship and model `ai_context` could feed Looker's explore `description` or `sql_always_where`-style hints once Looker exposes a stable place for agent context.
- **Vendor extension passthrough**: a `LOOKER` (or `BIGQUERY`) `nonportable_extensions` vendor could carry LookML-only settings such as `value_format`, `drill_fields`, `group_label` and `view_label` on round trips.
