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

"""Direct SUM bindings must follow the referenced column, even after renaming."""

import json
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from interop.checks import Validator
from interop.contracts import check_document, check_sum_bindings
from interop.manifest import ManifestError, _document_assertions, load_manifest
from interop.report import write_report
from interop.runner import Runner, exit_code

ROOT = Path(__file__).resolve().parents[2]
TABLE = "shop.public.warehouse"


@pytest.fixture(scope="module")
def manifest():
    return load_manifest(ROOT / "interop/manifest.yaml", ROOT)


@pytest.fixture
def oracle(manifest):
    return deepcopy(manifest.document_regressions["bindings-distinct"].assertions)


@pytest.mark.parametrize(
    "case, labels, titles, first",
    [
        ("distinct", 2, 2, "mass_kg"),
        ("shared-title", 2, 1, "mass_kg"),
        ("shared-label", 1, 2, "mass_kg"),
        ("reversed", 1, 2, "price_eur"),
    ],
)
def test_binding_inputs(manifest, oracle, case, labels, titles, first):
    contract = manifest.document_regressions[f"bindings-{case}"]
    assert contract.category == "bindings"
    assert set(contract.targets) == {"dbt", "thoughtspot"}
    assert contract.assertions == oracle
    doc, messages = Validator(ROOT).validate(contract.input)
    assert not messages["errors"]
    fields = [f for f in doc["datasets"][0]["fields"] if "display_name" in f]
    assert fields[0]["name"] == first
    assert len({f["label"] for f in fields}) == labels
    assert len({f["display_name"] for f in fields}) == titles
    assert all(f["name"] != f["expression"]["sql"] for f in fields)
    assert check_document(doc, "bindings", oracle, input_stage=True)["grade"] == "OK"


@pytest.mark.parametrize("change", ["grain", "table", "aggregate", "multiple", "empty"])
def test_invalid_binding_expectations(oracle, tmp_path, change):
    items = oracle["metrics"]["total_price"]
    if change == "grain":
        items[0]["grain"] = "customers"
    elif change == "table":
        items[0].update(source="customers", grain="customers")
    elif change == "aggregate":
        items[0]["function"] = "avg"
    elif change == "multiple":
        items.append(items[0].copy())
    else:
        items.clear()
    path = tmp_path / "expectations.yaml"
    path.write_text(yaml.safe_dump(oracle))
    with pytest.raises(ManifestError):
        _document_assertions(path, "bindings")


@pytest.fixture
def returned(manifest):
    doc = yaml.safe_load(
        manifest.document_regressions["bindings-shared-label"].input.read_text()
    )
    for field, metric, alias in zip(
        doc["datasets"][0]["fields"][-2:],
        doc["metrics"],
        ["amount", "amount_2"],
        strict=True,
    ):
        field.pop("display_name")
        field["name"] = alias
        metric["expression"]["sql"] = f"SUM(parcels.{alias})"
        field["nonportable_extensions"] = [
            {
                "vendor_name": "THOUGHTSPOT",
                "data": {"db_column_name": field["expression"]["sql"]},
            }
        ]
    return doc


@pytest.mark.parametrize("input_stage", [True, False])
@pytest.mark.parametrize(
    "parts, grade",
    [
        (["shop", "public", "warehouse"], "OK"),
        (["shop", "public", "Warehouse"], "FAIL"),
        (["shop", "archive", "warehouse"], "FAIL"),
        (["shop.public", "warehouse"], "FAIL"),
        (["shop.public.warehouse"], "FAIL"),
    ],
)
def test_structured_source_keeps_identifier_boundaries(manifest, returned, oracle, input_stage, parts, grade):
    doc = returned
    if input_stage:
        doc = yaml.safe_load(manifest.document_regressions["bindings-distinct"].input.read_text())
    doc["datasets"][0]["source"] = {"kind": "table", "identifier": parts}
    result = check_document(doc, "bindings", oracle, input_stage=input_stage)
    assert result["grade"] == grade


