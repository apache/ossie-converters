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

"""A translated measure that reads only its own table is a metric of that dataset.

A Power BI measure belongs to a table. ``SUM(Sales[Amount])`` on ``Sales`` aggregates the
rows of ``Sales``, which is what a dataset-scoped metric means, so the import writes it
into ``datasets[Sales].metrics`` with its fields by single-part name. Everything else
stays a model-level metric, as before.
"""

import importlib.util
import json
import warnings
from pathlib import Path

import pytest

from ossie_microsoft.ossie_to_semantic_model import convert_ossie_to_semantic_model
from ossie_microsoft.semantic_model_to_ossie import build_ossie_document, dump_yaml

SCHEMA_PATH = Path(__file__).parent / "fixtures" / "ossie-schema-0.3.0.dev0.json"


def _model(sales_measures=(), measure_table_measures=(), sales_columns=None):
    sales_columns = sales_columns or [
        {"name": "Amount", "dataType": "decimal", "sourceColumn": "Amount"},
        {"name": "Quantity", "dataType": "int64", "sourceColumn": "Quantity"},
        {"name": "Price", "dataType": "double", "sourceColumn": "Price"},
    ]
    tables = [
        {"name": "Sales", "columns": sales_columns, "measures": list(sales_measures)},
        {
            "name": "Customer",
            "columns": [{"name": "Discount", "dataType": "double", "sourceColumn": "Discount"}],
        },
    ]
    if measure_table_measures:
        tables.append({"name": "_Measures", "measures": list(measure_table_measures)})
    return {"name": "shop", "model": {"tables": tables}}


def _measure(name, expression):
    return {"name": name, "expression": expression}


def _build(model, translate_dax=True):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return build_ossie_document(model, translate_dax=translate_dax)


def _dataset(document, name):
    return next(d for d in document["datasets"] if d["name"] == name)


def _model_metric_names(document):
    return [m["name"] for m in document.get("metrics") or []]


def _dataset_metric(document, dataset, name):
    return next(m for m in _dataset(document, dataset).get("metrics") or [] if m["name"] == name)


def _dialects(metric):
    return {e["dialect"]: e["expression"] for e in metric["expression"]["nonportable_dialects"]}


def test_a_measure_that_reads_only_its_table_is_a_metric_of_that_dataset():
    document = _build(_model([_measure("Revenue", "SUM(Sales[Amount])")]))
    assert _model_metric_names(document) == []
    metric = _dataset_metric(document, "Sales", "Revenue")
    # Single-part field names, as the spec requires of a dataset-scoped metric, and the
    # DAX kept next to the translation.
    assert _dialects(metric) == {"OSSIE_SQL_2026": "SUM(Amount)", "DAX": "SUM(Sales[Amount])"}


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("SUMX(Sales, Sales[Quantity] * Sales[Price])", "SUM(Quantity * Price)"),
        ("DIVIDE(SUM(Sales[Amount]), SUM(Sales[Quantity]))",
         "SUM(Amount) / NULLIF(SUM(Quantity), 0)"),
        ("[Revenue] * 2", "SUM(Amount) * 2"),
    ],
)
def test_iterators_composition_and_measure_references_on_one_table_are_scoped(dax, sql):
    model = _model([_measure("Revenue", "SUM(Sales[Amount])"), _measure("M", dax)])
    document = _build(model)
    assert _dialects(_dataset_metric(document, "Sales", "M"))["OSSIE_SQL_2026"] == sql
    assert _model_metric_names(document) == []


def test_a_measure_that_reads_another_table_stays_at_model_level():
    model = _model([_measure("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])")])
    document = _build(model)
    assert _model_metric_names(document) == ["Mixed"]
    sql = _dialects(document["metrics"][0])["OSSIE_SQL_2026"]
    assert "Sales.Amount" in sql and "Customer.Discount" in sql
    assert "metrics" not in _dataset(document, "Sales")


def test_a_measure_on_a_measure_table_stays_at_model_level():
    # The home table is not a dataset, so there is no dataset to scope it to.
    model = _model(measure_table_measures=[_measure("Revenue", "SUM(Sales[Amount])")])
    document = _build(model)
    assert _model_metric_names(document) == ["Revenue"]
    assert _dialects(document["metrics"][0])["OSSIE_SQL_2026"] == "SUM(Sales.Amount)"


