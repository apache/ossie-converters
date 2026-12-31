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

"""Regression tests for the hub's trust boundaries, not converter implementations."""

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import sys

import pytest
import yaml

from interop.checks import ContentError, Validator, compare_inventory, inventory, native_content
from interop.execution import diagnostics, run_command
from interop.manifest import Converter, Manifest, ManifestError, expand, load_manifest
from interop.report import _link, _portable, write_report
from interop.runner import Runner, _satisfies, exit_code
from interop.__main__ import main


@pytest.mark.parametrize(
    "root",
    [
        PurePosixPath("/tmp/results"),
        PureWindowsPath("C:/results"),
        PureWindowsPath("//server/share/results"),
    ],
)
def test_report_paths_are_relative_only_for_evidence_under_output(root, monkeypatch):
    monkeypatch.setattr("interop.report.Path", type(root))
    evidence = str(root / "case one" / "金額.yaml")
    sibling = str(root.with_name("results-old") / "model.yaml")
    outside = str(root / ".." / "external.yaml")
    command = {"stdout": evidence, "stderr": sibling, "argv": [evidence]}
    case = {"commands": [command], "input": outside, "output": evidence}

    saved = _portable([case], root)[0]

    assert saved["output"] == "case one/金額.yaml"
    assert saved["commands"] == [
        {"stdout": "case one/金額.yaml", "stderr": sibling, "argv": [evidence]}
    ]
    assert saved["input"] == outside
    assert case["output"] == evidence


def test_evidence_link_escapes_table_cell_and_markdown_delimiters(tmp_path):
    assert _link(tmp_path / "case evidence.json", tmp_path, "[a|b]\nnext") == (
        r"[\[a\|b\] next](case%20evidence.json)"
    )


ROOT = Path(__file__).resolve().parents[2]
MODEL = {
    "version": "0.3.0.dev0",
    "name": "orders",
    "datasets": [
        {
            "name": "orders",
            "source": "analytics.public.orders",
            "primary_key": ["id"],
            "fields": [
                {
                    "name": "id",
                    "expression": {
                        "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "id"}]
                    },
                }
            ],
        }
    ],
}


def test_committed_manifest_registers_all_converter_projects():
    manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
    # polaris and salesforce are Maven projects with no pyproject.toml.
    # unity-catalog keeps its importable Python API in a language subfolder.
    project_dirs = {
        p.parent.name
        for p in ROOT.glob("*/pyproject.toml")
        if p.parent.name != "interop"
    } | {
        p.parent.parent.name
            for p in ROOT.glob("*/python/pyproject.toml")
            if p.parent.parent.name != "ossie"
        }
    assert set(manifest.converters) == project_dirs | {"polaris", "salesforce"}
    assert sum(a != b for a in manifest.converters for b in manifest.converters) == len(
        manifest.converters
    ) * (len(manifest.converters) - 1)
    assert manifest.converters["dbt"].fixtures["orders"].is_file()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda data: data.update(version=2),
        lambda data: data.update(version=True),
        lambda data: data.update(typo=True),
        lambda data: data["converters"]["cube"].update(output="folder"),
        lambda data: data["converters"]["cube"].update(export=["echo", "{typo}"]),
        lambda data: data["converters"]["cube"].update(export="echo {input} {output}"),
        lambda data: data["converters"]["cube"].update(export=["echo", "{input}"]),
        lambda data: data["converters"]["cube"].update(fixtures={}),
        lambda data: data["canonical"].update(tpcds="../outside.yaml"),
    ],
)
def test_manifest_rejects_invalid_contract_before_running(tmp_path, mutation):
    data = yaml.safe_load((ROOT / "interop/manifest.yaml").read_text())
    mutation(data)
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ManifestError):
        load_manifest(path, ROOT)


def test_duplicate_manifest_entries_are_rejected(tmp_path):
    path = tmp_path / "manifest.yaml"
    path.write_text("version: 1\nversion: 1\n")
    with pytest.raises(ManifestError, match="duplicate"):
        load_manifest(path, ROOT)


