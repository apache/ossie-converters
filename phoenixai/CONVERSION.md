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

# Conversion rules of the PhoenixAI converter

This file gives the detailed rules by which the converter writes an Ossie model as PhoenixAI
Semantic View DDL. The README introduces the concepts, in
[Semantic View DDL in brief](README.md#semantic-view-ddl-in-brief), and the overall shape of the
output, in [What is generated](README.md#what-is-generated). [`RULES.md`](RULES.md) registers
each rule with the principle it follows from and the tests that cover it.

The examples change the shop model of [Conversion](README.md#conversion)
(`tests/fixtures/shop.yaml`) in one place each, and are converted with the default options.
`tests/test_readme_examples.py` checks that the DDL and the warnings quoted here are the
converter's output.

## Mapping

How each part of an Ossie model becomes Semantic View DDL, from the datasets up to the metrics.

### Datasets and sources

Each dataset becomes a base Semantic View `M__X`, which reads the dataset's `source`:

| `source` | Read as |
|---|---|
| `db.table` | `` `default_catalog`.`db`.`table` `` |
| `catalog.db.table` | `` `catalog`.`db`.`table` `` |
| `{kind: table, identifier: [...]}` | The table those parts name, as in the two rows above; a `.` within a part is part of the name |
| A query | The helper view `M__X__src` (see [Helper views](README.md#helper-views)) |

A string `source` is a query when its first token after any comments is `SELECT`, `WITH` or `(`. In
the helper view, each two-part table name in the query is written as `default_catalog.db.table`,
and CTE names are left as written. When the query ends in a comment, the statement's `;` goes
on a new line so that the comment does not hide it. Other sources are left out (see
[Limitations](README.md#limitations)).

### Fields and keys

Each field becomes a dimension of its base Semantic View, computed by its expression over the
source (see [Expressions](#expressions)). The keys say what identifies a row of the view:

| Ossie | Base Semantic View |
|---|---|
| `primary_key` | The `PRIMARY` entity, and the grain |
| Each `unique_keys` entry | A `UNIQUE` entity; a key with the same fields as another key is declared once |
| No key | One `UNIQUE` entity over all the fields, which are also the grain |

Without a primary key, the grain is the unique key of fewest fields, ties broken by the sorted
field names. `orders` in `tests/fixtures/keys.yaml` has no primary key and the unique keys
`[tenant_id, order_id]` and `[order_no]`, so its grain is `order_no`:

```sql
  entities:
    [`tenant_id`, `order_id`] UNIQUE,
    `order_no` UNIQUE,
    `tenant_id` FOREIGN REFERENCES `default_catalog`.`ossie`.`erp__tenants`.[`tenant_id`]
  dimensions:
    `order_id`,
    `order_no`,
    `tenant_id`
  metrics:
) AS
grain: `order_no`
```

A dataset without a key is identified by all its fields. Without its `primary_key`, `orders` of
the shop model has the entity `` [`customer_id`, `order_id`] UNIQUE `` and the grain
`` [`customer_id`, `order_id`] ``. Its metrics still aggregate every source row, as in Ossie: if
`sales.orders` held the row `o1`, `c1`, 10 twice, the view would have one row for `c1`, `o1`,
with a `revenue` of 20.

### Relationships

A relationship becomes three things: a `FOREIGN REFERENCES` entity of its many side that names
the one side's key, the semantic join of the main Semantic View, and a `[relationship ...]`
section of the main Semantic View's description (see [Descriptions](#descriptions)).
`orders_customer` is the entity
`` `customer_id` FOREIGN REFERENCES `default_catalog`.`ossie`.`shop__customers`.[`customer_id`] ``
of `shop__orders`, and the `ON` of `shop`.

The cardinality decides which side is the many side:

| `cardinality` | Reference |
|---|---|
| `ManyToOne` (default) | The `from` fields reference the `to` key, the pairs written in the order the key declares its fields |
| `OneToMany` | The `to` fields reference the `from` key |
| `OneToOne` | The `from` fields reference the `to` key or, when the `to` fields are not a declared key, the other way round |

The referenced fields must be a declared primary or unique key; otherwise the relationship is
left out (see [Limitations](README.md#limitations)).

### Where each metric is computed

The home of an aggregate is the dataset whose rows it aggregates: the dataset its arguments
read or, in a dataset-scoped metric, its own dataset. Each aggregate is computed in its home's
base Semantic View, since a semantic join reads the metrics of its sources and cannot aggregate
the joined rows. In a component of one dataset, every metric is computed in its base Semantic
View. In a component of several datasets, the first of these cases that applies places a
metric:

1. **A window metric**, or a model-scoped metric that reads one: the base Semantic View of the
   window's dataset only (see [Window metrics](#window-metrics)).
2. **A dataset-scoped metric**: the base Semantic View of its dataset. `revenue` is
   `` SUM(`orders`.`amount`) AS `revenue` `` in `shop__orders`.
3. **A model-scoped metric with one home**, which reads only metrics of that home's base
   Semantic View: that base Semantic View. `avg_order` =
   `AGG(orders.revenue) / COUNT(orders.order_id)` is
   `` `revenue` / COUNT(`orders`.`order_id`) AS `avg_order` `` in `shop__orders`.
4. **Any other model-scoped metric**: the main Semantic View. There, `AGG(dataset.metric)`
   reads the metric that the main Semantic View publishes, and each other aggregate is a helper
   metric `<metric>__part<k>` of its home's base Semantic View, numbered in the order of the
   expression. `revenue_per_customer` reads two metrics: in `shop` it is
   `` `revenue` / `customer_count` AS `revenue_per_customer` ``.

`orders_per_customer` = `COUNT(orders.order_id) / COUNT(customers.customer_id)` falls under
case 4 too, with two aggregates instead of two metrics. Each becomes a helper metric of its
home's base Semantic View: `shop__orders` computes
`` COUNT(`orders`.`order_id`) AS `orders_per_customer__part1` ``, `shop__customers` computes
`` COUNT(`customers`.`customer_id`) AS `orders_per_customer__part2` ``, and `shop` divides one
by the other:

```sql
    `orders`.`orders_per_customer__part1` / `customers`.`orders_per_customer__part2` AS `orders_per_customer`,
```

The main Semantic View publishes every metric of the component except the window metrics: a
metric computed in a base Semantic View, such as `avg_order`, is read there as
`` `orders`.`avg_order` AS `avg_order` ``. A model-scoped metric with an aggregate that reads
several datasets has no home; Layer 3 rejects it (see
[Metrics that Layer 3 rejects](README.md#metrics-that-layer-3-rejects)).

### Descriptive properties and extensions

`description`, `display_name`, `label`, `dimension.is_time`, `datatype`, `extended_metadata` and
`ai_context` are written into the descriptions of the views, dimensions and metrics (see
[Descriptions](#descriptions)). `nonportable_extensions` are ignored with a warning, whatever
the vendor (`PHOENIXAI` included).

## Window metrics

A window metric is a dataset-scoped metric with a window function. Add one to `orders`:
`revenue_rank` = `RANK() OVER (ORDER BY SUM(source.amount) DESC)`. `shop__orders` computes it:

```sql
    RANK() OVER (ORDER BY SUM(`orders`.`amount`) DESC NULLS FIRST) AS `revenue_rank`
```

The main Semantic View does not publish it, and the converter says so:

```text
[WINDOW_NOT_IN_MAIN_VIEW] at datasets[0].metrics[1]: metric 'orders.revenue_rank' has a window function, so it is computed only in the base Semantic View of dataset 'orders' and the main Semantic View does not publish it: there the FULL OUTER JOIN adds groups that would change the window's values. It can be grouped only by the fields of 'orders'
```

**Why only the base Semantic View.** A window runs over the groups it sees. Grouped by
`customer_id` in `shop__orders`, `revenue_rank` sees the customers that have orders: `c1`, with
a `revenue` of 15, ranked 1. If `shop` published it, its `FULL OUTER JOIN` would add a group for
`c2`, which has no orders. That group's `revenue` is `NULL`, which `DESC NULLS FIRST` ranks
first (`NULLS FIRST` is the Ossie order, see [Rewrites](#rewrites)):

| Customer | `revenue` | `revenue_rank` in `shop__orders` | If `shop` published it |
|---|---|---|---|
| `c1` | 15 | 1 | 2 |
| `c2` | `NULL` | no row | 1 |

The added group would change the rank of `c1` from 1, its rank over the groups of `orders` as
in Ossie, to 2. So a window metric is computed in the base Semantic View of its dataset only,
and it can be grouped only by the fields of its own dataset.

**Querying a window metric.** A query of a window metric must select every dimension the window
reads, its `PARTITION BY` and `ORDER BY` fields; otherwise the server rejects it with
`metric '<name>' requires dimensions [...]`. `customer_order_rank` =
`RANK() OVER (PARTITION BY customer_id ORDER BY SUM(source.amount) DESC)` is

```sql
    RANK() OVER (PARTITION BY `customer_id` ORDER BY SUM(`orders`.`amount`) DESC NULLS FIRST) AS `customer_order_rank`,
```

so a query by `order_id` must also select `customer_id`:

```sql
grain: [customer_id, order_id]
SELECT dimensions: customer_id, order_id metrics: customer_order_rank
FROM `default_catalog`.`ossie`.`shop__orders`;
```

| `customer_id` | `order_id` | `customer_order_rank` |
|---|---|---|
| `c1` | `o1` | 1 |
| `c1` | `o2` | 2 |

**Metrics that read a window metric.** A model-scoped metric that reads a window metric through
`AGG`, and otherwise only that metric's dataset, is computed with it in the same base Semantic
View. One that also reads an aggregate or metric of another dataset is left out: no view
computes both. `rank_share` = `AGG(orders.revenue_rank) / AGG(customers.customer_count)` gives:

```text
[UNSUPPORTED_METRIC] at metrics[1]: metric 'rank_share' is left out: it reads a window metric, which is computed only in the base Semantic View of its dataset, together with aggregates or metrics of other datasets; no view computes both
```

**What a window can read.** Outside its aggregates, a window reads fields, as the dimensions of
the view that computes it (`customer_id` above), never source columns. The window's function
reads aggregates and metrics: a field there outside an aggregate, as in
`SUM(v) - LAG(v) OVER (ORDER BY d)`, leaves the metric out (`UNSUPPORTED_REFERENCE`).

## Expressions

### What an expression becomes

An expression in the DDL reads the view's source or the metrics before it. Add to the shop
model the fields `net_amount` = `amount - COALESCE(discount, 0)` and
`label` = `order_id || '-' || customer_id` of `orders`, the metric `net_revenue` =
`SUM(net_amount)` of `orders`, and the model-scoped metric `net_per_customer` =
`SUM(orders.net_amount) / AGG(customers.customer_count)`. `shop__orders` computes:

```sql
    CONCAT(CONCAT(`orders`.`order_id`, '-'), `orders`.`customer_id`) AS `label`,
    `orders`.`amount` - COALESCE(`orders`.`discount`, 0) AS `net_amount`,
    `orders`.`order_id` AS `order_id`
  metrics:
    SUM((`orders`.`amount` - COALESCE(`orders`.`discount`, 0))) AS `net_revenue`,
    SUM(`orders`.`amount`) AS `revenue`,
    SUM((`orders`.`amount` - COALESCE(`orders`.`discount`, 0))) AS `net_per_customer__part1`
```

and `shop` computes:

```sql
    `orders`.`net_per_customer__part1` / `customer_count` AS `net_per_customer`,
```

- A column of a field is qualified with the dataset: `` `orders`.`amount` ``.
- A metric that reads a field reads the field's expression over the source, not the dimension:
  `net_revenue` aggregates source rows, and so does the helper metric of `net_per_customer`.
- `AGG(customers.customer_count)` is written as `customer_count`, the name of that metric in
  the view that computes `net_per_customer`.
- `||` is written as `CONCAT`, one of the [Rewrites](#rewrites).

Every reference is replaced in this way, in a portable text and in a `STARROCKS` text alike:

| Where | Reference | Written as |
|---|---|---|
| Field | `column` | `` `X`.`column` `` |
| Dataset-scoped metric | `field` | The field's expression over `X` |
| Dataset-scoped metric | `source.column` | `` `X`.`column` `` |
| Dataset-scoped metric | `AGG(source.measure)` | `` `X`.`measure` ``: the metric `measure` of the source, which must be a Semantic View, read as a passthrough |
| Window of a dataset-scoped metric | `field` | The field's dimension in the view that computes the window |
| Model-scoped metric | `dataset.field` | The field's expression over that dataset's source |
| Model-scoped metric | `AGG(dataset.metric)` | The metric's name in the view that computes the referencing metric |

### Which form is read

For each field and metric, the converter takes:

1. its `STARROCKS` entry in `nonportable_dialects`, kept as written except that its references
   and aggregates are replaced. If sqlglot cannot read the text, or cannot locate a reference or
   an aggregate in it (it records no position for some calls, such as `max_by` and
   `string_agg`), the converter warns (`NOT_TRANSLATED`) and takes the next form;
2. else the portable `sql` (`OSSIE_SQL_2026`), translated to StarRocks SQL;
3. else an `ANSI_SQL` entry, which Ossie does not define, read as `OSSIE_SQL_2026`, with one
   warning per document (`ANSI_SQL_READ_AS_OSSIE`).

A field or metric with none of these is left out (`NO_EXPRESSION`); other dialects are not
translated. An `OSSIE_SQL_2026` entry in `nonportable_dialects` is one of them: Ossie gives it
no meaning, like any other entry there.

The order follows two rules of the spec. Only the top-level `sql` is portable, and an entry in
`nonportable_dialects` never stands in for it (`spec.md`, Expression Object): an entry is not
what other consumers read, and Ossie gives it no meaning. An implementation may still read an
entry in a dialect it chooses, or ignore it (`spec.md`, Dialects), as long as it chooses
deterministically (`expression_language.md`, Dialect Extensions). The converter chooses two: a
`STARROCKS` entry, which is written for the engine that runs the view, before `sql`; and an
`ANSI_SQL` entry only when there is no `sql`, as OST does, with a warning, since reading it as
`OSSIE_SQL_2026` is the converter's assumption.

### The allow-list

The translation parses with sqlglot's default dialect, as the Ossie validator does for
`OSSIE_SQL_2026` and `ANSI_SQL`, and writes StarRocks SQL. It writes an expression only when
every function and construct in it is on an allow-list, each entry of which has a row in
`tests/test_expressions.py`. The list also names the arguments each construct may carry: a
construct with another argument, such as `DATE_TRUNC` with a time zone or a window with a
`GROUPS` frame, is not on it. Anything else is left out with the warning `NOT_TRANSLATED` rather
than approximated.

| Allowed | |
|---|---|
| Operators | `+ - * / %`, comparisons, `AND OR NOT`, `BETWEEN`, `IN`, `[NOT] LIKE` and `[NOT] ILIKE` with a string-literal pattern that has no backslash, `IS [NOT] NULL`, `IS [NOT] DISTINCT FROM`, `CASE` |
| Conditionals | `IF`, `IFF`, `COALESCE`, `NVL`, `IFNULL`, `NULLIF`, `NVL2`, `ZEROIFNULL`, `NULLIFZERO` |
| Casts | `CAST` to `VARCHAR`/`STRING` (without a length), `INT`/`INTEGER`, `BIGINT`, `DECIMAL(p, s)`/`NUMERIC(p, s)`, `DOUBLE`/`FLOAT`, `BOOLEAN`, `DATE`, `TIMESTAMP`/`TIMESTAMP_NTZ`; `DATE '...'`, `TIMESTAMP '...'` and `TIMESTAMP_NTZ '...'` literals |
| Strings | `\|\|`, `LENGTH`, `LOWER`, `UPPER`, `LEFT`, `RIGHT`, `SUBSTRING`, `REPLACE`, `STARTSWITH`, `ENDSWITH` |
| Numbers | `ROUND`, `TRUNC`, `ABS`, `FLOOR`, `CEIL`/`CEILING`, `SIGN`, `MOD`, `POWER`, `SQRT`, `EXP`, `LN`, `LOG(base, x)`, `LOG10` |
| Dates | `YEAR`, `QUARTER`, `MONTH`, `DAY`, `DAYOFYEAR`, `HOUR`, `MINUTE`, `SECOND` and `EXTRACT` of these, `DATE_TRUNC` (or `TIMESTAMP_TRUNC(t, part)`) to year, quarter, month, day, hour, minute or second (without a time zone), `DATEDIFF(day, start, end)`, `CURRENT_DATE`, `CURRENT_TIMESTAMP` |
| Aggregates | `SUM`, `COUNT`, `COUNT(*)`, `COUNT(DISTINCT x)`, `SUM(DISTINCT x)`, `AVG`, `MIN`, `MAX` (each also with `FILTER (WHERE ...)`), `STDDEV`, `STDDEV_SAMP`, `STDDEV_POP`, `VARIANCE`, `VAR_SAMP`, `VAR_POP`, `APPROX_COUNT_DISTINCT` |
| Windows | `ROW_NUMBER`, `RANK`, `DENSE_RANK`, `NTILE`, `PERCENT_RANK`, `CUME_DIST`, `LAG`, `LEAD`, `FIRST_VALUE`, `LAST_VALUE`, and the aggregates, with `PARTITION BY`, `ORDER BY` and a `ROWS` frame, or a `RANGE` frame bounded by `UNBOUNDED` or `CURRENT ROW`; not `DISTINCT` inside a window aggregate |

### Rewrites

Constructs that StarRocks spells or evaluates differently are rewritten, as `||` is in `label`
above; a row of `tests/test_expressions.py` pins each rewrite:

| Ossie | StarRocks |
|---|---|
| `a [NOT] ILIKE b` | `LOWER(a) [NOT] LIKE LOWER(b)`: StarRocks has no `ILIKE` operator |
| `a IS NOT DISTINCT FROM b`, `a IS DISTINCT FROM b` | `a <=> b`, `NOT a <=> b`: the StarRocks null-safe comparison |
| `IFF(c, a, b)`, `IFNULL(a, b)`, `NVL(a, b)`, `NVL2(a, b, c)`, `ZEROIFNULL(a)`, `NULLIFZERO(a)` | `IF(c, a, b)`, `COALESCE(a, b)`, `COALESCE(a, b)`, `CASE WHEN NOT a IS NULL THEN b ELSE c END`, `COALESCE(a, 0)`, `NULLIF(a, 0)`: forms that StarRocks has |
| `ORDER BY x` in a window | `ORDER BY x NULLS LAST`, and `x DESC NULLS FIRST` for `DESC`: Ossie sorts `NULL` as the largest value, StarRocks first for `ASC`. Every item says where `NULL`s go |
| `LENGTH(s)` | `CHAR_LENGTH(s)`: StarRocks `LENGTH` counts bytes |
| `a \|\| b` | `CONCAT(a, b)`: StarRocks reads `\|\|` as `OR` by default |
| `STDDEV(x)`, `VARIANCE(x)` | `STDDEV_SAMP(x)`, `VAR_SAMP(x)`: StarRocks `STDDEV` and `VARIANCE` are the population forms |
| `TRUNC(x[, d])` | `TRUNCATE(x, d)`, with `d` 0 when omitted. `d` must be a numeric literal: `TRUNC(date, 'month')` truncates a date in some SQL dialects, while StarRocks `TRUNCATE` is numeric, so it is not translated |
| `LOG10(x)` | `LOG(10, x)`: StarRocks `LOG` with one argument is the natural logarithm |
| `EXTRACT(YEAR FROM d)` | `YEAR(d)`, and so for the other parts. `EXTRACT(SECOND FROM t)` is the whole second, as Ossie's `SECOND(t)` (0-59) and StarRocks `SECOND(t)` |
| `DATEDIFF(day, start, end)` | `DATEDIFF(end, start)`, the difference of the two dates' day numbers |
| Spelling only | The StarRocks name of the same construct: the cast types `STRING`→`VARCHAR`, `INTEGER`→`INT`, `NUMERIC(p, s)`→`DECIMAL(p, s)`, `FLOAT`→`DOUBLE`, `TIMESTAMP` and `TIMESTAMP_NTZ`→`DATETIME`; the literals `DATE '...'`, `TIMESTAMP '...'` and `TIMESTAMP_NTZ '...'`→`CAST('...' AS DATE)` or `CAST('...' AS DATETIME)`; `STARTSWITH`/`ENDSWITH`→`STARTS_WITH`/`ENDS_WITH`; `CEILING`→`CEIL`; `MOD(a, b)`→`a % b`; `TIMESTAMP_TRUNC(t, part)`→`DATE_TRUNC('part', t)`; `CURRENT_DATE`, `CURRENT_TIMESTAMP`→`CURRENT_DATE()`, `CURRENT_TIMESTAMP()` |

### Caveats

A `LIKE` or `ILIKE` pattern must be a string literal without a backslash. Ossie defines only the
`%` and `_` wildcards, so a backslash in an Ossie pattern is an ordinary character, while
StarRocks reads it as an escape character: `a LIKE 'a\_b'` matches `a\xb` in Ossie but only
`a_b` in StarRocks. A pattern that is a column or an expression may hold a backslash at run
time, so it is left out too (`NOT_TRANSLATED`). A `STARROCKS` entry is kept as written.

Some constructs need no rewrite: `/` is true division in StarRocks as in Ossie (integer operands
are divided as `DOUBLE`), StarRocks `ROUND` breaks ties half away from zero as Ossie's does
(exactly for `DECIMAL`; for `DOUBLE`, on the binary value as stored, so a decimal tie such as
2.675 may not be one), and `FILTER (WHERE ...)` follows `SUM`, `COUNT`, `AVG`, `MIN` and `MAX`
in StarRocks as written.

## Names

### Generated names

Within a view, an element is published under its Ossie name. The dimensions and metrics of one
view share one namespace, compared without case (see
[Defining a Semantic View](README.md#defining-a-semantic-view)), so two elements can need one
name. Then the converter publishes one of them under a name with its dataset as a prefix:

- In a main Semantic View, a field whose name is shared by a field of another dataset of the
  component, or by a metric, is published as `<dataset>__<field>`.
- In a main Semantic View, a dataset-scoped metric whose name is shared by another metric is
  published as `<dataset>__<metric>`.
- In a base Semantic View, a field named like a metric of that view is published as
  `<dataset>__<field>`.

Both `orders` and `customers` have a field `customer_id`, so `shop` publishes:

```sql
    `customers__customer_id` description: 'ossie.name: "customers.customer_id"',
    `region`,
    `orders__customer_id` description: 'ossie.name: "orders.customer_id"',
```

The `ossie.name` line keeps the Ossie name (see [Descriptions](#descriptions)). In the same
way, with a model-scoped metric `customer_count` = `COUNT(DISTINCT orders.customer_id)`, `shop`
publishes the metric of `customers` as
`` `customers`.`customer_count` AS `customers__customer_count` ``.

**The author's names come first.** A generated name never replaces a name the author wrote. In
each view, and among the views (with the helper views when `view_database` names the same
database as `database`), the author's names are claimed first, then the generated ones (`M__X`,
`M`, `M__component__R`, `M__X__src`, `<dataset>__<name>`, `<metric>__part<k>`), each in name
order. A generated name that is taken, compared without case, gets the first free suffix `__2`,
`__3`, ..., and every reference uses that name. If `customers` has a field that the author named
`orders__customer_id`, the field `customer_id` of `orders` is published in `shop` as

```sql
    `orders__customer_id__2` description: 'ossie.name: "orders.customer_id"',
```

with the warning:

```text
[NAME_SUFFIXED] at datasets[0].fields[1]: field 'orders.customer_id' is named 'orders__customer_id__2' in Semantic View 'shop': 'orders__customer_id' is the name of field 'customers.orders__customer_id'
```

**Two names the author wrote** collide in two cases. The first is a dataset-scoped and a
model-scoped metric of the same name computed in the same base Semantic View: the model-scoped
one keeps the name. A model-scoped `revenue` = `COUNT(orders.order_id)` makes `shop__orders`
compute `` COUNT(`orders`.`order_id`) AS `revenue` `` and
`` SUM(`orders`.`amount`) AS `revenue__2` ``, with a `NAME_SUFFIXED` warning.

The second is two names that Ossie reads as two identifiers but that differ only in case, such
as the fields `"my col"` and `"My Col"` (see [How references resolve](#how-references-resolve)):
the later one in name order is suffixed. Names that differ only in case are ordered as written,
upper case first, so `My Col` keeps its name and `my col` becomes:

```sql
    `my col__2` description: 'ossie.name: "customers.my col"',
```

### How references resolve

A reference finds the element that Ossie resolves it to, by the rules of the pinned validator:

| Where the name is read | How it is compared | Example |
|---|---|---|
| A regular identifier in an `OSSIE_SQL_2026` expression | Upper-cased | `amount` and `Amount` name one field |
| A quoted identifier in an `OSSIE_SQL_2026` expression | As written | `"my col"` and `"My Col"` name two fields; `orders."amount"` does not name the field `amount` |
| A key, a relationship column, an expression of another dialect | Case-folded | `my col` in a key names `my col` or `My Col` |
| A relationship's `from` and `to` | Exactly, case included | |

The validator rejects only a name repeated exactly. The converter raises `ConversionError` in two
more cases, since which element is meant is undefined:

- two datasets, two fields or metrics of one dataset, or two model-scoped metrics whose names
  Ossie reads as one identifier, such as `amount` and `AMOUNT`;
- a key, a relationship column or a reference in another dialect that folds like two fields,
  such as `my col` in a key of a dataset with the fields `my col` and `My Col`.

Names that Ossie reads as two identifiers both convert; where StarRocks, which compares names
without case, would read them as one, the later one in name order is suffixed (`my col__2`
above).

## Descriptions

The descriptive properties are written into the description of each view, dimension and metric:
the Ossie `description` first, then one labeled line per other property, with its value as
JSON. These lines are plain description text, which the server stores and does not interpret.
Give the shop model the `description` `Orders and customers`, and give `revenue` the
`description` `Total order amount`, the `display_name` `Revenue` and the `ai_context`
`{synonyms: [sales]}`. `revenue` then has, in `shop__orders` and in `shop`:

```sql
    `revenue` description: 'Total order amount\nossie.display_name: "Revenue"\nossie.ai_context.synonyms: ["sales"]'
```

and the description of `shop` is:

```sql
  description: 'Orders and customers\nUnlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "shop", ossie.component: ["customers","orders"]\n\n[relationship orders_customer] orders -> customers'
```

The lines, by the element they describe:

| Element | Line | Written when |
|---|---|---|
| Base Semantic View | `ossie.model: "<model>", ossie.dataset: "<dataset>"` | Always |
| Main Semantic View | `Unlike Ossie Layer 3, this view also returns groups that no row of a metric's dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.` | Always, after the model's `description`; see [Extra groups](README.md#differences-from-ossie-query-semantics) |
| Main Semantic View | `ossie.model: "<model>", ossie.component: ["<dataset>",...]` | Always |
| Dimension or metric | `ossie.name: "orders.customer_id"` | Its published name in that view is not its Ossie name (see [Generated names](#generated-names)): `<dataset>.<name>` for a field or a dataset-scoped metric, `<name>` for a model-scoped one |
| Dimension or metric | `ossie.display_name: "Order Day"`, `ossie.label: "Day"` | It sets the property |
| Dimension or metric | `ossie.dimension.is_time: true`, `ossie.datatype: "Date"` | It sets the property |
| Dimension or metric | `ossie.extended_metadata.hidden: true` | One line per `extended_metadata` property |
| Any element | `ossie.ai_context.synonyms: ["revenue"]` | One line per `ai_context` property |
| Helper metric | `Ossie helper: aggregate <k> of metric '<metric>', <aggregate>` | Always; a helper metric is not an Ossie element, so it has no `ossie.` lines |

The helper metric `orders_per_customer__part2` of
[Where each metric is computed](#where-each-metric-is-computed), for example, has:

```sql
    `orders_per_customer__part2` description: 'Ossie helper: aggregate 2 of metric \'orders_per_customer\', COUNT(customers.customer_id)'
```

A view's description also carries what no entity or join holds:

- A main Semantic View's description starts with the model's `description` and `ai_context`
  lines. It has a `[dataset <name>]` section for each dataset with descriptive properties, and
  a `[relationship <name>] <from> -> <to>` section for each relationship of the component, with
  an `ossie.cardinality` line when the document sets one and the relationship's `ai_context`
  lines: the entity and the join do not carry its name or its cardinality.
- The base Semantic View of a component of one dataset, which no main Semantic View covers, has
  a `[model <name>]` section with the model's `description` and `ai_context` lines, when the
  model has any.

## Determinism

Datasets, fields, metrics and relationships are processed in name order, so reordering the
arrays `datasets`, each dataset's `fields` and `metrics`, the model's `metrics` and
`relationships` changes neither the DDL nor the warnings, except that the
`NONPORTABLE_EXTENSION_IGNORED` warnings come in document order. The order of `unique_keys`, and
of the fields of a key, changes only the order of the declarations in the DDL text (of the
entities, of the fields in an entity and in the grain), not its meaning.

## Worked examples of the scope rules

These examples belong to [Scope](README.md#scope) in the README.

### A field that cannot be grouped

A field of a type that cannot be grouped makes the server reject the main Semantic View (see
[Checks left to the server](README.md#checks-left-to-the-server)). If `customers` had a
`JSON` field `profile`, the grain of `shop` would include it. Convert such a field in its
expression: with `profile` = `CAST(profile AS VARCHAR)`, `shop__customers` computes
`` CAST(`customers`.`profile` AS VARCHAR) AS `profile` ``, and the grain of `shop` is:

```sql
grain: [`customers__customer_id`, `profile`, `region`, `orders__customer_id`, `order_id`]
```

### A metric that Layer 3 rejects

Each model-scoped metric in the table of
[Metrics that Layer 3 rejects](README.md#metrics-that-layer-3-rejects) is left out with
`METRIC_UNDEFINED_BY_SPEC`. For the `FILTER` example, as the metric `eu_orders`:

```text
[METRIC_UNDEFINED_BY_SPEC] at metrics[1]: metric 'eu_orders' is left out: the FILTER of 'COUNT(orders.order_id) FILTER(WHERE customers.region = 'EU')' reads datasets ['customers'], not only 'orders', which its arguments read, which Layer 3 rejects (E_AMBIGUOUS_MEASURE_GRAIN, wide_table_semantics.md Section 5.2)
```

A dataset-scoped metric is accepted whatever its expression. `customer_count` = `COUNT(*)` is
a metric of `customers`. A count of EU customers is a metric of `customers` too,
`eu_customers` = `COUNT(*) FILTER (WHERE region = 'EU')`, computed as
`` COUNT(*) FILTER(WHERE `customers`.`region` = 'EU') AS `eu_customers` ``. A model-scoped
metric reads it with `AGG`: `revenue_per_eu_customer` =
`AGG(orders.revenue) / AGG(customers.eu_customers)` is
`` `revenue` / `eu_customers` AS `revenue_per_eu_customer` `` in `shop`.

### Extra groups and one-to-many grouping

Both [Differences from Ossie query semantics](README.md#differences-from-ossie-query-semantics)
show in queries of `shop`. A main Semantic View returns groups that no metric row reaches:

```sql
grain: region
SELECT dimensions: region metrics: revenue
FROM `default_catalog`.`ossie`.`shop`;
```

| `region` | `revenue` | Layer 3 |
|---|---|---|
| EU | 15 | EU, 15 |
| US | `NULL` | no row: no order reaches US |

A Semantic View also answers a count of customers by order, which Layer 3 rejects with
`E_NO_PATH`:

```sql
grain: order_id
SELECT dimensions: order_id metrics: customer_count
FROM `default_catalog`.`ossie`.`shop`;
```

| `order_id` | `customer_count` |
|---|---|
| `o1` | 1 |
| `o2` | 1 |
| `NULL` | 1 |

The `NULL` group is `c2`, which has no order: an extra group as above.
