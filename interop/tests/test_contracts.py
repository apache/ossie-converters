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

"""Regression fixtures and mutations for the remaining interoperability traps."""

import json
import os
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from interop.checks import Validator, compare_inventory
from interop.contracts import (
    _DIALECTS,
    check_document,
    check_lookml_portable_sql,
    check_native_sources,
    table_parts,
)
from interop.manifest import (
    Manifest,
    ManifestError,
    _document_assertions,
    load_manifest,
)
from interop.report import write_report
from interop.runner import Runner, exit_code

ROOT = Path(__file__).resolve().parents[2]
# Every dialect the contract reads, so a new row is exercised without a test edit.
SQL_DIALECTS = sorted(_DIALECTS)
# These quote an identifier with backticks. In BigQuery a double-quoted token is a string.
BACKTICK_DIALECTS = {"BIGQUERY", "DATABRICKS"}


def regression(name):
    return load_manifest(ROOT / "interop/manifest.yaml", ROOT).document_regressions[
        name
    ]


def document(name):
    return yaml.safe_load(regression(name).input.read_text())


@pytest.mark.parametrize(
    "name",
    [
        "dialect-databricks-only",
        "dialect-snowflake-only",
        "dialect-ossie-sql-2026-only",
        "keys-single",
        "keys-composite",
        "keys-unique-only",
        "keys-joined",
        "source-two-part",
        "source-three-part",
        "source-quoted-parts",
    ],
)
def test_independent_inputs_pass_core_validation_and_their_oracles(name):
    contract = regression(name)
    data, validation = Validator(ROOT).validate(contract.input)
    assert not validation["errors"], validation
    assert (
        check_document(data, contract.category, contract.assertions, input_stage=True)[
            "grade"
        ]
        == "OK"
    )
    base_targets = {"cube", "databricks", "dbt"}
    dialect_targets = {"omni", "sigma"} if contract.category == "dialect" else set()
    # thoughtspot reads the portable dialect but not another vendor's SQL, so
    # it is registered on the portable contract alone. On the two vendor-only
    # contracts a FAIL would be permanent noise about a capability that
    # converter does not claim.
    portable_only = {"thoughtspot"} if name == "dialect-ossie-sql-2026-only" else set()
    assert set(contract.targets) == base_targets | dialect_targets | portable_only


def test_portable_dialect_contract_supplies_top_level_sql():
    data = document("dialect-ossie-sql-2026-only")
    for member in data["datasets"][0]["fields"] + data["metrics"]:
        assert set(member["expression"]) == {"sql"}


@pytest.mark.parametrize("name", ["portable-sql-only", "portable-sql-precedence"])
def test_portable_sql_fixtures_pass_validation_and_their_oracles(name):
    contract = regression(name)
    data, validation = Validator(ROOT).validate(contract.input)
    assert not validation["errors"], validation
    assert (
        check_document(data, contract.category, contract.assertions, input_stage=True)[
            "grade"
        ]
        == "OK"
    )
    assert set(contract.targets) == {
        "bigquery",
        "cube",
        "databricks",
        "dbt",
        "honeydew",
        "omni",
        "sigma",
    }


@pytest.mark.parametrize(
    "mutation",
    [
        lambda data: data["datasets"][0]["fields"].pop(2),
        lambda data: data["datasets"][0]["fields"][2]["expression"]["nonportable_dialects"][
            0
        ].update(expression="discounted_amount"),
        lambda data: data.update(metrics=[]),
        lambda data: data["metrics"][0]["expression"]["nonportable_dialects"][0].update(
            expression="0"
        ),
        lambda data: data["metrics"][0]["expression"]["nonportable_dialects"][0].update(
            expression="SUM(other.amount)"
        ),
        lambda data: data["metrics"][0]["expression"]["nonportable_dialects"][0].update(
            dialect="DAX"
        ),
    ],
)
def test_missing_members_and_defaulted_or_wrong_expressions_fail(mutation):
    name = "dialect-databricks-only"
    data = document(name)
    mutation(data)
    assert (
        check_document(data, "dialect", regression(name).assertions)["grade"] == "FAIL"
    )


@pytest.mark.parametrize(
    "dialect", SQL_DIALECTS
)
def test_returned_dialect_labels_and_self_qualification_may_normalize(dialect):
    name = "dialect-databricks-only"
    data = document(name)
    for field in data["datasets"][0]["fields"]:
        field["expression"]["nonportable_dialects"][0]["dialect"] = dialect
    data["datasets"][0]["fields"][2]["expression"]["nonportable_dialects"][0]["expression"] = (
        "orders.amount * 0.9"
    )
    data["metrics"][0]["expression"]["nonportable_dialects"][0].update(
        dialect=dialect, expression="sum(amount)"
    )
    assert check_document(data, "dialect", regression(name).assertions)["grade"] == "OK"


