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

from ossie_microsoft._report import collect_entries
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
    entries = metric["expression"].get("nonportable_dialects", [])
    return {e["dialect"]: e["expression"] for e in entries}


def _sql(metric):
    """The portable translation, the top-level `sql` of the expression."""
    return metric["expression"].get("sql")


def test_a_measure_that_reads_only_its_table_is_a_metric_of_that_dataset():
    document = _build(_model([_measure("Revenue", "SUM(Sales[Amount])")]))
    assert _model_metric_names(document) == []
    metric = _dataset_metric(document, "Sales", "Revenue")
    # Single-part field names, as the spec requires of a dataset-scoped metric, and the
    # DAX kept next to the translation.
    assert _sql(metric) == "SUM(Amount)"
    assert _dialects(metric) == {"DAX": "SUM(Sales[Amount])"}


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
    assert _sql(_dataset_metric(document, "Sales", "M")) == sql
    assert _model_metric_names(document) == []


def test_a_measure_that_reads_another_table_stays_at_model_level():
    model = _model([_measure("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])")])
    document = _build(model)
    assert _model_metric_names(document) == ["Mixed"]
    sql = _sql(document["metrics"][0])
    assert "Sales.Amount" in sql and "Customer.Discount" in sql
    assert "metrics" not in _dataset(document, "Sales")


def test_a_measure_on_a_measure_table_stays_at_model_level():
    # The home table is not a dataset, so there is no dataset to scope it to.
    model = _model(measure_table_measures=[_measure("Revenue", "SUM(Sales[Amount])")])
    document = _build(model)
    assert _model_metric_names(document) == ["Revenue"]
    assert _sql(document["metrics"][0]) == "SUM(Sales.Amount)"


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
    assert _sql(_dataset_metric(document, "Sales", "M")) == sql
    assert _model_metric_names(document) == []


@pytest.mark.parametrize("translate_dax", [False, True])
def test_an_untranslated_measure_stays_at_model_level(translate_dax):
    # COUNTBLANK is not translated; without --translate-dax nothing is. DAX alone says
    # nothing that a non-DAX reader can use, so the measure is not moved.
    model = _model([
        _measure("Blanks", "COUNTBLANK(Sales[Amount])"),
        _measure("Revenue", "SUM(Sales[Amount])"),
    ])
    document = _build(model, translate_dax=translate_dax)
    expected = ["Blanks"] if translate_dax else ["Blanks", "Revenue"]
    assert _model_metric_names(document) == expected


def test_a_measure_named_like_a_field_of_its_table_stays_at_model_level():
    # Fields and dataset-scoped metrics share one namespace in a dataset.
    model = _model([_measure("Amount Total", "SUM(Sales[Amount])")], sales_columns=[
        {"name": "Amount", "dataType": "decimal", "sourceColumn": "Amount"},
        {"name": "Amount Total", "dataType": "decimal", "sourceColumn": "Amount Total"},
    ])
    document = _build(model)
    assert _model_metric_names(document) == ["Amount Total"]


@pytest.mark.parametrize("column", ["Order", "ORDER", "Select", "Null"])
def test_a_field_named_like_a_reserved_word_keeps_the_measure_at_model_level(column):
    # A reserved word cannot be written bare, and a quoted single-part name does not validate
    # in a dataset-scoped metric. The measure stays model-level, where the qualified, quoted
    # reference is the form that validates.
    model = _model([_measure("Top", f"MAX(Sales[{column}])")], sales_columns=[
        {"name": column, "dataType": "int64", "sourceColumn": column},
    ])
    document = _build(model)
    assert not _dataset(document, "Sales").get("metrics")
    assert _model_metric_names(document) == ["Top"]
    assert _sql(document["metrics"][0]) == f'MAX(Sales."{column}")'


def test_a_non_reserved_word_field_stays_bare_in_a_dataset_metric():
    # DATE is a non-reserved word, written bare, so the measure stays dataset-scoped.
    model = _model([_measure("Last", "MAX(Sales[Date])")], sales_columns=[
        {"name": "Date", "dataType": "dateTime", "sourceColumn": "Date"},
    ])
    document = _build(model)
    assert _model_metric_names(document) == []
    assert _sql(_dataset_metric(document, "Sales", "Last")) == "MAX(Date)"


