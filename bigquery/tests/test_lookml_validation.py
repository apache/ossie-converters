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

import copy
import json
import sqlite3

import pytest
import sqlglot
import yaml

from ossie_bigquery.cli import main
from ossie_bigquery.lookml_validation import ValidationInputError, assess_model, build_dataset_query, fingerprint
from ossie_bigquery.lookml_parity import compare_results, load_json, plan_parity
from .test_lookml_import import converted, project


NOW = "2026-11-30T00:00:00Z"


def fixture(extra=""):
    files = project(f"""measure: total {{ type: sum sql: ${{amount}} ;; }} {extra}""")
    files["t.view.lkml"] = files["t.view.lkml"].replace("p.d.t", "orders")
    document = converted(files).document
    schema = {"version": 1, "snapshot_id": "fixture-v1", "datasets": {"t": {
        "source_sha256": fingerprint("orders"), "captured_at": NOW,
        "columns": [{"name": "id", "type": "INT64"}, {"name": "amount", "type": "NUMERIC"},
                    {"name": "status", "type": "STRING"}],
    }}}
    return document, schema


def evidence_for(report):
    return {"version": 1, "model_sha256": report["model_sha256"], "snapshot_id": report["snapshot_id"],
            "checks": {probe["id"]: {"sql_sha256": probe["sql_sha256"], "executed_at": NOW, "complete": True,
                                   "statistics": {"row_count": 3, "null_key_rows": 0, "duplicate_key_groups": 0}}
                       for probe in report["probes"]}}


def parity_fixture(document):
    suite = {"version": 1, "model_sha256": fingerprint(document), "snapshot_id": "fixture-v1",
             "query_timezone": "UTC", "cases": [{
                 "id": "by-status", "grain": [{"source": "t.status", "target": "status"}],
                 "metrics": [{"source": "t.total", "target": "total"}],
                 "looker_query": {"model": "m", "view": "t", "fields": ["t.status", "t.total"],
                                  "query_timezone": "UTC", "limit": "-1"},
                 "target_query": {"dataset": "t", "dimensions": ["status"], "metrics": ["total"]},
                 "tags": ["grouping", "nulls"],
             }]}
    plan = plan_parity(document, suite)
    snapshots = []
    for side in ("source", "target"):
        columns = plan["cases"][0]["expected_columns"][side]
        snapshots.append({"version": 1, "model_sha256": fingerprint(document), "suite_sha256": fingerprint(suite),
                          "snapshot_id": "fixture-v1", "query_timezone": "UTC", "results": {"by-status": {
                              "query_sha256": plan["cases"][0][f"{side}_query_sha256"],
                              "executed_at": NOW, "complete": True, "columns": columns,
                              "rows": [dict(zip(columns, ["paid", "30"])), dict(zip(columns, ["open", None]))],
                          }}})
    return suite, *snapshots


def test_missing_schema_and_data_never_imply_readiness():
    document, _ = fixture()
    report = assess_model(document)
    assert not report["passed"] and not report["production_ready"]
    assert report["live_execution"] == "not_performed"
    assert {issue["code"] for issue in report["issues"]} == {
        "schema_missing", "key_evidence_missing", "metric_type_unverified"}
    assert report["probes"][0]["execution"] == "not_performed"
    assert report["source_contracts"]["t"]["source_sha256"] == fingerprint("orders")


def test_schema_and_full_scan_evidence_can_pass_offline_only():
    document, schema = fixture()
    plan = assess_model(document, schema)
    assert {issue["code"] for issue in plan["issues"]} == {"key_evidence_missing"}
    report = assess_model(document, schema, evidence_for(plan))
    assert report["passed"]
    assert report["production_ready"] is False
    assert report["probes"][0]["evidence_status"] == "supplied_full_scan"


