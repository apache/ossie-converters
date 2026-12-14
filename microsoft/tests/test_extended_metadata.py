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

"""Power BI presentation properties mapped to Ossie extended_metadata."""

import importlib.util
import json
import warnings
from pathlib import Path

import pytest
import yaml

from ossie_microsoft import convert_ossie_to_semantic_model, convert_semantic_model_to_ossie
from ossie_microsoft._common import OSSIE_VERSION, make_expression, read_stash, write_stash
from ossie_microsoft.pbip import import_powerbi_project

FIXTURES = Path(__file__).parent / "fixtures"
SCHEMA_PATH = FIXTURES / "ossie-schema-0.3.0.dev0.json"

SUMMARIZE_BY = {
    "sum": "sum",
    "average": "avg",
    "min": "min",
    "max": "max",
    "count": "count",
    "distinctCount": "count_distinct",
    "none": "none",
}


def _import(bim):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        document = yaml.safe_load(convert_semantic_model_to_ossie(bim))
    return document, caught


def _export(model):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        bim = convert_ossie_to_semantic_model({"version": OSSIE_VERSION, **model})
    # These fixtures do not configure a Direct Lake workspace, so export's
    # generated partition warns. That notice is unrelated to extended metadata.
    relevant = [item for item in caught if "placeholder ids" not in str(item.message)]
    return bim, relevant


def _column(bim, table, name):
    return next(
        column
        for item in bim["model"]["tables"]
        if item["name"] == table
        for column in item["columns"]
        if column["name"] == name
    )


def _measure(bim, table, name):
    return next(
        measure
        for item in bim["model"]["tables"]
        if item["name"] == table
        for measure in item.get("measures") or []
        if measure["name"] == name
    )


def _field(document, dataset, name):
    return next(
        field
        for item in document["datasets"]
        if item["name"] == dataset
        for field in item["fields"]
        if field["name"] == name
    )


def _bim(columns, measures=None):
    table = {"name": "Orders", "columns": columns}
    if measures:
        table["measures"] = measures
    return {"name": "m", "model": {"tables": [table]}}


def _data_column(name, **props):
    column = {"name": name, "dataType": "int64", "sourceColumn": name}
    column.update(props)
    return column


def _messages(caught):
    return [str(item.message) for item in caught]


def test_hidden_folders_and_aggregation_round_trip_at_both_levels():
    bim = _bim(
        [
            _data_column(
                "Amount",
                isHidden=True,
                displayFolder="Revenue\\Q1;Sales",
                summarizeBy="average",
            ),
            _data_column("Shown", isHidden=False, summarizeBy="none"),
        ],
        measures=[
            {
                "name": "Total",
                "expression": "SUM(Orders[Amount])",
                "isHidden": True,
                "displayFolder": "Totals",
            }
        ],
    )

    document, caught = _import(bim)

    assert _messages(caught) == []
    amount = _field(document, "Orders", "Amount")
    assert amount["extended_metadata"] == {
        "hidden": True,
        "group_labels": ["Revenue\\Q1", "Sales"],
        "default_aggregation": "avg",
    }
    stash = read_stash(amount)
    assert "isHidden" not in stash
    assert "displayFolder" not in stash
    assert "summarizeBy" not in stash
    shown = _field(document, "Orders", "Shown")
    assert shown["extended_metadata"] == {"hidden": False, "default_aggregation": "none"}
    metric = document["metrics"][0]
    assert metric["extended_metadata"] == {"hidden": True, "group_labels": ["Totals"]}
    assert "default_aggregation" not in metric["extended_metadata"]
    assert "isHidden" not in read_stash(metric)
    _assert_valid(document)

    model = {key: value for key, value in document.items() if key != "version"}
    exported, export_warnings = _export(model)
    assert _messages(export_warnings) == []
    assert _column(exported, "Orders", "Amount")["isHidden"] is True
    assert _column(exported, "Orders", "Amount")["displayFolder"] == "Revenue\\Q1;Sales"
    assert _column(exported, "Orders", "Amount")["summarizeBy"] == "average"
    assert _column(exported, "Orders", "Shown")["isHidden"] is False
    assert "displayFolder" not in _column(exported, "Orders", "Shown")
    assert _column(exported, "Orders", "Shown")["summarizeBy"] == "none"
    assert _measure(exported, "Orders", "Total")["isHidden"] is True
    assert _measure(exported, "Orders", "Total")["displayFolder"] == "Totals"


