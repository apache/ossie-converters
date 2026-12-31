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

# Apache Ossie Microsoft Converter

Converts between a Microsoft Power BI / Fabric semantic model and an Apache Ossie (OSI)
semantic model. Power BI output is available as a TMSL `model.bim` mapping, a TMDL
document, or the split TMDL semantic model folder of a Power BI project (PBIP). The
conversion is offline and requires no Power BI or Fabric connection.

The converter targets Ossie `0.3.0.dev0`. Vendor-specific state is stored in
`nonportable_extensions` entries whose `data` values are structured objects, not
JSON-encoded strings. To migrate an older document, update `version`, rename
`custom_extensions` to `nonportable_extensions` at every level, rename `dialects` to
`nonportable_dialects` in every expression, and parse each JSON-encoded `data` value
into an object. Flat inputs with legacy `custom_extensions` or string-valued Power BI
extension data are rejected on export.

Microsoft tests use a [snapshot of the 0.3 schema](tests/fixtures/ossie-schema-0.3.0.dev0.json)
from [apache/ossie at `0d83b6d`](https://github.com/apache/ossie/blob/0d83b6dcdb5e958756524e91cdc99176821d365f/core-spec/ossie-schema.json).
That schema defines `extended_metadata`. The revision is the `ref` of the apache/ossie
checkout in [`converter-microsoft-ci.yml`](../.github/workflows/converter-microsoft-ci.yml).
Microsoft CI compares the snapshot with that revision's schema and validates output with
its validator. The root `ossie` submodule is pinned separately and does not set the schema
revision. The Microsoft tests read its shared examples and its `validation/validate.py`, so a
submodule bump can change test results even when the schema snapshot does not change.

Power BI imports write one flat Ossie model with `name`, `datasets`, `relationships`,
and `metrics` at the root alongside `version`. Power BI exports also accept an Ossie
`0.1.1` document with one model in a `semantic_model` array, as returned by
[Snowflake Semantic Views](https://docs.snowflake.com/en/sql-reference/functions/system_read_ossie_yaml_from_semantic_view).
This version-specific compatibility path normalizes legacy extensions and expression
`dialects` before export. It accepts the 0.1.1 schema's `vendor_name`/`data` properties and
`vendor`/`content` aliases retained for older caller inputs. The test fixture is
synthetic and uses the schema's names. Root `dialects` and `vendors` declarations
are discarded with warnings, and malformed extension entries raise a conversion error.
Split documents containing multiple models into separate files. Because the Ossie
schema requires at least one dataset, importing a Power BI model fails explicitly
when every table is malformed or excluded from the vendor-neutral model.

## Installation

```bash
cd microsoft
uv sync
```

### Optional TOM validation and TMDL serialization

Microsoft's Tabular Object Model (TOM) can load and structurally validate exported
`model.bim` files, serialize them to canonical TMDL, and read a split TMDL Power BI
project back into TMSL, entirely offline. It is deliberately optional because TOM is
proprietary Microsoft-licensed software. TMSL conversion remains independent of .NET.
Install the **.NET 10 LTS SDK** before restoring TOM. If you already have a `.tom/`
directory from an earlier version, rerun the restore command to update its runtime config.

```bash
uv sync --extra tom
uv run python scripts/restore_tom.py
```

The restore script pins `Microsoft.AnalysisServices` from NuGet and writes its assemblies
under the ignored `.tom/` directory; no DLLs are committed. Then validate from Python:

```python
from ossie_microsoft import validate_bim

result = validate_bim("model.bim")
result.raise_for_errors()
```

Set `OSSIE_MICROSOFT_TOM_ASSEMBLIES` when the assemblies live somewhere other than
`.tom/assemblies`. The converter hosts TOM on .NET 10 and works offline on
Linux, macOS and Windows; the only native payload in the package is the MSAL
authentication broker, which offline validation never loads. This
validation checks TMSL structure and object references. **Offline
TOM does not parse or validate DAX**, including syntax, function names, arity, or column
references, so use a separate DAX parser when that guarantee is required.

### Optional live engine validation

`ossie_microsoft.engine` is a vendor-specific validation helper for exported Power BI
`model.bim` files. It calls Microsoft Fabric and Power BI APIs so that Microsoft's
Analysis Services engine compiles and evaluates the exported DAX. It does not implement
Ossie's Layer 2/3 query semantics, accept portable Ossie queries, or act as a
vendor-neutral query engine.

The check uses generated sample data. A successful result confirms that Microsoft can
refresh and evaluate the exported model against those samples; it does not establish
query-result equivalence between Ossie and Power BI, or between different vendors.

The gap above is only fully closed by the engine itself: nothing offline compiles DAX the
way Analysis Services does. `validate_with_engine` deploys a model to a Fabric workspace,
refreshes it -- which is what actually compiles the DAX -- evaluates every table and
measure, and then deletes it again.

```python
from ossie_microsoft import validate_with_engine

result = validate_with_engine(
    bim,
    workspace="<workspace id>",
    fabric_token=...,   # scope https://api.fabric.microsoft.com
    powerbi_token=...,  # scope https://analysis.windows.net/powerbi/api
)
result.raise_for_errors()
```

Every partition is rewritten as an inline M literal of generated sample rows, so the
refresh needs no gateway, lakehouse or stored credential; tables, columns, relationships
and measures are otherwise untouched, so what the engine compiles is the DAX the converter
produced.

This is the **only** validation in this package that leaves the local machine. It creates
real items in a real workspace and consumes capacity, so it is opt-in, it is not part of
the default test run, and it is deliberately not wired into CI.

One behaviour is worth knowing: a measure whose DAX fails to compile is *dropped* from the
deployed model, so referencing it by name returns no rows rather than an error. The
validator re-evaluates the expression inline to recover the real diagnostic, because a
silent empty result is exactly the failure mode this package exists to prevent.

## Usage

### Command line

```bash
ossie-microsoft import -i model.bim  -o model.yaml   # Power BI -> Apache Ossie
ossie-microsoft export -i model.yaml -o model.bim    # Apache Ossie -> Power BI
```

Power BI projects saved as split TMDL can be imported too. Pass a `.pbip` file, a
semantic model folder that contains `definition/`, or that `definition` folder. The
project root is not an input. A `.pbip` is followed through `datasetReference.byPath`.
`byConnection` is not supported. It needs the
[optional TOM setup](#optional-tom-validation-and-tmdl-serialization). Importing
`model.bim` does not, and a project stored as TMSL (a semantic model folder with
`model.bim` instead of `definition/`, or a `.pbip` that points at one) is read through
that `model.bim`. A folder with both is refused as ambiguous, even if `definition/`
is empty or missing `database.tmdl`. Passing `model.bim` or a valid `definition/`
folder directly selects that format without checking for the other in its parent.

Every `.tmdl` file under `definition/` (outside hidden folders such as `.pbi/`) is passed
to TOM, which merges partial declarations of one object across files and reports real
conflicts; the loaded files are logged at debug level on the `ossie_microsoft` logger.
The report path in the `.pbip` and its `byPath` must stay inside the project folder.

```bash
ossie-microsoft import -i "Report.pbip" -o model.yaml
ossie-microsoft import -i "Report.SemanticModel" -o model.yaml
ossie-microsoft import -i "Report.SemanticModel/definition" -o model.yaml
```

The existing `--translate-dax` option also applies to these project inputs. It is
off by default, preserving DAX expressions unless translation is requested.

TOM ignores a `ref table` whose file is missing, and it does so without a warning.

With no `-o`, the result is written to stdout.

Everything the converter could not carry across faithfully is reported on stderr:

```
$ ossie-microsoft import -i model.bim -o model.yaml
[model] row-level security roles ('roles') has no Apache Ossie counterpart; preserved
in the Power BI stash for round trip, but not represented in the Apache Ossie document
[table 'Sales' measure 'Total Sales'] a KPI ('kpi') has no Apache Ossie counterpart; ...
3 construct(s) could not be converted faithfully; see the messages above.
```

| Flag | Effect |
| --- | --- |
| `--strict` | exit non-zero if anything could not be converted faithfully |
| `-q`, `--quiet` | suppress conversion warnings on stderr |
| `--report FILE` | write a JSON conversion report |
| `--translate-dax` | `import` only: also translate DAX measures and calculated columns to `OSSIE_SQL_2026` where the translation is exact (off by default) |

`--strict` exits non-zero when the converter reports a construct it could not represent.
It does not check that every TMDL `ref` has a definition, or validate DAX expressions.
Missing input files and invalid TMDL still fail the command. When a conversion produces
warnings, the output file is still written so the result can be inspected. `--strict`, `--quiet`, and
`--report` are accepted before or after the subcommand.

### Bind datasets to Snowflake Import

Pass `--source-bindings` on export to generate Power Query Import partitions with the
[Snowflake connector](https://learn.microsoft.com/en-us/power-query/connectors/snowflake).
Key the YAML file by the Ossie dataset name and give each entry an explicit Snowflake target.

```yaml
orders:
  server: my-org-my-account.snowflakecomputing.com
  warehouse: BI_WH
  database: RETAIL
  schema: REPORTING
  table: SALES_ORDERS
  kind: table
  role: BI_READER
```

```bash
ossie-microsoft export --strict -i model.yaml --source-bindings bindings.yaml -o model.bim
# The same bindings can be used when writing a Power BI project:
ossie-microsoft export --strict -i model.yaml --source-bindings bindings.yaml --pbip out/
```

`role` and `kind` are optional. Use `kind: view` for a view and put its name in `table`.
Kind values are case-insensitive. Write binding keys explicitly. Duplicate mapping
keys and YAML merge keys (`<<`) are rejected.
Use the identifier spelling returned by the Snowflake Navigator, typically uppercase for
unquoted names. Each target table or view must expose the source columns expected by the
model. If a dataset is defined by a query, point the binding at a table or view that
provides the equivalent result. Configure credentials in Power BI or Fabric.
On import, a complete static Snowflake Database/Schema/Table or View navigation chain
restores the qualified source name. Special characters and case-sensitive names remain
quoted. Incomplete or transformed navigation retains the table-name fallback and the
original Power BI partition metadata.

An explicit binding replaces the dataset's partitions and removes any incremental
refresh policy. Datasets with preserved Power BI partitions can omit a binding.
With a bindings file, every other dataset
requires an entry in strict mode. A missing entry aborts before writing the model.
Without strict mode, an unbound dataset uses the converter's default partition and
emits a warning.

### Exporting to a Power BI project

`--pbip DIR` writes the model as the semantic model folder of a Power BI project, the
split TMDL layout that Power BI Desktop, Fabric Git integration and `fabric-cicd` read:

```bash
ossie-microsoft export -i model.yaml --pbip out/
```

```
out/<name>.SemanticModel/
  definition.pbism
  definition/
    database.tmdl
    model.tmdl
    relationships.tmdl
    expressions.tmdl
    tables/<table>.tmdl
    roles/  cultures/  perspectives/
```

To update the model of an existing project, pass its `.SemanticModel` folder, the same
folder `import` reads. It is written into directly, whatever the model is called, so the
report's `byPath` keeps pointing at it:

```bash
ossie-microsoft export -i model.yaml --pbip "Sales.SemanticModel" --force
```

A `.pbip` file or a `definition` folder is refused, because neither can hold the model.
So is any folder with `database.tmdl` at its top level, such as a renamed `definition`
folder, because import would read it as the definition itself.

`<name>` is the Apache Ossie model name, and the written folder is reported on stderr
(`Wrote out/<name>.SemanticModel`) unless `-q` is given. A name Windows cannot use for a
folder, including a device name such as `CON` or `NUL`, is rejected so the project can
be cloned anywhere, both as the model name and as the name of a `.SemanticModel` folder
given to `--pbip`. TOM writes `definition/`, so the documents are
the ones Power BI itself produces, and `definition.pbism` is version `4.0`, the first
that reads TMDL. It needs the
[optional TOM setup](#optional-tom-validation-and-tmdl-serialization).

Every export, not only `--pbip`, marks the model with
`defaultPowerBIDataSourceVersion: powerBI_V3`, the
[enhanced metadata format](https://learn.microsoft.com/en-us/power-bi/connect-data/desktop-enhanced-dataset-metadata)
that Power BI Desktop saves every model with. Without it, Desktop opens the model as a
legacy one: modeling is blocked until the report is upgraded, and refresh fails. A value
preserved from an imported model is kept, and a model at a compatibility level below
1465, where TOM rejects the property, is written without it.

An existing, non-empty folder is refused. `--force` replaces `definition.pbism` and
`definition/`, removing the documents of tables, roles and other objects that are no
longer in the model. It also removes `.pbi/cache.abf`, Power BI Desktop's cache of the
replaced model: Desktop applies the definition to the cached model when it opens the
project, and cannot do so when, for example, the culture has changed. Desktop rebuilds
the cache from the definition. Everything else in the folder, such as the rest of
`.pbi/` and `diagramLayout.json`, is kept. A folder that stores its model as TMSL (`model.bim`) is never
switched to TMDL. The `.pbip` file, the report, and the `.platform` file that Fabric
Git integration generates are not written.

### Library

```python
import json

import yaml

from ossie_microsoft import (
    convert_ossie_to_semantic_model,
    convert_semantic_model_to_ossie,
    export_powerbi_project,
    import_powerbi_project,
)

with open("model.bim", encoding="utf-8-sig") as fh:
    ossie_yaml = convert_semantic_model_to_ossie(json.load(fh))

bim = convert_ossie_to_semantic_model(
  ossie_yaml,
  source={"workspaceId": "<workspace-id>", "itemId": "<item-id>"},
)

# TMDL is returned as a single document, with every object nested inline.
tmdl = convert_ossie_to_semantic_model(ossie_yaml, output_format="TMDL")
print(tmdl)

# The import direction also accepts model.bim JSON text or a TMDL document.
ossie_yaml = convert_semantic_model_to_ossie(tmdl)

ossie_yaml = import_powerbi_project("Report.pbip")
# Optionally translate supported DAX measures to SQL, keeping DAX as a fallback.
ossie_yaml = import_powerbi_project("Report.pbip", translate_dax=True)

# Write a Power BI project semantic model folder; returns out/<name>.SemanticModel.
folder = export_powerbi_project(ossie_yaml, "out/")
```

`output_format` accepts `"TMSL"` (the default) or `"TMDL"`, case-insensitively.
`convert_semantic_model_to_ossie` accepts a parsed `model.bim` mapping, `model.bim`
JSON text, or a single TMDL document as text. TMDL input and output, and
`export_powerbi_project`, require the optional TOM setup described above.

Conversion warnings are available through two channels:

- a `UserWarning`, so `warnings.simplefilter("error")` gives a hard, programmatic
  guarantee that a conversion was lossless;
- a record on the `ossie_microsoft` logger, for applications that consume a log rather
  than installing warning filters.

```python
import logging

logging.getLogger("ossie_microsoft").addHandler(logging.StreamHandler())
```

## JSON conversion report

```bash
ossie-microsoft export -i model.yaml -o model.bim --report report.json
ossie-microsoft import -i model.bim -o model.yaml --report report.json
```

Reports are collected only by the CLI with `--report`; ordinary library calls do
not collect entries. The report has a schema `version` of `1`, a `direction` of
`import` or `export`,
an `entries` array, and the text of conversion `warnings`. Each entry names the
source object when available and includes its `kind`, `source_path`, and `status`.
The `kind` values are `model`, `dataset`, `field`, `metric`, `relationship`, `key`,
`source`, and `extension`. Import field and metric entries also identify their
source `table`, including objects kept only in excluded-table metadata.
The path is a JSON Pointer into the Ossie model on export or the parsed TMSL
document on import. For TMDL and PBIP input, the pointers refer to the TMSL
representation used by the converter.

| Status | Meaning |
| --- | --- |
| `translated` | The converter emitted the object in the target model; imported DAX measures and calculated columns have a translated SQL alternative. |
| `source_dialect` | An imported DAX measure or calculated column retains DAX only, either because translation was disabled or because it was refused. |
| `vendor_metadata` | The complete source object is only available in the Power BI extension. |
| `placeholder` | The converter emitted an annotated `BLANK()` expression, or a generated Direct Lake source uses placeholder ids. |
| `dropped` | The converter omitted the source object or vendor extension. |

Entries may also contain target names, a reason code, metadata property names, or
dropped property names. For a metric inside a Snowflake extension, `source_path`
points to the extension and `payload_path` points into its decoded JSON payload.
A completed conversion sets `completed: true`. The report is written in quiet mode and when strict mode returns nonzero. If
conversion aborts, it includes `completed: false`, the `error`, and any entries
recorded before the error. This also replaces a report from an earlier successful
run when an unexpected conversion error or an interrupt aborts the current run
(provided the report path remains safe and writable). The empty JSON Pointer `""`
identifies a flat root model, including its shared generated Direct Lake source.
For wrapped Ossie 0.1.1 inputs, pointers include `/semantic_model/0` and retain
original `custom_extensions` paths. Keys point to `primary_key` or the relevant
`unique_keys` entry and include `columns`.

The report must be separate from all conversion inputs and outputs, including
source-binding files and project artifacts (also through symlinks or hard links).
With `--pbip`, keep the report outside the output folder. Unsafe report paths are
rejected before conversion writes any files.

| Reason code | Meaning |
| --- | --- |
| `invalid_column`, `invalid_field`, `invalid_measure`, `invalid_metric`, `invalid_relationship` | The source object is malformed or missing its name. |
| `missing_expression` | A metric has no expression. |
| `unsupported_expression` | The expression could not be represented; an annotated placeholder was emitted. |
| `dax_translation_disabled` | DAX translation was not requested. |
| `dax_translation_refused` | Translation was requested but was unsafe; `detail` contains the translator's refusal reason. |
| `excluded_table` | The source table is excluded from portable datasets. |
| `row_number_column` | The storage-engine column is retained only as vendor metadata. |
| `inactive_relationship`, `duplicate_relationship`, `unsupported_cardinality` | The relationship remains vendor metadata on import. |
| `missing_endpoint`, `unsupported_column_pairs` | Relationship endpoints are missing or unsupported. |
| `missing_home_table` | A dataset-scoped metric's declaring dataset has no exported table. |
| `unsupported_vendor` | A foreign vendor extension is omitted. |
| `unsupported_composite_key` | Power BI cannot mark the composite key on the table. |
| `missing_source_ids` | A shared generated Direct Lake source uses placeholder ids; `missing_ids` identifies them. |

DAX metric and calculated-column field entries include `source_dialect` and `target_dialect`.
Unsupported model and dataset properties appear on their entries as `metadata_properties` on import
or `dropped_properties` on export.

Two error-reporting changes apply even without `--report`: conversion failures,
including failed output writes, produce an `Error: ...` diagnostic and exit 1.

## Mapping

| Power BI (TMSL) | Apache Ossie |
|-----------------|--------------|
| `name` / `model.description` | `name` / `description` |
| `model.tables[]` | `datasets[]` |
| table partition source (`entity`, `m`, `query`, `calculated`) | `dataset.source` |
| `table.columns[]` | `dataset.fields[]` |
| `column.name` (the column declaration in TMDL) | field `name` |
| `column.sourceColumn` | field `expression.sql` (portable source-column reference) |
| calculated `column.expression` | field `expression` (`DAX` dialect) |
| `column.dataType` | field `datatype` |
| `dateTime` column with `UnderlyingDateTimeDataType: Date` / `Time` annotation | field `datatype: Date` / `Time` |
| `column.isKey` / `column.isUnique` | `primary_key` / `unique_keys` |
| temporal `dataType` or `dataCategory: Time` | `field.dimension.is_time` |
| `column.isHidden` / `measure.isHidden` | `extended_metadata.hidden` on the field, or on the metric (model-level `metrics[]` or dataset-scoped `datasets[].metrics`). Boolean. Omitted when the TMSL property is absent. The schema name is `hidden`, not `Hidden`. |
| `column.displayFolder` / `measure.displayFolder` | `extended_metadata.group_labels` on the field or metric. `;` separates folders into distinct labels. A `\` stays inside one label, because group labels are not a hierarchy. Joining the labels with `;` restores the folder string. |
| `column.summarizeBy` | field `extended_metadata.default_aggregation` only (not metrics): `sum`, `average`→`avg`, `min`, `max`, `count`, `distinctCount`→`count_distinct`, `none`→`none`. `default` and unknown values are omitted, with a warning, and kept in the stash. On export, `median`, `stddev`, and `variance` have no `summarizeBy` and are omitted with a warning. |
| column annotation `default_time_granularity` | field `extended_metadata.default_time_granularity`: `day`, `week`, `month`, `quarter`, `year`, `auto`. Written only when present, as `annotation default_time_granularity = month`. A value outside the enum stays in the stash and is reported. |
| measure annotation `desired_direction` | metric `extended_metadata.desired_direction` (model-level `metrics[]` or dataset-scoped `datasets[].metrics`): `higher_is_better`, `lower_is_better`, `neutral`. Written only when present. A value outside the enum stays in the stash and is reported. |
| `table.measures[]` | With `--translate-dax`, a measure whose translation reads only fields of its own table, and aggregates at least one of them, becomes a metric of that dataset (`datasets[].metrics`, fields by single-part name), so targets that carry a dataset's metrics with it, such as a Databricks metric view, receive it. A metric's expression must be an aggregate over the dataset (`relational_semantics.md` 5.1), so a measure that aggregates no field of its table stays in model-root `metrics[]`: a constant such as `Target = 1000000`, and a constant under a filter on its table such as `East Target = CALCULATE(1000000, KEEPFILTERS(Sales[Region] = "East"))`. The columns of a filter condition do not count as fields the measure reads. A translated measure that reads another table, sits on a measure-only table, is named like a field of its table, or reads a field whose name needs quotes in the aggregate or in a filter condition (a reserved word such as `Order`, `Current_Date`, `Null`, compared case-insensitively, or a name with spaces) stays in model-root `metrics[]`, with its `OSSIE_SQL_2026` expression beside the DAX. Such a field is written qualified and quoted there (`Sales."Order"`). A measure that is not translated stays in model-root `metrics[]` with its DAX only (`DAX` dialect). Export places each dataset-scoped metric on its declaring table and resolves unqualified SQL names there. Measure names are unique model-wide in Power BI; export renames collisions `_2`, `_3`, … |
| `model.relationships[]` | `relationships[]` |
| `fromCardinality: one` + `toCardinality: one` | `relationships[].cardinality: OneToOne` (other pairs stay in the stash) |
| everything else | `nonportable_extensions` (vendor `POWER_BI`, object-valued `data`) |

For example, a TMDL `column CountryAColumnNameAlias` with
`sourceColumn: Country` maps to:

```yaml
- name: CountryAColumnNameAlias
  expression:
    sql: Country
```

The field name is the semantic-model column name; `expression.sql` is the
source-column reference. SQL identifiers with spaces, special characters, or
reserved words are double-quoted, for example `sql: '"Sale Price"'` or `sql: '"select"'`.
A reserved word is one `OssieExpression.g4` cannot use as an identifier, or a
SQLite keyword that cannot stand bare as a column or table name (`select`,
`index`, `null`, `current_date`). A word the grammar lists as non-reserved and
that SQLite accepts, such as `row`, stays bare.

## Design rule: expressions are never rewritten

Power BI evaluates DAX. Apache Ossie field expressions are usually SQL. The two languages
do not share an evaluation model — DAX aggregates resolve against a filter context that
has no SQL equivalent — so this converter only translates a narrow set of unambiguous
expressions and retains their original dialect and text in annotations.

Concretely:

- A Power BI measure becomes a metric with a `DAX` dialect expression, not a SQL one.
  With the opt-in `--translate-dax`, a measure or calculated column whose translation is
  exact also gets the portable `sql` (`OSSIE_SQL_2026`), with the DAX kept beside it as a
  `nonportable_dialects` entry (see below).
- On export, a metric becomes a measure from `DAX` or a supported SQL-to-DAX
  translation. Untranslatable SQL gets a warning and an annotated `BLANK()` measure.
- A field expression becomes a TMSL `sourceColumn` only when it is a single column
  reference — either a bare identifier or a single quoted identifier (double-quoted
  in `ANSI_SQL`, `OSSIE_SQL_2026`, or `SNOWFLAKE`, or backtick-quoted in `DATABRICKS`
  or `BIGQUERY`), which exports with its exact unquoted spelling. On import,
  `sourceColumn` is written only to `expression.sql`, with SQL double quotes when needed.
  The field `name` still comes from the model's column name, even when it differs from
  `sourceColumn`. Export still supports older imports with a stashed `sourceColumn`.
  SQL concatenation can become a calculated
  column; other computed SQL is reported and emitted as an annotated `BLANK()` column.

The reason is that a partial rewrite fails silently. An unrecognized function passed
through unchanged, a `CAST` quietly dropped, or an aggregate distributed across a join
all produce a model that loads and returns a number — just the wrong number. Unsupported
translations therefore produce warnings and `BLANK()` placeholders, not guessed formulas.

For expressions outside the supported subset, author the intended result into the `DAX`
dialect before exporting.

## Losslessness

Nothing is discarded silently. The converter follows the two rules in
[the repository `README.md`](../README.md):

1. **Preserve.** Every TMSL property the Apache Ossie mapping does not consume —
   annotations, partitions, hierarchies, roles, perspectives, cultures, query groups,
   format strings, KPIs, cross-filter behaviour, relationship
   cardinalities, `rowNumber` columns — is stored in a versioned object in a
   `POWER_BI` `nonportable_extensions` entry, alongside excluded tables, measures without
   expressions, and skipped relationships. This is a deny-list, not an allow-list: a
   TMSL property this converter has never heard of is preserved too, rather than
   silently dropped. `isHidden`, `displayFolder`, and a `summarizeBy` Ossie can
   represent are the exception: they are written only to `extended_metadata`, not
   duplicated in the stash. `summarizeBy` `default` or an unknown value stays in the
   stash, because omitting `default_aggregation` means "no preference" and must not
   be confused with `none`. A `default_time_granularity` or `desired_direction`
   annotation is lifted the same way when its value is in the schema enum; any
   other value stays in the stash and is reported. On export, `extended_metadata`
   wins over a stashed copy of the same property and those two keys are written
   back as annotations. The export direction replays it all, so a `model.bim` converted to
   Apache Ossie and back is the same model, including explicitly serialized default
   values such as active relationships and false column key flags, and the original
   whitespace in DAX expressions. An authored Apache Ossie metric takes precedence over
   a preserved measure with the same final table and name.

2. **Report.** Anything that genuinely cannot be represented raises a `UserWarning`
   naming the object and the reason. Callers who need a hard guarantee can escalate:

   ```python
   import warnings

   with warnings.catch_warnings():
       warnings.simplefilter("error")
       ossie_yaml = convert_semantic_model_to_ossie(bim)  # raises if anything is lost
   ```

A model that uses no Power BI-specific features converts to clean, vendor-neutral Apache
Ossie with no `nonportable_extensions` at all.

## Data type notes

TMSL's `dataType` vocabulary is the Tabular Object Model `DataType` enum. It has **no**
date-only, time-only or timezone-aware member: every temporal value is stored as
`dateTime`.

| TMSL | Apache Ossie | Note |
|------|--------------|------|
| `string` | `String` | |
| `int64` | `Integer` | 64-bit in the model, but report visuals are only exact to 2^53 − 1 |
| `decimal` | `Decimal` | "Fixed Decimal Number": exact, 19 digits, 4 after the point; narrowed, and reported unless the column was imported from Power BI |
| `double` | `Float` | "Decimal Number": 64-bit floating point, approximate |
| `boolean` | `Boolean` | |
| `dateTime` | `DateTime`, `Date`, or `Time` | Desktop's `UnderlyingDateTimeDataType` annotation takes precedence; otherwise a date-only format maps to `Date` |
| `binary`, `variant` | `Opaque` | no portable equivalent; reported |
| `automatic`, `unknown` | *(omitted)* | the engine has not resolved a type |

Consequences worth knowing:

- **Date-only formatting is the fallback.** An unannotated `dateTime` column formatted
  with only date tokens is imported as `Date`; an exported `Date` field gets a date-only
  format string if none was preserved. A preserved date-only format is dropped when
  the exported type is `DateTime` or `DateTimeTz` and no annotation still overrides it,
  so the next import does not infer `Date` again.
  Quoted literals and backslash escapes are stripped
  before tokens are detected, so the `h` in `"month" mmm yyyy` is display text, not an hour token. Note
  also that in these VBA-style format strings `m` means *month* unless it directly
  follows an hour token, which is why minutes are written `n`.
- **`Time` round-trips as a logical type.** Export writes a `dateTime` column with the
  `UnderlyingDateTimeDataType` annotation set to `Time`. The converter still warns when
  exporting an authored `Time` field because Power BI stores it with a date part. A
  time-only display format alone does not change an unannotated `DateTime` into `Time`.
- **`DateTimeTz` does not survive export.** It maps to `dateTime` and loses the UTC
  offset; the converter reports this.
- **`Decimal` does not survive export beyond 4 decimal places.** Power BI's "Fixed
  Decimal Number" is exact to 19 digits with exactly 4 after the point, while an Apache
  Ossie `Decimal` leaves precision and scale unspecified, so the converter cannot prove a
  column fits. The export is reported. A column that was itself imported from Power BI
  already fits, and the import stashes its TMSL type, so that round trip stays silent.
- **`double` is not `Decimal`.** Mapping Power BI's approximate "Decimal Number" onto an
  exact decimal type would overstate its precision.
- Values outside years 1900–9999 are outside the Power BI `dateTime` range, and time is
  stored at 1/300 second (about 3.33 ms) granularity.

## Constructs with no equivalent

These are reported rather than approximated, in either direction:

| Construct | Why |
|-----------|-----|
| Inactive relationships | Apache Ossie has no inactive-join concept; keeping one would misrepresent the join graph |
| Many-to-many relationships | Apache Ossie relationships are many-to-one, one-to-many or one-to-one |
| Composite relationships | A TMSL relationship joins exactly one column pair |
| Composite primary/unique keys | TMSL marks a single key column per table |
| `Opaque` fields | Power BI has no untyped data type |
| Other vendors' `nonportable_extensions` | not interpretable by Power BI |

On import, private tables, calculation groups, auto-generated date tables
(`LocalDateTable_*`, `DateTableTemplate_*`) and `rowNumber` columns are left out of the
vendor-neutral model — they are Power BI implementation details — but preserved in the
stash so export restores them. One-to-many relationships are flipped so the many side is
`from`, and the original orientation and cardinalities are recorded. Import also writes
portable `cardinality: OneToOne` for TMSL one-to-one relationships; many-to-one and the
flipped one-to-many shape omit the field (Ossie's ManyToOne default). Export honors an
explicit Ossie `cardinality` over stashed `fromCardinality`/`toCardinality`, and reverses
directional values when it restores a historically flipped orientation. A current stash
that already means the same pair is replayed as written, so an unedited round trip keeps
the source spelling and omitted defaults.

### Relationship cardinality

| Ossie `cardinality` | TMSL `fromCardinality` / `toCardinality` |
|---------------------|------------------------------------------|
| `ManyToOne` | `many` / `one` |
| `OneToMany` | `one` / `many` |
| `OneToOne` | `one` / `one`, with `crossFilteringBehavior: bothDirections` unless the stash sets one (Power BI one-to-one relationships always filter both ways) |
| *(absent)* | restored from stash when current; otherwise TMSL's many-to-one default |

Invalid portable values are reported and the relationship falls back to stash behaviour.

A data type with no portable equivalent (`binary`, `variant`, `automatic`, `unknown`) is
also kept in the stash, so the export restores the original TMSL type rather than
guessing one from the portable model.

On export, a dataset whose Power BI partition was not preserved gets a Direct Lake
partition for a table source, or an import partition for a query source. Direct Lake
connection details come from the optional `source` argument.

### Preserved, but not modelled

These Power BI constructs survive a round trip in the stash, so nothing is lost when the
destination is Power BI again. But Apache Ossie has no way to express them, so they are
invisible to any other consumer of the document — and each one is reported on import.

| Level | Construct |
| --- | --- |
| Model | row-level security roles, perspectives, translations/cultures, shared Power Query expressions and parameters, data sources, query groups |
| Table | hierarchies, calculation groups, incremental refresh policies, detail rows definitions |
| Column | date table variations, sort-by-column |
| Measure | KPIs, detail rows definitions |

`isHidden`, `displayFolder`, a `summarizeBy` that Ossie can represent, and the
`default_time_granularity` and `desired_direction` annotations are mapped to
`extended_metadata` (see [Mapping](#mapping)) and are not reported when they map. A value
Ossie cannot represent stays in the stash and is reported. Other purely presentational
properties, such as `formatString`, are preserved in the stash and not reported: a warning
on every cosmetic property would bury the ones that matter.

In the other direction, Apache Ossie's `ai_context` is stored in an `OssieAIContext`
annotation. On import, a JSON object in this annotation becomes structured `ai_context`
only when its known properties have the types required by the Ossie schema; other text,
including JSON arrays, remains a string. A `label` has no TMSL equivalent and is reported
as dropped.

### SQL metric expressions

Power BI evaluates a measure *only* as DAX, so an Apache Ossie metric written in SQL
has to be translated. The converter translates a deliberately narrow, unambiguous set:
a single aggregate over one unqualified column, plus `COUNT(*)`.

| Apache Ossie (SQL) | Power BI (DAX) |
| :---- | :---- |
| `SUM(x)` / `MIN(x)` / `MAX(x)` | `SUM('T'[X])` and so on |
| `COUNT(x)` | `COUNTA('T'[X])` |
| `AVG(x)` | `AVERAGE('T'[X])` |
| `COUNT(DISTINCT x)` | `DISTINCTCOUNTNOBLANK('T'[X])` |
| `COUNT(*)` | `COUNTROWS('T')` |
| `STDDEV(x)` / `STDDEV_SAMP(x)` | `STDEV.S('T'[X])` |
| `STDDEV_POP(x)` | `STDEV.P('T'[X])` |
| `VARIANCE(x)` / `VAR_SAMP(x)` | `VAR.S('T'[X])` |
| `VAR_POP(x)` | `VAR.P('T'[X])` |
| `MEDIAN(x)` | `MEDIAN('T'[X])` |

Two of these are not the same-named DAX function, because DAX treats BLANK differently
from SQL's NULL. SQL `COUNT(x)` counts non-NULL values of any type, but DAX `COUNT`
documents `TRUE`/`FALSE` columns as unsupported, so `COUNTA` is the faithful
equivalent. SQL `COUNT(DISTINCT x)` excludes NULL, but DAX `DISTINCTCOUNT` counts BLANK
as a distinct value and so is off by one on any nullable column;
`DISTINCTCOUNTNOBLANK` is the equivalent. Both match the mapping table in
`core-spec/expression_language.md`.

Two further differences are deliberately left in place, because both fail visibly
rather than returning a quietly wrong number. SQL `COUNT` returns 0 over an empty set
where DAX returns BLANK -- coercing to 0 would defeat Power BI's convention of hiding
empty rows in a visual. And the DAX deviation and variance functions raise an error
when fewer than two non-blank rows remain, where SQL yields NULL or 0.

`ANSI_SQL`, `OSSIE_SQL_2026`, `SNOWFLAKE`, `DATABRICKS` and `BIGQUERY` expressions are
parsed; `MDX`, `TABLEAU` and `MAQL` are not SQL and are not attempted.
For multi-dialect expressions, export prefers `DAX`, then the portable `sql` form (read
as `OSSIE_SQL_2026`), then an `ANSI_SQL` entry, then another readable SQL dialect. An
`OSSIE_SQL_2026` entry in `nonportable_dialects` is opaque (apache/ossie#868) and is never
read: a field or metric whose only expression is one is exported as a placeholder with the
text kept in annotations. The `sql` form ranks above the `nonportable_dialects` entries because
the spec makes it the primary form, so a stale `ANSI_SQL` copy next to an edited `sql`
is not exported. It does not try another
dialect after a selected expression fails translation: the failure is reported
and the original expression is retained in annotations rather than assuming
independently authored alternatives are equivalent.

Note that DAX has no bare column reference, so a translation is only possible when the
column resolves to exactly one field in exactly one dataset. A name that appears in two
datasets is treated as untranslatable rather than guessed at.

### What is not translated

Everything outside the supported translator shapes is **reported and emitted as
`BLANK()`**, not approximated: for example, `SUM(a + b)`, `CASE`, and window and
filtered aggregates. Division of supported aggregates and qualified references to
modelled fields can translate when their source columns resolve unambiguously.

A calculated *field* whose expression is not already DAX is only translated for
unambiguous string concatenation. Other expressions become annotated `BLANK()`
columns. These placeholders are **not correct computed values**: review converter
warnings and supply a DAX expression before using the exported model for analysis.

### DAX measures and calculated columns (opt-in `--translate-dax`)

By default an imported measure keeps only its DAX. With `--translate-dax`, the import
also translates a measure to `OSSIE_SQL_2026` when the translation is exact. The
translation is written to the expression's top-level `sql`, the only place where the
specification defines expression semantics, and the original DAX stays as a
`nonportable_dialects` entry, so nothing is lost and Power BI export still uses the DAX.
A measure that cannot be translated exactly stays DAX only, with a warning that names the
reason.

Dataset and field names that contain spaces or otherwise need quoting are quoted
separately, for example `SUM('Fact Sales'[Gross Sales])` becomes
`SUM("Fact Sales"."Gross Sales")`. A calculated column's source column is quoted the same way:
`[Net Amount] * 2` over a column whose source name is `Net Amount` becomes `"Net Amount" * 2`.

Translated: `SUM`, `AVERAGE`, `MIN`, `MAX`, `COUNTA` and `DISTINCTCOUNTNOBLANK` over one
`Table[Column]`; `COUNT` over a typed, non-boolean column; `DISTINCTCOUNT` (BLANK counts as
one more distinct value, so 1 is added when the column holds a NULL); `MEDIAN`,
`PERCENTILE.INC` with a literal k, `STDEV.S` / `VAR.S` over a numeric column, and `AVERAGEA`
over a numeric or TRUE/FALSE column (Power BI ignores a blank in both: 2 for a number column
[1, blank, 3], and 1/3 for a Logical column [TRUE, blank, FALSE, FALSE], checked 2026-12-18; the
boolean form has no ELSE branch, so a blank is skipped); `MINA` and `MAXA` over a numeric or TRUE/FALSE column (DAX counts TRUE as 1 and
FALSE as 0; `MINA` and `MAXA` skip blanks and are BLANK where no value is usable, as Power BI showed on
2026-12-18 (the reference's "returns 0" remark for an empty column did not match);
a text or date column is refused for all three, since DAX counts other text as 0 and reads text by
its value; `STDEV.P`
and `VAR.P` are refused: DAX raises an error below two non-blank rows, where SQL's population
forms return 0 for one row; see [STDEV.P](https://learn.microsoft.com/en-us/dax/stdev-p-function-dax)
and [VAR.P](https://learn.microsoft.com/en-us/dax/var-p-function-dax)); the X-iterators `SUMX`,
`AVERAGEX`, `MINX`, `MAXX`, `COUNTX`, `MEDIANX`, `PERCENTILEX.INC`, `STDEVX.S` and `VARX.S` over
a table named directly, whose row expression reads only that table's columns
(`SUMX('Sales', 'Sales'[Qty] * 'Sales'[Price])` -> `SUM(Sales.Qty * Sales.Price)`; `STDEVX.P`
and `VARX.P` are refused for the same reason, see [STDEVX.P](https://learn.microsoft.com/en-us/dax/stdevx-p-function-dax)
and [VARX.P](https://learn.microsoft.com/en-us/dax/varx-p-function-dax)); `PERCENTILE.INC` and
`PERCENTILEX.INC` with a literal k above 0 and at most 1 (k = 0 is refused: the DAX reference
gives both the smallest value and an error for it, and the result is not verified); filtered
aggregates, where the filter only narrows the
context: `CALCULATE(e, KEEPFILTERS(condition))`, `CALCULATE(e, FILTER('T', condition))` and
the X-iterators over `FILTER('T', condition)` restrict every aggregate in `e` to the rows the
condition keeps (`CALCULATE(SUM('Sales'[Qty]), KEEPFILTERS('Sales'[Region] = "EU"))` ->
`SUM(Sales.Qty) FILTER (WHERE COALESCE(Sales.Region, '') ILIKE 'EU')`), with the condition
on the aggregated table's own columns; `DIVIDE(a, b)`; `+`, `-` and `*` between them (with DAX's BLANK rules:
`BLANK + 5` is 5, `BLANK + BLANK` is BLANK); `/` by a non-zero literal; references to
other measures; `VAR` / `RETURN`; and logic: `IF`, `SWITCH(TRUE, ...)`, `COALESCE`,
`BLANK()`, `ISBLANK`, `TRUE` / `FALSE`, `AND` / `OR` / `NOT`, and comparisons (DAX
compares a BLANK number as 0, so `BLANK = 0` is TRUE; strict `==` does not). A boolean that
may be BLANK reads as FALSE in comparisons, `NOT`, `AND` / `OR` and conditions, as checked in
Power BI: `Sales[Flag] = TRUE()` is `COALESCE(Sales.Flag, FALSE) = TRUE`, and a bare `Sales[Flag]` in
`FILTER` is `COALESCE(Sales.Flag, FALSE)`. A boolean is compared with `=` and `<>` only, and
only with TRUE, FALSE, `BLANK()` or another boolean; `<`, `>` and a comparison with a number
stay DAX; and math
functions (`ABS`, `SQRT`, `POWER`, `LOG`, `INT`, `TRUNC`, `ROUND`, `MOD`, `QUOTIENT`,
trigonometry, ...) when their argument can never be BLANK, for example `ABS(COALESCE([Sales], 0))`,
since what they return for BLANK is not documented (`EVEN` and `ODD` are the exceptions, below).
Their domains are checked as well: `SQRT` and `SQRTPI` need an argument known not to be negative
(DAX returns an error for a negative number),
`LN`, `LOG` and `LOG10` a positive one, and `POWER` a positive base or a positive whole-number
exponent, because DAX documents no result for a negative base with a fractional exponent.
"Known" means the sign follows from the expression: a literal, `ABS(...)`, or a variable bound
to one. So `SQRT(-4)`, `SQRT(SUM('Sales'[Amount]))` and `LN(0)` stay DAX, while `SQRT(ABS(...))`
and `LN(2)` translate. The text functions `LEFT`, `RIGHT`,
`MID`, `LEN`, `UPPER` and `LOWER`, again only for values that can never be BLANK: a
literal, `COALESCE(x, "")`, or, in a calculated column, a column the model declares
`isNullable: false` (`UPPER(COALESCE(MAX('Customer'[Country]), ""))`). `&` and
`CONCATENATE` translate over text that may be BLANK: DAX reads a BLANK operand as `""`
(`BLANK() & "x"` is `"x"`), and the result is BLANK only when every operand is
(`BLANK() & BLANK()` is BLANK, not `""`), so a nullable operand is wrapped in
`COALESCE(x, '')` and the result is guarded only when every operand may be BLANK. Numbers
and dates stay refused, because DAX converts them to text by locale.
Arithmetic takes only numbers. A comparison takes numbers, booleans (see above), or, for `=` and `<>`
only, text against a text literal: `IF(MAX('Customer'[Country]) = "DE", 1, 0)` is translated
outside filters too, as `COALESCE(MAX(Customer.Country), '') ILIKE 'DE'`, case-insensitively as
DAX compares text. `<`, `>` and comparisons of two text values stay DAX. `SUM`, `AVERAGE`, `MIN` and
`MAX` count as numbers when their column's `datatype` is numeric, so
`MAX('Sales'[ShipDate]) > MAX('Sales'[OrderDate])` (dates) or a column without a datatype
stays DAX. `ROUND(x, d)` is translated as is, since DAX and the spec both round ties half
away from zero, for a literal `d` of at least 0 (the spec defines `d` as decimal places;
DAX also accepts a negative `d`). `ROUNDUP(x, d)` is translated for a fixed decimal `x` (a `decimal` column) and a literal `d` from 0 to 4, as `TRUNC(x, d)` moved one step of `10 ** -d` away from zero when `x` is above it (positive `x`) or below it (negative `x`): `ROUNDUP([Price], 2)` -> `CASE WHEN price > TRUNC(price, 2) THEN TRUNC(price, 2) + CAST(0.01 AS DECIMAL(38, 2)) WHEN price < TRUNC(price, 2) THEN TRUNC(price, 2) - CAST(0.01 AS DECIMAL(38, 2)) ELSE TRUNC(price, 2) END`. Nothing is scaled, so the operand's scale does not limit the result: a `DECIMAL(18, 5)` value of 1.00001 rounds up to 1.01 at two places. A whole number or a double is refused, since the reference does not settle how DAX rounds a double.
`SUBSTITUTE` and `EXACT` are not translated:
both are case-sensitive in DAX, and whether `REPLACE` or a text comparison is depends on
the engine's collation, which the spec does not fix.

More numeric functions: `EVEN` rounds away from zero to the nearest even integer, as DAX
documents, as `2 * SIGN(x) * CEIL(CAST(ABS(x) AS DOUBLE) / 2)`; the division is forced to be
true division, as for `MOD`, so an engine that truncates integer division does not give
`EVEN(3)` = 2. Power BI gives `EVEN(BLANK())` = BLANK, so a nullable argument is translated as
it is: the formula maps NULL to NULL, and the result is nullable. `ODD(x)` rounds away from zero
to the nearest odd integer, as DAX documents:
`(CASE WHEN MOD(c, 2) = 1 THEN c ELSE c + 1 END) * CASE WHEN x < 0 THEN -1 ELSE 1 END` with
`c = CEIL(ABS(x))`, so `ODD(0)` is 1 and `ODD(-0.4)` is -1. Power BI gives `ODD(BLANK())` = 1,
since BLANK counts as 0, so a nullable argument is wrapped in `COALESCE(x, 0)` and translated. The
arithmetic is exact for every double below 2^53 in magnitude (CEIL, MOD and the `+ 1` are exact
there), and the Power BI values are tested on SQLite and DuckDB. Above 2^53 a double cannot hold
the odd integer, and integers and decimals are not tested beyond the Power BI values, so the
translation makes no claim there. `ISO.CEILING(x)` with the default significance, or a
significance of 1, is `CEIL(x)`, which rounds toward positive infinity for negative values too, as the reference
gives for ISO.CEILING; with another significance it is refused, because rounding to a
multiple divides and multiplies and is not exact in floating point. `SQRTPI(x)` is `SQRT(x * PI())`,
with the same domain check as `SQRT`. `COUNTAX(table, expression)` over a
table named directly is `COUNT` of the expression, which counts every non-blank result,
TRUE and FALSE included, as `COUNTA` does. An empty table gives 0 where DAX gives BLANK, the
convention `COUNTX` already follows. Under a filter `COUNTAX` is refused, as `COUNTX` is: over no
matching row SQL counts 0 where DAX returns BLANK.

`MOD` and `QUOTIENT` are translated only for a nonzero literal divisor, signed or not: DAX
raises an error for a zero divisor, where SQL engines return NULL, so `MOD(x, 3)`
translates and `MOD(x, [Col])` or `MOD(5, 0)` is refused with that reason.

Refused, each with its reason: `ATAN2` (it has no page in the DAX function reference), the hyperbolic functions (the spec
has none, and the exponential form overflows and cancels), `COT`, `COTH`, `ACOT`, `ACOTH`
(a division by a function that is zero), `GCD`, `LCM` and `FACT` (they need a loop or a
product, which the spec does not have), `MROUND` (rounds to a multiple, where the spec's
`ROUND` is to decimal places), `CURRENCY` (rounds to the four decimal places of the
Currency type; see the fixed-decimal note below), `CONVERT` (a type conversion, which the
translator does not translate), `GEOMEAN` and `GEOMEANX` (undefined for zero and negative
values), `APPROXIMATEDISTINCTCOUNT` (estimates that differ by engine),
`YEARFRAC`, and the financial functions (`PMT`, `FV`, `PV`, `NPER`, `IPMT`, `PPMT`, `RRI`,
`ISPMT`, `SLN`, `SYD`, `DOLLARDE`, `DOLLARFR`, `EFFECT`, `NOMINAL`, `TBILLEQ`, `TBILLPRICE`,
`TBILLYIELD`, `PDURATION`, `CUMIPMT`, `CUMPRINC`), which the spec does not have: DAX raises
an error on arguments outside each one's domain, and some also follow payment timing,
cash-flow sign or 360-day conventions.

Long-tail functions that stay DAX, each with its reason: `LTRIM` and `RTRIM` (the DAX function
reference has no page for them, so their behaviour cannot be checked); `REPLACE` (DAX replaces
by position and count, the spec by string); `CONTAINSSTRINGEXACT` (case-sensitive in DAX, and
the spec's `CONTAINS` leaves the case of its match to the engine's collation); `DATEVALUE` and
`TIMEVALUE` (parsed under the model's locale); `TIME` (rolls its parts over and returns a DAX
datetime); `TODAY`, `NOW`, `UTCTODAY` and `UTCNOW` (a time zone the spec does not define);
`SELECTEDVALUE`, `FIRSTDATE` and `LASTDATE` (they read the filter context, or are
time-intelligence functions); `RELATED` (it reaches a field through a relationship, which the
spec does not define yet, as a column of another table needs it); and
`PATHCONTAINS`, `PATHITEM`, `PATHITEMREVERSE` and `PATHLENGTH` (they read a parent-child path
encoding the spec does not define).

Information functions: `ISEVEN` and `ISODD` test the parity of the number truncated toward
zero, which is what DAX does with a non-integer (`MOD(TRUNC(x, 0), 2)`), for a value that
cannot be BLANK. The type tests `ISNUMBER` (`ISNUMERIC`), `ISTEXT` (`ISSTRING`), `ISNONTEXT`
and `ISLOGICAL` (`ISBOOLEAN`) answer from the argument's type. Their BLANK answers come from the
DAX reference: `ISTEXT` is FALSE and `ISNONTEXT` is TRUE for BLANK, and `ISNUMBER` and
`ISLOGICAL` are FALSE for any value that is not of their type, so a nullable column of the
right type is translated (`ISTEXT([Name])` -> `name IS NOT NULL`). A test whose answer the
reference does not settle is refused: a date for `ISNUMBER`, a column whose type the model
does not give, `ISERROR` (OSSIE_SQL_2026 has no error values), and the number subtype tests
`ISCURRENCY`, `ISDECIMAL`, `ISDOUBLE`, `ISINT64` and `ISINTEGER`, and `ISDATETIME`.

**Fixed-decimal rounding is not reproduced.** A Power BI `decimal` column ("Fixed Decimal
Number") has four decimal places, and DAX rounds some arithmetic on it to four places: a
fixed decimal times a non-whole number (`[Price] * 1.2`), and a fixed decimal divided by a
number (`[Price] / 3`). The translated SQL does not round. So a translated measure such as
`SUM('Sales'[Price]) * 1.2`, which becomes `SUM(Sales.Price) * 1.2`, can differ from the DAX
result from the fifth decimal place on: by at most 0.00005 per rounded operation, and a
chain of such operations can add up. For example, a price of 10.0001 times 1.2 is 12.00012
in SQL and 12.0001 in DAX.

The converter does not warn about these measures and does not add `ROUND`. A measure
declares no type, so the converter does not know that an aggregate over a `decimal` column
is a fixed decimal; the difference is documented here instead. Calculated columns are
stricter: a `decimal` column whose expression would need this rounding stays DAX (see
below). Multiplying a fixed decimal by a whole number, and multiplying two fixed decimals,
are not rounded to four places by DAX, so they agree with the SQL. `DIVIDE` is translated to
the same SQL as `/`; whether DAX rounds its result the same way is not verified.

Every other DAX function is refused with a reason, most of them from a per-function
registry, for example:

```
[table 'Sales' measure 'YTD'] DAX measure kept as-is; not translated to OSSIE_SQL_2026
(TOTALYTD needs window measures (time intelligence), which the Apache Ossie
specification does not define yet)
```

The same rules apply to a calculated column, which DAX evaluates once per row of its own
table. A column reference becomes the referenced column's *source column*, because the
spec's field expressions refer to source columns, not to other fields; a referenced
calculated column is expanded inline. A source column name that needs quotes is quoted as a
measure's field is (`"Net Amount"`, `"Net ""Amount"""`); only an empty name, or one with a NUL
character that SQL text cannot carry, is refused. A calculated column stores its value
converted to its declared `dataType`, so a column whose expression is of another kind than that
type
(a number in a column declared as text) stays DAX. A calculated column declared `int64`
holds a whole number and one declared `decimal` a fixed decimal, so it is translated
only when its expression is one already by DAX's own typing, and no conversion is
needed: integer literals, `int64` columns, `LEN` and the date parts are whole numbers,
`decimal` columns are fixed decimals, `+`, `-` and `*` of whole numbers give a whole
number, and `+` and `-` of fixed decimals and whole numbers, and `*` of a fixed decimal
and a whole number, give a fixed decimal (a whole number also fits a `decimal` column).
Any other number there (`/`, `DIVIDE`, a math function, a literal with a decimal point,
a `double` column) stays DAX, because DAX would round or truncate it. `double`, `string`
and `boolean` columns are translated as before, and `automatic` or `unknown` declare
nothing. An aggregate (which in a calculated
column ranges over the whole table), a measure, a column of another table (`RELATED`),
and `TRIM`, `SUBSTITUTE`, `EXACT`, `VALUE`, `FIND`, `SEARCH` and `CONTAINSSTRING` are
refused with a reason.

Text is compared as DAX compares it: without regard to case, and a BLANK as the empty
string, so `'Sales'[Region] = "EU"` becomes `COALESCE(Sales.Region, '') ILIKE 'EU'` (only
`=` and `<>` against a literal; a literal holding `%`, `_` or a backslash is refused, since
ILIKE reads them as wildcards). Equivalences of a particular collation beyond case are not
reproduced. A plain `CALCULATE` filter (`CALCULATE(e, 'Sales'[Region] = "EU")`) is refused:
it replaces the outer filter on its column rather than narrowing it, which a per-row condition
cannot express. So are `ALL` and `REMOVEFILTERS` (they remove filters), a filter on another
table than the aggregate's (it would follow relationships), counts under a filter (over no
matching row SQL counts 0 and DAX returns BLANK), and `CALCULATE` in a row context (context
transition). A `VAR` defined outside a `CALCULATE` keeps its unfiltered value, as in DAX.

Date functions, in measures and calculated columns, again only for a date that can never
be BLANK (DAX reads BLANK as 30 December 1899, SQL gives NULL): `YEAR`, `QUARTER`,
`MONTH` and `DAY` of a date or datetime, `HOUR`, `MINUTE` and `SECOND` of a datetime
(a `dateTime` column uses the same precedence as import: the
`UnderlyingDateTimeDataType` annotation wins, and otherwise a date-only format string
is a date; an annotated `Time` column keeps these functions as DAX),
`DATE(y, m, d)` with literals for a valid date from 1900 on (-> `DATE 'YYYY-MM-DD'`),
`EDATE(date, n)` -> `DATEADD(month, n, date)` for a date, and `EOMONTH(date, n)` -> the
day before the first of the month `n + 1` months on. `DATEDIFF(date1, date2, interval)`
-> `DATEDIFF(part, date1, date2)`: both count the boundaries of the part crossed
(apache/ossie#816). Both values must be of the same kind, and `HOUR`, `MINUTE` and `SECOND`
are counted only between datetimes. `WEEK` is refused: the spec's weeks start on Monday,
and DAX does not document the week start of `DATEDIFF`.
`WEEKDAY(date, t)` for a literal `t` of 1, 2 or 3 (default 1) is built on the spec's
`EXTRACT(DAYOFWEEK FROM date)`, the ISO day number (Monday 1 to Sunday 7): `t` = 2 is that
number, `t` = 3 is that number minus 1, and `t` = 1 is `MOD(number, 7) + 1`, which is Sunday
1 to Saturday 7. The 11 to 17 return types are refused.
In a calculated column the date parts, `DATEDIFF` and `WEEKDAY` are whole numbers, so they
are translated in a column declared `int64` as well as in one declared `double`.

```
LEFT([Code], 2)             ->  LEFT(code, 2)          (Code: isNullable false)
[First] & " " & [Last]      ->  CONCAT(CONCAT(COALESCE(first, ''), ' '), COALESCE(last, ''))
                                (First and Last nullable; the literal keeps it from being BLANK)
[SalesKey]                  ->  refused in a column declared as text: the column is
                                declared as text and its expression is a number value
[Amount] / 3                ->  refused in a column declared as int64: DAX stores a
                                whole number there, amount / 3 is not one
[Quantity] * 2              ->  quantity * 2           (Quantity and the column: int64)
[Quantity] * [Price]        ->  quantity * price       (Price and the column: decimal)
[Price] * 1.2               ->  refused in a column declared as decimal: DAX rounds
                                the product to four decimal places
YEAR([Booked])              ->  YEAR(booked_on)        (Booked: a date, isNullable false)
WEEKDAY([Booked], 2)        ->  EXTRACT(DAYOFWEEK FROM booked_on)
WEEKDAY([Booked])           ->  MOD(EXTRACT(DAYOFWEEK FROM booked_on), 7) + 1
YEAR(MAX('Sales'[Date]))    ->  refused: a date that may be BLANK
```

`_dax_to_sql.py` documents each rule and each refusal.

## Testing

```bash
cd microsoft
uv run ruff check .
uv run pytest --cov
```

Coverage is enforced at 95%. The converter's contract is that every lossy branch reports
itself, and an unexercised branch is an unproven report.

## Roadmap

- An end-to-end smoke test that deploys emitted TMSL to an Analysis Services instance,
  so the output is validated by the engine itself and not only by these tests.