def test_arguments_with_spaces_and_shell_syntax_are_literal(tmp_path):
    argv = expand(
        [sys.executable, "-c", "import sys; print(sys.argv[1])", "{input}"],
        ROOT,
        tmp_path / "a file; $(false).yaml",
    )
    result = run_command(argv, tmp_path, tmp_path / "logs", 10)
    assert result["returncode"] == 0
    assert Path(result["stdout"]).read_text().strip() == str(
        tmp_path / "a file; $(false).yaml"
    )


def test_timeout_and_missing_executable_have_evidence(tmp_path):
    timeout = run_command(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        tmp_path,
        tmp_path / "timeout",
        0.1,
    )
    missing = run_command(
        ["ossie-no-such-executable"], tmp_path, tmp_path / "missing", 1
    )
    assert "timed out" in timeout["error"]
    assert missing["error"]
    assert Path(missing["stderr"]).is_file()


def test_child_does_not_inherit_harness_virtual_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", "/another/environment")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/another/environment")
    result = run_command(
        [
            sys.executable,
            "-c",
            "import os; print(os.getenv('VIRTUAL_ENV')); print(os.getenv('UV_PROJECT_ENVIRONMENT'))",
        ],
        tmp_path,
        tmp_path / "logs",
        10,
    )
    assert Path(result["stdout"]).read_text().splitlines() == ["None", "None"]


@pytest.mark.parametrize(
    "text", ["", "{}", "{source: db.schema.orders, dimensions: [], measures: []}"]
)
def test_empty_native_file_is_never_a_pass(tmp_path, text):
    path = tmp_path / "native.yaml"
    path.write_text(text)
    assert native_content(path, "databricks", "file")["members"] == 0


def test_directory_logs_and_empty_subdirectories_do_not_count(tmp_path):
    (tmp_path / "empty").mkdir()
    (tmp_path / "stdout.txt").write_text("success")
    (tmp_path / "issues.json").write_text('[{"warning": "something"}]')
    assert native_content(tmp_path, "cube", "directory") == {"files": [], "members": 0}
    (tmp_path / "empty" / "cube.yml").write_text(
        "cubes: [{name: orders, dimensions: []}]"
    )
    assert native_content(tmp_path, "cube", "directory")["members"] == 0


def test_malformed_native_output_is_failure_not_empty(tmp_path):
    path = tmp_path / "broken.yaml"
    path.write_text("[")
    with pytest.raises(ContentError):
        native_content(path, "databricks", "file")


def test_validator_checks_schema_and_semantic_constraints(tmp_path):
    model = deepcopy(MODEL)
    model["datasets"][0]["fields"] *= 2
    path = tmp_path / "model.yaml"
    path.write_text(yaml.safe_dump(model))
    validator = Validator(ROOT)
    _, result = validator.validate(path)
    assert result[
        "errors"
    ]  # Duplicate fields are schema-shaped but semantically invalid.
    path.write_text("version: '0.3.0.dev0'\nsemantic_model: []\n")
    _, result = validator.validate(path)
    assert any("Schema" in error for error in result["errors"])


def test_equal_counts_do_not_hide_removed_fields_or_changed_keys():
    changed = deepcopy(MODEL)
    changed["datasets"][0]["fields"][0]["name"] = "another_id"
    changed["datasets"][0]["primary_key"] = ["another_id"]
    changes = compare_inventory(MODEL, changed)
    assert ["field", "orders", "id"] in changes["removed"]
    assert ["primary_key", "orders", "id"] in changes["removed"]
    assert changes["unchecked"]


def test_dataset_scoped_metrics_are_counted_and_compared_by_owner():
    before = deepcopy(MODEL)
    before["datasets"][0]["name"] = "sales"
    before["datasets"].append(
        {
            "name": "refunds",
            "source": "analytics.public.refunds",
            "fields": [],
            "metrics": [{"name": "total_amount"}],
        }
    )
    before["datasets"][0]["metrics"] = [{"name": "total_amount"}]
    after = deepcopy(before)
    del after["datasets"][0]["metrics"]

    assert inventory(before)["metrics"] == 2
    assert inventory(after)["metrics"] == 1
    assert compare_inventory(before, after)["removed"] == [
        ["metric", "sales", "total_amount"]
    ]


