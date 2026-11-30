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

"""Synthetic archive contracts, not Desktop-generated fixtures or acceptance."""

import codecs
import copy
import json
import logging
import struct
import warnings
import zipfile
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest
import yaml

from ossie_microsoft import (
    ConversionError,
    convert_ossie_to_semantic_model,
    write_pbit_from_bim,
    write_pbit_template,
)
from ossie_microsoft import pbit as packaging
from ossie_microsoft._common import LOGGER, warn
from ossie_microsoft.cli import main
from ossie_microsoft.tom import TomUnavailableError


def _j16(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-16-le")


@pytest.fixture
def bim():
    model = json.loads(
        (Path(__file__).parent / "fixtures" / "sales_model.bim").read_text(encoding="utf-8")
    )
    model["name"] = "Sales \u20ac \U0001f600"
    return model


@pytest.fixture
def parts():
    return {
        "Version": "1.28".encode("utf-16-le"),
        "DataModelSchema": _j16({
            "name": "Blank", "compatibilityLevel": 1702,
            "model": {"culture": "en-US", "tables": []},
        }),
        "DiagramLayout": _j16({"version": "1.1.0", "diagrams": [{"nodes": []}]}),
        "Report/Layout": _j16({
            "sections": [{"name": "Blank", "visualContainers": [], "filters": "[]",
                          "config": '{"visibility": 0}'}],
            "config": '{"version": "5.70", "activeSectionIndex": 0}',
            "filters": "[]",
        }),
        "Settings": _j16({"Version": 1, "ReportSettings": {}}),
        "Metadata": _j16({
            "Version": 4, "AutoCreatedRelationships": [], "queryNameToKeyMapping": [],
        }),
        "Connections": b'{"Version":6,"RemoteArtifacts":[]}',
        "Report/StaticResources/SharedResources/BaseThemes/synthetic.json": b'{"name":"Test"}',
    }


def _shell(tmp_path, parts, *, extra_info=None):
    contents = dict(parts)
    if "[Content_Types].xml" not in contents:
        declarations = [
            f'<Override PartName={quoteattr("/" + name)} '
            f'ContentType="{("application/json" if name == "DataModelSchema" else "")}" />'
            for name in contents if not name.endswith("/")
        ]
        contents["[Content_Types].xml"] = (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            + "".join(declarations) + "</Types>"
        ).encode("utf-8")
    path = tmp_path / "shell.pbit"
    with zipfile.ZipFile(path, "w") as archive:
        archive.comment = b"Synthetic fixture, not a Desktop compatibility reference"
        for i, (name, data) in enumerate(contents.items()):
            info = zipfile.ZipInfo(name, date_time=(2024, 1, 2, 3, 4, 6))
            info.create_system = 0
            info.compress_type = zipfile.ZIP_DEFLATED if i % 2 else zipfile.ZIP_STORED
            info.extra = b"\xfe\xca\x00\x00"
            info.comment = b"part comment"
            archive.writestr(info, data)
            info.external_attr = 0
        if extra_info is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                archive.writestr(extra_info, b"")
    return path


def _read_model(path):
    with zipfile.ZipFile(path) as archive:
        return json.loads(archive.read("DataModelSchema").decode("utf-16-le").lstrip("\ufeff"))


@pytest.mark.parametrize("bom", [b"", codecs.BOM_UTF16_LE])
@pytest.mark.parametrize("as_file", [False, True])
def test_only_model_changes_preserving_shell_and_all_model_metadata(
    tmp_path, parts, bim, bom, as_file,
):
    parts["DataModelSchema"] = bom + parts["DataModelSchema"]
    parts["Report/"] = b""
    parts["Report/StaticResources/"] = b""
    template = _shell(tmp_path, parts)
    original_template = template.read_bytes()
    original_model = copy.deepcopy(bim)
    source = bim
    if as_file:
        source = tmp_path / "source.bim"
        source.write_text(json.dumps(bim), encoding="utf-8-sig")
    target = tmp_path / "nested" / "result.pbit"
    assert write_pbit_from_bim(source, target, template=template) == target
    assert bim == original_model
    assert template.read_bytes() == original_template
    assert _read_model(target) == bim
    with zipfile.ZipFile(template) as before, zipfile.ZipFile(target) as after:
        assert after.testzip() is None
        assert after.namelist() == before.namelist()
        assert after.comment == before.comment
        assert after.read("DataModelSchema").startswith(codecs.BOM_UTF16_LE) == bool(bom)
        assert "Sales \u20ac \U0001f600" in after.read("DataModelSchema").decode("utf-16-le")
        for info in before.infolist():
            saved = after.getinfo(info.filename)
            for attribute in ("date_time", "compress_type", "create_system", "external_attr",
                              "internal_attr", "comment", "extra"):
                assert getattr(saved, attribute) == getattr(info, attribute)
            if info.filename != "DataModelSchema":
                assert before.read(info) == after.read(saved)


@pytest.mark.parametrize("part,payload,message", [
    ("Report/Layout", {"sections": [{"visualContainers": [{}]}]}, "without visuals"),
    ("Report/Layout", {"sections": [], "filters": '[{"expression": {}}]'}, "bindings"),
    ("Report/Layout", {"sections": [{"filters": [{"expression": {}}]}]}, "bindings"),
    ("Report/Layout", {"sections": [], "config": '{"bookmarks": [{}]}'}, "bindings"),
    ("Report/Layout", {"sections": [], "config": '{"objects":{"x":{"Entity":"Old"}}}'}, "bindings"),
    ("Report/Layout", {"sections": [], "config": '{"objects":{"x":"{\\"Measure\\":1}"}}'},
     "bindings"),
    ("Report/Layout", {"sections": [], "config": '{"objects":{"x":["{\\"Column\\":1}"]}}'},
     "bindings"),
    ("Report/Layout", {"sections": [], "config": '{"objects":{"x":"{"}}'}, "embedded JSON"),
    ("Report/Layout", {"sections": [], "config": '{"unknown": 1}'}, "unsupported properties"),
    ("Report/Layout", {"sections": [], "config": "[]"}, "JSON object"),
    ("Report/Layout", {"sections": [{"config": "[]"}]}, "JSON object"),
    ("Report/Layout", {"sections": [{"config": '{"unknown": 1}'}]}, "unsupported properties"),
    ("Report/Layout", {"sections": None}, "blank pages"),
    ("Report/Layout", {"sections": [None]}, "page must"),
    ("Report/Layout", {"sections": [], "newBindingFormat": {}}, "unsupported properties"),
    ("Report/Layout", b"\x00", "UTF-16LE"),
    ("Report/Layout", b"{bad", "invalid JSON"),
    ("Report/Layout", [], "JSON object"),
    ("Connections", {"Version": 6, "RemoteArtifacts": [{}]}, "no connections"),
    ("Connections", {"Version": 6, "Connections": [{}]}, "no connections"),
    ("Connections", {"Version": 6, "UnknownConnection": {}}, "unsupported properties"),
    ("Connections", {"Version": True}, "integer Version"),
    ("Connections", b"\xff", "Invalid PBIT template"),
    ("Metadata", {"Version": 4, "queryNameToKeyMapping": [{}]}, "model bindings"),
    ("Metadata", {"Version": 4, "AutoCreatedRelationships": [{}]}, "model bindings"),
    ("Metadata", {"Version": 0}, "integer Version"),
    ("Settings", {"Version": 1, "ReportSettings": {"Entity": "Old"}}, "bindings"),
    ("Settings", {}, "integer Version"),
    ("DiagramLayout", {"diagrams": [{"nodes": [{"nodeIndex": "Old"}]}]}, "no table nodes"),
    ("DiagramLayout", {"diagrams": {}}, "must be an array"),
    ("DiagramLayout", {"diagrams": [None]}, "diagram must"),
    ("DiagramLayout", {"diagrams": [], "unknown": 1}, "unsupported properties"),
    ("DataModelSchema", {"name": "bad", "compatibilityLevel": 1702}, "model object"),
    ("Version", "invalid".encode("utf-16-le"), "dotted numeric"),
    ("Version", b"\x00", "UTF-16LE"),
])
def test_invalid_or_bound_shell_is_rejected_without_replacing_output(
    tmp_path, parts, bim, part, payload, message,
):
    parts[part] = payload if isinstance(payload, bytes) else (
        json.dumps(payload).encode("utf-8") if part == "Connections" else _j16(payload)
    )
    target = tmp_path / "result.pbit"
    target.write_bytes(b"existing output")
    with pytest.raises(ConversionError, match=message):
        write_pbit_from_bim(bim, target, template=_shell(tmp_path, parts))
    assert target.read_bytes() == b"existing output"
    assert not list(tmp_path.glob(".result.pbit.*.tmp"))


@pytest.mark.parametrize("name", [
    "DataModel", "DataMashup", "SecurityBindings", "Report/LinguisticSchema",
    "Report/Definition/report.json", "../outside", "/absolute", "C:/file",
    "Report\\StaticResources\\file", "Report/StaticResources/../file",
    "Report/StaticResources/./file", "Report/StaticResources//file",
])
def test_unsupported_parts_and_unsafe_names(tmp_path, parts, bim, name):
    parts[name] = b""
    with pytest.raises(ConversionError, match="Unsupported template part|unsafe"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=_shell(tmp_path, parts))


@pytest.mark.parametrize("name", ["Version", "version"])
def test_duplicate_names(tmp_path, parts, bim, name):
    template = _shell(tmp_path, parts, extra_info=name)
    with pytest.raises(ConversionError, match="duplicate"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=template)


@pytest.mark.parametrize("kind", ["symlink", "compression", "nul"])
def test_invalid_zip_metadata(tmp_path, parts, bim, kind):
    info = zipfile.ZipInfo("Report/StaticResources/extra")
    if kind == "symlink":
        info.create_system = 3
        info.external_attr = 0o120777 << 16
    elif kind == "compression":
        info.compress_type = zipfile.ZIP_BZIP2
    template = _shell(tmp_path, parts, extra_info=info)
    if kind == "nul":
        template.write_bytes(template.read_bytes().replace(
            b"Report/StaticResources/extra", b"Report/StaticResources/\x00xtra",
        ))
    with pytest.raises(ConversionError, match="unsafe|compression"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=template)


@pytest.mark.parametrize("part", sorted(packaging._PARTS))
def test_missing_required_parts(tmp_path, parts, bim, part):
    template = _shell(tmp_path, parts)
    with zipfile.ZipFile(template) as archive:
        contents = {name: archive.read(name) for name in archive.namelist() if name != part}
    with zipfile.ZipFile(template, "w") as archive:
        for name, data in contents.items():
            archive.writestr(name, data)
    with pytest.raises(ConversionError, match="missing required"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=template)


@pytest.mark.parametrize("xml,message", [
    (b"<", "Invalid PBIT template"),
    (b"<Types/>", "OPC Types"),
    (b"<!DOCTYPE Types><Types/>", "DTDs"),
    (b"<!ENTITY unsafe 'x'><Types/>", "DTDs"),
    (b"<Unknown/>", "OPC Types"),
])
def test_bad_manifest(tmp_path, parts, bim, xml, message):
    parts["[Content_Types].xml"] = xml
    with pytest.raises(ConversionError, match=message):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=_shell(tmp_path, parts))


