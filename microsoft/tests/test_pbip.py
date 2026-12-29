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

import copy
import json
from pathlib import Path

import pytest
import yaml

from ossie_microsoft._common import ConversionError
from ossie_microsoft.cli import main
from ossie_microsoft.pbip import import_powerbi_project, resolve_definition_dir, tmdl_documents
from ossie_microsoft.tom import TomUnavailableError


def _all_metrics(document):
    """Model-level and dataset-scoped metrics (a measure that reads only its own table is
    written as a metric of that dataset when translated)."""
    metrics = list(document.get("metrics") or [])
    for dataset in document.get("datasets") or []:
        metrics += dataset.get("metrics") or []
    return metrics


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(root: Path) -> Path:
    definition = root / "mini.SemanticModel" / "definition"
    _write(definition / "database.tmdl", "database mini\n\tcompatibilityLevel: 1567\n")
    _write(definition / "model.tmdl", "model Model\n\nref table Orders\n")
    _write(definition / "tables" / "Orders.tmdl", "table Orders\n")
    _write(definition / "cultures" / "en-US.tmdl", "cultureInfo en-US\n")
    _write(definition / "diagramLayout.json", "{}\n")
    _write(root / "mini.SemanticModel" / ".pbi" / "localSettings.json", "{}\n")
    report = root / "mini.Report"
    _write(
        report / "definition.pbir",
        json.dumps(
            {"datasetReference": {"byPath": {"path": "../mini.SemanticModel"}}}
        ),
    )
    _write(
        root / "mini.pbip",
        json.dumps({"artifacts": [{"report": {"path": "mini.Report"}}]}),
    )
    return root


def test_pbip_resolves_through_the_report_reference(tmp_path):
    root = _project(tmp_path)
    definition = resolve_definition_dir(root / "mini.pbip")
    assert definition == (root / "mini.SemanticModel" / "definition").resolve()


def test_semantic_model_directory_and_definition_directory_resolve(tmp_path):
    root = _project(tmp_path)
    model = root / "mini.SemanticModel"
    definition = model / "definition"
    assert resolve_definition_dir(model) == definition.resolve()
    assert resolve_definition_dir(definition) == definition.resolve()


def test_tmdl_documents_keep_refs_and_skip_non_tmdl(tmp_path):
    root = _project(tmp_path)
    documents = tmdl_documents(resolve_definition_dir(root / "mini.pbip"))
    assert [path for path, _text in documents] == [
        "database.tmdl",
        "model.tmdl",
        "cultures/en-US.tmdl",
        "tables/Orders.tmdl",
    ]
    model = dict(documents)["model.tmdl"]
    orders = dict(documents)["tables/Orders.tmdl"]
    assert "ref table Orders" in model
    # Table body stays in its own file; only the ref line mentions the table name.
    assert orders.strip() not in model.replace("ref table Orders", "")


def test_a_remote_pbip_is_rejected(tmp_path):
    report = tmp_path / "mini.Report"
    _write(
        report / "definition.pbir",
        json.dumps(
            {
                "datasetReference": {
                    "byConnection": {"connectionString": "semanticmodelid=abc"},
                },
            }
        ),
    )
    _write(
        tmp_path / "mini.pbip",
        json.dumps({"artifacts": [{"report": {"path": "mini.Report"}}]}),
    )
    with pytest.raises(ConversionError, match="byConnection"):
        resolve_definition_dir(tmp_path / "mini.pbip")


def test_a_hidden_table_file_is_loaded_and_a_hidden_directory_is_not(tmp_path):
    root = _project(tmp_path)
    definition = root / "mini.SemanticModel" / "definition"
    _write(definition / "tables" / ".Hidden.tmdl", "table '.Hidden'\n")
    _write(definition / ".pbi" / "local.tmdl", "table Local\n")
    paths = [path for path, _text in tmdl_documents(definition)]
    assert "tables/.Hidden.tmdl" in paths
    assert ".pbi/local.tmdl" not in paths