@pytest.mark.parametrize(
    ("sql", "expected"),
    [('"amount"', "OK"), ('"Amount"', "FAIL"), ("price", "FAIL"), (None, "FAIL")],
)
def test_sigma_return_requires_matching_sql_beside_native_formula(sql, expected):
    name = "dialect-databricks-only"
    data = document(name)
    field = data["datasets"][0]["fields"][1]
    field["expression"]["nonportable_dialects"] = [{"dialect": "SIGMA", "expression": "[amount]"}]
    if sql is not None:
        field["expression"]["nonportable_dialects"].append(
            {"dialect": "ANSI_SQL", "expression": sql}
        )
    result = check_document(
        data, "dialect", regression(name).assertions, native_dialect="SIGMA"
    )
    assert result["grade"] == expected


@pytest.mark.parametrize(
    "dialect", SQL_DIALECTS
)
@pytest.mark.parametrize("qualifier", ["ORDERS", "OrDeRs", '"orders"'])
def test_self_qualifier_ownership_normalizes_unquoted_case(dialect, qualifier):
    if dialect in BACKTICK_DIALECTS:
        qualifier = qualifier.replace('"', "`")
    name = "dialect-databricks-only"
    data = document(name)
    data["metrics"][0]["expression"]["nonportable_dialects"][0].update(
        dialect=dialect, expression=f"SUM({qualifier}.AMOUNT)"
    )
    data["datasets"][0]["fields"][2]["expression"]["nonportable_dialects"][0].update(
        dialect=dialect, expression=f"{qualifier}.AMOUNT * 0.9"
    )
    assert check_document(data, "dialect", regression(name).assertions)["grade"] == "OK"


@pytest.mark.parametrize(
    "dialect", SQL_DIALECTS
)
@pytest.mark.parametrize(
    "qualifier", ['"ORDERS"', '"OrDeRs"', "customers", "analytics.orders"]
)
def test_qualifier_case_normalization_cannot_hide_other_owners(dialect, qualifier):
    if dialect in BACKTICK_DIALECTS:
        qualifier = qualifier.replace('"', "`")
    name = "dialect-databricks-only"
    data = document(name)
    data["metrics"][0]["expression"]["nonportable_dialects"][0].update(
        dialect=dialect, expression=f"SUM({qualifier}.amount)"
    )
    result = check_document(data, "dialect", regression(name).assertions)
    assert result["grade"] == "FAIL"
    assert any(
        "unexpected dataset qualifier" in (check["error"] or "")
        for check in result["checks"]
    )


def test_input_with_an_accidental_ansi_fallback_cannot_claim_dialect_only_coverage():
    name = "dialect-databricks-only"
    data = document(name)
    data["datasets"][0]["fields"][0]["expression"]["nonportable_dialects"].append(
        {"dialect": "ANSI_SQL", "expression": "order_id"}
    )
    assert (
        check_document(data, "dialect", regression(name).assertions, input_stage=True)[
            "grade"
        ]
        == "FAIL"
    )


@pytest.mark.parametrize(
    ("mutation", "path"),
    [
        (lambda data: data["datasets"][1]["fields"].pop(), "datasets.orders.fields"),
        (lambda data: data["metrics"].clear(), "metrics.names"),
        (
            lambda data: data["datasets"][1].update(source="analytics.public.refunds"),
            "datasets.orders.source",
        ),
        (
            lambda data: data["metrics"][0]["expression"].update(
                sql="SUM(refunds.refund_amount)"
            ),
            "metrics.total_amount.expression",
        ),
        (
            lambda data: data["metrics"][0]["expression"].update(sql="SUM(amount)"),
            "metrics.total_amount.expression",
        ),
        (
            lambda data: data["datasets"][1]["fields"][-1]["expression"].update(
                sql="amount * 0.8"
            ),
            "datasets.orders.fields.net_amount.expression.sql",
        ),
    ],
)
def test_portable_sql_contract_rejects_changed_members_and_bindings(mutation, path):
    name = "portable-sql-precedence"
    data = document(name)
    mutation(data)
    result = check_document(data, "portable-sql", regression(name).assertions)
    assert any(
        check["path"] == path and check["grade"] == "FAIL" for check in result["checks"]
    )


@pytest.mark.parametrize("owner", ["orders", "refunds"])
def test_portable_sql_metric_can_return_with_its_binding_in_dataset_scope(owner):
    name = "portable-sql-only"
    data = document(name)
    metric = data.pop("metrics")[0]
    metric["expression"] = {
        "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(amount)"}]
    }
    next(dataset for dataset in data["datasets"] if dataset["name"] == owner)[
        "metrics"
    ] = [metric]
    result = check_document(data, "portable-sql", regression(name).assertions)
    assert result["grade"] == ("OK" if owner == "orders" else "FAIL")
    if owner == "refunds":
        assert any(
            check["path"] == "metrics.total_amount.dataset" and check["grade"] == "FAIL"
            for check in result["checks"]
        )


