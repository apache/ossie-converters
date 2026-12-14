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
import os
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


def test_an_empty_display_folder_round_trips():
    bim = _bim(
        [_data_column("OrderDate", displayFolder="", isHidden=True)],
        measures=[{"name": "Total", "expression": "1", "displayFolder": ""}],
    )

    document, caught = _import(bim)

    assert _messages(caught) == []
    field = _field(document, "Orders", "OrderDate")
    assert read_stash(field)["displayFolder"] == ""
    assert field["extended_metadata"] == {"hidden": True}
    metric = document["metrics"][0]
    assert read_stash(metric)["displayFolder"] == ""
    assert "extended_metadata" not in metric

    model = {key: value for key, value in document.items() if key != "version"}
    exported, export_warnings = _export(model)

    assert _messages(export_warnings) == []
    column = _column(exported, "Orders", "OrderDate")
    assert column["displayFolder"] == ""
    assert column["isHidden"] is True
    assert _measure(exported, "Orders", "Total")["displayFolder"] == ""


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


def _annotation_map(obj):
    return {
        annotation["name"]: annotation["value"]
        for annotation in obj.get("annotations") or []
        if isinstance(annotation, dict) and annotation.get("name")
    }


def _presentation_model():
    """The reviewer's example: a field granularity and a metric direction."""
    return {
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


def test_export_writes_time_granularity_and_desired_direction_annotations():
    exported, caught = _export(_presentation_model())

    # Model-level metrics have no recorded home table. That notice is unrelated.
    assert caught
    assert all("no home table recorded" in str(item.message) for item in caught)
    order_date = _column(exported, "Orders", "OrderDate")
    assert _annotation_map(order_date)["default_time_granularity"] == "month"
    assert "default_time_granularity" not in _annotation_map(
        _column(exported, "Orders", "Amount")
    )
    assert _annotation_map(_measure(exported, "Orders", "Total"))["desired_direction"] == (
        "higher_is_better"
    )
    assert "desired_direction" not in _annotation_map(_measure(exported, "Orders", "Other"))


def test_import_lifts_time_granularity_and_desired_direction():
    bim = _bim(
        [
            _data_column(
                "OrderDate",
                annotations=[
                    {"name": "default_time_granularity", "value": "month"},
                    {"name": "PBI_FormatHint", "value": "keep-me"},
                ],
            )
        ],
        measures=[
            {
                "name": "Total",
                "expression": "SUM(Orders[OrderDate])",
                "annotations": [
                    {"name": "desired_direction", "value": "higher_is_better"},
                    {"name": "PBI_FormatHint", "value": "keep-me"},
                ],
            }
        ],
    )

    document, caught = _import(bim)

    assert _messages(caught) == []
    field = _field(document, "Orders", "OrderDate")
    assert field["extended_metadata"]["default_time_granularity"] == "month"
    field_annotations = read_stash(field).get("annotations") or []
    assert [item.get("name") for item in field_annotations] == ["PBI_FormatHint"]
    metric = document["metrics"][0]
    assert metric["extended_metadata"]["desired_direction"] == "higher_is_better"
    metric_annotations = read_stash(metric).get("annotations") or []
    assert [item.get("name") for item in metric_annotations] == ["PBI_FormatHint"]
    _assert_valid(document)


def test_time_granularity_and_desired_direction_round_trip_through_bim():
    exported, export_warnings = _export(_presentation_model())
    assert all("no home table recorded" in str(item.message) for item in export_warnings)

    document, import_warnings = _import(exported)

    # Export creates a shared Direct Lake expression. Import preserves it and reports it.
    assert _messages(import_warnings) == [
        "[model] shared Power Query expressions and parameters ('expressions') has no "
        "Apache Ossie counterpart; preserved in the Power BI stash for round trip, but "
        "not represented in the Apache Ossie document"
    ]
    field = _field(document, "Orders", "OrderDate")
    assert field["extended_metadata"]["default_time_granularity"] == "month"
    assert "default_time_granularity" not in {
        item.get("name") for item in read_stash(field).get("annotations") or []
    }
    metric = next(item for item in document["metrics"] if item["name"] == "Total")
    assert metric["extended_metadata"]["desired_direction"] == "higher_is_better"
    assert "desired_direction" not in {
        item.get("name") for item in read_stash(metric).get("annotations") or []
    }
    other = next(item for item in document["metrics"] if item["name"] == "Other")
    assert "desired_direction" not in other.get("extended_metadata", {})

    model = {key: value for key, value in document.items() if key != "version"}
    again, again_warnings = _export(model)
    assert _messages(again_warnings) == []
    assert (
        _annotation_map(_column(again, "Orders", "OrderDate"))["default_time_granularity"]
        == "month"
    )
    assert (
        _annotation_map(_measure(again, "Orders", "Total"))["desired_direction"]
        == "higher_is_better"
    )


def test_time_granularity_and_desired_direction_round_trip_through_tmdl():
    pytest.importorskip("pythonnet", reason="optional TOM extra is not installed")
    pytest.importorskip("clr_loader", reason="optional TOM extra is not installed")
    assemblies = Path(
        os.environ.get(
            "OSSIE_MICROSOFT_TOM_ASSEMBLIES",
            Path.cwd() / ".tom" / "assemblies",
        )
    )
    if not (assemblies / "Microsoft.AnalysisServices.Tabular.dll").is_file():
        pytest.skip("optional TOM assemblies have not been restored")

    document = {"version": OSSIE_VERSION, **_presentation_model()}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        tmdl = convert_ossie_to_semantic_model(document, output_format="TMDL")
    assert "annotation default_time_granularity = month" in tmdl
    assert "annotation desired_direction = higher_is_better" in tmdl

    restored, caught = _import(tmdl)
    assert not any(
        "default_time_granularity" in message or "desired_direction" in message
        for message in _messages(caught)
    )
    assert (
        _field(restored, "Orders", "OrderDate")["extended_metadata"]["default_time_granularity"]
        == "month"
    )
    metric = next(item for item in restored["metrics"] if item["name"] == "Total")
    assert metric["extended_metadata"]["desired_direction"] == "higher_is_better"


def test_invalid_annotation_values_are_warned_and_stashed():
    bim = _bim(
        [
            _data_column(
                "OrderDate",
                annotations=[{"name": "default_time_granularity", "value": "fortnight"}],
            ),
            _data_column(
                "Amount",
                annotations=[{"name": "default_time_granularity", "value": 12}],
            ),
        ],
        measures=[
            {
                "name": "Total",
                "expression": "1",
                "annotations": [{"name": "desired_direction", "value": "sideways"}],
            },
            {
                "name": "Other",
                "expression": "2",
                "annotations": [{"name": "desired_direction", "value": ["higher_is_better"]}],
            },
        ],
    )

    document, caught = _import(bim)

    text = " ".join(_messages(caught))
    assert "default_time_granularity 'fortnight' is not an Ossie time granularity" in text
    assert "default_time_granularity 12 is not an Ossie time granularity" in text
    assert "desired_direction 'sideways' is not an Ossie desired direction" in text
    assert "desired_direction ['higher_is_better'] is not an Ossie desired direction" in text
    order_date = _field(document, "Orders", "OrderDate")
    assert "extended_metadata" not in order_date
    assert read_stash(order_date)["annotations"] == [
        {"name": "default_time_granularity", "value": "fortnight"}
    ]
    amount = _field(document, "Orders", "Amount")
    assert "extended_metadata" not in amount
    assert read_stash(amount)["annotations"] == [
        {"name": "default_time_granularity", "value": 12}
    ]
    total = next(item for item in document["metrics"] if item["name"] == "Total")
    assert "extended_metadata" not in total
    assert read_stash(total)["annotations"] == [
        {"name": "desired_direction", "value": "sideways"}
    ]
    other = next(item for item in document["metrics"] if item["name"] == "Other")
    assert "extended_metadata" not in other
    assert read_stash(other)["annotations"] == [
        {"name": "desired_direction", "value": ["higher_is_better"]}
    ]


def test_invalid_extended_metadata_enums_omit_the_annotation():
    model = _presentation_model()
    model["datasets"][0]["fields"][0]["extended_metadata"] = {
        "default_time_granularity": "fortnight"
    }
    model["metrics"][0]["extended_metadata"] = {"desired_direction": ["higher_is_better"]}
    write_stash(
        model["datasets"][0]["fields"][0],
        {"annotations": [{"name": "default_time_granularity", "value": "month"}]},
    )
    write_stash(
        model["metrics"][0],
        {"annotations": [{"name": "desired_direction", "value": "higher_is_better"}]},
    )

    exported, caught = _export(model)

    text = " ".join(_messages(caught))
    assert (
        "extended_metadata.default_time_granularity 'fortnight' is not an Ossie "
        "time granularity; annotation omitted"
    ) in text
    assert (
        "extended_metadata.desired_direction ['higher_is_better'] is not an Ossie "
        "desired direction; annotation omitted"
    ) in text
    assert "default_time_granularity" not in _annotation_map(
        _column(exported, "Orders", "OrderDate")
    )
    assert "desired_direction" not in _annotation_map(_measure(exported, "Orders", "Total"))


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