def test_return_resolves_aliases_without_stashed_columns(returned, oracle):
    field = returned["datasets"][0]["fields"][-1]
    stash = field["nonportable_extensions"][0]["data"]
    stash["db_column_name"] = "weight"
    assert check_document(returned, "bindings", oracle)["grade"] == "OK"
    stash["db_column_name"] = "cost"
    field["expression"]["sql"] = "weight"
    result = check_document(returned, "bindings", oracle)
    assert result["grade"] == "FAIL"
    assert [c["path"] for c in result["checks"] if c["grade"] == "FAIL"] == [
        "metrics.total_price.bindings"
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(parcels.amount)",
        "SUM(other.amount_2)",
        'SUM("PARCELS".amount_2)',
        'SUM(parcels."Amount_2")',
        "SUM(amount_2)",
        "AVG(parcels.amount_2)",
        "SUM(DISTINCT parcels.amount_2)",
        "SUM(parcels.amount_2) OVER ()",
        "SUM(parcels.amount_2) FILTER (WHERE true)",
        "SUM(parcels.missing)",
        "SUM(parcels.amount_2) + 1",
        "SUM('parcels.amount_2')",
        "SUM(parcels.amount_2); SELECT 1",
    ],
)
def test_wrong_or_unsupported_metric(returned, oracle, sql):
    returned["metrics"][1]["expression"]["sql"] = sql
    assert check_document(returned, "bindings", oracle)["grade"] == "FAIL"


@pytest.fixture
def dbt():
    relation = {
        "database": "shop",
        "schema_name": "public",
        "alias": "warehouse",
        "relation_name": TABLE,
    }
    return {
        "semantic_models": [{"name": "parcels", "node_relation": relation}],
        "metrics": [
            {
                "name": name,
                "type": "simple",
                "config": {"meta": {"ossie": {"column": column}}},
                "type_params": {
                    "expr": column,
                    "metric_aggregation_params": {
                        "agg": "sum",
                        "semantic_model": "parcels",
                    },
                },
            }
            for name, column in [("total_mass", "weight"), ("total_price", "cost")]
        ],
    }


def test_dbt_ignores_stashed_metadata(tmp_path, oracle, dbt):
    path = tmp_path / "manifest.json"
    first, second = dbt["metrics"]
    first["config"]["meta"]["ossie"]["column"] = "cost"
    path.write_text(json.dumps(dbt))
    assert check_sum_bindings(path, oracle, "dbt")["grade"] == "OK"
    first["config"]["meta"]["ossie"]["column"] = "weight"
    first["type_params"]["expr"], second["type_params"]["expr"] = "cost", "weight"
    path.write_text(json.dumps(dbt))
    result = check_sum_bindings(path, oracle, "dbt")
    assert [
        c["actual"][0]["column"] for c in result["checks"] if c["grade"] == "FAIL"
    ] == ["cost", "weight"]


@pytest.mark.parametrize(
    "change",
    [
        "model",
        "table",
        "slot",
        "aggregate",
        "literal",
        "expression",
        "duplicate",
        "extra-metric",
        "type",
        "filter",
        "input_measures",
        "join_to_timespine",
        "non_additive_dimension",
        "missing",
    ],
)
def test_wrong_dbt_reference(tmp_path, oracle, dbt, change):
    params = dbt["metrics"][1]["type_params"]
    relation = dbt["semantic_models"][0]["node_relation"]
    if change == "model":
        params["metric_aggregation_params"]["semantic_model"] = "other"
    elif change == "table":
        relation.update(alias="other", relation_name="shop.public.other")
    elif change == "slot":
        relation["alias"] = "other"
    elif change == "aggregate":
        params["metric_aggregation_params"]["agg"] = "avg"
    elif change == "literal":
        params["expr"] = "'cost'"
    elif change == "expression":
        params["expr"] = "cost + 1"
    elif change == "duplicate":
        dbt["metrics"].append(dbt["metrics"][0])
    elif change == "extra-metric":
        dbt["metrics"].append({**dbt["metrics"][0], "name": "unexpected"})
    elif change == "type":
        dbt["metrics"][0]["type"] = "derived"
    elif change == "filter":
        dbt["metrics"][0]["filter"] = "weight > 0"
    elif change in ("input_measures", "join_to_timespine"):
        params[change] = True
    elif change == "non_additive_dimension":
        params["metric_aggregation_params"][change] = {"name": "day"}
    else:
        dbt["metrics"].pop()
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(dbt))
    assert check_sum_bindings(path, oracle, "dbt")["grade"] == "FAIL"


