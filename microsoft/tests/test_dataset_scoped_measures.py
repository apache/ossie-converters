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

import copy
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


def _load_validator():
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
    return validator


def _hard_errors(validator, document):
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return [
        err for err in validator.validate_document(document, schema)
        if not isinstance(err, validator.ValidationWarning)
    ]


def _scope_errors(validator, document):
    """Metric Scoping rules 1 and 2 on each dataset-scoped metric's OSSIE_SQL_2026 text.

    The pinned validator checks scoping only for a portable top-level ``sql``, and reads an
    OSSIE_SQL_2026 entry under ``nonportable_dialects`` as opaque, so the translation is
    checked here in the portable form it is written in.
    """
    portable = copy.deepcopy(document)
    for dataset in portable["datasets"]:
        for metric in dataset.get("metrics") or []:
            metric["expression"] = {"sql": _dialects(metric)["OSSIE_SQL_2026"]}
    return validator.validate_metric_scoping(portable)


def test_the_scoped_document_passes_the_ossie_validator():
    validator = _load_validator()
    model = _model([
        _measure("Revenue", "SUM(Sales[Amount])"),
        _measure("Per Unit", "DIVIDE([Revenue], SUM(Sales[Quantity]))"),
        _measure("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])"),
    ])
    document = _build(model)
    assert [m["name"] for m in _dataset(document, "Sales")["metrics"]] == ["Revenue", "Per Unit"]
    assert _hard_errors(validator, document) == []


_SALES_WITH_REGION = [
    {"name": "Amount", "dataType": "decimal", "sourceColumn": "Amount"},
    {"name": "Quantity", "dataType": "int64", "sourceColumn": "Quantity"},
    {"name": "Price", "dataType": "double", "sourceColumn": "Price"},
    {"name": "Region", "dataType": "string", "sourceColumn": "Region"},
]


# A filter condition on the measure's own table is written by single-part name, as the
# rest of a dataset-scoped metric is; a condition on another table keeps the measure at
# model level, since the spec's rule 1 forbids a dataset-scoped metric to read another dataset.
_OWN_TABLE_FILTERS = [
    ('CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Sales[Region] = "West"))',
     "(SUM(Amount) FILTER (WHERE COALESCE(Region, '') ILIKE 'West'))"),
    ('CALCULATE(SUM(Sales[Amount]), FILTER(Sales, Sales[Region] = "West"))',
     "(SUM(Amount) FILTER (WHERE COALESCE(Region, '') ILIKE 'West'))"),
    ('SUMX(FILTER(Sales, Sales[Region] = "West" && Sales[Quantity] > 1), Sales[Price])',
     "(SUM(Price) FILTER (WHERE COALESCE(Region, '') ILIKE 'West' AND COALESCE(Quantity, 0) > 1))"),
    ('AVERAGEX(FILTER(Sales, NOT(Sales[Region] = "West")), Sales[Amount])',
     "(AVG(Amount) FILTER (WHERE NOT COALESCE(Region, '') ILIKE 'West'))"),
    ('CALCULATE(SUM(Sales[Amount]), FILTER(Sales, Sales[Quantity] = BLANK()))',
     "(SUM(Amount) FILTER (WHERE COALESCE(Quantity, 0) = COALESCE(NULL, 0)))"),
    ('CALCULATE(CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Sales[Quantity] > 1)), '
     'KEEPFILTERS(Sales[Region] = "West"))',
     "(SUM(Amount) FILTER (WHERE COALESCE(Region, '') ILIKE 'West' AND "
     "COALESCE(Quantity, 0) > 1))"),
    # The table named in quotes, and two filter arguments on one aggregate.
    ("CALCULATE(SUM('Sales'[Amount]), FILTER('Sales', 'Sales'[Region] = \"West\"))",
     "(SUM(Amount) FILTER (WHERE COALESCE(Region, '') ILIKE 'West'))"),
    ('CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Sales[Region] = "West"), '
     'KEEPFILTERS(Sales[Quantity] > 1))',
     "(SUM(Amount) FILTER (WHERE COALESCE(Region, '') ILIKE 'West' AND "
     "COALESCE(Quantity, 0) > 1))"),
    # A constant next to an aggregate: the aggregate reads the table, so the measure is
    # scoped; the constant keeps no filter, since a constant does not depend on the context.
    ('CALCULATE(1000000, KEEPFILTERS(Sales[Region] = "West")) + SUM(Sales[Amount])',
     "1000000 + COALESCE(SUM(Amount), 0)"),
]


