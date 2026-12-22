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

import re
from pathlib import Path

import pytest
import yaml
from inline_snapshot import snapshot

from ossie_hex.cli import main
from ossie_hex.cli.report import format_export_report
from ossie_hex.util.problem import Problem

TPCDS = (
    Path(__file__).resolve().parents[3]
    / "ossie"
    / "examples"
    / "tpcds_semantic_model.yaml"
)


def test_error_report_is_failed() -> None:
    problem = Problem(severity="error", message="A definition was omitted.")

    report = format_export_report(
        input="INPUT",
        output="OUTPUT",
        project=None,
        problems=[problem],
        verbosity=0,
    )

    assert report == snapshot("""\
Failed.
Could not convert INPUT.
Encountered 1 problem: 1 error.
  (Run with -v to see a grouped summary.)""")


def test_tpcds(tmp_path: Path) -> None:
    input_file = TPCDS
    i = str(input_file)
    output_dir = tmp_path / "hex"
    o = str(output_dir)
    dialect = "snowflake"

    code = main(["export", "-i", i, "-o", o, "--dialect", dialect])

    assert code == 0
    output_paths = sorted(
        str(p.relative_to(tmp_path)) for p in output_dir.rglob("*.yml")
    )
    assert output_paths == snapshot(
        [
            "hex/tpcds_retail_model/customer.yml",
            "hex/tpcds_retail_model/date_dim.yml",
            "hex/tpcds_retail_model/item.yml",
            "hex/tpcds_retail_model/store.yml",
            "hex/tpcds_retail_model/store_sales.yml",
        ]
    )


def test_missing_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Should write to the current working directory"""
    monkeypatch.chdir(tmp_path)

    code = main(["export", "-i", str(TPCDS)])

    assert code == 0
    output_paths = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*.yml"))
    assert output_paths == snapshot(
        [
            "tpcds_retail_model/customer.yml",
            "tpcds_retail_model/date_dim.yml",
            "tpcds_retail_model/item.yml",
            "tpcds_retail_model/store.yml",
            "tpcds_retail_model/store_sales.yml",
        ]
    )


def test_default_dialect(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """Should use ANSI SQL without reporting a fallback."""
    input_file = TPCDS
    i = str(input_file)
    output_dir = tmp_path / "hex_out"
    o = str(output_dir)

    code = main(["export", "-i", i, "-o", o])

    assert code == 0
    message = (
        capsys.readouterr()
        .err.replace(str(output_dir), "OUTPUT")
        .replace(str(input_file), "INPUT")
    )
    assert message == snapshot("""\
Success!
Converted INPUT -> OUTPUT/tpcds_retail_model/.
Encountered 52 problems: 52 warnings.
  (Run with -v to see a grouped summary.)
""")


def test_verbose_problem_summary(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    output_dir = tmp_path / "hex_out"

    code = main(["export", "-v", "-i", str(TPCDS), "-o", str(output_dir)])

    assert code == 0
    message = (
        capsys.readouterr()
        .err.replace(str(output_dir), "OUTPUT")
        .replace(str(TPCDS), "INPUT")
    )
    assert message == snapshot("""\
Success!
Converted INPUT -> OUTPUT/tpcds_retail_model/.
Encountered 52 problems: 52 warnings.

Warnings (52)
  43× `ai_context` — AI context is not preserved in Hex and was dropped.
   3× `Field.is_time` — Temporal role markers are not supported in Hex and were dropped.
   2× `Field.datatype` — A datatype is required in Hex; a default was used.
   1× `Dataset.primary_key` — Composite primary keys are not supported in Hex and were dropped.
   1× `Dataset.unique_keys` — Composite unique keys are not supported in Hex and were dropped.
   1× `description` — Project descriptions are not supported in Hex and were dropped.
   1× `nonportable_extensions` — Custom extensions are not preserved in Hex and were dropped.
