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

"""Round-trip every valid Ossie semantic model and revalidate the result."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ossie_unity_catalog import (
    convert_ossie_to_unity_catalog,
    convert_unity_catalog_to_ossie,
    dump_yaml,
)

REPO = Path(__file__).resolve().parents[3]
OSSIE = REPO / "ossie"
VALIDATOR = OSSIE / "validation" / "validate.py"
SKIP_PARTS = {".git", ".venv", "target", "node_modules", "__pycache__"}


def test_round_trips_validate_against_the_pinned_ossie_spec(tmp_path: Path):
    documents = _valid_documents()
    assert documents, "no valid Ossie semantic models were found"
    failures = []
    for path in documents:
        bundle = convert_ossie_to_unity_catalog(path).value
        for mode in ("governed", "bypass-metric-view-governance"):
            restored = convert_unity_catalog_to_ossie(bundle, source_mode=mode).value
            output = tmp_path / f"{mode}-{path.name}"
            output.write_text(dump_yaml(restored), encoding="utf-8")
            problem = _validate(output)
            if problem:
                failures.append(f"{path.relative_to(REPO)} [{mode}]: {problem}")
            if mode == "bypass-metric-view-governance":
                lossless = _bypass_lossless(path, restored)
                if lossless:
                    failures.append(
                        f"{path.relative_to(REPO)} [bypass-metric-view-governance]: {lossless}"
                    )
    assert not failures, "\n".join(failures)


def _bypass_lossless(path: Path, restored: dict) -> str | None:
    fixtures = REPO / "unity-catalog" / "fixtures" / "inputs"
    if path.parent != fixtures:
        return None
    original = yaml.safe_load(path.read_text(encoding="utf-8"))
    original_datasets = {dataset["name"]: dataset for dataset in original.get("datasets") or []}
    restored_datasets = {dataset["name"]: dataset for dataset in restored.get("datasets") or []}
    if set(original_datasets) != set(restored_datasets):
        return "bypass reverse changed dataset names"
    for name, dataset in original_datasets.items():
        restored_dataset = restored_datasets[name]
        if restored_dataset.get("source") != dataset.get("source"):
            return f"bypass reverse changed source of {name}"
        original_fields = {
            field["name"]: (field.get("expression") or {}).get("sql")
            for field in dataset.get("fields") or []
        }
        restored_fields = {
            field["name"]: (field.get("expression") or {}).get("sql")
            for field in restored_dataset.get("fields") or []
        }
        if original_fields != restored_fields:
            return f"bypass reverse changed field expressions of {name}"
        original_metrics = {
            metric["name"]: (metric.get("expression") or {}).get("sql")
            for metric in dataset.get("metrics") or []
        }
        restored_metrics = {
            metric["name"]: (metric.get("expression") or {}).get("sql")
            for metric in restored_dataset.get("metrics") or []
        }
        if original_metrics != restored_metrics:
            return f"bypass reverse changed metric expressions of {name}"
    return None


def _valid_documents() -> list[Path]:
    if not VALIDATOR.is_file():
        pytest.skip("ossie submodule is not initialized")
    found = []
    for path in sorted(REPO.rglob("*")):
        if path.suffix not in {".yaml", ".yml"}:
            continue
        if any(part in SKIP_PARTS for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "datasets:" in text and _validate(path) is None:
            found.append(path)
    return found


def _validate(path: Path) -> str | None:
    uv = shutil.which("uv")
    command = (
        [uv, "run", "--with", "jsonschema", "--with", "pyyaml", "--with", "sqlglot", str(VALIDATOR)]
        if uv
        else [sys.executable, str(VALIDATOR)]
    )
    completed = subprocess.run([*command, str(path)], check=False, capture_output=True, text=True)
    if completed.returncode == 0:
        return None
    detail = (completed.stdout + completed.stderr).strip().splitlines()
    return detail[-1] if detail else f"validate.py exited {completed.returncode}"
