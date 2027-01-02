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

# PrestoDB view exporter

Export a flat Ossie `0.3.0.dev0` semantic model to a UTF-8 SQL file. Each dataset
produces one ordinary PrestoDB view over its physical source. Analysts can query
the exported fields by their model names. The CLI runs offline.

From the converters checkout with its `ossie` submodule initialized:

```sh
uv run --project prestodb --locked ossie-prestodb \
  -i ossie/examples/tpcds_semantic_model.yaml -o retail.sql \
  --catalog memory --schema analytics
```

The official retail model projects `ss_net_profit` from `tpcds.public.store_sales`.
The built-in PrestoDB TPC-DS connector exposes that table in `tpcds.tiny`.
Use the physical source names from your deployment in the input model. The live
test performs this binding explicitly for all five datasets. Before submitting
the generated statements, create the destination schema in a catalog with view
support. Each statement creates a new view. An existing view causes a deployment
error and retains its definition.

## Mapping

| Input | PrestoDB behavior |
|---|---|
| Dataset and field names | A qualified view name and explicit, quoted output aliases in model order. PrestoDB can expose mixed-case names in lowercase metadata. Names colliding after case normalization are rejected. |
| Physical table or view | `source` accepts a table name string or an Ossie `kind: table` object with one to three identifier parts. Both forms use the same catalog and schema defaults. |
| Row expression | Fields and metrics use the portable `expression.sql` when present. Otherwise they require exactly one `ANSI_SQL` entry. An `OSSIE_SQL_2026` entry in `nonportable_dialects` is ignored. The initial subset covers unqualified physical columns, strings, numeric and boolean literals, NULL in typed expressions, parentheses, unary minus, addition, subtraction, multiplication, string concatenation, `UPPER` and `COALESCE`. The source engine determines physical types and validates operator arguments when deploying the view. |
| Keys, relationships and metrics | Each primary key, unique key, named relationship, dataset metric and model metric omitted from the views is reported on stderr. Row projections preserve underlying types and guard the declared Decimal contract. |
| Descriptive metadata | View export prints one warning on stderr per affected model, dataset or field. It lists omitted attribute names (`description`, `ai_context`, `nonportable_extensions` and, for fields, `dimension`, `label`, `display_name`, `extended_metadata`). The values stay out of the SQL and diagnostics. |

The CLI reports the expression source for every projected field. Unsupported
expressions, datasets without fields, SQL-query sources, duplicate targets, and
collisions between any generated view and any input table abort the export.
A failed conversion preserves an existing output file. On POSIX, replacing a
regular output file preserves its read, write and execute permissions. New
files use the process umask. Deployment and transaction behavior depend on
the SQL client and connector that execute the statements.

## Table sources

Model names are stored literally. For example, a field named `Bill` and one
whose name includes the quotes in `"Bill"` yield distinct SQL aliases,
`"Bill"` and `"""Bill"""`.

For a string such as `schema_a.customer`, dots separate names. Use double
quotes around a name containing spaces or dots, and double any embedded
double quote. The exporter also accepts backtick-delimited names in strings.

In a structured source, each item is the name as stored. List the outermost
part first. Dots, double quotes and backticks inside an item are literal.
The exporter quotes each part when generating SQL.

```yaml
source:
  kind: table
  identifier: [schema_a, customer]
```

With `--catalog memory --schema published`, the following bindings apply
to both view export and `--check-types`.

| Structured `identifier` | Physical source in SQL |
|---|---|
| `[tag]` | `"memory"."published"."tag"` |
| `[schema_a, customer]` | `"memory"."schema_a"."customer"` |
| `["schema_a.customer"]` | `"memory"."published"."schema_a.customer"` |
| `[warehouse, raw, customer]` | `"warehouse"."raw"."customer"` |

`--source-catalog` supplies the missing catalog for one- and two-part
sources. `--source-schema` supplies the missing schema for one-part sources.
Neither option overrides an explicit part. Unsupported kinds, blank names,
control characters and paths longer than three parts abort the export.

