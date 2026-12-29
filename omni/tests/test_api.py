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

"""Tests for `ossie-omni pull` and `push`, against a stand-in for Omni's Ossie
endpoints running on this machine."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from ossie_omni import ConversionError
from ossie_omni.api import fetch_ossie_model, send_ossie_model
from ossie_omni.cli import main

KEY = "test-key"
OSSIE = "version: 0.3.0.dev0\nname: m\ndatasets: []\n"
EXPORT = {"format": "yaml", "spec_version": "0.3.0.dev0", "ossie_model": OSSIE,
          "report": {"summary": {"datasets": 1, "fields": 2, "metrics": 3,
                                 "relationships": 0},
                     "security": [{"code": "security.masking", "object": "f",
                                   "detail": "d"}],
                     "items": []}}
IMPORT = {"dry_run": True, "saved": False, "refused": False,
          "files": [{"action": "create", "file_name": "views/orders.view.yaml",
                     "yaml": "schema: s\n"}],
          "report": {"items": [{"code": "import.renamed", "imported": True},
                               {"code": "import.unknown_field", "imported": False}]},
          "validation_issues": []}


class _Omni(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, body=None):
        url = urlsplit(self.path)
        self.server.calls.append({
            "method": self.command, "path": url.path, "query": parse_qs(url.query),
            "auth": self.headers.get("Authorization"), "body": body})
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            return self._answer(401, {"message": "Invalid API key"})
        status, answer = self.server.answers[self.command]
        self._answer(status, answer)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self._handle(json.loads(self.rfile.read(length)))


@pytest.fixture
def omni(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), _Omni)
    server.calls = []
    server.answers = {"GET": (200, EXPORT), "POST": (200, IMPORT)}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OMNI_API_KEY", KEY)
    server.url = f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()
    server.server_close()


def test_pull_writes_the_model_omni_exported_and_its_report(omni, tmp_path, capsys):
    out, report = tmp_path / "m.yaml", tmp_path / "report.json"
    code = main(["pull", "--url", omni.url, "--model-id", "abc", "-o", str(out),
                 "--report", str(report), "--scope", "topic", "--topic", "orders",
                 "--extensions", "none", "--branch-id", "b1"])
    assert code == 0
    assert out.read_text() == OSSIE
    assert json.loads(report.read_text()) == EXPORT["report"]
    call = omni.calls[-1]
    assert (call["method"], call["path"]) == ("GET", "/api/unstable/models/abc/ossie")
    # Only what was asked for is sent, so Omni's own defaults apply to the rest.
    assert call["query"] == {"scope": ["topic"], "topic": ["orders"],
                             "extensions": ["none"], "branchId": ["b1"]}
    err = capsys.readouterr().err
    assert "1 datasets, 2 fields, 3 metrics, 0 relationships" in err
    assert "1 access rule(s)" in err


def test_pull_with_no_output_writes_the_model_to_stdout(omni, capsys):
    assert main(["pull", "--url", omni.url, "--model-id", "abc"]) == 0
    assert capsys.readouterr().out == OSSIE
    assert omni.calls[-1]["query"] == {}


def test_push_is_a_dry_run_unless_save_is_given(omni, tmp_path, capsys):
    src = tmp_path / "m.yaml"
    src.write_text(OSSIE)
    files = tmp_path / "files"
    assert main(["push", "--url", omni.url, "--model-id", "abc", "-i", str(src),
                 "--files", str(files)]) == 0
    assert omni.calls[-1]["body"] == {"ossieModel": OSSIE, "dryRun": True}
    assert (files / "views" / "orders.view.yaml").read_text() == "schema: s\n"
    err = capsys.readouterr().err
    assert "Dry run: Omni would write 1 file(s)" in err
    assert "2 report item(s), 1 object(s) left out" in err

    omni.answers["POST"] = (200, dict(IMPORT, dry_run=False, saved=True))
    assert main(["push", "--url", omni.url, "--model-id", "abc", "-i", str(src),
                 "--save", "--branch-id", "b1", "--on-conflict", "replace",
                 "--topic-name", "t", "--base-view", "orders"]) == 0
    assert omni.calls[-1]["body"] == {
        "ossieModel": OSSIE, "dryRun": False, "branchId": "b1",
        "onConflict": "replace", "topicName": "t", "baseView": "orders"}
    assert "Omni saved 1 file(s) to the branch" in capsys.readouterr().err


def test_a_save_omni_refuses_is_reported_and_fails_the_command(omni, tmp_path, capsys):
    src = tmp_path / "m.yaml"
    src.write_text(OSSIE)
    report = tmp_path / "answer.json"
    refused = dict(IMPORT, dry_run=False, refused=True, files=[], report={"items": [
        {"code": "import.conflict", "object": "measure orders.total",
         "detail": "the model already has it with another sql", "imported": False},
        {"code": "import.renamed", "object": "field orders.A", "detail": "renamed",
         "imported": True}]})
    omni.answers["POST"] = (409, refused)
    assert main(["push", "--url", omni.url, "--model-id", "abc", "-i", str(src),
                 "--save", "--branch-id", "b1", "--report", str(report)]) == 1
    err = capsys.readouterr().err
    assert "Omni refused the import" in err
    # The objects that differ are named; the other report items are not.
    assert "measure orders.total: the model already has it with another sql" in err
    assert "orders.A" not in err
    assert json.loads(report.read_text()) == refused


def test_a_file_name_that_leaves_the_directory_writes_nothing(omni, tmp_path, capsys):
    src = tmp_path / "m.yaml"
    src.write_text(OSSIE)
    omni.answers["POST"] = (200, dict(IMPORT, files=[
        {"action": "create", "file_name": "ok.view.yaml", "yaml": "a: 1\n"},
        {"action": "create", "file_name": "../escaped.yaml", "yaml": "a: 1\n"}]))
    files = tmp_path / "files"
    assert main(["push", "--url", omni.url, "--model-id", "abc", "-i", str(src),
                 "--files", str(files)]) == 1
    assert not files.exists() and not (tmp_path / "escaped.yaml").exists()


def test_omnis_reason_is_shown_when_it_says_no(omni, capsys):
    omni.answers["GET"] = (403, {"message": "Feature not enabled"})
    assert main(["pull", "--url", omni.url, "--model-id", "abc"]) == 1
    assert "Omni answered 403: Feature not enabled" in capsys.readouterr().err


def test_the_reason_is_read_from_the_key_checks_error_shape_too(omni, capsys):
    omni.answers["GET"] = (403, {"error": {"code": 403, "message": "Invalid bearer token"}})
    assert main(["pull", "--url", omni.url, "--model-id", "abc"]) == 1
    assert "Omni answered 403: Invalid bearer token" in capsys.readouterr().err

    omni.answers["GET"] = (404, {"detail": "Branch does not exist", "status": 404})
    assert main(["pull", "--url", omni.url, "--model-id", "abc"]) == 1
    assert "Omni answered 404: Branch does not exist" in capsys.readouterr().err


def test_pull_passes_the_spec_version_on(omni):
    assert main(["pull", "--url", omni.url, "--model-id", "abc", "-o", "/dev/null",
                 "--spec-version", "0.3.0.dev0"]) == 0
    assert omni.calls[-1]["query"] == {"specVersion": ["0.3.0.dev0"]}


def test_a_missing_or_wrong_key_is_an_error(omni, monkeypatch, capsys):
    monkeypatch.setenv("OMNI_API_KEY", "wrong")
    assert main(["pull", "--url", omni.url, "--model-id", "abc"]) == 1
    assert "Omni answered 401: Invalid API key" in capsys.readouterr().err

    monkeypatch.delenv("OMNI_API_KEY")
    calls = len(omni.calls)
    assert main(["pull", "--url", omni.url, "--model-id", "abc"]) == 1
    assert "OMNI_API_KEY is not set" in capsys.readouterr().err
    assert len(omni.calls) == calls


@pytest.mark.parametrize("url, reason", [
    ("http://example.omni.co", "plain http"),
    ("ftp://example.omni.co", "not an Omni URL"),
    ("example.omni.co", "not an Omni URL"),
    ("https://example.omni.co/?x=1", "address only"),
])
def test_a_url_the_key_should_not_go_to_is_refused(url, reason):
    with pytest.raises(ConversionError, match=reason):
        fetch_ossie_model(url, "abc", KEY)


def test_the_model_id_cannot_change_the_path(omni):
    fetch_ossie_model(omni.url, "a/../b?x", KEY)
    assert omni.calls[-1]["path"] == "/api/unstable/models/a%2F..%2Fb%3Fx/ossie"
    assert omni.calls[-1]["query"] == {}


def test_a_topic_needs_the_topic_scope_and_the_scope_needs_a_topic():
    with pytest.raises(ConversionError, match="needs the topic's name"):
        fetch_ossie_model("https://x.omni.co", "abc", KEY, scope="topic")
    with pytest.raises(ConversionError, match="only be named with scope"):
        fetch_ossie_model("https://x.omni.co", "abc", KEY, topic="orders")


def test_an_unreachable_omni_is_an_error_not_a_traceback():
    with pytest.raises(ConversionError, match="could not reach Omni"):
        send_ossie_model("http://127.0.0.1:9", "abc", KEY, OSSIE)
