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


<img src="https://try.drizzle-cube.dev/drizzle-cube.png" alt="drizzle-cube" width="96">

# Apache Ossie ↔ drizzle-cube

[drizzle-cube](https://www.drizzle-cube.dev) is a semantic layer for TypeScript applications. Cubes are
TypeScript modules built on [Drizzle ORM](https://orm.drizzle.team) tables, and every cube filters by a
tenant security context. drizzle-cube converts to and from Ossie in its own CLI, so this registration has no
converter logic. It pins the `drizzle-cube` npm package and wraps its two commands in the command shape the
other converters use:

| This wrapper | drizzle-cube command | Direction |
|---|---|---|
| `ossie-drizzle-cube import` | `drizzle-cube ossie export` | drizzle-cube cubes → Ossie |
| `ossie-drizzle-cube export` | `drizzle-cube ossie import` | Ossie → drizzle-cube cubes |

drizzle-cube names its commands from its own side, so they read the other way round. Both directions run
offline, with no database.

The full mapping is in drizzle-cube's
[Ossie documentation](https://github.com/cliftonc/drizzle-cube/blob/main/docs/ossie.md). To try a conversion
in the browser, use the [Ossie playground](https://try.drizzle-cube.dev/ossie).

## Install

The converter needs Node.js 20 or later and uv. `package.json` and `package-lock.json` pin `drizzle-cube`
0.17.0, `drizzle-orm` (which the cubes import) and `tsx` (which loads TypeScript cubes).

```bash
npm ci          # or: uv run ossie-drizzle-cube setup
uv sync
```

## Commands

```bash
# Ossie -> drizzle-cube: writes schema.ts, cubes/<dataset>.ts and index.ts (exports allCubes)
uv run ossie-drizzle-cube export -i model.ossie.yaml -o src/cubes \
  [--security-column organisation_id --security-context organisationId]

# drizzle-cube -> Ossie: reads a directory with index.ts, or the module that exports the cubes
uv run ossie-drizzle-cube import -i src/cubes -o model.ossie.yaml \
  [--name sales] [--engine postgres] [--security-context '{"organisationId":1}']
```

`import` copies the input directory to a temporary directory next to this project's `node_modules` and loads
it there, so the directory must hold everything the cubes import apart from npm packages. Warnings from
drizzle-cube go to stderr.

The same conversions run without this wrapper in any drizzle-cube project:

```bash
npx drizzle-cube ossie import -i model.ossie.yaml --dialect postgres --out src/cubes
node --import tsx node_modules/drizzle-cube/dist/cli/index.cjs ossie export \
  --cubes src/cubes/index.ts --engine postgres --name sales -o sales.ossie.yaml
```

## Mapping summary

| Ossie | drizzle-cube |
|---|---|
| dataset | cube and Drizzle `pgTable`. `source` keeps its schema. |
| field | column and dimension. The column type comes from `datatype`; `dimension.is_time` gives a `time` dimension. |
| computed field | ``sql`...` `` dimension over the table's columns |
| dataset metric | measure (`count`, `countDistinct`, `sum`, `avg`, `min`, `max`, statistical and percentile types). `FILTER (WHERE ...)` becomes measure `filters`. |
| model metric | a measure on its dataset. A composite over several datasets becomes hidden per-dataset part measures and a `calculated` measure, so each aggregate runs on its own cube. |
| relationship | `belongsTo` on `from` and `hasMany` (or `hasOne`) on `to`. Composite keys become several `on` pairs. |
| `nonportable_extensions` (`DRIZZLE_CUBE`) | cube title, hierarchies, measure types with no aggregate form, formats, granularities, join details and the tenant filter column |

A drizzle-cube → Ossie → drizzle-cube → Ossie cycle reproduces the Ossie document exactly.

## Known limits

- Window metrics (`OVER (...)`) are skipped on export to drizzle-cube, with a `window_metric_skipped` warning.
  The TPC-DS example has three: `cumulative_sales`, `brand_rank_in_store` and `monthly_sales_change`.
- drizzle-cube 0.17.0 names relationships `<from>_to_<to>` when it writes Ossie, so a relationship with any
  other name comes back renamed (TPC-DS `store_sales_to_date` returns as `store_sales_to_date_dim`).
- `belongsToMany` joins, joins with a custom comparator, and rolling and running-total measures are not
  written to Ossie; each produces a warning.
- Datasets with a SQL (`SELECT`) source are skipped, with any relationship that points to them.
- Generated code targets PostgreSQL only.
- A field with no `datatype` becomes a `text` column and a `string` dimension; a warning lists them.
- Every drizzle-cube cube must filter by the security context. The tenant filter comes from
  `--security-column`/`--security-context`, or from the `DRIZZLE_CUBE` extension a drizzle-cube export wrote.
  Without either, the generated cube's `sql()` throws a TODO error until a filter is added, and the CLI
  lists those cubes.
- Other vendors' `nonportable_extensions` cannot be written into TypeScript and are dropped, with a warning
  naming each vendor.
- drizzle-cube 0.17.0 targets Ossie `0.3.0.dev0` at apache/ossie `0ed36d9`. A dimension or measure with a
  `title` or `shown: false` exports as `display_name` or `extended_metadata`, which the `ossie` submodule
  pinned here predates, so the validator rejects them until the pin moves.

## Tests

```bash
npm ci
uv sync
uv run pytest
```

The tests round-trip the core TPC-DS and Flights examples from the `ossie` submodule (Ossie → drizzle-cube →
Ossie) and check that every dataset, field, metric and relationship comes back under the same name, except the
window metrics and the relationship rename listed above. Each returned document must pass
`ossie/validation/validate.py`. A hand-written drizzle-cube model (`tests/fixtures/hr`, also the native fixture
in `interop/manifest.yaml`) must survive drizzle-cube → Ossie → drizzle-cube → Ossie unchanged, tenant filters
included.