@pytest.mark.parametrize("change,code", [
    ("source", "schema_source_mismatch"), ("column", "source_expression_invalid"),
    ("type", "type_mismatch"), ("function", "type_unverified"),
])
def test_bad_source_contracts_are_blocking(change, code):
    document, schema = fixture()
    if change == "source":
        schema["datasets"]["t"]["source_sha256"] = "wrong"
    elif change == "column":
        schema["datasets"]["t"]["columns"].pop()
    elif change == "type":
        schema["datasets"]["t"]["columns"][1]["type"] = "STRING"
    else:
        document["datasets"][0]["fields"][1]["expression"]["dialects"][0]["expression"] = "custom_udf(amount)"
    assert code in {issue["code"] for issue in assess_model(document, schema)["issues"]}


def test_nested_and_computed_column_type_validation():
    document, schema = fixture("""
      dimension: nested { type: number sql: ${TABLE}.payload.amount ;; }
      dimension: computed { type: number sql: ${amount} * 2 ;; }
    """)
    schema["datasets"]["t"]["columns"].append({
        "name": "payload", "type": "RECORD", "fields": [{"name": "amount", "type": "NUMERIC"}]})
    report = assess_model(document, schema)
    assert {issue["code"] for issue in report["issues"]} == {"key_evidence_missing"}
    assert {field["field"] for field in report["fields"]} >= {"t.nested", "t.computed"}
    schema["datasets"]["t"]["columns"][-1]["fields"][0]["name"] = "not_amount"
    assert any(issue["scope"] == "t.nested" for issue in assess_model(document, schema)["issues"])


def test_key_probe_detects_duplicates_and_nulls_without_hashing_composites():
    document, schema = fixture()
    document["datasets"][0]["primary_key"] = ["id", "status"]
    report = assess_model(document, schema)
    sql = sqlglot.transpile(report["probes"][0]["sql"], read="bigquery", write="sqlite")[0]
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE orders(id, amount, status)")
        db.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(1, 5, "a"), (1, 10, "a"), (1, 7, "b"), (None, 4, "a")])
        assert db.execute(sql).fetchone() == (4, 1, 1)


def test_relationship_probe_does_not_inflate_counts_for_duplicate_targets():
    document, _ = fixture()
    right = copy.deepcopy(document["datasets"][0])
    right.update(name="owners", source="owners")
    document["datasets"].append(right)
    document["relationships"] = [{"name": "owner", "from": "t", "to": "owners",
                                  "from_columns": ["id"], "to_columns": ["id"]}]
    report = assess_model(document)
    probe = next(p for p in report["probes"] if p["id"] == "foreign_key:owner")
    sql = sqlglot.transpile(probe["sql"], read="bigquery", write="sqlite")[0]
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE orders(id, amount, status)")
        db.execute("CREATE TABLE owners(id, amount, status)")
        db.executemany("INSERT INTO orders VALUES (?, 1, 'a')", [(1,), (2,), (3,), (None,)])
        db.executemany("INSERT INTO owners VALUES (?, 1, 'a')", [(1,), (1,), (2,)])
        assert db.execute(sql).fetchone() == (4, 1, 1)


@pytest.mark.parametrize("failure", ["wrong_sql", "incomplete", "duplicate", "null", "empty", "snapshot", "model"])
def test_bad_key_evidence_never_passes(failure):
    document, schema = fixture()
    report = assess_model(document, schema)
    evidence = evidence_for(report)
    value = evidence["checks"]["primary_key:t"]
    if failure == "wrong_sql":
        value["sql_sha256"] = "wrong"
    elif failure == "incomplete":
        value["complete"] = False
    elif failure in ("duplicate", "null"):
        value["statistics"]["duplicate_key_groups" if failure == "duplicate" else "null_key_rows"] = 1
    elif failure == "empty":
        value["statistics"]["row_count"] = 0
    else:
        evidence["snapshot_id" if failure == "snapshot" else "model_sha256"] = "wrong"
    assert not assess_model(document, schema, evidence)["passed"]


