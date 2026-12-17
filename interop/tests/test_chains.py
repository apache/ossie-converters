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

"""Metric view chains: per-measure assertions and their manifest validation."""

import copy
from pathlib import Path

import pytest
import yaml

from interop.contracts import check_export_refusal, check_metric_view_chain
from interop.manifest import ManifestError, _chain, load_manifest
from interop.runner import exit_code

ROOT = Path(__file__).resolve().parents[2]
CHAIN = "pbi-measures-to-metric-view"
STDERR = "[table 'Sales' measure 'Order Count'] DAX measure kept as-is; not translated\n"
DAX_REASON = "no DATABRICKS entry and no sql; the DAX text is not read as Databricks SQL"
REFUSAL = {"dataset": "Sales", "fields": {"AmountWithTax": DAX_REASON}}
# The deploy stderr with #424 and without #564 (every plain column refused as well).
REFUSED_WITHOUT_564 = """error: dataset Sales has no metric view:
  fields[SalesKey]: no DATABRICKS entry and no sql; the ANSI_SQL text is not read as Databricks SQL
  fields[Amount]: no DATABRICKS entry and no sql; the ANSI_SQL text is not read as Databricks SQL
  fields[AmountWithTax]: no DATABRICKS entry and no sql; the DAX text is not read as Databricks SQL
"""
# The deploy stderr with #564 merged: AmountWithTax is the only refused field.
REFUSED_WITH_564 = """error: dataset Sales has no metric view:
  fields[AmountWithTax]: no DATABRICKS entry and no sql; the DAX text is not read as Databricks SQL
"""


def _ossie(total_sql="SUM(Sales.Amount)"):
    return {
        "name": "sales_model",
        "datasets": [
            {
                "name": "Sales",
                "source": "retail.dbo.sales",
                "fields": [{"name": "Amount", "expression": {"sql": "amount"}}],
            }
        ],
        "metrics": [
            {"name": "Total Sales", "expression": {"sql": total_sql}},
            {
                "name": "Order Count",
                "expression": {
                    "nonportable_dialects": [
                        {"dialect": "DAX", "expression": "COUNTROWS ( Sales )"}
                    ]
                },
            },
        ],
    }


def _views(measures=None):
    if measures is None:
        measures = [{"name": "Total Sales", "expr": "SUM(amount)"}]
    return {"Sales": {"version": "1.1", "source": "retail.dbo.sales", "measures": measures}}


def _expectations():
    return {
        "measures": {
            "Total Sales": {
                "table": "Sales",
                "outcome": "survives",
                "sql": "SUM(Sales.Amount)",
                "view": "Sales",
            },
            "Order Count": {
                "table": "Sales",
                "outcome": "refused",
                "reason": "COUNTROWS has no OSSIE_SQL_2026 form yet",
            },
        }
    }


def _check(ossie=None, views=None, stderr=STDERR, expectations=None):
    return check_metric_view_chain(
        ossie if ossie is not None else _ossie(),
        views if views is not None else _views(),
        stderr,
        expectations if expectations is not None else _expectations(),
    )


def _failed(result):
    return [check["path"] for check in result["checks"] if check["grade"] == "FAIL"]


def test_declared_loss_that_stays_absent_is_listed_not_failed():
    expectations = _expectations()
    expectations["measures"]["Total Sales"] = {
        "table": "Sales",
        "outcome": "lost",
        "sql": "SUM(Sales.Amount)",
        "reason": "model-scoped measure",
    }
    result = _check(views=_views([]), expectations=expectations)
    assert result["grade"] == "OK"
    assert result["known_losses"] == [
        {"measure": "Total Sales", "reason": "model-scoped measure"}
    ]


def test_survivor_with_equal_expression_passes_without_losses():
    result = _check()
    assert result["grade"] == "OK"
    assert result["known_losses"] == []


@pytest.mark.parametrize("expr", ["sum(AMOUNT)", "SUM( amount )"])
def test_expression_comparison_normalises_case_and_spacing(expr):
    assert _check(views=_views([{"name": "Total Sales", "expr": expr}]))["grade"] == "OK"


