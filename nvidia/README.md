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

# Apache Ossie ↔ NVIDIA Auto Ontology Converter

Converts between [Apache Ossie](https://github.com/apache/ossie/blob/main/core-spec/spec.md)
semantic models and [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology)
(formerly GSF) model documents. Runs offline: no Auto Ontology instance,
database or network needed. Auto Ontology itself uses this converter for its
Ossie import and export, and an Auto Ontology → Ossie → Auto Ontology round
trip keeps its IDs, SQL and native metadata.

Ossie documents hold one model at the root; legacy `semantic_model` wrappers
are rejected.

On import, the converter quotes physical column names that contain uppercase
letters or punctuation, or match SQL keywords such as `order` and `current_date`.
This also applies to fields added for keys.

## Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

## Usage

```bash
# Ossie → Auto Ontology
uv run ossie-nvidia-auto-ontology export -i model.yaml -o model.auto_ontology.yaml \
  --database-name tpcds

# Auto Ontology → Ossie, optionally with an ontology and mapping
uv run ossie-nvidia-auto-ontology import -i model.auto_ontology.yaml -o model.yaml \
  --ontology-output model.ontology.yaml --mapping-output model.mapping.yaml
```

- `--database-name` sets the database for `schema.table` sources.
- `--name` overrides the Ossie model name.
- `--embedded-ontology-output` writes the ontology with the mapping embedded,
  for tools that don't read mapping documents yet.
- Without `-o`, output goes to stdout.
- Invalid input exits non-zero with the error on stderr.

The same conversions are available from Python as
`convert_ossie_to_auto_ontology`, `convert_auto_ontology_to_ossie` and
`convert_auto_ontology_to_ossie_ontology`; they raise
`AutoOntologyConversionError` on invalid input.

## Mapping

Field and metric export skips opaque `OSSIE_SQL_2026` entries in
`nonportable_dialects`. When one is the only entry and there is no top-level
`sql`, export reports an error naming the field or metric.

For a model metric over one dataset, the exporter expands `AGG(dataset.metric)`
in top-level `sql` before resolving fields. The analysis SQL and column links
then refer to the underlying columns. The dataset metric needs top-level `sql`
over declared fields. Unresolved references, source measures and compositions
across datasets raise an error naming the model metric.

For a portable model metric that combines aggregates from different datasets,
the exporter evaluates each aggregate in a scalar subquery over its own source.
For example, the employee count in `store_productivity` includes stores with
no sales and counts each store once. This applies to `SUM`, `COUNT`, `AVG`,
`MIN` and `MAX` when each aggregate reads one dataset and every column is
inside an aggregate. Explicit native SQL keeps its existing handling.
Import restores the portable expression only when regenerating it gives
the same SQL.

| Ossie | Auto Ontology |
|---|---|
| Dataset | Term representing one catalog table |
| Field backed by one column (bare, or double-quoted in `ANSI_SQL`, `OSSIE_SQL_2026` or `SNOWFLAKE`) | Term column attribute |
| Field `datatype` | Physical type of that column |
| Computed field | SQL attribute |
| Metric | Custom analysis |
| Relationship | Join and foreign keys, from the many side; one join per pair of tables |

When a table references itself, its own key identifies each object in the
ontology. For example, a hierarchy can use `(tenant_id, node_id)` for the node
and `(tenant_id, parent_id)` for the parent link. Both use the same tenant.

When you change the single join key between two datasets on a round trip,
the converter updates the metric join if the stored SQL matches the query
it generated for the original key. It preserves a native `WHERE` filter when
that is the only added outer clause, even if the filter contains a nested
`UNION`. Check any references to the old key in the filter itself.

If the stored SQL starts with the original generated query but adds an
extra `JOIN`, an `ON` condition, or an outer clause such as `GROUP BY`,
`HAVING`, `ORDER BY`, `LIMIT` or `UNION`, the converter preserves the entire
SQL and issues a `UserWarning` naming the metric. For example, changing
the relationship from buyer to payer can leave a grouped metric counting
buyers. Review its join before importing. Reformatted SQL and ambiguous
join paths can prevent detection, so review those manually even if there
is no warning.

## Loading into Auto Ontology

Auto Ontology imports either this converter's output or the Ossie model
itself. Use **Settings → Import / Export**, or the API with an
[API token](https://github.com/NVIDIA/auto-ontology/blob/main/docs/authentication.md#api-tokens)
from an admin account:

```bash
curl --fail-with-body -X POST "$AUTO_ONTOLOGY_URL/api/model/import" \
  -H "x-api-key: $AUTO_ONTOLOGY_API_TOKEN" \
  -F file=@model.auto_ontology.yaml
```

The instance needs a connection for every database in the document.
`POST /api/model/export` with `{"format": "ossie"}` exports the model as Ossie.

## Limitations

- Each Auto Ontology term must represent exactly one table.
- A round trip keeps a term's `generation_status` and `generation_note`
  when its description is unchanged. Editing the description drops the old
  generation metadata so the new text is no longer marked as a fallback.
- Unquoted field names in primary keys, unique keys and relationship columns
  match without regard to case. For example, if field `buyer` reads
  `customer_id`, a join on `BUYER` uses `customer_id`. Ambiguous matches
  raise an error. Unmatched physical column names still pass through.
- Auto Ontology keeps one join per pair of tables and records foreign keys one
  column pair at a time. When several Ossie relationships link the same two
  tables, one keeps the join (the one in the embedded native document, else
  the one with the most columns, first on a tie) and the others get foreign keys only.
  On a fresh export, generated SQL uses the same join as the catalog, but
  datasets that read the same table each keep their own.
  Converting that output back to Ossie cannot always regroup them: leftover
  relationships into different target columns come back as one relationship
  that needs all their column pairs to match, and a relationship whose column
  pairs all belong to a wider one between the same tables does not come back.
- If a field originally read a column of the same name, changing that field
  updates the generated metric projection and its column references. A
  trailing native filter still refers to the columns it originally named.
- Auto Ontology display names become `snake_case` identifiers; the original
  names are kept as synonyms.
- `ai_context`, dimensions, synonyms and custom extensions have no
  Auto Ontology equivalent and are dropped on export.
- Import embeds the full native document in an `NVIDIA_AUTO_ONTOLOGY`
  extension to keep the round trip intact, so Ossie files from large catalogs
  are large.
- Auto Ontology joins and foreign keys carry no cardinality, and lead from
  the referencing columns to a key. A `OneToMany` relationship therefore
  comes back as `ManyToOne`, with `from` and `to` swapped.
- Export states `OneToOne` for a relationship whose two sides are keys of
  their datasets, and no cardinality, which Ossie reads as `ManyToOne`,
  otherwise. Auto Ontology marks columns unique from a sample of their rows,
  so export keeps a unique key only for a single column that a relationship
  leads to. A `OneToOne` relationship whose `from` side is a unique key
  rather than the primary key therefore comes back as `ManyToOne`.

## Tests

```bash
uv run pytest
```
