# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Every document of the pinned Ossie checkout's `examples/` and portability ladder
(`compliance/portability/`) converts, with the warnings pinned here, or fails for the reason
given here.
"""

import re
from pathlib import Path

import pytest

from ossie_phoenixai import ConversionError, convert_ossie_to_phoenixai

OSSIE = Path(__file__).resolve().parents[2] / "ossie"

# Ontology and mapping documents are not core semantic models: the pinned validator, which
# checks a document against the core schema, rejects them, and the converter raises.
NOT_A_SEMANTIC_MODEL = "not a valid Ossie model"
ANSI = "ANSI_SQL_READ_AS_OSSIE"
# A field with a window function (a row-level window, which Ossie allows) has no Semantic View
# form: a dimension cannot contain a window function.
WINDOW_FIELD = "UNSUPPORTED_REFERENCE"
LAYER3 = "METRIC_UNDEFINED_BY_SPEC"

EXPECTED = {
    "compliance/portability/m0/m0_ossiesql_qualified.ossie.yaml": [],
    "compliance/portability/m0/m0_sum_bare.ossie.yaml": [],
    "compliance/portability/m1/m1_scalar_field.ossie.yaml": [],
    "compliance/portability/m2/m2_aggregates_bare.ossie.yaml": [],
    "compliance/portability/m2/m2_aggregates_qualified.ossie.yaml": [],
    "compliance/portability/m3/m3_filter_clause_bare.ossie.yaml": [],
    "compliance/portability/m3/m3_filter_clause_qualified.ossie.yaml": [],
    "compliance/portability/m3/m3_filtered_agg_bare.ossie.yaml": [],
    "compliance/portability/m3/m3_filtered_agg_qualified.ossie.yaml": [],
    "compliance/portability/m4/m4_cross_dataset.ossie.yaml": [],
    "compliance/portability/m5/m5_agg_ref.ossie.yaml": [],
    "compliance/portability/m5/m5_metric_ref.ossie.yaml": [],
    "compliance/portability/m6/m6_date_scalars.ossie.yaml": [],
    "compliance/portability/m7/m7_window_order.ossie.yaml": [WINDOW_FIELD] * 3,
    "compliance/portability/m8/m8_ratio_to_total.ossie.yaml": [WINDOW_FIELD] * 2,
    # The source of `refunds` is one name, without a database.
    "examples/dataset_sources.yaml": ["SOURCE_UNSUPPORTED"],
    "examples/flights.mapping.yaml": NOT_A_SEMANTIC_MODEL,
    "examples/flights.ontology.yaml": NOT_A_SEMANTIC_MODEL,
    "examples/flights.semantic_model.yaml": [],
    "examples/flights.yaml": NOT_A_SEMANTIC_MODEL,
    "examples/foaf_owl_import.yaml": NOT_A_SEMANTIC_MODEL,
    "examples/minimal.json": [],
    "examples/minimal.yaml": [],
    "examples/people.mapping.yaml": NOT_A_SEMANTIC_MODEL,
    "examples/people.ontology.yaml": NOT_A_SEMANTIC_MODEL,
    "examples/people.semantic_model.yaml": [],
    "examples/renamed_fields.yaml": [ANSI],
    "examples/sap_business_partner.mapping.yaml": NOT_A_SEMANTIC_MODEL,
    "examples/sap_business_partner.ontology.yaml": NOT_A_SEMANTIC_MODEL,
    "examples/sap_business_partner.semantic_model.yaml": [],
    # Three model-scoped window metrics, which Layer 3 rejects (wide_table_semantics.md 5.2).
    "examples/tpcds_semantic_model.yaml": ["NONPORTABLE_EXTENSION_IGNORED"] + [LAYER3] * 3,
}


def _documents():
    found = [*OSSIE.glob("examples/*.yaml"), *OSSIE.glob("examples/*.json")]
    found += OSSIE.glob("compliance/portability/m*/*.yaml")
    return sorted(str(path.relative_to(OSSIE)) for path in found)


@pytest.mark.meta
def test_every_document_has_an_expectation():
    assert _documents() == sorted(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
@pytest.mark.rule("upstream.documents")
def test_document(name):
    text = (OSSIE / name).read_text(encoding="utf-8")
    expected = EXPECTED[name]
    if isinstance(expected, str):
        with pytest.raises(ConversionError, match=re.escape(expected)):
            convert_ossie_to_phoenixai(text)
        return
    result = convert_ossie_to_phoenixai(text)
    assert [str(warning.code) for warning in result.warnings] == expected
    assert result.sql.count("CREATE SEMANTIC VIEW ") >= 1