@pytest.mark.parametrize("declarations,message", [
    ("", "no declaration"),
    ('<Override PartName="Version" ContentType=""/>', "invalid or duplicate Override"),
    ('<Override PartName="/Missing" ContentType=""/>', "invalid or duplicate Override"),
    ('<Override PartName="/Version"/><Override PartName="/Version"/>', "duplicate Override"),
    ('<Default Extension=""/>', "invalid or duplicate Default"),
    ('<Default Extension="json"/><Default Extension="json"/>', "duplicate Default"),
    ("<Other/>", "unsupported declaration"),
])
def test_bad_manifest_declarations(tmp_path, parts, bim, declarations, message):
    parts["[Content_Types].xml"] = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        + declarations + "</Types>"
    ).encode()
    with pytest.raises(ConversionError, match=message):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=_shell(tmp_path, parts))


def test_wrong_model_content_type(tmp_path, parts, bim):
    template = _shell(tmp_path, parts)
    with zipfile.ZipFile(template) as archive:
        parts["[Content_Types].xml"] = archive.read("[Content_Types].xml").replace(
            b"application/json", b"text/plain",
        )
    with pytest.raises(ConversionError, match="declare application/json"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=_shell(tmp_path, parts))


def test_default_content_types_and_empty_report_layout(tmp_path, parts, bim):
    parts["Report/Layout"] = b""
    template = _shell(tmp_path, parts)
    with zipfile.ZipFile(template) as archive:
        manifest = archive.read("[Content_Types].xml").decode()
    resource = "Report/StaticResources/SharedResources/BaseThemes/synthetic.json"
    manifest = manifest.replace(
        f'<Override PartName="/{resource}" ContentType="" />',
        '<Default Extension="json" ContentType="application/json"/>',
    )
    parts["[Content_Types].xml"] = manifest.encode()
    parts["Settings"] = _j16({"Version": 1, "ReportSettings": {"syntheticFloat": 1.25}})
    path = write_pbit_from_bim(bim, tmp_path / "out.pbit", template=_shell(tmp_path, parts))
    assert _read_model(path) == bim