## Tests

```sh
uv run --project prestodb --locked pytest prestodb/tests -m 'not live'
docker run -d --rm --name ossie-presto-test -p 127.0.0.1:18088:8080 \
  prestodb/presto:0.299@sha256:52495a126cf2a6bc7ffce736b2dcb081144c216185f5685881755d880007afbc
# Wait until /v1/info reports starting=false.
PRESTODB_PORT=18088 uv run --project prestodb --group live --locked pytest prestodb/tests
docker stop ossie-presto-test
```

The live tests create unique schemas in the `memory` catalog and clean them up.
They use the official SCOTT fixture for a row-by-row check and the TPC-DS
connector for cross-catalog reads. They also check decimal and NULL behavior,
identifier quoting, read-only destinations, and existing views.

## Exact monetary fields

For a field declared `Decimal`, the generated view checks the type of the
expression bound by PrestoDB. Exact integer and DECIMAL results retain their
native precision and scale. Reading a result backed by REAL, DOUBLE or another
incompatible type raises an error identifying the field. To check bindings
before deployment, run the CLI with `--check-types -o check.sql` and run the
generated SELECT statements on the target connection. They work on empty
sources and require read access only. Creating the views alone does not
evaluate their projections. Fix incompatible source types at the source with
the precision and scale appropriate for the business data.

## Joined COUNT and SUM measures

After deploying the dataset views, pass a semantic SQL query to the same CLI:

```sql
SELECT e.job, AGG(d.dept_count) AS departments, AGG(e.emp_count) AS employees
FROM scott_model.emp AS e JOIN scott_model.dept AS d ON e.deptno = d.deptno
GROUP BY e.job ORDER BY e.job
```

```sh
uv run --project prestodb --locked ossie-prestodb \
  -i ossie/compliance/query/scott/scott_model.ossie.yaml --query by_job.sql \
  --catalog memory --schema analytics -o by_job.presto.sql
```

Execute the output SELECT on the same views. For each output group and each
measure's source, it partitions the joined rows by the complete declared
primary key. The aggregate reads one copy per contributing source row. Two
different orders with equal prices both contribute to revenue. An unmatched
side of an outer join contributes zero rows.

This converter uses the complete declared primary key as the measure's
[source row identity](https://github.com/apache/ossie/blob/42f87adcb25d1d45417c55c31ff4f464035860f3/core-spec/relational_semantics.md#32-row-identity).
A NULL key component or a duplicate key on a participating source row raises
an error because the converter cannot reliably distinguish source rows.
Relationship cardinality is informational. Multiple matches created by the
join are valid, and the NULLs added by an outer join do not indicate a broken
source key. Source key checks and ranking use windows and may be expensive
on large tables.

The initial interface accepts two model-qualified datasets (including a
self-join), field equalities joined by AND, and INNER, LEFT, RIGHT or FULL JOIN.
It supports optional grouping by qualified fields and ordering by group fields
or output aliases. Unless explicitly overridden, NULLs sort last for `ASC` and
first for `DESC`, matching OST. Write measures as `AGG(alias.metric) AS name`. Dataset
metrics may use `COUNT(*)`, `COUNT(field)` or `SUM(field)`. The compiler rejects
other shapes, including raw aggregates, WHERE, additional joins, HAVING,
distinct aggregates and model-scoped formulas. Dataset views expose rows; a
user writing their own JOIN and SUM remains responsible for its grain.

In semantic queries and portable metrics, regular model, dataset, field and
metric names fold to uppercase. Quoted references match the normalized name
exactly. The ANSI metric fallback still uses case-insensitive view names.
For example, use `SUM("SELECT")` for a field named `select` and `SUM("$price")`
for `$price`, since a dollar sign cannot start a regular identifier.

The live suite reads the original B04, B05, B10 and B11 query fixtures and
compares all result rows with their published expectations. Additional fixtures
cover equal amounts on distinct keys, composite keys, NULL groups, empty sides
of outer joins, invalid keys and approximate monetary inputs.
