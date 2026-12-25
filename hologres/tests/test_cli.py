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

import subprocess
import sys
from pathlib import Path

import yaml


def run_cli(command, source, target, *args):
    return subprocess.run(
        [sys.executable, "-m", "ossie_hologres.cli", command, "-i", source, "-o", target, *args],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def test_cli_roundtrip(tmp_path):
    fixture = Path(__file__).parent / "fixtures/sales.hg.yaml"
    source = tmp_path / "native.yaml"
    source.write_bytes(b"\xef\xbb\xbf" + fixture.read_bytes())
    model = tmp_path / "ossie.yaml"
    result = run_cli("hologres-to-ossie", source, model)
    assert result.returncode == 0, result.stderr
    assert "销售分析" in model.read_text(encoding="utf-8")
    target = tmp_path / "native-out.yaml"
    result = run_cli("ossie-to-hologres", model, target, "--format", "yaml")
    assert result.returncode == 0, result.stderr
    assert yaml.safe_load(target.read_text(encoding="utf-8"))["tables"][0]["name"] == "o"
    sql = tmp_path / "view.sql"
    result = run_cli("ossie-to-hologres", model, sql, "--schema", "analytics")
    assert result.returncode == 0, result.stderr
    assert "demo" in result.stderr
    assert sql.read_text(encoding="utf-8").startswith('CREATE SEMANTIC VIEW "analytics"."sales"')


def test_error_preserves_output(tmp_path):
    source = tmp_path / "bad.yaml"
    source.write_text("name: example\ntables: []\n", encoding="utf-8")
    target = tmp_path / "output.yaml"
    target.write_text("existing", encoding="utf-8")
    result = run_cli("hologres-to-ossie", source, target)
    assert result.returncode != 0
    assert "tables" in result.stderr and "Traceback" not in result.stderr
    assert target.read_text(encoding="utf-8") == "existing"


def test_duplicate_yaml_key(tmp_path):
    source = tmp_path / "duplicate.yaml"
    source.write_text("name: x\nname: y\ntables: []\n", encoding="utf-8")
    result = run_cli("hologres-to-ossie", source, tmp_path / "doc.yaml")
    assert result.returncode != 0 and "duplicate" in result.stderr.lower()