@pytest.mark.parametrize(("summarize_by", "aggregation"), list(SUMMARIZE_BY.items()))
def test_each_summarize_by_value_maps_both_ways(summarize_by, aggregation):
    document, caught = _import(_bim([_data_column("Amount", summarizeBy=summarize_by)]))
    assert _messages(caught) == []
    field = _field(document, "Orders", "Amount")
    assert field["extended_metadata"] == {"default_aggregation": aggregation}
    assert "summarizeBy" not in read_stash(field)

    exported, export_warnings = _export(
        {"name": "m", "datasets": document["datasets"]}
    )
    assert _messages(export_warnings) == []
    assert _column(exported, "Orders", "Amount")["summarizeBy"] == summarize_by


@pytest.mark.parametrize("summarize_by", ["default", "not-an-aggregation"])
def test_unmapped_summarize_by_is_omitted_and_kept_for_round_trip(summarize_by):
    with pytest.warns(UserWarning, match="summarizeBy"):
        document = yaml.safe_load(
            convert_semantic_model_to_ossie(
                _bim([_data_column("Amount", summarizeBy=summarize_by)])
            )
        )

    field = _field(document, "Orders", "Amount")
    assert "extended_metadata" not in field
    assert read_stash(field)["summarizeBy"] == summarize_by
    exported, caught = _export({"name": "m", "datasets": document["datasets"]})
    assert _messages(caught) == []
    assert _column(exported, "Orders", "Amount")["summarizeBy"] == summarize_by


@pytest.mark.parametrize("summarize_by", [["sum"], {"aggregation": "sum"}])
def test_non_string_summarize_by_stays_in_the_stash(summarize_by):
    with pytest.warns(UserWarning, match="summarizeBy"):
        document = yaml.safe_load(
            convert_semantic_model_to_ossie(
                _bim([_data_column("Amount", summarizeBy=summarize_by)])
            )
        )

    field = _field(document, "Orders", "Amount")
    assert "extended_metadata" not in field
    assert read_stash(field)["summarizeBy"] == summarize_by
    exported, caught = _export({"name": "m", "datasets": document["datasets"]})
    assert _messages(caught) == []
    assert _column(exported, "Orders", "Amount")["summarizeBy"] == summarize_by


def test_malformed_presentation_properties_stay_in_the_stash():
    bim = _bim(
        [_data_column("Amount", isHidden="yes", displayFolder=1, summarizeBy=1)]
    )
    with pytest.warns(UserWarning) as caught:
        document = yaml.safe_load(convert_semantic_model_to_ossie(bim))

    text = " ".join(_messages(caught))
    assert "isHidden" in text
    assert "displayFolder" in text
    assert "summarizeBy" in text
    field = _field(document, "Orders", "Amount")
    assert "extended_metadata" not in field
    assert read_stash(field)["isHidden"] == "yes"
    assert read_stash(field)["displayFolder"] == 1
    assert read_stash(field)["summarizeBy"] == 1


def test_an_empty_display_folder_is_absent():
    document, caught = _import(_bim([_data_column("Amount", displayFolder="")]))
    assert _messages(caught) == []
    field = _field(document, "Orders", "Amount")
    assert "extended_metadata" not in field
    assert "displayFolder" not in read_stash(field)


