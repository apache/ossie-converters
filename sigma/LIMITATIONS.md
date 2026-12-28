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

# Limitations and design tradeoffs

What the Sigma converter does not map onto a portable Ossie concept, and why. Unless
an item says otherwise, it is reported at runtime as a `ConverterIssue`, never dropped
silently.

## Presentation and governance state is preserved, not modeled

A Sigma table element carries `filters`, `folders`, `order`, `sort`, `summary`,
`groupings`, `columnSecurities`, `visibleAsSource`, per-column `hidden`, and per-metric
`isHighlighted`/`format`/`timeline`. None of these describe the *shape* of a semantic
model — they describe how Sigma displays it and who may see it — and Ossie has no
equivalent for any of them.

All of it is preserved verbatim under a `native` key in the owning object's
`nonportable_extensions` (`vendor_name: SIGMA`) and restored unchanged on export, matching
how the Databricks, Omni, and Orion Belt converters handle vendor-only features. The
residue is captured **by subtraction** — everything the converter does not explicitly
map — so a future `schemaVersion` that adds fields still round-trips rather than
silently losing them. Element `filters` additionally raise `FILTER_NOT_MODELED`.

## Only `kind: table` elements are modeled

The data model spec defines table elements; the API docs list input tables, Python
elements, UI elements, and custom functions as unsupported programmatically. Any
element with another `kind` is preserved verbatim at the model level under
`non_table_elements` with an `UNSUPPORTED_ELEMENT_KIND` issue. This is a defensive
path, not an expected one.

An Ossie semantic model requires at least one dataset. A Sigma spec with no `table`
elements (or where every table element lacks an id) cannot produce a valid Ossie
document and is rejected with a `ValueError`.

## Non-warehouse-table sources have no `OssieDataset.source`

`source.kind` may be `warehouse-table`, `sql`, `table`, `data-model`, `join`, or
`union`. Only the first is a `database.schema.table` location, which is what
`OssieDataset.source` is defined to hold. The other five get a readable marker
(`sql:<connectionId>`, `join:<elementId>`, ...) plus a `DERIVED_ELEMENT_NOT_MODELED`
issue; the full native `source` block lives in `nonportable_extensions`, so export
reproduces it exactly. An Ossie document that never came from Sigma can only ever
produce a `warehouse-table` source, since that is all a location string implies.

## Join keys use two addressing schemes

Sigma addresses a relationship key either by the element's own column id or by a raw
`inode-<file>/<PHYSICAL_COLUMN>` reference straight to the warehouse column, bypassing
the modeled column list. The converter resolves both to a modeled field name where it
can, records `RELATIONSHIP_COLUMN_UNRESOLVED` where it cannot, and **always** keeps the
raw `keys` in `nonportable_extensions`, so Sigma → Ossie → Sigma is exact either way.
A relationship with no join keys (`keys: []` or missing keys) cannot be represented as
an Ossie relationship (which requires at least one join column on each side) and is
dropped with a `RELATIONSHIP_DROPPED` issue.

Unsolved: a document authored by another tool has no raw keys to fall back on, so
export must synthesize key ids from field names. That works when every joined field is
a modeled column, but cannot recreate a key pointing at a physical column the element
never redefined.

A raw physical reference resolves case-insensitively against the element's own plain
columns (including ones self-qualified with the element's own physical table name,
e.g. `[EVENTS/ORG_ID]` on the `EVENTS` element), but not against a column qualified
with a genuinely different table name — that is a cross-table reference, not a
physical column of this element. Two columns whose names differ only by case (e.g.
`[amount]` and `[Amount]`) make the reference ambiguous; it is treated as unresolved
rather than silently guessing.

## Every Sigma object needs an id

A table element, column, metric, or relationship missing an `id` is dropped from the
conversion with a `MISSING_ID` issue rather than given a synthetic one: the Sigma Data
Model API requires every one of these to have an id anyway, and other parts of the
same spec may reference an id this converter never sees the referencing side of.

## Formula coverage is bounded by what Sigma puts in the formula

`ossie_sigma.sigma_formula` parses Sigma's formula language and translates it through a
sqlglot expression tree, covering nested calls, all operators, literals, and ~30
functions across aggregation, conditional, string, and date categories.

Table calculations (`RunningSum`, `Rank`, `Lag`, ...) resolve their partition/order
context from UI configuration rather than from arguments, so nothing in the formula
string can produce correct SQL. These are reported `EXPRESSION_NOT_TRANSLATABLE` and
carry a `SIGMA` dialect entry only. Every formula, translatable or not, is preserved
verbatim in that `SIGMA` entry, so nothing is ever lost on the way in.

