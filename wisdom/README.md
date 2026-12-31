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

# WisdomAI ↔ Apache Ossie Converter

Converts between a [WisdomAI](https://wisdom.ai) domain export (format `1.0`, produced by
wisdom's `exportDomain` API and consumed by `importDomain`) and an Ossie semantic model
YAML document.

## Usage

```bash
pip install -e ../ossie/python -e .
ossie-wisdom wisdom-to-ossie -i domain-export.json -o semantic_model.yaml
ossie-wisdom ossie-to-wisdom -i semantic_model.yaml -o domain-export.json
```

Use `from` for the source dataset of a relationship in Ossie YAML.
`from_dataset` is the Python attribute. On invalid input, `ossie-to-wisdom`
reports the file and error on stderr and exits with status 1 before writing output.

Conversion warnings (information loss) are printed to stderr; the output YAML validates
against the [Ossie JSON Schema](https://github.com/apache/ossie/blob/main/core-spec/ossie-schema.json):

```bash
python ../ossie/validation/validate.py semantic_model.yaml --schema ../ossie/core-spec/ossie-schema.json
```

## Field mapping

| Ossie | Wisdom |
|-------|--------|
| `name` | domain `ref.name` |
| `description` | domain `description` |
| `ai_context` | `domainSystemInstructions` + each domain `knowledge[].content` as a bulleted list |
| `datasets[].name` | table `ref.name` |
| `datasets[].source` | table `location.database.schema.dbTable` |
| `datasets[].description` | table `description` |
| `datasets[].primary_key` | table `primaryKey.columns`, else columns flagged `isPrimaryKey` |
| `datasets[].fields[]` | table `columns[]` (column name quoted when needed) and `formulas[]` (expression verbatim) |
| `fields[].label` | column/formula `properties.displayName` |
| `fields[].dimension.is_time` | set when `properties.dataType` is `DATE`, `DATETIME`, or `TIMESTAMP` |
| `relationships[]` | domain `relationshipGraph.relationships[]` (see cardinality below) |
| `metrics[]` | every table's `measures[]`, hoisted to the model level |

Column expressions quote common SQL keywords and value expressions such as `order` and
`current_date` with double quotes for ANSI SQL and Snowflake, or backticks for Databricks
and BigQuery. BigQuery escapes backslashes and embedded backticks with a backslash
as described in the [GoogleSQL lexical reference](https://cloud.google.com/bigquery/docs/reference/standard-sql/lexical#quoted_identifiers). Formula and measure expressions are emitted verbatim under the table's dialect
(`ansi` and `ansi_sql` → `ANSI_SQL`, `snowflake` → `SNOWFLAKE`, `databricks` → `DATABRICKS`,
`bigquery` → `BIGQUERY`). Other dialects fall back to `ANSI_SQL` with an
`UNSUPPORTED_DIALECT` warning.

### Relationship cardinality

Ossie encodes cardinality by direction (`from` = many side, `to` = one side), so wisdom's
`relationshipType` is folded into the edge direction:

| Wisdom `relationshipType` | Ossie |
|---------------------------|-------|
| `MANY_TO_ONE` | `from` = left, `to` = right |
| `ONE_TO_MANY` | `from` = right, `to` = left |
| `ONE_TO_ONE` | `from` = left, plus the note `one-to-one relationship` (direction is arbitrary) |
| `MANY_TO_MANY` | `from` = left, plus the note `many-to-many relationship; cardinality is not representable in Ossie` and a `CARDINALITY_LOSS` warning |

Every relationship that is not `MANY_TO_ONE` also gets a `WISDOM` entry in its
`nonportable_extensions` recording the original type and the `from`/`to` datasets it was
written with, so the export direction can restore the type:

```yaml
nonportable_extensions:
  - vendor_name: WISDOM
    data:
      _v: 1
      relationshipType: ONE_TO_MANY
      normalizedEndpoints: [orders, customers]
```

`_v` is the payload's format version. An entry with a version this converter does not
understand is treated as malformed (see below).

The `ONE_TO_ONE` and `MANY_TO_MANY` notes in `ai_context` are a fallback: the export
reads them only when the `WISDOM` entry can't be used (see below), so editing or removing
a note matters once the entry is stale. `ONE_TO_MANY` gets no note: once flipped, the
relationship is many-to-one as Ossie reads it, and a one-to-many note would contradict that.

Compatibility: a converter from before the `WISDOM` extension reads only the notes, so it
exports a `ONE_TO_MANY` relationship from a newer document as `MANY_TO_ONE` from its many
side. That is the same relationship written the other way round; only Wisdom's original
left/right order is lost.

Compound join conditions that are an `AND` of equality conditions are flattened into
positional `from_columns`/`to_columns` arrays; any other compound condition (e.g. `OR`)
drops the relationship with a `RELATIONSHIP_DROPPED` warning.

## Ossie → wisdom (export direction)

`ossie-to-wisdom` emits a domain export mirroring wisdom's `exportDomain` JSON, inverting
the mapping above so that wisdom → Ossie → wisdom and Ossie → wisdom → Ossie round-trips
are stable:

- Model `ai_context` splits back into `domainSystemInstructions` (leading text) and one
  knowledge item per `- ` bullet.
- A field whose expression is just its own (possibly quoted) name becomes a column;
  anything else becomes a formula. `dimension.is_time` becomes a `TIMESTAMP` data type
  (wisdom re-derives exact types from the warehouse).
- The column check handles escaped double quotes and backticks, including
  doubled backticks from older exports.
- Relationships become `MANY_TO_ONE` edges (Ossie's `from` is the many side). A relationship
  with a `WISDOM` custom extension written by `wisdom-to-ossie` gets its type back from it:
  `ONE_TO_ONE`, `MANY_TO_MANY`, or `ONE_TO_MANY` with the two sides (and their columns)
  swapped back. If `from`/`to` were reversed after import, `ONE_TO_ONE` and `MANY_TO_MANY`
  keep their type, since they mean the same thing either way, and a `ONE_TO_MANY` is
  exported as `MANY_TO_ONE` in the new direction, since its many side is now `from`. The
  entries read this way are not reported as `CUSTOM_EXTENSION_DROPPED`. Composite keys
  become compound `AND` join conditions.
- When the `WISDOM` entry can't be used, the `ai_context` note is read instead. That covers
  documents written before the extension, entries that are malformed, and entries that no
  longer match `from`/`to` (for example after a dataset was renamed). A note restores the
  type when it is exactly one of the notes (ignoring leading and trailing whitespace),
  including the older `one-to-many relationship`. An entry the note replaces is reported
  as `CUSTOM_EXTENSION_DROPPED`. If neither the entry nor the note gives a type, the edge
  is exported as `MANY_TO_ONE`, with a `RELATIONSHIP_TYPE_UNRESOLVED` warning (and no
  `CUSTOM_EXTENSION_DROPPED`) when there was an entry it could not use. A note matching
  the exported type is carried by it; any other `ai_context` on a relationship, including
  a hand-edited note, is dropped with an `AI_CONTEXT_DROPPED` warning.
- Metrics attach to the first dataset their expression references (a
  `METRIC_TABLE_UNRESOLVED` warning falls back to the first dataset).
- `location` holds plain names, so the export removes the quotes around names in a dataset's
  `source` (for BigQuery only backticks). Outside BigQuery, the import quotes names by the same
  rule as for column names, except that a name that is only a keyword can get quotes only as the
  last name (never for Databricks). For BigQuery, any backticks added surround the whole table
  path. For example, `sales.order` and `my-project.sales.orders` remain unquoted, and
  `` `2024_data.sales` `` and `` `order.items` `` come back unchanged. Without a warehouse
  dialect, a path such as `my-project.sales.orders` is not quoted either. In ANSI SQL and
  Snowflake, the import avoids adding quotes to names it recognizes as valid unquoted identifiers
  when quoting could change their case. For example, `sales.ORDER` comes back unchanged in ANSI
  SQL, because `sales."ORDER"` can refer to another table on PostgreSQL.
- Some quotes are lost, because the location has no place for them. In ANSI SQL,
  `sales."order.items"` and `sales."order"` come back unchanged, but `sales."orders"` comes back
  as `sales.orders`, and `commerce.sales."cube"` as `commerce.sales.cube`, which Trino rejects.
  The export reports a source that will come back differently as `SOURCE_NOT_PRESERVED`. The
  import reports `LOCATION_AMBIGUOUS` when it recognizes the source it writes as a table name
  with quotes (double quotes, backticks or square brackets, but only backticks for BigQuery),
  because the location does not say whether the name was quoted.
- The quotes stay in `location` where the import might not put them back: around names that
  look like part of a query, such as `"orders (old)"`, around names that would still
  have quotes around them, such as `"[x]"`, and in datasets without a warehouse dialect also
  for backticks and for paths such as `"my-db".sales.orders`.
- In ANSI SQL and Snowflake, the quotes also stay when a name needs them for its case or as a
  keyword and the import would not add them. PostgreSQL reads names without quotes as lower
  case and Snowflake as upper case, so `sales."Orders"` keeps its quotes in both, and
  `sales."orders"` in Snowflake. `sales."a$b"` keeps them in ANSI SQL, because Oracle reads `a$b`
  as upper case. `sales."index"` and `"order".orders` keep them in ANSI SQL.
- In a dataset without fields, nothing shows which quotes the database uses, so its source is
  split and joined on every dot, and quotes are kept: `sales."order.items"` is split inside the
  quotes. An empty name can be left out: `a..b` comes back as `a.b`. A table with no columns
  or valid formulas receives no additional identifier quotes.
- In ANSI SQL, a source with `U&"x"`, a name in single quotes, an `@`, or a non-ASCII character
  that Python does not classify as alphanumeric (such as an accent stored as its own character) is
  split and joined on every dot, and its quotes are kept, because other quotes could change its
  meaning. The same is true of a version of a Databricks table, such as `sales.orders@v3`.
- Text that looks like a query, a function call or a URL is not quoted. A table name
  followed by an alias (`sales.orders o`) can be read as one table name, which can be another
  existing table. So can one with a comment or a table modifier next to it.
- Connections are per-dialect placeholders (`et-connection-snowflake`, ...) expected to be
  remapped when the domain is imported; all IDs are derived deterministically from names,
  so re-runs produce identical output.
- Not representable in wisdom (dropped with warnings): extra semantic models beyond the
  first, `unique_keys`, `nonportable_extensions` (other than the relationship entries above),
  and `ai_context` on fields/metrics (plus synonyms/examples anywhere).

## Known limitations

- Hidden columns and stale measures are converted anyway (with a `STALE_MEASURE` warning
  for the latter), so the output may reference columns wisdom itself hides from querying.
- Out of scope for now: reviewed queries, recommended questions, synonym sets, row-level
  security config, per-knowledge schema annotations, column enum values, and LLM prompts.

## Development

```bash
pip install -e ../ossie/python -e . pytest
pytest tests/
```
