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

# Apache Ossie query compiler and converter for Databricks

This package compiles a query on an Ossie model into Databricks SQL. A client names dimensions,
metrics, and an optional filter, which is a wide table (Layer 3) query of the Ossie query
interface, and `compile_ossie_wide_table_query` returns the SQL statements that answer it.
Ossie stays the semantic model. Metric views are the building blocks: the package translates
each dataset into one metric view, and each query into SQL that composes those views as the
relationships of the model direct.

## A query across two fact datasets

The `retail_model` of the Ossie compliance suite has two fact datasets, `orders` and `returns`.
Each has a many-to-one relationship to `customers`. This query asks for the order amount and
the return amount by customer region:

```python
from ossie_databricks import compile_ossie_wide_table_query

query = {
    "dimensions": ["customers.region"],
    "metrics": ["orders.total_revenue", "returns.total_returns"],
}
statements = compile_ossie_wide_table_query(model_yaml, query).value
for statement in statements:
    cursor.execute(statement)
rows = cursor.fetchall()
```

| region | total_revenue | total_returns |
|---|---|---|
| EAST | 350 | 25 |
| WEST | 300 | NULL |
| NORTH | NULL | 10 |

The two metrics aggregate rows of different grains: an order, and a return. A query that joins
the rows of `orders` and `returns` through `customers` before it aggregates gives a wrong
answer, because a customer with two orders and one return has the return amount twice. The
relationships of the model give the compiler the grain of each dataset and the path from each
metric to `customers`. So the compiler aggregates each metric over the rows of its own dataset,
grouped by region, and then combines the results by region.

The first statements create a temporary metric view for each dataset, `retail_model__orders`,
`retail_model__returns` and `retail_model__customers`: a dimension for each field, and a
measure for each metric. The last statement composes the views:

```sql
WITH b_orders AS (
  SELECT
    customers.region,
    1 AS present,
    MEASURE(orders.total_revenue) AS total_revenue
  FROM retail_model__orders AS orders
  LEFT JOIN retail_model__customers AS customers
    ON orders.customer_id = customers.customer_id
  GROUP BY
    customers.region
), b_returns AS (
  SELECT
    customers.region,
    1 AS present,
    MEASURE(returns.total_returns) AS total_returns
  FROM retail_model__returns AS returns
  LEFT JOIN retail_model__customers AS customers
    ON returns.customer_id = customers.customer_id
  GROUP BY
    customers.region
), e_orders AS (
  SELECT
    MEASURE(orders.total_revenue) AS total_revenue
  FROM retail_model__orders AS orders
  WHERE
    FALSE
), e_returns AS (
  SELECT
    MEASURE(returns.total_returns) AS total_returns
  FROM retail_model__returns AS returns
  WHERE
    FALSE
)
SELECT
  COALESCE(b_orders.region, b_returns.region) AS region,
  CASE
    WHEN b_orders.present IS NULL
    THEN e_orders.total_revenue
    ELSE b_orders.total_revenue
  END AS total_revenue,
  CASE
    WHEN b_returns.present IS NULL
    THEN e_returns.total_returns
    ELSE b_returns.total_returns
  END AS total_returns
FROM b_orders
FULL JOIN b_returns
  ON b_orders.region IS NOT DISTINCT FROM b_returns.region
CROSS JOIN e_orders
CROSS JOIN e_returns;
```

- Each fact dataset is a branch (`b_orders`, `b_returns`). A branch starts at the metric view
  of that dataset, and takes each step of a relationship toward the side that has one row. So
  no row of the fact dataset is repeated before the aggregation.
- The branches are joined on the dimension values. Where a branch has no row, such as returns
  in WEST, each measure takes its value over no rows (`e_orders`, `e_returns`): NULL for a
  `SUM`, and 0 for a `COUNT`.

