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

# Rules of the PhoenixAI converter

This file is the registry of the converter's rules. It has five parts:

- **Principles** (`P1`-`P5`): the criteria the output must meet.
- **Model** (`M1`-`M5`): the essential conversion rules, which say how an Ossie model becomes
  Semantic Views.
- **Platform constraints**: facts about PhoenixAI that the derived rules rely on. They are not
  converter rules; the README states each one, and they are not tested in this repository.
- **Derived rules**: the concrete mapping. Each one names the model rules and platform
  constraints it follows from, and the principle that forces it.
- **Conventions**: choices no principle forces, such as names and layout.

Every row of a table below whose first cell is an ID in backquotes is a registry entry.
`tests/test_rules.py` reads these tables and checks the tests against them; it runs with
`uv run pytest`. A test declares what it covers with `@pytest.mark.rule("<id>", ...)`, or, when
it only pins text, `@pytest.mark.shape("<id>", ...)`; a test that checks the test suite itself
is `@pytest.mark.meta`. The check fails when:

- a model or derived rule has no `rule` test (a `shape` test, such as a golden, does not count);
- a convention has neither;
- a test names an ID that is not a model rule, derived rule or convention, or covers nothing and
  is not `meta`.

The Coverage column is `tests`, or `external` (it can only be tested on a PhoenixAI cluster; the
Statement says how), or `-` for principles and platform constraints, which are not tested
directly. The check prints every `external` row at the end of the test run.

## Generated objects

A *component* is a group of datasets connected by relationships (see M3).

| Object | One per | From | What it is for |
|---|---|---|---|
| base Semantic View `M__X` | dataset | M1, M2 | The rows of one dataset, and every aggregate whose home is that dataset; every window metric of the dataset, and the metrics that read one; in a component of one dataset, also every metric that combines them |
| main Semantic View `M`, or `M__component__R` | component of several datasets | M3, M4 | The base Semantic Views of the component, joined along its relationships, and what combines aggregates of several datasets |
| helper view `M__X__src` | dataset whose `source` is a query | M1, `plat.no-subquery-source` | An ordinary view of the query, which the base Semantic View reads, since a Semantic View cannot read a subquery |

## Principles