def test_encrypted_entry_is_refused_before_reading(tmp_path, parts, bim):
    template = _shell(tmp_path, parts)
    data = bytearray(template.read_bytes())
    header = data.index(b"PK\x01\x02")
    flags = struct.unpack_from("<H", data, header + 8)[0]
    struct.pack_into("<H", data, header + 8, flags | 1)
    template.write_bytes(data)
    with pytest.raises(ConversionError, match="encrypted"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=template)


@pytest.mark.parametrize("bad_model,message", [
    (None, "model object"), ([], "model object"), ({}, "model object"),
    ({"name": "", "model": {}}, "database name"),
    ({"name": "m", "model": {}, "compatibilityLevel": True}, "compatibilityLevel"),
    ({"name": "m", "model": {}, "compatibilityLevel": 1100}, "compatibilityLevel"),
    ({"name": "m", "model": {"tables": {}}, "compatibilityLevel": 1550}, "array"),
    ({"name": "m", "model": {"tables": [None]}, "compatibilityLevel": 1550}, "unique names"),
    ({"name": "m", "model": {"tables": [{"name": ""}]}, "compatibilityLevel": 1550}, "unique"),
    ({"name": "m", "model": {"tables": [{"name": "A"}, {"name": "a"}]},
      "compatibilityLevel": 1550}, "unique"),
])
def test_invalid_model_envelope(tmp_path, parts, bad_model, message):
    with pytest.raises(ConversionError, match=message):
        write_pbit_from_bim(bad_model, tmp_path / "out.pbit", template=_shell(tmp_path, parts))