def test_generated_target_query_executes_actual_converted_expressions():
    document, _ = fixture()
    sql = build_dataset_query(document, "t", ["status"], ["total"])
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE orders(id, amount, status)")
        db.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(1, 10, "paid"), (2, 20, "paid"), (3, None, "open")])
        rows = db.execute(sqlglot.transpile(sql, read="bigquery", write="sqlite")[0]).fetchall()
    assert sorted(rows) == [("open", None), ("paid", 30)]
    suite, source, target = parity_fixture(document)
    target["results"]["by-status"]["rows"] = [dict(zip(["status", "total"], row)) for row in rows]
    assert compare_results(document, suite, source, target)["passed"]


@pytest.mark.parametrize("change", ["metric", "null_zero", "missing", "extra", "duplicate", "columns",
                                   "complete", "query", "snapshot", "timezone", "cases", "suite", "model"])
def test_parity_failures_are_detected(change):
    document, _ = fixture()
    suite, source, target = parity_fixture(document)
    batch = target["results"]["by-status"]
    if change == "metric":
        batch["rows"][0]["total"] = "31"
    elif change == "null_zero":
        batch["rows"][1]["total"] = "0"
    elif change == "missing":
        batch["rows"].pop()
    elif change == "extra":
        batch["rows"].append({"status": "extra", "total": "0"})
    elif change == "duplicate":
        batch["rows"].append(batch["rows"][0].copy())
    elif change == "columns":
        batch["columns"] = ["wrong"]
    elif change == "complete":
        batch["complete"] = False
    elif change == "query":
        batch["query_sha256"] = "wrong"
    elif change == "cases":
        target["results"]["extra"] = copy.deepcopy(batch)
    else:
        target[{"snapshot": "snapshot_id", "timezone": "query_timezone", "suite": "suite_sha256", "model": "model_sha256"}[change]] = "wrong"
    assert not compare_results(document, suite, source, target)["passed"]


def test_decimal_comparison_preserves_values_beyond_float_precision():
    document, _ = fixture()
    suite, source, target = parity_fixture(document)
    source["results"]["by-status"]["rows"][0]["t.total"] = "9007199254740993"
    target["results"]["by-status"]["rows"][0]["total"] = "9007199254740992"
    assert not compare_results(document, suite, source, target)["passed"]
    suite["cases"][0]["metrics"][0]["absolute_tolerance"] = "1"
    source["suite_sha256"] = target["suite_sha256"] = fingerprint(suite)
    assert compare_results(document, suite, source, target)["passed"]
    suite["cases"][0]["metrics"][0]["absolute_tolerance"] = "0.999999999999999999999999999999"
    source["suite_sha256"] = target["suite_sha256"] = fingerprint(suite)
    assert not compare_results(document, suite, source, target)["passed"]


def test_relative_tolerance_is_symmetric_and_does_not_turn_null_into_zero():
    document, _ = fixture()
    suite, source, target = parity_fixture(document)
    suite["cases"][0]["metrics"][0]["relative_tolerance"] = "0.01"
    source["suite_sha256"] = target["suite_sha256"] = fingerprint(suite)
    target["results"]["by-status"]["rows"][0]["total"] = "30.3"
    assert compare_results(document, suite, source, target)["passed"]
    target["results"]["by-status"]["rows"][1]["total"] = "0"
    assert not compare_results(document, suite, source, target)["passed"]


@pytest.mark.parametrize("sql", ["DELETE FROM orders", "SELECT 1; SELECT 2", "CREATE TABLE x AS SELECT 1"])
def test_mutations_and_scripts_are_not_query_plans(sql):
    document, _ = fixture()
    suite, _, _ = parity_fixture(document)
    suite["cases"][0].pop("target_query")
    suite["cases"][0]["target_sql"] = sql
    with pytest.raises(ValidationInputError):
        plan_parity(document, suite)


def test_duplicate_json_and_nonfinite_numbers_are_rejected(tmp_path):
    path = tmp_path / "input.json"
    for text in ['{"version":1,"version":2}', '{"value":NaN}', '{"value":Infinity}']:
        path.write_text(text)
        with pytest.raises(ValidationInputError):
            load_json(path)


