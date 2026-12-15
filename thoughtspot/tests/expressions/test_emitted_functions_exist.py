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
"""Nothing this converter emits may name a ThoughtSpot function that does not exist.

The gate the catalog did not have. Four rows emitted `nullif` or `isnotnull`
and twelve targeted `sql_number_aggregate_op`; none of those names is a
ThoughtSpot function, so every document reaching one of those rows produced a
formula the cluster rejects at import.

The suite did not catch it because ten tests asserted those exact names as the
EXPECTED output. A test written from the code it checks cannot disagree with
it. This one is written from evidence instead:
`NONEXISTENT_THOUGHTSPOT_FUNCTIONS` records names that were run against a live
cluster and refused, so it can contradict the catalog.

Scope, stated honestly. A denylist catches a name already disproven, never one
nobody has tried. It is not a completeness check and does not claim to be.
What it does guarantee is that a name, once disproven, cannot come back --
which is exactly how both defects above survived for months.
"""
from __future__ import annotations

import re

from ossie_thoughtspot.expressions._types import (
    NONEXISTENT_THOUGHTSPOT_FUNCTIONS,
    Variant,
)
from ossie_thoughtspot.expressions._types import Classification
from ossie_thoughtspot.expressions.catalog import CATALOG

#: A call in an emitted template: the name immediately before an opening paren.
#: Templates are ThoughtSpot formula text, where every call is spelled
#: `name ( ... )`, so this finds the emitted names and nothing else.
_CALL = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def _emitted_calls(template: str) -> set[str]:
    return set(_CALL.findall(template or ""))


def test_no_template_emits_a_nonexistent_function():
    """DIRECT rows only, and the exclusion is load-bearing.

    A DIRECT template IS ThoughtSpot formula text. A PASSTHROUGH template is
    WAREHOUSE SQL, destined for inside a `sql_*_op ( "..." , args )` wrapper,
    so `dense_rank()` in the DENSE_RANK row is the warehouse's function and is
    correct -- that row exists precisely because ThoughtSpot has no native
    dense ranking. Scanning it as formula text reports a defect that is not
    one. The ThoughtSpot-side name of a PASSTHROUGH row is its `Variant`,
    which the next test checks.
    """
    offenders = []
    for key, construct in sorted(CATALOG.items()):
        if construct.classification is not Classification.DIRECT:
            continue
        if not construct.template:
            continue
        for name in sorted(_emitted_calls(construct.template)):
            if name in NONEXISTENT_THOUGHTSPOT_FUNCTIONS:
                offenders.append(
                    f"{key}: template emits {name!r}, which does not exist "
                    f"({NONEXISTENT_THOUGHTSPOT_FUNCTIONS[name]})"
                )
    assert not offenders, "\n".join(offenders)


def test_no_variant_names_a_nonexistent_pass_through():
    # The sql_*_op family is emitted through Variant rather than a template,
    # which is why the twelve NUMBER_AGGREGATE rows were invisible to a scan
    # of template text alone.
    offenders = [
        f"Variant.{v.name} = {v.value!r}, which does not exist "
        f"({NONEXISTENT_THOUGHTSPOT_FUNCTIONS[v.value]})"
        for v in Variant
        if v.value in NONEXISTENT_THOUGHTSPOT_FUNCTIONS
    ]
    assert not offenders, "\n".join(offenders)


def test_the_gate_would_have_caught_the_defects_it_was_written_for():
    """Guards the gate. A checker that cannot fail is not a checker.

    Both historical templates are run through the same scan the test above
    uses. If `_CALL` stops finding call names, or an entry is dropped from
    the denylist, this fails rather than passing silently.
    """
    assert _emitted_calls("nullif ( {0} , 0 )") & set(
        NONEXISTENT_THOUGHTSPOT_FUNCTIONS
    ) == {"nullif"}
    assert _emitted_calls("if ( isnotnull ( {0} ) ) then {1} else {2}") & set(
        NONEXISTENT_THOUGHTSPOT_FUNCTIONS
    ) == {"isnotnull"}
    assert "sql_number_aggregate_op" in NONEXISTENT_THOUGHTSPOT_FUNCTIONS

    # And the corrected forms are clean.
    assert not _emitted_calls(
        "if ( {0} = 0 ) then null else {0}"
    ) & set(NONEXISTENT_THOUGHTSPOT_FUNCTIONS)
    assert not _emitted_calls("not ( isnull ( {0} ) )") & set(
        NONEXISTENT_THOUGHTSPOT_FUNCTIONS
    )