@pytest.mark.parametrize(
    "target",
    [
        (),
        ("datasets", 0),
        ("datasets", 1),
        ("datasets", 0, "fields", 1),
        ("datasets", 1, "fields", 0),
        ("metrics", 0),
        ("relationships", 0),
    ],
)
def test_extension_moves_between_owners_are_structural_changes(tmp_path, target):
    before = yaml.safe_load(
        (ROOT / "interop/fixtures/contracts/keys-joined/input.yaml").read_text()
    )
    extension = {"vendor_name": "CUBE", "data": {"type": "time"}}
    before["datasets"][0]["fields"][0]["nonportable_extensions"] = [extension]
    after = deepcopy(before)
    moved = after["datasets"][0]["fields"][0].pop("nonportable_extensions")
    owner = after
    for part in target:
        owner = owner[part]
    owner["nonportable_extensions"] = moved
    validator = Validator(ROOT)
    for name, data in (("before", before), ("after", after)):
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(data))
        assert validator.validate(path)[1] == {"errors": [], "warnings": []}
    changes = compare_inventory(before, after)
    assert changes["removed"] == [
        ["extension", "field", "orders", "order_id", "CUBE", json.dumps(extension["data"])]
    ]
    assert len(changes["added"]) == 1
    assert changes["added"][0][-2:] == ["CUBE", json.dumps(extension["data"])]
    # Ownership changes must also be detected in the opposite direction.
    reverse = compare_inventory(after, before)
    assert reverse["removed"] == changes["added"]
    assert reverse["added"] == changes["removed"]


def test_extension_ownership_is_stable_when_named_objects_are_reordered():
    before = yaml.safe_load(
        (ROOT / "interop/fixtures/contracts/keys-joined/input.yaml").read_text()
    )
    for ds in before["datasets"]:
        for field in ds["fields"]:
            field["nonportable_extensions"] = [
                {"vendor_name": "CUBE", "data": {"field": field["name"]}},
                {"vendor_name": "DBT", "data": {}},
            ]
    after = deepcopy(before)
    after["datasets"].reverse()
    for ds in after["datasets"]:
        ds["fields"].reverse()
        for field in ds["fields"]:
            field["nonportable_extensions"].reverse()
    changes = compare_inventory(before, after)
    assert not changes["removed"]
    assert not changes["added"]


def test_structured_diagnostics_and_python_warning_echo(tmp_path):
    path = tmp_path / "stderr.txt"
    path.write_text(
        "[WARNING] ROW_COUNT_METRIC_DROPPED: count was dropped\n"
        "x.py:3: UserWarning: ignored unknown custom_extensions\n"
        "  warnings.warn('ignored unknown custom_extensions')\n"
    )
    found = diagnostics({"stderr": str(path)}, "dbt")
    assert len(found) == 2
    assert found[0]["code"] == "ROW_COUNT_METRIC_DROPPED"
    assert found[1]["foreign_extension"]
    path.write_text(
        "Conversion notices (2):\n  dropped datatype\n  foreign vendor extension dropped\n"
    )
    found = diagnostics({"stderr": str(path)}, "databricks")
    assert len(found) == 2
    assert found[1]["foreign_extension"]