def test_offline_cli_workflow_and_no_input_overwrite(tmp_path):
    document, schema = fixture()
    model_path, schema_path = tmp_path / "model.yaml", tmp_path / "schema.json"
    model_path.write_text(yaml.safe_dump(document))
    schema_path.write_text(json.dumps(schema))
    report_path = tmp_path / "validation.json"
    assert main(["validate", "-i", str(model_path), "--schema", str(schema_path), "-o", str(report_path)]) == 1
    evidence = evidence_for(json.loads(report_path.read_text()))
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(json.dumps(evidence))
    assert main(["validate", "-i", str(model_path), "--schema", str(schema_path),
                 "--evidence", str(evidence_path), "-o", str(report_path)]) == 0
    suite, source, target = parity_fixture(document)
    paths = {}
    for name, value in [("suite", suite), ("source-results", source), ("target-results", target)]:
        paths[name] = tmp_path / (name + ".json")
        paths[name].write_text(json.dumps(value))
    assert main(["parity-plan", "-i", str(model_path), "--suite", str(paths["suite"]), "-o", str(report_path)]) == 0
    args = ["compare", "-i", str(model_path), "-o", str(report_path)]
    for name, path in paths.items():
        args += ["--" + name, str(path)]
    assert main(args) == 0
    assert json.loads(report_path.read_text())["live_execution"] == "not_performed"
    before = model_path.read_text()
    assert main(["validate", "-i", str(model_path), "-o", str(model_path)]) == 1
    assert model_path.read_text() == before


def test_numeric_grain_is_explicit_not_a_blanket_string_coercion():
    document, _ = fixture()
    suite, source, target = parity_fixture(document)
    source["results"]["by-status"]["rows"] = [{"t.status": "001", "t.total": "30"}]
    target["results"]["by-status"]["rows"] = [{"status": 1, "total": "30"}]
    assert not compare_results(document, suite, source, target)["passed"]
    suite["cases"][0]["grain"][0]["type"] = "numeric"
    source["suite_sha256"] = target["suite_sha256"] = fingerprint(suite)
    assert compare_results(document, suite, source, target)["passed"]


def test_ungrouped_empty_results_are_not_a_successful_aggregate_comparison():
    document, _ = fixture()
    suite, _, _ = parity_fixture(document)
    case = suite["cases"][0]
    case["grain"] = []
    case["looker_query"]["fields"] = ["t.total"]
    case["target_query"]["dimensions"] = []
    planned = plan_parity(document, suite)["cases"][0]
    snapshots = []
    for side in ("source", "target"):
        snapshots.append({"version": 1, "model_sha256": fingerprint(document), "suite_sha256": fingerprint(suite),
                          "snapshot_id": suite["snapshot_id"], "query_timezone": "UTC", "results": {"by-status": {
                              "query_sha256": planned[f"{side}_query_sha256"], "executed_at": NOW,
                              "complete": True, "columns": planned["expected_columns"][side], "rows": []}}})
    report = compare_results(document, suite, *snapshots)
    assert not report["passed"]
    assert any(issue["code"] == "aggregate_row_count" for issue in report["cases"][0]["issues"])


def test_expression_scripts_and_aggregate_fields_do_not_get_silently_truncated():
    for expression in ("amount; SELECT 1", "SUM(amount)"):
        document, schema = fixture()
        document["datasets"][0]["fields"][1]["expression"]["dialects"][0]["expression"] = expression
        report = assess_model(document, schema)
        assert any(issue["code"] == "source_expression_invalid" for issue in report["issues"])


def test_partial_conversion_is_not_certified_by_schema_evidence():
    document, schema = fixture()
    extension = document["custom_extensions"][-1]
    metadata = json.loads(extension["data"])
    metadata["conversion_report"]["complete"] = False
    extension["data"] = json.dumps(metadata)
    report = assess_model(document, schema)
    assert any(issue["code"] == "incomplete_conversion" for issue in report["issues"])


