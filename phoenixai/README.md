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

# Apache Ossie converter for PhoenixAI Semantic Views

This converter writes an Ossie semantic model as the DDL of PhoenixAI Semantic Views: a SQL
script of `CREATE SEMANTIC VIEW` statements. Semantic Views are a PhoenixAI feature. PhoenixAI
is built on StarRocks, and the expressions in the DDL are StarRocks SQL. The script creates one
base Semantic View per dataset, one main Semantic View per group of related datasets, which
joins their base Semantic Views, and one helper view per dataset whose `source` is a query (see
[What is generated](#what-is-generated)).

This converter currently supports one direction, from Ossie to PhoenixAI; the reverse direction,
from PhoenixAI Semantic Views to Ossie, is not part of it. It reads only the document: it does
not connect to a server, and it does not run the DDL. What depends on the catalog, such as
whether a source and its columns exist, is checked by the server when the script runs (see
[Checks left to the server](#checks-left-to-the-server)).

The input is one Ossie `0.3.0.dev0` model document, which must pass the Ossie validator of the
pinned `ossie` submodule (see [Validation](#validation)).

[`CONVERSION.md`](CONVERSION.md) gives the detailed conversion rules with their examples.
[`RULES.md`](RULES.md) registers the converter's rules: the principles the output must meet, the
model of the conversion, and each rule with the principle it follows from and the tests that
cover it. `tests/test_rules.py`, part of `uv run pytest`, fails when a rule has no test.

Metrics follow Ossie's Layer 3 query semantics, the multi-dataset query interface of
[`wide_table_semantics.md`](https://github.com/apache/ossie/blob/main/core-spec/wide_table_semantics.md)
(a draft). A model-scoped metric that Layer 3 rejects is left out (see
[Metrics that Layer 3 rejects](#metrics-that-layer-3-rejects)), and query results differ from
Layer 3 in two ways (see
[Differences from Ossie query semantics](#differences-from-ossie-query-semantics)).

## Usage

```sh
ossie-phoenixai -i model.yaml -o model.sql [--catalog default_catalog] [--database ossie] [--view-database DB] [--debug]
```

```python
from ossie_phoenixai import convert_ossie_to_phoenixai

result = convert_ossie_to_phoenixai(yaml_text, catalog="default_catalog", database="sales")
result.sql  # the DDL script
result.warnings  # what was left out
```

| Option | Default | Meaning |
|---|---|---|
| `catalog` | `default_catalog` | The catalog of the Semantic Views and of the helper views |
| `database` | `ossie` | The database of the Semantic Views |
| `view_database` | none | The database of the helper views of query sources; without it, a dataset whose `source` is a query is left out |

The result is a DDL script and a list of warnings. Run the script in the order it is written,
which creates each object after the objects it reads (see [Creation order](#creation-order)),
and stop at the first error.

### Errors and warnings

The conversion fails as a whole in two cases only: the document is invalid (see
[Validation](#validation)), or no dataset in it converts. Both raise `ConversionError`; in the
second case the error lists the warnings that say why.

Otherwise the converter converts what it can. An element that cannot be converted is left out
with a warning, and so is everything that depends on it (`DEPENDENCY_OMITTED`); the rest still
converts. For example, in the model of [Conversion](#conversion) (`tests/fixtures/shop.yaml`),
let `orders` read a query instead of a table:

```yaml
    source: SELECT order_id, customer_id, amount FROM sales.orders WHERE amount > 0
```

Without `--view-database`, the dataset is left out, and with it the relationship, its metric
`revenue`, and the model-scoped metric `revenue_per_customer` that reads `revenue`:

```text
[SOURCE_UNSUPPORTED] at datasets[0].source: dataset 'orders' has a query source, which is created as a helper view; pass a view database (--view-database) to convert it. The dataset is left out
[DEPENDENCY_OMITTED] at relationships[0]: relationship 'orders_customer' is left out: it joins a dataset that is left out
[DEPENDENCY_OMITTED] at datasets[0].metrics[0]: metric 'orders.revenue' belongs to a dataset that is left out
[DEPENDENCY_OMITTED] at metrics[0]: metric 'revenue_per_customer' is left out: metric 'orders.revenue' is left out
```

The script still creates `shop__customers`. Each warning is `[CODE] at <path>: <message>`,
where the path is the element's place in the document. The CLI writes the warnings to stderr;
the Python API returns them in `result.warnings`.

When the document is invalid or cannot be converted, or a file cannot be read or written, the
CLI prints `error: <message>` and exits with 1. Any other exception is reported as an internal
error (a bug in the converter), with its traceback only under `--debug`.

### Validation

The package does not reimplement Ossie's validation. It loads `validation/validate.py` from the
`ossie` submodule and runs it on the input. Installed wheels include the pinned validator and
schema. To use another apache/ossie checkout, set `OSSIE_REPO` to its root directory. The
converter also rejects declared names that Ossie reads as one identifier, and a key, a
relationship column or a reference in another dialect that, compared without case, matches two
fields (see [How references resolve](CONVERSION.md#how-references-resolve)).

## Semantic View DDL in brief

This section introduces the parts of PhoenixAI's Semantic View DDL that the converter writes, so
that the output can be checked against the Ossie model. One small example runs through it: two
tables in the database `sales`. PhoenixAI's documentation (a preview) describes the DDL in full:
[Define Semantic Views](https://contextbase-preview.docs.phoenixdata.ai/semantic-sql-view.html#12-create-syntax) for `CREATE SEMANTIC VIEW`, and
[Safely combine Semantic Views with Semantic JOIN](https://contextbase-preview.docs.phoenixdata.ai/semantic-sql-query.html#3-safely-combine-semantic-views-with-semantic-join) for the semantic join.

`sales.orders`, keyed by `order_id`:

| `order_id` | `customer_id` | `amount` |
|---|---|---|
| `o1` | `c1` | 10 |
| `o2` | `c1` | 5 |

`sales.customers`, keyed by `customer_id`:

| `customer_id` | `region` |
|---|---|
| `c1` | EU |
| `c2` | US |

### Dimensions, metrics and grain

A Semantic View is a named set of dimensions and metrics over a relation, its source. A
dimension is a value of each source row, such as `order_id`: a scalar expression, with no
aggregate, window function or subquery. A metric aggregates source rows, such as
`SUM(amount)`, or combines metrics listed before it. The grain is the set of dimensions that
identifies one output row: with the grain `order_id`, a view over `orders` has one row for
`o1`, with a `revenue` of 10, and one for `o2`, with 5. The grain constrains the output rows
only: source rows that share a grain value are one view row, and its metrics aggregate all of
them.

A Semantic View is not a table or an ordinary view: `SELECT * FROM` one is rejected. A query
names the dimensions and metrics it reads (see
[Querying a Semantic View](#querying-a-semantic-view)).

### Defining a Semantic View

`CREATE SEMANTIC VIEW <name> ( <contract> ) AS <definition>` has two parts. The contract, in
parentheses, is what a query can see; the definition, after `AS`, is the semantic query that
computes it. This is the view the converter writes for `orders`, with the metric
`revenue` = `SUM(amount)`:

```sql
CREATE SEMANTIC VIEW `default_catalog`.`ossie`.`shop__orders` (
  description: 'ossie.model: "shop", ossie.dataset: "orders"'
  reaggregate: true
  entities:
    `order_id` PRIMARY,
    `customer_id` FOREIGN REFERENCES `default_catalog`.`ossie`.`shop__customers`.[`customer_id`]
  dimensions:
    `customer_id`,
    `order_id`
  metrics:
    `revenue`
) AS
grain: `order_id`
SELECT
  dimensions:
    `orders`.`customer_id` AS `customer_id`,
    `orders`.`order_id` AS `order_id`
  metrics:
    SUM(`orders`.`amount`) AS `revenue`
FROM `default_catalog`.`sales`.`orders` AS `orders`;
```

| Part | Meaning |
|---|---|
| `description: '...'` | Text on the view, or on one dimension or metric. The server stores it and does not interpret it |
| `reaggregate: true` | The view's mode: a query recomputes each metric from the source rows (see [Querying a Semantic View](#querying-a-semantic-view)) |
| `entities:` | Which dimensions identify a row of the view, and which reference another view (see [Entities](#entities)) |
| `dimensions:`, `metrics:` | The names a query can read. They are distinct within the view, compared without case, as object names in one database are. The converter writes no types; `CREATE` infers them from the definition |
| `grain:` | The dimensions that identify one output row; each is a dimension of the view |
| `SELECT dimensions: ... metrics: ...` | How each dimension and metric is computed from the source. They match the contract's in kind, name and order |
| `FROM <relation> AS <alias>` | The source: a table, an ordinary view or a Semantic View, but not a subquery. Every view a definition reads must exist before the view is created |

A group of several fields is written `[a, b]` and is always used whole; one field needs no
brackets.

### Entities

An entity says what a group of dimensions stands for, and every field of it is a dimension of
the view.

- `f PRIMARY`: `f` identifies one row of the view. It has exactly the fields of the grain, as
  `order_id` above.
- `f UNIQUE`: another group with at most one row for each value. A view without `PRIMARY` takes
  its grain as its row identity.
- `f FOREIGN REFERENCES v.[k]`: each non-`NULL` value of `f` matches exactly one row of the
  Semantic View `v`, where `k` is a whole `PRIMARY` or `UNIQUE` group of `v`, written as `v`
  declares it; `v` must exist already. Above, the `customer_id` of an order names one row of
  `shop__customers`.

Entities are declarations: the server relies on them and does not enforce them on the data.

### Querying a Semantic View

A query names the dimensions to group by, which it also declares as its grain, and the metrics
to compute:

```sql
grain: customer_id
SELECT dimensions: customer_id metrics: revenue
FROM `default_catalog`.`ossie`.`shop__orders`;
```

It returns one row: `c1`, with a `revenue` of 15. Because the view is `reaggregate: true`,
`revenue` is recomputed from the source rows at the query's dimensions, here the two orders of
`c1` (10 + 5), not by adding values already aggregated at the view's grain.

### Combining Semantic Views: the semantic join

A semantic join combines two Semantic Views along an entity that both sides reach: here the
`FOREIGN REFERENCES` from the `customer_id` of `orders` to the key of `customers`, and `ON`
names that pair of field groups (see
[Semantic JOIN](https://contextbase-preview.docs.phoenixdata.ai/semantic-sql-query.html#3-safely-combine-semantic-views-with-semantic-join)).
A definition over Semantic Views reads only the dimensions and metrics their contracts publish,
each as `alias.name`. With a view `shop__customers` that has the dimension `region` and the
metric `customer_count` = `COUNT(*)`:

```sql
grain: region
SELECT
  dimensions:
    c.region
  metrics:
    o.revenue,
    c.customer_count
FROM `default_catalog`.`ossie`.`shop__orders` AS o
FULL OUTER JOIN `default_catalog`.`ossie`.`shop__customers` AS c WITH SEMANTIC
  ON o.customer_id = c.customer_id;
```

| `region` | `revenue` | `customer_count` |
|---|---|---|
| EU | 15 | 1 |
| US | `NULL` | 1 |

The join first forms rows as an ordinary join of the same type. Each metric is then computed
over the rows of its own view: a row of a view counts once in each group, however many rows of
the other side it matches. `c1` has two orders, and `customer_count` is still 1 for EU: the join
does not multiply (fan out) a metric. A definition with a semantic join reads the metrics of its
sources and cannot aggregate the joined rows itself. With `FULL OUTER JOIN`, a value found on
one side only is still a group: US has no orders, so its `revenue` is `NULL`, the value of `SUM`
over no rows (a count gives 0). A main Semantic View is defined with this join.

### When results match Ossie

A query checks a view's grain on the rows it reads, when it builds that view's output rows. A
query with a semantic join builds the rows of each view it joins, so it checks their grains; a
query that reads metrics of one view alone, like the `customer_id` query above, recomputes them
from the source rows and checks no grain. When the data satisfies the declarations, query
results match Layer 3's, apart from the two differences in
[Differences from Ossie query semantics](#differences-from-ossie-query-semantics):

- each `primary_key` and `unique_keys` entry of the Ossie model is unique, with `NULL` counted as
  one value (for keys that hold `NULL`, see [Unique keys with `NULL`](#unique-keys-with-null));
- each relationship's many-side fields, when not `NULL`, match exactly one row of the one side.

### How the converter uses them

Each Ossie dataset becomes a Semantic View like `shop__orders`: its fields are the dimensions,
its keys the `PRIMARY` and `UNIQUE` entities and the grain, each relationship whose many side it
is a `FOREIGN REFERENCES` entity, and its metrics the metrics. Related datasets are combined in a
main Semantic View with the semantic join above. [Conversion](#conversion) gives the details.

## Conversion

This section says what the converter writes for an Ossie model, and why. Its examples start
from the model of the brief, `tests/fixtures/shop.yaml`: the datasets `orders` and `customers`
over the tables `sales.orders` and `sales.customers`, the relationship `orders_customer` from
`orders.customer_id` to the key of `customers`, the dataset-scoped metrics `revenue` =
`SUM(source.amount)` of `orders` and `customer_count` = `COUNT(*)` of `customers`, and one
model-scoped metric, `revenue_per_customer` = `AGG(orders.revenue) / AGG(customers.customer_count)`.
Each other example changes this model in one place.

Two rules hold for every view the converter writes:

- Every view is `reaggregate: true`, and no contract carries types (see
  [Defining a Semantic View](#defining-a-semantic-view)).
- An aggregate is computed in the base Semantic View of the one dataset whose rows it
  aggregates, over that dataset's source alone: no base Semantic View joins another dataset.

### What is generated

For the shop model, the script creates three Semantic Views: `shop__customers`, `shop__orders`
and `shop`.

#### Base Semantic Views

There is one base Semantic View per dataset. It reads only the dataset's source, publishes every
field as a dimension, declares the dataset's keys and the relationships whose many side the
dataset is as entities, and computes the metrics whose aggregates read only that dataset.
`shop__orders` is the view shown in [Defining a Semantic View](#defining-a-semantic-view).

#### Main Semantic Views

Relationships group the datasets into components: a component is a set of datasets connected
by relationships. `orders` and `customers` form one component. Each component of several
datasets has one main Semantic View, which joins the component's base Semantic Views with the
semantic join of the brief and publishes the component's fields and metrics, except the
[window metrics](CONVERSION.md#window-metrics):

```sql
CREATE SEMANTIC VIEW `default_catalog`.`ossie`.`shop` (
  description: 'Unlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "shop", ossie.component: ["customers","orders"]\n\n[relationship orders_customer] orders -> customers'
  reaggregate: true
  entities:
    [`customers__customer_id`, `region`, `orders__customer_id`, `order_id`] UNIQUE
  dimensions:
    `customers__customer_id` description: 'ossie.name: "customers.customer_id"',
    `region`,
    `orders__customer_id` description: 'ossie.name: "orders.customer_id"',
    `order_id`
  metrics:
    `customer_count`,
    `revenue`,
    `revenue_per_customer`
) AS
grain: [`customers__customer_id`, `region`, `orders__customer_id`, `order_id`]
SELECT
  dimensions:
    `customers`.`customer_id` AS `customers__customer_id`,
    `customers`.`region` AS `region`,
    `orders`.`customer_id` AS `orders__customer_id`,
    `orders`.`order_id` AS `order_id`
  metrics:
    `customers`.`customer_count` AS `customer_count`,
    `orders`.`revenue` AS `revenue`,
    `revenue` / `customer_count` AS `revenue_per_customer`
FROM `default_catalog`.`ossie`.`shop__customers` AS `customers`
FULL OUTER JOIN `default_catalog`.`ossie`.`shop__orders` AS `orders` WITH SEMANTIC ON `orders`.`customer_id` = `customers`.`customer_id`;
```

It shows three things:

1. **The join.** `FROM` joins the base Semantic Views with `FULL OUTER JOIN ... WITH SEMANTIC`
   along the relationship, so the groups of both sides are kept.
2. **The identity.** A main Semantic View has no key of its own: a row is one combination of
   the component's dimension values, so its one `UNIQUE` entity and its grain list all its
   dimensions.
3. **Two kinds of metrics.** `customer_count` and `revenue` are read from the base Semantic Views
   that compute them. `revenue_per_customer` combines metrics of two datasets, so it is computed
   here, from the two metrics listed before it (see
   [Where each metric is computed](CONVERSION.md#where-each-metric-is-computed)).

Both datasets have a field `customer_id`, and one view cannot publish two dimensions of one
name, so `shop` publishes them as `customers__customer_id` and `orders__customer_id` (see
[Generated names](CONVERSION.md#generated-names)).

A query of `shop` reads dimensions and metrics of both datasets:

```sql
grain: region
SELECT dimensions: region metrics: revenue, customer_count, revenue_per_customer
FROM `default_catalog`.`ossie`.`shop`;
```

| `region` | `revenue` | `customer_count` | `revenue_per_customer` |
|---|---|---|---|
| EU | 15 | 1 | 15 |
| US | `NULL` | 1 | `NULL` |

`revenue_per_customer` is recomputed from the two metrics at the query's dimensions: for EU,
15 / 1. US has no orders, so its `revenue` is `NULL`, and so is the ratio.

A component of one dataset has no main Semantic View: its base Semantic View computes all the
component's metrics, the model-scoped ones included, and is the view to query.

#### Helper views

A Semantic View cannot read a subquery. A dataset whose `source` is a query therefore gets a
helper view, an ordinary view of the query in the database `view_database`, which its base
Semantic View reads. With `orders` reading a query and `view_database` set to `ossie_src`:

```sql
CREATE VIEW `default_catalog`.`ossie_src`.`shop__orders__src` AS
SELECT order_id, customer_id, amount FROM `default_catalog`.`sales`.`orders` WHERE amount > 0;
```

`shop__orders` then reads `` FROM `default_catalog`.`ossie_src`.`shop__orders__src` AS `orders` ``.

#### View names

Let `M` be the model name and `X` a dataset name.

| Object | Name |
|---|---|
| Base Semantic View | `M__X` |
| Main Semantic View | `M` when the model has one component of several datasets, otherwise `M__component__R`, where `R` is the component's first dataset by name. Components of one dataset, which have no main Semantic View, do not count |
| Helper view | `M__X__src`, in `view_database` |

A generated name that is already taken gets a suffix (see
[Generated names](CONVERSION.md#generated-names)).

#### Creation order

The script creates each object after the objects it reads: the helper views first, then the
base Semantic Views, a view that a `FOREIGN REFERENCES` entity names before the view that names
it (`shop__customers` before `shop__orders`), then the main Semantic Views. Run it in that order
and stop at the first error: a later statement can read an object that a failed one did not
create.

`tests/fixtures/expected/` holds the complete DDL of each test model; `shop.sql` is the shop
model's, with the database `osi_base`.

### How the conversion runs

The converter works in ten steps; each step reads what the earlier ones set.
[Code layout](#code-layout) names the method of each step.

1. **Validate.** The document is read and checked by the pinned Ossie validator, then for
   declared names that Ossie reads as one identifier (see
   [How references resolve](CONVERSION.md#how-references-resolve)); either failure stops the
   conversion with `ConversionError`.
2. **Extensions.** Each `nonportable_extensions` entry gets a warning; extensions are not read.
3. **Datasets.** Each dataset's `source` is read (a table, or a query that becomes a helper
   view), then its fields' expressions, its keys and its grain.
4. **Relationships.** Each relationship is read as a reference from its many side to a declared
   key of the other side. A relationship that would join two datasets a second time is left
   out, so the relationships of a component form a tree: there is one way to match two
   datasets. `orders_customer` is a reference from `orders.customer_id` to the key of
   `customers`.
5. **Metric expressions.** Each metric's expression is read (see
   [Expressions](CONVERSION.md#expressions)).
6. **Components.** The datasets that convert are grouped into components; when none converts,
   the conversion stops with `ConversionError`. The shop model has one component, `customers`
   and `orders`.
7. **Binding.** Each metric's references are bound to fields, source columns or other metrics,
   and each aggregate gets its home, the dataset whose rows it aggregates. A model-scoped metric
   that Layer 3 rejects is left out here (see
   [Metrics that Layer 3 rejects](#metrics-that-layer-3-rejects)). `revenue_per_customer` reads
   `revenue`, at home in `orders`, and `customer_count`, at home in `customers`.
8. **Placement.** Each metric is placed in a base or a main Semantic View (see
   [Where each metric is computed](CONVERSION.md#where-each-metric-is-computed)): `revenue` in
   `shop__orders`, `customer_count` in `shop__customers`, `revenue_per_customer` in `shop`.
9. **Names.** The views are named, then the dimensions and metrics each view publishes (see
   [Generated names](CONVERSION.md#generated-names)): `customer_id` is `customers__customer_id` and
   `orders__customer_id` in `shop`.
10. **DDL.** The statements are written in [Creation order](#creation-order). The warnings are
    returned with the script.

### Detailed rules

[`CONVERSION.md`](CONVERSION.md) gives the detailed conversion rules, each with examples on the
shop model:

- [Mapping](CONVERSION.md#mapping): how datasets, sources, fields, keys and relationships become
  Semantic View DDL, and where each metric is computed.
- [Window metrics](CONVERSION.md#window-metrics): why a window metric stays in its base Semantic
  View, and how to query it.
- [Expressions](CONVERSION.md#expressions): what an expression becomes, which form is read, the
  allow-list, and the rewrites into StarRocks SQL.
- [Names](CONVERSION.md#names): generated names, their suffixes, and how references resolve.
- [Descriptions](CONVERSION.md#descriptions): the description lines that carry Ossie's
  descriptive properties.
- [Determinism](CONVERSION.md#determinism): why the output does not depend on the order of the
  document's arrays.
- [Worked examples of the scope rules](CONVERSION.md#worked-examples-of-the-scope-rules): the
  examples of [Scope](#scope) on the shop model.

## Scope

What the converter leaves to the server, which metrics it leaves out because Layer 3 rejects
them, what else it does not convert, and where query results differ from Layer 3.

### Checks left to the server

The converter reads no catalog. These checks need one, and the server makes them when the
script runs; a statement that does not pass one of them is rejected, with a message naming the
problem:

- that each `source` table, view or query can be read, and every column the expressions use
  exists in it;
- that a query `source` passes the analysis of its helper view's `CREATE VIEW`, and that
  `view_database` exists;
- that the fields of a `FOREIGN REFERENCES` entity have the types of the key they reference;
- that `AGG(source.measure)` names a metric of the `source`, which must be a
  `reaggregate: true` Semantic View for the metric to be read as a passthrough;
- that no object of the planned names exists already: the script uses plain `CREATE`;
- that every field in a grain has a type that can be grouped (see below).

**Types that cannot be grouped.** A field of type `JSON`, `BITMAP`, `HLL` or `PERCENTILE`
cannot be in a grain. A dataset without a key has all its fields in its grain, and so does a
main Semantic View, whose grain is all its dimensions: one such field in any dataset of a
component of several datasets makes the server reject the main Semantic View. Convert such a
field in its expression, for example `CAST(profile AS VARCHAR)` (see
[A field that cannot be grouped](CONVERSION.md#a-field-that-cannot-be-grouped)).

### Metrics that Layer 3 rejects

Layer 3 requires each aggregate of a model-scoped metric to aggregate the rows of one dataset,
the one its arguments read: its home (see
[Where each metric is computed](CONVERSION.md#where-each-metric-is-computed)). This is also
what lets the converter compute each aggregate in one base Semantic View. A model-scoped metric
that breaks this rule, or that Layer 3 rejects for another reason of its Section 5.2, is left
out with the warning `METRIC_UNDEFINED_BY_SPEC`, which names the Layer 3 error. In the shop
model:

| A model-scoped metric with | Example | Layer 3 error |
|---|---|---|
| A window function | `SUM(AGG(orders.revenue)) OVER (ORDER BY orders.order_id)` | `E_DEFERRED_WINDOWED_METRIC` |
| An aggregate whose arguments read several datasets | `COUNT(CASE WHEN customers.region = 'EU' THEN orders.order_id END)` | `E_AMBIGUOUS_MEASURE_GRAIN` |
| An aggregate whose `FILTER (WHERE ...)` reads a dataset its arguments do not | `COUNT(orders.order_id) FILTER (WHERE customers.region = 'EU')` | `E_AMBIGUOUS_MEASURE_GRAIN` |
| An aggregate whose arguments read no dataset, even in a model of one dataset | `COUNT(*)` | `E_AMBIGUOUS_MEASURE_GRAIN` |
| A field outside any aggregate | `CASE WHEN customers.region = 'EU' THEN COUNT(orders.order_id) END` | `E_UNAGGREGATED_FINER_GRAIN_REFERENCE` |

A dataset-scoped metric has its own dataset as its home whatever its expression, so the shapes
above are accepted in one (a window: see [Window metrics](CONVERSION.md#window-metrics)). See
[A metric that Layer 3 rejects](CONVERSION.md#a-metric-that-layer-3-rejects) for an example.

### Limitations

Each of these leaves the element out with a warning, and everything that depends on it with
`DEPENDENCY_OMITTED` (see [Errors and warnings](#errors-and-warnings)). They are listed in the
order of the conversion steps.

- A `source` that names no database, such as `orders`, that has more than three parts, or that
  is neither a table name nor a query is left out (`SOURCE_UNSUPPORTED`), and so is a query
  `source` without `view_database`, one that is not a single query, and one that reads a
  one-part table name that is not one of its CTEs.
- A field is left out (`UNSUPPORTED_REFERENCE`) when it has an aggregate, a window function or a
  subquery, which a Semantic View dimension cannot contain, or when it reads a qualified column
  (possible only in a `STARROCKS` entry): a field reads only its own dataset's source.
- A key that names a field that is left out is not declared (`KEY_DROPPED`); a dataset whose
  keys are all dropped takes all its fields as its grain.
- A dataset none of whose fields converts is left out (`DATASET_OMITTED`): its base Semantic
  View would have no dimension.
- A relationship is left out (`RELATIONSHIP_OMITTED`) when the fields it references are not a
  primary or unique key that the dataset declares, when it names a field twice in
  `from_columns` or `to_columns`, when it relates a dataset to itself, and when it joins two
  datasets that relationships earlier in name order already join (a cycle, or a second path).
- A metric is left out (`UNSUPPORTED_METRIC`, `UNSUPPORTED_REFERENCE`) when it reads datasets
  of different components, when it nests aggregates or windows, when it contains a subquery or
  no aggregate at all, or when it refers to anything other than the references listed in
  [What an expression becomes](CONVERSION.md#what-an-expression-becomes).

### Differences from Ossie query semantics

The views are designed so that queries give the values Layer 3 defines for the groups that
Layer 3 returns (principle P1 of [`RULES.md`](RULES.md)), with two differences.

**Extra groups.** In Layer 3 the groups come only from the rows of the datasets that the
requested metrics aggregate (Section 6.1). A main Semantic View joins its base Semantic Views
with `FULL OUTER JOIN ... WITH SEMANTIC`, so it also returns groups for dimension values that no
metric row reaches, such as US in the shop model, which has no orders. A metric is `NULL` in
such a group (0 for a count). Layer 3's own way to get such groups is to add a metric of the
dimension's dataset to the query, such as `customer_count`; the main Semantic View returns them
whether or not the query asks for it. The description of every main Semantic View says so, in
the line `Unlike Ossie Layer 3, this view also returns groups that no row of a metric's dataset
reaches, ...` (see [Descriptions](CONVERSION.md#descriptions)).

**One-to-many grouping.** Layer 3 attaches a dimension to a metric only along steps from the
many side to the one side of a relationship, or either way for `OneToOne` (Section 4). A count
of customers by order goes from the one side to the many side, so Layer 3 rejects it with
`E_NO_PATH`. A Semantic View answers it (see
[Extra groups and one-to-many grouping](CONVERSION.md#extra-groups-and-one-to-many-grouping)
for both differences in queries of `shop`).

A window metric of a component of several datasets is not published by the main Semantic View,
so a query that groups it by another dataset's fields has no counterpart in the views (see
[Window metrics](CONVERSION.md#window-metrics)).

These results hold when the data satisfies the declarations (see
[When results match Ossie](#when-results-match-ossie)). Data that Ossie accepts can still break
one of them:

#### Unique keys with `NULL`

Ossie reads a unique key as SQL does: rows with a `NULL` in the key may repeat it. A Semantic
View `UNIQUE` entity counts `NULL` as one value, so such rows break the declared entity. Let
`customers` declare the unique key `[email]`, and let `c1` and `c2` both have a `NULL` email.
What a query gives depends on how it reads the key:

| Query | Result |
|---|---|
| Reads metrics of one base Semantic View alone, with no semantic join, such as `customer_count` by `region` from `shop__customers` | Unaffected: the metrics are recomputed over the source rows |
| Reads a main Semantic View, and the key is the grain of a base Semantic View, as `email` would be if `customers` declared no primary key | Rejected by the server: the grain check finds two rows with the `email` `NULL` |
| Reads a main Semantic View whose semantic join matches on the key, which is a `UNIQUE` entity other than the grain, as when a relationship references `email` | Can differ from Layer 3 |

Declare unique keys on fields that cannot be `NULL`.

## Development

### Running the checks

From the repository root:

```sh
git submodule update --init
cd phoenixai
uv run pytest
uv run ruff check && uv run ruff format --check
```

`UPDATE_GOLDEN=1 uv run pytest` rewrites the goldens in `tests/fixtures/expected/`; review each
difference.

The interop harness of this repository runs `ossie-phoenixai -i <input> -o <output>` with the
default options.

### Code layout

| File | What it holds |
|---|---|
| `convert.py` | `convert_ossie_to_phoenixai` and the conversion itself, in the steps of [How the conversion runs](#how-the-conversion-runs) |
| `expressions.py` | Reading an expression (portable or `STARROCKS`), the allow-list, the rewrites into StarRocks forms, and rendering with nodes replaced |
| `model.py` | The state of one conversion: datasets, fields, keys, relationships, metrics and their aggregates, each with its document path and an `omitted` mark |
| `sql.py` | Back-quoted identifiers, string literals, name folding (`key`), and the description lines |
| `properties.py` | How each property of the Ossie schema is handled: mapped, warned, or structural |
| `_ossie.py` | The only access to the pinned Ossie checkout: its YAML loader and its validator |
| `result.py` | `Result`, `ConversionWarning`, `WarningCode` and `ConversionError` |
| `cli.py` | The `ossie-phoenixai` command |
| `__init__.py` | The public API |

`hatch_build.py` (next to `pyproject.toml`) copies the validator and the schema of the pinned
checkout into the wheel, so an installed package needs no checkout.

`convert_ossie_to_phoenixai` calls `_ossie.check`; then `_Converter.run` in `convert.py` runs
the rest of the steps of [How the conversion runs](#how-the-conversion-runs) in order, one
method each:

1. Validate: `_ossie.check` (in `convert_ossie_to_phoenixai`), then `_check_identifiers`
2. Extensions: `_warn_extensions`
3. Datasets: `_read_datasets`
4. Relationships: `_read_relationships`
5. Metric expressions: `_read_metrics`
6. Components: `_components`
7. Binding: `_bind_metrics`
8. Placement: `_place`
9. Names: `_name`
10. DDL: `_render`

Boundaries that `tests/test_architecture.py` checks:

- Modules import downward only: `result` ← `sql` ← `expressions` ← `model` ← `convert` ←
  `cli`, `__init__`.
- The conversion reads only the document and its options: no module imports the network, the
  clock or randomness, and only `_ossie.py` reads the environment, for `OSSIE_REPO`.
- The Ossie validator and YAML loader are reached only through `_ossie.py`.

Coding conventions:

- sqlglot parses; what the DDL may contain is decided by the allow-list in `expressions.py`,
  and the StarRocks spellings by its own generator there, not by sqlglot's StarRocks printer.
- Every name in the DDL, and every literal the converter writes itself (descriptions), goes
  through `sql.py`; a literal inside an expression is printed by the generator in
  `expressions.py`.
- A step never removes an element: it marks it `omitted` with one warning, and a later step
  that finds an omitted dependency leaves out the dependent with `DEPENDENCY_OMITTED`.
- Every node of a parsed expression is numbered when it is read; rendering replaces nodes by
  number, never by searching the text.
- Elements are processed in name order (`order`: case-folded, then as written), so the output
  does not depend on the order of the document's arrays.
- The SQL of the views is written only in the DDL step.

What the output must satisfy, and why each mapping rule holds, is in [`RULES.md`](RULES.md);
this section does not restate it.

### Tests

Each test file in `tests/` checks one kind of thing:

| File | What it checks |
|---|---|
| `test_convert.py` | One test per mapping rule |
| `test_expressions.py` | One row per allow-listed construct, and one per refusal |
| `test_cli.py` | The `ossie-phoenixai` command: arguments, encoding, warnings and errors |
| `test_goldens.py` | The DDL and warnings of each model in `tests/fixtures/`, and of the pinned checkout's TPC-DS example and spec "Complete Example" (each source rewritten from `<db>.public.<table>` to `<db>.<table>`) |
| `test_examples.py` | Every document of the pinned checkout's `examples/` and portability ladder (`compliance/portability/`) converts with the warnings listed there, or fails for the reason given there |
| `test_order_independence.py` | Reordering the arrays of every model leaves the DDL and the warnings unchanged |
| `test_structure.py` | The script of every document that `test_goldens.py` and `test_examples.py` convert, and of models with colliding names and composite references, meets the structural constraints the server checks when it creates the views; `ddl.py` reads the scripts |
| `test_properties.py` | Every property of the pinned Ossie schema is declared in `properties.py` |
| `test_rules.py` | Every rule of [`RULES.md`](RULES.md) is covered by a test, and every test covers a rule; `conftest.py` records which rules each test covers |
| `test_architecture.py` | The modules' imports follow the layering and the boundaries in [Code layout](#code-layout) |
| `test_readme.py` | The file table of [Code layout](#code-layout) lists every module |
| `test_readme_examples.py` | The DDL and the warnings that `README.md` and `CONVERSION.md` quote are the output of `tests/fixtures/shop.yaml`, of small variants of it, and of `tests/fixtures/keys.yaml` |
