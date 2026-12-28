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

# GoodData Apache Ossie Converter

Bidirectional converter between GoodData's declarative Logical Data Model (LDM)
and the [Apache Ossie](https://github.com/apache/ossie)
semantic model specification.

Ossie input and output use one model per document, with `name`, `datasets`,
`relationships`, and `metrics` directly at the root beside `version`. Migrate
legacy `semantic_model` wrappers before conversion; see the
[format migration guidance](https://github.com/apache/ossie/blob/main/core-spec/spec.md#migrating-earlier-document-shapes).

## Features

- **GoodData → Ossie**: Convert a GoodData declarative LDM JSON to Ossie semantic model YAML
- **Ossie → GoodData**: Convert an Ossie semantic model YAML to GoodData declarative LDM JSON
- Preserves GoodData-specific metadata (labels, date granularities, geo types) via Ossie nonportable_extensions
- Generates dual-dialect expressions (ANSI_SQL + MAQL) for fields

On export, primary keys and relationship endpoints refer to Ossie field names.
GoodData uses the source column for the referencing side and the attribute ID
for the target. Key and target fields become attributes even without a
`dimension` entry. A key or target field whose source column already has an
attribute uses that attribute. A declared field takes precedence over a legacy
physical key.

A GoodData reference points at the grain of the dataset it references. A
dataset without `primary_key` takes as its grain the fields that its
`ManyToOne` and `OneToOne` relationships join on, when they all join on the
same fields. A relationship that joins on fields other than the grain is
exported with a warning.

## Usage

```python
import json
import yaml
from ossie_gooddata import gooddata_to_ossie, ossie_to_gooddata
from ossie_gooddata.models import gd_model_from_dict, gd_model_to_dict

# GoodData → Apache Ossie
with open("gooddata_ldm.json") as f:
    gd_model = gd_model_from_dict(json.load(f))
ossie_model = gooddata_to_ossie(gd_model, model_name="my_model")
with open("ossie_model.yaml", "w") as f:
    yaml.dump(ossie_model, f, default_flow_style=False)

# Apache Ossie → GoodData
with open("ossie_model.yaml") as f:
    ossie_data = yaml.safe_load(f)
gd_model = ossie_to_gooddata(ossie_data, data_source_id="my_datasource")
with open("gooddata_ldm.json", "w") as f:
    json.dump(gd_model_to_dict(gd_model), f, indent=2)
```

## Development

```bash
uv sync --group dev
uv run pytest
```

## Concept Mapping

| GoodData LDM | Ossie Semantic Model |
|---|---|
| Dataset | Dataset |
| Attribute (+ Labels) | Field with `dimension` metadata, or a field used as a key or relationship target |
| Fact | Any other field |
| Source column data type | Field `datatype` |
| Reference (FK) | Relationship |
| Date Instance | Dataset with `GOODDATA` custom_extension (`date_dimension: true`) |
| MAQL expression | Dialect entry (`dialect: MAQL`) |

### Source columns

The first field declared under a case-insensitive name supplies the grain
and both sides of a reference. Each dataset resolves its own fields.

On export, an `ANSI_SQL` entry takes precedence over the portable `sql`.
A bare name or one double-quoted identifier maps to a physical column.
For example, `"gross.weight"` maps to the single column `gross.weight`.
A calculation or qualified path raises an error that identifies the field.
Without SQL, the field name is the fallback.

On import, each attribute or fact's `sourceColumn` becomes one double-quoted
`ANSI_SQL` identifier. For example, `current_date` becomes `"current_date"`
so the query reads the column. Embedded double quotes are doubled. Field
names, keys, relationship endpoints and MAQL references keep their original
spelling.

### Data Types

| GoodData source type | Ossie `DataType` |
|---|---|
| `STRING` | `String` |
| `INT` | `Integer` |
| `NUMERIC` | `Decimal` |
| `BOOLEAN` | `Boolean` |
| `DATE` | `Date` |
| `TIMESTAMP` | `DateTime` |
| `TIMESTAMP_TZ` | `DateTimeTz` |

Only an explicitly present GoodData `sourceColumnDataType` becomes an Ossie
`datatype`. If GoodData omits the source type, the Ossie datatype remains
unspecified rather than being inferred from whether the field is an attribute or fact.

Unknown GoodData source types become `Opaque` and their exact value is retained in a
`GOODDATA` custom extension for lossless round trips. Regular GoodData attributes remain
explicitly non-time dimensions even when their source column has a temporal data type;
GoodData date instances continue to carry the time-dimension role.

## Limitations

- **Metrics are not converted.** GoodData metrics use MAQL, a context-aware metric language
  where dimensionality and filters are applied at report time. The current Ossie metric model
  is SQL-expression-based and cannot represent this paradigm.
- AggregatedFacts are not yet supported.
- Workspace data filters are not mapped.
- GoodData has only one `NUMERIC` source type, so exporting Ossie `Float` loses the
  distinction between approximate and exact numeric values.
- GoodData has no time-only source type. Ossie `Time` fields retain the existing
  attribute or fact default and emit a warning when exported.
- Ossie `Opaque` fields require an exact GoodData source type in their `GOODDATA`
  extension for lossless export; otherwise the role default is used with a warning.