@pytest.fixture
def matrix(tmp_path):
    """Real subprocesses with independently controlled failure modes."""
    fixture = tmp_path / "fixture.yaml"
    fixture.write_text(yaml.safe_dump(MODEL))
    script = tmp_path / "converter.py"
    script.write_text(
        "import json, pathlib, shutil, sys\n"
        f"model = {MODEL!r}\n"
        "mode, inp, out = sys.argv[1:]\n"
        "if mode == 'prepare':\n"
        "    p = pathlib.Path(out); p.write_text(p.read_text() + 'x' if p.exists() else 'x')\n"
        "elif mode == 'fail':\n"
        "    print('conversion exploded', file=sys.stderr); sys.exit(1)\n"
        "elif mode == 'invalid-return':\n"
        "    pathlib.Path(out).write_text('{}' if pathlib.Path(inp).name.startswith('native') else json.dumps(model))\n"
        "elif mode == 'silent-loss':\n"
        "    if pathlib.Path(inp).name.startswith('native'): model['datasets'][0].pop('primary_key')\n"
        "    pathlib.Path(out).write_text(json.dumps(model))\n"
        "elif mode == 'import':\n"
        "    pathlib.Path(out).write_text(json.dumps(model))\n"
        "elif mode == 'invalid':\n"
        "    pathlib.Path(out).write_text('{}')\n"
        "elif mode == 'empty':\n"
        "    pathlib.Path(out).write_text(json.dumps({'source': 'db.schema.orders'}))\n"
        "else:\n"
        "    pathlib.Path(out).write_text(json.dumps({'source': 'db.schema.orders',\n"
        "        'dimensions': [{'name': 'id', 'expr': 'id'}]}))\n"
    )

    def converter(name, import_mode="import", export_mode="export", toolchain="uv"):
        prefix = [sys.executable, str(script)]
        return Converter(
            name,
            tmp_path,
            toolchain,
            prefix + ["prepare", "unused", str(tmp_path / f"{name}-prepared")],
            prefix + [import_mode, "{input}", "{output}"],
            prefix + [export_mode, "{input}", "{output}"],
            "databricks",
            "file",
            {"orders": fixture},
            None,
        )

    def run(converters):
        output = tmp_path / "results"
        output.mkdir()
        manifest = Manifest(
            {item.name: item for item in converters}, {"orders": fixture}
        )
        runner = Runner(ROOT, manifest, output, timeout=10)
        return runner, runner.run()

    return converter, run, tmp_path


def test_all_six_ordered_pairs_prepare_and_import_sources_once(matrix):
    converter, run, path = matrix
    runner, report = run([converter(name) for name in ("alpha", "beta", "gamma")])
    pairs = [case for case in report["cases"] if case["tier"] == "B"]
    assert len(pairs) == 6
    assert all(case["grade"] == "OK" for case in pairs)
    assert all(
        (path / f"{name}-prepared").read_text() == "x"
        for name in ("alpha", "beta", "gamma")
    )
    assert len([case for case in report["cases"] if case["tier"] == "A"]) == 12
    assert all(
        len(source["commands"]) == 1
        for source in report["sources"]
        if source["owner"] != "canonical"
    )
    write_report(report, runner.output)
    saved = json.loads((runner.output / "results.json").read_text())
    assert saved["cases"][0]["commands"][0]["stdout"].startswith("cases/")
    assert saved["cases"][0]["commands"][0]["argv"][-1].startswith(str(runner.output))
    assert (runner.output / "cases" / pairs[0]["acceptance"] / "tier-B.json").is_file()
    report_text = (runner.output / "report.md").read_text(encoding="utf-8")
    _, heading, remainder = report_text.partition("## Tier B ordered matrix")
    assert heading, "Missing Tier B ordered matrix heading"
    matrix, heading, _ = remainder.partition("## Case details")
    assert heading, "Missing Case details heading after Tier B ordered matrix"
    assert "| alpha--orders | — | [OK]" in matrix
    for pair in pairs:
        path = Path(pair["output"]).with_name("tier-B.json")
        assert (
            f"[{pair['grade']}]({path.relative_to(runner.output).as_posix()})" in matrix
        )
        assert path.is_file()


def test_source_failure_is_attributed_without_aborting_other_sources(matrix):
    converter, run, _ = matrix
    _, report = run([converter("alpha", import_mode="fail"), converter("beta")])
    assert (
        next(source for source in report["sources"] if source["owner"] == "alpha")[
            "grade"
        ]
        == "FAIL"
    )
    alpha_cases = [
        case for case in report["cases"] if case["source"] == "alpha--orders"
    ]
    assert all(case["grade"] == "SKIP" for case in alpha_cases)
    assert any(
        case["grade"] == "OK" and case["source"] == "beta--orders"
        for case in report["cases"]
    )
    assert exit_code(report) == 0
    assert exit_code(report, strict=True) == 1


def test_empty_export_fails_strict_and_blocks_reimport(matrix):
    converter, run, _ = matrix
    _, report = run([converter("alpha"), converter("beta", export_mode="empty")])
    accepted = next(
        case
        for case in report["cases"]
        if case["source"] == "alpha--orders"
        and case["target"] == "beta"
        and case["tier"] == "A"
    )
    returned = next(
        case
        for case in report["cases"]
        if case["source"] == "alpha--orders"
        and case["target"] == "beta"
        and case["tier"] == "B"
    )
    assert accepted["grade"] == "EMPTY"
    assert returned["grade"] == "SKIP"
    assert not returned["commands"]
    assert exit_code(report, strict=True) == 1