def test_float_keys_and_mismatched_join_types_are_flagged():
    document, schema = fixture()
    right = copy.deepcopy(document["datasets"][0])
    right.update(name="owners", source="owners")
    right["fields"][0]["datatype"] = "String"
    document["datasets"].append(right)
    document["relationships"] = [{"name": "owner", "from": "t", "to": "owners",
                                  "from_columns": ["id"], "to_columns": ["id"]}]
    schema["datasets"]["owners"] = copy.deepcopy(schema["datasets"]["t"])
    schema["datasets"]["owners"]["source_sha256"] = fingerprint("owners")
    schema["datasets"]["owners"]["columns"][0]["type"] = "STRING"
    report = assess_model(document, schema)
    assert any(issue["code"] == "relationship_type_mismatch" for issue in report["issues"])
    document["datasets"][0]["fields"][0]["datatype"] = "Float"
    schema["datasets"]["t"]["columns"][0]["type"] = "FLOAT64"
    assert any(issue["code"] == "unsupported_key_type" for issue in assess_model(document, schema)["issues"])


@pytest.mark.parametrize("value", [True, "NaN", "1,000", "1_000", "1e10001"])
def test_invalid_numeric_results_are_errors_not_equal_values(value):
    document, _ = fixture()
    suite, source, target = parity_fixture(document)
    source["results"]["by-status"]["rows"][0]["t.total"] = value
    target["results"]["by-status"]["rows"][0]["total"] = value
    with pytest.raises(ValidationInputError):
        compare_results(document, suite, source, target)


def test_automatic_target_query_refuses_cross_dataset_metrics_and_unapplied_filters():
    document, _ = fixture()
    document["metrics"][0]["expression"]["dialects"][0]["expression"] = "SUM(other.amount)"
    with pytest.raises(ValidationInputError, match="Cross-dataset"):
        build_dataset_query(document, "t", ["status"], ["total"])
    document, _ = fixture()
    suite, _, _ = parity_fixture(document)
    suite["cases"][0]["looker_query"]["filters"] = {"t.status": "paid"}
    with pytest.raises(ValidationInputError, match="unfiltered"):
        plan_parity(document, suite)


def test_source_types_propagate_into_metric_validation():
    document, schema = fixture()
    report = assess_model(document, schema)
    assert report["metrics"] == [{"metric": "total", "declared": None, "inferred": "NUMERIC"}]
    document["metrics"][0]["datatype"] = "String"
    report = assess_model(document, schema)
    assert any(issue["code"] == "metric_type_mismatch" for issue in report["issues"])


def test_omitted_logical_datatype_can_be_inferred_without_modifying_model():
    document, schema = fixture()
    document["datasets"][0]["fields"][1].pop("datatype")
    before = fingerprint(document)
    report = assess_model(document, schema)
    assert {issue["code"] for issue in report["issues"]} == {"key_evidence_missing"}
    assert fingerprint(document) == before


def test_source_struct_names_cannot_shadow_the_generated_table_alias():
    document, schema = fixture("dimension: nested { type: number sql: ${TABLE}._input.amount ;; }")
    schema["datasets"]["t"]["columns"].append({
        "name": "_input", "type": "RECORD", "fields": [{"name": "amount", "type": "NUMERIC"}]})
    report = assess_model(document, schema)
    assert {issue["code"] for issue in report["issues"]} == {"key_evidence_missing"}
    assert "_input._input.amount" in report["source_contracts"]["t"]["dry_run_sql"]


def test_plans_and_reports_do_not_retain_mutable_input_references():
    document, schema = fixture()
    suite, _, _ = parity_fixture(document)
    plan = plan_parity(document, suite)
    suite["cases"][0]["looker_query"]["fields"].append("different")
    suite["cases"][0]["tags"].append("different")
    assert "different" not in plan["cases"][0]["looker_query"]["fields"]
    assert "different" not in plan["cases"][0]["tags"]
    evidence = evidence_for(assess_model(document, schema))
    report = assess_model(document, schema, evidence)
    evidence["checks"]["primary_key:t"]["statistics"]["row_count"] = 100
    assert report["probes"][0]["statistics"]["row_count"] == 3
