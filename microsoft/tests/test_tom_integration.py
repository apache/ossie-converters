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
import os
import shutil
import warnings
from pathlib import Path

import pytest
import yaml

pytest.importorskip("pythonnet", reason="optional TOM extra is not installed")
pytest.importorskip("clr_loader", reason="optional TOM extra is not installed")

from ossie_microsoft import (  # noqa: E402
    convert_ossie_to_semantic_model,
    convert_semantic_model_to_ossie,
    export_powerbi_project,
    tom,
    validate_bim,
    validate_tmsl,
)
from ossie_microsoft._common import OSSIE_VERSION, make_expression, read_stash  # noqa: E402
from ossie_microsoft.cli import main  # noqa: E402
from ossie_microsoft.pbip import (  # noqa: E402
    import_powerbi_project,
    resolve_definition_dir,
    tmdl_documents,
)

HERE = Path(__file__).parent
FIXTURE = HERE / "fixtures" / "sales_model.bim"
ASSEMBLIES = Path(
    os.environ.get(
        "OSSIE_MICROSOFT_TOM_ASSEMBLIES",
        Path.cwd() / ".tom" / "assemblies",
    )
)
if not (ASSEMBLIES / "Microsoft.AnalysisServices.Tabular.dll").is_file():
    pytest.skip("optional TOM assemblies have not been restored", allow_module_level=True)


@pytest.mark.parametrize(
    "input_path", ["mini.pbip", "mini.SemanticModel", "mini.SemanticModel/definition"]
)
@pytest.mark.parametrize("translate_dax", [False, True])
def test_a_split_pbip_imports_an_inline_table(input_path, translate_dax, tmp_path):
    project = HERE / "fixtures" / "mini-pbip"
    yaml_text = import_powerbi_project(project / input_path, translate_dax=translate_dax)
    document = yaml.safe_load(yaml_text)
    assert document["datasets"][0]["name"] == "Orders"
    # Inline M has no physical relation; the converter uses the model table name.
    assert document["datasets"][0]["source"] == "Orders"
    expected = {
        "Total IDs": {
            "nonportable_dialects": [{"dialect": "DAX", "expression": "SUM(Orders[id])"}],
        },
        "ID Ccount": {
            "nonportable_dialects": [{"dialect": "DAX", "expression": "COUNT(Orders[id])"}],
        },
    }
    if translate_dax:
        # Both measures read only their own table, so the translation writes
        # them as dataset metrics of Orders and the model has no root metrics.
        expected["Total IDs"]["sql"] = "SUM(id)"
        expected["ID Ccount"]["sql"] = "COUNT(id)"
        assert "metrics" not in document
        written = document["datasets"][0]["metrics"]
    else:
        assert "metrics" not in document["datasets"][0]
        written = document["metrics"]
    metrics = {metric["name"]: metric["expression"] for metric in written}
    assert metrics == expected

    output = tmp_path / "model.yaml"
    args = ["import", "-i", str(project / input_path), "-o", str(output)]
    if translate_dax:
        args.append("--translate-dax")
    assert main(args) == 0
    assert yaml.safe_load(output.read_text(encoding="utf-8")) == document


def test_split_pbip_maps_columns_and_round_trips_power_bi_properties():
    project = HERE / "fixtures" / "mini-pbip" / "mini.pbip"
    document = import_powerbi_project(project)
    portable = yaml.safe_load(document)
    assert [dataset["name"] for dataset in portable["datasets"]] == ["Orders"]
    fields = {field["name"]: field for field in portable["datasets"][0]["fields"]}
    assert {name: field["datatype"] for name, field in fields.items()} == {
        "id": "Integer",
        "text": "String",
        "decimal": "Float",
        "date": "Date",
        "time": "Time",
        "latitude": "Float",
        "longitude": "Float",
        "url": "String",
    }
    for name, field in fields.items():
        assert field["expression"] == {"sql": name}
    assert {name: field["dimension"] for name, field in fields.items() if "dimension" in field} == {
        "date": {"is_time": True},
        "time": {"is_time": True},
    }
    assert not portable.get("relationships")

    original = tom.deserialize_tmdl_documents(tmdl_documents(resolve_definition_dir(project)))
    exported = convert_ossie_to_semantic_model(document)
    for collection in ("tables", "relationships"):
        # Compare by name: the collections include excluded auto-date objects,
        # whose position relative to portable objects is not significant.
        assert {item["name"]: item for item in exported["model"][collection]} == {
            item["name"]: item for item in original["model"][collection]
        }
    validate_tmsl(exported, assembly_dir=ASSEMBLIES).raise_for_errors()