@pytest.fixture
def portable_lookml(tmp_path):
    path = tmp_path / "native.lkml"
    path.write_text("""
view: refunds {
  sql_table_name: `analytics.public.refunds` ;;
  dimension: refund_id { sql: ${TABLE}.refund_id ;; }
  dimension: refund_amount { sql: ${TABLE}.amount ;; }
}
view: orders {
  sql_table_name: `analytics.public.orders` ;;
  dimension: id { sql: ${TABLE}.id ;; }
  dimension: amount { sql: ${TABLE}.amount ;; }
  dimension: net_amount { sql: ${TABLE}.amount * 0.9 ;; }
  measure: total_amount { type: sum sql: ${orders.amount} ;; }
}
""")
    return path


@pytest.mark.parametrize(("before", "after", "grade"), [
    ("", "", "OK"),
    ("${TABLE}.refund_id", "${TABLE}.refund_id + 1", "FAIL"),
    ("${orders.amount}", "${refunds.refund_amount}", "FAIL"),
    ("analytics.public.orders", "other.public.orders", "FAIL"),
    ("dimension: amount", "dimension: other_amount", "FAIL"),
])
def test_native_lookml_checks_portable_expressions_sources_and_bindings(
    portable_lookml, before, after, grade,
):
    if before:
        portable_lookml.write_text(portable_lookml.read_text().replace(before, after))
    result = check_lookml_portable_sql(
        portable_lookml, regression("portable-sql-precedence").assertions,
    )
    assert result["grade"] == grade, result


@pytest.mark.parametrize("changed", [False, True])
def test_lookml_export_contract_is_checked_without_an_importer(
    tmp_path, portable_lookml, monkeypatch, changed,
):
    if changed:
        portable_lookml.write_text(
            portable_lookml.read_text().replace("${TABLE}.refund_id", "${TABLE}.refund_id + 1")
        )
    manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
    converter = manifest.converters["bigquery"]
    assert converter.import_command is None
    runner = Runner(ROOT, Manifest({"bigquery": converter}, {}), tmp_path / "run", prepare=False)
    monkeypatch.setattr(runner, "acceptance", lambda *args, **kwargs: {
        "grade": "OK", "reason": "", "commands": [], "diagnostics": [],
        "native_gate": {"grade": "SKIP"}, "output": str(portable_lookml),
        "content": {"files": [str(portable_lookml)], "members": 6},
    })
    result = runner.document_regression(
        "portable-sql-precedence", regression("portable-sql-precedence"), "bigquery",
    )
    assert result["grade"] == ("FAIL" if changed else "OK"), result
    assert result["native_assertions"]["grade"] == result["grade"]
    assert result["output"] == str(portable_lookml)


def test_portable_sql_precedence_fixture_requires_a_distinct_legacy_expression():
    name = "portable-sql-precedence"
    data = document(name)
    data["metrics"][0]["expression"]["nonportable_dialects"][0]["expression"] = "sum(ORDERS.amount)"
    result = check_document(
        data, "portable-sql", regression(name).assertions, input_stage=True
    )
    assert any(
        check["path"] == "metrics.total_amount.conflict" and check["grade"] == "FAIL"
        for check in result["checks"]
    )


def test_primary_key_becoming_unique_is_reported_as_a_role_change():
    name = "keys-single"
    data = document(name)
    ds = data["datasets"][0]
    ds["unique_keys"].append(ds.pop("primary_key"))
    result = check_document(data, "keys", regression(name).assertions)
    assert result["grade"] == "FAIL"
    assert (
        next(
            check for check in result["checks"] if check["path"].endswith("primary_key")
        )["actual"]
        == []
    )


@pytest.mark.parametrize("name", ["keys-composite", "keys-unique-only"])
def test_composite_keys_cannot_be_flattened_into_independent_unique_columns(name):
    data = document(name)
    ds = data["datasets"][0]
    cols = ds.pop("primary_key", None) or ds.pop("unique_keys")[0]
    ds.setdefault("unique_keys", []).extend([[column] for column in cols])
    assert check_document(data, "keys", regression(name).assertions)["grade"] == "FAIL"


def test_key_column_order_is_not_a_false_preservation_failure():
    name = "keys-composite"
    data = document(name)
    data["datasets"][0]["primary_key"].reverse()
    assert check_document(data, "keys", regression(name).assertions)["grade"] == "OK"


def test_key_declaration_without_its_fields_is_not_preservation():
    name = "keys-single"
    data = document(name)
    data["datasets"][0]["fields"].pop(0)
    result = check_document(data, "keys", regression(name).assertions)
    assert result["grade"] == "FAIL"
    assert any(
        check["path"].endswith("key_fields") and check["grade"] == "FAIL"
        for check in result["checks"]
    )


