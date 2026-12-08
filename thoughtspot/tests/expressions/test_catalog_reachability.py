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
"""How much of the catalog the forward translator can actually select.

The catalog documents 146 constructs. `_match_ansi_call` can select 20 of
them, because it matches single-argument calls only, so 126 rows are
described in the generated reference and cannot be reached by any input.
Nothing measured that, which is why a gap this size was invisible: every row
had a template, a classification and a note, and looked implemented.

This pins the reachable set by name rather than by count. A count alone says
a number changed; a set says which construct arrived or left, which is the
reviewable fact. Widening the matcher should make this list grow, and the
diff is the evidence that it did.

**Reachable is not the same as translatable.** `COUNT(*)` is in the list:
the matcher selects it, and then `_translate_ansi_sql` recurses into `*`,
which is neither a reference nor a call, and refuses. Selection is a property
of the matcher; translation also needs every argument to parse. This test
measures the first, and `ossie/compliance/portability/` measures the second.
"""
from __future__ import annotations

import re

from ossie_thoughtspot.expressions.catalog import CATALOG
from ossie_thoughtspot.ossie_to_thoughtspot import _match_ansi_call

#: Catalog keys are written `NAME(arg, arg)` where the construct is a call.
#: Operators and phrases (`IS NULL`, `a + b`) are not, and are unreachable
#: through a call matcher by construction.
_CALL_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)\s*$")

#: Every catalog row `_match_ansi_call` can select today. Pinned by name.
REACHABLE_TODAY = (
    "ABS(x)",
    "APPROX_COUNT_DISTINCT(expr)",
    "AVG(expr)",
    "COUNT(*)",
    "COUNT(DISTINCT expr)",
    "COUNT(expr)",
    "LOWER(str)",
    "MAX(expr)",
    "MEDIAN(expr)",
    "MIN(expr)",
    "NULLIFZERO(expr)",
    "STDDEV(expr)",
    "STDDEV_POP(expr)",
    "STDDEV_SAMP(expr)",
    "SUM(expr)",
    "UPPER(str)",
    "VARIANCE(expr)",
    "VAR_POP(expr)",
    "VAR_SAMP(expr)",
    "ZEROIFNULL(expr)",
)


def _declared_call(key: str) -> tuple[str, list[str]] | None:
    """The call name and argument list a catalog key declares, if it is a call."""
    match = _CALL_KEY.match(key)
    if match is None:
        return None
    name, inner = match.group(1), match.group(2).strip()
    return name, ([] if not inner else [a.strip() for a in inner.split(",")])


def reachable_keys() -> set[str]:
    found = set()
    for key in CATALOG:
        declared = _declared_call(key)
        if declared is None:
            continue
        name, args = declared
        if _match_ansi_call(name, args or ["x"]) is not None:
            found.add(key)
    return found


def test_the_reachable_set_is_what_is_pinned():
    assert reachable_keys() == set(REACHABLE_TODAY)


def test_most_of_the_catalog_is_advertised_and_unreachable():
    """States the gap as a number so closing it is visible.

    Not an aspiration: this asserts the CURRENT state. When the matcher
    widens, this fails and the new figure is written here deliberately, in
    the same commit that earned it.
    """
    assert len(CATALOG) == 146
    assert len(reachable_keys()) == 20


def test_every_pinned_key_is_still_in_the_catalog():
    # A renamed or retired row would otherwise leave a stale name pinned here
    # and quietly shrink the reachable set without failing the set comparison
    # in a readable way.
    missing = [key for key in REACHABLE_TODAY if key not in CATALOG]
    assert not missing, f"pinned but no longer in the catalog: {missing}"