Because the intermediate representation is a sqlglot tree rather than SQL text,
emitting a warehouse dialect instead of ANSI is a `dialect=` argument
(`sigma_formula.to_sql`). The converter currently emits `ANSI_SQL` only: Sigma formulas
are warehouse-agnostic, so the spec gives no signal about which vendor dialect would be
more useful, and the table-calculation gap above is unaffected either way.

`Text(x)` translates to `CAST(x AS VARCHAR)` and back. The value is the same, but the
displayed text may not be: Sigma's `Text()` and a warehouse's `CAST` can format numbers
and dates differently. A cast to a sized text type such as `CHAR(1)` is not mapped,
because it truncates and `Text()` does not.

`In(x, a, b)` translates to `x IN (a, b)` and back, only when every candidate is a
non-null literal. With a `NULL` candidate, SQL `IN` returns `NULL` instead of `FALSE`
on a miss, while Sigma's `In()` is documented as returning `True` or `False`; a column
candidate can be `NULL` at run time, so column lists, `NULL` candidates and `IN`
over a subquery are not mapped. `NOT IN` translates as `NOT (In(...))`.
When the tested value is `NULL`, SQL `IN` returns `NULL`, so `NOT IN` excludes the row.
Sigma's `In()` behaves the same way: it compiles to the warehouse's `IN`, so `In(Null, ...)`
and `Not In(Null, ...)` are both `Null`, and a filter on either drops the row.

`Number(x)` translates to `CAST(x AS DOUBLE)`, and an unsized `FLOAT`, `REAL` or `DOUBLE`
cast reads back as `Number(x)`. An integer or `DECIMAL`/`NUMBER` cast is not mapped,
because it rounds to a scale (`DECIMAL` and `NUMBER` default to scale 0). `Int(x)`
translates to `FLOOR(x)`: Sigma's `Int()` rounds down (`Int(-3.2)` is `-4`), which is not
what `CAST(x AS INT)` does. Date casts are not mapped yet.

