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


# Apache Ossie Fabric Semantic View Converter

Converts between a [Microsoft Fabric semantic view](https://learn.microsoft.com/fabric/fundamentals/semantic-views-overview)
(preview) and an Apache Ossie semantic model. The conversion is offline: it reads and
writes YAML files and never connects to Fabric.

A semantic view is a folder of YAML files in a lakehouse (`Context/Semantic Views/<view>/`).
Fabric merges the files and publishes them as a read-only Direct Lake semantic model. The
format is based on Ossie but is its own dialect: version `0.2.0.dev0`, datasets without
fields or keys, relationships on physical columns with one column per side, and metrics
that publish only when they carry a DAX expression. This converter maps that dialect to
and from flat Ossie `0.3.0.dev0` documents.

The [Microsoft converter](../microsoft/README.md) covers Power BI semantic models (TMSL,
TMDL and PBIP). A semantic view is a different artifact: it is the YAML a person or a tool
writes *before* Fabric generates a semantic model from it. The two converters do not
depend on each other.

## Installation

```bash
cd fabric-semantic-view
uv sync
```

The only runtime dependency is PyYAML.

## Usage

```bash
# Fabric semantic view -> Apache Ossie. Pass a file, or the view folder: every .yaml file
# in it, subfolders included, is read and merged as Fabric does (.yml files are ignored).
ossie-fabric-semantic-view import -i "Context/Semantic Views/retail" -o retail.ossie.yaml

# Apache Ossie -> one Fabric semantic view file, ready to upload to the view folder.
ossie-fabric-semantic-view export -i retail.ossie.yaml -o retail_semantic_view.yaml
```

| Flag | Effect |
| --- | --- |
| `-o FILE` | output file (default: stdout) |
| `--name NAME` | model name to write (Fabric names a view after its folder and ignores the YAML `name`) |
| `--strict` | exit 1 if anything could not be converted faithfully |
| `-q`, `--quiet` | do not print conversion issues on stderr |
| `--report FILE` | write the issues as JSON (`code`, `where`, `message`) |

The exit code is 2 when the input is not a model at all. Every construct that could not
be carried across is reported on stderr as `[WARNING] CODE: [site] message` and listed in
`--report`.

From Python:

```python
from ossie_fabric_semantic_view import fabric_to_ossie, ossie_to_fabric, load_yaml, dump_yaml

result = ossie_to_fabric(load_yaml(open("model.yaml").read()))
print(dump_yaml(result.document))
for issue in result.issues:
    print(issue.code, issue.where, issue.message)
```

## Import: semantic view -> Ossie

- `version` becomes `0.3.0.dev0`; `name`, `description` and `ai_context` are kept. Files of
  a split view are merged; different top-level descriptions are refused, as Fabric refuses
  to publish them. When their top-level `ai_context` differs, the first is kept and the
  other is reported (`conflicting_ai_context`).
- Each dataset keeps `name`, `source` and `description`. A table that a relationship or a
  metric names without declaring it is read as `dbo.<name>`, as Fabric resolves it, and
  reported (`dataset_inferred`).
- A view declares no columns, but Ossie relationships and keys name fields. Every column a
  relationship or a DAX metric uses becomes a field whose `sql` is that column (quoted when
  it is not a plain identifier).
- Fabric requires the `to` column of a relationship to hold unique values, so it becomes the
  `to` dataset's `primary_key`; when relationships point at several columns of one dataset,
  each becomes a `unique_keys` entry (`several_to_columns`). Relationships keep their columns
  and carry no `cardinality` (Ossie's default, `ManyToOne`, is what Fabric means).
- A metric whose DAX is a single aggregation of one table (see the table below) becomes a
  dataset-scoped metric with portable `sql`, and its DAX stays beside it as a
  `nonportable_dialects` entry. Any other metric stays at the model root with its DAX only.
- Fabric writes dialect entries under `dialects` (its `0.2.0.dev0` dialect); the Ossie
  document holds them under `nonportable_dialects`. An `OSSIE_SQL_2026` entry becomes the
  portable `sql`, since Ossie `0.3.0.dev0` writes the portable form only there, and the
  metric goes where its names resolve: at the model root when every name is written
  `dataset.field`, or in the one dataset its DAX reads when its names are unqualified fields
  of that dataset. When neither holds, the text stays an opaque `OSSIE_SQL_2026` entry under
  `nonportable_dialects` and is reported (`sql_not_portable`).
- `fields`, `primary_key`, `unique_keys` and `ai_context` written in the view (Fabric omits
  them on publish, but they may be in the file) are kept. `custom_extensions`, whose `data`
  is a JSON string in Fabric's dialect, become `nonportable_extensions` with object `data`.
- Unknown properties, malformed entries and metrics without DAX are reported, never dropped
  silently.

## Export: Ossie -> semantic view

The file holds only what Fabric publishes, so publishing it gives no warnings for omitted
constructs. A dataset `source` may be a dotted string or a `{kind: table, identifier: [...]}`
object. Dialect entries are read under `nonportable_dialects` and, for older documents,
`dialects`; the portable SQL is `sql`, else an `ANSI_SQL` entry. A tagged `OSSIE_SQL_2026`
entry under `nonportable_dialects` is opaque, as the schema says. Everything left out is
reported with a stable code:

| Code | What happened |
| --- | --- |
| `omitted` | `ai_context`, `nonportable_extensions`, `display_name`, `extended_metadata`, a field's description, label or dimension, or a metric's `datatype`: Fabric does not publish them |
| `computed_field` | a field that is not a plain column; a view reads columns from the table |
| `fields_not_in_view` | plain-column fields no written relationship or metric uses; the view still reads them from the table, but a re-import cannot see them |
| `key_not_kept` | a primary or unique key that no written relationship points at; a view holds no keys |
| `query_source` | a dataset whose `source` is a query; views read lakehouse tables only |
| `unsupported_source` | a source object of another `kind`, or a reference with more than three parts |
| `source_schema_added` / `source_catalog_dropped` | a one-part source is written as `dbo.<table>`; a three-part source loses its catalog |
| `composite_relationship` | a relationship on more than one column per side |
| `second_filter_path` | a relationship that would close a loop; every relationship in a view is active, so the first path wins |
| `to_side_not_unique` | written, but its `to` field is not a declared single-column key (Fabric checks the values on publish) |
| `one_to_one` | written from `from` to `to`, as Fabric relates many to one |
| `no_dax` | a metric with neither a `DAX` dialect entry nor SQL this converter translates |
| `unsupported_datatype` | a metric whose SQL aggregation has no DAX equivalent for the field's declared `datatype` |
| `metric_name_clash` | a metric named like a dataset, or differing from another only in case |
| `dataset_not_written` | a relationship or metric on a dataset that was left out |

Dataset-scoped metrics move to the view's root, where Fabric keeps all metrics (in a
`Metrics` table of the generated model). A `OneToMany` relationship is written from its
many side.

## DAX and SQL

Only single aggregations are translated, in both directions, and only where DAX and SQL
agree on blanks and NULLs:

| OSSIE_SQL_2026 | DAX |
| --- | --- |
| `SUM(x)` | `SUM('t'[x])` |
| `AVG(x)` | `AVERAGE('t'[x])` |
| `MIN(x)`, `MAX(x)` | `MIN('t'[x])`, `MAX('t'[x])` |
| `COUNT(x)` | `COUNT('t'[x])` or `COUNTA('t'[x])`, by the field's `datatype` |
| `COUNT(DISTINCT x)` | `DISTINCTCOUNTNOBLANK('t'[x])` |
| `COUNT(*)` | `COUNTROWS('t')` |

`DISTINCTCOUNT` counts a blank as a value and SQL's `COUNT(DISTINCT ...)` skips NULL, so it
is kept as DAX only. Over no rows, counts are 0 in SQL and BLANK in DAX. A metric that
already has a `DAX` dialect entry is exported with that expression unchanged.

DAX aggregations depend on the column's data type, so export reads the field's `datatype`:

- [`COUNT`](https://learn.microsoft.com/en-us/dax/count-function-dax) does not support
  TRUE/FALSE. A Boolean field, or one with no declared type (or `Opaque`), is counted with
  [`COUNTA`](https://learn.microsoft.com/en-us/dax/counta-function-dax), which counts the
  values that are not blank.
- `MIN` and `MAX` do not support TRUE/FALSE either, and `MINA` and `MAXA` return numbers, so a
  Boolean field is reported (`unsupported_datatype`) and the metric is left out.
- `SUM` and `AVG` of a field declared as anything but a number are reported the same way.
- `MIN`, `MAX`, `SUM` and `AVG` of a field with no declared type are translated as they stand.

## Tests

```bash
uv run pytest
```

Tests validate every Ossie document against `core-spec/ossie-schema.json` from the
`ossie` submodule (set `OSSIE_ROOT` to use another apache/ossie checkout) and convert the
TPC-DS example. The fixtures are synthetic. `retail` round-trips byte for byte in both
directions; `orders` uses constructs a view cannot hold and pins the issues they raise.

## Limitations

- Checked against Microsoft's
  [semantic view YAML reference](https://learn.microsoft.com/fabric/fundamentals/semantic-views-yaml-reference)
  (ms.date 2026-10-20, read again on 2026-12-27: Fabric still accepts only `0.2.0.dev0` and
  writes `dialects`). The output has not been published in a Fabric workspace by these
  tests, and the format is in preview.
- Fabric's other publish rules (DAX validity, unique values on the `to` side, the file and
  size limits) are checked by Fabric, not here.
- The export writes one file; splitting a view across files is left to the user.
- Ossie ontology and mapping documents are not read or written.