@pytest.mark.parametrize(
    ("column", "reserved"),
    [
        # The SQL parser reads these as a function or a literal, not a column: the grammar's
        # reserved words, case-insensitively. They keep the measure at model level.
        ("Current_Date", True),
        ("Null", True),
        ("True", True),
        ("cUrReNt_TiMeStAmP", True),
        # A name that only starts with a reserved word is an ordinary field name.
        ("Current_Date_Key", False),
    ],
)
def test_a_field_named_like_a_grammar_keyword_decides_the_level_of_the_measure(column, reserved):
    model = _model([
        _measure("Per Day", f"DIVIDE(SUM(Sales[Amount]), DISTINCTCOUNT(Sales[{column}]))"),
    ], sales_columns=[
        {"name": "Amount", "dataType": "decimal", "sourceColumn": "Amount"},
        {"name": column, "dataType": "int64", "sourceColumn": column},
    ])
    document = _build(model)
    if reserved:
        assert _model_metric_names(document) == ["Per Day"]
        assert f'COUNT(DISTINCT Sales."{column}")' in _sql(document["metrics"][0])
    else:
        assert _model_metric_names(document) == []
        assert f"COUNT(DISTINCT {column})" in _sql(_dataset_metric(document, "Sales", "Per Day"))


_RESERVED_AND_SPACED_COLUMNS = [
    {"name": "Amount", "dataType": "decimal", "sourceColumn": "Amount"},
    {"name": "Order", "dataType": "decimal", "sourceColumn": "Order"},
    {"name": "Region", "dataType": "string", "sourceColumn": "Region"},
    {"name": "Gross Sales", "dataType": "decimal", "sourceColumn": "Gross Sales"},
]


@pytest.mark.parametrize(
    "dax",
    [
        # The aggregate reads a field that needs quotes.
        "SUM(Sales[Order])",
        "SUM(Sales[Gross Sales])",
        # The filter reads one, the aggregate an ordinary field.
        "CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Sales[Order] = 5))",
        "CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Sales[Gross Sales] = 5))",
        # The aggregate and the filter both read one.
        "CALCULATE(SUM(Sales[Order]), KEEPFILTERS(Sales[Order] = 5))",
        # The aggregate and the filter read different fields that need quotes.
        "CALCULATE(SUM(Sales[Gross Sales]), KEEPFILTERS(Sales[Order] = 5))",
    ],
)
def test_a_measure_reading_a_field_that_needs_quotes_stays_at_model_level(dax):
    validator = _load_validator()
    columns = copy.deepcopy(_RESERVED_AND_SPACED_COLUMNS)
    model = _model([_measure("Measure", dax)], sales_columns=columns)
    document = _build(model)
    assert _model_metric_names(document) == ["Measure"]
    assert not _dataset(document, "Sales").get("metrics")
    sql = _sql(document["metrics"][0])
    assert 'Sales."Order"' in sql or 'Sales."Gross Sales"' in sql
    assert _scope_errors(validator, document) == []
    assert _hard_errors(validator, document) == []


def test_ordinary_fields_beside_a_quoted_one_keep_the_measure_dataset_scoped():
    # The control for the test above: the same table, with a filter on an ordinary field.
    validator = _load_validator()
    dax = 'CALCULATE(SUM(Sales[Amount]), KEEPFILTERS(Sales[Region] = "EU"))'
    columns = copy.deepcopy(_RESERVED_AND_SPACED_COLUMNS)
    model = _model([_measure("EU Sales", dax)], sales_columns=columns)
    document = _build(model)
    assert _model_metric_names(document) == []
    assert _sql(_dataset_metric(document, "Sales", "EU Sales")).startswith("(SUM(Amount) FILTER")
    assert _scope_errors(validator, document) == []
    assert _hard_errors(validator, document) == []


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
    sql = _sql(_dataset_metric(document, "Sales", "Lead Days"))
    assert sql.startswith("DATEDIFF(day, COALESCE(MIN(OrderDate)")


