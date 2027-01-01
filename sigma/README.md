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

# apache-ossie-sigma

Converts between [Sigma Computing](https://www.sigmacomputing.com/) Data Models (the
"code representation" spec returned by `GET /v2/dataModels/{id}/spec`, and accepted by
`POST`/`PUT` on the same resource) and the [Apache Ossie](https://github.com/apache/ossie)
format.

Both conversion directions are supported:

- `sigma-to-ossie` — Sigma data model spec JSON → Ossie YAML
- `ossie-to-sigma` — Ossie YAML → Sigma data model spec JSON

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip

## Installation

```bash
pip install apache-ossie-sigma
```

Or with uv:

```bash
uv add apache-ossie-sigma
```

## CLI usage

### Sigma → Apache Ossie

Export a data model's spec from Sigma (e.g. with [sigcli](https://pypi.org/project/sigcli/)):

```bash
sigcli data-models spec get --params '{"dataModelId": "<id>"}' > data_model.json
ossie-sigma sigma-to-ossie -i data_model.json -o semantic_model.yaml
```

### Apache Ossie → Sigma

```bash
ossie-sigma ossie-to-sigma -i semantic_model.yaml -o data_model.json
```

If the Ossie input fails validation, the command reports the file and the
first error on stderr and exits with status 1 without writing the output.

The output is a Sigma data model spec JSON document suitable for
`sigcli data-models spec create`/`update`.

#### Default column & metric formats (`--format-defaults`)

To apply default Sigma display formatting by format kind (`number`, `datetime`)
across exported columns and metrics without adding `SIGMA` `nonportable_extensions` to
every field, pass a JSON file via `--format-defaults`:

```bash
ossie-sigma ossie-to-sigma -i semantic_model.yaml -o data_model.json --format-defaults formats.json
```

```json
{
  "number": {"displayNullAs": "-"},
  "datetime": {"formatString": "%Y-%m-%d"}
}
```

Precedence:
1. Per-field or per-metric `SIGMA` `nonportable_extensions` (`format` or `native`) always wins.
2. Matching entry in `--format-defaults` (`Integer`/`Decimal`/`Float` and numeric/untyped metrics use `"number"`; `Date`/`DateTime`/`DateTimeTz` use `"datetime"`).
3. Built-in fallback (`{"kind": "number"}` for numeric columns; no `format` emitted for dates or metrics).

### Help

```bash
ossie-sigma --help
ossie-sigma sigma-to-ossie --help
ossie-sigma ossie-to-sigma --help
```

## Python API

```python
import json
from pathlib import Path

from ossie_sigma import SigmaToOssieConverter, OssieToSigmaConverter

spec = json.loads(Path("data_model.json").read_text())
result = SigmaToOssieConverter().convert(spec)
for issue in result.issues:
    print(f"[warning] {issue.issue_type.value}: {issue.element_name}")
Path("semantic_model.yaml").write_text(result.output.to_ossie_yaml())

# Ossie -> Sigma
from ossie import OssieSemanticModel
import yaml

document = OssieSemanticModel.model_validate(yaml.safe_load(Path("semantic_model.yaml").read_text()))
result = OssieToSigmaConverter(
    format_defaults={"number": {"displayNullAs": "-"}}
).convert(document)
Path("data_model.json").write_text(json.dumps(result.output, indent=2))
```

## Mapping overview

| Sigma concept | Ossie concept | Notes |
|---|---|---|
| Data model (`name`, `description`) | `OssieSemanticModel` root | `dataModelId`, `folderId`, `documentVersion`, `schemaVersion`, `createdAt`, `createdBy`, `updatedAt`, `updatedBy`, `ownerId`, `url` preserved in `nonportable_extensions` and written back on export |
| Page | *(none)* | Ossie has no page/folder-of-elements concept, but `pages` is a required part of the spec, so page membership is preserved per-dataset in `nonportable_extensions` and rebuilt on export |
| Element (`kind: table`) | `OssieDataset` | `source` = warehouse path joined with `.` for `warehouse-table`; the other five source kinds get a marker plus the native `source` block in `nonportable_extensions` |
| Element (any other `kind`) | *not modeled* | Preserved verbatim in a model-level `nonportable_extensions` entry so `ossie-to-sigma` restores it unchanged |
| Column (`formula`) | `OssieField.expression` | See [Expression translation](#expression-translation) |
| Element `uniqueKeys` | `OssieDataset.primary_key` | Export resolves field names case-insensitively. Names that differ only in case declare one field, so an entry names the first of them, as in the Ossie validator, and the converter reports `FIELD_NAME_CASE_COLLISION`. An omitted field invalidates the whole key. Both directions report and omit an incomplete key, since a subset may not be unique. Import preserves the original `uniqueKeys` in `nonportable_extensions` for exact reconstruction |
| Element `metrics[]` | `OssieMetric` | Import promotes metrics to model level, qualifies formulas with the owning dataset and renames conflicting metric names (see below). Export places dataset-scoped metrics on their declaring element |
| `relationships[]` (join keys) | `OssieRelationship` | See [Relationship resolution](#relationship-resolution) |
| Column/element/relationship native `id` | *(preserved, not surfaced)* | Stashed in `nonportable_extensions` (`vendor_name: SIGMA`) so re-export can reuse Sigma's own stable ids rather than minting new ones — see [Stable ids](#stable-ids) |
| Column `format` | `datatype` (coarse) + `nonportable_extensions` | Sigma has no column datatype, only a display format with two kinds (`number`, `datetime`); anything else becomes `Opaque`. By default, Ossie → Sigma writes a `number` kind for numeric columns only, and date columns and metrics get no `format`; pass `--format-defaults` (`format_defaults=`) to set defaults for `number` and `datetime`. The native format object is always preserved |
| `filters`, `folders`, `order`, `sort`, `summary`, `groupings`, `columnSecurities`, `visibleAsSource`, `hidden`, metric `timeline`/`isHighlighted`/`format`, `relationshipType` | *not modeled* | Presentation/governance state with no Ossie equivalent, preserved verbatim under a `native` key in `nonportable_extensions`. Captured by subtraction, so fields added by a future `schemaVersion` round-trip too |

When multiple table elements share a name, the first keeps it and each later one
gets the suffix `_2`, `_3`, and so on, reported as `DATASET_RENAMED`. Metrics and
relationships use the new dataset name. Export restores the original element name
unless you renamed the dataset in Ossie.

When multiple metrics share a name, the importer prefixes each conflicting name
with its dataset (for example, `Orders_total`) and reports `METRIC_RENAMED`.
Relationships that share a name are prefixed with their source dataset in the
same way and reported as `RELATIONSHIP_RENAMED`. If that name is taken, it
appends `_2`, `_3`, and so on. Export restores the original Sigma name unless
you renamed the metric or relationship in Ossie. For unnamed metrics
and relationships, export omits `name` until you edit the generated alias or
ID-based name in Ossie.

Unquoted SQL metric operands use the first declared field ignoring case, as
primary keys and join columns do. Quoted operands keep their spelling. Native
Sigma formulas are preserved.

On export, a dataset-scoped metric that references another dataset in SQL is
omitted and reported as `CROSS_DATASET_METRIC_DROPPED`. A preserved native
Sigma formula still takes precedence over the SQL fallback.

### Expression translation

Sigma's formula language is not SQL, so `ossie_sigma.sigma_formula` tokenizes and parses formulas
like `Sum([Orders/Amount])` or `If([Status] = "closed", 1, 0)` with a recursive-descent parser.
From there it does what the SQL-native converters in this repo do: it builds a **sqlglot expression
tree** and lets sqlglot's generator emit the SQL, so identifier quoting, string escaping, and
operator precedence are the library's job, and targeting a warehouse dialect instead of ANSI is a
`dialect=` argument rather than a second renderer. The reverse direction walks a sqlglot tree back
into formula text, so both directions share one intermediate representation.

Translation is deliberately conservative: a formula using a construct with no portable SQL meaning
(e.g. table calculations like `RunningSum`, whose partition/order context comes from UI
configuration rather than from a formula argument) is **not** translated.

For example, `DateAdd("day", 7, [d])` translates to SQL. With a text amount such as
`DateAdd("day", "7", [d])`, the converter keeps the Sigma formula and reports a
translation warning.

Each `OssieExpression` produced by `sigma-to-ossie` carries the following entries:

1. A `SIGMA`-dialect entry with the original Sigma formula text, verbatim — this is what guarantees
   lossless round-tripping regardless of how much the ANSI SQL translator understands.
2. An `ANSI_SQL`-dialect entry, present only when the formula translated successfully.

`ossie-to-sigma` prefers the original `SIGMA` formula. Otherwise it translates
the top-level `expression.sql` when present. If absent, it uses the first
available entry among `ANSI_SQL`, `DATABRICKS`, `SNOWFLAKE`, and `BIGQUERY`.
An `OSSIE_SQL_2026` entry in `nonportable_dialects` stays opaque.
The same SQL expression determines
the owning dataset for metrics without a preserved Sigma element ID. When
translation fails, the column or metric is **omitted** and flagged in `ConverterResult.issues`
(`ConverterIssueType.EXPRESSION_NOT_TRANSLATABLE`). `formula` is a required property and the data
model API validates the whole document before applying any of it, so emitting a placeholder would
fail the entire upload rather than degrade one field.

For warehouse-table sources, field formulas qualify source columns with the
physical table name: `source: db.schema.dim_date_vw` and `sql: calendar_date`
produce `[dim_date_vw/calendar_date]`. This also applies inside calculated field
expressions and when the Ossie dataset has a different name. An aliased field
keeps its own modeled name while its formula reads the source column.
Metrics continue to reference modeled columns, so `COUNT(calendar_alias.calendar_date)`
becomes `Count([calendar_date])`. Native Sigma formulas and column overrides keep
precedence. Other source kinds retain their existing formula context.

Explicit `dataset.sibling` dependencies in legacy field expressions remain
modeled Sigma references (`[sibling]`) when that sibling can be emitted. Missing
or cyclic dependencies are reported and omitted. Bare names in Ossie field
expressions continue to read source columns, including when a modeled sibling
has the same name.

For warehouse-table imports, portable field SQL expands references to renamed or
calculated Sigma siblings into their source-column expressions. This keeps a
portable-only round trip meaningful after the native formulas and extensions are
removed. Native Sigma text stays unchanged; cyclic or excessively expanding
calculations retain only that native form and produce a translation issue. Metrics
that read omitted modeled columns are also reported and omitted.

#### Median and percentile aggregates

The translator supports these ordered-set aggregates:

| Sigma formula | Portable SQL |
| --- | --- |
| `Median(x)` | `PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x)` |
| `PercentileCont(x, k)` | `PERCENTILE_CONT(k) WITHIN GROUP (ORDER BY x)` |
| `PercentileDisc(x, k)` | `PERCENTILE_DISC(k) WITHIN GROUP (ORDER BY x)` |
| `Percentile(x, k)` (legacy alias) | Same as `PercentileCont(x, k)` |

The reverse direction maps SQL `MEDIAN(x)` to `Median(x)` and ordered-set
percentiles to `PercentileCont(x, k)` or `PercentileDisc(x, k)`. When only the
portable SQL remains, a `Median(x)` round trip returns `PercentileCont(x, 0.5)`;
the original Sigma spelling is retained when its `SIGMA` expression is present.

Only a single ascending ordering expression is translated. Descending or
multiple ordering expressions, window/filter modifiers, and other unsupported
forms remain untranslatable. See [Median and percentile limits](LIMITATIONS.md#median-and-percentile-limits)
for details. `Count()` / `COUNT(*)` behavior is unchanged.

### Relationship resolution

On export, each relationship key first resolves to a field of its own dataset,
ignoring case. Ossie identifiers are case insensitive, so field names that
differ only in case declare one field. As in the Ossie validator, the key names
the first of them, and the converter reports `FIELD_NAME_CASE_COLLISION`. If
that field was omitted, the converter reports `RELATIONSHIP_COLUMN_UNRESOLVED`
and drops the whole relationship rather than use another spelling.
Only a key that names no declared field can fall back to a unique matching
field expression.

Sigma relationships (`element.relationships[]`) join two *elements*, not two *Ossie datasets*
directly, and their `keys[].sourceColumnId`/`targetColumnId` address columns by Sigma's internal
column id — which is **not** the same id space as the modeled column's own `id` when the key
references a column that isn't explicitly redefined by the element (Sigma addresses those via an
`inode-<file>/<PHYSICAL_COLUMN_NAME>` reference straight to the underlying warehouse table/column,
bypassing the element's own column list entirely). `sigma_to_ossie.py` resolves both addressing
schemes to a modeled column name using the element's own column formulas; when resolution succeeds,
`OssieRelationship.from_columns`/`to_columns` reference the Ossie field name. When it cannot be
resolved (the physical column has no corresponding modeled column, e.g. it was never referenced
anywhere in the element as a column), the physical column name is used verbatim and a converter
issue is recorded. **The raw, unresolved `sourceColumnId`/`targetColumnId` values are always
preserved in the relationship's `nonportable_extensions`,** so `ossie-to-sigma` reconstructs the exact
original join when its endpoints are unchanged, even if name resolution failed.

Import records the modeled primary key and both join endpoints alongside the
original references. Editing or removing a primary key overrides its saved
value. Editing a join endpoint rebuilds that side from the current fields and
preserves the untouched side, including raw warehouse references.

Earlier imports lack these snapshots. For a dataset key or one side of a join,
edits apply only when every saved ID in that key or endpoint still resolves to
a current field. Otherwise export preserves the entire original list. For example,
if `missing` is unresolved in `uniqueKeys: [a-mass, missing]`, changing
`primary_key` to `[fee]` in an older document still exports `[a-mass, missing]`.
Re-importing the source before making that edit lets export use the new key.

### Stable ids

Sigma column, element, and relationship ids are load-bearing: other parts of a Sigma workbook
(controls, other data models' relationships, materializations) reference them, so an export that
mints new ids for unchanged objects would silently break those references. `sigma_to_ossie.py`
therefore never invents an id for anything that already has one — it always preserves the native
Sigma id in that object's `nonportable_extensions` and `ossie-to-sigma` reuses it verbatim. Ids are only
synthesized (as a deterministic `uuid5` of a fixed namespace plus the object's dataset/field path)
for objects that originate purely in Ossie and have never been round-tripped through Sigma before.

## Limitations

See [`LIMITATIONS.md`](LIMITATIONS.md) for a full accounting of what this converter does not (yet)
handle faithfully and why.

## Development

```bash
cd sigma
uv sync
uv run pytest
```

### Relationship cardinality

Sigma `relationshipType` values `N:1`, `1:N`, and `1:1` map to portable Ossie
`ManyToOne`, `OneToMany`, and `OneToOne`. Endpoints and composite key pairs keep
their declared order. Export honors explicit Ossie cardinality over older
Sigma native metadata; relationships created without a cardinality default
to `N:1`. Existing native imports with no type keep their original omission.

Unsupported native cardinalities produce a `RELATIONSHIP_DROPPED` issue instead
of silently claiming a many-to-one constraint. Other relationships continue
converting. These mappings use Sigma's [data-model spec API](https://help.sigmacomputing.com/reference/get-data-model-spec).