@pytest.mark.parametrize(
    "dax",
    [
        # A constant, arithmetic on literals, and a blank: no field, no aggregate.
        "1000000",
        "1 + 2 * 3",
        "BLANK()",
        # A conditional whose branches are constants: the condition reads no field.
        "SWITCH(TRUE(), 1 > 0, 5, 0)",
        "IF(1 > 0, 5, 0)",
        "VAR Limit = 5 RETURN Limit",
        # A reference to a constant measure, directly and through arithmetic.
        "[Target]",
        "[Target] * 2",
    ],
)
def test_a_measure_that_reads_no_field_stays_at_model_level(dax):
    # The constant is a model-level metric too, so the dataset has no metrics of its own.
    model = _model([_measure("Target", "1000000"), _measure("M", dax)])
    document = _build(model)
    assert _model_metric_names(document) == ["Target", "M"]
    assert not _dataset(document, "Sales").get("metrics")


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        # Aggregate arithmetic and a conditional over an aggregate still read the table.
        ("SUM(Sales[Amount]) + 1", "COALESCE(SUM(Amount), 0) + 1"),
        ("IF(SUM(Sales[Quantity]) > 1, 1, 0)",
         "CASE WHEN COALESCE(SUM(Quantity), 0) > 1 THEN 1 ELSE 0 END"),
        ("SWITCH(TRUE(), SUM(Sales[Quantity]) > 1, 5, 0)",
         "CASE WHEN COALESCE(SUM(Quantity), 0) > 1 THEN 5 ELSE 0 END"),
    ],
)
def test_an_aggregate_with_literals_around_it_is_scoped(dax, sql):
    document = _build(_model([_measure("M", dax)]))
    assert _dialects(_dataset_metric(document, "Sales", "M"))["OSSIE_SQL_2026"] == sql
    assert _model_metric_names(document) == []


@pytest.mark.parametrize("translate_dax", [False, True])
def test_an_untranslated_measure_stays_at_model_level(translate_dax):
    # COUNTROWS is not translated; without --translate-dax nothing is. DAX alone says
    # nothing that a non-DAX reader can use, so the measure is not moved.
    model = _model([
        _measure("Rows", "COUNTROWS(Sales)"),
        _measure("Revenue", "SUM(Sales[Amount])"),
    ])
    document = _build(model, translate_dax=translate_dax)
    expected = ["Rows"] if translate_dax else ["Rows", "Revenue"]
    assert _model_metric_names(document) == expected


def test_a_measure_named_like_a_field_of_its_table_stays_at_model_level():
    # Fields and dataset-scoped metrics share one namespace in a dataset.
    model = _model([_measure("Amount Total", "SUM(Sales[Amount])")], sales_columns=[
        {"name": "Amount", "dataType": "decimal", "sourceColumn": "Amount"},
        {"name": "Amount Total", "dataType": "decimal", "sourceColumn": "Amount Total"},
    ])
    document = _build(model)
    assert _model_metric_names(document) == ["Amount Total"]


@pytest.mark.parametrize(("column", "scoped"), [("Order", False), ("Date", True)])
def test_a_field_named_like_a_reserved_word_keeps_the_metric_at_model_level(column, scoped):
    # ORDER is reserved in the OSSIE_SQL_2026 grammar, so it cannot be written bare;
    # DATE is a non-reserved word and is a valid name.
    model = _model([_measure("Top", f"MAX(Sales[{column}])")], sales_columns=[
        {"name": column, "dataType": "int64", "sourceColumn": column},
    ])
    document = _build(model)
    if scoped:
        assert _dialects(_dataset_metric(document, "Sales", "Top"))["OSSIE_SQL_2026"] == (
            f"MAX({column})"
        )
    else:
        assert _model_metric_names(document) == ["Top"]