@pytest.mark.parametrize(
    "change",
    [
        "valid",
        "swapped",
        "weight-twice",
        "cost-twice",
        "formula",
        "owner",
        "source",
        "aggregate",
        "mismatch",
        "column",
        "duplicate",
        "literal",
        "extra-table",
        "model-owner",
        "missing-formula",
        "duplicate-column",
        "compound",
        "join",
        "missing-file",
    ],
)
def test_tml_follows_formula_and_table_references(tmp_path, oracle, change):
    table = {
        "name": "parcels",
        "db": "shop",
        "schema": "public",
        "db_table": "warehouse",
        "columns": [
            {"name": "Amount", "db_column_name": "weight"},
            {"name": "Amount_2", "db_column_name": "cost"},
        ],
    }
    props = {"column_type": "MEASURE", "aggregation": "SUM"}
    model = {
        "model_tables": [{"name": "parcels"}],
        "columns": [
            {"name": "total_mass", "formula_id": "f1", "properties": props},
            {"name": "total_price", "formula_id": "f2", "properties": props.copy()},
        ],
        "formulas": [
            {"id": "f2", "expr": "sum ( [parcels::Amount_2] )"},
            {"id": "f1", "expr": "SUM([parcels::Amount])"},
        ],
    }
    price, mass = model["formulas"]
    if change == "swapped":
        mass["expr"], price["expr"] = price["expr"], mass["expr"]
    elif change == "weight-twice":
        price["expr"] = mass["expr"]
    elif change == "cost-twice":
        mass["expr"] = price["expr"]
    elif change == "formula":
        model["columns"][0]["formula_id"] = "f2"
    elif change == "owner":
        price["expr"] = "SUM([other::Amount_2])"
    elif change == "source":
        table["db_table"] = "other"
    elif change == "aggregate":
        price["expr"] = "avg([parcels::Amount_2])"
        model["columns"][1]["properties"]["aggregation"] = "AVG"
    elif change == "mismatch":
        model["columns"][1]["properties"]["aggregation"] = "AVERAGE"
    elif change == "column":
        table["columns"][1]["db_column_name"] = "weight"
    elif change == "duplicate":
        model["formulas"].append(mass.copy())
    elif change == "literal":
        price["expr"] = "'sum([parcels::Amount_2])'"
    elif change == "extra-table":
        model["model_tables"].append({"name": "other"})
    elif change == "model-owner":
        model["model_tables"][0]["name"] = "other"
    elif change == "missing-formula":
        model["columns"][0]["formula_id"] = "missing"
    elif change == "duplicate-column":
        table["columns"].append(table["columns"][0].copy())
    elif change == "compound":
        price["expr"] += " + 1"
    elif change == "join":
        model["model_tables"][0]["joins"] = [{"name": "other"}]
    if change != "missing-file":
        (tmp_path / "a.table.tml").write_text(yaml.safe_dump({"table": table}))
    (tmp_path / "a.model.tml").write_text(yaml.safe_dump({"model": model}))
    result = check_sum_bindings(tmp_path, oracle, "thoughtspot")
    assert result["grade"] == ("OK" if change == "valid" else "FAIL")
    if change in ("weight-twice", "cost-twice"):
        failed = [c for c in result["checks"] if c["grade"] == "FAIL"]
        metric = "total_price" if change == "weight-twice" else "total_mass"
        assert [c["path"] for c in failed] == [f"metrics.{metric}.bindings"]
        assert failed[0]["actual"][0]["column"] == change.split("-")[0]
    if change == "swapped":
        assert [
            c["actual"][0]["column"] for c in result["checks"] if c["grade"] == "FAIL"
        ] == ["cost", "weight"]