def test_missing_toolchain_is_explicit_and_never_satisfies_strict(matrix, monkeypatch):
    converter, run, _ = matrix
    monkeypatch.setattr("interop.runner.shutil.which", lambda executable: None)
    _, report = run([converter("alpha", toolchain="maven"), converter("beta")])
    assert report["preparations"]["alpha"]["grade"] == "SKIP"
    assert "mvn, java" in report["preparations"]["alpha"]["reason"]
    assert all(case["grade"] == "SKIP" for case in report["cases"])
    assert exit_code(report) == 0
    assert exit_code(report, strict=True) == 1


def test_missing_native_unity_catalog_binary_skips_only_that_converter(matrix, monkeypatch):
    converter, run, _ = matrix
    original_which = shutil.which

    def which(executable):
        if executable == "ossie-unity-catalog":
            return None
        return original_which(executable)

    monkeypatch.setattr("interop.runner.shutil.which", which)
    _, report = run([converter("unity-catalog", toolchain="cargo"), converter("beta")])
    assert report["preparations"]["unity-catalog"]["grade"] == "SKIP"
    assert "ossie-unity-catalog" in report["preparations"]["unity-catalog"]["reason"]
    assert report["preparations"]["beta"]["grade"] == "OK"
    assert exit_code(report) == 0


def _uv_stub(tmp_path, monkeypatch, version_text, *, exit_code=0):
    """A stand-in `uv` that reports `version_text` for --version."""
    import shutil

    if os.name == "nt":
        path = tmp_path / "uv.cmd"
        path.write_text(
            f"@echo off\necho {version_text}\nexit /b {exit_code}\n", encoding="ascii"
        )
    else:
        path = tmp_path / "uv"
        path.write_text(
            f'#!/bin/sh\necho "{version_text}"\nexit {exit_code}\n', encoding="ascii"
        )
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    resolved = shutil.which("uv")
    assert resolved is not None and Path(resolved) == path
    return Path(resolved)


def test_uv_newer_than_required_version_passes_the_preflight(matrix, tmp_path, monkeypatch):
    converter, run, _ = matrix
    _uv_stub(tmp_path, monkeypatch, "uv 0.12.9 (9f9286029 2026-09-01)")
    (tmp_path / "pyproject.toml").write_text('[tool.uv]\nrequired-version = ">=0.9.0"\n')
    _, report = run([converter("alpha")])
    assert report["preparations"]["alpha"]["grade"] == "OK"
    assert "uv at" not in report["preparations"]["alpha"]["reason"]


def test_uv_older_than_required_version_is_an_environment_skip(matrix, tmp_path, monkeypatch):
    """A stale uv must name the path, the version and the requirement it missed.

    Without this the matrix reports every uv converter as one indistinguishable
    failure, which reads as a broken harness rather than the wrong interpreter.
    """
    converter, run, _ = matrix
    stub = _uv_stub(tmp_path, monkeypatch, "uv 0.6.3")
    (tmp_path / "pyproject.toml").write_text('[tool.uv]\nrequired-version = ">=0.9.0"\n')
    _, report = run([converter("alpha")])
    preparation = report["preparations"]["alpha"]
    assert preparation["grade"] == "SKIP"
    assert str(stub) in preparation["reason"]
    assert "0.6.3" in preparation["reason"]
    assert ">=0.9.0" in preparation["reason"]
    assert all(case["grade"] == "SKIP" for case in report["cases"])
    assert exit_code(report) == 0
    assert exit_code(report, strict=True) == 1


def test_uv_preflight_does_not_claim_a_version_it_could_not_read(matrix, tmp_path, monkeypatch):
    converter, run, _ = matrix
    stub = _uv_stub(tmp_path, monkeypatch, "unparseable output")
    (tmp_path / "pyproject.toml").write_text('[tool.uv]\nrequired-version = ">=0.9.0"\n')
    _, report = run([converter("alpha")])
    preparation = report["preparations"]["alpha"]
    assert preparation["grade"] == "SKIP"
    assert "unusable" in preparation["reason"]
    assert str(stub) in preparation["reason"]