def test_a_json_array_pbip_is_rejected(tmp_path, capsys):
    pbip = tmp_path / "mini.pbip"
    pbip.write_text("[]\n", encoding="utf-8")
    assert main(["import", "-i", str(pbip)]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("Error:")
    assert "JSON object" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("file", "payload", "message"),
    [
        ("mini.pbip", "{", "PBIP JSON file"),
        ("mini.pbip", {}, "no report artifact"),
        ("mini.pbip", {"artifacts": 1}, "artifacts must be an array"),
        ("mini.pbip", {"artifacts": [None, {"report": {"path": 1}}]}, "no report artifact"),
        ("mini.Report/definition.pbir", "{", "is not JSON"),
        ("mini.Report/definition.pbir", [], "report JSON object"),
        ("mini.Report/definition.pbir", {"datasetReference": 1}, "datasetReference object"),
        (
            "mini.Report/definition.pbir",
            {"datasetReference": {"byPath": "../mini.SemanticModel"}},
            "byPath.path string",
        ),
        (
            "mini.Report/definition.pbir",
            {"datasetReference": {"byPath": {"path": ""}}},
            "no datasetReference.byPath",
        ),
        (
            "mini.Report/definition.pbir",
            {"datasetReference": {"byPath": {"path": "../Missing.SemanticModel"}}},
            "byPath does not contain",
        ),
    ],
)
def test_invalid_project_metadata_is_a_cli_error(tmp_path, capsys, file, payload, message):
    root = _project(tmp_path)
    _write(root / file, payload if isinstance(payload, str) else json.dumps(payload))

    assert main(["import", "-i", str(root / "mini.pbip")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Error:")
    assert message in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("missing", ["mini.pbip", "mini.Report/definition.pbir"])
def test_missing_project_inputs_are_cli_errors(tmp_path, capsys, missing):
    root = _project(tmp_path)
    (root / missing).unlink()

    assert main(["import", "--strict", "-i", str(root / "mini.pbip")]) == 1
    assert capsys.readouterr().err.startswith("Error:")


def test_cli_single_tmdl_surfaces_tom_failures(tmp_path, monkeypatch, capsys):
    tmdl = tmp_path / "model.tmdl"
    tmdl.write_text("model Model\n", encoding="utf-8")

    def raise_unavailable(_document, *, assembly_dir=None):
        raise TomUnavailableError("TOM assemblies are unavailable")

    monkeypatch.setattr("ossie_microsoft.tom.deserialize_tmdl", raise_unavailable)
    assert main(["import", "-i", str(tmdl)]) == 1
    unavailable = capsys.readouterr()
    assert unavailable.err.startswith("Error:")
    assert "TOM assemblies are unavailable" in unavailable.err
    assert "Traceback" not in unavailable.err

    class DotNetStyleError(Exception):
        def __init__(self):
            self.Message = "Invalid TMDL near line 3"

    def raise_dotnet(_document, *, assembly_dir=None):
        raise DotNetStyleError()

    monkeypatch.setattr("ossie_microsoft.tom.deserialize_tmdl", raise_dotnet)
    assert main(["import", "-i", str(tmdl)]) == 1
    invalid = capsys.readouterr()
    assert invalid.err.startswith("Error: Invalid TMDL near line 3")
    assert "Traceback" not in invalid.err


def test_a_directory_without_a_semantic_model_is_rejected(tmp_path):
    with pytest.raises(ConversionError, match="database.tmdl"):
        resolve_definition_dir(tmp_path)


def test_import_powerbi_project_hands_documents_to_tom_then_ossie(tmp_path, monkeypatch):
    root = _project(tmp_path)
    seen = {}

    def fake_deserialize(documents, *, assembly_dir=None):
        seen["paths"] = [path for path, _text in documents]
        return {"name": "mini", "model": {"tables": []}}

    def fake_convert(semantic_model, *, translate_dax=False):
        seen["model_name"] = semantic_model["name"]
        assert translate_dax is False
        return "version: 0.3.0.dev0\nname: mini\n"

    monkeypatch.setattr(
        "ossie_microsoft.pbip.deserialize_tmdl_documents", fake_deserialize
    )
    monkeypatch.setattr(
        "ossie_microsoft.pbip.convert_semantic_model_to_ossie", fake_convert
    )

    assert import_powerbi_project(root / "mini.pbip") == "version: 0.3.0.dev0\nname: mini\n"
    assert seen["paths"][0:2] == ["database.tmdl", "model.tmdl"]
    assert seen["model_name"] == "mini"


def test_cli_import_pbip_surfaces_tom_unavailable_without_traceback(
    tmp_path, monkeypatch, capsys
):
    root = _project(tmp_path)
    pbip = root / "mini.pbip"

    def raise_tom_unavailable(_documents, *, assembly_dir=None):
        raise TomUnavailableError("TOM assemblies are unavailable")

    monkeypatch.setattr(
        "ossie_microsoft.pbip.deserialize_tmdl_documents", raise_tom_unavailable
    )
    assert main(["import", "-i", str(pbip)]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("Error:")
    assert "TOM assemblies are unavailable" in captured.err
    assert captured.out == ""


def test_cli_import_pbip_surfaces_dotnet_message_without_traceback(
    tmp_path, monkeypatch, capsys
):
    root = _project(tmp_path)
    pbip = root / "mini.pbip"

    class DotNetStyleError(Exception):
        def __init__(self):
            self.Message = "Invalid TMDL near line 3"

    def raise_dotnet(_documents, *, assembly_dir=None):
        raise DotNetStyleError()

    monkeypatch.setattr(
        "ossie_microsoft.pbip.deserialize_tmdl_documents", raise_dotnet
    )
    assert main(["import", "-i", str(pbip)]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("Error: Invalid TMDL near line 3")
    assert captured.out == ""


def test_cli_import_dispatches_a_pbip(tmp_path, monkeypatch, capsys):
    pbip = tmp_path / "mini.pbip"
    pbip.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        "ossie_microsoft.cli.import_powerbi_project",
        lambda path, *, translate_dax=False: f"from:{Path(path).name}\n",
    )
    assert main(["import", "-i", str(pbip)]) == 0
    assert capsys.readouterr().out == "from:mini.pbip\n"


def test_cli_import_still_reads_model_bim_json(tmp_path, monkeypatch, capsys):
    bim = tmp_path / "model.bim"
    bim.write_text('{"name": "Sales"}\n', encoding="utf-8")

    def fake_convert(semantic_model, *, translate_dax=False):
        assert semantic_model == {"name": "Sales"}
        assert translate_dax is False
        return "name: Sales\n"

    monkeypatch.setattr(
        "ossie_microsoft.cli.convert_semantic_model_to_ossie", fake_convert
    )
    assert main(["import", "-i", str(bim)]) == 0
    assert capsys.readouterr().out == "name: Sales\n"


@pytest.mark.parametrize("translate_dax", [False, True])
@pytest.mark.parametrize("input_kind", ["pbip", "bim", "tmdl"])
def test_cli_import_translation_preserves_dax_and_adds_sql_only_when_requested(
    tmp_path, monkeypatch, capsys, bim, input_kind, translate_dax
):
    root = _project(tmp_path)
    if input_kind == "pbip":
        path = root / "mini.pbip"
        monkeypatch.setattr(
            "ossie_microsoft.pbip.deserialize_tmdl_documents", lambda documents: bim
        )
    elif input_kind == "bim":
        path = root / "model.bim"
        path.write_text(json.dumps(bim), encoding="utf-8")
    else:
        path = root / "model.tmdl"
        path.write_text("model Model\n", encoding="utf-8")
        monkeypatch.setattr("ossie_microsoft.tom.deserialize_tmdl", lambda document: bim)

    args = ["import", "-i", str(path)]
    if translate_dax:
        args.append("--translate-dax")
    assert main(args) == 0
    document = yaml.safe_load(capsys.readouterr().out)
    metric = next(item for item in _all_metrics(document) if item["name"] == "Total Sales")
    expression = metric["expression"]
    dialects = {
        item["dialect"]: item["expression"]
        for item in expression.get("nonportable_dialects", [])
    }
    expected = {"DAX": "SUM ( Sales[Amount] )"}
    if translate_dax:
        # Total Sales reads only its own table, so it is a metric of the Sales dataset.
        assert expression["sql"] == "SUM(Amount)"
    else:
        assert "sql" not in expression
    assert dialects == expected


def test_project_api_translates_measures_with_the_existing_converter(tmp_path, monkeypatch, bim):
    root = _project(tmp_path)
    monkeypatch.setattr(
        "ossie_microsoft.pbip.deserialize_tmdl_documents", lambda documents: bim
    )
    document = yaml.safe_load(import_powerbi_project(root / "mini.pbip", translate_dax=True))
    metric = next(item for item in _all_metrics(document) if item["name"] == "Total Sales")
    assert metric["expression"] == {
        "sql": "SUM(Amount)",
        "nonportable_dialects": [
            {"dialect": "DAX", "expression": "SUM ( Sales[Amount] )"},
        ],
    }


# --- follow-ups from the #26 review ------------------------------------------


def test_partial_declarations_of_one_table_are_all_passed_to_tom(tmp_path):
    # TMDL lets one object be declared across files; TOM merges them.
    root = _project(tmp_path)
    definition = root / "mini.SemanticModel" / "definition"
    _write(definition / "tables" / "Orders.measures.tmdl", "table Orders\n\tmeasure M = 1\n")

    paths = [path for path, _ in tmdl_documents(definition)]
    assert "tables/Orders.tmdl" in paths
    assert "tables/Orders.measures.tmdl" in paths


def test_documents_in_other_and_nested_folders_are_passed_to_tom(tmp_path):
    root = _project(tmp_path)
    definition = root / "mini.SemanticModel" / "definition"
    _write(definition / "measures" / "Sales.tmdl", "table Orders\n\tmeasure S = 1\n")
    _write(definition / "tables" / "Finance" / "Ledger.tmdl", "table Ledger\n")

    paths = [path for path, _ in tmdl_documents(definition)]
    assert "measures/Sales.tmdl" in paths
    assert "tables/Finance/Ledger.tmdl" in paths


def test_every_loaded_document_is_logged(tmp_path, caplog):
    root = _project(tmp_path)
    definition = root / "mini.SemanticModel" / "definition"
    with caplog.at_level("DEBUG", logger="ossie_microsoft"):
        documents = tmdl_documents(definition)
    logged = [r.getMessage() for r in caplog.records]
    for path, _ in documents:
        assert f"loading TMDL document {path}" in logged


@pytest.mark.parametrize("field", ["byPath", "report"])
def test_a_reference_outside_the_project_folder_is_rejected(tmp_path, field):
    root = _project(tmp_path / "project")
    outside = _project(tmp_path / "elsewhere")
    if field == "byPath":
        _write(root / "mini.Report" / "definition.pbir", json.dumps(
            {"datasetReference": {"byPath": {"path": str(outside / "mini.SemanticModel")}}}))
    else:
        _write(root / "mini.pbip", json.dumps(
            {"artifacts": [{"report": {"path": str(outside / "mini.Report")}}]}))

    with pytest.raises(ConversionError, match="points outside the project folder"):
        resolve_definition_dir(root / "mini.pbip")


def test_a_missing_input_says_it_does_not_exist(tmp_path, capsys):
    assert main(["import", "-i", str(tmp_path / "missing.pbip")]) == 1
    err = capsys.readouterr().err
    assert "does not exist" in err
    assert "Traceback" not in err


def _tmsl_project(root: Path, bim) -> Path:
    model = root / "mini.SemanticModel"
    _write(model / "model.bim", json.dumps(bim))
    _write(root / "mini.Report" / "definition.pbir", json.dumps(
        {"datasetReference": {"byPath": {"path": "../mini.SemanticModel"}}}))
    _write(root / "mini.pbip", json.dumps({"artifacts": [{"report": {"path": "mini.Report"}}]}))
    return root


@pytest.mark.parametrize("entry", ["mini.SemanticModel", "mini.pbip"])
@pytest.mark.parametrize("definition_file", [False, True])
def test_a_tmsl_project_is_imported_from_its_model_bim(
    tmp_path, bim, entry, definition_file, monkeypatch
):
    root = _tmsl_project(tmp_path, bim)
    if definition_file:
        _write(root / "mini.SemanticModel" / "definition", "not a TMDL directory\n")

    def no_tom(documents):
        raise AssertionError("a TMSL project does not need TOM")

    monkeypatch.setattr("ossie_microsoft.pbip.deserialize_tmdl_documents", no_tom)
    document = yaml.safe_load(import_powerbi_project(root / entry))
    assert any(item["name"] == "Total Sales" for item in _all_metrics(document))


def _mixed_storage_project(root: Path, bim, definition_state: str) -> Path:
    root = _tmsl_project(root, bim)
    definition = root / "mini.SemanticModel" / "definition"
    definition.mkdir()
    if definition_state != "empty":
        _write(definition / "model.tmdl", "model Model\n")
    if definition_state == "complete":
        _write(definition / "database.tmdl", "database mini\n")
    return root


@pytest.mark.parametrize("entry", ["mini.SemanticModel", "mini.pbip"])
@pytest.mark.parametrize("definition_state", ["empty", "incomplete", "complete"])
def test_a_folder_with_both_storage_formats_is_refused(
    tmp_path, bim, entry, definition_state
):
    root = _mixed_storage_project(tmp_path, bim, definition_state)

    with pytest.raises(ConversionError, match="both model.bim and definition/"):
        import_powerbi_project(root / entry)


@pytest.mark.parametrize("entry", ["mini.SemanticModel", "mini.pbip"])
@pytest.mark.parametrize("definition_state", ["empty", "incomplete"])
@pytest.mark.parametrize("existing_output", [False, True])
def test_cli_rejects_mixed_storage_without_writing_output(
    tmp_path, bim, capsys, entry, definition_state, existing_output
):
    root = _mixed_storage_project(tmp_path, bim, definition_state)
    output = tmp_path / "output.yaml"
    if existing_output:
        output.write_text("keep this output\n", encoding="utf-8")

    assert main(["import", "-q", "-i", str(root / entry), "-o", str(output)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Error:")
    assert "both model.bim and definition/" in captured.err
    assert "Traceback" not in captured.err
    if existing_output:
        assert output.read_text(encoding="utf-8") == "keep this output\n"
    else:
        assert not output.exists()


@pytest.mark.parametrize("entry", ["model.bim", "definition"])
def test_cli_can_import_an_explicit_model_from_a_mixed_storage_folder(
    tmp_path, bim, capsys, monkeypatch, entry
):
    root = _mixed_storage_project(tmp_path, bim, "complete")
    monkeypatch.setattr(
        "ossie_microsoft.pbip.deserialize_tmdl_documents", lambda documents: bim
    )

    assert main(["import", "-i", str(root / "mini.SemanticModel" / entry)]) == 0
    document = yaml.safe_load(capsys.readouterr().out)
    assert any(item["name"] == "Total Sales" for item in _all_metrics(document))


def test_cli_imports_a_tmsl_semantic_model_folder(tmp_path, bim, capsys):
    root = _tmsl_project(tmp_path, bim)

    assert main(["import", "-i", str(root / "mini.SemanticModel")]) == 0
    assert "Total Sales" in capsys.readouterr().out


def test_resolving_a_missing_path_says_it_does_not_exist(tmp_path):
    with pytest.raises(ConversionError, match="does not exist"):
        resolve_definition_dir(tmp_path / "missing.SemanticModel")


def test_a_plain_file_is_not_a_tmsl_project(tmp_path):
    from ossie_microsoft.pbip import tmsl_model

    _write(tmp_path / "model.bim", "{}")
    assert tmsl_model(tmp_path / "model.bim") is None


@pytest.mark.parametrize("with_report", [False, True])
def test_debug_records_do_not_count_as_conversion_issues(
    tmp_path, monkeypatch, capsys, caplog, bim, with_report
):
    # With the package logger at DEBUG (as under `pytest --log-level=DEBUG`), the
    # "loading TMDL document" lines reach the CLI's handler. Only WARNING and above are
    # constructs that could not be converted, so a clean project passes --strict.
    root = _project(tmp_path)
    # The sales model, trimmed to what converts without a single warning.
    clean = copy.deepcopy(bim)
    for key in ("cultures", "expressions", "perspectives", "queryGroups", "relationships", "roles"):
        clean["model"].pop(key, None)
    clean["model"]["tables"] = clean["model"]["tables"][:1]
    for measure in clean["model"]["tables"][0]["measures"]:
        measure.pop("kpi", None)
    monkeypatch.setattr(
        "ossie_microsoft.pbip.deserialize_tmdl_documents", lambda documents: clean
    )
    args = ["import", "--strict", "-i", str(root / "mini.pbip")]
    report = tmp_path / "report.json"
    if with_report:
        args.extend(["--report", str(report)])
    # The same project converts cleanly under --strict at the default level.
    assert main(args) == 0
    capsys.readouterr()
    with caplog.at_level("DEBUG", logger="ossie_microsoft"):
        assert main(args) == 0
    err = capsys.readouterr().err
    assert "could not be converted" not in err
    assert "loading TMDL document" not in err
    assert any("loading TMDL document" in r.getMessage() for r in caplog.records)
    if with_report:
        recorded = json.loads(report.read_text(encoding="utf-8"))
        assert recorded["completed"] is True
        assert recorded["warnings"] == []
        assert recorded["entries"]