@pytest.mark.parametrize("wrong", ["native", "returned", None])
def test_independent_stages_and_titles(tmp_path, manifest, dbt, wrong):
    contract = manifest.document_regressions["bindings-distinct"]
    after = yaml.safe_load(contract.input.read_text())
    after["datasets"][0]["fields"][1]["display_name"] = "Area"
    if wrong == "native":
        dbt["metrics"][1]["type_params"]["expr"] = "weight"
    if wrong == "returned":
        after["datasets"][0]["source"] = "shop.public.other"
    script = [sys.executable, "-c", "import shutil,sys; shutil.copyfile(*sys.argv[1:])"]
    (tmp_path / "native").write_text(json.dumps(dbt))
    (tmp_path / "returned").write_text(yaml.safe_dump(after))
    target = replace(
        manifest.converters["dbt"],
        cwd=tmp_path,
        export_command=script + ["native", "{output}"],
        import_command=script + ["returned", "{output}"],
    )
    runner = Runner(
        ROOT, replace(manifest, converters={"dbt": target}), tmp_path, prepare=False
    )
    runner.report["preparations"]["dbt"] = {"grade": "OK", "reason": "", "commands": []}
    row = runner.document_regression("bindings-distinct", contract, "dbt")
    assert row["native_assertions"]["grade"] == ("FAIL" if wrong == "native" else "OK")
    assert row["assertions"]["grade"] == ("FAIL" if wrong == "returned" else "OK")
    assert row["grade"] == ("FAIL" if wrong else "OK")
    runner.report["document_regressions"] = [row]
    write_report(runner.report, tmp_path)
    saved = json.loads((tmp_path / "results.json").read_text())["document_regressions"][
        0
    ]
    assert saved["field_titles"]["input"]["region"]["display_name"] is None
    assert saved["field_titles"]["returned"]["region"]["display_name"] == "Area"
    report = (tmp_path / "report.md").read_text()
    assert (
        f"| {row['id']} | {row['native_assertions']['grade']} | {row['assertions']['grade']} |"
        in report
    )
    assert exit_code(runner.report) == 0
    assert exit_code(runner.report, strict=True) == int(bool(wrong))


@pytest.mark.parametrize(
    "sql", ["'cost'", "other.cost", "cost + 1", "cost; SELECT 1", '"Cost"']
)
def test_return_requires_a_direct_physical_column(returned, oracle, sql):
    returned["datasets"][0]["fields"][-1]["expression"]["sql"] = sql
    assert check_document(returned, "bindings", oracle)["grade"] == "FAIL"


def test_duplicate_field_does_not_hide_behind_a_valid_reference(returned, oracle):
    fields = returned["datasets"][0]["fields"]
    fields.append(fields[-1].copy())
    assert check_document(returned, "bindings", oracle)["grade"] == "FAIL"


@pytest.mark.parametrize("sql", ["SuM(PARCELS.AmOuNt_2)", 'sum("parcels"."amount_2")'])
def test_logical_alias_lookup(returned, oracle, sql):
    returned["metrics"][1]["expression"]["sql"] = sql
    assert check_document(returned, "bindings", oracle)["grade"] == "OK"


def test_ambiguous_logical_alias(returned, oracle):
    fields = returned["datasets"][0]["fields"]
    fields.append({**fields[-1], "name": "AMOUNT_2"})
    assert check_document(returned, "bindings", oracle)["grade"] == "FAIL"