`DateAdd("day", 7, d)` translates to `DATEADD(DAY, 7, d)` and back, for the units `year`,
`quarter`, `month`, `week`, `day`, `hour`, `minute` and `second`. The amount must be a
whole-number literal: Sigma truncates a decimal amount and an engine may round it, so a
column or calculated amount is not mapped. Subtraction functions such as BigQuery's
`DATE_SUB` are not mapped either; use a negative amount instead. See Sigma's
[DateAdd](https://help.sigmacomputing.com/docs/dateadd) reference.

`DateDiff("month", a, b)` is not mapped. The spec's `DATEDIFF` counts the boundaries
crossed, and Sigma's [DateDiff](https://help.sigmacomputing.com/docs/datediff) reference
does not say whether it does the same.

### Median and percentile limits

`Median(x)` emits `PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x)`.
`PercentileCont(x, k)` and `PercentileDisc(x, k)` emit their continuous and
discrete SQL counterparts; the existing `Percentile(x, k)` alias remains
continuous. Continuous and discrete percentiles are kept distinct.
See Sigma's [Median](https://help.sigmacomputing.com/docs/median),
[PercentileCont](https://help.sigmacomputing.com/docs/percentilecont), and
[PercentileDisc](https://help.sigmacomputing.com/docs/percentiledisc) references.

SQL `MEDIAN(x)` reads back as `Median(x)`. A SQL ordered-set percentile reads
back as `PercentileCont(x, k)` or `PercentileDisc(x, k)`, including `k = 0.5`.
Portable SQL therefore preserves the operation rather than the original
`Median` or legacy `Percentile` spelling. The converter still prefers a preserved
native `SIGMA` expression when one is available.

Sigma documents `0 < k < 1` for both percentile functions. The endpoints
`k = 0` and `k = 1` have not been verified in Sigma.

The reverse mapping requires exactly one ascending `WITHIN GROUP` ordering
expression. Descending ordering is not mapped: discarding `DESC` would change
the result. Multiple ordering expressions, standalone/two-argument SQL
percentile forms, `OVER`/`FILTER` modifiers, `MEDIAN(DISTINCT ...)`, and unsupported
value expressions remain untranslatable. Incorrect Sigma argument counts are
also left untranslated. `Count()` / `COUNT(*)` behavior is unchanged.

## Untranslatable expressions are omitted on export, not approximated

`formula` is required on every Sigma column and metric, and the data model API
validates the whole document before applying any of it — so one placeholder formula
fails the entire upload, not one field. When neither a `SIGMA` dialect entry nor a
translatable `ANSI_SQL` one is available, the column or metric is **omitted** with an
`EXPRESSION_NOT_TRANSLATABLE` issue naming it.

## Cross-dataset metrics have no Sigma equivalent

A Sigma metric belongs to one element. Sigma → Ossie preserves the owning
`element_id` on the model-level metric. On export, Ossie → Sigma uses that ID.
Only when the ID is absent does the exporter infer the owner from the metric's SQL.
If the SQL does not identify exactly one dataset, the exporter omits the metric
with `CROSS_DATASET_METRIC_DROPPED`.

## Stale element references

If a model-level metric or relationship has an `element_id` that no longer
matches an exported element, the exporter omits that object and reports
`STALE_ELEMENT_REFERENCE` with its name and the missing ID.

When changing a table's Sigma ID (the `id` in the dataset's `SIGMA` extension),
also update:

- the `element_id` of every metric and relationship whose `element_id` is the
  old ID. Relationships that only point to the table need no change, because
  the exporter rebuilds `targetElementId` from `to`.
- every reference to the old ID in a derived dataset's `SIGMA` extension
  `source`: `elementId`, `primarySource.elementId`, `joins[].source.elementId`
  and `sources[].elementId`. Leave a `data-model` source alone: its `elementId`
  names an element of another data model. The exporter does not check these
  references yet, so a missed one is exported without a warning.

Removing the table's `SIGMA` extension gives it a generated ID (see
[Synthesized ids](#synthesized-ids)) that does not appear in the Ossie file, so
these references cannot be updated to it. Restore the extension instead.
References from outside the document (controls, other data models,
materializations) cannot be updated from the Ossie file; see
[Stable ids](README.md#stable-ids).

## Same-named table elements are renamed

Sigma identifies elements by ID, so two of them can share a name, for example on
different pages. Ossie dataset names must be unique. The first element in the spec keeps
the name; each later one is imported as `<name>_2`, `<name>_3` and so on, skipping names
that other elements use, with a `DATASET_RENAMED` issue. Reordering the elements in Sigma
can therefore change which dataset has the suffix on the next import. Ossie → Sigma
restores the original element name unless the dataset was renamed in Ossie. Names are
compared exactly, so `Orders` and `orders` are both kept. The generated SQL quotes dataset
names, which makes them case-sensitive in PostgreSQL, for example. DuckDB and SQLite ignore
case even in quoted names, so a query that uses both names without a schema fails there.

## Same-named metrics are renamed at model scope

A Sigma metric belongs to one element, but Sigma → Ossie puts every metric at model
scope, where names must be unique across the model. When several metrics share a name,
each is imported as `<dataset>_<name>`, with `_2`, `_3` and so on if that name is taken,
and a `METRIC_RENAMED` issue. For an unnamed metric, the shared name is its ID.
Ossie → Sigma restores the original Sigma name unless the metric was renamed in Ossie.

Only clashing names are renamed, so adding a metric that shares a name with one on
another element renames the existing metric on the next import. When two clashing
metrics belong to the same element, their order in the spec decides which one gets the
higher suffix.

Relationships follow the same rules, with the source dataset as the prefix and a
`RELATIONSHIP_RENAMED` issue. A relationship that is dropped on import does not cause
another one to be renamed.

## Column formats carry only a coarse datatype

The spec has no column datatype — only a display `format`, and Sigma accepts two kinds,
`number` and `datetime`. So Sigma → Ossie can infer no more than `Decimal`/`DateTime`, any
other kind becomes `Opaque` (`OPAQUE_DATATYPE`), and a column with no format correctly
gets no `datatype` at all. By default, Ossie → Sigma emits only `number`, and only for numeric
columns (`Integer`, `Decimal`, `Float`). Sigma rejects the whole model for a kind it does
not know, and writing `datetime` ourselves would mean choosing a default date format, so
`Date`, `DateTime` and `DateTimeTz` (and metrics) get no `format` unless configured via
`--format-defaults` (`format_defaults=`); otherwise Sigma shows its own default.
A format kept in `nonportable_extensions` is still written back. `String`,
`Boolean`, `Time`, and `Opaque` produce no `format` key, because an invented `kind`
would be rejected for the whole document. The full native format object is always
preserved, so display detail (`formatString`, `currencySymbol`, ...) survives.

## Synthesized ids

Sigma element/column/relationship ids are load-bearing — controls, other data models,
and materializations reference them — so the converter never invents an id for an
object that has one. Native ids ride in `nonportable_extensions` and are reused verbatim.
Objects originating outside Sigma get a `uuid5` of a fixed namespace plus their
dataset/field path: deterministic across runs, processes, and machines (pinned by
`test_synthesized_ids_are_stable_across_processes`), but not pre-registered with
Sigma's backend.

## One semantic model per document

Each Ossie document contains one model at the root, which maps to one Sigma data
model. Legacy `semantic_model` wrappers are rejected when parsing an Ossie document.
