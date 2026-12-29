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

# Compact Metabase semantic bundle

A single YAML/JSON file the converter accepts as an alternative to a full
Representation Format directory tree. It is a **companion** format for tests and
hand-authored inputs — not a Metabase product format.

```yaml
ossie_metabase_bundle: 1
name: shop                 # optional Ossie model name
database: Shop DB          # stamped on table_id / db_id when omitted on rows
tables:
  - name: ORDERS
    schema: PUBLIC         # optional; null/omitted for schemaless DBs
    description: ...
    fields:
      - name: ID
        base_type: type/BigInteger
        database_type: BIGINT
        semantic_type: type/PK
      - name: CUSTOMER_ID
        base_type: type/Integer
        database_type: INTEGER
        semantic_type: type/FK
        fk_target_field_id: [Shop DB, PUBLIC, CUSTOMERS, ID]
measures:
  - name: Order Count
    entity_id: ...         # optional
    creator_id: ...        # optional for hand fixtures
    table_id: [Shop DB, PUBLIC, ORDERS]
    definition:            # pMBQL measure body
      lib/type: mbql/query
      database: Shop DB
      stages:
        - lib/type: mbql.stage/mbql
          source-table: [Shop DB, PUBLIC, ORDERS]
          aggregation:
            - [count, {}]
metrics:
  - name: Gross Revenue
    type: metric           # defaulted if omitted
    database_id: Shop DB
    dataset_query: ...     # pMBQL or native
```

Entity objects may also carry `serdes/meta` exactly as in Representation Format;
the loader fills it in when missing.

## Representation Format directories

When `-i` is a directory, every `*.yaml` / `*.yml` under it is read. Entities are
selected by `serdes/meta[].model`:

| Model | Handling |
|-------|----------|
| `Table` | Dataset (inline `fields` array also accepted) |
| `Field` | Field on the table named by `table_id` |
| `Measure` | Dataset-scoped metric when the aggregation maps |
| `Card` with `type: metric` | Root metric when the query maps |
| `Card` with other `type` | Skipped with an issue |
| `Database`, dashboards, segments, … | Skipped |

Path layout is decorative; identity comes from entity fields, matching Metabase’s
own Representation Format rules.

### Table / Field layouts accepted

Metabase publishes two related on-disk shapes for warehouse metadata:

1. **Serialization-style** (Pro export): `databases/{db}/schemas/{schema}/tables/{table}/{table}.yaml`
   plus sibling `fields/{field}.yaml` and `measures/{measure}.yaml`.
2. **Database Metadata Format**: one `{table}.yaml` with an inline `fields:` array
   (no per-field files).

Import accepts both. Export writes the Serialization-style tree so measures stay
next to their table and Field files carry an explicit `table_id`.

User-content Cards (`type: metric`) are written under `collections/main/queries/`,
matching common Metabase export examples. Folder placement is not authoritative;
`collection_id` on the Card is.