The [Wide Table Query Interface](https://github.com/apache/ossie/blob/main/core-spec/wide_table_semantics.md)
defines the result, and the SQL is its lowering (Section 5). The docstring of `query.py`
describes the lowering, and `tests/fixtures/expected/query/` holds the statements of each case
of the compliance suite. The query is in the JSON binding of Section 3.7, as JSON text or a
parsed mapping. The package implements the draft specification `0.3.0.dev0`, at the commit of
the `ossie` submodule.

To run the SQL:

- Run the statements in order, in one session. They create or replace temporary views named
  `<model>__<dataset>`, which exist only in that session.
- A branch that joins two or more views needs Databricks Runtime 19.12 or later.
- The source of each dataset that the query reads must name a table, a view, or a metric view.

## Implementation choices

| Ossie | This implementation |
|---|---|
| Model | The Ossie model file. The compiler reads it for each query. |
| Dataset | One metric view over the `source` of the dataset: temporary for a query, or in Unity Catalog after `deploy` |
| Field | A dimension of that metric view |
| Dataset-scoped metric | A measure of that metric view |
| Model-scoped metric | A measure for each aggregate of the metric, in the view of the home dataset of the aggregate. The query combines the measure values. |
| Relationship | Input to the plan of each query: the home dataset of each aggregate, the path to the dataset of each dimension and of the filter, and the join keys. This version writes each step of a path as a `LEFT JOIN`. |
| `AGG(m)` | `MEASURE(m)`, evaluated at the grouping of the generated query |
| `description`, `label`, `ai_context.synonyms` | `comment`, `display_name`, `synonyms` of the dimension or measure |

### Which expression the package reads

- `sql` is the portable expression, in OSSIE_SQL_2026. The package translates it.
- The `DATABRICKS` entry of `nonportable_dialects` is native Databricks SQL. The package writes
  it to the metric view as it is written.
- The package does not build a Databricks metric view from another entry of
  `nonportable_dialects`. The meaning of an entry is the meaning of its dialect.

| Object | `deploy` and `compile-wide-table-query` use |
|---|---|
| Field, dataset-scoped metric | The `DATABRICKS` entry, or else `sql` |
| Model-scoped metric | `sql` only: the compiler takes the expression apart into aggregates |
| Filter of a query | OSSIE_SQL_2026 |

So a query on a model and a query on the same model after `deploy` give the same values. In a
model that `deploy` or `wrap` wrote, the `DATABRICKS` entry of each dataset metric is
`MEASURE(source.<measure>)`, which evaluates the governed measure. A model-scoped metric
evaluates a dataset metric with `AGG(dataset.metric)`.

### Explicit failure

Metric views require a string `source`. Deployment checks every dataset. A wide table query checks only the datasets it reads.

`deploy` and the query compiler do not write a metric view that is incomplete, or an expression
whose meaning they cannot keep. They raise `ConversionError`, which names each object, when:

- A field or a dataset-scoped metric has no `DATABRICKS` entry and no `sql`, or its `sql` has
  no verified translation (see [Expression translation](#expression-translation)).
- Two names are distinct in Ossie and one name in Databricks SQL, which compares names without
  regard to case: datasets, members of a dataset, or output names of a query.
- Two datasets, or two model-scoped metrics, are one name in Ossie, which compares regular
  names without regard to case. The query compiler checks this for the whole model, because a
  reference would match either one.
- A field or a dataset-scoped metric has the name `source`, which the generated expressions
  use as the qualifier of a source column.
- The source of a dataset has the name of a temporary view of the query.

The query compiler checks each dataset that the query reads, with all its fields and metrics.
It raises `QueryError` for each error of Section 8 of the specification; `QueryError.code` is
the code, such as `E_NO_PATH`.

## Verbs

| Verb | Command | Result |
|---|---|---|
| `compile_ossie_wide_table_query(model, query)` | `compile-wide-table-query in.yaml --query query.json -o query.sql` | The Databricks SQL statements that answer a wide table query |
| `deploy_ossie_model_to_databricks(model, catalog=..., schema=...)` | `deploy in.yaml -o out/ --catalog main --schema sales` | A metric view file for each dataset, and the model rewritten to read the metric views |
| `flatten_ossie_dataset_to_metric_view(model, root=...)` | `flatten in.yaml --root orders -o orders.yaml` | One metric view whose source is the root dataset, with many-to-one joins folded in |
| `wrap_metric_view_in_ossie_model(name, view)` | `wrap view.yaml --name main.sales.orders -o out.yaml` | A one-dataset model whose source is the metric view |
| `convert_ossie_model_to_databricks(model)` | `to-databricks in.yaml -o out.yaml` | The model, unchanged |
| `convert_ossie_model_from_databricks(model)` | `from-databricks in.yaml -o out.yaml` | The model, with `sql` filled from the `DATABRICKS` entry |

Each verb takes YAML text (or a parsed mapping) and returns a `Result` with the output and a list
of warnings. The CLI writes each warning to stderr as `[CODE] at <path>: <message>`.

- `compile-wide-table-query` returns its statements as a list, in the order to run them. The CLI
  writes them to one SQL file, each statement followed by `;`.
- `deploy` returns `{relative path: YAML text}`: `metric_views/<dataset>.yaml` for the metric
  view `<catalog>.<schema>.<dataset>`, and `<model>.ossie.yaml`. The CLI writes the files to the
  output folder, and replaces existing files only with `--overwrite`. In the rewritten model,
  each field is the dimension of the same name, and each dataset-scoped metric evaluates
  `MEASURE(source.<metric>)` and keeps its `sql` when that expression reads only fields. With a
  `DATABRICKS` entry the view measure is that entry, so `sql` is kept only when its Databricks
  form equals the entry's (layout and identifier case aside); otherwise `sql` is dropped with a
  warning. Keys, relationships, model-scoped metrics, and metadata are unchanged, and must refer
  to members of the views. For dataset-scoped metrics, deploy replaces the Databricks alternative
  with the measure reference. It retains other SQL dialect alternatives when the Ossie validator can parse
  them and their column references resolve to exposed fields; expressions with subqueries (`IN`, `EXISTS`, scalar) or
  wildcards and non-SQL alternatives are omitted with a warning. Unparseable SQL alternatives
  are rejected by input validation. An `OSSIE_SQL_2026` entry is opaque and is omitted with a
  warning; use `sql` for the portable expression. Source columns are not exposed by the view,
  so alternatives that read them are also omitted with a warning.
  This reference check does not establish that every dialect can evaluate the Databricks view.
- `flatten` builds one metric view for a chosen root dataset. It folds each many-to-one (or
  one-to-one) step reachable from that root into nested `joins` — including the reverse of a
  `OneToMany` relationship when walking from the many side — exposes fields of the joined
  datasets as dimensions, and turns root dataset-scoped metrics plus reachable model-scoped
  metrics into measures. Flattening is semantically lossy: it fixes the grain at the root.
  Relationships that would fan out, dataset-scoped metrics outside the root view, and
  model-scoped metrics that do not read the root or that read a dataset outside the star, are
  omitted with `RELATIONSHIP_OMITTED` or `METRIC_OMITTED`. Join keys must be plain source
  columns. Prefer `deploy` with `compile-wide-table-query` when the full model grain must be
  preserved.
- `wrap` makes an existing metric view one dataset, also when the view joins several tables: its
  dimensions and measures are defined over the joined rows. It keeps every measure as
  `MEASURE(source.<measure>)`. It also writes `sql` for a measure when each input of the measure
  is a dimension of the metric view, the measure has no window, and no input comes from a
  `one_to_many` join. Parameters must have defaults; `sql` uses the defaults.
- `from-databricks` keeps an existing `sql`. Without one, `sql` is the translation of the
  `DATABRICKS` entry. Each entry of `nonportable_dialects` stays as it is. When the entry has
  no verified translation, the expression stays as it is, with the warning
  `PORTABLE_EXPRESSION_MISSING`. An expression with no `DATABRICKS` entry and no `sql` also gets
  that warning when one of its entries names a dialect Ossie does not know, such as a misspelled
  `DATABRICKS_SQL`; an entry of a known dialect, such as `ANSI_SQL`, is not read and not reported.

## Expression translation

The package translates `sql` to Databricks SQL (`deploy`, `compile-wide-table-query`), and a
`DATABRICKS` entry to OSSIE_SQL_2026 (`from-databricks`, `wrap`). It parses and prints
expressions with sqlglot, which rewrites some functions into forms with another meaning. So
the package translates an expression only when each function is in a verified list
(`expressions._PORTABLE`), and each entry has a row in `tests/test_expressions.py`. Without a
verified translation, `from-databricks` and `wrap` keep the original text with a warning, and
`deploy` and `compile-wide-table-query` raise `ConversionError`.

These constructs are rewritten:

| Ossie | Databricks |
|---|---|
| `AGG(m)` | `MEASURE(m)` |
| `TRUNC(x, d)` (numbers) | `CASE WHEN x < 0 THEN CEIL(x, d) ELSE FLOOR(x, d) END` |
| `EXTRACT(DAYOFYEAR FROM x)` | `EXTRACT(DOY FROM x)` |
| `DATEDIFF(day, a, b)` | `DATEDIFF(CAST(b AS DATE), CAST(a AS DATE))`, the days between two dates |
| `REGEXP_EXTRACT(s, p)` (whole match) | `REGEXP_EXTRACT(s, p, 0)` |
| `CURRENT_DATE` | `CURRENT_DATE()`, so that no column of that name captures it |
| `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY x)`, `PERCENTILE_DISC` | The same text |
| `TO_CHAR(x, 'YYYY-MM')`, `TO_DATE(s, 'DD/MM/YYYY')` (EXPERIMENTAL in Ossie) | `DATE_FORMAT(x, 'yyyy-MM')`, `TO_DATE(s, 'dd/MM/yyyy')` |

These have no verified translation. Where the Ossie specification leaves the meaning open, the
package does not choose one:

| Construct | Reason |
|---|---|
| `DATEDIFF(part, a, b)`, with a part other than `day` | The specification does not say whether it counts part boundaries or whole parts |
| `EXTRACT` and `DATE_PART` of `WEEK`, `DAYOFWEEK`, `SECOND` | The specification does not give the first week of a year, the number of the first day of a week, or whether a second has its fraction |
| `TRIM(s)`, `LTRIM(s)`, `RTRIM(s)` | The specification does not say which characters are whitespace |
| `GREATEST(x, y, ...)`, `LEAST(x, y, ...)` | The specification does not give the result when an argument is NULL |
| `REGEXP_LIKE`, `REGEXP_REPLACE`, `REGEXP_COUNT` | The specification does not give the regular expression syntax |
| `CURRENT_TIME`, the TIME type, the date part `MILLISECOND` | This version has no verified Databricks form |
| Databricks `DATEDIFF(DAY, a, b)`, with a unit | It counts whole 24-hour periods between two timestamps, and OSSIE_SQL_2026 has no such function |
| Databricks `INTERVAL`, and date parts and units that OSSIE_SQL_2026 does not have | No OSSIE_SQL_2026 form |

## Validation

The package does not implement Ossie checks. It loads `validation/validate.py` from the `ossie`
submodule and runs it on each Ossie model that it reads or writes. An invalid input raises
`ConversionError`. Installed wheels include the pinned Ossie validator and schema. To use a
different apache/ossie checkout, set `OSSIE_REPO` to its root directory. The package does not
validate metric views beyond their version.

## Compliance suites

- `tests/test_query.py` runs each case of the wide table suite (`compliance/wide_table`). A case
  that raises an error raises the code of the case. The statements of a case that returns rows
  are in `tests/fixtures/expected/query/<case>.yaml`. These tests compare SQL text; they do not
  run it. A case that depends on the column names of the JSON result binding (`executeJson`,
  apache/ossie#778) is skipped with its reason: a27 and a28, which return rows, and e29 and e30,
  which raise that binding's `E_NAME_COLLISION`. The spec does not require engines to support
  that binding (ossie-converters#481). The other `executeJson` cases raise an error of Section 8
  (e31), and run.
- `tests/wide_table_notebook.py` writes a notebook that runs the suite on Databricks:

  ```sh
  uv run python tests/wide_table_notebook.py wide_table_compliance.ipynb
  ```

  The notebook holds the data of the suite, the statements of each case that returns rows, and
  the expected rows. The skipped JSON-binding cases are not in it. Import it into a workspace and
  run all cells. It creates temporary views only. Each case runs over the data of the suite and
  over metric views that `deploy` wrote.
- `tests/test_compliance.py` runs each fixture of the portability ladder
  (`compliance/portability`) through `to-databricks` and `from-databricks`, and scores the
  result with the grader of the ladder.
- The CLI takes `<input> -o <output>`, as the interop harness calls each converter. The native
  format of this converter is an Ossie model file:

  ```yaml
  databricks:
    cwd: databricks
    toolchain: uv
    prepare: [uv, sync, --locked, --no-dev]
    import: [uv, run, --no-sync, ossie-databricks, from-databricks, '{input}', -o, '{output}']
    export: [uv, run, --no-sync, ossie-databricks, to-databricks, '{input}', -o, '{output}']
    output: file
  ```

## Limitations

- The package does not connect to a workspace. It writes metric view definitions and SQL, but
  does not run them.
- `compile-wide-table-query` raises the error of Section 8 for each query that the
  specification rejects, also when Databricks could answer the query (Section 9).
- The compiler knows an aggregate of a model-scoped metric by its function name. A user-defined
  aggregate function there raises `E_UNAGGREGATED_FINER_GRAIN_REFERENCE`. Make the function a
  dataset metric, and evaluate it with `AGG(dataset.metric)` in the model-scoped metric.
- `compile-wide-table-query` cannot evaluate a model-scoped metric that has no `sql`, or a
  dataset whose source is a query.
- A dataset with a field or a metric that has neither `sql` nor a `DATABRICKS` entry cannot be
  deployed or queried.
- The Ossie specification does not give the result type of `DATE_TRUNC` and `DATEADD`. The
  generated `DATE_TRUNC` and `DATEADD` calls return a TIMESTAMP, also for a DATE argument.
- A metric view definition that contains `$$` cannot be written in a `CREATE` statement.
- The package reads and writes metric view YAML version `1.1` only.

## Development

```sh
git submodule update --init
cd databricks
uv run pytest
uv run ruff check && uv run ruff format --check
```

`UPDATE_GOLDEN=1 uv run pytest` rewrites `tests/fixtures/expected/`. Review each difference.