@pytest.mark.parametrize(
    ("dax", "sql"),
    [
        ("[Orders]", "NULLIF(COUNT(*), 0)"),
        ("[Orders] * 2", "NULLIF(COUNT(*), 0) * 2"),
        (
            "SUM(Sales[Amount]) + [Orders]",
            "CASE WHEN SUM(Amount) IS NULL AND NULLIF(COUNT(*), 0) IS NULL THEN NULL ELSE "
            "COALESCE(SUM(Amount), 0) + COALESCE(NULLIF(COUNT(*), 0), 0) END",
        ),
    ],
)
def test_a_measure_that_reads_a_row_count_by_reference_is_scoped_like_the_inline_row_count(
    dax, sql
):
    # [Orders] is COUNTROWS of Sales. A measure that reads it by reference counts the rows of
    # its own table through the translator's expansion, so it is scoped like the inline form,
    # as [Rows] * 2 is in test_a_row_count_of_its_table_is_a_metric_of_that_dataset. The gate
    # still holds for every other measure.
    model = _model([_measure("Orders", "COUNTROWS(Sales)"), _measure("M", dax)])
    document = _build(model)
    assert _model_metric_names(document) == []
    assert _sql(_dataset_metric(document, "Sales", "M")) == sql
    assert _dialects(_dataset_metric(document, "Sales", "M")) == {"DAX": dax}


def test_a_reference_to_a_row_count_of_another_table_stays_at_model_level():
    # The row count is of Customer, so the measure reads another table: the gate and the
    # translation both refuse it, and it stays a model-level metric as DAX.
    model = _model([
        _measure("Customers", "COUNTROWS(Customer)"),
        _measure("M", "[Customers] * SUM(Sales[Amount])"),
    ])
    document = _build(model)
    assert "M" in _model_metric_names(document)
    assert _dialects(next(m for m in document["metrics"] if m["name"] == "M")) == {
        "DAX": "[Customers] * SUM(Sales[Amount])"
    }


def test_round_trip_puts_the_measure_back_on_its_table_unchanged():
    model = _model([
        _measure("Revenue", "SUM(Sales[Amount])"),
        _measure("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])"),
    ])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        back = convert_ossie_to_semantic_model(dump_yaml(_build(model)))
    tables = {t["name"]: t for t in back["model"]["tables"]}
    assert [(m["name"], m["expression"]) for m in tables["Sales"]["measures"]] == [
        ("Revenue", "SUM(Sales[Amount])"),
        ("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])"),
    ]
    assert not tables["Customer"].get("measures")


def _measure_names(back):
    return {
        table["name"]: [m["name"] for m in table.get("measures") or []]
        for table in back["model"]["tables"]
    }


def _round_trip(model, translate_dax=True):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return convert_ossie_to_semantic_model(dump_yaml(_build(model, translate_dax)))


def _interleaved_model():
    """Scoped and model-level measures interleaved on two tables, plus an excluded one."""
    sales = [
        _measure("Revenue", "SUM(Sales[Amount])"),
        _measure("Mixed", "SUM(Sales[Amount]) - SUM(Customer[Discount])"),
        {"name": "Hidden Units", "expression": "SUM(Sales[Quantity])", "isHidden": True,
         "displayFolder": "Volume"},
        _measure("Constant", "1"),
        {"name": "No Expression", "expression": ""},
        _measure("Per Unit", "DIVIDE([Revenue], SUM(Sales[Quantity]))"),
        _measure("Last Price", "MAX(Sales[Price])"),
    ]
    customer = [
        _measure("Avg Discount", "AVERAGE(Customer[Discount])"),
        _measure("Sales Less Discount", "SUM(Sales[Amount]) - SUM(Customer[Discount])"),
        _measure("Max Discount", "MAX(Customer[Discount])"),
    ]
    model = _model(sales)
    model["model"]["tables"][1]["measures"] = customer
    return model


