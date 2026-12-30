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

# Apache Ossie ThoughtSpot Converter

Bidirectional, offline conversion between an [Apache Ossie](https://github.com/apache/ossie)
semantic model and ThoughtSpot TML. No ThoughtSpot connection required.

- **ThoughtSpot TML → Ossie** (`to-ossie`): reads a Model TML document plus the Table and
  SQL View documents it references, and emits one Ossie semantic model.
- **Ossie → ThoughtSpot TML** (`to-tml`): reads one Ossie semantic model and emits the
  corresponding set of TML documents.

A single Ossie semantic model corresponds to **1 + N TML documents**, not one file: one
`model:` document plus one `table:` or `sql_view:` document per dataset. The converter
reads and writes the set. File-to-file only — nothing here calls a ThoughtSpot API.

The `THOUGHTSPOT` dialect is registered upstream — apache/ossie#351 merged 2026-09-01.
Both conversion directions are implemented and tested: example-based unit tests, an
exact-document comparison against a shared TPC-DS fixture set (the same retail schema
every sibling converter round-trips), a round-trip suite asserting preservation and
translation separately, and a Hypothesis property-based suite over adversarial
identifiers.

## Installation

```bash
pip install apache-ossie-thoughtspot        # once published to PyPI
# or, from a checkout of this directory:
pip install -e .
```

Runtime dependencies are `PyYAML` and `sqlglot`. Python 3.10+.

## Usage

### Command line

```bash
ossie-thoughtspot to-ossie <tml-file>... -o <out.yaml>  [--issues <issues.json>] [--force]
ossie-thoughtspot to-tml   <ossie.yaml>  -o <out-dir>    [--issues <issues.json>] [--force]
```

`to-ossie` takes the Model TML document plus every Table/SQL View document it references
and writes one Ossie YAML file. `to-tml` takes one Ossie YAML document and writes the
corresponding TML document set — one file per document, tables before the model — into
an output directory it creates if needed.

`-o`/`--output` is required in both directions: `to-tml` writes a set of files that has
no single-file stdout representation, so unlike some sibling converters there is no
"default: stdout" fallback. Neither subcommand overwrites an existing output file unless
`--force` is given.

Every declared loss or degradation the conversion records is written as a JSON array of
issues — to `--issues` when given, to stderr otherwise — never mixed into the document
output. The process exits `1` when that issue log contains an ERROR-severity issue, `0`
otherwise: a conversion that only warned or informed about a declared loss is still a
successful conversion.

### Python API

```python
from ossie_thoughtspot import tml, tml_to_ossie, ossie_to_thoughtspot, _yaml

# ThoughtSpot TML -> Ossie
texts = [(path, open(path).read()) for path in ("model.model.tml", "orders.table.tml")]
result = tml_to_ossie.convert(tml.load_document_set(texts))
ossie_yaml = _yaml.dump(result.model)          # result.issues: IssueLog

# Ossie -> ThoughtSpot TML
ossie_document = _yaml.load(open("model.yaml").read())
result = ossie_to_thoughtspot.convert(ossie_document)
for filename, text in tml.dump_document_set(result.documents):
    ...                                          # result.issues: IssueLog
```

`result.issues` is an `IssueLog`: `has_errors()`, `count_by_severity()`, `as_dicts()`.
Every declared loss raises an issue here — see [Coverage matrix](#coverage-matrix) and
[Expression translation](#expression-translation-what-is-not-translated-and-why) below
for what gets declared and why.

## Mapping

| Ossie | ThoughtSpot TML | Notes |
|---|---|---|
| the semantic model (the document root) | one Model document + the Table/SQL View documents it references | One semantic model per document, its fields at the root beside `version`; a document still carrying the removed `semantic_model` wrapper is a hard failure naming it |
| `dataset` | `table:`/`sql_view:` document, surfaced via the Model's `model_tables[]` entry | One dataset per participating `model_tables[]` entry, not per physical table — a self-join or a table used twice gets two datasets sharing one `source` |
| `dataset.source` | `db`.`schema`.`db_table`, or `sql_query` for a SQL View | A dotted part is stashed individually (`source_parts`) when the joined form would be ambiguous |
| `dataset.fields` | Table `columns[]` (physical) or Model `formulas[]` + surfacing `columns[]` entry (computed) | A computed field is attributed to the one dataset every column reference in its expression resolves to; ambiguous or cross-dataset references raise an issue instead of guessing |
| `relationship` | `model_tables[].joins[]` (inline) or Table `joins_with[]` (referencing) | `from_columns`/`to_columns` are the join's equality pairs; a join with a non-equality residual (range/ASOF) narrows the same pairs, with the verbatim condition stashed — see [the payload section](#the-nonportable_extensionsthoughtspot-payload) below |
| `relationship.cardinality` | the join's `cardinality` | `ManyToOne`, `OneToMany` and `OneToOne` map to `MANY_TO_ONE`, `ONE_TO_MANY` and `ONE_TO_ONE`; a missing value is `MANY_TO_ONE` unless an earlier import stashed one. Import writes `OneToOne` only: a `ONE_TO_MANY` join becomes a many-to-one relationship with its endpoints swapped. See [Relationship cardinality](#relationship-cardinality) |
| `dataset.primary_key` / `unique_keys` | *(not native to TML)* | TML declares no keys; Ossie's are derived from to-one relationships targeting the dataset and both sides of one-to-one relationships, excluding joins with residual predicates |
| `metric` | Model `formulas[]` + surfacing `columns[]` entry with `column_type: MEASURE` | Three TML shapes compose into one metric: a bare aggregate formula, a scalar formula plus the surfacing column's `aggregation`, or a physical column plus `aggregation` |
| `field`/`metric` `expression.sql` / `expression.nonportable_dialects` | `formulas[].expr` or a physical `db_column_name` | Read from either location, `sql` first; written to `nonportable_dialects[]`, and to `sql` as well when a portable form exists. See [Expression translation](#expression-translation-what-is-not-translated-and-why) |
| `nonportable_extensions[THOUGHTSPOT]` | TML fields with no Ossie equivalent | See [The `nonportable_extensions[THOUGHTSPOT]` payload](#the-nonportable_extensionsthoughtspot-payload) below |

### Where a portable expression is read from

apache/ossie#617 moved the portable expression to a top-level `expression.sql`
field. `expression.nonportable_dialects[]` still carries portable expressions too, tagged, so a
document may use either location or both, and apache/ossie-converters#79 asks every
converter to read both before any of them starts writing the new form.

This converter reads the `THOUGHTSPOT` entry first, and a usable `expression.sql` next.
A usable `sql` **supersedes every other entry** — a tagged `ANSI_SQL` or `OSSIE_SQL_2026`
sibling, and any foreign vendor dialect — rather than competing with them. Only when
there is no usable `sql` does a tagged `ANSI_SQL` or `OSSIE_SQL_2026` entry get read.

Superseding has to cover every dialect, not just the portable ones, because the readers
ask different questions of the list: one picks by dialect name, two scan for the first
entry that is a bare column identifier, in list order, from any dialect at all. A
surviving loser is read by those two, not ignored.

The `THOUGHTSPOT` entry outranks `sql` — it is the verbatim text a prior `TML -> Ossie`
trip preserved, so preferring a portable sibling over it would break this converter's own
round trip.

**A superseded sibling is not a fallback.** When `sql` is present but this converter
cannot translate it, the field or metric is reported and dropped; it does not quietly
convert through the tagged entry instead. A document whose tagged sibling happened to be
translatable while its `sql` is not therefore converts differently than it did before
this change — a declared loss where there used to be a silent substitution of an
expression the document itself marks as not authoritative.

The schema is narrower than this: `sql`'s own description makes it authoritative only
against an `OSSIE_SQL_2026` entry. Preferring it over a tagged `ANSI_SQL` entry as well
follows converters#79's wording and the merged databricks reader, not a requirement of
the schema.

**The writer emits both.** When an expression has a portable form, this converter writes
it twice: as the top-level `sql`, the specification's primary location, and as the
tagged `ANSI_SQL` entry it has always emitted, beside the verbatim `THOUGHTSPOT` entry.
That is stage 2 of #79. The reader above came first, so documents produced by older and
newer versions both keep converting. The `ANSI_SQL` entry stays because not every reader
in this repository reads `sql` yet (snowflake skips an expression that has only `sql`).
An expression with no portable form gets no `sql` and stays THOUGHTSPOT-only.

### Expression scopes on export

Field expressions read columns of their dataset's source first. Existing fallbacks
to declared physical fields, by bare name or as `dataset.field`, remain available for
compatibility. A field expression never reads a calculated field, whatever order the
fields are declared in: the core spec does not support one field referring to another.
Dataset-scoped metrics
resolve bare names against that dataset's declared fields; `source.column` reads
a source column, unless the dataset declares a field named `source`. Model-scoped
metrics use `dataset.field`. A calculated field is referenced by its emitted
ThoughtSpot formula id, so a metric does not accidentally read a same-named raw column.

Source-column references must resolve to columns present in the emitted Table or
SQL View document. The converter does not discover warehouse columns or invent
missing column types. Unresolved or ambiguous references are reported and the
unsupported field or metric is omitted. Regular identifiers are normalized to uppercase; quoted references match the
normalized name exactly, following the core spec.

Both metric scopes produce Model measures. ThoughtSpot has a model-wide namespace,
so colliding display names are allocated distinct names and formula ids, with a
warning. When fields share a label but refer to different source columns, the
Table or SQL View gives those columns distinct names across all its aliases.
Unquoted identifiers match ignoring case. Quoted identifiers retain their spelling.
An unquoted metric operand must match exactly one declared field in its dataset.
If several names match, export reports `TS-EXPR-ANSI-UNRESOLVED` and omits
the formula, even if only one of those fields could be exported.
Model references and formulas use the same names, including when another alias
lists the fields in a different order. Import continues to produce model-scoped
Ossie metrics. Native
`THOUGHTSPOT` expressions still take precedence and are preserved verbatim.

Both `BETWEEN` and `NOT BETWEEN` require `AND` between the bounds. For example,
`x BETWEEN 1 5` is reported and omitted even if another predicate follows.
The lower bound in `x BETWEEN asymmetric + 1 AND 5` uses the field `asymmetric`.
The portable grammar excludes modifiers such as `BETWEEN ASYMMETRIC 1 AND 5`.

Portable expressions are parsed with sqlglot and lowered node by node:
arithmetic and comparison operators with their precedence, `AND`/`OR`/`NOT`,
`CASE` in both forms, `IN`, `BETWEEN`, `IS [NOT] NULL`, `IS [NOT] DISTINCT FROM`,
`LIKE` and `ILIKE`, `FILTER (WHERE ...)` on an aggregate that ignores NULL, and the specification's aggregate, string, math,
conditional, cast and date functions where ThoughtSpot has an exact form. A
catalog call row is reachable only once it is checked to be substitutable with
the same NULL behaviour as SQL (`_VETTED_CALLS` in `expressions/portable.py`);
the string, cast and date functions have rules of their own in the same module.
Some examples:
`ZEROIFNULL(x)` becomes `ifnull ( x , 0 )`, and `NULLIFZERO(x)` becomes
`if ( x = 0 ) then null else x`, since ThoughtSpot has no `nullif`;
`ROUND(x, 2)` becomes `round ( x , 0.01 )`, since ThoughtSpot's second
argument is an increment; `DATEDIFF(day, a, b)` becomes `diff_days ( b , a )`,
the boundaries crossed, as the specification defines it. A week starts on
Monday whatever the warehouse session says, so `DATE_TRUNC('week', d)` is built
from `day_number_of_week` rather than `start_of_week`, which follows
Snowflake's `WEEK_START`. `GREATEST` and `LEAST` return NULL when any argument
is NULL, tested explicitly, since Databricks's own functions skip a NULL.
`PI()` becomes the literal at full double precision. In a model-scoped metric,
`AGG(dataset.metric)` becomes a reference to that dataset metric's formula,
or to its pre-aggregated column when the metric is `AGG(source.measure)`;
ThoughtSpot evaluates either in the query's context.

Each `WHEN` in portable SQL needs a `THEN`. Parentheses must balance, including
in `CAST` and `TRY_CAST`. An aggregate filter must use `FILTER (WHERE ...)`.
The converter reports an incomplete expression and omits its formula.

Some constructs go through the warehouse as a `sql_*_op` pass-through, where
ThoughtSpot has no native function or its native one differs. Among them:
`LIKE` and `ILIKE` (ThoughtSpot's string matching ignores case), `MOD` over a
non-integer operand, `SUM(DISTINCT)`, `TRIM`, `REPLACE`, `SUBSTRING` with a
non-literal start, `EXTRACT(MINUTE ...)`, `STDDEV_POP`, `VAR_POP`,
`APPROX_COUNT_DISTINCT`, `PERCENTILE_CONT`, `POSITION`
(ThoughtSpot's `strpos` ignores case), `TRY_CAST` (ThoughtSpot's conversions
fail the query on a bad value rather than returning NULL), a `TIMESTAMP_NTZ`
literal, and casts to `BIGINT` or `DECIMAL(p, s)`. A
pass-through evaluated per row cannot wrap an aggregate, so such a construct
over an aggregate is refused. `PERCENTILE_DISC` is refused: it returns a value of
its sort key's own type, which the converter cannot see, so it cannot choose
the pass-through's type.

The converter reports a missing list item before a comma, as in
`SUM(,x)` or `x NOT IN (1,,9)`, and omits that formula. An explicit `NULL`
is a value and remains part of the expression.

A construct is refused, and reported, when warehouses disagree on it and the
specification does not settle it: `DATEDIFF` in hours or seconds, week
numbering, whether `SECOND` keeps its fraction, casts to strings or timestamps,
and `DATE_TRUNC` below a day. A `TIME` literal is refused because ThoughtSpot
has no TIME type. A dataset metric that combines `AGG(source.measure)` with
other terms is not translated yet.

A window with no `ORDER BY` is a fixed partition total, and becomes an exact
`group_aggregate`. I.e. `amount / SUM(amount) OVER (PARTITION BY region)` is
`[amount] / group_aggregate ( sum ( [amount] ) , { [region] } , query_filters ( ) )`.
Frame keywords are case-insensitive. An explicit `PARTITION BY` needs at least
one key. An empty clause is refused even when followed by `ORDER BY`.
A window with an `ORDER BY` becomes `cumulative_*` or `moving_*`, with the
warning `TS-EXPR-WINDOW-APPROXIMATE`. ThoughtSpot partitions these by the
search's other columns and counts the query's result rows, not dates, so they
match SQL only when the search groups by the `ORDER BY` columns alone. An
ordered window is refused when it also has a `PARTITION BY`, orders `DESC` or
by an expression, or has a frame that leaves out the current row. A single
frame bound implies an end at the current row. A BETWEEN frame requires both
bounds and the separating AND. `ROW_NUMBER`,
`RANK`, `NTILE`, `LAG` and `LEAD` are refused. One difference is accepted rather than refused:
ThoughtSpot compares strings without regard to case, so `=`, `IN`, simple
`CASE`, `NULLIF`, `IS [NOT] DISTINCT FROM`, `CONTAINS`, `STARTSWITH` and
`ENDSWITH` over strings match more rows than a case-sensitive warehouse would,
on data of mixed case.
A direct `AGG(source.measure)` continues to use the pre-aggregated measure-column
path: it requires a declared metric datatype and cannot be replaced by an ordinary
aggregate or read as a physical source column.

### Relationship cardinality

Export maps explicit Ossie `ManyToOne`, `OneToMany`, and `OneToOne` to native
TML cardinality, taking precedence over older ThoughtSpot metadata. Invalid
portable values produce `TS-JOIN-CARDINALITY-INVALID` and no join is written.

Without an explicit value, the cardinality stashed by an earlier import is
used, and a relationship with none defaults to `MANY_TO_ONE`. The stash is
checked against the portable value the import wrote beside it (the
`cardinality_portable_witness` key). If an imported `cardinality: OneToOne` has
since been deleted, which means `ManyToOne`, the stashed `ONE_TO_ONE` is
dropped, `MANY_TO_ONE` is written, and `TS-JOIN-CARDINALITY-STALE` reports it.
A document imported before this witness existed has none and keeps its stashed
cardinality.

Import exposes native `ONE_TO_ONE` as portable `OneToOne`. Native `ONE_TO_MANY`
continues to normalize to an equivalent many-to-one Ossie relationship with
endpoints and key pairs reversed, preserving existing names and round trips.
When export restores this historical TML direction, an explicit Ossie
cardinality is reversed with it so its meaning remains relative to the live
Ossie endpoints. Existing witnesses still guard stale endpoint metadata.

Key preservation follows the one side of the emitted cardinality. Wholly equi
one-to-one imports derive key candidates on both datasets; residual predicates
still prevent inferring an unconditional uniqueness constraint.

### What a join type is assumed to be

An Ossie relationship carries no join type. ThoughtSpot requires one on every
join. So a document this converter did not write has none to recover, and a
value has to be chosen.

The choice follows cardinality: a `MANY_TO_ONE` or `ONE_TO_ONE` relationship
becomes `LEFT_OUTER` and a `ONE_TO_MANY` one becomes `RIGHT_OUTER`, keeping the
many side (where measures typically live). An inner
join would drop every many-side row matching nothing on the one side, and lower
every measure computed over it with nothing on screen to say so.

Each assumption is reported under `TS-JOIN-TYPE-ASSUMED`, naming the value and
the cardinality it followed. A relationship whose original type is stashed —
every document that came from ThoughtSpot — keeps that type and reports nothing.

A `MANY_TO_MANY` relationship gets no join at all. ThoughtSpot accepts only
`MANY_TO_ONE`, `ONE_TO_MANY` and `ONE_TO_ONE` on a join, and refuses the
document outright otherwise, so there is no join for a type to be chosen for.
That is reported under `TS-JOIN-CARDINALITY-UNWRITABLE`, with the bridge-table
remedy.

## The `nonportable_extensions[THOUGHTSPOT]` payload

TML carries properties Ossie's core specification has no field for — a Connection name,
search-indexing settings, a display column's warehouse name when it differs from its
label, a join's exact type, and more. `TML → Ossie` stashes each one under a single
`nonportable_extensions` entry (`vendor_name: THOUGHTSPOT`) attached to the Ossie object it
came from; `Ossie → TML` reads the same entry back to reconstruct the original TML
property, so `TML → Ossie → TML` is lossless for everything TML itself can express.

```yaml
nonportable_extensions:
- vendor_name: THOUGHTSPOT
  data: {"_v": 1, "connection_name": "My Snowflake", "tml_object": "table"}
```

`data` is an object, as the core specification requires, carrying:

- `_v`, a shape version bumped only when the payload's *shape* changes, never for a
  value change — an unrecognised version is a hard failure rather than a silent
  misread of a shape this converter has never seen.
- Never a `guid`, `obj_id`, or `fqn` at any depth — object identity is instance-local
  and is refused outright rather than carried, at write time.
- Foreign-vendor `nonportable_extensions` entries on the same object pass through untouched
  in both directions.
- An object with nothing to stash gets no `nonportable_extensions[THOUGHTSPOT]` entry at
  all, so a converted document stays as small as its content requires.

`Ossie → TML` restores a stashed value only when it is still current: several keys
(a physical column's warehouse name, a relationship's verbatim join condition, a
dataset's TML object kind) are recorded alongside a witness copy of the live value they
were stashed next to, and the stash is used only when that witness still matches the
document's current value — an edit to the Ossie document since the stash was written
(retargeting a relationship, renaming a field) makes the stash stale for that key, and
the value is re-derived instead of silently reapplied to the wrong thing.

The full key vocabulary is documented in `src/ossie_thoughtspot/constants.py`, grouped
by which Ossie object each key's entry attaches to (model, dataset, relationship,
field/metric).

## Expression translation: what is not translated, and why

**A ThoughtSpot formula is captured verbatim under a `THOUGHTSPOT` dialect entry. A
portable `ANSI_SQL` sibling, also written to the top-level `sql`, is added only when the
whole expression is a single bare column reference — the one shape where portability is certain. Every other shape — a
function call, an operator expression, a runtime parameter, a formula cross-reference —
is recorded THOUGHTSPOT-only, with an issue explaining why no portable sibling was
produced.** No SQL dialect is ever re-rendered into another dialect in this converter,
in either direction.

This is a deliberate design position, not an oversight, and it is worth stating plainly
rather than leaving it to be inferred from reading `tml_to_ossie.py`:

1. **The specification's own default is pass-through.** `core-spec/spec.md` defines
   `nonportable_dialects[]` as a list of `{dialect, expression}` pairs precisely so a value a
   converter cannot translate can still travel, tagged with the dialect it is valid in.
   Emitting an untranslated ThoughtSpot expression under `THOUGHTSPOT` and stopping
   there is using the mechanism the specification provides for exactly this case, not
   working around a gap in it.
2. **No converter in this repository re-renders an expression from one SQL dialect into
   another.** Every sibling converter that meets a dialect it does not natively speak
   either passes the expression through under its own vendor dialect or falls back to
   `ANSI_SQL` when the source already provides one — none parses a foreign dialect's
   grammar and re-emits it in a different one. A hand-rolled reimplementation of that
   translation, done once per converter, is exactly the kind of duplicated, easy-to-get-
   subtly-wrong logic a shared SQL parser would exist to prevent — and no such shared
   parser exists in this project today. Building one is out of scope for a single
   converter to take on unilaterally.
3. **The reference converter (`databricks`) tags its own vendor dialect and
   reads that first**, falling back to `ANSI_SQL` only when the source document already
   provides it — it does not translate a foreign dialect into its own either. This
   converter follows the same shape: prefer `THOUGHTSPOT`, add `ANSI_SQL` only when it
   can be produced with certainty, never invent a translation.

**What "certain" means in practice.** A bare column reference (`[TABLE::Column]`) is the
one shape this converter resolves without ambiguity: the reference names a physical or
computed field this document already knows how to place, so the `ANSI_SQL` sibling is
just that field's own dataset-qualified name — no expression semantics are being
translated at all, only a reference being resolved. Everything past that — even a
composition ThoughtSpot's own documentation says is exactly equivalent to a portable
form — is left THOUGHTSPOT-only. `src/ossie_thoughtspot/expressions/reverse.py` records,
for testing and future use, which of ThoughtSpot's native functions compose into a
portable Ossie expression and which do not (`ReverseDisposition`: compose fully,
compose partially, resolve only to a dialect entry, or have no Ossie form at all) — but
this inventory is not yet called from the shipped `TML → Ossie` conversion path itself.
The current release is more conservative than what that inventory shows is possible: it
never guesses, so it never translates something it has not resolved to a certainty.

**The complementary direction.** `Ossie → TML` faces the reverse problem: rendering an
Ossie specification construct as a ThoughtSpot formula. There, `expressions/catalog.py`
maps all 146 constructs the Ossie expression language defines to a ThoughtSpot rendering
— 108 with a native equivalent, 37 as a `sql_*_op` pass-through (opaque,
warehouse-dialect-specific SQL ThoughtSpot cannot introspect, logged at WARNING every
time), and 1 (`EXISTS_IN()`) with no representation ThoughtSpot has a slot for at all
(logged at ERROR, never silently dropped). This direction *can* translate constructs to
their ThoughtSpot equivalents because the Ossie expression language — unlike an
arbitrary ThoughtSpot formula — is the one grammar this converter fully parses; nothing
here reads or re-renders raw ThoughtSpot formula syntax, or any other vendor's SQL.

Read together with the [coverage matrix](#coverage-matrix) below, this is the
converter's whole answer to "what does not survive a round trip and why": expressions
pass through by declared design; every other construct's loss is declared per row.

## Coverage matrix

Every construct this converter does not carry, with its consequence. Each row raises a
structured `ConverterIssue` at conversion time — nothing is dropped silently.

| # | Construct | Limitation | Consequence |
|---|---|---|---|
| L1 | Object identity (`guid`, `obj_id`, `fqn`) | Not carried — instance-local by construction | A round-tripped document imports as a new object |
| L2 | Row-level security (`rls_rules`) | Not carried — rule expressions name instance-local groups. **ERROR severity**: a single issue is raised, its message naming every affected table | RLS is unrepresentable in Ossie core and is security-bearing; rules must be re-applied in the target for each table named in the error |
| L3 | Presentation artifacts (Answers, Liveboards, charts) | Out of scope — Ossie models semantics, not visualisations | No loss to the semantic model |
| L4 | Spotter coaching objects | Separate object types; `ai_context.examples` is not interchangeable | Coaching must be re-created in the target |
| L5 | Aggregate-model associations (`aggregated_models`) | Entries are GUIDs of other Models — instance-local | Query routing is silently disabled; the issue is the only signal |
| L6 | Worksheets, Views, Sets, Alerts, Model Aliases | Predecessors or layers, not models | Convert the Model the alias points at instead |

## Known limitations

Separate from the coverage matrix above — this covers identifier derivation
correctness, not TML constructs.

`identifiers.py`'s `normalise()` folds diacritics via Unicode NFKD decomposition before
lowercasing and substituting, so accented Latin normalises correctly: `"Café"` ->
`"cafe"`, `"Ürün"` -> `"urun"`, `"Zürich"` -> `"zurich"`. A character with **no ASCII
decomposition** (Cyrillic, CJK, and similarly non-Latin scripts) is still dropped, not
transliterated, and a name with no ASCII alphanumerics surviving still raises
`ValueError`. There is also an open question NFKD does not settle: some accented Latin
folds to a *conventional* ASCII expansion rather than the bare decomposed letter —
German `"Müller"` decomposes to `"Muller"` here, not the conventional `"Mueller"` — and
choosing between them is a product decision left to a later change.

## Rules

Earlier revisions of this converter's comments and docstrings cited short, letter-plus-
number rule identifiers drawn from an internal construct/expression mapping reference
that is not part of this repository and is not publicly readable — a citation of that
shape in the shipped source was therefore unresolvable from inside this repository
alone. That has been resolved: every such citation has been rewritten to state the
substance it stood for directly, in place, so nothing shipped here depends on material
outside this repository. `tests/test_shipped_references.py` enforces this going
forward — it fails the suite if a citation of that shape reappears in any shipped
file.

**Before declaring any expression untranslatable, consult the function mapping.** Many
window and LOD constructs have exact native equivalents; declaring one untranslatable
without checking is an error.

## Generated reference documentation

`docs/` holds four Markdown reference documents, generated from this converter's own
code rather than hand-authored — the code is the single source of truth for the
mapping each one describes, so a document maintained separately would only be able to
drift from it:

- [`docs/expression-mapping.md`](docs/expression-mapping.md) — every Ossie
  specification construct, its classification and its ThoughtSpot rendering, generated
  from `expressions/catalog.py`'s `CATALOG`.
- [`docs/reverse-inventory.md`](docs/reverse-inventory.md) — every ThoughtSpot-only
  function with no specification counterpart, and how it composes (or does not) back
  into a portable Ossie expression, generated from `expressions/reverse.py`'s `REVERSE`.
- [`docs/datatype-map.md`](docs/datatype-map.md) — the bidirectional datatype map and
  which types are declared lossy, generated from `datatypes.py`.
- [`docs/vendor-payload.md`](docs/vendor-payload.md) — every
  `nonportable_extensions[THOUGHTSPOT]` key, its scope and how it is treated on the return
  trip, generated from `constants.py`'s `STASH_KEY_CLASSIFICATION`.

`tools/generate_reference_docs.py` produces all four; it is dev/tooling only — not a
runtime dependency, not part of the wheel, not a `[project.scripts]` entry point.
Regenerate with:

```bash
uv run --python 3.13 python tools/generate_reference_docs.py
```

`tests/test_reference_docs_current.py` regenerates on every test run and compares the
result against the committed files byte-for-byte, so a `docs/*.md` file that has
drifted from the code it describes fails the suite rather than going unnoticed.

## Development

```bash
uv run --python 3.13 pytest tests/ -v
```

`uv run` syncs the `dev` dependency group (declared via PEP 735 `[dependency-groups]`,
not an extra — `pytest`, plus `jsonschema` and `hypothesis` for the schema-validation and
property-based suites) and runs the tests in one step — see
`.github/workflows/converter-thoughtspot-ci.yml` for the CI invocation this mirrors,
run across every Python version this package declares support for.

## Future effort

The Apache Ossie specification is still evolving. As it adds or changes fields, this
converter will be updated to track them — extending the mapping and coverage in both
directions to keep the conversion current and to support as much as the format allows
over time. `expressions/reverse.py`'s classified inventory of ThoughtSpot-only functions
is a candidate foundation for a future, more ambitious `TML → Ossie` composition
strategy, once that expansion is deliberately taken on rather than folded into this
release.