def test_dataset_and_model_metrics_export_hidden_and_folders():
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "id",
                        "expression": make_expression("id", "ANSI_SQL"),
                        "extended_metadata": {"hidden": True, "group_labels": ["Keys"]},
                    }
                ],
                "metrics": [
                    {
                        "name": "Row count",
                        "expression": make_expression("COUNTROWS(Orders)", "DAX"),
                        "extended_metadata": {
                            "hidden": False,
                            "group_labels": ["Revenue\\Q1", "Sales"],
                        },
                    }
                ],
            }
        ],
        "metrics": [
            {
                "name": "Grand",
                "expression": make_expression("1", "DAX"),
                "extended_metadata": {"hidden": True, "group_labels": ["Model"]},
            }
        ],
    }
    write_stash(model["metrics"][0], {"table": "Orders"})

    exported, caught = _export(model)

    assert _messages(caught) == []
    assert _column(exported, "Orders", "id")["isHidden"] is True
    assert _column(exported, "Orders", "id")["displayFolder"] == "Keys"
    dataset_measure = _measure(exported, "Orders", "Row count")
    assert dataset_measure["isHidden"] is False
    assert dataset_measure["displayFolder"] == "Revenue\\Q1;Sales"
    model_measure = _measure(exported, "Orders", "Grand")
    assert model_measure["isHidden"] is True
    assert model_measure["displayFolder"] == "Model"


@pytest.mark.parametrize("aggregation", ["median", "stddev", "variance"])
def test_aggregations_power_bi_cannot_represent_are_omitted(aggregation):
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "Amount",
                        "expression": make_expression("amount", "ANSI_SQL"),
                        "extended_metadata": {"default_aggregation": aggregation},
                    }
                ],
            }
        ],
    }
    write_stash(model["datasets"][0]["fields"][0], {"summarizeBy": "sum"})

    with pytest.warns(UserWarning, match="has no Power BI summarizeBy"):
        exported = convert_ossie_to_semantic_model({"version": OSSIE_VERSION, **model})

    assert "summarizeBy" not in _column(exported, "Orders", "Amount")


def test_extended_metadata_overrides_a_stashed_copy():
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "Amount",
                        "expression": make_expression("amount", "ANSI_SQL"),
                        "extended_metadata": {
                            "hidden": False,
                            "group_labels": [],
                            "default_aggregation": "max",
                        },
                    }
                ],
            }
        ],
    }
    write_stash(
        model["datasets"][0]["fields"][0],
        {"isHidden": True, "displayFolder": "Old", "summarizeBy": "sum"},
    )

    exported, caught = _export(model)

    assert _messages(caught) == []
    column = _column(exported, "Orders", "Amount")
    assert column["isHidden"] is False
    assert "displayFolder" not in column
    assert column["summarizeBy"] == "max"


@pytest.mark.parametrize("aggregation", [["sum"], {"aggregation": "sum"}])
def test_non_string_default_aggregation_is_omitted(aggregation):
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "Amount",
                        "expression": make_expression("amount", "ANSI_SQL"),
                        "extended_metadata": {"default_aggregation": aggregation},
                    }
                ],
            }
        ],
    }
    write_stash(model["datasets"][0]["fields"][0], {"summarizeBy": "sum"})

    with pytest.warns(UserWarning, match="not an Ossie aggregation"):
        exported = convert_ossie_to_semantic_model({"version": OSSIE_VERSION, **model})

    assert "summarizeBy" not in _column(exported, "Orders", "Amount")


def test_invalid_extended_metadata_does_not_replay_the_stash():
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "Amount",
                        "expression": make_expression("amount", "ANSI_SQL"),
                        "extended_metadata": {
                            "hidden": "yes",
                            "group_labels": "Revenue",
                            "default_aggregation": "nope",
                        },
                    }
                ],
            }
        ],
    }
    write_stash(
        model["datasets"][0]["fields"][0],
        {"isHidden": True, "displayFolder": "Old", "summarizeBy": "sum"},
    )

    with pytest.warns(UserWarning) as caught:
        exported = convert_ossie_to_semantic_model({"version": OSSIE_VERSION, **model})

    text = " ".join(_messages(caught))
    assert "hidden must be a boolean" in text
    assert "group_labels must be a list of strings" in text
    assert "not an Ossie aggregation" in text
    column = _column(exported, "Orders", "Amount")
    assert "isHidden" not in column
    assert "displayFolder" not in column
    assert "summarizeBy" not in column