def test_keys_are_checked_per_dataset_including_joined_dimensions():
    name = "keys-joined"
    data = document(name)
    data["datasets"][1].pop("primary_key")
    result = check_document(data, "keys", regression(name).assertions)
    assert any(
        check["path"] == "datasets.customer.primary_key" and check["grade"] == "FAIL"
        for check in result["checks"]
    )
    assert (
        next(
            check
            for check in result["checks"]
            if check["path"] == "datasets.orders.primary_key"
        )["grade"]
        == "OK"
    )


@pytest.mark.parametrize(
    "source",
    [
        "orders",
        "public.orders",
        "other.public.orders",
        "analytics.other.orders",
        "analytics.public.orders; other.public.orders",
    ],
)
def test_missing_or_changed_source_qualification_fails(source):
    name = "source-three-part"
    data = document(name)
    data["datasets"][0]["source"] = source
    assert (
        check_document(data, "sources", regression(name).assertions)["grade"] == "FAIL"
    )


@pytest.mark.parametrize(
    ("name", "parts"),
    [
        ("source-tag", ["tag"]),
        ("source-customer", ["schema_a", "customer"]),
        ("source-table-parts", ["schema_a", "customer"]),
        ("source-table-dot", ["schema_a.customer"]),
    ],
)
def test_producer_sources_keep_their_identifier_boundaries(tmp_path, name, parts):
    contract = regression(name)
    data, validation = Validator(ROOT).validate(contract.input)
    assert not validation["errors"], validation
    assert table_parts(contract.assertions["sources"][0]) == parts
    assert check_document(data, "sources", contract.assertions)["grade"] == "OK"
    assert check_native_sources(contract.input, "ossie", contract.assertions)["grade"] == "OK"
    unchanged = compare_inventory(data, deepcopy(data))
    assert not unchanged["added"] and not unchanged["removed"]

    # Splitting a literal dot or flattening a qualified name changes identity.
    changed = deepcopy(data)
    wrong = ["schema_a.customer"] if len(parts) == 2 else ["schema_a", "customer"]
    changed["datasets"][0]["source"] = {"kind": "table", "identifier": wrong}
    path = tmp_path / "changed.yaml"
    path.write_text(yaml.safe_dump(changed), encoding="utf-8")
    assert check_document(changed, "sources", contract.assertions)["grade"] == "FAIL"
    assert check_native_sources(path, "ossie", contract.assertions)["grade"] == "FAIL"
    changes = compare_inventory(data, changed)
    assert changes["added"] and changes["removed"]


@pytest.mark.parametrize("parts", [[], [""], [None], "tag", ["Schema_A", "customer"]])
def test_structured_source_rejects_invalid_or_changed_parts(parts):
    data = document("source-table-parts")
    data["datasets"][0]["source"]["identifier"] = parts
    oracle = regression("source-table-parts").assertions
    assert check_document(data, "sources", oracle)["grade"] == "FAIL"


@pytest.mark.parametrize(
    ("expected", "actual", "grade"),
    [
        ("Schema_A.customer", ["schema_a", "customer"], "OK"),
        ("Schema_A.customer", ["Schema_A", "customer"], "FAIL"),
        ('"Schema_A".customer', ["Schema_A", "customer"], "OK"),
        ('"Schema_A".customer', ["schema_a", "customer"], "FAIL"),
        ('"Schema_A".customer', "Schema_A.customer", "FAIL"),
        ('"Schema_A".customer', '"Schema_A".CUSTOMER', "OK"),
    ],
)
def test_source_case_depends_on_the_identifier_representation(tmp_path, expected, actual, grade):
    data = document("source-table-parts")
    data["datasets"][0]["source"] = (
        {"kind": "table", "identifier": actual} if isinstance(actual, list) else actual
    )
    oracle = {"sources": [expected]}
    path = tmp_path / "returned.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert check_document(data, "sources", oracle)["grade"] == grade
    assert check_native_sources(path, "ossie", oracle)["grade"] == grade


@pytest.mark.parametrize("source", ["``", "schema..orders", "tag alias", "tag; other"])
def test_invalid_table_references_fail(source):
    data = document("source-tag")
    data["datasets"][0]["source"] = source
    assert check_document(data, "sources", {"sources": ["tag"]})["grade"] == "FAIL"


@pytest.mark.parametrize("wrong_slot", [None, "database", "schema_name", "alias"])
def test_one_part_dbt_source_uses_only_the_alias_slot(tmp_path, wrong_slot):
    relation = {"relation_name": "tag", "alias": "tag"}
    if wrong_slot:
        relation[wrong_slot] = "other"
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"semantic_models": [{"name": "orders", "node_relation": relation}]}))
    result = check_native_sources(path, "dbt", {"sources": ["tag"]})
    assert result["grade"] == ("FAIL" if wrong_slot else "OK")


