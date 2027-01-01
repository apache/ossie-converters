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

# apache-ossie-dbt

Converts between dbt's [MetricFlow Semantic Interface](https://docs.getdbt.com/docs/build/about-metricflow) (MSI) and the [Apache Ossie](https://github.com/apache/ossie) format.

Both conversion directions are supported:

- `msi-to-ossie` — `semantic_manifest.json` (dbt output) → Ossie YAML
- `ossie-to-msi` — Ossie YAML → `semantic_manifest.json`

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip

## Installation

The converter and its pinned `apache-ossie` dependency are not yet published to
PyPI. Install from a checkout with the Ossie submodule initialized:

```bash
git clone --recurse-submodules https://github.com/apache/ossie-converters.git
cd ossie-converters/dbt
uv sync
```

Run the CLI with `uv run ossie-dbt ...` from this directory. The source override
in `pyproject.toml` resolves `apache-ossie` from `../ossie/python`.

## CLI usage

### dbt → Apache Ossie

Run this in your dbt project first, using your dbt CLI:

```bash
dbt parse
# output: target/semantic_manifest.json
```

Check `dbt --version` to identify the runtime. The dbt platform CLI has its own
version numbering; that number does not identify a local dbt v2 engine.

Then, from this converter's `dbt/` directory, convert the generated artifact to
Ossie YAML:

```bash
uv run ossie-dbt msi-to-ossie \
  -i /path/to/dbt/project/target/semantic_manifest.json -o semantic_model.yaml
```

By default the Ossie semantic model is named `semantic_model`. Override it with `--model-name`:

```bash
uv run ossie-dbt msi-to-ossie \
  -i /path/to/dbt/project/target/semantic_manifest.json -o semantic_model.yaml --model-name my_project
```

The Ossie output contains one model at the document root (`name`, `datasets`,
`relationships`, and `metrics`, alongside document metadata). Each dbt semantic
model becomes an Ossie dataset; dbt manifests can still contain multiple
`semantic_models`. Ossie input must use the flat root format without a
`semantic_model` wrapper.

Conversion issues (e.g. dropped CONVERSION or PRIVATE metrics) are printed as warnings to stderr. The output file is still written.

### Publishing to a Snowflake semantic view

The converter emits the current Ossie development format, `0.3.0.dev0`.
Snowflake's `SYSTEM$CREATE_SEMANTIC_VIEW_FROM_OSSIE_YAML` currently accepts
`0.1.1`, so passing this output directly to that procedure raises an unsupported
version error. Changing only the version string is insufficient: the expression
and extension formats also differ.

Use the existing Snowflake converter to produce Snowflake-native YAML. From the
repository root, with your dbt project's `semantic_manifest.json` already generated:

```bash
uv run --project dbt ossie-dbt msi-to-ossie \
  -i /path/to/dbt/project/target/semantic_manifest.json -o model.ossie.yaml
uv run --project snowflake ossie-snowflake ossie-to-snowflake \
  -i model.ossie.yaml -o model.snowflake.yaml
```

Load the contents of `model.snowflake.yaml` with
`SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML`, which accepts Snowflake-native YAML:

```sql
CALL SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML(
  'MY_DB.MY_SCHEMA',
  $$
  # Paste the contents of model.snowflake.yaml here.
  $$,
  TRUE
);
```

The `TRUE` argument verifies the specification without creating an object. Run
the call without that argument to create the semantic view. The target schema
and referenced source tables must exist, with the required privileges.

This path was exercised with **dbt v2.0.20** and **Snowflake 10.44.109** using
the [dbt v2 fixture](tests/fixtures/dbt_v2). It covers the new model-embedded
Semantic Layer YAML format, metric-only source columns, a renamed primary entity,
distinct counts, conditional sums and a derived metric. The converter consumes
the generated `semantic_manifest.json`, not the authoring YAML. dbt's own
`osi_document.json` is a separate artifact and is not the output of this converter.

Review conversion warnings: features and metadata unsupported by the destination
can be omitted. This route does not promise lossless interchange of all dbt
Semantic Layer features.