@pytest.mark.parametrize(
    ("version", "requirement", "expected"),
    [
        ("0.12.9", ">=0.9.0", True),
        ("0.6.3", ">=0.9.0", False),
        ("0.9.0", ">=0.9.0", True),
        ("0.8.99", ">=0.9.0", False),
        ("1.0", ">=0.9.0", True),
        ("0.9.0", "==0.9.0", True),
        ("0.9.1", "==0.9.0", False),
        ("0.9.0", "<0.10.0", True),
        ("0.9.0", "not-a-constraint", None),
    ],
)
def test_required_version_comparison(version, requirement, expected):
    assert _satisfies(version, requirement) is expected


def test_uv_preflight_is_skipped_without_a_declared_requirement(matrix, tmp_path, monkeypatch):
    converter, run, _ = matrix
    _uv_stub(tmp_path, monkeypatch, "uv 0.6.3")
    _, report = run([converter("alpha")])
    assert report["preparations"]["alpha"]["grade"] == "OK"


def test_export_failure_does_not_abort_other_targets(matrix):
    converter, run, _ = matrix
    _, report = run([converter("alpha", export_mode="fail"), converter("beta")])
    assert all(
        case["grade"] == "FAIL"
        for case in report["cases"]
        if case["tier"] == "A" and case["target"] == "alpha"
    )
    assert any(
        case["grade"] == "OK" and case["target"] == "beta" for case in report["cases"]
    )


def test_invalid_returned_ossie_is_not_graded_as_success(matrix):
    converter, run, _ = matrix
    _, report = run(
        [converter("alpha"), converter("beta", import_mode="invalid-return")]
    )
    case = next(
        case
        for case in report["cases"]
        if case["tier"] == "B" and case["target"] == "beta"
    )
    assert case["grade"] == "FAIL"
    assert case["validation"]["errors"]


def test_silent_key_loss_is_lossy_even_without_warnings(matrix):
    converter, run, _ = matrix
    _, report = run([converter("alpha"), converter("beta", import_mode="silent-loss")])
    case = next(
        case
        for case in report["cases"]
        if case["tier"] == "B" and case["target"] == "beta"
    )
    assert case["grade"] == "LOSSY"
    assert not case["diagnostics"]
    assert ["primary_key", "orders", "id"] in case["inventory_changes"]["removed"]
    assert (
        exit_code(report, strict=True) == 0
    )  # LOSSY is reported, not an automatic blocker.


def _pair_with_returned_model(matrix, before, after):
    converter, _, path = matrix
    payload = path / "returned.json"
    payload.write_text(json.dumps(after))
    target = replace(
        converter("beta"),
        import_command=[
            sys.executable,
            "-c",
            "import shutil, sys; shutil.copyfile(sys.argv[1], sys.argv[2])",
            str(payload),
            "{output}",
        ],
    )
    runner = Runner(ROOT, Manifest({"beta": target}, {}), path / "results")
    source_path = path / "source.json"
    source_path.write_text(json.dumps(before))
    source, before = runner.source("canonical", "orders", source_path)
    assert source["validation"] == {"errors": [], "warnings": []}
    case = runner.pair(
        source,
        before,
        target,
        {
            "id": "canonical--orders--to--beta",
            "grade": "OK",
            "diagnostics": [],
            "output": str(path / "results/native.json"),
            "native_gate": {"grade": "SKIP"},
        },
    )
    assert case["validation"] == {"errors": [], "warnings": []}
    return case