@pytest.mark.parametrize(
    ("column", "scoped"),
    [
        # The SQL parser reads these as a function or a literal, not a column, so only the
        # grammar's reserved words decide: CURRENT_DATE, NULL, TRUE, case-insensitively.
        ("Current_Date", False),
        ("Null", False),
        ("True", False),
        ("cUrReNt_TiMeStAmP", False),
        # A name that only starts with a reserved word is an ordinary field name.
        ("Current_Date_Key", True),
    ],
)
def test_a_field_named_like_a_grammar_keyword_is_decided_by_the_grammar(column, scoped):
    # DISTINCTCOUNT of a keyword-named column beside another column is the reported bug:
    # the bare name would read the keyword, so the measure must stay at model level.
    model = _model([
        _measure("Per Day", f"DIVIDE(SUM(Sales[Amount]), DISTINCTCOUNT(Sales[{column}]))"),
    ], sales_columns=[
        {"name": "Amount", "dataType": "decimal", "sourceColumn": "Amount"},
        {"name": column, "dataType": "int64", "sourceColumn": column},
    ])
    document = _build(model)
    if scoped:
        metric = _dataset_metric(document, "Sales", "Per Day")
        assert f"COUNT(DISTINCT {column})" in _dialects(metric)["OSSIE_SQL_2026"]
        assert _model_metric_names(document) == []
    else:
        assert _model_metric_names(document) == ["Per Day"]
        assert f"Sales.{column}" in _dialects(document["metrics"][0])["OSSIE_SQL_2026"]
        assert not _dataset(document, "Sales").get("metrics")


def test_a_datediff_that_reads_only_its_table_is_a_metric_of_that_dataset():
    # The DAY unit is a keyword of the translated SQL, not a column, so it does not keep
    # the measure at model level. The BLANK-safe COALESCE form is the one the translator takes.
    model = _model([
        _measure(
            "Lead Days",
            "DATEDIFF(COALESCE(MIN(Sales[OrderDate]), DATE(2020, 1, 1)), "
            "COALESCE(MAX(Sales[ShipDate]), DATE(2020, 1, 1)), DAY)",
        ),
    ], sales_columns=[
        {"name": "OrderDate", "dataType": "dateTime", "sourceColumn": "OrderDate"},
        {"name": "ShipDate", "dataType": "dateTime", "sourceColumn": "ShipDate"},
    ])
    document = _build(model)
    assert _model_metric_names(document) == []
    sql = _dialects(_dataset_metric(document, "Sales", "Lead Days"))["OSSIE_SQL_2026"]
    assert sql.startswith("DATEDIFF(day, COALESCE(MIN(OrderDate)")


def test_round_trip_puts_the_measure_back_on_its_table_unchanged():
    model = _model([
        _measure("Revenue", "SUM(Sales[Amount])"),
        _measure("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])"),
    ])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        back = convert_ossie_to_semantic_model(dump_yaml(_build(model)))
    tables = {t["name"]: t for t in back["model"]["tables"]}
    # Dataset-scoped metrics are exported before model-level ones, so within a table the
    # scoped measures come first; the expressions are unchanged.
    assert [(m["name"], m["expression"]) for m in tables["Sales"]["measures"]] == [
        ("Revenue", "SUM(Sales[Amount])"),
        ("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])"),
    ]
    assert not tables["Customer"].get("measures")


def test_the_scoped_document_passes_the_ossie_validator():
    repo_root = Path(__file__).resolve().parents[2]
    validator_path = next(
        (
            candidate
            for candidate in (
                repo_root / ".ossie-microsoft-spec" / "validation" / "validate.py",
                repo_root / "ossie" / "validation" / "validate.py",
            )
            if candidate.exists()
        ),
        None,
    )
    if validator_path is None:
        pytest.skip("ossie validator not found")
    spec = importlib.util.spec_from_file_location("_ossie_validate_scoped", validator_path)
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    model = _model([
        _measure("Revenue", "SUM(Sales[Amount])"),
        _measure("Per Unit", "DIVIDE([Revenue], SUM(Sales[Quantity]))"),
        _measure("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])"),
    ])
    document = _build(model)
    assert [m["name"] for m in _dataset(document, "Sales")["metrics"]] == ["Revenue", "Per Unit"]
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = [
        err for err in validator.validate_document(document, schema)
        if not isinstance(err, validator.ValidationWarning)
    ]
    assert errors == []