@pytest.mark.parametrize(
    ("mutate", "failing"),
    [
        (
            lambda e, v, o: v.update(_views([{"name": "Total Sales", "expr": "SUM(price)"}])),
            "views.Sales.measures.Total Sales.expr",
        ),
        (
            lambda e, v, o: v.update(_views([])),
            "views.measures",
        ),
        (
            lambda e, v, o: v.update(
                _views(
                    [
                        {"name": "Total Sales", "expr": "SUM(amount)"},
                        {"name": "Ghost", "expr": "SUM(amount)"},
                    ]
                )
            ),
            "views.measures",
        ),
        (
            lambda e, v, o: o["metrics"][0]["expression"].update(sql="SUM(Sales.Price)"),
            "measures.Total Sales.sql",
        ),
        (
            lambda e, v, o: e["measures"]["Total Sales"].update(outcome="lost"),
            "views.measures",
        ),
        (
            lambda e, v, o: e["measures"].pop("Order Count"),
            "measures.names",
        ),
        (
            lambda e, v, o: o["metrics"].append({"name": "Net", "expression": {"sql": "1"}}),
            "measures.names",
        ),
    ],
)
def test_wrong_or_missing_members_fail(mutate, failing):
    expectations, views, ossie = _expectations(), _views(), _ossie()
    mutate(expectations, views, ossie)
    result = _check(ossie=ossie, views=views, expectations=expectations)
    assert result["grade"] == "FAIL"
    assert failing in _failed(result)


def test_refused_measure_must_be_reported_by_the_import():
    result = _check(stderr="no diagnostics\n")
    assert result["grade"] == "FAIL"
    assert "measures.Order Count.reported" in _failed(result)


def test_declared_loss_that_starts_to_survive_fails_until_the_oracle_changes():
    expectations = _expectations()
    expectations["measures"]["Total Sales"] = {
        "table": "Sales",
        "outcome": "lost",
        "sql": "SUM(Sales.Amount)",
        "reason": "model-scoped measure",
    }
    result = _check(expectations=expectations)
    assert result["grade"] == "FAIL"
    assert "views.measures" in _failed(result)
    assert result["known_losses"] == []


def _chain_entry(expectations_path, **overrides):
    entry = {
        "source": "microsoft",
        "fixture": "sales",
        "target": "databricks",
        "import": ["uv", "run", "ossie-microsoft", "-i", "{input}", "-o", "{output}"],
        "export": ["uv", "run", "ossie-databricks", "deploy", "{input}", "-o", "{output}"],
        "expectations": expectations_path,
    }
    entry.update(overrides)
    return entry


@pytest.fixture(scope="module")
def converters():
    return load_manifest(ROOT / "interop/manifest.yaml", ROOT).converters


def test_manifest_registers_the_power_bi_chain():
    chain = load_manifest(ROOT / "interop/manifest.yaml", ROOT).chains[CHAIN]
    assert (chain.source, chain.fixture, chain.target) == ("microsoft", "sales", "databricks")
    assert "--translate-dax" in chain.import_command
    assert chain.export_command[:4] == ["uv", "run", "--no-sync", "ossie-databricks"]
    assert "deploy" in chain.export_command
    assert set(chain.measures) == {"Total Sales", "Order Count"}
    assert chain.refusal == REFUSAL


def test_well_formed_chain_entry_is_accepted(tmp_path, converters):
    (tmp_path / "expectations.yaml").write_text(
        yaml.safe_dump({"version": 1, "measures": _expectations()["measures"]}),
        encoding="utf-8",
    )
    chain = _chain(CHAIN, _chain_entry("expectations.yaml"), tmp_path, converters)
    assert set(chain.measures) == {"Total Sales", "Order Count"}


