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

"""The `ossie-phoenixai` command."""

import re
from pathlib import Path

import pytest
from test_support.cli_encoding import TEXT, _model, _run, _write

from ossie_phoenixai.cli import main

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.rule("det.options", "desc.extensions-warned", "conv.warning-format")
def test_the_cli_writes_the_ddl_and_prints_warnings_to_stderr(tmp_path, capsys):
    output = tmp_path / "out" / "model.sql"
    status = main(
        [
            "-i", str(FIXTURES / "sales.yaml"), "-o", str(output),
            "--catalog", "cat", "--database", "base", "--view-database", "views",
        ]
    )  # fmt: skip
    assert status == 0
    text = output.read_text(encoding="utf-8")
    assert text.startswith("CREATE VIEW `cat`.`views`.`sales__events__src` AS\n")
    assert "CREATE SEMANTIC VIEW `cat`.`base`.`sales__orders` (" in text
    err = capsys.readouterr().err.splitlines()
    assert err[0] == (
        "[NONPORTABLE_EXTENSION_IGNORED] at nonportable_extensions: ignored (SNOWFLAKE); "
        "this converter does not read extensions"
    )
    assert all(re.match(r"\[[A-Z_]+\] at \S+: ", line) for line in err)


@pytest.mark.rule("conv.defaults", "source.query-needs-view-database")
def test_the_defaults_need_only_an_input_and_an_output(tmp_path, capsys):
    output = tmp_path / "model.sql"
    assert main(["-i", str(FIXTURES / "sales.yaml"), "-o", str(output)]) == 0
    text = output.read_text(encoding="utf-8")
    assert "CREATE SEMANTIC VIEW `default_catalog`.`ossie`.`sales__orders` (" in text
    # Without a view database, the dataset with a query source is left out.
    assert "sales__events" not in text
    assert "[SOURCE_UNSUPPORTED] at datasets[3].source:" in capsys.readouterr().err


@pytest.mark.rule("deps.invalid-document")
def test_an_invalid_model_fails_with_an_error(tmp_path, capsys):
    source = tmp_path / "bad.yaml"
    source.write_text("version: 0.3.0.dev0\nname: m\ndatasets: []\n", encoding="utf-8")
    assert main(["-i", str(source), "-o", str(tmp_path / "out.sql")]) == 1
    assert capsys.readouterr().err.startswith("error: the input is not a valid Ossie model:")
    assert not (tmp_path / "out.sql").exists()


@pytest.mark.rule("det.encoding")
def test_the_cli_reads_and_writes_utf8_under_any_locale(tmp_path):
    for encoding in ("utf-8", "utf-8-sig", "escaped"):
        source, output = tmp_path / f"{encoding}.yaml", tmp_path / f"{encoding}.sql"
        _write(source, _model(), encoding)
        _run("ossie_phoenixai.cli", "-i", source, "-o", output)
        data = output.read_bytes()
        assert not data.startswith(b"\xef\xbb\xbf")
        assert TEXT in data.decode("utf-8")


@pytest.mark.rule("conv.cli-errors")
def test_an_internal_error_is_reported_without_a_traceback(tmp_path, capsys, monkeypatch):
    def broken(*args, **kwargs):
        raise KeyError("boom")

    monkeypatch.setattr("ossie_phoenixai.cli.convert_ossie_to_phoenixai", broken)
    arguments = ["-i", str(FIXTURES / "sales.yaml"), "-o", str(tmp_path / "out.sql")]
    assert main(arguments) == 1
    err = capsys.readouterr().err
    assert err == (
        "error: internal error in the converter (KeyError: 'boom'); "
        "run with --debug for the traceback\n"
    )
    assert not (tmp_path / "out.sql").exists()
    with pytest.raises(KeyError, match="boom"):
        main([*arguments, "--debug"])