@pytest.mark.parametrize("raw", [
    '{"model":{},"model":{}}', '{"value":NaN}', '{"value":Infinity}',
    '{"value":-Infinity}', '{"value":1e9999}', "[]", "{",
])
def test_bim_file_requires_strict_json(tmp_path, parts, raw):
    path = tmp_path / "model.bim"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ConversionError):
        write_pbit_from_bim(str(path), tmp_path / "out.pbit", template=_shell(tmp_path, parts))


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), object()])
def test_non_json_model_values(tmp_path, parts, bim, bad_value):
    bim["bad"] = bad_value
    with pytest.raises(ConversionError, match="finite JSON"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=_shell(tmp_path, parts))


def test_higher_model_compatibility_requires_newer_shell(tmp_path, parts, bim):
    bim["compatibilityLevel"] = 1703
    with pytest.raises(ConversionError, match="newer Desktop shell"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=_shell(tmp_path, parts))


@pytest.mark.parametrize("link", ["same", "symlink", "hardlink"])
def test_input_output_collisions_preserve_template(tmp_path, parts, bim, link):
    template = _shell(tmp_path, parts)
    output = template
    if link != "same":
        output = tmp_path / "out.pbit"
        if link == "symlink":
            output.symlink_to(template)
        else:
            output.hardlink_to(template)
    before = template.read_bytes()
    with pytest.raises(ConversionError, match="overwrite"):
        write_pbit_from_bim(bim, output, template=template)
    assert template.read_bytes() == before


@pytest.mark.parametrize("output_name,shell_name", [
    ("out.pbix", "shell.pbit"), ("out.pbit", "shell.pbix"),
])
def test_extensions_enforced(tmp_path, parts, bim, output_name, shell_name):
    template = _shell(tmp_path, parts).rename(tmp_path / shell_name)
    with pytest.raises(ConversionError, match="extension|Desktop-exported"):
        write_pbit_from_bim(bim, tmp_path / output_name, template=template)