def test_split_tmdl_keeps_a_table_with_a_leading_dot(tmp_path):
    project = tmp_path / "mini"
    shutil.copytree(HERE / "fixtures" / "mini-pbip", project)
    definition = project / "mini.SemanticModel" / "definition"
    (definition / "tables" / ".Hidden.tmdl").write_text(
        "table '.Hidden'\n\tcolumn id\n\t\tdataType: int64\n\t\tsourceColumn: id\n",
        encoding="utf-8",
    )
    with (definition / "model.tmdl").open("a", encoding="utf-8") as model:
        model.write("\nref table '.Hidden'\n")

    document = yaml.safe_load(import_powerbi_project(project / "mini.pbip"))
    assert [dataset["name"] for dataset in document["datasets"]] == ["Orders", ".Hidden"]


def test_a_missing_table_ref_follows_tom_behavior(tmp_path, capsys):
    fixture = HERE / "fixtures" / "mini-pbip"
    baseline = tmp_path / "baseline.yaml"
    assert main(["import", "-i", str(fixture / "mini.pbip"), "-o", str(baseline)]) == 0
    baseline_warnings = capsys.readouterr().err

    project = tmp_path / "mini"
    shutil.copytree(fixture, project)
    with (project / "mini.SemanticModel" / "definition" / "model.tmdl").open(
        "a", encoding="utf-8"
    ) as model:
        model.write("\nref table Missing\n")

    output = tmp_path / "model.yaml"
    assert main(["import", "-i", str(project / "mini.pbip"), "-o", str(output)]) == 0
    assert capsys.readouterr().err == baseline_warnings
    assert output.read_text(encoding="utf-8") == baseline.read_text(encoding="utf-8")


def test_split_tmdl_preserves_model_collections_and_vendor_metadata(tmp_path):
    original = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))
    api = tom._load_tom(ASSEMBLIES.resolve())
    database = api.JsonSerializer.DeserializeDatabase(json.dumps(original))
    # TOM omits default property values when serializing either representation.
    normalized = json.loads(api.JsonSerializer.SerializeDatabase(database))
    definition = tmp_path / "Sales.SemanticModel" / "definition"
    api.TmdlSerializer.SerializeDatabaseToFolder(database, str(definition))

    expected = yaml.safe_load(convert_semantic_model_to_ossie(normalized))
    received = yaml.safe_load(import_powerbi_project(definition))
    assert received["name"] == expected["name"]
    assert received["description"] == expected["description"]
    for collection in ("datasets", "metrics", "relationships"):
        assert [item["name"] for item in received[collection]] == [
            item["name"] for item in expected[collection]
        ]
    for actual, wanted in zip(received["datasets"], expected["datasets"], strict=True):
        assert actual["source"] == wanted["source"]
        assert actual.get("fields") == wanted.get("fields")
    assert received["metrics"] == expected["metrics"]
    assert received["relationships"] == expected["relationships"]
    actual_stash, expected_stash = read_stash(received), read_stash(expected)
    for key in ("roles", "perspectives", "cultures", "expressions"):
        assert actual_stash[key] == expected_stash[key]


def test_sales_fixture_and_round_trip_are_tom_clean():
    original = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))
    assert validate_tmsl(original, assembly_dir=ASSEMBLIES).is_valid

    ossie = convert_semantic_model_to_ossie(original)
    exported = convert_ossie_to_semantic_model(ossie)
    assert validate_tmsl(exported, assembly_dir=ASSEMBLIES).is_valid


def test_tpcds_export_is_tom_clean(tpcds_osi):
    exported = convert_ossie_to_semantic_model(tpcds_osi)
    assert validate_tmsl(exported, assembly_dir=ASSEMBLIES).is_valid