def test_a_semicolon_inside_a_group_label_is_reported():
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "Amount",
                        "expression": make_expression("amount", "ANSI_SQL"),
                        "extended_metadata": {"group_labels": ["A;B"]},
                    }
                ],
            }
        ],
    }

    with pytest.warns(UserWarning, match="may be ambiguous"):
        exported = convert_ossie_to_semantic_model({"version": OSSIE_VERSION, **model})

    assert _column(exported, "Orders", "Amount")["displayFolder"] == "A;B"


def test_non_object_extended_metadata_is_ignored():
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "Amount",
                        "expression": make_expression("amount", "ANSI_SQL"),
                        "extended_metadata": ["hidden"],
                    }
                ],
            }
        ],
    }

    with pytest.warns(UserWarning, match="not an object"):
        exported = convert_ossie_to_semantic_model({"version": OSSIE_VERSION, **model})

    assert "isHidden" not in _column(exported, "Orders", "Amount")


def test_a_pbip_tmsl_project_imports_extended_metadata(tmp_path):
    root = tmp_path / "project"
    report = root / "mini.Report"
    model = root / "mini.SemanticModel"
    report.mkdir(parents=True)
    model.mkdir()
    (root / "mini.pbip").write_text(
        json.dumps(
            {"version": "1.0", "artifacts": [{"report": {"path": "mini.Report"}}]}
        ),
        encoding="utf-8",
    )
    (report / "definition.pbir").write_text(
        json.dumps(
            {
                "version": "4.0",
                "datasetReference": {"byPath": {"path": "../mini.SemanticModel"}},
            }
        ),
        encoding="utf-8",
    )
    (model / "model.bim").write_text(
        json.dumps(
            _bim(
                [
                    _data_column(
                        "Amount",
                        isHidden=True,
                        displayFolder="Revenue\\Q1",
                        summarizeBy="distinctCount",
                    )
                ]
            )
        ),
        encoding="utf-8",
    )

    document = yaml.safe_load(import_powerbi_project(root / "mini.pbip"))

    assert _field(document, "Orders", "Amount")["extended_metadata"] == {
        "hidden": True,
        "group_labels": ["Revenue\\Q1"],
        "default_aggregation": "count_distinct",
    }
    _assert_valid(document)


def test_a_stashed_value_still_exports_when_extended_metadata_is_absent():
    model = {
        "name": "m",
        "datasets": [
            {
                "name": "Orders",
                "source": "dbo.orders",
                "fields": [
                    {
                        "name": "Amount",
                        "expression": make_expression("amount", "ANSI_SQL"),
                    }
                ],
            }
        ],
    }
    write_stash(
        model["datasets"][0]["fields"][0],
        {"isHidden": True, "displayFolder": "Old", "summarizeBy": "count"},
    )

    exported, caught = _export(model)

    assert _messages(caught) == []
    column = _column(exported, "Orders", "Amount")
    assert column["isHidden"] is True
    assert column["displayFolder"] == "Old"
    assert column["summarizeBy"] == "count"


def _assert_valid(document):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(document, schema)

    validator_path = Path(__file__).resolve().parents[2] / "ossie" / "validation" / "validate.py"
    if not validator_path.is_file():
        pytest.skip("ossie validator not found")
    spec = importlib.util.spec_from_file_location(
        "_ossie_extended_metadata_validate", validator_path
    )
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    errors = [
        err
        for err in validator.validate_document(document, schema)
        if not isinstance(err, validator.ValidationWarning)
    ]
    assert errors == []