@pytest.mark.parametrize("stage", ["write", "replace"])
def test_atomic_failures_preserve_existing_output_and_remove_temp(
    tmp_path, parts, bim, monkeypatch, stage,
):
    template = _shell(tmp_path, parts)
    target = tmp_path / "out.pbit"
    target.write_bytes(b"original")

    def fail(*args, **kwargs):
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr(
        packaging.shutil if stage == "write" else packaging.os,
        "copyfileobj" if stage == "write" else "replace", fail,
    )
    with pytest.raises(OSError, match="simulated"):
        write_pbit_from_bim(bim, target, template=template)
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".out.pbit.*.tmp"))


def test_crc_corruption_rejects_output(tmp_path, parts, bim):
    template = _shell(tmp_path, parts)
    with zipfile.ZipFile(template) as archive:
        info = archive.getinfo("Report/StaticResources/SharedResources/BaseThemes/synthetic.json")
    data = bytearray(template.read_bytes())
    offset = info.header_offset
    name_size, extra_size = struct.unpack_from("<HH", data, offset + 26)
    start = offset + 30 + name_size + extra_size
    data[start] ^= 0xFF
    template.write_bytes(data)
    target = tmp_path / "out.pbit"
    with pytest.raises(ConversionError, match="Invalid PBIT template"):
        write_pbit_from_bim(bim, target, template=template)
    assert not target.exists()
    assert not list(tmp_path.glob(".out.pbit.*.tmp"))


def test_archive_and_model_size_limits(tmp_path, parts, bim, monkeypatch):
    small = {"name": "m", "compatibilityLevel": 1550, "model": {}}
    template = _shell(tmp_path, parts)
    monkeypatch.setattr(packaging, "_MAX_BYTES", 256)
    with pytest.raises(ConversionError, match="Template exceeds"):
        write_pbit_from_bim(small, tmp_path / "out.pbit", template=template)
    with pytest.raises(ConversionError, match="DataModelSchema exceeds"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=template)


@pytest.fixture
def ossie():
    return {
        "version": "0.3.0.dev0", "name": "m",
        "datasets": [{"name": "T", "source": "dbo.t", "fields": [{
            "name": "C", "datatype": "String",
            "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "c"}]},
        }]}],
    }


def test_ossie_api_packages_the_exact_exporter_result(tmp_path, parts, ossie):
    source = {"workspaceId": "synthetic-workspace", "itemId": "synthetic-item"}
    expected = convert_ossie_to_semantic_model(ossie, source=source)
    path = write_pbit_template(
        ossie, tmp_path / "model.pbit", template=_shell(tmp_path, parts), source=source,
    )
    assert _read_model(path) == expected


def test_library_warning_filter_prevents_publication(tmp_path, parts, ossie):
    target = tmp_path / "out.pbit"
    template = _shell(tmp_path, parts)
    with warnings.catch_warnings(), pytest.raises(UserWarning):
        warnings.simplefilter("error", UserWarning)
        write_pbit_template(ossie, target, template=template)
    assert not target.exists()


def test_library_requires_tmsl_from_the_exporter(tmp_path, parts, ossie, monkeypatch):
    monkeypatch.setattr(packaging, "convert_ossie_to_semantic_model", lambda *a, **k: "TMDL")
    with pytest.raises(ConversionError, match="Expected TMSL"):
        write_pbit_template(ossie, tmp_path / "out.pbit", template=_shell(tmp_path, parts))


@pytest.mark.parametrize("strict,quiet", [
    (False, False), (False, True), (True, False), (True, True),
])
@pytest.mark.parametrize("flags_before", [True, False])
def test_cli_warning_contract_and_strict_publication(
    tmp_path, parts, ossie, capsys, strict, quiet, flags_before,
):
    source = tmp_path / "input.yaml"
    source.write_text(yaml.safe_dump(ossie), encoding="utf-8")
    target = tmp_path / "out.pbit"
    target.write_bytes(b"previous")
    flags = (["--strict"] if strict else []) + (["--quiet"] if quiet else [])
    args = ["export", "--pbit", "-i", str(source), "-o", str(target),
            "--template", str(_shell(tmp_path, parts))]
    handlers = list(LOGGER.handlers)
    assert main(flags + args if flags_before else args + flags) == int(strict)
    assert LOGGER.handlers == handlers
    captured = capsys.readouterr()
    if strict:
        assert target.read_bytes() == b"previous"
        assert not captured.out
    else:
        assert _read_model(target)["name"] == "m"
        assert "Desktop acceptance required" in captured.out
    assert bool(captured.err) is not quiet
    if not quiet:
        assert captured.err.count("placeholder ids") == 1
        assert "could not be converted faithfully" in captured.err