def test_quoted_dots_are_identifier_content_not_extra_qualifiers():
    assert table_parts("`analytics.prod`.`sales.area`.`Orders`") == [
        "analytics.prod",
        "sales.area",
        "Orders",
    ]
    name = "source-quoted-parts"
    data = document(name)
    data["datasets"][0]["source"] = "analytics.prod.sales.area.Orders"
    assert (
        check_document(data, "sources", regression(name).assertions)["grade"] == "FAIL"
    )


def test_unquoted_case_normalization_preserves_identity():
    name = "source-three-part"
    data = document(name)
    data["datasets"][0]["source"] = "ANALYTICS.PUBLIC.ORDERS"
    assert check_document(data, "sources", regression(name).assertions)["grade"] == "OK"


@pytest.mark.parametrize("malformed", [False, True])
def test_native_dbt_slots_are_checked_even_when_the_source_string_round_trips(
    tmp_path, malformed
):
    name = "source-quoted-parts"
    contract = regression(name)
    assert (
        check_document(document(name), "sources", contract.assertions)["grade"] == "OK"
    )
    relation = {
        "database": "`analytics.prod`",
        "schema_name": "`sales.area`",
        "alias": "`Orders`",
        "relation_name": "`analytics.prod`.`sales.area`.`Orders`",
    }
    if malformed:
        relation.update(
            database="`analytics", schema_name="prod`", alias="`sales.area`.`Orders`"
        )
    path = tmp_path / "native.json"
    path.write_text(
        json.dumps({"semantic_models": [{"name": "orders", "node_relation": relation}]})
    )
    result = check_native_sources(path, "dbt", contract.assertions)
    assert result["grade"] == ("FAIL" if malformed else "OK")


@pytest.mark.parametrize("native_format", ["cube", "databricks", "dbt"])
def test_native_three_part_sources_pass_and_changed_catalog_fails(
    tmp_path, native_format
):
    contract = regression("source-three-part")
    if native_format == "cube":
        data = {"cubes": [{"name": "orders", "sql_table": "analytics.public.orders"}]}
        changed = {"cubes": [{"name": "orders", "sql_table": "other.public.orders"}]}
    elif native_format == "databricks":
        data = {"source": "analytics.public.orders"}
        changed = {"source": "other.public.orders"}
    else:
        data = {
            "semantic_models": [
                {
                    "name": "orders",
                    "node_relation": {
                        "database": "analytics",
                        "schema_name": "public",
                        "alias": "orders",
                    },
                }
            ]
        }
        changed = deepcopy(data)
        changed["semantic_models"][0]["node_relation"]["database"] = "other"
    path = tmp_path / ("native.json" if native_format == "dbt" else "native.yaml")
    path.write_text(json.dumps(data))
    assert (
        check_native_sources(path, native_format, contract.assertions)["grade"] == "OK"
    )
    path.write_text(json.dumps(changed))
    assert (
        check_native_sources(path, native_format, contract.assertions)["grade"]
        == "FAIL"
    )


@pytest.mark.parametrize(
    "mutation",
    [
        lambda data: data["document_regressions"]["keys-single"].update(
            category="unknown"
        ),
        lambda data: data["document_regressions"]["keys-single"].update(targets=[]),
        lambda data: data["document_regressions"]["keys-single"].update(
            targets=["cube", "cube"]
        ),
        lambda data: data["document_regressions"]["keys-single"].update(targets=[[]]),
        lambda data: data["document_regressions"]["keys-single"].update(
            targets=["unknown"]
        ),
        lambda data: data["document_regressions"]["keys-single"].update(
            input="interop/fixtures/contracts"
        ),
    ],
)
def test_document_regression_configuration_is_validated_before_execution(
    tmp_path, mutation
):
    data = yaml.safe_load((ROOT / "interop/manifest.yaml").read_text())
    mutation(data)
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ManifestError):
        load_manifest(path, ROOT)


@pytest.mark.parametrize(
    "name, mutation",
    [
        (
            "keys-single",
            lambda data: data["datasets"]["orders"].update(primary_key="order_id"),
        ),
        (
            "keys-single",
            lambda data: data["datasets"]["orders"].update(
                unique_keys=[["a", "b"], ["b", "a"]]
            ),
        ),
        ("dialect-databricks-only", lambda data: data.update(dialect="DAX")),
        ("dialect-databricks-only", lambda data: data.update(metrics={})),
        ("source-three-part", lambda data: data.update(sources=[])),
        ("source-three-part", lambda data: data.update(version=True)),
        ("portable-sql-only", lambda data: data.update(input_form="dialects-only")),
        (
            "portable-sql-only",
            lambda data: data["metrics"]["total_amount"].update(dataset="missing"),
        ),
    ],
)
def test_malformed_document_oracles_are_configuration_errors(tmp_path, name, mutation):
    contract = regression(name)
    data = deepcopy(contract.assertions)
    mutation(data)
    path = tmp_path / "oracle.yaml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ManifestError):
        _document_assertions(path, contract.category)