""")


def test_double_verbose_includes_phase_and_cause(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    output_dir = tmp_path / "hex_out"

    code = main(["export", "-vv", "-i", str(TPCDS), "-o", str(output_dir)])

    assert code == 0
    message = capsys.readouterr().err
    assert "[load] `Field.datatype`" in message
    assert (
        "Cause: datasets > date_dim > fields > d_quarter_name > datatype"
    ) in message
    assert "[convert] `ai_context`" in message


def test_missing_input_file(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    missing = tmp_path / "missing.yml"
    output_dir = tmp_path / "hex_out"

    code = main(["export", "-i", str(missing), "-o", str(output_dir)])

    assert code == 1
    assert not output_dir.exists()
    message = (
        capsys.readouterr()
        .err.replace(str(output_dir.resolve()), "OUTPUT")
        .replace(str(missing.resolve()), "INPUT")
    )
    assert message == snapshot("""\
Failure!
Could not convert INPUT.
Encountered 1 problem: 1 fatal.

Fatal errors (1)
  [load] File does not exist: `INPUT`
""")


def test_output_file_reports_error(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, minimal_ossie_input: Path
) -> None:
    output = tmp_path / "out"
    output.write_text("existing file", encoding="utf-8")

    code = main(["export", "-v", "-i", str(minimal_ossie_input), "-o", str(output)])

    assert code == 1
    message = capsys.readouterr().err
    destination = output / "foo"
    message = message.replace(str(destination), "OUTPUT/foo")
    message = message.replace(str(minimal_ossie_input), "INPUT")
    # OS error text and paths vary across platforms.
    message = re.sub(
        r"(Failed to create project directory: )[^\n]*", r"\1OS_ERROR", message
    )
    assert message == snapshot("""\
Failed.
Converted INPUT -> OUTPUT/foo/.
Encountered 1 problem: 1 error.

Errors (1)
  1× Failed to create project directory: OS_ERROR
""")
    assert output.read_text(encoding="utf-8") == "existing file"


def test_freeform_dialect(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, minimal_ossie_input: Path
) -> None:
    """Should accept a freeform dialect and use a fallback for the Hex dialect."""
    input_file = minimal_ossie_input
    i = str(input_file)
    output_dir = tmp_path / "hex_out"
    o = str(output_dir)
    dialect = "UNKNOWN_DIALECT"

    code = main(
        [
            "export",
            "-vv",
            "-i",
            i,
            "-o",
            o,
            "--dialect",
            dialect,
        ]
    )

    assert code == 0
    assert (output_dir / "foo" / "bar.yml").is_file()
    message = (
        capsys.readouterr()
        .err.replace(str(output_dir), "OUTPUT")
        .replace(str(input_file), "INPUT")
    )
    assert message == snapshot("""\
Success!
Converted INPUT -> OUTPUT/foo/.
Encountered 2 problems: 1 warning, 1 info.

Warnings (1)
  [convert] The given Ossie dialect does not map to a Hex dialect; using DuckDB as SQL dialect for Hex semantic project

Info (1)
  [load] Unknown dialect: UNKNOWN_DIALECT.
""")


@pytest.mark.parametrize("case", ["missing", "duplicate", "conflicting"])
def test_export_rejects_python_relationship_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    source = Path(__file__).resolve().parents[3] / "ossie/examples/renamed_fields.yaml"
    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    relationship = document["relationships"][0]
    relationship["from_dataset"] = relationship[
        "to" if case == "conflicting" else "from"
    ]
    if case == "missing":
        del relationship["from"]
    src = tmp_path / "shop.yaml"
    src.write_text(yaml.safe_dump(document), encoding="utf-8")

    out = tmp_path / "hex"
    assert main(["export", "-i", str(src), "-o", str(out), "-vv"]) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    key = "from" if case == "missing" else "from_dataset"
    assert f"relationships.0.{key}" in err.splitlines()
    assert not out.exists()

    src.write_bytes(source.read_bytes())
    assert main(["export", "-i", str(src), "-o", str(out)]) == 0
    orders = out / "renamed_fields" / "orders.yml"
    assert (
        yaml.safe_load(orders.read_text(encoding="utf-8"))["relations"][0]["target"]
        == "customers"
    )