| ID | From | Coverage | Statement |
|---|---|---|---|
| `P1` | - | - | Equivalence: for every group that Layer 3 returns, a query of the generated views gives the same values. |
| `P2` | - | - | No guessing: only forms on the allow-list are written (constructs StarRocks reads as Ossie does, and the rewrites [`CONVERSION.md`](CONVERSION.md#rewrites) lists with their reasons); anything else is left out with a warning. |
| `P3` | - | - | Nothing lost silently: every element and property of the input has a counterpart in the output, or a warning says why not. |
| `P4` | - | - | Only dependents are affected: an element that cannot be converted is left out with its dependents only. |
| `P5` | - | - | Determinism: the output depends only on the document and the options. |

### P1 Equivalence

For every group that Layer 3
([`wide_table_semantics.md`](https://github.com/apache/ossie/blob/main/core-spec/wide_table_semantics.md))
returns, querying the generated views gives the same values. The only allowed differences are
the two in the README's
[Differences from Ossie query semantics](README.md#differences-from-ossie-query-semantics). The
precondition is that the data satisfies the declared keys and relationships: keys are written
as entities and relationships as `FOREIGN REFERENCES`, which the server relies on and does not
enforce.

| orders | customer | amount |   | customers | region |
|---|---|---|---|---|---|
| o1 | c1 | 10 | | c1 | EU |
| o2 | c1 | 5 | | c2 | US |

`SUM(orders.amount)` by `region`: Layer 3 returns EU 15. The views return EU 15 and US `NULL`;
the US group is the declared extra group of the `FULL OUTER JOIN`.

### P2 No guessing

Only forms on the allow-list are written: constructs StarRocks reads as Ossie does, and the
rewrites [`CONVERSION.md`](CONVERSION.md#rewrites) lists with their reasons; otherwise the
element is left out with a warning.
`a LIKE 'a\_b'` matches `a\xb` in Ossie (a backslash is an ordinary character) and `a_b` in
StarRocks (a backslash escapes): the field is left out with `NOT_TRANSLATED`.

| field | expression | output |
|---|---|---|
| f1 | `UPPER(name)` | ``UPPER(`t`.`name`)`` |
| f2 | `name LIKE 'a\_b'` | left out, `NOT_TRANSLATED` |

### P3 Nothing lost silently

Every element and every property of the input either has a counterpart in the output or a
warning says why not.

| field | display_name | output |
|---|---|---|
| day | Day | dimension `day`, description line `ossie.display_name: "Day"` |
| ts | | dimension `ts` |

### P4 Only dependents are affected

An element that cannot be converted is left out with its dependents only; the rest converts.

| element | expression | output |
|---|---|---|
| field orders.x | `TRY_CAST(a AS INT)` | left out, `NOT_TRANSLATED` |
| metric orders.sx | `SUM(x)` | left out, `DEPENDENCY_OMITTED` |
| metric orders.revenue | `SUM(amount)` | kept |

### P5 Determinism

The output depends only on the document and the options: not on the order of its arrays, the
environment, or a catalog.

| document | output |
|---|---|
| datasets `[orders, customers]` | script S |
| datasets `[customers, orders]` | the same script S |

## Model

| ID | From | Coverage | Statement |
|---|---|---|---|
| `M1` | P1 | tests | Rows and identity: each dataset is the rows of its own source; a row of its base Semantic View is one value of the dataset's identity, and metrics are computed over every source row. |
| `M2` | P1 | tests | Home of an aggregate: every aggregate is evaluated over the rows of exactly one dataset. |
| `M3` | P1 | tests | Joining along relationships: datasets are related only by relationships, matched without multiplying any aggregate. |
| `M4` | P1 | tests | Computation after aggregation: what combines aggregates runs on aggregated values, in the lowest view that sees them all; a window only over its own dataset's groups. |
| `M5` | P1 | tests | Re-aggregation: each metric is recomputed from the original rows at the dimensions a query reads. |

### M1 Rows and identity

Each dataset is the rows of its own source. Its identity is its key: the primary key; else the
unique key of fewest fields, ties broken by the sorted (case-folded) field names; else all its
fields. Its base Semantic View reads only that source, and its grain is that identity. A row of
the base Semantic View is one distinct value of the identity fields: source rows that share it
are one view row, and the metrics are still computed over every source row, since a grain
constrains a view's output rows, not its input.

| dataset | primary_key | unique_keys | identity (grain) |
|---|---|---|---|
| orders | `[order_id]` | `[[order_no]]` | `order_id` |
| items | | `[[order_id, line], [sku_code]]` | `sku_code` |
| log | | | all fields |

A keyless dataset with two identical rows `(a = 1, amount = 10)` has one view row `a = 1,
amount = 10`; `SUM(amount)` is 20 and `COUNT(*)` is 2, as in Ossie.

### M2 Home of an aggregate

Every aggregate is evaluated over the rows of exactly one dataset, its home (Ossie's "home
dataset", `wide_table_semantics.md` Section 5.2): the one its arguments read, or, for a
dataset-scoped metric, its own dataset. A `FILTER` may read only the home.

| metric | home |
|---|---|
| `SUM(orders.amount)` | orders |
| `SUM(orders.amount) FILTER (WHERE customers.region = 'EU')` | none (two datasets): Layer 3 rejects it |
| `COUNT(*)` as a metric of orders | orders |

### M3 Joining along relationships

Datasets are related only by relationships. Each is a reference from fields of the many side to
a declared key of the one side. Related datasets form a component; within it, rows are matched
along the relationships without multiplying any aggregate (a semantic join), and the
relationships form a tree, so that there is one way to match two datasets.

| relationship | from | to | columns | output |
|---|---|---|---|---|
| r1 | orders | customers | customer_id -> customer_id (key) | orders `customer_id FOREIGN REFERENCES` customers |
| r2 | orders | customers | customer_id -> customer_id | left out: orders and customers are already joined |

### M4 Computation after aggregation

What combines aggregates (arithmetic over metrics, `AGG(dataset.metric)`, windows) runs on
aggregated values, in the lowest view that sees them all. In a component of one dataset that
is its base Semantic View. In a component of several datasets it is the base Semantic View of the
one home when the metric has one home and reads only metrics of that base Semantic View;
otherwise it is the main Semantic View, where each aggregate is a helper metric of its home's
base Semantic View. A window runs only over the groups of its own dataset, in its base Semantic
View: the main Semantic View's `FULL OUTER JOIN` adds groups with `NULL` aggregates, which would
change the window's values for the others. So the main Semantic View does not publish a window,
nor a metric that reads one, and a metric that would need a window and another dataset has no
view to run in. A window reads fields, as dimensions of that view, never source columns.

| metric | computed in |
|---|---|
| `SUM(orders.amount) / 2` | base Semantic View of orders |
| `SUM(orders.amount) / COUNT(customers.id)` | main Semantic View, over helpers `__part1` (orders) and `__part2` (customers) |
| `RANK() OVER (ORDER BY SUM(amount))` of orders, with customers related | base Semantic View of orders only, not published by the main Semantic View |

### M5 Re-aggregation

A query may read metrics at any set of dimensions, and each metric is recomputed from the
original rows at those dimensions, never by adding up values already aggregated at the view's
grain.

| order | customer | amount | query: `COUNT(DISTINCT customer)` by nothing |
|---|---|---|---|
| o1 | c1 | 10 | recomputed from the rows: 1 |
| o2 | c1 | 5 | not 1 + 1 = 2 from per-order values |

## Platform constraints

Facts about PhoenixAI Semantic Views that the derived rules rely on. The README section
[Semantic View DDL in brief](README.md#semantic-view-ddl-in-brief) states each of them, so the
registry can be checked from this repository alone; every entry below must be stated there.

| ID | From | Coverage | Statement |
|---|---|---|---|
| `plat.no-subquery-source` | - | - | A Semantic View reads a table, an ordinary view or another Semantic View; an arbitrary subquery is not a source. |
| `plat.primary-is-grain` | - | - | A `PRIMARY` entity must have exactly the fields of the definition's grain. |
| `plat.foreign-target` | - | - | `FOREIGN REFERENCES` names a complete `PRIMARY` or `UNIQUE` group of a Semantic View that already exists. |
| `plat.dimension-scalar` | - | - | A dimension cannot contain an aggregate, a window function or a subquery. |
| `plat.metric-order` | - | - | A metric can read only metrics listed before it in the same definition. |
| `plat.join-no-new-aggregate` | - | - | A definition with a semantic join reads the metrics of its sources; it cannot aggregate the joined rows. |
| `plat.grain-output-only` | - | - | A grain constrains a view's output rows, not its input: source rows that share the grain are one view row, and their metrics are computed over all of them. |
| `plat.create-after-reads` | - | - | A view can be created only after the views it reads exist. |
| `plat.contract-matches-definition` | - | - | A definition's dimensions and metrics match the contract's in kind, name and order. |
| `plat.entity-fields-are-dimensions` | - | - | Every field of an entity, and of the grain, is a dimension of the view. |
| `plat.distinct-names` | - | - | The dimensions and metrics of one view have distinct names, and so have the objects of one database, compared without case. |
| `plat.reads-published-names` | - | - | A definition over Semantic Views reads only the dimensions and metrics their contracts publish, each as `alias.name`. |

## Derived rules

### Datasets and keys

| ID | From | Coverage | Statement |
|---|---|---|---|
| `base.own-source` | M1, P1 | tests | One base Semantic View per dataset, reading only that dataset's source and joining no other: its rows are the dataset's rows. |
| `base.fields` | M1, P1 | tests | Every field that converts is a dimension of its base Semantic View, computed by its expression over the source. |
| `keys.primary` | M1, plat.primary-is-grain, P1 | tests | `primary_key` is the `PRIMARY` entity and the grain: it is the dataset's identity. |
| `keys.unique` | M1, P1 | tests | Each `unique_keys` entry is a `UNIQUE` entity; a key with the same fields as another key (the primary key included) is declared once, since it states no other fact. |
| `keys.grain-choice` | M1, P1 | tests | Without a primary key, the grain is the unique key of fewest fields, ties broken by the sorted field names, so that the identity is one fixed key. |
| `keys.keyless` | M1, P1 | tests | A dataset without a key is identified by all its fields: one `UNIQUE` entity over them, which is also the grain. |
| `keys.rows-not-deduplicated` | M1, plat.grain-output-only, P1 | tests | A base Semantic View's metrics aggregate the source rows directly; nothing removes source rows that share the identity, so each one is counted, as in Ossie. |
| `keys.duplicate-row-values` | M1, plat.grain-output-only, P1 | external | Identical source rows of a keyless dataset are one view row and are all counted: two rows `(1, 10)` give `SUM(amount)` 20 and `COUNT(*)` 2. Testing the values needs a cluster: load such rows and query the base Semantic View. |
| `keys.dropped` | M1, P4 | tests | A key that names a field left out is not declared (`KEY_DROPPED`): a partial key would identify other rows. A dataset left without a key is keyless. |
| `source.table` | M1, P1 | tests | A `db.table` or `catalog.db.table` source, or a `kind: table` source whose `identifier` has those two or three parts, is the relation the base Semantic View reads. |
| `source.query` | M1, plat.no-subquery-source, P1 | tests | A query source is a helper view that the base Semantic View reads; its two-part table names are qualified with the default catalog, and a one-part name is kept only where it names a CTE that a WITH clause enclosing it declares; any other one-part name leaves the dataset out with `SOURCE_UNSUPPORTED`. A query that ends in a comment ends on its own line, so the comment does not swallow the `;` of the statement. |
| `source.unsupported` | M1, P2 | tests | A source that names no database, has more than three parts, or is neither a name nor a query (whose first token, after any comments, is `SELECT`, `WITH` or a parenthesis) is left out (`SOURCE_UNSUPPORTED`): its relation cannot be resolved without guessing. |
| `source.query-needs-view-database` | M1, P2 | tests | A query source is left out without a view database, or when it reads a one-part table name that is not one of its CTEs: where the helper view or the table lives would be a guess. |
| `fields.row-level` | M1, plat.dimension-scalar, P2 | tests | A field with an aggregate, window function or subquery is left out (`UNSUPPORTED_REFERENCE`): a field is a value of one row, and a dimension cannot contain an aggregate, a window function or a subquery. |
| `fields.own-source` | M1, P2 | tests | A field that reads a qualified column (in a `STARROCKS` entry) is left out: a field reads only its own source. |
| `names.fold` | M1, P1 | tests | A reference finds the element Ossie resolves it to, by the pinned validator's rules. In an `OSSIE_SQL_2026` expression a regular identifier compares upper-cased and a quoted one as written (`declared_name`, `normalized_identifier`), so `amount` and `AMOUNT` are one name and `"my col"` and `"My Col"` two. Keys, relationship columns and expressions of other dialects compare case-folded. A relationship's `from` and `to` must spell a dataset's name exactly, case included. The validator rejects only exact repeats, so it lets through two declared names that Ossie reads as one identifier; these raise `ConversionError`, and so does a case-folded name that matches two fields, since which element they mean is undefined. Names that Ossie reads as two both convert. Since StarRocks compares names without case, the later one in name order is suffixed (`names.suffix`). |

### Aggregates

| ID | From | Coverage | Statement |
|---|---|---|---|
| `agg.home-base-view` | M2, plat.join-no-new-aggregate, P1 | tests | Each aggregate is computed in its home's base Semantic View, over its home's rows only. |
| `agg.layer3-rejected` | M2, M4, P1 | tests | A model-scoped metric that Layer 3 rejects (no home, several homes, a `FILTER` outside the home, a field outside any aggregate, or a window) is left out with `METRIC_UNDEFINED_BY_SPEC`: Layer 3 defines no value for it to match. |
| `agg.dataset-scoped` | M2, P1 | tests | A dataset-scoped metric's home is its own dataset whatever its shape (`COUNT(*)`, a `FILTER`, a window), so the shapes Layer 3 rejects for a model-scoped metric are kept for it. |
| `agg.source-measure` | M2, P1 | tests | `AGG(source.measure)` is a measure of the dataset's own source, read as that source Semantic View's metric. |
| `agg.unplaceable` | M2, P2 | tests | A metric is left out when it nests aggregates or windows, or reads a name that is neither a field nor a dataset. A dataset-scoped metric is also left out when it reads a field outside any aggregate, including in the arguments of a window function (a window function reads aggregates and metrics, and fields only in `PARTITION BY` and `ORDER BY`). Such a metric has no single home to compute it in. |

### Relationships and main Semantic Views

| ID | From | Coverage | Statement |
|---|---|---|---|
| `rel.foreign-reference` | M3, plat.foreign-target, P1 | tests | A relationship is a `FOREIGN REFERENCES` entity of the many side naming the one side's key, which the semantic join of the main Semantic View matches on. The key is named as it is declared, so the field pairs are written in the key's order, whatever the relationship's order. |
| `rel.cardinality` | M3, P1 | tests | The cardinality picks the many side: `ManyToOne` (default) the `from` side, `OneToMany` the `to` side, `OneToOne` the `from` side when the `to` fields are a declared key, else the `to` side. |
| `rel.target-key` | M3, plat.foreign-target, P2 | tests | A relationship whose referenced fields are not a declared key of the one side, or that names a field twice on either side, is left out (`RELATIONSHIP_OMITTED`): a reference needs a key to match exactly one row, and pairs each of its fields with one field. |
| `rel.tree` | M3, P1 | tests | Relationships are read in name order; one that relates a dataset to itself, or joins two datasets that earlier ones already join (a cycle or a second path), is left out, so that two datasets match in one way. |
| `main.component` | M3, P1 | tests | Each component of several datasets has one main Semantic View joining its base Semantic Views with `FULL OUTER JOIN ... WITH SEMANTIC` along its relationships, so that the groups of every side are kept; a component of one dataset has no main Semantic View. |
| `main.identity` | M3, P1 | tests | A main Semantic View has one `UNIQUE` entity and a grain over all its dimensions: a row is one combination of the component's dimension values. |
| `metric.one-component` | M3, P1 | tests | A metric that reads datasets of different components is left out (`UNSUPPORTED_METRIC`): no relationship relates their rows. |
| `diff.extra-groups` | M3, P1 | external | Declared difference: a main Semantic View also returns groups that no metric row reaches, with the metric `NULL` (0 for a count). Testing it needs a cluster: query a main Semantic View by a dimension value that no metric row reaches and compare with Layer 3. |
| `diff.one-to-many` | M3, P1 | external | Declared difference: a Semantic View answers a grouping along a one-to-many step, which Layer 3 rejects with `E_NO_PATH`. Testing it needs a cluster: run such a query. |

### Combining aggregates

| ID | From | Coverage | Statement |
|---|---|---|---|
| `combine.placement` | M4, plat.join-no-new-aggregate, P1 | tests | A metric is computed in its home's base Semantic View when it has one home, reads only metrics of that view and has no window, or when its component has one dataset (a window: `combine.window`); otherwise in the main Semantic View, with each aggregate a helper metric of its home's base Semantic View. |
| `combine.window` | M4, P1 | tests | In a component of several datasets, a window metric (a dataset-scoped metric with a window) and a model-scoped metric that reads one through `AGG` are computed in the window's base Semantic View only, and the main Semantic View does not publish them (`WINDOW_NOT_IN_MAIN_VIEW`): its `FULL OUTER JOIN` adds groups that no row of the dataset reaches, whose `NULL` aggregates would take part in the window and change its values for the other groups (`RANK() ... DESC NULLS FIRST` ranks them first). A model-scoped metric that reads a window metric and an aggregate or metric of another dataset, or of the main Semantic View, has no view that computes it, and is left out (`UNSUPPORTED_METRIC`). |
| `combine.references` | M4, P1 | tests | `AGG(dataset.metric)` is the metric's name in the view that computes the referencing metric, so the referenced metric is computed once, at its home. |
| `combine.window-dimensions` | M4, P1 | tests | A window reads fields as dimensions of the view that computes it; a window that reads a source column is left out (`UNSUPPORTED_REFERENCE`), since no aggregated view has the column. |
| `combine.order` | M4, plat.metric-order, P1 | tests | A metric is listed after the metrics it reads, since a definition can only read metrics listed before it. |
| `views.reaggregate` | M5, P1 | tests | Every view is `reaggregate: true`, so a query recomputes each metric from its definition at the query's dimensions. |
| `views.no-contract-types` | M5, P2 | tests | A contract carries no types: the server infers them from the definition, and the converter, which reads no catalog, could only guess them. |

### Expressions

| ID | From | Coverage | Statement |
|---|---|---|---|
| `expr.source-order` | P2 | tests | A field or metric takes its `STARROCKS` entry, else its portable `sql`, else an `ANSI_SQL` entry read as `OSSIE_SQL_2026` with one warning per document, else nothing (`NO_EXPRESSION`); other dialects, an `OSSIE_SQL_2026` entry among them, are never translated. |
| `expr.starrocks-verbatim` | P2 | tests | A `STARROCKS` entry is kept as written, with only its references and aggregates replaced in place, at their character positions in the text, and its functions not re-spelled; an entry that cannot be read, or in which a reference or an aggregate cannot be located in the text (sqlglot builds some calls, such as `max_by` or `string_agg`, without a position), or that contains a statement separator (`;`), falls back to the next form with `NOT_TRANSLATED`. An entry that ends in a line comment is ended with a newline, so the comment does not swallow what follows it in the DDL. |
| `expr.allow-list` | P2 | tests | Only constructs on the allow-list are translated, each with only the arguments the list declares for it (and, where it lists them, only those values), and every construct, argument and listed value has a translation row; a rewrite carries over every argument it keeps, such as the `NOT` of `NOT ILIKE`. |
| `expr.refuse-unlisted` | P2 | tests | A construct not on the allow-list, or one that carries an argument the list does not declare for it (a time zone of `DATE_TRUNC`, a `GROUPS` frame), is refused with `NOT_TRANSLATED`, naming it. |
| `expr.refuse-like-pattern` | P2 | tests | `LIKE`/`ILIKE` with a backslash in a literal pattern, or with a pattern that is not a string literal, is refused: StarRocks reads a backslash as an escape character, Ossie as an ordinary one. |
| `expr.refuse-range-offset` | P2 | tests | A `RANGE` frame bounded by an offset is refused: StarRocks accepts only `UNBOUNDED` and `CURRENT ROW` there. |
| `expr.refuse-window-distinct` | P2 | tests | `DISTINCT` inside a window aggregate is refused: it is not translated in this version. |
| `expr.refuse-date-part` | P2 | tests | `DATE_TRUNC` and `EXTRACT` to week are refused: they are not translated in this version. `DATEDIFF` in a part other than day is refused: Ossie does not specify whether it counts boundaries crossed or whole parts elapsed, and the two agree only for days. |
| `expr.refuse-cast` | P2 | tests | `TRY_CAST` and a cast to a type off the list are refused: they are not translated in this version. A cast to `DECIMAL` without precision and scale is refused: Ossie leaves the precision of a bare `DECIMAL` unspecified, and StarRocks fixes one. |
| `expr.refuse-aggregate-forms` | P2 | tests | `FILTER` on an aggregate other than `SUM`, `COUNT`, `AVG`, `MIN`, `MAX`; `COUNT(DISTINCT a, b)`; and `DISTINCT` in an aggregate that is written under another StarRocks name (`STDDEV`, `STDDEV_SAMP`, `STDDEV_POP`, `VARIANCE`, `VAR_SAMP`, `VAR_POP`, `APPROX_COUNT_DISTINCT`) are refused. |
| `expr.refuse-misc` | P2 | tests | `LOG` with one argument, a window function without `OVER`, an `ORDER BY` outside a window, and a text that does not parse are refused. |
| `expr.rewrite-ilike` | P1 | tests | `a [NOT] ILIKE b` is `LOWER(a) [NOT] LIKE LOWER(b)`: StarRocks has no `ILIKE` operator. |
| `expr.rewrite-null-safe` | P1 | tests | `IS [NOT] DISTINCT FROM` is `[NOT] a <=> b`, the StarRocks null-safe comparison. |
| `expr.rewrite-char-length` | P1 | tests | `LENGTH(s)` is `CHAR_LENGTH(s)`: StarRocks `LENGTH` counts bytes. |
| `expr.rewrite-concat` | P1 | tests | `a \|\| b` is `CONCAT(a, b)`: StarRocks reads `\|\|` as `OR` by default. |
| `expr.rewrite-sample-statistics` | P1 | tests | `STDDEV` and `VARIANCE` are `STDDEV_SAMP` and `VAR_SAMP`: StarRocks `STDDEV` and `VARIANCE` are the population forms. |
| `expr.rewrite-truncate` | P1 | tests | `TRUNC(x[, d])` is `TRUNCATE(x, d)`, with `d` 0 by default; a `d` that is not a numeric literal is refused, since `TRUNC(date, 'month')` truncates a date in some SQL dialects and StarRocks `TRUNCATE` is numeric. |
| `expr.rewrite-log` | P1 | tests | `LOG10(x)` is `LOG(10, x)`: StarRocks `LOG` with one argument is the natural logarithm. |
| `expr.rewrite-extract` | P1 | tests | `EXTRACT(part FROM d)` is the StarRocks function of that part, such as `YEAR(d)`. `EXTRACT(SECOND FROM t)` is the whole second, as Ossie's `SECOND(t)` (0-59), of which the specification lists `EXTRACT` as another syntax; StarRocks `SECOND` drops the fraction too. |
| `expr.rewrite-datediff` | P1 | tests | `DATEDIFF(day, start, end)` is `DATEDIFF(end, start)`: StarRocks takes the end first. |
| `expr.rewrite-cast-types` | P1 | tests | Cast types and typed literals take their StarRocks names: `STRING` is `VARCHAR`, `TIMESTAMP` is `DATETIME`, `FLOAT` is `DOUBLE`, `DATE '...'` is a cast. |
| `expr.rewrite-conditionals` | P1 | tests | `IFF`, `IFNULL`, `NVL`, `NVL2`, `ZEROIFNULL` and `NULLIFZERO` are written as `IF`, `COALESCE`, `CASE` and `NULLIF`, which StarRocks has. |
| `expr.null-order` | P1 | tests | Every window `ORDER BY` item says where `NULL`s go (`NULLS LAST` for `ASC`, `NULLS FIRST` for `DESC`): Ossie sorts `NULL` as the largest value, StarRocks first for `ASC`. |
| `expr.translation-values` | P1 | external | Each translation row means in StarRocks what it means in Ossie. The rows pin the text; testing the values needs a cluster: evaluate every row on sample data and compare with the Ossie reference values. |

### Descriptions and warnings

| ID | From | Coverage | Statement |
|---|---|---|---|
| `desc.inventory` | P3 | tests | Every property the pinned Ossie schema allows has an entry in the converter's property table (`ossie_phoenixai/properties.py`): mapped to a named counterpart, warned about, or structural (it holds or selects other properties). A property the schema adds, or an entry it no longer has, fails a test. |
| `desc.properties` | P3 | tests | The descriptive properties of the model, datasets, fields, metrics and relationships are written into the descriptions of the views, dimensions and metrics, so none is dropped; every relationship of a component is a `[relationship ...]` section of the main Semantic View, since neither its `FOREIGN REFERENCES` entity nor its join carries the relationship's name, with its `cardinality` when the document sets one. |
| `desc.ossie-name` | P3 | tests | A dimension or metric whose published name in a Semantic View is not its Ossie name (a `<dataset>__` prefix or a `__<n>` suffix) has the description line `ossie.name: "<dataset>.<name>"` in that view (`"<name>"` for a model-scoped metric), first among its `ossie.` lines; one published under its Ossie name has none. Each view is judged by its own published name: a key field shared by two datasets keeps its name in its base Semantic View, which has no line, and is prefixed in the main Semantic View, which has one. Helper metrics are not Ossie members; their description already names the metric and the aggregate. |
| `desc.no-silent-omission` | P3 | tests | Every dataset, field, metric and relationship of a document reaches the output or is named by a warning, on every test model and upstream document. |
| `desc.escaping` | P3 | tests | Description text is escaped so that the server reads back exactly the Ossie text. |
| `desc.extensions-warned` | P3 | tests | `nonportable_extensions` are ignored, whatever the vendor, with `NONPORTABLE_EXTENSION_IGNORED` at each element that has them. |
| `upstream.documents` | P1, P3 | tests | Every document of the pinned Ossie examples and portability ladder converts with the warnings pinned for it, or is rejected as not a semantic model. |

### Failures

| ID | From | Coverage | Statement |
|---|---|---|---|
| `deps.left-out` | P4 | tests | What depends on an element left out is left out with `DEPENDENCY_OMITTED`, and nothing else is: metrics of a left-out dataset, metrics reading a left-out field or metric, relationships naming a left-out dataset or field. |
| `deps.invalid-document` | P4 | tests | A document the Ossie validator rejects, a document that is not a mapping, and a model in which no dataset converts raise `ConversionError`: there is no rest to convert. When no dataset converts, the error lists the warnings that say why, since no result carries them. |
| `names.suffix` | P4, P3 | tests | In each namespace (the views of a model, with the helper views when they are in the same database; the dimensions and metrics of one Semantic View), the names the author wrote are claimed first, then the generated ones (`M__X`, `M`, `M__component__R`, `M__X__src`, `<dataset>__<name>`, `<metric>__part<k>`), each in name order. A name already claimed, compared case-folded, gets the first free suffix `__2`, `__3`, ..., and every reference uses it. Two names the author wrote collide in two cases. The first is a dataset-scoped and a model-scoped metric of the same name computed in the same base Semantic View; the model-scoped one keeps the name. The second is two names that Ossie reads as two identifiers but that fold alike (`"my col"` and `"My Col"`, `names.fold`); the later one in name order is suffixed. Names that fold alike are ordered as written, upper case before lower case, so `"My Col"` keeps its name and `"my col"` becomes `my col__2`. The rest of the document still converts (P4), and `NAME_SUFFIXED` says which element the suffixed name stands for (P3). |

### The script

| ID | From | Coverage | Statement |
|---|---|---|---|
| `ddl.well-formed` | plat.create-after-reads, plat.foreign-target, plat.contract-matches-definition, plat.entity-fields-are-dimensions, plat.distinct-names, plat.reads-published-names, plat.dimension-scalar, plat.join-no-new-aggregate, P1, P4 | tests | The script meets the constraints the server checks when it creates the views: each view is created after the views it reads and the views its `FOREIGN REFERENCES` entities name; a definition's dimensions and metrics are its contract's; the fields of entities and grains are dimensions; the names in a view, and the views, are distinct; a main Semantic View reads only names its base Semantic Views publish, a dimension their dimensions and a metric their metrics. A statement that violated one would stop the script, and the views after it would not be created, so P1 could not hold. It holds when elements are left out too, since what depends on them is left out with them (P4). `tests/ddl.py` checks it (and that the StarRocks tokenizer reads as many statement ends as the script has statements) on the script of every test model, upstream document and name-collision case, and of a model with elements left out. |

### Determinism

| ID | From | Coverage | Statement |
|---|---|---|---|
| `det.order` | P5 | tests | Datasets, fields, metrics and relationships are processed in name order, so reordering the arrays `datasets`, each dataset's `fields` and `metrics`, the model's `metrics` and `relationships` changes neither the DDL nor the warnings; only `NONPORTABLE_EXTENSION_IGNORED` warnings come in document order. The order of `unique_keys`, and of the fields of a key, changes only the order of declarations in the DDL text, not its meaning. |
| `det.options` | P5 | tests | The catalog, database and view database are options; no catalog is read and no server is contacted. |
| `det.encoding` | P5 | tests | The CLI reads and writes UTF-8 whatever the locale. |
| `det.no-clock-or-network` | P5 | tests | No module imports the network, the clock or randomness (`socket`, `urllib`, `http`, `requests`, `time`, `datetime`, `random`, `uuid`, `secrets`), and only `_ossie.py` reads the environment (`os`), for `OSSIE_REPO`, which picks the validator: nothing but the document and the options can reach the output. |

## Conventions

| ID | From | Coverage | Statement |
|---|---|---|---|
| `conv.view-names` | - | tests | Base Semantic View `M__X`; main Semantic View `M` when the model has one component of several datasets (a component of one dataset has no main Semantic View, so it does not count), otherwise `M__component__R` (`R` the component's first dataset by name); helper view `M__X__src` in the view database. |
| `conv.helper-names` | - | tests | A helper metric, the aggregate of a model-scoped metric computed in a main Semantic View, is `<metric>__part<k>`, with a description naming the metric and the aggregate. |
| `conv.public-names` | - | tests | A name shared in a main Semantic View is published as `<dataset>__<name>`; a field named like a metric of its base Semantic View is `<dataset>__<field>` there; a generated name that is taken ends in `__2`, `__3`, ... (`names.suffix`). |
| `conv.defaults` | - | tests | The default catalog is `default_catalog`, also for two-part sources; the default database is `ossie`. |
| `conv.statement-order` | - | tests | Helper views first, then base Semantic Views (a view a `FOREIGN REFERENCES` entity names comes first), then main Semantic Views. |
| `conv.description-format` | - | tests | Description lines are `ossie.<property>: <JSON>` (for a member: the description, then `ossie.name`, `ossie.display_name`, `ossie.label`, `ossie.dimension.is_time`, `ossie.datatype`, `ossie.extended_metadata.*`, `ossie.ai_context.*`), with the markers `ossie.model`, `ossie.dataset` and `ossie.component`, the line on extra groups (`Unlike Ossie Layer 3, ...`) in every main Semantic View after the model's description, and `[model ...]`, `[dataset ...]` and `[relationship ...]` sections. |
| `conv.ddl-layout` | - | tests | The DDL layout: identifiers always in backquotes, one item per line, the indentation of the goldens. |
| `conv.warning-format` | - | tests | The CLI prints each warning as `[CODE] at <path>: <message>`, the path being the element's place in the document. |
| `conv.cli-errors` | - | tests | The CLI exits with 1 and prints `error: <message>` to stderr when the document is invalid or does not convert, or a file cannot be read or written; any other exception is a bug in the converter, reported as an internal error with its type and message, and with its traceback only under `--debug`. |
| `conv.layering` | - | tests | A module imports only the modules below it: `result` ← `sql` ← `expressions` ← `model` ← `convert` ← `cli`, `__init__`. `_ossie.py` reads only `result` and only `convert` reads it; it alone imports the YAML loader and the validator (`yaml`, `jsonschema`, `importlib`). `properties.py`, a table that tests read, imports and is imported by no module. |
