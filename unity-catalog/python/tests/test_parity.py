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

"""Python and Rust CLIs emit the same artifacts for every shared fixture case."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
REPO = Path(__file__).resolve().parents[3]


def test_python_and_rust_match_every_shared_case(tmp_path: Path):
    rust = _rust_binary()
    python = _python_binary()
    cases = yaml.safe_load((FIXTURES / "cases.yaml").read_text(encoding="utf-8"))["cases"]
    server = _MockServer()
    server.start()
    try:
        outputs: dict[str, dict[str, Path]] = {"python": {}, "rust": {}}
        for case in cases:
            for language, binary in (("python", python), ("rust", rust)):
                work = tmp_path / language / case["id"]
                work.mkdir(parents=True)
                server.pages = 0
                code, output = _run_case(binary, case, work, outputs[language], server)
                expected = int(case.get("exit_code", 0))
                assert code == expected, (
                    f"{language} {case['id']} exited {code}, expected {expected}"
                )
                if output is not None:
                    outputs[language][case["id"]] = output
            _assert_same(case, outputs["python"].get(case["id"]), outputs["rust"].get(case["id"]))
            if case["command"] in {"deploy", "pull"}:
                assert server.python_log == server.rust_log
                server.python_log = []
                server.rust_log = []
    finally:
        server.stop()


def _run_case(
    binary: list[str],
    case: dict,
    work: Path,
    previous: dict[str, Path],
    server: _MockServer,
) -> tuple[int, Path | None]:
    command = [*binary, case["command"]]
    output: Path | None = None
    if case.get("output_kind") == "directory":
        output = work / "out"
    elif case.get("output_kind") == "file":
        output = work / "out.txt"
    source = _input_path(case, previous)
    if source is not None:
        command.extend(["-i", str(source)])
    if output is not None:
        command.extend(["-o", str(output)])
    for flag in ("model", "ontology", "mapping"):
        if case.get(flag):
            command.extend([f"--{flag}", str(FIXTURES / case[flag])])
    if case.get("storage_location"):
        command.extend(["--storage-location", case["storage_location"]])
    if case.get("publish"):
        command.append("--publish")
    if case["command"] in {"deploy", "pull"}:
        command.extend(["--uri", server.uri])
    if case.get("domain"):
        command.extend(["--domain", case["domain"]])
    server.current = "python" if "ossie-unity-catalog-rs" not in binary[0] else "rust"
    completed = subprocess.run(command, check=False, capture_output=True, text=True)
    return completed.returncode, output


def _input_path(case: dict, previous: dict[str, Path]) -> Path | None:
    if case.get("input"):
        return FIXTURES / case["input"]
    if case.get("input_from"):
        source = previous[case["input_from"]]
        if case.get("input_file"):
            return source / case["input_file"]
        return source
    return None


def _assert_same(case: dict, python_out: Path | None, rust_out: Path | None) -> None:
    if case.get("exit_code", 0) != 0 or case["command"] == "deploy":
        return
    assert python_out is not None and rust_out is not None
    if case.get("output_kind") == "directory":
        python_files = _tree(python_out)
        rust_files = _tree(rust_out)
        assert python_files == rust_files
        for relative in python_files:
            left = (python_out / relative).read_bytes()
            right = (rust_out / relative).read_bytes()
            assert left == right, f"{case['id']} differs at {relative}"
    else:
        assert python_out.read_bytes() == rust_out.read_bytes(), case["id"]


def _tree(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def _python_binary() -> list[str]:
    found = shutil.which("ossie-unity-catalog")
    if found:
        return [found]
    local = Path(__file__).resolve().parents[1] / ".venv" / "bin" / "ossie-unity-catalog"
    if local.is_file():
        return [str(local)]
    pytest.fail("ossie-unity-catalog is not installed")


def _rust_binary() -> list[str]:
    configured = os.environ.get("OSSIE_UNITY_CATALOG_RS")
    candidates = [
        Path(configured) if configured else None,
        REPO / "unity-catalog" / "rust" / "target" / "debug" / "ossie-unity-catalog-rs",
        REPO / "unity-catalog" / "rust" / "target" / "release" / "ossie-unity-catalog-rs",
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return [str(candidate)]
    if os.environ.get("REQUIRE_PARITY") == "1":
        pytest.fail("ossie-unity-catalog-rs is not built")
    pytest.skip("build the Rust converter to run parity tests")


class _MockServer:
    def __init__(self) -> None:
        self.python_log: list[dict] = []
        self.rust_log: list[dict] = []
        self.current = "python"
        self.pages = 0
        handler = self._handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.uri = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.thread.join(timeout=5)

    def _handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                self._dispatch()

            def do_POST(self) -> None:
                self._dispatch()

            def do_PUT(self) -> None:
                self._dispatch()

            def do_PATCH(self) -> None:
                self._dispatch()

            def _dispatch(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                parsed = urlparse(self.path)
                body = json.loads(raw.decode("utf-8")) if raw else None
                record = {
                    "method": self.command,
                    "path": parsed.path,
                    "query": parsed.query,
                    "body": body,
                }
                if owner.current == "rust":
                    owner.rust_log.append(record)
                else:
                    owner.python_log.append(record)
                status, payload, content_type = owner._respond(self.command, parsed.path, body)
                encoded = (
                    payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                )
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        return Handler

    def _respond(self, method: str, path: str, body: dict | None) -> tuple[int, object, str]:
        if path.endswith("/metastore_summary"):
            return 200, {"metastore_id": "meta-1"}, "application/json"
        if path.endswith("/tables") and method == "POST":
            problem = _table_problem(body or {})
            if problem:
                return (
                    400,
                    {"error_code": "INVALID_PARAMETER_VALUE", "message": problem},
                    "application/json",
                )
        if method == "DELETE" and (
            "/schemas/" in path or path.rstrip("/").endswith("/catalogs") or "/catalogs/" in path
        ):
            return 200, {"ok": True}, "application/json"
        if path.endswith("/knowledge/export"):
            turtle = "@prefix uc: <https://unitycatalog.io/ns/knowledge#> .\n[] a uc:ExportPage .\n"
            return 200, turtle.encode("utf-8"), "text/turtle"
        if path.endswith("/knowledge/pages") and method == "POST":
            self.pages += 1
            response = dict(body or {})
            response["name"] = f"pages/server-{self.pages}"
            return 200, response, "application/json"
        if path.endswith("/knowledge/sources") and method == "POST":
            return 200, {"name": "sources/src-1"}, "application/json"
        if path.endswith("/runs") and method == "POST":
            return 200, {"run_id": "1"}, "application/json"
        if path.endswith("/finish"):
            return 200, {"run_id": "1", "state": "FINISHED"}, "application/json"
        if path.endswith("/merge"):
            return (
                200,
                {"results": [{"outcome": "CREATED"} for _ in (body or {}).get("items") or []]},
                "application/json",
            )
        return 200, body or {"ok": True}, "application/json"


def _table_problem(payload: dict) -> str | None:
    for column in payload.get("columns") or []:
        try:
            field = json.loads(column.get("type_json") or "")
        except json.JSONDecodeError:
            return f"invalid type_json for {column.get('name')}"
        if (
            field.get("name") != column.get("name")
            or field.get("nullable") != column.get("nullable")
            or field.get("metadata") != {}
            or "type" not in field
        ):
            return f"invalid type_json for {column.get('name')}"
    if payload.get("table_type") == "METRIC_VIEW":
        dependencies = (payload.get("view_dependencies") or {}).get("dependencies") or []
        if not dependencies:
            return "metric view is missing view_dependencies"
    return None
