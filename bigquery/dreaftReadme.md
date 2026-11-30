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

# LookML (BigQuery) and Ossie Converter

Converts between Apache Ossie YAML semantic models and [LookML](https://cloud.google.com/looker/docs/what-is-lookml), the semantic modeling language for Looker — Google Cloud's semantic layer over BigQuery. Pure offline conversion — no BigQuery or Looker connection required.

> **Note:** This converter is under active development. It handles common cases but has not been thoroughly tested against all edge cases — use with caution in production.

## Importing LookML

The importer accepts **BigQuery Standard SQL** LookML projects and writes the
pinned Ossie `0.3.0.dev0` document shape. It is strict by default: unsupported
semantics cause failure, not successful-looking output. This is a conservative
conversion profile, **not certification of complete Looker/runtime parity**.

```bash
uv run ossie-bigquery import -i ./looker-project -o ./orders.yaml \
  --model commerce --explore orders \
  --query-timezone America/New_York --database-timezone UTC
```

One Explore produces one document. Select an Explore explicitly when a model has
several; convert each separately rather than merging their query scopes. With no
Explores, views become datasets and their measures become dataset-scoped metrics.
Project paths are relative to the directory passed to `-i`; supply the actual
project root, not an archive's wrapper directory. Input must be UTF-8.

The CLI always writes a conversion report after analysis, by default
`<output>.report.json` (override with `--report`). On strict failure it does not
replace existing YAML. Explicit `--allow-partial` writes the convertible subset
and retains all source files and the loss report in a `LOOKML` custom extension.
These extensions use **JSON-encoded strings**, as required by the current schema.
They are metadata, not executable implementations of missing behavior.

| CLI result | Exit code | YAML output |
|---|---|---|
| No blocking conversion gaps | 0 | Written |
| Strict failure, invalid project, or I/O error | 1 | Not written by conversion on strict failure |
| Explicit partial conversion with remaining gaps | 2 | Written, clearly marked incomplete in its report |

Report version 1 includes per-object outcomes, output paths, coded diagnostics,
and a `summary` with scoped-object counts, outcomes by kind, and diagnostic counts.
Source dependency failures propagate to the owning derived table's report.
`complete` means the importer found no blocking gaps; it does **not** prove SQL
execution, source-key uniqueness, target dialect support, or numerical parity.
`output_available` refers to the in-memory document. CLI reports additionally
record `output_written`; inspect this and the exit code before consuming a file.
Presentation settings are retained with informational diagnostics. Unknown
semantic parameters are blocking. Read/encoding failures are CLI errors before
analysis and may not produce a report.

### Python API

```python
from ossie_bigquery.lookml_to_ossie import analyze_lookml, convert_lookml_to_ossie

files = {"orders.view.lkml": "view: orders { measure: n { type: count } }"}
result = analyze_lookml(files)
report = result.report()
yaml_text = result.to_yaml()  # raises LookMLConversionError if incomplete
# result.to_yaml(allow_partial=True) explicitly accepts reported loss.
# convert_lookml_to_ossie(files, ...) is the strict YAML convenience API.
```

Each result owns its document and diagnostics. Conversion is serialized around
the reused engine's mutable state; results remain isolated across concurrent
calls. This is correctness isolation, not parallel conversion throughput.
Analysis parses each supplied semantic file once, avoids an intermediate YAML
serialization/parse cycle, and indexes output lineage for inventory generation.
Native queries translate only the source fields and joins they require.

### Configuration and calendar durations

Edit [`lookml-import.toml`](lookml-import.toml) and load it explicitly:

```bash
uv run ossie-bigquery import -i ./looker-project -o ./orders.yaml \
  --model commerce --explore orders --config ./lookml-import.toml
```

The file preserves existing defaults: fixed second/minute/hour/day/week durations
use floored elapsed time, no timezone is assumed, and unverified calendar
durations remain blocked. Configurations are not auto-discovered. Unknown keys,
invalid modes/timezones, duplicate TOML keys and unsupported versions are errors,
not silently ignored settings. Explicit API/CLI query/database timezone options
override values in the file. The report and embedded metadata record the
effective configuration.

The `calendar_duration_mode` setting controls only duration-group `month`,
`quarter`, and `year` intervals:

| Mode | Behavior |
|---|---|
| `strict` (default) | Preserve the existing refusal until source Looker calendar semantics can be verified; do not silently substitute Power BI arithmetic |
| `completed_months` | Find the largest signed integer month count whose month-end-clamped anniversary is not after the end datetime; quarters/years are the floor of that count divided by 3/12 |
| `powerbi_boundaries` | Count crossed Gregorian month/quarter/year boundaries, following the calendar-boundary definition of Power BI DAX `DATEDIFF` |

For example, to opt into completed-month arithmetic:

```toml
version = 1
calendar_duration_mode = "completed_months"
calendar_timezone = "America/New_York"
```

Both opt-in modes produce executable **BigQuery SQL**, not DAX. They preserve SQL
NULLs, declared source types, and the existing fixed-unit duration calculations;
they do not emulate DAX BLANK coercion, its entire date type system, or its
second-through-week `DATEDIFF` behavior. Gregorian duration boundaries are
independent of `fiscal_month_offset`; custom fiscal/retail calendars are not
implemented here.

| Start to end (same civil clock) | Completed months | Power BI-style month boundaries |
|---|---:|---:|
| 2024-01-31 to 2024-02-01 | 0 | 1 |
| 2024-01-31 to 2024-02-29 | 1 | 1 |
| 2024-01-31 12:00 to 2024-02-29 11:59 | 0 | 1 |
| 2024-05-15 to 2024-05-14 | -1 | 0 |

Negative completed durations use **floor**, not truncation toward zero: a
negative partial month produces -1 month, and negative partial quarters/years
also floor to -1. Month-end anniversaries clamp to the final valid day, including
leap years. No 30-day-month or 365-day-year approximation is used.

Timestamp/epoch calendar durations require `calendar_timezone`, falling back
only to an explicitly supplied `database_timezone`. Both endpoints are converted
to that civil clock before calendar arithmetic. Date/datetime inputs retain
their declared civil values; yyyymmdd/epoch inputs are decoded first. A calendar
timezone does not change fixed-unit elapsed-time calculations. Native source
queries and dependent dimensions/measures use the same selected policy.

Python callers can load the same file or pass a configuration mapping:

```python
from ossie_bigquery.lookml_to_ossie import analyze_lookml, load_lookml_config

result = analyze_lookml(files, config=load_lookml_config("lookml-import.toml"))
# Or: analyze_lookml(files, config={"calendar_duration_mode": "powerbi_boundaries",
#                                 "calendar_timezone": "UTC"})
```

**Evidence limit:** Looker's dimension-group reference documents flooring, but
does not precisely specify its month-end and negative calendar-duration
algorithm. Consequently, `completed_months` is an explicit, defined policy,
**not a certified LookML equivalent**. Both non-default modes issue a
`calendar_duration_override` warning. Exact default LookML parity remains gated
on representative generated Looker SQL/results. Local numerical checks exercise
month ends, leap years, signed durations, microsecond boundaries, timezone/DST
cases and NULLs; they do not execute Looker, BigQuery or Power BI.

### LookML to Ossie mapping and support matrix

| LookML construct | Ossie equivalent / current behavior |
|---|---|
| Model includes, view/Explore inheritance, refinements | Resolve project scope before conversion; missing includes, cycles, conflicts and directly queried abstract extensions block strict output |
| `sql_table_name`, `${view.SQL_TABLE_NAME}` | Dataset source, including nested physical/SQL/native dependencies with cycle detection; inferred source defaults to the view name |
| SQL `derived_table` | Single SELECT-query source, including CTEs and comments; scripts and persistence/refresh parameters are blocking |
| Static native `explore_source` derived tables | Compile selected fields/measures at explicit grain into dataset-source SQL; support dimension/measure filters, selected sorts, positive limits, source timezones, scalar derived columns and fixed-grain window expressions |
| Native query joins | Selected left/inner/full equality joins with supported cardinalities; unresolved join ordering, unsafe fan-out, arbitrary join predicates and qualified STRUCT source expressions remain blocked |
| Dynamic native sources | Runtime filter bindings, custom Looker filter expressions and development filters remain blocked |
| String, number, zipcode dimensions | Row-level field expression and declared logical datatype |
| Calculated dimensions, `case`, dimension references | Inline source-column expressions with cycle detection; fields do not reference other Ossie fields |
| `yesno` dimension/measure | Boolean expression with NULL mapped to false |
| `location` | BigQuery `ST_GEOGPOINT(longitude, latitude)` with `Opaque` datatype; map rendering is not implemented |
| `tier` / `bin` | Partial CASE mapping for classic, interval, integer and relational styles; strict output blocked because null-bucket display/fill equivalence is unverified |
| `distance`, unknown dimension types | Blocked, including dependent fields |
| Time dimension groups and individual `date_*` dimensions | Raw value plus requested timeframes; dates/weeks remain dates, month/quarter labels are strings, year/index fields are integers |
| Default timeframes | Expand the documented default set, rather than silently collapsing to one raw field |
| `hourX`, `minuteX`, `millisecondX` | Bucket timestamps using the documented interval sizes; invalid sizes are blocking |
| Typed `::date` / `::datetime` references | Preserve underlying temporal values rather than casting formatted month strings; undeclared timeframe references are blocking |
| Nested source columns in metrics | Generate declared helper fields for paths such as `${TABLE}.payload.amount` |
| Week and fiscal settings | Monday by default, model-specific week start; fiscal year/quarter/month numbers use `fiscal_month_offset`, including negative offsets |
| Timestamp conversion | Default temporal datatype is `timestamp`; require explicit query/database timezones where needed; raw values are never timezone-converted |
| Duration groups | Second/minute/hour/day/week fields use floored elapsed time, preserving sub-day precision and LookML names such as `hours_elapsed`; decode epoch and yyyymmdd inputs before subtraction |
| Calendar durations | Strict default remains blocked; explicit completed-month or Power BI boundary policies support month/quarter/year, with recorded configuration and a parity warning |
| Custom calendars, unsupported timeframes | Blocked instead of guessing boundary semantics |
| `sum`, `average`, `min`, `max`, `count`, `count_distinct` | Aggregate metrics; model-level counts over joins require a declared primary key |
| `number`, `string`, `yesno`, date measures | Inline referenced measures into calculated metric expressions; date measures require `convert_tz: no` and source-side timezone handling |
| `median`, `percentile` | `MEDIAN` / `PERCENTILE_CONT` in `OSSIE_SQL_2026`; percentiles validated in 0–100; requires consumer support for that dialect |
| `list` | BigQuery distinct `STRING_AGG`; list filters/references from other measures rejected, as in LookML; result ordering is unspecified |
| Filtered measures | String lists/wildcards/escapes, EMPTY/NULL, yes/no, numeric intervals/Boolean combinations, absolute date ranges and bounded relative date grammar; see filter limits below |
| Key-distinct sum/average/median/percentile | Blocked: require deduplication at query grain; no hash approximation emitted |
| Running totals, percent of total/previous, period-over-period | Blocked: selected grain, sorting, pivots or comparison periods are not available in a static model |
| Equality/composite-key joins and role-playing aliases | Ossie relationships with resolved dataset/field references; one-to-many direction reversed |
| Inner/full/cross joins, many-to-many, non-equality predicates | Blocked; preserving original join text does not apply its semantics |
| Fan-out-sensitive metrics | Blocked when symmetric aggregation is needed, including cross-view aggregate arguments; duplicate-invariant aggregates and calculations over them are not blanket-blocked |
| Base-view `sql_always_where` | Apply safe deterministic base-only row predicates to the dataset source; cross-view predicates, subqueries, aggregates, windows and UDFs are blocked outside native query scope |
| Other Explore filters, conditional joins, preambles, aggregate awareness | Runtime defaults, conditional filters, `sql_always_having` and other unsupported planning semantics remain blocked |
| Labels, formats, drills, links, sets, other presentation metadata | Source preserved; only applicable core field labels/descriptions are applied |
| Liquid, parameters, RLS/CLS/access grants | Outside this profile; their presence/use is reported and blocks strict conversion |
| Dashboards | Outside semantic-model conversion; reported, not converted |

SQL expressions generally carry only `BIGQUERY`: transpiling arbitrary SQL does
not prove an equivalent ANSI/Ossie expression. DAX enrichment is intentionally
not part of this import profile. No warehouse calls, PDT deployment, or target
engine execution occur during conversion.

#### Filter limits

String filters support positive lists and wildcard combinations, escaped commas
and wildcard characters, `EMPTY`, `-EMPTY`, `NULL`, and `-NULL`. Ordinary negative
string matches remain blocked until their source-engine NULL behavior is verified.
Numeric filters include comparisons, open/closed intervals, ranges, and bounded
AND/OR combinations.

Date filters support ISO/slash dates, whole months/quarters/years, half-open
ranges, before/after, `for` spans, today/yesterday/tomorrow, and bounded relative
day/week/month/quarter/year periods. Relative periods require an explicit query
timezone. Intraday/fiscal filter grammar and filters over formatted/coarse
timeframes remain blocked; they are not treated as ordinary string literals.
Use date fields for supported date filters. When filtering temporal fields with
`convert_tz: no`, matching explicit query/database timezones are required: Looker
still timezone-converts filters even when it does not convert displayed values.

The evaluation application's historical importer remains a **legacy profile**,
available through its compatibility shim. It is not switched to strict mode
implicitly. Use the package API or `ossie-bigquery import` above for this profile;
the existing evaluation UI/Power BI chain is not a production acceptance path
for it.

### Offline source/key validation and numerical parity

The acceptance commands **never connect to Looker or a warehouse**. They inspect
supplied artifacts and generate query plans. No credentials, SDK installation,
uploads, dry runs, or billable queries are performed automatically.

```bash
# Emits exact-source schema contracts and key/relationship probe SQL.
# Exit 1 is expected until the required schema/data evidence is supplied.
uv run ossie-bigquery validate -i orders.yaml -o validation.json

# Assess supplied schema and full-scan statistics.
uv run ossie-bigquery validate -i orders.yaml --schema schema.json \
  --evidence key-evidence.json -o validation.json

# Build paired Looker requests / target SQL without executing them.
uv run ossie-bigquery parity-plan -i orders.yaml --suite parity-suite.json \
  -o parity-plan.json

# Compare exported raw results, independent of row ordering.
uv run ossie-bigquery compare -i orders.yaml --suite parity-suite.json \
  --source-results looker-results.json --target-results target-results.json \
  -o parity-report.json
```

`validate`/`compare` exit 0 only when all checks in their supplied scope pass;
missing evidence or mismatches exit 1. `parity-plan` exit 0 means only that a plan
was created. Reports explicitly retain `live_execution: "not_performed"` and
`production_ready: false`, even when offline checks pass. Neither supplied
fingerprints nor `complete: true` attest that a query was actually executed.
Input files cannot be overwritten by the report.

#### Source schema and key contracts

Schema snapshots bind to the **exact dataset source expression**, including
derived SQL, rather than merely to a table or alias name. Copy source hashes
from `validation.json`:

```json
{
  "version": 1,
  "snapshot_id": "warehouse-cut-001",
  "datasets": {
    "orders": {
      "source_sha256": "<source_contracts.orders.source_sha256>",
      "captured_at": "2026-11-30T12:00:00Z",
      "columns": [
        {"name": "id", "type": "INT64", "mode": "REQUIRED"},
        {"name": "amount", "type": "NUMERIC"},
        {"name": "status", "type": "STRING"}
      ]
    }
  }
}
```

This is a normalized BigQuery schema subset: `name`, `type`, optional `mode`,
`description`, and recursive `fields` for STRUCT/RECORD. Repeated fields are
typed as arrays. Every converted dataset needs its own snapshot. Each contract
contains `schema_sql` to obtain the **raw source projection schema**, and
`dry_run_sql` to compile the **converted field expressions**. They are distinct:
do not use the converted fields' schema as the raw source schema.

Static SQLGlot qualification/type inference checks missing columns, nested paths,
computed expressions and compatibility with declared logical datatypes. Inferred
field types also feed dataset/model metric type checks. Omitted
logical datatypes can be inferred; unknown expression types remain gaps. This
does not validate warehouse function availability, every coercion/precision
rule, permissions, source freshness, or arbitrary SQL execution. An authorized
warehouse dry-run remains necessary.

Planned scans check declared primary keys, relationship target uniqueness,
NULL keys and orphaned non-NULL foreign keys. Composite keys are grouped by their
individual expressions, without concatenation/hash collisions. Foreign-key
checks deduplicate target tuples so duplicate target rows cannot inflate counts;
target duplicates are independently reported. Incompatible join-key types and
floating/complex keys requiring stable scalar normalization are flagged.
Nullable foreign-key rows are counted separately from orphans.

Provide statistics only after an authorized **full scan**, not a sample:

```json
{
  "version": 1,
  "model_sha256": "<validation.model_sha256>",
  "snapshot_id": "warehouse-cut-001",
  "checks": {
    "primary_key:orders": {
      "sql_sha256": "<matching probe.sql_sha256>",
      "executed_at": "2026-11-30T12:05:00Z",
      "complete": true,
      "statistics": {"row_count": 1000, "null_key_rows": 0, "duplicate_key_groups": 0}
    }
  }
}
```

Supply every planned probe. Foreign-key statistics use `row_count`,
`null_foreign_key_rows`, and `orphan_rows` instead. Counts must be nonnegative
JSON integers; normalize BigQuery INT64 result strings without going through a
floating-point representation. Wrong fingerprints, incomplete scans, inconsistent
statistics, violations, and empty key scans cannot pass. An empty table is not
evidence of key behavior on populated data.

#### Representative parity suites

Each case declares its grain, compared outputs, exact Looker request and target
query. The suite is bound to the converted model, a shared data-snapshot identity,
and an explicit query timezone:

```json
{
  "version": 1,
  "model_sha256": "<validation.model_sha256>",
  "snapshot_id": "warehouse-cut-001",
  "query_timezone": "UTC",
  "cases": [{
    "id": "revenue-by-status",
    "grain": [{"source": "orders.status", "target": "status"}],
    "metrics": [{"source": "orders.revenue", "target": "revenue",
                 "absolute_tolerance": "0", "relative_tolerance": "0"}],
    "looker_query": {"model": "commerce", "view": "orders",
                     "fields": ["orders.status", "orders.revenue"],
                     "query_timezone": "UTC", "limit": "-1"},
    "target_query": {"dataset": "orders", "dimensions": ["status"], "metrics": ["revenue"]},
    "tags": ["grouping", "nulls"]
  }]
}
```

Replace the example names with those in your source and converted model.
`target_query` compiles **actual converted Ossie field/metric expressions**,
including calculated fields and measures, for single-dataset grouping and
aggregation. It requires an unfiltered, unlimited Looker request. Cross-dataset
metrics, joins, runtime filters, sorted/limited queries and portable-only
aggregates require a separately reviewed `target_sql` instead; specify exactly
one target form. Supplied target SQL must be one SELECT query, not a script or
mutation. Its semantic equivalence requires review. This is a BigQuery SQL
planner, not a general Ossie runtime or Power BI DAX executor.

For **each side**, supply the following result envelope, using the corresponding
query fingerprint and column names from the plan:

```json
{
  "version": 1,
  "model_sha256": "<plan.model_sha256>",
  "suite_sha256": "<plan.suite_sha256>",
  "snapshot_id": "warehouse-cut-001",
  "query_timezone": "UTC",
  "results": {
    "revenue-by-status": {
      "query_sha256": "<case.source_query_sha256 or target_query_sha256>",
      "executed_at": "2026-11-30T12:10:00Z",
      "complete": true,
      "columns": ["orders.status", "orders.revenue"],
      "rows": [{"orders.status": "paid", "orders.revenue": "123.45"}]
    }
  }
}
```

Export **raw, unformatted** values. Decimal strings are accepted for numeric
metrics; JSON decimals are parsed without binary-float conversion. Comparison
uses exact rational arithmetic with
`abs(a-b) <= max(absolute_tolerance, relative_tolerance * max(abs(a), abs(b)))`.
Tolerances are decimal strings, default to zero, and must be explicitly loosened.
NULL never equals zero or an empty string. Exact nonnumeric metrics use
`"type": "exact"`. Grain values are type-sensitive by default; opt into
`"type": "numeric"` on a grain mapping when one export encodes numeric IDs as
strings. Arrays/objects, nonfinite numbers and formatted numeric strings are
not accepted as comparable scalar values.

The comparator rejects missing/extra cases or columns, duplicate grain rows,
wrong query/model/suite/snapshot/timezone bindings, incomplete exports, and
missing/extra result rows. Ungrouped aggregates must return exactly one row;
grouped empty results are valid empty-case evidence. Reports retain counts and
provenance rather than copying sensitive result rows.

Build separate cases for totals, multiple grouping grains, empty/NULL inputs,
duplicates, filtered/calculated metrics, each supported relationship direction,
orphans, timezone/DST and fiscal boundaries, native-table grouping/windows,
percentile interpolation and list ordering. Tags are **caller-declared labels**,
not proof that these scenarios were covered. Passing one case does not certify
unqueried fields, measures or the whole model.

Before any future live execution, obtain read-only authorization and a cost/query
budget, review the SQL, dry-run target queries, and set a maximum-bytes-billed
limit. Use uncached Looker raw results (for example, `run_inline_query` with JSON
results and `cache=False`), consistent permissions, and the same frozen data cut
on both sides. A matching snapshot label does not enforce physical consistency.
Relative-time expressions also require controlled evaluation timing. None of
these live steps are performed by the commands above.

### References and release gate

Mappings were reviewed against Google's documentation for
[measure types](https://docs.cloud.google.com/looker/docs/reference/param-measure-types),
[dimension types](https://docs.cloud.google.com/looker/docs/reference/param-dimension-filter-parameter-types),
[dimension groups](https://docs.cloud.google.com/looker/docs/reference/param-field-dimension-group),
[temporal datatypes](https://docs.cloud.google.com/looker/docs/reference/param-field-datatype),
[filter expressions](https://docs.cloud.google.com/looker/docs/filter-expressions),
[filter timezone behavior](https://docs.cloud.google.com/looker/docs/reference/param-field-convert-tz),
[native derived tables](https://docs.cloud.google.com/looker/docs/reference/param-view-explore-source),
[week start](https://docs.cloud.google.com/looker/docs/reference/param-model-week-start-day),
[fiscal offsets](https://docs.cloud.google.com/looker/docs/reference/param-model-fiscal-month-offset),
[BigQuery calendar arithmetic](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/datetime_functions),
[Power BI DAX DATEDIFF](https://learn.microsoft.com/en-us/dax/datediff-function-dax),
and the pinned [Ossie core specification](../ossie/core-spec/spec.md).

Synthetic coverage checks the pinned JSON schema, references, reporting, CLI
failure behavior, concurrent isolation, and selected numerical cases. Before
production acceptance, compare representative Looker queries with the target
engine across empty/null inputs, duplicates, fan-out, timezones/DST, fiscal
boundaries, filter combinations, list formatting, and percentile interpolation.
No live Looker/BigQuery parity run has been performed for this profile.

The main remaining implementation work, excluding Liquid/parameters and RLS/CLS,
is query-grain-aware distinct/symmetric aggregation, post-query calculations,
runtime Explore behavior, dynamic native sources, broader temporal/filter
semantics, and strict-profile evaluation UI integration. Source schema/type/key
validation and representative source-to-target numerical parity are separate
production acceptance gates. Other source SQL dialects are outside this
BigQuery profile; preserving vendor SQL is not cross-dialect translation.

## Setup

```bash
uv sync
```

## Usage

```bash
uv run ossie-bigquery -i input.yaml -o output.lkml
```

## Tests

```bash
uv run pytest
```

## Mapping

| Ossie construct | LookML output |
|-----------------|---------------|
| Ossie document (root `name`, `description`, `datasets`, …) | One LookML document: a header comment, the views, then the explores (split into `.view.lkml` / `.model.lkml` files when checking into a Looker project) |
| `dataset` | `view` with `sql_table_name` (3-part sources are backtick-quoted as `` `project.dataset.table` ``, sources that already carry backticks are emitted as-is; subquery sources become a `derived_table`). The dataset `description` (plus `ai_context` synonyms) has no view-level parameter in LookML, so it is kept as a comment in the view and emitted as the explore `description` |
| `dataset.primary_key` | `primary_key: yes` on the key dimension; composite keys (and keys over a `dimension_group`) become a hidden `primary_key` dimension that `CONCAT`s each key field's expression as `CAST(... AS STRING)`, the pattern Looker documents for composite keys |
| `field` | `dimension` typed from `datatype` (see below), with `label` and `description` |
| `field` with a temporal `datatype`, or `is_time: true` and no `datatype` | `dimension_group` with `type: time`, `datatype: date \| datetime \| timestamp`, and standard timeframes. A trailing `_date` / `_time` / `_datetime` / `_timestamp` is dropped from the group name (so `created_time` becomes `dimension_group: created`, exposing `created_date`, `created_month`, …; `created_at` keeps its name) unless that would collide with another field or a dataset-scoped metric |
| `metric` (model root) | `measure` in the view of the dataset it aggregates (see below) |
| `dataset.metrics` (dataset-scoped) | `measure` in that dataset's view, its single-part names resolved against the dataset's fields (a name that matches none is warned about). Referencing another dataset is an error, as is a metric named like a field of the same dataset (the two share one namespace) |
| `relationship` | `explore` on the many-side (`from`) dataset with `join`s (`relationship: many_to_one`, `type: left_outer`); `sql_on` joins `${view.field}` references, composite keys are `AND`-ed |

### Data types

| Ossie `datatype` | LookML |
|------------------|--------|
| `String`, `Time`, omitted | `dimension` `type: string` (LookML has no time-of-day type) |
| `Integer`, `Decimal`, `Float` | `dimension` `type: number` |
| `Boolean` | `dimension` `type: yesno` |
| `Date` | `dimension_group` `datatype: date`, timeframes `[raw, date, week, month, quarter, year]` |
| `DateTime` | `dimension_group` `datatype: datetime` with `convert_tz: no` (civil time carries no zone, so Looker must not shift it), timeframes `[raw, time, date, week, month, quarter, year]` |
| `DateTimeTz` | `dimension_group` `datatype: timestamp`, same timeframes |
| `Opaque`, unrecognized | `type: string` with a warning |

`is_time` is a role marker in Ossie, so an `is_time` field with a scalar `datatype` (TPC-DS marks the integer `d_year` this way) stays a plain dimension; only a temporal `datatype`, or `is_time` with no `datatype` at all, produces a `dimension_group`. The latter is reported per field, because Looker will assume a `TIMESTAMP` column.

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

A metric is placed in the view of the first dataset it qualifies a column with (`SUM(store_sales.ss_ext_sales_price)` lands in `store_sales`); a metric that only uses bare columns is placed in the one dataset that exposes them all. Anything else falls back to the first view with a warning that names the metric.

- A single `SUM` / `AVG` / `MIN` / `MAX` over a row-level expression becomes a native `type: sum` / `average` / `min` / `max` measure; `COUNT(DISTINCT x)` becomes `count_distinct`; `COUNT(*)` becomes `type: count`.
- An aggregate `FILTER (WHERE c)` is rewritten to the equivalent `IF`, so `SUM(amount) FILTER (WHERE status = 'complete')` stays a native `type: sum` over `IF(status = 'complete', amount, NULL)`. `COUNT(*) FILTER (WHERE c)` becomes a native `type: sum` over `IF(c, 1, 0)`, which stays correct across fanning joins (it is NULL rather than 0 when there are no rows at all).
- Arithmetic over several aggregates (`SUM(a) / NULLIF(COUNT(DISTINCT b), 0)`) hoists each aggregate into a hidden native measure (`<metric>_sum_1`, `<metric>_count_distinct_2`, …) and emits the metric as `type: number` arithmetic over them, which keeps Looker's symmetric aggregates in play across joins.
- Aggregates Looker cannot type natively (`COUNT(column)`, nested aggregates) and window functions are emitted as `type: number` with the qualified expression inline, with a warning; window functions will not run as a measure and need to be rewritten by hand.
- A metric that references several datasets is emitted in the first one and warned about: it is only valid in explores that join the others.

### Explores

- Every dataset that is the `from` side of a relationship gets an explore. Joins follow the relationship graph transitively, breadth first: with `orders -> customers -> regions`, `explore: orders` joins both `customers` and `regions` (on `${customers.region_id} = ${regions.id}`).
- Two relationships from the same dataset to the same target (`orders.billing_addr` and `orders.shipping_addr` both to `addresses`) are aliased with `join: <relationship name> { from: addresses … }`, so the relationship name must be a valid LookML name. Joins downstream of an alias are aliased as `<alias>_<dataset>` so each path keeps its own copy.
- A dataset reachable by two different paths (a diamond) is joined once; the second path is skipped with a warning. Cycles are cut with a warning.
- A dataset that takes part in no relationship gets a bare `explore: name {}` so it can still be queried; datasets that are only join targets do not get their own explore.
- A join target with no `primary_key` is reported, since Looker needs one for symmetric aggregates on `many_to_one` joins.

## Dialect selection

For each field and metric the converter prefers the `BIGQUERY` dialect expression,
then `ANSI_SQL`, then `OSSIE_SQL_2026`. A nonblank primary `expression.sql`
supplies the `OSSIE_SQL_2026` expression and takes precedence over a conflicting
tagged entry of that dialect. It also supports expressions with only `sql`.
`BIGQUERY` expressions are read as BigQuery. `ANSI_SQL` and `OSSIE_SQL_2026`
use sqlglot's default ANSI dialect and are transpiled to BigQuery SQL.
For example, `"Customer ID"` is an identifier in ANSI and a string literal in
BigQuery, and `DATE_TRUNC('month', d)` becomes `DATE_TRUNC(d, MONTH)`.
Blank expressions are ignored, so a blank tagged entry falls back to the next
supported expression. If only unsupported or blank dialect entries remain, the
field/metric is skipped with a warning. An expression with no `dialects` and
no nonblank `sql` is an error.

The converter also runs on `ANSI_SQL`-only models — see the canonical [TPC-DS example](../ossie/examples/tpcds_semantic_model.yaml), which the test suite converts and parses back with [lkml](https://github.com/joshtemple/lkml) to check the output is well-formed LookML.

## Input validation

Malformed input is reported as an `OssieConversionError` naming the entity (`Relationship 'o2c': 'from_columns' must contain only non-empty strings`), which the CLI prints as `Error: …` with exit status 1. That covers unparseable YAML, a container of the wrong type (a dataset, field, metric, relationship or dialect entry that is not a mapping; `datasets`, `fields`, `primary_key` or `from_columns` that are not lists), missing names, a name or expression that is not a string (YAML reads `name: 2024` as an int and `name: yes` as a boolean), a dataset without a `source` (Looker would silently use the view name as the table), and unreadable input or output paths.

## Limitations

- **Looker project layout**: the output is one document. Looker expects views in `.view.lkml` files and explores in a `.model.lkml` file that also declares `connection` and `include`; the generated sections are labelled accordingly.
- **Join type**: all joins are `left_outer` / `many_to_one`, which is what an Ossie relationship (many-side `from`, one-side `to`) declares. One-to-one and one-to-many joins would need extra information the spec does not carry.
- **Window functions** in metrics cannot be LookML measures (see above).
- **Dropped constructs**: `custom_extensions`, `unique_keys`, metric `datatype` (a LookML measure's type comes from its aggregate), relationship-level `ai_context`, and `ai_context` keys other than `synonyms` and `instructions` (such as `examples`) have no LookML counterpart and are dropped with a warning naming the entity. Field `label` is emitted; `description` plus `ai_context.instructions` and synonyms form the LookML description; dataset descriptions are kept as a comment and on the explore.

## Roadmap

Things this converter does not do yet, in rough order of value:

- **LookML import coverage and runtime parity**: extend the strict importer above without weakening its reporting contract, particularly query-scope semantics and native derived tables.
- **`OSSIE_SQL_2026` as the primary source**: once the Ossie expression language settles, translating its portable functions (`DATE_TRUNC('month', d)` → `DATE_TRUNC(d, MONTH)`, `DATEADD` → `DATE_ADD`, …) to BigQuery with sqlglot would let models written only in the Ossie dialect convert without a hand-written `BIGQUERY` expression; sqlglot already does most of that transpilation.
- **Explore-level descriptions and `ai_context`**: relationship and model `ai_context` could feed Looker's explore `description` or `sql_always_where`-style hints once Looker exposes a stable place for agent context.
- **Vendor extension passthrough**: a `LOOKER` (or `BIGQUERY`) `custom_extensions` vendor could carry LookML-only settings such as `value_format`, `drill_fields`, `group_label` and `view_label` on round trips.
- **Join cardinality**: if the spec grows a cardinality or join-type hint on relationships, map it to `relationship:` and `type:` instead of assuming `many_to_one` / `left_outer`.