@pytest.mark.parametrize(
    "name, mode, expected",
    [
        ("dialect-databricks-only", "valid", "OK"),
        ("dialect-databricks-only", "wrong-expression", "FAIL"),
        ("keys-single", "drop-key", "FAIL"),
        ("source-three-part", "wrong-native", "FAIL"),
        ("source-three-part", "wrong-source", "FAIL"),
        ("dialect-databricks-only", "empty", "EMPTY"),
        ("keys-single", "exit", "FAIL"),
        ("keys-single", "blocked", "SKIP"),
    ],
)
def test_document_runner_retains_failures_snapshots_and_strict_status(
    tmp_path, name, mode, expected
):
    manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
    contract = manifest.document_regressions[name]
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(document(name)))
    helper = tmp_path / "converter.py"
    helper.write_text(
        "import json, pathlib, sys\n"
        "action, mode, payload, inp, out = sys.argv[1:]\n"
        "data = json.loads(pathlib.Path(payload).read_text())\n"
        "if mode == 'exit': sys.exit(1)\n"
        "if action == 'export':\n"
        "    data = {'source': 'other.public.orders' if mode == 'wrong-native' else data['datasets'][0]['source'],\n"
        "            'dimensions': [] if mode == 'empty' else [{'name': 'amount', 'expr': 'amount'}]}\n"
        "else:\n"
        "    if mode == 'drop-key': data['datasets'][0].pop('primary_key')\n"
        "    if mode == 'wrong-source': data['datasets'][0]['source'] = 'other.public.orders'\n"
        "    if mode == 'wrong-expression': data['metrics'][0]['expression']['nonportable_dialects'][0]['expression'] = '0'\n"
        "pathlib.Path(out).write_text(json.dumps(data))\n"
    )
    prefix = [sys.executable, str(helper)]
    target = replace(
        manifest.converters["dbt"],
        name="fake",
        native_format="databricks",
        cwd=tmp_path,
        export_command=prefix + ["export", mode, str(payload), "{input}", "{output}"],
        import_command=prefix + ["import", mode, str(payload), "{input}", "{output}"],
    )
    runner = Runner(ROOT, Manifest({"fake": target}, {}), tmp_path, prepare=False)
    runner.report["preparations"]["fake"] = {
        "grade": "SKIP" if mode == "blocked" else "OK",
        "reason": "not available",
        "commands": [],
        "diagnostics": [],
    }
    result = runner.document_regression(name, contract, "fake")
    assert result["grade"] == expected, result
    if mode in ("blocked", "empty", "exit"):
        assert len(result["commands"]) == (0 if mode == "blocked" else 1)
    if mode == "wrong-native":
        assert result["assertions"]["grade"] == "OK"  # Round trip alone would miss it.
        assert result["native_assertions"]["grade"] == "FAIL"
    runner.report["document_regressions"] = [result]
    write_report(runner.report, tmp_path)
    saved = json.loads((tmp_path / "results.json").read_text())["document_regressions"][
        0
    ]
    assert saved["grade"] == expected
    assert (tmp_path / saved["input"]).read_text() == contract.input.read_text()
    assert (
        tmp_path / saved["expectations"]
    ).read_text() == contract.expectations.read_text()
    assert (tmp_path / "document-regressions" / result["id"] / "result.json").exists()
    assert exit_code(runner.report) == 0
    assert exit_code(runner.report, strict=True) == (0 if expected == "OK" else 1)


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("OSSIE_INTEROP_INTEGRATION") != "1",
    reason="set OSSIE_INTEROP_INTEGRATION=1 with BigQuery prepared",
)
@pytest.mark.parametrize("name", ["source-table-parts", "source-table-dot"])
def test_lookml_rejects_unsupported_table_sources_before_writing(tmp_path, name):
    manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
    converter = manifest.converters["bigquery"]
    runner = _prepared_runner(tmp_path, converter)
    contract = manifest.document_regressions[name]
    source = {"id": name, "ossie": str(contract.input)}
    result = runner.acceptance(source, document(name), converter)
    assert result["grade"] == "FAIL"
    [export] = result["commands"]
    assert export["returncode"] == 1
    stderr = Path(export["stderr"]).read_text(encoding="utf-8")
    assert "Dataset 'orders': 'source' must be a string" in stderr
    assert "Traceback" not in stderr
    assert not Path(result["output"]).exists()


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("OSSIE_INTEROP_INTEGRATION") != "1",
    reason="set OSSIE_INTEROP_INTEGRATION=1 with prepared converters",
)
@pytest.mark.parametrize("name", ["keys-composite", "keys-unique-only"])
def test_cube_preserves_keys_with_expected_export_warnings(tmp_path, name):
    manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
    contract = manifest.document_regressions[name]
    cube = manifest.converters["cube"]
    runner = Runner(ROOT, Manifest({"cube": cube}, {}), tmp_path, prepare=False)
    runner.report["preparations"]["cube"] = runner.prepare(cube)
    result = runner.document_regression(name, contract, "cube")

    assert result["grade"] == "LOSSY", json.dumps(result, indent=2)
    assert result["input_assertions"]["grade"] == "OK"
    assert result["assertions"]["grade"] == "OK"
    assert not result["inventory_changes"]["removed"]
    assert not result["inventory_changes"]["added"]
    for stage in ("input_validation", "validation"):
        assert result[stage] == {"errors": [], "warnings": []}

    keys = contract.assertions["datasets"]["orders"]
    promoted = not keys["primary_key"]
    codes = ["APPROXIMATED", "PARKED_IN_META"] if promoted else ["PARKED_IN_META"]
    assert sorted(d["code"] for d in result["diagnostics"]) == codes
    for diagnostic in result["diagnostics"]:
        assert diagnostic["converter"] == "cube"
        assert diagnostic["severity"] == "WARNING"
        assert diagnostic["stage"].endswith("/conversion/export")
        assert "dataset 'orders'" in diagnostic["message"]
        assert "unique_keys" in diagnostic["message"]

    # A successful round trip alone would miss incorrect native key flags.
    path = Path(result["native_output"]) / "model/cubes/orders.yml"
    [orders] = yaml.safe_load(path.read_text())["cubes"]
    meta = orders["meta"]["ossie"]
    assert meta["unique_keys"] == keys["unique_keys"]
    assert meta.get("key_from_unique_keys", False) is promoted
    primary = [d["name"] for d in orders["dimensions"] if d.get("primary_key")]
    assert sorted(primary) == sorted(keys["primary_key"] or keys["unique_keys"][0])