def test_round_trip_keeps_the_measure_order_of_every_table():
    model = _interleaved_model()
    back = _round_trip(model)
    assert _measure_names(back) == {
        "Sales": [
            "Revenue", "Mixed", "Hidden Units", "Constant", "No Expression", "Per Unit",
            "Last Price",
        ],
        "Customer": ["Avg Discount", "Sales Less Discount", "Max Discount"],
    }
    # The translation is what moved the scoped measures, so the order is checked where
    # it can differ: the document really has both kinds on Sales.
    document = _build(model)
    assert [m["name"] for m in _dataset(document, "Sales")["metrics"]] == [
        "Revenue", "Hidden Units", "Per Unit", "Last Price",
    ]
    assert _model_metric_names(document) == ["Mixed", "Constant", "Sales Less Discount"]


def test_measure_order_holds_with_a_measure_table_and_without_translation():
    model = _interleaved_model()
    model["model"]["tables"].append({
        "name": "_Measures",
        "measures": [
            _measure("Grand Total", "1 + 1"),
            _measure("Revenue Copy", "SUM(Sales[Amount])"),
        ],
    })
    plain = _round_trip(model, translate_dax=False)
    translated = _round_trip(model)
    assert _measure_names(translated) == _measure_names(plain)
    assert _measure_names(translated)["_Measures"] == ["Grand Total", "Revenue Copy"]


def test_round_trip_does_not_write_the_measure_position_into_the_measure():
    back = _round_trip(_interleaved_model())
    for table in back["model"]["tables"]:
        for measure in table.get("measures") or []:
            assert "tableIndex" not in measure, measure


@pytest.mark.parametrize("table_index", ["x", -1])
def test_a_measure_position_that_is_not_a_table_index_is_ignored(table_index):
    document = _build(_interleaved_model())
    last_price = _dataset_metric(document, "Sales", "Last Price")
    for ext in last_price["nonportable_extensions"]:
        if ext.get("vendor_name") == "POWER_BI":
            ext["data"]["tableIndex"] = table_index
    back = convert_ossie_to_semantic_model(dump_yaml(document))
    # Last Price has no position, so it keeps the slot it was attached to (after the
    # measures that have one), and the measures that have a position stay in source order.
    assert _measure_names(back)["Sales"] == [
        "Revenue", "Mixed", "Hidden Units", "Last Price", "No Expression", "Constant", "Per Unit",
    ]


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
    """Metric Scoping rules 1 and 2 on each dataset-scoped metric's portable ``sql``.

    The pinned validator checks scoping only for a portable top-level ``sql``, so the
    translation is checked here in the form it is written in.
    """
    portable = copy.deepcopy(document)
    for dataset in portable["datasets"]:
        for metric in dataset.get("metrics") or []:
            metric["expression"] = {"sql": _sql(metric)}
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
    assert _sql(_dataset_metric(document, "Sales", "West Sales")) == sql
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
    assert _sql(document["metrics"][0]) == sql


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
    assert _sql(document["metrics"][0]) == sql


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


# A row count (COUNTROWS) of the measure's own table has no model-level form: COUNT(*) reads
# no dataset, so it is translated only as its dataset's metric.


def _all_diagnostics(validator, document):
    """Every diagnostic the Ossie validator gives, warnings included."""
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return [str(message) for message in validator.validate_document(document, schema)]


def test_a_row_count_of_its_table_is_a_metric_of_that_dataset():
    document = _build(_model([
        _measure("Rows", "COUNTROWS(Sales)"),
        _measure("Big Rows", "COUNTROWS(FILTER(Sales, Sales[Quantity] > 1))"),
        _measure("Twice Rows", "[Rows] * 2"),
    ]))
    assert _model_metric_names(document) == []
    assert _sql(_dataset_metric(document, "Sales", "Rows")) == "NULLIF(COUNT(*), 0)"
    assert _sql(_dataset_metric(document, "Sales", "Big Rows")) == (
        "NULLIF((COUNT(*) FILTER (WHERE COALESCE(Quantity, 0) > 1)), 0)"
    )
    assert _sql(_dataset_metric(document, "Sales", "Twice Rows")) == "NULLIF(COUNT(*), 0) * 2"
    # The DAX stays next to the translation, as for every scoped measure.
    assert _dialects(_dataset_metric(document, "Sales", "Rows")) == {"DAX": "COUNTROWS(Sales)"}


