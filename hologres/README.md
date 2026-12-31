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

# Apache Ossie ↔ Hologres Semantic View

Offline conversion for Hologres 5.0 and later.

The converter reads Hologres [Semantic View](https://help.aliyun.com/zh/hologres/developer-reference/semantic-view-beta)
`model_yaml` and writes a flat Ossie document. In the other direction it
generates a single `CREATE SEMANTIC VIEW` statement or a native YAML file.
It never connects to a database. The optional integration test uses psql.

## Try it locally

From the repository root, initialize the pinned Ossie package and run the
following commands. No database connection is needed for this example.

```sh
git submodule update --init ossie
cd hologres
uv sync --locked
uv run ossie-hologres hologres-to-ossie -i tests/fixtures/sales.hg.yaml -o sales.ossie.yaml
uv run ossie-hologres ossie-to-hologres -i sales.ossie.yaml -o sales.sql --schema analytics
uv run ossie-hologres ossie-to-hologres -i sales.ossie.yaml -o sales.hg.yaml --format yaml
```

Use UTF-8 for input and output. The CLI accepts an optional UTF-8 BOM. It
returns a nonzero status if a conversion fails. Review warnings on stderr
for metadata that the target format cannot carry.

## Read a view and recreate it

In psql, connected to the source database, capture a single catalog value.
The example assumes the view is called `public.sales`.

```sql
SELECT hg_version();
\pset format unaligned
\pset tuples_only on
SELECT property_value FROM hologres.hg_semantic_view_properties
WHERE schema_name = 'public' AND view_name = 'sales' AND property_key = 'model_yaml'
\g sales.hg.yaml
```

Use that file in place of the fixture above. The default export is DDL.
Native YAML is useful for inspection and interchange. Hologres currently
has no YAML import function. To reproduce the exact original SQL, read the
`ddl_text` property from the source database.

Review the DDL and connect to the intended target database. The base tables
and schemas must exist. `--schema` sets the view schema only. DDL retains the
source schema and table, omits a single database qualifier with a warning
and rejects multiple databases. No existing views are replaced.

```sh
psql -X -v ON_ERROR_STOP=1 -f sales.sql
psql -X -c 'SELECT city_dim, AGG(total), AGG(order_count), AGG(credit) FROM analytics.sales GROUP BY city_dim'
```

## Python

```python
from pathlib import Path
import yaml
from ossie_hologres import hologres_to_ossie, ossie_to_hologres, render_ddl

native = yaml.safe_load(Path("tests/fixtures/sales.hg.yaml").read_text(encoding="utf-8"))
model = hologres_to_ossie(native)
print(render_ddl(ossie_to_hologres(model), schema="analytics"))
```

## Mapping and limitations

| Hologres | Ossie |
|---|---|
| View name and comments | Model name and descriptions on the model, fields and metrics |
| Table alias and base table | Dataset name and source. Use a structured table identifier for literal dots or case-sensitive parts |
| Primary and foreign key columns | Field references. A missing key field is added without a dimension role |
| Relationships | Many-to-one. An omitted target list resolves to the primary key. Unnamed relationships get stable names |
| Dimensions | Fields with a `dimension` object. Other fields are used for keys and expression expansion |
| Table metrics | Dataset metrics. Physical columns use `source.column` to avoid logical field name collisions |

- Export selects `POSTGRES`, then portable `expression.sql`, then `ANSI_SQL`.
  Import emits portable SQL for simple columns and aggregates. More complex
  expressions use a `POSTGRES` variant. SQL formatting and casts can change.
  For portable SQL, export casts the numerator of division to decimal and
  propagates NULLs for `GREATEST` and `LEAST`. Explicit PostgreSQL expressions
  keep native division and NULL behavior.
- When a dimension is named `source`, the importer adds ordinary fields for
  the physical columns its table metrics need. This keeps the scope valid.
- String table names follow PostgreSQL identifier folding. Structured table
  identifiers preserve each part. Query sources and computed keys are unsupported.
  One-to-many links reverse both endpoints and column lists. The target must
  match the complete declared primary key, in order. One-to-one links are rejected.
- Export inlines declared field expressions. A model metric must resolve to
  one dataset. For example, a multi-table `COUNT(*)` needs dataset scope.
  Output dimension and metric names must be unique across the view.
- Supported aggregates are `COUNT(*)`, `COUNT(expr)`, `COUNT(DISTINCT expr)`,
  `SUM`, `AVG`, `MIN` and `MAX`. Ratios, cross-table expressions, nested
  aggregates, filters, windows, subqueries and unrecognized functions fail
  conversion. Compute ratios at query time using `AGG` on separate metrics.
- Hologres has no corresponding clauses for Ossie type and time-role
  annotations, unique keys, AI context, or vendor extensions. The physical
  database determines types. Plain helper fields have no separate declaration.
  The database validates column availability, function support and join paths.
  Use trusted models and review generated SQL before running it.

## Tests

Run `uv run pytest` from this directory. The suite includes the pinned
Ossie validator and a subset of TPC-DS. Its full model includes derived
metrics that cannot be represented in a Hologres Semantic View.

The interop matrix uses YAML for both directions. The supplied Snowflake
fixture loses explicit types and a time marker, and its model metric becomes
a dataset metric. The reverse path through Snowflake uppercases source names
and lifts metrics to the model level. Physical columns used via `source` can
then appear as undeclared fields. Neither round trip is lossless. The
Flights example declares no dimensions or metrics, so it fails export
until fields are marked as dimensions.

### Optional live verification

Configure libpq (`PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER` and a password
file or an equivalent service configuration) for a disposable test database.
The account needs permission to create schemas, tables and semantic views.
The tests use randomly named schemas and remove their objects on exit.

```sh
OSSIE_HOLOGRES_LIVE=1 uv run --locked pytest tests/test_live.py -q
```

Tested on Hologres 5.1.1. The sales test compares the original view with
the recreated view and a physical SQL baseline. Two customers with three
orders must yield 60 in sales, three orders and 300 in customer credit.
The suite also checks quoted column names, distinct counts and cleanup
after an interrupted test. Hologres 5.0 has not been tested directly.