def test_tmdl_export_is_a_single_document(monkeypatch, tpcds_osi):
    monkeypatch.setenv("OSSIE_MICROSOFT_TOM_ASSEMBLIES", os.fspath(ASSEMBLIES))

    tmdl = convert_ossie_to_semantic_model(
        tpcds_osi, output_format="TMDL"
    )

    assert isinstance(tmdl, str)
    assert tmdl.startswith("database ")
    assert "model Model" in tmdl
    assert "table store_sales" in tmdl


def test_a_tmdl_document_imports_back_to_an_equivalent_ossie_model(monkeypatch):
    monkeypatch.setenv("OSSIE_MICROSOFT_TOM_ASSEMBLIES", os.fspath(ASSEMBLIES))
    original = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))

    from_tmsl = yaml.safe_load(convert_semantic_model_to_ossie(original))
    tmdl = convert_ossie_to_semantic_model(
        yaml.safe_dump(from_tmsl), output_format="TMDL"
    )
    from_tmdl = yaml.safe_load(convert_semantic_model_to_ossie(tmdl))

    expected = from_tmsl
    received = from_tmdl
    assert received["name"] == expected["name"]
    assert received["description"] == expected["description"]
    assert [d["name"] for d in received["datasets"]] == [
        d["name"] for d in expected["datasets"]
    ]
    assert [m["name"] for m in received["metrics"]] == [
        m["name"] for m in expected["metrics"]
    ]
    assert [r["name"] for r in received["relationships"]] == [
        r["name"] for r in expected["relationships"]
    ]


def test_tmdl_column_aliases_round_trip_using_only_sql_for_the_source(monkeypatch):
    monkeypatch.setenv("OSSIE_MICROSOFT_TOM_ASSEMBLIES", os.fspath(ASSEMBLIES))
    tmdl = (
        "database Sales\n"
        "\tcompatibilityLevel: 1600\n\n"
        "model Model\n"
        "\tculture: en-US\n\n"
        "\ttable Sales\n"
        "\t\tcolumn CountryAColumnNameAlias\n"
        "\t\t\tdataType: string\n"
        "\t\t\tsourceColumn: Country\n\n"
        "\t\tcolumn SalePrice\n"
        "\t\t\tdataType: int64\n"
        "\t\t\tsourceColumn: Sale Price\n\n"
        "\t\tpartition Sales = m\n"
        "\t\t\tmode: import\n"
        '\t\t\tsource = #table({"Country", "Sale Price"}, {{"US", 10}})\n'
    )

    document = yaml.safe_load(convert_semantic_model_to_ossie(tmdl))
    fields = document["datasets"][0]["fields"]
    assert {field["name"]: field["expression"] for field in fields} == {
        "CountryAColumnNameAlias": {"sql": "Country"},
        "SalePrice": {"sql": '"Sale Price"'},
    }
    assert all("sourceColumn" not in read_stash(field) for field in fields)

    exported = convert_ossie_to_semantic_model(document, output_format="TMDL")
    columns = tom.deserialize_tmdl(exported)["model"]["tables"][0]["columns"]
    assert {column["name"]: column["sourceColumn"] for column in columns} == {
        "CountryAColumnNameAlias": "Country",
        "SalePrice": "Sale Price",
    }


def _time_granularity_document():
    """A field granularity and a metric direction, written as annotations."""
    return {
        "version": OSSIE_VERSION,
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "OrderDate",
                        "datatype": "String",
                        "expression": make_expression("order_date", "ANSI_SQL"),
                        "extended_metadata": {"default_time_granularity": "month"},
                    },
                    {
                        "name": "Amount",
                        "datatype": "Integer",
                        "expression": make_expression("amount", "ANSI_SQL"),
                    },
                ],
            }
        ],
        "metrics": [
            {
                "name": "Total",
                "expression": make_expression("SUM(Orders[Amount])", "DAX"),
                "extended_metadata": {"desired_direction": "higher_is_better"},
            },
            {
                "name": "Other",
                "expression": make_expression("1", "DAX"),
            },
        ],
    }