@pytest.mark.parametrize(("dax", "sql"), _OWN_TABLE_FILTERS)
def test_a_filter_on_the_own_table_is_a_metric_of_that_dataset_with_single_part_names(dax, sql):
    document = _build(_model([_measure("West Sales", dax)], sales_columns=_SALES_WITH_REGION))
    assert _model_metric_names(document) == []
    assert _dialects(_dataset_metric(document, "Sales", "West Sales"))["OSSIE_SQL_2026"] == sql
    assert _scope_errors(_load_validator(), document) == []


@pytest.mark.parametrize(
    "dax",
    [
        'CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Customer[Discount] > 0))',
        'CALCULATE(SUM(Sales[Amount]), FILTER(Sales, Customer[Discount] > 0))',
        'SUMX(FILTER(Sales, Sales[Quantity] > 1 && Customer[Discount] > 0), Sales[Amount])',
        'CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Sales[Region] = "West" && '
        'Customer[Discount] > 0))',
    ],
)
def test_a_filter_on_another_table_stays_at_model_level(dax):
    document = _build(_model([_measure("Cross", dax)], sales_columns=_SALES_WITH_REGION))
    assert _model_metric_names(document) == ["Cross"]
    assert "metrics" not in _dataset(document, "Sales")
    # The translator refuses a filter on another table, so the measure keeps its DAX at model
    # level and nothing is written by single-part name.
    dialects = _dialects(document["metrics"][0])
    assert dialects == {"DAX": dax}


# A constant does not aggregate the table, so a filter on it (the column is read by the
# filter, not by the expression) does not make it a dataset-scoped metric. Each form pins
# a different route into the filter: KEEPFILTERS, FILTER with a bare or a quoted table,
# several filter arguments, and arithmetic on the constant.
_CONSTANTS_UNDER_OWN_FILTERS = [
    ('CALCULATE(1000000, KEEPFILTERS(Sales[Region] = "West"))', "1000000"),
    ('CALCULATE(1000000, FILTER(Sales, Sales[Region] = "West"))', "1000000"),
    ("CALCULATE(1000000, FILTER('Sales', 'Sales'[Region] = \"West\"))", "1000000"),
    ('CALCULATE(1000000, KEEPFILTERS(Sales[Region] = "West"), KEEPFILTERS(Sales[Quantity] > 1))',
     "1000000"),
    ('CALCULATE(1000000 * 2, KEEPFILTERS(Sales[Region] = "West"))', "1000000 * 2"),
]


@pytest.mark.parametrize(("dax", "sql"), _CONSTANTS_UNDER_OWN_FILTERS)
def test_a_constant_under_a_filter_on_its_own_table_stays_at_model_level(dax, sql):
    document = _build(_model([_measure("West Target", dax)], sales_columns=_SALES_WITH_REGION))
    assert _model_metric_names(document) == ["West Target"]
    assert not _dataset(document, "Sales").get("metrics")
    assert _dialects(document["metrics"][0])["OSSIE_SQL_2026"] == sql


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ('CALCULATE(1000000, KEEPFILTERS(Customer[Discount] > 0))', "1000000"),
        ('CALCULATE(1000000, FILTER(Customer, Customer[Discount] > 0))', "1000000"),
    ],
)
def test_a_constant_under_a_filter_on_another_table_stays_at_model_level(dax, sql):
    document = _build(_model([_measure("Other Target", dax)], sales_columns=_SALES_WITH_REGION))
    assert _model_metric_names(document) == ["Other Target"]
    assert not _dataset(document, "Sales").get("metrics")
    assert _dialects(document["metrics"][0])["OSSIE_SQL_2026"] == sql


def test_a_filtered_measure_passes_the_ossie_validator():
    validator = _load_validator()
    model = _model(sales_columns=_SALES_WITH_REGION, sales_measures=[
        _measure("Revenue", "SUM(Sales[Amount])"),
        _measure(
            "West Sales",
            'CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Sales[Region] = "West"))',
        ),
        _measure("Big Orders", "SUMX(FILTER(Sales, Sales[Quantity] > 1), Sales[Price])"),
        _measure(
            "Cross",
            "CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Customer[Discount] > 0))",
        ),
    ])
    document = _build(model)
    assert [m["name"] for m in _dataset(document, "Sales")["metrics"]] == [
        "Revenue", "West Sales", "Big Orders",
    ]
    assert _model_metric_names(document) == ["Cross"]
    assert _hard_errors(validator, document) == []
    assert _scope_errors(validator, document) == []
