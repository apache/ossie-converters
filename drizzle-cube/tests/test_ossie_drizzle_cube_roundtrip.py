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

"""Round trips through the pinned drizzle-cube CLI.

Ossie -> drizzle-cube -> Ossie keeps every dataset, field, metric and
relationship of the core examples, except the losses listed below, and
drizzle-cube -> Ossie -> drizzle-cube -> Ossie reproduces the first document.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
OSSIE = ROOT / "ossie"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "hr"
SECURITY_CONTEXT = '{"organisationId":1}'

EXAMPLES = {
    "tpcds": OSSIE / "examples" / "tpcds_semantic_model.yaml",
    "flights": OSSIE / "examples" / "flights.semantic_model.yaml",
}

# Import skips model metrics that use a window function (OVER), with a
# `window_metric_skipped` warning naming each one.
SKIPPED_WINDOW_METRICS = {
    "tpcds": {"cumulative_sales", "brand_rank_in_store", "monthly_sales_change"},
    "flights": set(),
}

# drizzle-cube 0.17.0 names an exported relationship `<from>_to_<to>` and does
# not keep the original Ossie name through import. Listed exactly, so that a
# drizzle-cube release that keeps the name fails here until this is removed.
RENAMED_RELATIONSHIPS = {
    "tpcds": {"store_sales_to_date": "store_sales_to_date_dim"},
    "flights": {},
}


def _cli(*arguments: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        [sys.executable, "-m", "ossie_drizzle_cube.cli", *arguments],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result


def _names(document: dict) -> dict[str, set]:
    datasets = document.get("datasets") or []
    return {
        "datasets": {d["name"].lower() for d in datasets},
        "fields": {(d["name"].lower(), f["name"].lower()) for d in datasets for f in d.get("fields") or []},
        "dataset_metrics": {(d["name"].lower(), m["name"].lower()) for d in datasets for m in d.get("metrics") or []},
        "metrics": {m["name"].lower() for m in document.get("metrics") or []},
        "relationships": {r["name"].lower() for r in document.get("relationships") or []},
    }


def _validation_errors(document: dict) -> list:
    """Every error apache/ossie's own validator reports, not only the schema's."""
    spec = importlib.util.spec_from_file_location("ossie_validate", OSSIE / "validation" / "validate.py")
    validate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validate)
    schema = json.loads((OSSIE / "core-spec" / "ossie-schema.json").read_text(encoding="utf-8"))
    messages = validate.validate_document(document, schema)
    return [m for m in messages if not isinstance(m, validate.ValidationWarning)]


@pytest.mark.parametrize("example", sorted(EXAMPLES))
def test_core_example_keeps_every_named_element(tmp_path: Path, example: str) -> None:
    source = EXAMPLES[example]
    cubes = tmp_path / "cubes"
    returned = tmp_path / "returned.yaml"

    exported = _cli("export", "-i", str(source), "-o", str(cubes))
    assert (cubes / "index.ts").is_file() and (cubes / "schema.ts").is_file()
    for metric in SKIPPED_WINDOW_METRICS[example]:
        assert f"[window_metric_skipped] {metric}:" in exported.stderr
    _cli("import", "-i", str(cubes), "-o", str(returned))

    document = yaml.safe_load(returned.read_text(encoding="utf-8"))
    expected = _names(yaml.safe_load(source.read_text(encoding="utf-8")))
    expected["metrics"] -= SKIPPED_WINDOW_METRICS[example]
    renames = RENAMED_RELATIONSHIPS[example]
    expected["relationships"] = {renames.get(name, name) for name in expected["relationships"]}
    assert _names(document) == expected
    assert _validation_errors(document) == []


def test_native_model_reaches_a_fixed_point(tmp_path: Path) -> None:
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    _cli("import", "-i", str(FIXTURE), "-o", str(first), "--name", "hr", "--security-context", SECURITY_CONTEXT)
    _cli("export", "-i", str(first), "-o", str(tmp_path / "cubes"))
    _cli("import", "-i", str(tmp_path / "cubes"), "-o", str(second), "--name", "hr",
         "--security-context", SECURITY_CONTEXT)

    document = yaml.safe_load(first.read_text(encoding="utf-8"))
    assert _validation_errors(document) == []
    assert second.read_text(encoding="utf-8") == first.read_text(encoding="utf-8")
    # The tenant filter travels in the DRIZZLE_CUBE extension and comes back as code.
    assert all(
        any(e["vendor_name"] == "DRIZZLE_CUBE" and "security" in e["data"] for e in d["nonportable_extensions"])
        for d in document["datasets"]
    )
    assert "eq(employeesTable.organisationId, " in (tmp_path / "cubes" / "cubes" / "employees.ts").read_text()


def test_export_without_a_tenant_filter_writes_a_failing_stub(tmp_path: Path) -> None:
    result = _cli("export", "-i", str(EXAMPLES["flights"]), "-o", str(tmp_path / "cubes"))
    assert "[no_security]" in result.stderr
    assert "throw new Error('TODO: add a tenant filter" in "".join(
        p.read_text() for p in (tmp_path / "cubes" / "cubes").glob("*.ts")
    )