def test_time_granularity_and_desired_direction_round_trip_through_tmdl(monkeypatch):
    monkeypatch.setenv("OSSIE_MICROSOFT_TOM_ASSEMBLIES", os.fspath(ASSEMBLIES))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        tmdl = convert_ossie_to_semantic_model(
            _time_granularity_document(), output_format="TMDL"
        )
    assert "annotation default_time_granularity = month" in tmdl
    assert "annotation desired_direction = higher_is_better" in tmdl

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        restored = yaml.safe_load(convert_semantic_model_to_ossie(tmdl))
    assert not any(
        "default_time_granularity" in str(item.message)
        or "desired_direction" in str(item.message)
        for item in caught
    )
    field = next(
        item
        for dataset in restored["datasets"]
        if dataset["name"] == "Orders"
        for item in dataset["fields"]
        if item["name"] == "OrderDate"
    )
    assert field["extended_metadata"]["default_time_granularity"] == "month"
    metric = next(item for item in restored["metrics"] if item["name"] == "Total")
    assert metric["extended_metadata"]["desired_direction"] == "higher_is_better"


def test_tom_validation_catches_a_dangling_hierarchy_reference(tmp_path):
    model = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))
    broken = copy.deepcopy(model)
    local_date_table = next(
        table
        for table in broken["model"]["tables"]
        if table["name"] == "LocalDateTable_9f2a1b3c"
    )
    local_date_table.pop("hierarchies")
    path = tmp_path / "broken.bim"
    path.write_text(json.dumps(broken), encoding="utf-8")

    result = validate_bim(path, assembly_dir=ASSEMBLIES)
    assert not result.is_valid
    assert any("DefaultHierarchy" in error.message for error in result.errors)
    with pytest.raises(ValueError, match="DefaultHierarchy"):
        result.raise_for_errors()


def _read_definition_folder(path):
    """Load a TMDL folder with TOM itself, independently of the converter's own reader."""
    from ossie_microsoft.tom import _load_tom

    tom = _load_tom(ASSEMBLIES.resolve())
    database = tom.TmdlSerializer.DeserializeDatabaseFromFolder(os.fspath(path))
    return json.loads(tom.JsonSerializer.SerializeDatabase(database))


def test_pbip_export_writes_the_layout_power_bi_reads(tmp_path):
    original = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))
    ossie = convert_semantic_model_to_ossie(original)

    folder = export_powerbi_project(ossie, tmp_path, assembly_dir=ASSEMBLIES)

    definition = folder / "definition"
    assert folder.name == "sales_model.SemanticModel"
    assert json.loads((folder / "definition.pbism").read_text(encoding="utf-8"))["version"] == "4.0"
    for document in ("database.tmdl", "model.tmdl", "relationships.tmdl", "tables/Sales.tmdl"):
        assert (definition / document).is_file(), document
    assert any((definition / "roles").glob("*.tmdl"))


def test_pbip_export_matches_the_single_document_tmdl_export(tmp_path, monkeypatch):
    monkeypatch.setenv("OSSIE_MICROSOFT_TOM_ASSEMBLIES", os.fspath(ASSEMBLIES))
    original = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))
    ossie = convert_semantic_model_to_ossie(original)

    folder = export_powerbi_project(ossie, tmp_path)
    from_folder = _read_definition_folder(folder / "definition")
    from_document = convert_semantic_model_to_ossie(
        convert_ossie_to_semantic_model(ossie, output_format="TMDL")
    )

    assert validate_tmsl(from_folder, assembly_dir=ASSEMBLIES).is_valid
    assert yaml.safe_load(convert_semantic_model_to_ossie(from_folder)) == yaml.safe_load(
        from_document
    )


def test_pbip_export_with_force_drops_documents_of_removed_tables(tmp_path):
    original = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))
    ossie = yaml.safe_load(convert_semantic_model_to_ossie(original))
    folder = export_powerbi_project(ossie, tmp_path, assembly_dir=ASSEMBLIES)
    (folder / "diagramLayout.json").write_text("{}", encoding="utf-8")
    assert (folder / "definition" / "tables" / "Customer.tmdl").is_file()

    # Customer is the "one" side of a relationship, so drop that relationship with it.
    ossie["datasets"] = [d for d in ossie["datasets"] if d["name"] != "Customer"]
    ossie["relationships"] = [
        r for r in ossie["relationships"] if "Customer" not in (r["from"], r["to"])
    ]
    export_powerbi_project(ossie, tmp_path, force=True, assembly_dir=ASSEMBLIES)

    assert not (folder / "definition" / "tables" / "Customer.tmdl").exists()
    assert (folder / "diagramLayout.json").is_file()
    tables = {t["name"] for t in _read_definition_folder(folder / "definition")["model"]["tables"]}
    assert "Customer" not in tables
    assert "Sales" in tables