References: [dbt versions](https://docs.getdbt.com/docs/dbt-versions),
[new Semantic Layer YAML](https://docs.getdbt.com/docs/build/latest-metrics-spec),
[Snowflake Ossie loader](https://docs.snowflake.com/en/sql-reference/stored-procedures/system_create_semantic_view_from_ossie_yaml),
[Snowflake native YAML loader](https://docs.snowflake.com/en/sql-reference/stored-procedures/system_create_semantic_view_from_yaml).

### Apache Ossie → dbt

```bash
uv run ossie-dbt ossie-to-msi -i semantic_model.yaml -o semantic_manifest.json
```

If the Ossie input fails validation, the command reports the file and the
first error on stderr and exits with status 1 without writing the output.

By default, the exporter writes the full manifest even when it warns that a
model lost its primary entity. MetricFlow may then reject the whole manifest.

Use `ossie-dbt ossie-to-msi --strict-primary-entity -i semantic_model.yaml -o semantic_manifest.json`
to exit with status 1 on `MISSING_PRIMARY_ENTITY` without creating or overwriting
the output file. Other warnings still allow export. This check does not validate
the entire manifest or change the Python API.

### Help

```bash
uv run ossie-dbt --help
uv run ossie-dbt msi-to-ossie --help
uv run ossie-dbt ossie-to-msi --help
```

## Python API

```python
from ossie_dbt import MSIToOssieConverter, OssieToMSIConverter
from metricflow_semantics.model.dbt_manifest_parser import parse_manifest_from_dbt_generated_manifest

# dbt → Apache Ossie
manifest = parse_manifest_from_dbt_generated_manifest(Path("target/semantic_manifest.json").read_text())
result = MSIToOssieConverter().convert(manifest, ossie_model_name="my_project")

for issue in result.issues:
    print(f"[warning] {issue.issue_type.value}: {issue.element_name}")

ossie_yaml = result.output.to_ossie_yaml()

# Apache Ossie → dbt
import yaml
from ossie import OssieSemanticModel

document = OssieSemanticModel.model_validate(yaml.safe_load(Path("semantic_model.yaml").read_text()))
result = OssieToMSIConverter().convert(document)
manifest_json = result.output.model_dump_json(by_alias=True, exclude_none=True, indent=2)
```

### Conversion notes

On export, primary, unique and foreign keys match declared field names
case-insensitively. The entity keeps the field's spelling and source expression.

If a declared primary key does not export as a PRIMARY entity and dimensions
remain, the converter reports `MISSING_PRIMARY_ENTITY` with the dataset name
unless a DBT extension supplies `primary_entity`. A UNIQUE entity alone does
not satisfy this requirement. The exporter keeps the model, but MetricFlow
may fail to load the manifest even for queries on other datasets.

A model that only names `primary_entity` can qualify its local dimensions,
but it supplies no key column for another model to join through.

If either field of a single-column relationship is missing from its dataset's
exported entities, the converter reports `MISSING_RELATIONSHIP_ENTITY` with
the relationship name. It does not infer a key.

Relationship cardinality determines which side becomes a FOREIGN entity. A
`OneToMany` relationship uses its `to` side, while `ManyToOne` and omitted
cardinality use the `from` side. PRIMARY and UNIQUE entities follow the declared
dataset keys. On conversion back to Ossie, a shared entity that is PRIMARY or
UNIQUE in both datasets produces `OneToOne`. A FOREIGN-to-PRIMARY/UNIQUE pair
uses the default `ManyToOne` direction.

Ossie → MSI reports `IMPLICIT_ENTITY_RELATIONSHIP` once per shared entity
name that would introduce extra single-column joins on reimport. Each warning
lists up to three pairs and counts any others. A matching column pair in a
multi-column join is already covered by `COMPOSITE_RELATIONSHIP_LOSS`. A
link to a third dataset sharing that name still triggers the warning.
Give unrelated keys distinct logical names while retaining their physical
column expressions.

A metric filter that reaches another semantic model through an entity, such as
`{{ Dimension('customer_id__region') }}`, resolves to that model's dataset
(`customers.region`) when that model is the only other semantic model that has the entity
as its primary, unique or natural key and declares the dimension (in MetricFlow's
lowercase spelling), the metric's model reaches that model through no other
entity (`pages.is_homepage` would not say whether `page__is_homepage` or
`previous_page__is_homepage` was meant), and the metric aggregates a column rather than a
constant (`SUM(1)` names no column of its own dataset, so it would count the related
one's rows); otherwise it is left as written. Several models can therefore share an
entity, as `customers` and `customer_segments` share `customer_id`, as long as each
dimension name belongs to one of them; MetricFlow cannot resolve a name that two of them
declare, so the export leaves it as written. This includes the metric's own model
when it holds the same key and the other model is reachable through that key.
For example, if both declare `region`, `customer_id__region` stays unresolved.
If the metric's model holds a foreign key instead, the reference still resolves
to `customers.region`. An unqualified `region` still refers to the local field.
`{{ TimeDimension('metric_time', 'day') }}` resolves to the metric's aggregation time
dimension, and a time dimension referenced at its own granularity to its field; a date
part (`.date_part('day')`) is left as written. A
semantic model's `primary_entity` is kept in a `DBT` `nonportable_extensions` entry.

A RATIO metric becomes `(numerator) / NULLIF(denominator, 0)`: MetricFlow returns NULL for a group whose
denominator is 0, and the Ossie expression does the same rather than leave division by zero to the engine.

Each column a SIMPLE metric's input reads becomes a reference to a field of its dataset: the field whose
expression is that column, or a field added for it, so `case when granted then 1 else 0 end` on `consents`
becomes `SUM(case when consents.granted then 1 else 0 end)` with a `granted` field. The added field takes the
column's name, or `<column>_input` when a field of that name reads another column. Converting back to dbt, an
added field becomes a categorical dimension. A compound input stays as written when a column belongs to another
relation, or when a column that no field reads cannot get one: it is not a plain identifier, or the input is
neither portable Ossie SQL nor read under a given `dialect`.

**MSI → Ossie** is lossy in the following ways, each recorded as a `ConverterIssue` in the result:

| Issue type | Reason |
|---|---|
| `CONVERSION_METRIC_DROPPED` | Ossie has no conversion-funnel metric type |
| `PRIVATE_METRIC_DROPPED` | Ossie has no visibility modifiers. Every dropped private metric is reported, even when its expression is also inlined into a ratio. |
| `NATURAL_ENTITY_DROPPED` | Ossie has no natural-key entity type |
| `CUMULATIVE_SEMANTICS_LOSS` | Window/grain semantics cannot be expressed in an Ossie expression string; the base aggregation is preserved |
| `NON_PORTABLE_METRIC_SEMANTICS` | A metric uses window, grain, offset, time-spine, non-additive dimension, or conversion semantics that Ossie cannot represent; the metric is dropped |
| `AMBIGUOUS_REFERENCE_METRIC_DROPPED` | An input metric is listed more than once under one reference with differing filters, so the expression reference is ambiguous; give each occurrence a distinct alias |
| `CONSTANT_METRIC_SEMANTIC_MODEL_LOSS` | A metric over a constant, such as a row count (`SUM(1)`), has no column to carry its semantic model; recorded when the manifest has more than one, since converting it back will refuse it |
| `AGG_TIME_DIMENSION_LOSS` | A derived or ratio metric is built from simple metrics with different aggregation time dimensions, and one Ossie metric can carry only one; none is written rather than guessing |

By default, the exporter writes supported Ossie SQL to `expression.sql` and uses `expression.dialects` for other expressions. Pass `dialect=...` to `MSIToOssieConverter` to write all expressions under that dialect.

Supported Ossie SQL covers the operators, `CASE`, `COALESCE`, `NULLIF`, `DATEADD`, `DATEDIFF`, the aggregations, and the expression language's string, date-part, math and conditional functions where the source warehouse's own function gives the same result, written in the spelling and with the arguments the language defines. `LEFT`, `RIGHT`, `SUBSTRING` and `SPLIT_PART` count as portable only with positive integer literals for their count, position and length, and `SPLIT_PART` only with a non-empty delimiter, because warehouses disagree on the other values. `CONCAT`, `GREATEST`, `LEAST`, `ROUND` and `LOG` stay in a dialect entry because PostgreSQL or BigQuery evaluates them differently: PostgreSQL's `CONCAT`, `GREATEST` and `LEAST` ignore `NULL` arguments, its `ROUND` on doubles breaks ties in a platform-dependent way, usually to even, and BigQuery's `LOG` takes the base as its second argument.

Ossie `datatype` attributes use native MetricFlow datatype annotations when present,
falling back to `config.meta.ossie.datatype` annotations on dimensions, entities,
measures, and metrics in source dbt models, carried into `semantic_manifest.json`
by `dbt parse`.

A non-empty `config.meta` on a semantic model, dimension, entity, measure, or metric
is carried as one `DBT` `nonportable_extensions` entry on the matching Ossie dataset, field,
or metric, with `data` set to `{"meta": {...}}`. Values JSON cannot represent, such as
dates, are written as strings.

Presentation properties from [apache/ossie#287](https://github.com/apache/ossie/pull/287)
are mapped first-class rather than left only in that stash:

- MSI `label` on dimensions, entities, measures, and metrics → Ossie `display_name`
  (Ossie `label` is categorization, not a display name)
- Portable `config.meta` keys on fields and metrics → `extended_metadata`
  (`hidden`, `group_label` / `group_labels`, and when valid
  `desired_direction`, `default_aggregation`, `default_time_granularity`)
- Keys lifted into `extended_metadata` are omitted from the `DBT` meta stash so
  they are not duplicated; the reverse converter restores them to `config.meta`
  (a single `group_labels` entry becomes `group_label`, which is the usual dbt
  shape; multiple entries stay as `group_labels`)
- When both `group_label` and `group_labels` are set, the singular value is
  appended if it is not already in the list
- When an Ossie field has a categorization `label`, MSI gets `display_name` (or
  legacy `label`) as its label and the categorization value is kept under
  `config.meta.ossie.label`, including when the two strings are equal, so
  Ossie → MSI → Ossie does not drop it (stripped from the stash only on fields
  that actually lifted it; semantic-model and metric `ossie.label` is left alone)
- A non-string `group_label` alongside a valid `group_labels` list stays in the
  stash rather than being dropped
- Vendor-specific keys such as `looker_group_label` and `value_format` stay in
  the meta stash until a later Ossie part covers them

The time spines and the aggregation time dimension have no portable Ossie equivalent, so they
travel as further `DBT` `nonportable_extensions` entries, separate from the `meta` entry:
`project_configuration.time_spines` as `{"time_spines": [...]}` on the Ossie model, a semantic
model's `defaults.agg_time_dimension` as `{"defaults": {"agg_time_dimension": "..."}}` on its dataset,
and a metric's aggregation time dimension as `{"agg_time_dimension": "..."}` on the metric.

Deprecated MetricFlow `project_configuration.time_spine_table_configurations`
entries are normalized to the modern `time_spines` representation on import.
Following MetricFlow's precedence rules, modern time spines take precedence over
legacy entries of the same granularity, and the first legacy entry is retained
for each remaining granularity. Legacy relation names use MetricFlow's native
relation parsing rules. Unsupported active legacy relation names raise a parsing
error. On export, normalized time spines are written to
`project_configuration.time_spines`, not the deprecated field.

**Ossie → MSI** reconstructs a best-effort MSI manifest from Ossie's simpler schema. Nothing is dropped for supported inputs apart from the `nonportable_extensions` noted below, but Ossie carries less structural information than MSI, so the converter makes the following choices:

- When a single-column join survives export but its entity types imply a different
  cardinality on reimport, the converter reports `RELATIONSHIP_CARDINALITY_CHANGED`.
  Two PRIMARY or UNIQUE endpoints imply `OneToOne`. A FOREIGN endpoint is the many
  side. An omitted cardinality defaults to `ManyToOne`. The warning leaves the
  manifest unchanged.
- A single-column relationship whose fields export under different entity names reports `RELATIONSHIP_ENTITY_MISMATCH`. The fields keep their names and expressions, so the importer cannot reconstruct that join by name.
- Composite primary and unique keys are rejected because MSI entities cannot preserve grouped key semantics
- A declared single-column relationship between two FOREIGN entities with matching
  names, including names that differ only in case, reports `FOREIGN_ENTITY_RELATIONSHIP_LOSS`.
  Both fields remain in the manifest,
  but the importer cannot rebuild their direct link. Two foreign keys pointing to
  a shared primary key do not trigger this warning on their own.
- With `OssieToMSIConverter(dialect=OssieDialect.POSTGRES)`, division in portable fields and aggregate inputs
  uses a numeric factor so that `5 / 2` gives `2.5`. MetricFlow still computes
  ratios between metrics. Explicit PostgreSQL expressions take precedence.
- Single aggregations (`SUM(col)`, `COUNT(DISTINCT col)`, etc.) → SIMPLE metric with `metric_aggregation_params`
- Standalone `COUNT` metrics use `fill_nulls_with: 0` so that an empty input returns
  zero when MetricFlow renders the count as a sum. This leaves `COUNT(DISTINCT ...)`
  and generated ratio inputs unchanged. The reverse conversion reports
  `TIMESPINE_SEMANTICS_LOSS` because it cannot preserve the fill setting.
- `COUNT(*)` / `COUNT(<dataset>.*)` → `count` SIMPLE metric with `expr: '1'`, because MetricFlow cannot render a bare `*` inside a count. The counted dataset comes from the qualifier, so with more than one dataset write `COUNT(orders.*)`; a bare `COUNT(*)`, or a qualifier that matches no dataset, is skipped with a `ROW_COUNT_METRIC_DROPPED` warning
- `SUM(<constant>)` (e.g. `SUM(1)`) keeps its constant, but has no column to place it in a dataset: with more than one dataset it is skipped with `ROW_COUNT_METRIC_DROPPED`
- `COUNT(DISTINCT *)`, `COUNT(DISTINCT 1)` and the like, anywhere in an expression, are skipped with `ROW_COUNT_METRIC_DROPPED`: they count whether any row exists, not how many
- `(expr_a) / (expr_b)` or `(expr_a) / NULLIF(expr_b, 0)` → RATIO metric with auto-generated SIMPLE sub-metrics named `<metric>_numerator` and `<metric>_denominator` (MetricFlow rejects names with a double underscore); if a name is already taken, `_2`, `_3`, … is appended. Generated helpers remain public and directly queryable, preserving compatibility with existing MetricFlow queries and saved queries. The owning ratio carries versioned `config.meta.ossie.generated_ratio_helpers` provenance (helper names and a signature of the complete generated definitions). Reverse conversion folds away helpers only when that family is unchanged, has no external metric or saved-query references, and exports without conversion issues. Missing, malformed, stale, or stripped provenance conservatively retains helpers; names alone never identify generated metrics. Legacy unmarked projects therefore retain their existing output. Private metrics always report `PRIVATE_METRIC_DROPPED`; inlining cannot preserve their visibility contract.
- A root aggregate over a scalar SQL expression (for example,
  `SUM(CASE WHEN ... THEN amount ELSE 0 END)`) → SIMPLE metric with the
  scalar expression in `expr` and the root function in `agg`
- With `OssieToMSIConverter(dialect=OssieDialect.POSTGRES)`, portable
  `ROUND(x, d)` casts the value to unbounded `NUMERIC` because PostgreSQL has
  no two-argument floating-point overload. One-argument calls and explicit
  PostgreSQL expressions are unchanged.
- Compound expressions resolve each referenced column independently. All columns
  must identify one dataset; ambiguous unqualified or cross-dataset references
  are refused, with one exception: in `AGG(CASE WHEN condition THEN value END)`,
  a condition on a dataset the value's dataset has exactly one relationship to,
  naming its declared dataset and field names, becomes a metric filter through that
  entity when MetricFlow can join through it. The path must be many-to-one from the
  value's dataset (including a reversed `OneToMany`) or `OneToOne` in either direction.
  For a reversed `OneToOne`, the value's dataset must also declare the join column
  as a primary or unique key. For example, if a metric on `orders` filters on
  `customers.region` through `customers` → `orders`, a key on `customers.customer_id`
  alone is insufficient. Without a key on `orders.customer_id`, the converter skips
  the metric.
  Two such paths are ambiguous even if declared in opposite directions.
  `COUNT(DISTINCT CASE WHEN condition THEN value END)` is read the same way; a
  `DISTINCT` over more than one expression is not.
  If either join entity or a dimension used by the filter was skipped on export,
  the dependent metric is skipped with an `UNSUPPORTED_METRIC_EXPRESSION` warning.
  The join must use one column with the same name on both sides, the related dataset's primary or
  unique key (key columns match field names case-insensitively, as for entities), and
  no other dataset keyed on that entity may have a dimension of the same name, e.g.
  `customers.region = 'EMEA'` becomes `{{ Dimension('customer_id__region') }} = 'EMEA'`.
  MetricFlow applies the filter in `WHERE`. If the condition contains an aggregate
  or window function at that query level, the converter skips the metric with
  `UNSUPPORTED_METRIC_EXPRESSION`.
  The value's own aggregation time dimension in such a condition becomes
  `{{ TimeDimension('metric_time', 'day') }}`, and its other fields need the dataset's
  primary entity (from the dataset key's field or a `DBT` `primary_entity` entry); conditions
  on the value's own dataset alone stay in the `CASE`. MetricFlow applies a filter before
  aggregating, so a group with no matching rows is left out of a grouped result instead of
  returned with 0 (`COUNT`) or NULL; every other group and the total are unchanged. Each such
  metric is reported with `FILTER_GROUP_SEMANTICS_LOSS`. MetricFlow lowercases entity
  names when loading a manifest. Join fields that differ only in case must each
  resolve to one field. A third dataset keyed on `CUSTOMER_ID` with a `region` field makes a
  filter on `region` through `customer_id` ambiguous. Entity and dimension names in these filters use
  MetricFlow's lowercase spelling. A filter is skipped with its metric if two
  fields would give it the same entity or dimension name, even on an exact match.
  MetricFlow interprets a trailing time grain in a filter reference such as
  `customer__year` as a grain on `customer`. If a filter needs such a reference,
  the converter skips the metric with `FILTER_DIMENSION_NAME_CONFLICT`. Use a
  dimension name like `fiscal_year` to keep the filter. Conditions that stay in
  local SQL and references to `metric_time` are unaffected.
  A sole unknown qualifier is accepted as an alias only in a single-dataset
  document. Multiple unknown qualifiers are never collapsed.
- Field and metric selection prefers the configured dialect, then top-level
  `sql`, then the first eligible entry. Both require SQLGlot-readable SQL.
  An `OSSIE_SQL_2026` entry in `nonportable_dialects` is opaque. A field or
  metric with only opaque or non-SQL entries is omitted with a warning.
  With `ossie-to-msi --dialect POSTGRES`, `EXTRACT` and `DATE_PART` in top-level
  `sql` use `ISODOW` for `DAYOFWEEK` and `DOY` for `DAYOFYEAR`. When the same
  expression contains unit-first `DATEADD` or `DATEDIFF`, the converter reads
  those calls in the portable dialect before rendering PostgreSQL. An explicit
  PostgreSQL expression still takes precedence. In that dialect, a column such as
  `customers.doy` in `DATE_PART(customers.doy, ts)` supplies the unit for each row.
  Only a literal such as `'doy'` specifies a fixed unit.
  Parsing and rendering retain that dialect through ratio decomposition.
  The ANSI/portable core uses SQLGlot's Snowflake reader for its unit-first
  `DATEADD`/`DATEDIFF` syntax; this is syntax handling, not Snowflake execution.
- Standalone portable `DATEDIFF(part, start, end)` calls count calendar
  boundaries on PostgreSQL. For example, crossing midnight counts as one
  day even if the timestamps are only a second apart. The date part is
  never a column. A metric with an ambiguous three-argument `DATEDIFF`
  in an explicit PostgreSQL expression is reported as unsupported.
- With `ossie-to-msi --dialect POSTGRES`, portable `YEAR`, `QUARTER`, `MONTH`,
  `DAY`, `DAYOFYEAR`, `HOUR`, `MINUTE` and `SECOND` calls use `EXTRACT` in
  dimensions and metric inputs. `DAYOFYEAR` uses `DOY`. `SECOND` uses
  `FLOOR(EXTRACT(SECOND FROM ...))` to discard fractional seconds without rounding.
- With `ossie-to-msi --dialect POSTGRES`, `--dialect CLICKHOUSE` or `--dialect DUCKDB`, metrics
  written in portable `sql` are translated to that database's SQL, so `EXTRACT(YEAR FROM d)` stays
  `EXTRACT` (not Snowflake's `DATE_PART(YEAR, d)`), `POSITION` and `IF` use the target's forms, and
  `DAYOFWEEK` is the ISO day number (Monday is 1): `EXTRACT(ISODOW FROM d)` on PostgreSQL and
  DuckDB, `toDayOfWeek(d)` on ClickHouse. Portable fields inlined into a metric are translated the
  same way. Dimensions keep the author's text, and an explicit expression for the target still
  takes precedence. On DuckDB, `PERCENTILE_CONT` and `PERCENTILE_DISC` metrics keep the Snowflake
  rendering, because SQLGlot writes them as `QUANTILE_CONT`, which the converter does not read as a
  percentile. Other `--dialect` values still write portable metrics in Snowflake syntax.
- With `OssieToMSIConverter(dialect=OssieDialect.POSTGRES)`, portable
  `GREATEST` and `LEAST` return NULL when any input
  is NULL. Explicit PostgreSQL expressions keep native behavior. Calls with
  random values or unknown functions are left alone to avoid evaluating them twice.
- The explicit safe scalar AST set covers the core specification's date
  arithmetic/extraction, string manipulation/search, mathematical, conditional
  and cast categories, including interval and tuple operands. Unknown/custom
  functions, nested aggregates, windows and subqueries remain unsupported;
  function support does not imply support for every core aggregate.
- Expressions that cannot be decomposed without changing aggregation semantics,
  and non-SQL measure expressions such as DAX, are dropped with an
  `UNSUPPORTED_METRIC_EXPRESSION` issue
- MetricFlow percentiles use one ascending sort key. A descending continuous
  median can still use `MEDIAN`. Other descending percentiles and percentiles
  with multiple sort keys are omitted with `UNSUPPORTED_METRIC_EXPRESSION`.
- Each multi-column relationship emits one `COMPOSITE_RELATIONSHIP_LOSS` warning.
  On import, separate entities can produce individual joins or no join at all,
  losing the original grouped condition.
- Time dimensions always receive `TimeGranularity.DAY` (Ossie carries no granularity field)
- A `DBT` `nonportable_extensions` entry whose `data` has a `meta` object is restored to `config.meta` on the matching semantic model, entity, dimension, or metric. When the element has an Ossie `datatype`, it replaces any `meta.ossie.datatype` in the entry, so an edited datatype is not undone on the next dbt → Ossie pass
- A `DBT` entry on the Ossie model with a `time_spines` list is restored to `project_configuration.time_spines`; a `DBT` entry on a dataset with `defaults.agg_time_dimension` is restored to the semantic model's defaults, and one with `primary_entity` to its primary entity; and a `DBT` entry on a metric with `agg_time_dimension` is restored to that metric's aggregation time dimension, including on the sub-metrics generated for a ratio. A malformed `time_spines` value is skipped with `INVALID_DBT_CUSTOM_EXTENSION`
- The converter never guesses a time dimension. A manifest without a time spine reports `TIME_SPINE_LOSS`, and a simple metric with neither an aggregation time dimension nor a semantic model default reports `AGG_TIME_DIMENSION_LOSS`, because MetricFlow cannot load or query such a manifest
- `DBT` entries without a `meta` key and without the keys above (dbt config such as `materialized`), entries with an empty `meta`, other vendors' entries, and relationship-level `nonportable_extensions` are not carried into the manifest
- A `DBT` entry whose `data` is not a JSON object, or whose `meta` is not an object, is skipped with `INVALID_DBT_CUSTOM_EXTENSION`; the rest of the element still converts
- When more than one `DBT` entry on the same element carries `meta`, the first is kept and the others are ignored with `DUPLICATE_DBT_CUSTOM_EXTENSION`

### Generated ratio helper provenance

New helper families use provenance version 2. Signatures reuse MetricFlow's
COUNT-to-SUM, boolean-SUM, and MEDIAN-to-percentile rules on a private copy,
so the raw converter API and the CLI's dbt manifest parser agree, including
later round trips that re-express a COUNT as a boolean aggregation. This does
not make the helpers private or rewrite their emitted definitions. All other
semantic fields and external-consumer checks remain part of the conservative
retention contract. Version 1 markers are accepted only when their exact original
definitions still match; otherwise helpers are retained rather than guessed.

## Development

```bash
cd dbt
uv sync
uv run pytest
```

Generate new Syrupy snapshots:
```bash
uv run pytest --snapshot-update
```