def test_converter_subset_filters_document_targets(tmp_path, monkeypatch):
    from interop.__main__ import main

    def inspect(self):
        assert self.manifest.document_regressions
        assert all(
            contract.targets == (["dbt"] if contract.category == "bindings" else ["cube", "dbt"])
            for contract in self.manifest.document_regressions.values()
        )
        return self.report

    monkeypatch.setattr(Runner, "run", inspect)
    assert (
        main(["--converters", "cube,dbt", "--output", str(tmp_path / "results")]) == 0
    )


def _prepared_runner(tmp_path, converter):
    target = converter.name
    runner = Runner(ROOT, Manifest({target: converter}, {}), tmp_path, prepare=False)
    runner.report["preparations"][target] = runner.prepare(converter)
    return runner


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("OSSIE_INTEROP_INTEGRATION") != "1",
    reason="set OSSIE_INTEROP_INTEGRATION=1 with prepared converters and Java 21+",
)
@pytest.mark.parametrize("name", ["dialect-databricks-only", "dialect-snowflake-only"])
def test_cube_reports_warehouse_fallback_for_every_expression(tmp_path, name):
    manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
    contract = manifest.document_regressions[name]
    runner = _prepared_runner(tmp_path, manifest.converters["cube"])
    result = runner.document_regression(name, contract, "cube")

    assert result["grade"] == "LOSSY", json.dumps(result, indent=2)
    assert result["input_assertions"]["grade"] == "OK"
    assert result["assertions"]["grade"] == "OK"
    assert not result["inventory_changes"]["removed"]
    assert not result["inventory_changes"]["added"]
    for stage in ("input_validation", "validation"):
        assert result[stage] == {"errors": [], "warnings": []}

    oracle = contract.assertions
    expected = [f"{ds}.{field}" for ds, fields in oracle["datasets"].items() for field in fields]
    expected.extend(f"metric '{metric}'" for metric in oracle["metrics"])
    scopes = []
    for diagnostic in result["diagnostics"]:
        assert diagnostic["converter"] == "cube"
        assert diagnostic["severity"] == "WARNING"
        assert diagnostic["code"] == "APPROXIMATED"
        assert diagnostic["stage"].endswith("/conversion/export")
        message = diagnostic["message"]
        assert f"--dialect {oracle['dialect']}" in message
        scopes.append(message.removeprefix("[APPROXIMATED] ").split(":", 1)[0])
    assert sorted(scopes) == sorted(expected)


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("OSSIE_INTEROP_INTEGRATION") != "1",
    reason="set OSSIE_INTEROP_INTEGRATION=1 with prepared converters and Java 21+",
)
@pytest.mark.parametrize(
    "name, target",
    [
        ("dialect-databricks-only", "cube"),
        ("dialect-databricks-only", "databricks"),
        ("dialect-databricks-only", "dbt"),
        ("dialect-snowflake-only", "cube"),
        ("dialect-snowflake-only", "databricks"),
        ("dialect-ossie-sql-2026-only", "databricks"),
        ("dialect-ossie-sql-2026-only", "dbt"),
        ("keys-single", "dbt"),
        ("keys-single", "databricks"),
        ("keys-joined", "dbt"),
        ("source-tag", "databricks"),
        ("source-customer", "databricks"),
        ("source-table-parts", "databricks"),
        ("source-table-dot", "databricks"),
        ("source-two-part", "dbt"),
        ("source-three-part", "databricks"),
        ("source-quoted-parts", "cube"),
    ],
)
def test_real_converter_preserves_declared_document_contracts(tmp_path, name, target):
    manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
    converter = manifest.converters[target]
    if target == "cube" and name in {"dialect-databricks-only", "dialect-snowflake-only"}:
        dialect = manifest.document_regressions[name].assertions["dialect"]
        converter = replace(
            converter, export_command=[*converter.export_command, "--dialect", dialect]
        )
    runner = _prepared_runner(tmp_path, converter)
    result = runner.document_regression(
        name, manifest.document_regressions[name], target
    )
    if target == "dbt" and name in {
        "dialect-databricks-only",
        "dialect-ossie-sql-2026-only",
        "keys-single",
        "keys-joined",
        "source-two-part",
    }:
        _assert_dbt_export(result, loses_join=name == "keys-joined")
        if name == "source-two-part":
            assert result["native_assertions"]["grade"] == "OK"
    else:
        assert result["grade"] == "OK", json.dumps(result, indent=2)
    assert result["input_assertions"]["grade"] == "OK"
    assert result["assertions"]["grade"] == "OK"


