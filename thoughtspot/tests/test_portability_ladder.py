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
"""The upstream portability ladder, run here rather than only in the matrix.

`ossie/compliance/portability/` is the specification's own measurement ladder:
M0 to M8, each rung adding exactly one capability on top of the one below, so
a failure localises to a single construct. Its fixtures are Ossie documents
authored upstream -- the only documents in reach of this suite that this
converter did not produce.

That distinction is the point. Every other fixture here is a TML document of
our own, converted and compared. Such a corpus is structurally incapable of
exercising a shape we never emit, which is why ratios, CASE and multi-argument
calls went unnoticed: no test could have failed on them.

The ladder is already graded by the interop matrix, which reports FAIL on 11
of these 16 and changes no exit status, in a workflow that syncs 33
converters. So it was red, and running `pytest` here said nothing. This test
closes that: the same documents, in the suite a developer actually runs.

What is asserted is the CURRENT outcome, not an aspiration. Each entry is the
number of ERROR-severity issues conversion raises today. Widening the
translator changes these, the diff names the rung that was won, and the new
figure is written here in the commit that earned it.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ossie_thoughtspot import ossie_to_thoughtspot

LADDER = Path(__file__).resolve().parents[2] / "ossie" / "compliance" / "portability"

#: fixture stem -> ERROR-severity issues raised converting it, as of this commit.
#: Parsing took every rung through M6 to clean: arithmetic (M1), CASE inside an
#: aggregate and the FILTER clause (M3), AGG(dataset.metric) and a NULLIF-guarded
#: ratio (M5), DATE_TRUNC and DATEDIFF (M6). What remains is windows (M7, M8).
EXPECTED_ERRORS = {
    "m0_ansi_qualified": 0,
    "m0_ossiesql_qualified": 0,
    "m0_sum_bare": 0,
    "m1_scalar_field": 0,
    "m2_aggregates_bare": 0,
    "m2_aggregates_qualified": 0,
    "m3_filter_clause_bare": 0,
    "m3_filter_clause_qualified": 0,
    "m3_filtered_agg_bare": 0,
    "m3_filtered_agg_qualified": 0,
    "m4_cross_dataset": 0,
    "m5_agg_ref": 0,
    "m5_metric_ref": 0,
    "m6_date_scalars": 0,
    "m7_window_order": 2,
    "m8_ratio_to_total": 0,
}


def _fixtures() -> list[Path]:
    return sorted(LADDER.glob("m*/*.ossie.yaml"))


def _require_ladder() -> None:
    if not LADDER.is_dir():
        pytest.skip(f"ossie submodule not initialised: {LADDER} not found")


def test_the_ladder_is_present_and_complete():
    """Guards the two tests below, which would otherwise pass vacuously.

    A skipped ladder and an empty one look identical to a parametrised test
    that iterates over nothing.
    """
    _require_ladder()
    found = {path.stem.removesuffix(".ossie") for path in _fixtures()}
    assert found == set(EXPECTED_ERRORS), (
        f"ladder changed upstream: only here {sorted(found - set(EXPECTED_ERRORS))}, "
        f"only pinned {sorted(set(EXPECTED_ERRORS) - found)}"
    )


@pytest.mark.parametrize("name", sorted(EXPECTED_ERRORS))
def test_each_rung_converts_as_pinned(name):
    _require_ladder()
    path = next(p for p in _fixtures() if p.stem.removesuffix(".ossie") == name)
    result = ossie_to_thoughtspot.convert(yaml.safe_load(path.read_text()))
    errors = [i for i in result.issues.as_dicts() if i["severity"] == "ERROR"]
    assert len(errors) == EXPECTED_ERRORS[name], [
        (i["code"], i.get("object_ref")) for i in errors
    ]


def test_the_rung_this_converter_falls_off_at():
    """The headline, stated once so it cannot drift from the table above.

    M0 to M6 and M8 convert cleanly. M7 still fails on LAG and RANK, which
    have no ThoughtSpot form; its running total translates. Before the
    translator parsed its input it handled a bare aggregate over one column
    and nothing that combined anything, and fell off at M1.
    """
    _require_ladder()
    clean = {n for n, count in EXPECTED_ERRORS.items() if count == 0}
    assert clean == {
        "m0_ansi_qualified",
        "m0_ossiesql_qualified",
        "m0_sum_bare",
        "m1_scalar_field",
        "m2_aggregates_bare",
        "m2_aggregates_qualified",
        "m3_filter_clause_bare",
        "m3_filter_clause_qualified",
        "m3_filtered_agg_bare",
        "m3_filtered_agg_qualified",
        "m4_cross_dataset",
        "m5_agg_ref",
        "m5_metric_ref",
        "m6_date_scalars",
        "m8_ratio_to_total",
    }
