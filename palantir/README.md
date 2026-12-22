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

# Ossie Palantir Converter

Converts a Palantir ontology export into an Apache Ossie ontology.

| Module              | Direction |
|---------------------|-----------|
| `palantir_to_ossie` | Palantir ontology → Ossie model |

The converter produces an `OssieOntology` from
`ossie.ontology` in [`apache-ossie`](../ossie/python/README.md), which this package depends on
and resolves from the `ossie` submodule. From there `ossie.ontology` can write it as
Ossie spec YAML, or convert it onward to RelationalAI.

## Prerequisites

- [uv](https://docs.astral.sh/uv/) — Python package and dependency manager

Install uv if you don't have it:

```bash
brew install uv
```

## Setup

```bash
cd palantir
uv sync
```

## Generating / updating the lock file

`uv.lock` is produced by uv from `pyproject.toml`. Run this whenever you add or
change a dependency:

```bash
uv lock
uv sync
```

## Usage

The package is importable as `ossie_palantir` after installation:

```python
from pathlib import Path

from ossie.ontology.converter.ossie_to_spec.converter import OssieToSpecConverter
from ossie_palantir import PalantirParser, PalantirToOssieConverter

palantir_model = PalantirParser().parse(Path("palantir_export.zip"))
ontology = PalantirToOssieConverter().convert(palantir_model, "MY_DB", "MY_SCHEMA")
print(OssieToSpecConverter.convert(ontology).to_ossie_yaml())
```

`PalantirParser` accepts a `.zip` archive or an already extracted folder. By
default `PalantirToOssieConverter` parses and validates formulas into an AST;
pass the plain `FormulaFactory` from `ossie.ontology.model` to keep them as raw
text instead.

## Scripts

### `scripts/palantir_to_ossie.py`

Converts a Palantir ontology export (a `.zip` archive or an already extracted folder containing a Palantir ontology JSON and a `data_sets` folder of one or more dataset spec JSON files) into an Ossie-compliant YAML representation, printed to stdout.

**Usage:**

```bash
uv run python scripts/palantir_to_ossie.py path/to/palantir_export.zip
# or an extracted folder:
uv run python scripts/palantir_to_ossie.py path/to/palantir_export/
```

Warnings are written to stderr; the Ossie YAML is written to stdout.

**Environment variables (optional):**

| Variable                  | Default    | Description                                              |
|---------------------------|------------|----------------------------------------------------------|
| `SNOWFLAKE_DATABASE_NAME` | `PALANTIR` | Snowflake database name used to qualify table references |
| `SNOWFLAKE_SCHEMA_NAME`   | `PALANTIR` | Snowflake schema name used to qualify table references   |

If already set in your environment they will be picked up automatically. To override them for a single run:

```bash
SNOWFLAKE_DATABASE_NAME=MY_DB SNOWFLAKE_SCHEMA_NAME=MY_SCHEMA \
  uv run python scripts/palantir_to_ossie.py path/to/palantir_export.zip
```

## Running the tests

```bash
uv run pytest
```

`tests/test_relationalai.py` runs a Palantir export all the way through to
RelationalAI (PyRel) source. It is skipped unless the optional `relationalai`
extra is installed. That extra pulls in a proprietary SDK: read
[the `relationalai` extra](../relationalai/README.md#the-relationalai-extra) in
the relationalai README before installing it.

```bash
uv sync --extra relationalai
uv run pytest tests/test_relationalai.py
```

Regenerate pytest snapshots after an intentional output change:

```bash
uv run pytest --snapshot-update
```