@pytest.mark.parametrize(
    ("initial", "returned", "grade"),
    [
        ("OneToOne", "ManyToOne", "LOSSY"),
        ("OneToOne", None, "LOSSY"),
        ("OneToMany", None, "LOSSY"),
        ("ManyToOne", None, "OK"),
        ("OneToOne", "OneToOne", "OK"),
    ],
)
def test_pair_compares_effective_relationship_cardinality(matrix, initial, returned, grade):
    before = yaml.safe_load(
        (ROOT / "interop/fixtures/contracts/keys-joined/input.yaml").read_text()
    )
    relationship = before["relationships"][0]
    # Both endpoints must cover a key for all three cardinalities to validate.
    relationship["from_columns"] = ["order_id"]
    relationship["cardinality"] = initial
    after = deepcopy(before)
    if returned is None:
        del after["relationships"][0]["cardinality"]
    else:
        after["relationships"][0]["cardinality"] = returned

    case = _pair_with_returned_model(matrix, before, after)
    assert case["grade"] == grade
    assert not case["diagnostics"]
    changes = case["inventory_changes"]
    join = ["relationship", "orders", "customer", "order_id=customer_id"]
    assert changes["removed"] == ([join + [initial]] if grade == "LOSSY" else [])
    assert changes["added"] == ([join + [returned or "ManyToOne"]] if grade == "LOSSY" else [])


@pytest.mark.parametrize(
    ("left", "right", "new_left", "new_right", "removed", "added"),
    [
        ("a=b", "c", "a", "b=c", r"a\=b=c", r"a=b\=c"),
        ("a\\", "b=c", "a=b\\", "c", r"a\\=b\=c", r"a\=b\\=c"),
    ],
)
def test_pair_distinguishes_literal_join_separators(
    matrix, left, right, new_left, new_right, removed, added
):
    before = yaml.safe_load(
        (ROOT / "interop/fixtures/contracts/keys-joined/input.yaml").read_text()
    )
    orders, customer = before["datasets"]
    for dataset, names in [(orders, (left, new_left)), (customer, (right, new_right))]:
        for index, name in enumerate(names):
            dataset["fields"].append({"name": name, "expression": {"sql": f"key_{index}"}})
    customer["unique_keys"].extend([[right], [new_right]])
    before["relationships"][0].update(from_columns=[left], to_columns=[right])
    after = deepcopy(before)
    after["relationships"][0].update(from_columns=[new_left], to_columns=[new_right])

    case = _pair_with_returned_model(matrix, before, after)
    assert case["grade"] == "LOSSY"
    assert not case["diagnostics"]
    changes = case["inventory_changes"]
    join = ["relationship", "orders", "customer"]
    assert changes["removed"] == [join + [removed, "ManyToOne"]]
    assert changes["added"] == [join + [added, "ManyToOne"]]


def test_relationship_comparison_preserves_composite_column_pairs():
    relationship = {
        "name": "orders_to_customer",
        "from": "orders",
        "to": "customer",
        "from_columns": ["customer_id", "region"],
        "to_columns": ["id", "region_code"],
    }
    before = {"relationships": [relationship]}
    after = deepcopy(before)
    join = after["relationships"][0]
    join["from_columns"].reverse()
    assert compare_inventory(before, after)["removed"]
    join["to_columns"].reverse()
    assert not compare_inventory(before, after)["removed"]
    join["to"] = "archived_customer"
    assert compare_inventory(before, after)["removed"]


def test_silent_extension_move_is_lossy_even_without_warnings(matrix):
    before = deepcopy(MODEL)
    before["datasets"][0]["fields"][0]["nonportable_extensions"] = [
        {"vendor_name": "CUBE", "data": {}}
    ]
    after = deepcopy(before)
    after["datasets"][0]["nonportable_extensions"] = after["datasets"][0]["fields"][0].pop(
        "nonportable_extensions"
    )
    case = _pair_with_returned_model(matrix, before, after)
    assert case["grade"] == "LOSSY"
    assert not case["diagnostics"]
    assert case["inventory_before"] == case["inventory_after"]
    assert case["inventory_changes"]["removed"] == [
        ["extension", "field", "orders", "id", "CUBE", "{}"]
    ]
    assert case["inventory_changes"]["added"] == [
        ["extension", "dataset", "orders", "CUBE", "{}"]
    ]


def test_preparation_failure_is_not_misclassified_as_missing_toolchain(matrix):
    from dataclasses import replace

    converter, run, path = matrix
    broken = replace(
        converter("alpha"),
        prepare=[sys.executable, "-c", "raise RuntimeError('build failed')"],
    )
    _, report = run([broken, converter("beta")])
    assert report["preparations"]["alpha"]["grade"] == "FAIL"
    assert not (path / "alpha-prepared").exists()
    assert any(
        case["grade"] == "OK" and case["target"] == "beta" for case in report["cases"]
    )