def test_cli_bim_input_has_no_semantic_rewrite(tmp_path, parts, bim, capsys):
    source = tmp_path / "input.bim"
    source.write_text(json.dumps(bim), encoding="utf-8")
    target = tmp_path / "out.pbit"
    assert main(["--strict", "export", "--pbit", "-i", str(source), "-o", str(target),
                 "--template", str(_shell(tmp_path, parts))]) == 0
    assert _read_model(target) == bim
    assert not capsys.readouterr().err


@pytest.mark.parametrize("flags,message", [
    (["--pbit"], "--template"),
    (["--pbit", "-o", "out.pbit"], "--template"),
    (["--pbit", "--template", "shell.pbit"], "-o"),
    (["--template", "shell.pbit"], "requires --pbit"),
])
def test_cli_required_options(tmp_path, capsys, flags, message):
    assert main(["export", "-i", str(tmp_path / "missing.yaml"), *flags]) == 1
    captured = capsys.readouterr()
    assert message in captured.err and "Traceback" not in captured.err
    assert not captured.out


def test_cli_formats_are_mutually_exclusive(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["export", "-i", "input.bim", "--pbip", "--pbit"])
    assert exc.value.code == 2
    assert "not allowed" in capsys.readouterr().err


def test_cli_refuses_to_overwrite_yaml_input(tmp_path, parts, ossie, capsys):
    source = tmp_path / "input.pbit"
    text = yaml.safe_dump(ossie)
    source.write_text(text, encoding="utf-8")
    assert main(["export", "--pbit", "-i", str(source), "-o", str(source),
                 "--template", str(_shell(tmp_path, parts))]) == 1
    assert source.read_text(encoding="utf-8") == text
    assert "overwrite" in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["missing", "corrupt", "output-dir"])
def test_cli_io_errors_are_diagnostic(tmp_path, parts, bim, capsys, failure):
    source = tmp_path / "input.bim"
    source.write_text(json.dumps(bim), encoding="utf-8")
    template = _shell(tmp_path, parts)
    if failure == "missing":
        source.unlink()
    elif failure == "corrupt":
        template.write_bytes(b"not a zip")
    target = tmp_path / "out.pbit"
    if failure == "output-dir":
        target.mkdir()
    assert main(["export", "--pbit", "-i", str(source), "-o", str(target),
                 "--template", str(template)]) == 1
    captured = capsys.readouterr()
    assert "Error:" in captured.err and "Traceback" not in captured.err
    assert not captured.out


@pytest.mark.parametrize("quiet", [True, False])
def test_pbip_shared_cli_counts_warnings(tmp_path, monkeypatch, capsys, quiet):
    source = tmp_path / "model.yaml"
    source.write_text("synthetic: true", encoding="utf-8")

    def writer(*args):
        warn("model", "synthetic loss")
        return tmp_path / "out" / "model.pbip"

    monkeypatch.setattr("ossie_microsoft.cli.write_pbip_project", writer)
    args = ["export", "--pbip", "--strict", "-i", str(source), "-o", str(tmp_path / "out")]
    assert main(args + (["--quiet"] if quiet else [])) == 1
    captured = capsys.readouterr()
    assert ("synthetic loss" in captured.err) is not quiet
    assert "Power BI project:" in captured.out


def test_pbip_missing_tom_is_reported_without_traceback(tmp_path, monkeypatch, capsys):
    source = tmp_path / "model.yaml"
    source.write_text("synthetic: true", encoding="utf-8")

    def unavailable(*args):
        raise TomUnavailableError("Install optional TOM dependencies")

    monkeypatch.setattr("ossie_microsoft.cli.write_pbip_project", unavailable)
    assert main(["export", "--pbip", "-i", str(source), "-o", str(tmp_path / "out")]) == 1
    assert "Install optional TOM dependencies" in capsys.readouterr().err


def test_no_experimental_format_warning_is_counted_as_semantic_loss(tmp_path, parts, bim, caplog):
    with caplog.at_level(logging.WARNING, logger="ossie_microsoft"):
        write_pbit_from_bim(bim, tmp_path / "out.pbit", template=_shell(tmp_path, parts))
    assert not caplog.records
