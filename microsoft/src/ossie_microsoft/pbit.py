# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#x
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Experimental, offline PBIT packaging using a caller-supplied Desktop shell.

Only DataModelSchema is replaced. This bounded archive check is neither full TMSL
validation nor proof that Power BI Desktop will open or refresh the result.
"""

import codecs
import copy
import json
import math
import os
import re
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

from ._common import ConversionError
from .ossie_to_semantic_model import convert_ossie_to_semantic_model

_PARTS = frozenset({
    "[Content_Types].xml", "Version", "DataModelSchema", "DiagramLayout",
    "Report/Layout", "Settings", "Metadata", "Connections",
})
_MAX_BYTES = 256 * 1024 * 1024
_CONTENT_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_BINDINGS = frozenset({
    "filters", "filter", "query", "queries", "querymetadata", "queryref",
    "expression", "entity", "column", "measure", "hierarchy", "select", "from",
    "bookmarks", "visualcontainers", "datatransforms", "projections",
    "semanticquery", "datasources", "datasetreference", "datasetid", "modelid",
    "connectionstring", "connections", "remoteartifacts", "defaultbookmark",
    "explorationstate", "queryname", "queryid", "datasource", "datasourceid",
})


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConversionError(f"Duplicate JSON property: {key!r}")
        result[key] = value
    return result


def _nonfinite(value):
    raise ConversionError(f"Nonfinite JSON number: {value}")


def _float(value):
    number = float(value)
    if not math.isfinite(number):
        _nonfinite(value)
    return number


def _json(text: str, scope: str) -> dict:
    try:
        value = json.loads(
            text, object_pairs_hook=_pairs, parse_constant=_nonfinite, parse_float=_float,
        )
    except (ValueError, RecursionError) as exc:
        raise ConversionError(f"{scope}: invalid JSON ({exc})") from exc
    if not isinstance(value, dict):
        raise ConversionError(f"{scope}: expected a JSON object")
    return value


def _utf16(data: bytes, scope: str) -> str:
    try:
        return data.decode("utf-16-le").removeprefix("\ufeff")
    except UnicodeError as exc:
        raise ConversionError(f"{scope}: expected UTF-16LE") from exc


def _model(value: dict, scope: str) -> None:
    if not isinstance(value, dict) or not isinstance(value.get("model"), dict):
        raise ConversionError(f"{scope}: expected a TMSL database with a model object")
    if not isinstance(value.get("name"), str) or not value["name"].strip():
        raise ConversionError(f"{scope}: expected a nonempty database name")
    level = value.get("compatibilityLevel")
    if type(level) is not int or level < 1200:
        raise ConversionError(f"{scope}: expected an integer compatibilityLevel >= 1200")
    tables = value["model"].get("tables", [])
    if not isinstance(tables, list):
        raise ConversionError(f"{scope}: model.tables must be an array")
    names = set()
    for table in tables:
        name = table.get("name") if isinstance(table, dict) else None
        if not isinstance(name, str) or not name.strip() or name.casefold() in names:
            raise ConversionError(f"{scope}: tables need nonempty, unique names")
        names.add(name.casefold())


def _check_paths(target: Path, *inputs: Path) -> None:
    if target.suffix.lower() != ".pbit":
        raise ConversionError("PBIT output must have a .pbit extension")
    for source in inputs:
        if target.resolve() == source.resolve() or (
            target.exists() and source.exists() and target.samefile(source)
        ):
            raise ConversionError("PBIT output must not overwrite an input or template")


def _empty(value) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _no_bindings(value, scope: str) -> None:
    value = _embedded(value, scope)
    if isinstance(value, dict):
        for key, child in value.items():
            child = _embedded(child, f"{scope}.{key}")
            if key.casefold() in _BINDINGS and not _empty(child):
                raise ConversionError(f"{scope}.{key}: shell must have no model/report bindings")
            _no_bindings(child, f"{scope}.{key}")
    elif isinstance(value, list):
        for child in value:
            _no_bindings(child, scope)


def _embedded(value, scope: str):
    # Layout stores filters/configuration as JSON strings inside JSON.
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(
                value, object_pairs_hook=_pairs, parse_constant=_nonfinite, parse_float=_float,
            )
        except (ValueError, RecursionError) as exc:
            raise ConversionError(f"{scope}: invalid embedded JSON") from exc
    return value


def _known_keys(value: dict, allowed: set[str], scope: str) -> None:
    unknown = value.keys() - allowed
    if unknown:
        raise ConversionError(f"{scope}: unsupported properties {sorted(unknown)}")


def _blank_report(data: bytes) -> None:
    if not data:
        return
    layout = _json(_utf16(data, "Report/Layout"), "Report/Layout")
    _known_keys(
        layout, {"id", "reportId", "resourcePackages", "sections", "config",
                 "layoutOptimization", "filters"}, "Report/Layout",
    )
    sections = layout.get("sections")
    if not isinstance(sections, list):
        raise ConversionError("Report/Layout.sections must be an array of blank pages")
    for page in sections:
        if not isinstance(page, dict):
            raise ConversionError("Report/Layout: each page must be an object")
        _known_keys(
            page, {"id", "name", "displayName", "ordinal", "visualContainers", "filters",
                   "config", "displayOption", "width", "height"}, "Report/Layout page",
        )
        if page.get("visualContainers", []) != []:
            raise ConversionError("Report/Layout: shell must have blank pages, without visuals")
        config = _embedded(page.get("config", {}), "Report/Layout page.config")
        if not isinstance(config, dict):
            raise ConversionError("Report/Layout page.config must be a JSON object")
        _known_keys(config, {"visibility", "objects"}, "Report/Layout page.config")
    config = _embedded(layout.get("config", {}), "Report/Layout.config")
    if not isinstance(config, dict):
        raise ConversionError("Report/Layout.config must be a JSON object")
    _known_keys(
        config, {"version", "themeCollection", "activeSectionIndex",
                 "defaultDrillFilterOtherVisuals", "linguisticSchemaSyncVersion",
                 "settings", "objects", "bookmarks"}, "Report/Layout.config",
    )
    _no_bindings(layout, "Report/Layout")


def _blank_metadata(archive: zipfile.ZipFile) -> None:
    connections = _json(archive.read("Connections").decode("utf-8-sig"), "Connections")
    _known_keys(connections, {"Version", "RemoteArtifacts", "Connections"}, "Connections")
    for key in ("RemoteArtifacts", "Connections"):
        if connections.get(key, []) != []:
            raise ConversionError(f"Connections.{key}: shell must have no connections")

    metadata = _json(_utf16(archive.read("Metadata"), "Metadata"), "Metadata")
    _known_keys(
        metadata, {"Version", "CreatedFrom", "CreatedFromRelease", "AutoCreatedRelationships",
                   "queryNameToKeyMapping"}, "Metadata",
    )
    for key in ("AutoCreatedRelationships", "queryNameToKeyMapping"):
        if metadata.get(key, []) != []:
            raise ConversionError(f"Metadata.{key}: shell must have no model bindings")

    diagram = _json(_utf16(archive.read("DiagramLayout"), "DiagramLayout"), "DiagramLayout")
    _known_keys(diagram, {"version", "diagrams", "selectedDiagram"}, "DiagramLayout")
    if not isinstance(diagram.get("diagrams"), list):
        raise ConversionError("DiagramLayout.diagrams must be an array")
    for item in diagram["diagrams"]:
        if not isinstance(item, dict):
            raise ConversionError("DiagramLayout: each diagram must be an object")
        _known_keys(
            item, {"name", "ordinal", "scrollPosition", "zoomValue", "nodes", "isDefault",
                   "isAllTables", "pinKeyFieldsToTop", "showExtraHeaderInfo",
                   "hideKeyFieldsWhenCollapsed", "tablesLocked"}, "DiagramLayout diagram",
        )
        if item.get("nodes", []) != []:
            raise ConversionError("DiagramLayout: shell must have no table nodes")

    settings = _json(_utf16(archive.read("Settings"), "Settings"), "Settings")
    _known_keys(
        settings, {"Version", "ReportSettings", "QueriesSettings", "QuerySettings", "QnaSettings"},
        "Settings",
    )
    _no_bindings(settings, "Settings")
    for scope, value in (
        ("Connections", connections), ("Metadata", metadata), ("Settings", settings),
    ):
        if type(value.get("Version")) is not int or value["Version"] < 1:
            raise ConversionError(f"{scope}: expected a positive integer Version")


def _manifest(archive: zipfile.ZipFile, names: set[str]) -> None:
    text = archive.read("[Content_Types].xml").decode("utf-8-sig")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ConversionError("[Content_Types].xml: DTDs/entities are unsupported")
    root = ET.fromstring(text)
    if root.tag != f"{_CONTENT_NS}Types":
        raise ConversionError("[Content_Types].xml: expected an OPC Types element")
    overrides, defaults = {}, {}
    for child in root:
        if child.tag == f"{_CONTENT_NS}Override":
            key = child.get("PartName", "")
            if not key.startswith("/") or key[1:] not in names or key in overrides:
                raise ConversionError("[Content_Types].xml: invalid or duplicate Override")
            overrides[key] = child.get("ContentType")
        elif child.tag == f"{_CONTENT_NS}Default":
            key = child.get("Extension", "")
            if not key or key in defaults:
                raise ConversionError("[Content_Types].xml: invalid or duplicate Default")
            defaults[key] = child.get("ContentType")
        else:
            raise ConversionError("[Content_Types].xml: unsupported declaration")
    for name in names - {"[Content_Types].xml"}:
        content_type = overrides.get(f"/{name}", defaults.get(Path(name).suffix.lstrip(".")))
        if content_type is None:
            raise ConversionError(f"[Content_Types].xml: no declaration for {name}")
    if overrides.get("/DataModelSchema") != "application/json":
        raise ConversionError("[Content_Types].xml: DataModelSchema must declare application/json")


def _shell(archive: zipfile.ZipFile, bim: dict) -> bytes:
    names = set()
    total = 0
    for info in archive.infolist():
        name = info.filename
        parts = name.rstrip("/").split("/")
        if (
            not name or "\\" in name or ":" in name or "\x00" in name
            or any(part in {"", ".", ".."} for part in parts)
            or name.casefold() in names or info.orig_filename != name
            or stat.S_ISLNK(info.external_attr >> 16)
        ):
            raise ConversionError(f"Template has an unsafe or duplicate ZIP entry: {name!r}")
        names.add(name.casefold())
        if info.flag_bits & 1 or info.compress_type not in {
            zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED,
        }:
            raise ConversionError(f"Template has encrypted/unsupported compression: {name}")
        total += info.file_size
        if total > _MAX_BYTES:
            raise ConversionError("Template exceeds the 256 MiB uncompressed size limit")
        resource = name.startswith("Report/StaticResources/")
        directory = info.is_dir() and name in {"Report/", "Report/StaticResources/"}
        if name not in _PARTS and not resource and not directory:
            raise ConversionError(
                f"Unsupported template part: {name}; use a clean blank-report shell"
            )
    files = {info.filename for info in archive.infolist() if not info.is_dir()}
    if missing := _PARTS - files:
        raise ConversionError(f"Template is missing required parts: {sorted(missing)}")
    _manifest(archive, files)
    version = _utf16(archive.read("Version"), "Version")
    if not re.fullmatch(r"\d+(?:\.\d+)+", version):
        raise ConversionError("Version: expected a dotted numeric UTF-16LE version")
    original = archive.read("DataModelSchema")
    shell_model = _json(_utf16(original, "DataModelSchema"), "DataModelSchema")
    _model(shell_model, "Template DataModelSchema")
    if bim["compatibilityLevel"] > shell_model["compatibilityLevel"]:
        raise ConversionError(
            "Model compatibilityLevel exceeds the shell; export a newer Desktop shell"
        )
    _blank_report(archive.read("Report/Layout"))
    _blank_metadata(archive)
    return codecs.BOM_UTF16_LE if original.startswith(codecs.BOM_UTF16_LE) else b""


def write_pbit_from_bim(
    bim: dict | str | Path, target: str | Path, *, template: str | Path,
) -> Path:
    """Package a TMSL database mapping or UTF-8 BIM file in a blank Desktop shell.

    Preserve every other part's uncompressed bytes and ZIP metadata. Output is
    replaced atomically only after all checks and copying succeed. The shell
    must be a .pbit (not a renamed PBIX) with no visuals, filters, connections,
    query mappings, diagram nodes, or unsupported parts. See README for limits.
    """
    target, template = Path(target), Path(template)
    inputs = [template]
    if isinstance(bim, (str, Path)):
        inputs.append(Path(bim))
    _check_paths(target, *inputs)
    if template.suffix.lower() != ".pbit":
        raise ConversionError("Template must be a Desktop-exported .pbit file")
    if isinstance(bim, (str, Path)):
        bim = _json(Path(bim).read_text(encoding="utf-8-sig"), "BIM input")
    _model(bim, "BIM input")
    try:
        payload = json.dumps(bim, ensure_ascii=False, allow_nan=False).encode("utf-16-le")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ConversionError(f"BIM input is not finite JSON: {exc}") from exc
    if len(payload) > _MAX_BYTES:
        raise ConversionError("DataModelSchema exceeds the 256 MiB size limit")

    temporary = None
    try:
        with zipfile.ZipFile(template) as source:
            payload = _shell(source, bim) + payload
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False,
            ) as handle:
                temporary = Path(handle.name)
            with zipfile.ZipFile(temporary, "w") as output:
                output.comment = source.comment
                for info in source.infolist():
                    cloned = copy.copy(info)
                    if info.filename == "DataModelSchema":
                        output.writestr(cloned, payload)
                    else:
                        with source.open(info) as reader, output.open(cloned, "w") as writer:
                            shutil.copyfileobj(reader, writer, length=1024 * 1024)
                    # zipfile supplies Unix permissions when external_attr is zero.
                    cloned.external_attr = info.external_attr
        os.replace(temporary, target)
        return target
    except (
        zipfile.BadZipFile, ET.ParseError, UnicodeError, RecursionError, EOFError, zlib.error,
    ) as exc:
        raise ConversionError(f"Invalid PBIT template: {exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_pbit_template(
    ossie_yaml: str | dict, target: str | Path, *, template: str | Path,
    source: dict | None = None,
) -> Path:
    """Convert Ossie and package it without repairing or changing the resulting BIM.

    Conversion warnings follow the usual package contract; callers can promote
    UserWarning to an error to prevent publication of a lossy conversion.
    """
    bim = convert_ossie_to_semantic_model(ossie_yaml, source=source)
    if not isinstance(bim, dict):
        raise ConversionError("Expected TMSL mapping from the Ossie exporter")
    return write_pbit_from_bim(bim, target, template=template)