def test_pbip_export_round_trips_through_project_import(tmp_path):
    original = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))
    ossie = convert_semantic_model_to_ossie(original)

    folder = export_powerbi_project(ossie, tmp_path, assembly_dir=ASSEMBLIES)
    from_project = yaml.safe_load(import_powerbi_project(folder))

    from_document = convert_semantic_model_to_ossie(
        convert_ossie_to_semantic_model(ossie, output_format="TMDL")
    )
    assert from_project == yaml.safe_load(from_document)
    # TMDL omits TMSL defaults (relationship cardinalities, the implicit RowNumber
    # column), so only the Power BI stash differs from importing model.bim directly.
    assert _without_nonportable_extensions(from_project) == _without_nonportable_extensions(
        yaml.safe_load(convert_semantic_model_to_ossie(original))
    )


def _without_nonportable_extensions(node):
    if isinstance(node, dict):
        return {
            key: _without_nonportable_extensions(value)
            for key, value in node.items()
            if key != "nonportable_extensions"
        }
    if isinstance(node, list):
        return [_without_nonportable_extensions(v) for v in node]
    return node


def test_pbip_export_into_a_project_semantic_model_updates_what_the_report_uses(tmp_path):
    # The #76 review scenario: --pbip given the .SemanticModel folder the .pbip points at.
    project = tmp_path / "project"
    shutil.copytree(HERE / "fixtures" / "mini-pbip", project)
    ossie = convert_semantic_model_to_ossie(json.loads(FIXTURE.read_text(encoding="utf-8-sig")))

    folder = export_powerbi_project(
        ossie, project / "mini.SemanticModel", force=True, assembly_dir=ASSEMBLIES
    )

    assert folder == project / "mini.SemanticModel"
    assert not (folder / "sales_model.SemanticModel").exists()
    assert (folder / "diagramLayout.json").is_file()
    through_report = yaml.safe_load(import_powerbi_project(project / "mini.pbip"))
    assert through_report["name"] == "sales_model"
    assert {d["name"] for d in through_report["datasets"]} >= {"Sales", "Customer"}


def _one_table(compatibility_level=None):
    document = {
        "version": "0.3.0.dev0",
        "name": "one_table",
        "datasets": [
            {
                "name": "Sales",
                "source": "Sales",
                "fields": [
                    {
                        "name": "Amount",
                        "datatype": "Float",
                        "expression": {
                            "nonportable_dialects": [
                                {"dialect": "ANSI_SQL", "expression": "Amount"}
                            ]
                        },
                    }
                ],
                "nonportable_extensions": [
                    {
                        "vendor_name": "POWER_BI",
                        "data": {
                            "partitions": [
                                {
                                    "name": "Sales",
                                    "mode": "import",
                                    "source": {
                                        "type": "m",
                                        "expression": 'let Source = #table(type table '
                                        '[Amount = number], {{1200}, {90}}) in Source',
                                    },
                                }
                            ]
                        },
                    }
                ],
            }
        ],
    }
    if compatibility_level is not None:
        document["nonportable_extensions"] = [
            {
                "vendor_name": "POWER_BI",
                "data": {"document": {"compatibilityLevel": compatibility_level}},
            }
        ]
    return document


def test_a_written_model_uses_the_enhanced_metadata_format(tmp_path):
    # #338: without it Power BI Desktop opens the project as a legacy model.
    folder = export_powerbi_project(_one_table(), tmp_path, assembly_dir=ASSEMBLIES)
    model_tmdl = (folder / "definition" / "model.tmdl").read_text(encoding="utf-8-sig")
    assert "defaultPowerBIDataSourceVersion: powerBI_V3" in model_tmdl


@pytest.mark.parametrize(("level", "has_version"), [(1400, False), (1465, True)])
def test_the_enhanced_metadata_format_follows_what_tom_accepts(level, has_version):
    exported = convert_ossie_to_semantic_model(_one_table(level))
    assert ("defaultPowerBIDataSourceVersion" in exported["model"]) is has_version
    result = validate_tmsl(exported, assembly_dir=ASSEMBLIES)
    assert result.is_valid, [error.message for error in result.errors]