@pytest.mark.parametrize(
    "mutation",
    [
        lambda entry, m: m["Total Sales"].update(outcome="maybe"),
        lambda entry, m: m["Total Sales"].pop("view"),
        lambda entry, m: m["Total Sales"].update(outcome="lost", reason="x"),
        lambda entry, m: m["Order Count"].update(sql="SUM(x)"),
        lambda entry, m: m["Order Count"].update(reason=""),
        lambda entry, m: entry.update(target="unregistered"),
        lambda entry, m: entry.update(fixture="missing"),
        lambda entry, m: entry.update(export=["uv", "run", "{unknown}"]),
    ],
)
def test_malformed_chain_entries_are_rejected(tmp_path, converters, mutation):
    measures = copy.deepcopy(_expectations()["measures"])
    entry = _chain_entry("expectations.yaml")
    mutation(entry, measures)
    (tmp_path / "expectations.yaml").write_text(
        yaml.safe_dump({"version": 1, "measures": measures}), encoding="utf-8"
    )
    with pytest.raises(ManifestError):
        _chain(CHAIN, entry, tmp_path, converters)


@pytest.mark.parametrize("stderr", [REFUSED_WITH_564, REFUSED_WITHOUT_564])
def test_declared_refusal_passes_with_or_without_the_column_change(stderr):
    result = check_export_refusal(False, stderr, REFUSAL)
    assert result["grade"] == "OK", _failed(result)


def test_undeclared_export_success_is_a_failure():
    assert check_export_refusal(True, "", None)["grade"] == "OK"
    assert check_export_refusal(False, "boom\n", None)["grade"] == "FAIL"


def test_declared_refusal_that_exports_fails():
    result = check_export_refusal(True, "", REFUSAL)
    assert result["grade"] == "FAIL"
    assert "export.exit" in _failed(result)


@pytest.mark.parametrize(
    "stderr",
    [
        # The field is refused with a different reason.
        REFUSED_WITH_564.replace("the DAX text", "the ANSI_SQL text"),
        # AmountWithTax is not refused at all.
        "error: dataset Sales has no metric view:\n  fields[Amount]: other\n",
        # The dataset-level header is missing.
        REFUSED_WITH_564.replace("dataset Sales has no metric view:", "dataset Other:"),
        # A measure was refused: a translated measure would be lost.
        REFUSED_WITH_564 + "  metrics[Total Sales]: no DATABRICKS entry and no sql\n",
    ],
)
def test_declared_refusal_with_other_evidence_fails(stderr):
    assert check_export_refusal(False, stderr, REFUSAL)["grade"] == "FAIL"


def test_manifest_accepts_a_declared_export_refusal(tmp_path, converters):
    (tmp_path / "expectations.yaml").write_text(
        yaml.safe_dump(
            {"version": 1, "measures": _expectations()["measures"], "export_refusal": REFUSAL}
        ),
        encoding="utf-8",
    )
    chain = _chain(CHAIN, _chain_entry("expectations.yaml"), tmp_path, converters)
    assert chain.refusal == REFUSAL


@pytest.mark.parametrize(
    "refusal",
    [
        {"dataset": "", "fields": REFUSAL["fields"]},
        {"dataset": "Sales", "fields": {}},
        {"dataset": "Sales", "fields": {"AmountWithTax": ""}},
        {"dataset": "Sales", "fields": REFUSAL["fields"], "extra": "x"},
        {"fields": REFUSAL["fields"]},
    ],
)
def test_malformed_export_refusal_is_rejected(tmp_path, converters, refusal):
    (tmp_path / "expectations.yaml").write_text(
        yaml.safe_dump(
            {"version": 1, "measures": _expectations()["measures"], "export_refusal": refusal}
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError):
        _chain(CHAIN, _chain_entry("expectations.yaml"), tmp_path, converters)


def test_strict_exit_code_counts_chain_failures_but_not_known_losses():
    base = {
        "harness_errors": [],
        "preparations": {},
        "sources": [],
        "cases": [],
        "regressions": [],
        "document_regressions": [],
    }
    assert exit_code({**base, "chains": [{"grade": "LOSSY"}]}, strict=True) == 0
    assert exit_code({**base, "chains": [{"grade": "FAIL"}]}, strict=True) == 1
