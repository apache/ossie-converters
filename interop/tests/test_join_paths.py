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

import json
from pathlib import Path

import pytest

from interop.checks import Validator
from interop.join_paths import analyze, main

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "interop/fixtures/ambiguous-path.yaml"


@pytest.fixture(scope="module")
def validator():
    return Validator(ROOT)


def test_longer_route_and_explicit_impact(validator):
    model, messages = validator.validate(EXAMPLE)
    assert messages["errors"] == []
    binding = {
        "metric": "orders.revenue",
        "from": "orders",
        "to": "countries",
        "join_path": ["customer", "buyer_country"],
    }
    report = analyze(model, validator.module, [binding])
    assert report["ambiguous"] == [
        {
            "from": "orders",
            "to": "countries",
            "code": "E_AMBIGUOUS_PATH",
            "paths": [["customer", "buyer_country"], ["shipping"]],
        }
    ]
    assert report["reachable_pairs"] == 3
    assert report["impact"]["shipping"] == {"possible": ["orders.revenue"], "bound": []}
    assert report["impact"]["buyer_country"]["bound"] == ["orders.revenue"]
    model["relationships"].reverse()
    assert analyze(model, validator.module, [binding]) == report
    for change in [
        {"metric": "missing"},
        {"from": "customers"},
        {"join_path": ["customer"]},
        {"join_path": ["buyer_country", "customer"]},
    ]:
        with pytest.raises(ValueError):
            analyze(model, validator.module, [binding | change])


def test_directions_parallel_cycle_and_self(validator):
    model = {
        "datasets": [{"name": "a"}, {"name": "b"}],
        "relationships": [
            {"name": "ab", "from": "A", "to": "b", "cardinality": "OneToOne"},
            {"name": "ba", "from": "b", "to": "a", "cardinality": "OneToMany"},
            {"name": "loop", "from": "b", "to": "b"},
        ],
    }
    report = analyze(model, validator.module)
    assert report["reachable_pairs"] == 2
    assert report["ambiguous"] == [
        {"from": "a", "to": "b", "paths": [["ab"], ["ba"]], "code": "E_AMBIGUOUS_PATH"}
    ]
    with pytest.raises(ValueError, match="limit"):
        analyze(model, validator.module, limit=2)


def test_cli_matrix_and_nested_mapping(capsys):
    assert main(["--matrix"]) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"flights", "tpcds"}
    assert (
        main(
            [
                "--input",
                str(ROOT / "ossie/python/tests/ontology/fixtures/specs/AutoOntologyTPCH.yaml"),
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)["tpch"]
    assert (report["reachable_pairs"], len(report["ambiguous"])) == (19, 4)
    pair = next(
        p
        for p in report["ambiguous"]
        if (p["from"], p["to"]) == ("order_line_item", "nation")
    )
    assert sorted(map(len, pair["paths"])) == [2, 3, 3]


def test_unknown_homes_and_qualified_impact(validator):
    model, _ = validator.validate(
        ROOT / "interop/fixtures/contracts/keys-joined/input.yaml"
    )
    model["metrics"].extend(
        [
            {"name": "bare", "expression": {"sql": "SUM(amount)"}},
            {"name": "broken", "expression": {"sql": "SUM("}},
            {
                "name": "vendor",
                "expression": {
                    "nonportable_dialects": [{"dialect": "CUSTOM", "expression": "x"}]
                },
            },
        ]
    )
    result = analyze(model, validator.module)
    assert result["unresolved_metrics"] == ["bare", "broken", "vendor"]
    assert result["impact"]["orders_to_customer"]["possible"] == ["total_amount"]
    assert result["unique"] == [
        {"from": "orders", "to": "customer", "join_path": ["orders_to_customer"]}
    ]


@pytest.mark.parametrize(
    "change", [{"to": "absent"}, {"name": "CUSTOMER"}, {"cardinality": "ManyToMany"}]
)
def test_invalid_graph(validator, change):
    model, _ = validator.validate(EXAMPLE)
    model["relationships"][0].update(change)
    with pytest.raises((ValueError, KeyError)):
        analyze(model, validator.module)


def test_failed_run_never_prints_partial_report(capsys, tmp_path):
    bindings = tmp_path / "choices.json"
    bindings.write_text(
        '[{"metric":"orders.revenue","from":"orders","to":"countries","join_path":["shipping"]}]'
    )
    assert main(["--input", str(EXAMPLE), "--bindings", str(bindings)]) == 0
    assert json.loads(capsys.readouterr().out)["sales"]["impact"]["shipping"][
        "bound"
    ] == ["orders.revenue"]
    with pytest.raises(SystemExit) as exc:
        main(["--input", str(EXAMPLE), "--limit", "1"])
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""