def test_a_scoped_row_count_is_not_reported_as_kept_as_dax(caplog):
    with caplog.at_level("WARNING"):
        _build(_model([_measure("Rows", "COUNTROWS(Sales)")]))
    assert "kept as-is" not in caplog.text


def test_a_scoped_row_count_passes_the_ossie_validator_with_no_scope_diagnostic():
    validator = _load_validator()
    document = _build(_model([
        _measure("Rows", "COUNTROWS(Sales)"),
        _measure("Big Rows", "COUNTROWS(FILTER(Sales, Sales[Quantity] > 1))"),
        _measure("West Rows", 'CALCULATE(COUNTROWS(Sales), KEEPFILTERS(Sales[Region] = "West"))'),
    ], sales_columns=_SALES_WITH_REGION))
    diagnostics = _all_diagnostics(validator, document)
    assert [d for d in diagnostics if "[Scope]" in d] == []
    assert diagnostics == []
    assert _scope_errors(validator, document) == []


@pytest.mark.parametrize(
    "dax",
    [
        # Another table: the row count reads its rows, not the measure's.
        "COUNTROWS(Customer)",
        "COUNTROWS(FILTER(Customer, Customer[Discount] > 0))",
        "CALCULATE(COUNTROWS(Sales), KEEPFILTERS(Customer[Discount] > 0))",
        # A table expression, which is not the table itself.
        "COUNTROWS(ALL(Sales))",
    ],
)
def test_a_row_count_of_another_table_stays_at_model_level(dax):
    validator = _load_validator()
    document = _build(_model([_measure("Other Rows", dax)], sales_columns=_SALES_WITH_REGION))
    assert _model_metric_names(document) == ["Other Rows"]
    assert not _dataset(document, "Sales").get("metrics")
    assert _dialects(document["metrics"][0]) == {"DAX": dax}
    assert _hard_errors(validator, document) == []


def test_a_row_count_named_like_a_field_of_its_table_stays_at_model_level():
    # The name is taken by a field of the dataset, so the metric cannot be dataset-scoped. It
    # must not become a model-level metric with bare `COUNT(*)` either: a model-level metric
    # has no grain for it, so it stays DAX.
    validator = _load_validator()
    document = _build(_model([_measure("Amount", "COUNTROWS(Sales)")]))
    assert _model_metric_names(document) == ["Amount"]
    assert _dialects(document["metrics"][0]) == {"DAX": "COUNTROWS(Sales)"}
    assert _hard_errors(validator, document) == []


def test_a_row_count_in_a_measure_table_stays_at_model_level():
    validator = _load_validator()
    model = _model(measure_table_measures=[_measure("Rows", "COUNTROWS(Sales)")])
    document = _build(model)
    assert _model_metric_names(document) == ["Rows"]
    assert _dialects(document["metrics"][0]) == {"DAX": "COUNTROWS(Sales)"}
    assert _hard_errors(validator, document) == []


def test_round_trip_puts_a_row_count_back_on_its_table_unchanged():
    back = _round_trip(_model([_measure("Rows", "COUNTROWS(Sales)")]))
    tables = {t["name"]: t for t in back["model"]["tables"]}
    assert [(m["name"], m["expression"]) for m in tables["Sales"]["measures"]] == [
        ("Rows", "COUNTROWS(Sales)"),
    ]


def test_a_scoped_row_count_after_a_refused_measure_is_reported_as_translated():
    # The refused measure sets a reason; the row count, converted on its own, must not
    # inherit it in the conversion report.
    entries = []
    model = _model([
        _measure("Mixed Rows", "SUM(Sales[Amount]) + COUNTROWS(Customer)"),
        _measure("Rows", "COUNTROWS(Sales)"),
    ])
    with collect_entries(entries):
        _build(model)
    statuses = {e["name"]: e["status"] for e in entries if e.get("kind") == "metric"}
    assert statuses["Rows"] == "translated"
    assert statuses["Mixed Rows"] == "source_dialect"