def test_cli_rejects_existing_output_without_overwriting_it(tmp_path):
    marker = tmp_path / "keep.txt"
    marker.write_text("keep me")
    assert main(["--output", str(tmp_path)]) == 2
    assert marker.read_text() == "keep me"


def test_cli_persists_harness_errors_in_report(tmp_path, monkeypatch):
    def broken(self):
        raise RuntimeError("harness broke")

    monkeypatch.setattr(Runner, "run", broken)
    output = tmp_path / "results"
    assert main(["--output", str(output)]) == 2
    report = json.loads((output / "results.json").read_text())
    assert "harness broke" in report["harness_errors"][0]


def test_harness_error_is_always_nonzero():
    assert exit_code({"harness_errors": ["unexpected error"]}) == 2


@pytest.mark.parametrize("status, grade", [(0, "OK"), (1, "FAIL"), (2, "SKIP")])
def test_native_gate_status_stays_separate_from_acceptance(
    matrix, monkeypatch, status, grade
):
    from dataclasses import replace

    converter, run, _ = matrix
    runner, report = run([converter("alpha")])
    runner.native = True
    monkeypatch.setenv("OSSIE_INTEROP_TEST_GATE", "enabled")
    target = replace(
        converter("alpha"),
        native_gate={
            "requires_env": "OSSIE_INTEROP_TEST_GATE",
            "command": [sys.executable, "-c", f"raise SystemExit({status})"],
        },
    )
    case = report["cases"][0]
    case["native_gate"] = runner.native_gate(
        target, Path(case["output"]), case["content"], runner.output / "gate"
    )
    assert case["native_gate"]["grade"] == grade
    assert case["grade"] == "OK"
    assert exit_code(report, strict=True) == (1 if status == 1 else 0)


def test_java_version_is_checked_before_maven_build(matrix, monkeypatch):
    converter, run, _ = matrix
    runner, _ = run([converter("alpha")])
    monkeypatch.setattr(
        "interop.runner.shutil.which", lambda executable: sys.executable
    )

    def old_java(result, argv, cwd, evidence, name):
        assert argv == ["java", "-version"]
        return run_command(
            [
                sys.executable,
                "-c",
                "import sys; print('openjdk version \"17.0.1\"', file=sys.stderr)",
            ],
            cwd,
            evidence,
            10,
        )

    monkeypatch.setattr(runner, "command", old_java)
    result = runner.prepare(converter("java", toolchain="maven"))
    assert result["grade"] == "SKIP"
    assert "Java 21+" in result["reason"]


@pytest.mark.parametrize(
    "name,message,expected",
    [
        ("microsoft", "[dataset 'orders'] Power BI has no composite key", "LOSSY"),
        (
            "orionbelt",
            "Conversion warnings:\n  - metric revenue is not queryable",
            "LOSSY",
        ),
        (
            "thoughtspot",
            '[{"code":"TS-LOSS","severity":"WARNING","message":"metric dropped","object_ref":"metric:revenue","remedy":null}]',
            "LOSSY",
        ),
        (
            "thoughtspot",
            '[{"code":"TS-INFO","severity":"INFO","message":"expression rendered"}]',
            "OK",
        ),
    ],
)
def test_converter_specific_issues_control_export_grading(
    matrix, name, message, expected
):
    converter, run, path = matrix
    script = path / "emit_native.py"
    script.write_text(
        "import json, pathlib, sys\n"
        f"sys.stderr.write({message!r})\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(dict(source='db.schema.orders', dimensions=[dict(name='id', expr='id')])))\n"
    )
    target = replace(
        converter(name), export_command=[sys.executable, str(script), "{output}"]
    )
    runner, report = run([converter("alpha"), target])
    exports = [
        case
        for case in report["cases"]
        if case["tier"] == "A" and case["target"] == name
    ]
    assert exports and all(case["grade"] == expected for case in exports)
    assert all(len(case["diagnostics"]) == 1 for case in exports)
    returned = next(
        case
        for case in report["cases"]
        if case["tier"] == "B" and case["target"] == name
    )
    assert returned["grade"] == expected
    assert exit_code(report) == 0