def _assert_dbt_export(result, *, loses_join=False):
    # These fixtures omit MetricFlow time bindings. Only keys-joined also
    # exports the two ends of the join under different entity names.
    assert result["grade"] == "LOSSY", json.dumps(result, indent=2)
    expected = ["AGG_TIME_DIMENSION_LOSS", "TIME_SPINE_LOSS"]
    removed = []
    if loses_join:
        expected.append("RELATIONSHIP_ENTITY_MISMATCH")
        removed.append(
            [
                "relationship",
                "orders",
                "customer",
                "order_customer_id=customer_id",
                "ManyToOne",
            ]
        )
    diagnostics = result["diagnostics"]
    assert sorted(d["code"] for d in diagnostics) == sorted(expected)
    for diagnostic in diagnostics:
        assert diagnostic["converter"] == "dbt"
        assert diagnostic["severity"] == "WARNING"
        assert diagnostic["stage"].endswith("/conversion/export")
        if diagnostic["code"] == "RELATIONSHIP_ENTITY_MISMATCH":
            assert diagnostic["message"].startswith(
                "[WARNING] RELATIONSHIP_ENTITY_MISMATCH: orders_to_customer "
            )
    for stage in ("input_validation", "validation"):
        assert result[stage] == {"errors": [], "warnings": []}
    assert result["inventory_changes"]["removed"] == removed
    assert not result["inventory_changes"]["added"]


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("OSSIE_INTEROP_INTEGRATION") != "1",
    reason="set OSSIE_INTEROP_INTEGRATION=1 with prepared converters",
)
def test_dbt_keeps_join_when_entity_names_match(tmp_path):
    # Change only the logical foreign key. Its physical column stays order_customer_id.
    manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
    contract = manifest.document_regressions["keys-joined"]
    data = yaml.safe_load(contract.input.read_text())
    orders = next(ds for ds in data["datasets"] if ds["name"] == "orders")
    key = next(f for f in orders["fields"] if f["name"] == "order_customer_id")
    key["name"] = "customer_id"
    data["relationships"][0]["from_columns"] = ["customer_id"]
    source = tmp_path / "matching-entities.yaml"
    source.write_text(yaml.safe_dump(data))

    runner = _prepared_runner(tmp_path, manifest.converters["dbt"])
    result = runner.document_regression(
        "keys-joined", replace(contract, input=source), "dbt"
    )
    _assert_dbt_export(result)
    assert result["input_assertions"]["grade"] == "OK"
    assert result["assertions"]["grade"] == "OK"
    returned = yaml.safe_load(Path(result["output"]).read_text())
    orders = next(ds for ds in returned["datasets"] if ds["name"] == "orders")
    key = next(f for f in orders["fields"] if f["name"] == "customer_id")
    assert key["expression"]["sql"] == "order_customer_id"
