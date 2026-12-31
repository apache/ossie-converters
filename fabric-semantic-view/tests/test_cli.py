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

"""The command line."""

import json

from conftest import FIXTURES, fixture_body

from ossie_fabric_semantic_view import dump_yaml, load_yaml
from ossie_fabric_semantic_view.cli import main

VIEW = FIXTURES / "retail" / "retail.semantic_view.yaml"
ORDERS = FIXTURES / "orders" / "orders.ossie.yaml"


def test_import_writes_the_ossie_document(tmp_path, capsys):
    out = tmp_path / "retail.ossie.yaml"
    assert main(["import", "-i", str(VIEW), "-o", str(out)]) == 0
    assert out.read_text(encoding="utf-8") == fixture_body(FIXTURES / "retail" / "retail.ossie.yaml")
    assert capsys.readouterr().err == ""


def test_export_to_stdout_reports_issues_on_stderr(capsys):
    assert main(["export", "-i", str(ORDERS)]) == 0
    captured = capsys.readouterr()
    assert load_yaml(captured.out)["version"] == "0.2.0.dev0"
    assert "[WARNING] COMPOSITE_RELATIONSHIP: [relationship 'shipments_to_lines']" in captured.err
    assert "could not be converted faithfully" in captured.err


def test_strict_fails_and_quiet_is_quiet(tmp_path, capsys):
    out = tmp_path / "orders.yaml"
    assert main(["export", "-i", str(ORDERS), "-o", str(out), "--strict", "-q"]) == 1
    assert out.is_file() and capsys.readouterr().err == ""


def test_report_lists_every_issue(tmp_path):
    report = tmp_path / "issues.json"
    main(["export", "-i", str(ORDERS), "-o", str(tmp_path / "v.yaml"), "--report", str(report), "-q"])
    issues = json.loads(report.read_text(encoding="utf-8"))
    expected = load_yaml(fixture_body(FIXTURES / "orders" / "orders.issues.yaml"))
    assert [{"code": i["code"], "where": i["where"]} for i in issues] == expected
    assert all(i["message"] for i in issues)


def test_import_reads_a_view_folder_and_skips_yml(tmp_path):
    view = load_yaml(fixture_body(VIEW))
    folder = tmp_path / "retail"
    (folder / "metrics").mkdir(parents=True)
    first = {k: view[k] for k in ("version", "name", "description", "datasets")}
    rest = {"version": view["version"], "name": "part", "relationships": view["relationships"], "metrics": view["metrics"]}
    (folder / "retail.yaml").write_text(dump_yaml(first), encoding="utf-8")
    (folder / "metrics" / "more.yaml").write_text(dump_yaml(rest), encoding="utf-8")
    (folder / "ignored.yml").write_text("not: [valid", encoding="utf-8")
    out = tmp_path / "out.yaml"
    assert main(["import", "-i", str(folder), "-o", str(out), "--name", "retail"]) == 0
    assert out.read_text(encoding="utf-8") == fixture_body(FIXTURES / "retail" / "retail.ossie.yaml")


def test_bad_input_exits_2(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 0.2.0.dev0\nname: [unclosed\n", encoding="utf-8")
    assert main(["import", "-i", str(bad)]) == 2
    assert main(["export", "-i", str(VIEW)]) == 2
    assert "error:" in capsys.readouterr().err
