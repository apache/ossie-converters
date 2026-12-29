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

"""CLI output naming (no silent overwrites) and to-tds username handling."""
import re
import xml.etree.ElementTree as ET

import pytest
import yaml

from ossie_tableau import cli
from ossie_tableau.convert import convert_datasource

from .test_units import BASE, ds

pytestmark = pytest.mark.unit


def _twb(path, *names):
    body = "".join(ET.tostring(ds(BASE), encoding="unicode").replace("<datasource ", f"<datasource caption='{n}' ", 1) for n in names)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"<workbook><datasources>{body}</datasources></workbook>")


def _yamls(d):
    return sorted(p.name for p in d.glob("*.ossie.yaml"))


def test_same_named_files_in_different_dirs_do_not_overwrite(tmp_path, capsys):
    _twb(tmp_path / "in" / "dirA" / "sales.twb", "S")
    _twb(tmp_path / "in" / "dirB" / "sales.twb", "S")
    assert cli.main(["convert", str(tmp_path / "in"), "-o", str(tmp_path / "o")]) == 0
    assert len(_yamls(tmp_path / "o")) == 2
    assert "WARN" in capsys.readouterr().out


def test_datasources_with_same_ident_get_distinct_files(tmp_path, capsys):
    _twb(tmp_path / "in" / "w.twb", "My DS", "My-DS")
    assert cli.main(["convert", str(tmp_path / "in"), "-o", str(tmp_path / "o")]) == 0
    assert len(_yamls(tmp_path / "o")) == 2
    assert "WARN" in capsys.readouterr().out


def test_rerun_gives_identical_filenames(tmp_path):
    _twb(tmp_path / "in" / "dirA" / "sales.twb", "S")
    _twb(tmp_path / "in" / "dirB" / "sales.twb", "S")
    cli.main(["convert", str(tmp_path / "in"), "-o", str(tmp_path / "o1")])
    cli.main(["convert", str(tmp_path / "in"), "-o", str(tmp_path / "o2")])
    assert _yamls(tmp_path / "o1") == _yamls(tmp_path / "o2")


def test_no_warning_without_collision(tmp_path, capsys):
    _twb(tmp_path / "in" / "a.twb", "S")
    _twb(tmp_path / "in" / "b.twb", "S")
    cli.main(["convert", str(tmp_path / "in"), "-o", str(tmp_path / "o")])
    assert "WARN" not in capsys.readouterr().out


@pytest.mark.parametrize("name,out", [
    ("my.model.ossie.yaml", "my.model.tds"),
    ("Sample Model.ossie.yaml", "Sample Model.tds"),
    ("plain.yaml", "plain.tds"),
    ("x.yml", "x.tds"),
])
def test_to_tds_output_name(tmp_path, name, out):
    from .test_remediation import _sf_ds
    y = tmp_path / name
    y.write_text(yaml.safe_dump(convert_datasource(_sf_ds()).document.model_dump(mode="json", exclude_none=True)))
    assert cli.main(["to-tds", str(y), "-o", str(tmp_path / "o")]) == 0
    assert (tmp_path / "o" / out).exists()


def test_integration_every_datasource_survives_to_tds(tmp_path):
    _twb(tmp_path / "in" / "dirA" / "sales.twb", "S", "T")
    _twb(tmp_path / "in" / "dirB" / "sales.twb", "S", "T")
    cli.main(["convert", str(tmp_path / "in"), "-o", str(tmp_path / "o")])
    ys = sorted((tmp_path / "o").glob("*.ossie.yaml"))
    assert len(ys) == 4
    for y in ys:
        assert cli.main(["to-tds", str(y), "-o", str(tmp_path / "t"), "--server", "a.b"]) == 0
    assert len(list((tmp_path / "t").glob("*.tds"))) == 4


def _saved(tmp_path, username):
    from .test_remediation import _sf_ds
    el = _sf_ds()
    if username:
        el.find("connection").set("username", username)
    y = tmp_path / "m.ossie.yaml"
    y.write_text(yaml.safe_dump(convert_datasource(el).document.model_dump(mode="json", exclude_none=True)))
    return y


def _user(tmp_path):
    xml = (tmp_path / "o" / "m.tds").read_text()
    return re.search(r"<connection [^>]*username='([^']*)'|<connection [^>]*username=\"([^\"]*)\"", xml)


def test_saved_username_written(tmp_path):
    cli.main(["to-tds", str(_saved(tmp_path, "alice")), "-o", str(tmp_path / "o")])
    m = _user(tmp_path)
    assert m and (m.group(1) or m.group(2)) == "alice"


def test_username_flag_overrides(tmp_path):
    cli.main(["to-tds", str(_saved(tmp_path, "alice")), "-o", str(tmp_path / "o"), "--username", "bob"])
    m = _user(tmp_path)
    assert m and (m.group(1) or m.group(2)) == "bob"


def test_no_saved_username_is_empty(tmp_path):
    cli.main(["to-tds", str(_saved(tmp_path, "")), "-o", str(tmp_path / "o")])
    m = _user(tmp_path)
    assert m is None or (m.group(1) or m.group(2) or "") == ""


@pytest.mark.parametrize("content, detail", [
    (b"name: [", "YAML"),
    (b"\xff", "utf-8"),
    (b"", "model"),
    (b"[]", "model"),
    (b"version: 0.3.0.dev0\nname: sales\ndatasets: invalid", "datasets"),
])
def test_invalid_ossie_input_does_not_create_output(tmp_path, capsys, content, detail):
    path = tmp_path / "model.yaml"
    path.write_bytes(content)
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        cli.main(["to-tds", str(path), "-o", str(out)])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert str(path) in error and detail in error
    assert "Traceback" not in error
    assert not out.exists()


def test_invalid_relationship_reports_location_and_preserves_outputs(tmp_path, capsys):
    path = _saved(tmp_path, "alice")
    model = yaml.safe_load(path.read_text())
    model["relationships"] = [{"name": "r", "from": "a", "to": "b", "from_columns": "id", "to_columns": ["id"]}]
    path.write_text(yaml.safe_dump(model))
    out = tmp_path / "out"
    out.mkdir()
    for name in ("m.tds", "m.tds.loss.json"):
        (out / name).write_text("saved")
    with pytest.raises(SystemExit) as exc:
        cli.main(["to-tds", str(path), "-o", str(out)])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert str(path) in error and "relationships.0.from_columns" in error
    assert "Traceback" not in error
    assert {f.name: f.read_text() for f in out.iterdir()} == {"m.tds": "saved", "m.tds.loss.json": "saved"}


def test_missing_ossie_input_reports_file_error(tmp_path, capsys):
    path = tmp_path / "missing.yaml"
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        cli.main(["to-tds", str(path), "-o", str(out)])
    assert exc.value.code == 2
    assert str(path) in capsys.readouterr().err
    assert not out.exists()
