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

"""Source-column and declared-field namespaces in exported ThoughtSpot formulas."""

from copy import deepcopy

import pytest
from ossie_thoughtspot import stash
from ossie_thoughtspot.constants import (
    DATASET_STASH_UNSURFACED_COLUMNS,
    FIELD_STASH_FORMULA_ID,
)
from ossie_thoughtspot.ossie_to_thoughtspot import convert
from ossie_thoughtspot.tml_to_ossie import convert as import_tml


def _expression(sql, dialect):
    return (
        {"sql": sql}
        if dialect == "sql"
        else {"nonportable_dialects": [{"dialect": dialect, "expression": sql}]}
    )


def _model(dialect="sql"):
    return {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": "db.sch.orders",
                "fields": [
                    {
                        "name": "amount",
                        "label": "Amount",
                        "datatype": "Decimal",
                        "expression": _expression("raw_amount", dialect),
                    },
                    {
                        "name": "absolute",
                        "datatype": "Decimal",
                        "expression": _expression("ABS(raw_amount)", dialect),
                    },
                ],
                "metrics": [
                    {"name": "total", "expression": _expression("SUM(amount)", dialect)}
                ],
            }
        ],
    }


def _formulas(result):
    return {f["name"]: f for f in result.documents.model.body.get("formulas", [])}


@pytest.mark.parametrize("dialect", ["sql", "ANSI_SQL", "OSSIE_SQL_2026"])
def test_dataset_metrics_and_computed_fields_use_separate_namespaces(dialect):
    model = _model(dialect)
    model["datasets"][0]["metrics"] += [
        {"name": "total_absolute", "expression": _expression("SUM(absolute)", dialect)},
        {
            "name": "total_raw",
            "expression": _expression("SUM(source.raw_amount)", dialect),
        },
    ]
    original = deepcopy(model)
    result = convert(model)
    formulas = _formulas(result)
    assert str(formulas["absolute"]["expr"]) == "abs ( [orders::Amount] )"
    assert str(formulas["total"]["expr"]) == "sum ( [orders::Amount] )"
    assert (
        str(formulas["total_absolute"]["expr"])
        == f"sum ( [{formulas['absolute']['id']}] )"
    )
    assert str(formulas["total_raw"]["expr"]) == "sum ( [orders::Amount] )"
    assert not result.issues.has_errors(), result.issues.as_dicts()
    assert model == original


def test_a_computed_field_shadows_the_same_named_source_column_in_a_metric():
    model = _model()
    ds = model["datasets"][0]
    ds["fields"][1]["name"] = "raw_amount"
    ds["metrics"] = [
        {"name": "computed", "expression": {"sql": "SUM(raw_amount)"}},
        {"name": "physical", "expression": {"sql": "SUM(source.raw_amount)"}},
    ]
    formulas = _formulas(convert(model))
    assert str(formulas["raw_amount"]["expr"]) == "abs ( [orders::Amount] )"
    assert (
        str(formulas["computed"]["expr"]) == f"sum ( [{formulas['raw_amount']['id']}] )"
    )
    assert str(formulas["physical"]["expr"]) == "sum ( [orders::Amount] )"


@pytest.mark.parametrize(
    "expression", ["SUM(AMOUNT)", 'SUM("AMOUNT")', "SUM( SOURCE.raw_amount )"]
)
def test_regular_and_quoted_local_references(expression):
    model = _model()
    model["datasets"][0]["metrics"][0]["expression"] = {"sql": expression}
    assert str(_formulas(convert(model))["total"]["expr"]) == "sum ( [orders::Amount] )"


@pytest.mark.parametrize(
    "expression",
    [
        "SUM(raw_amount)",
        "SUM(other.amount)",
        "SUM(orders.amount)",
        'SUM("amount")',
        "SUM(missing)",
    ],
)
def test_a_metric_cannot_fall_back_to_another_namespace(expression):
    model = _model()
    model["datasets"][0]["metrics"][0]["expression"] = {"sql": expression}
    result = convert(model)
    assert "total" not in _formulas(result)
    assert any(i["code"] == "TS-EXPR-ANSI-UNRESOLVED" for i in result.issues.as_dicts())
    [issue] = [
        i
        for i in result.issues.as_dicts()
        if i["code"] == "TS-MODEL-METRIC-UNTRANSLATABLE"
    ]
    assert issue["object_ref"] == "metric:orders.total"


def test_a_field_named_source_disables_the_reserved_qualifier():
    model = _model()
    model["datasets"][0]["fields"].append(
        {
            "name": "source",
            "datatype": "Decimal",
            "expression": {"sql": "other_raw"},
        }
    )
    model["datasets"][0]["metrics"] = [
        {"name": "local", "expression": {"sql": "SUM(source)"}},
        {"name": "raw", "expression": {"sql": "SUM(source.raw_amount)"}},
    ]
    formulas = _formulas(convert(model))
    assert str(formulas["local"]["expr"]) == "sum ( [orders::source] )"
    assert "raw" not in formulas


def test_same_named_metrics_from_two_datasets_have_distinct_ids_and_correct_operands():
    model = _model()
    other = deepcopy(model["datasets"][0])
    other.update(name="refunds", source="db.sch.refunds")
    model["datasets"].append(other)
    result = convert(model)
    formulas = list(_formulas(result).values())
    assert len({f["id"] for f in formulas}) == len(formulas)
    totals = [str(f["expr"]) for f in formulas if f["name"].startswith("total")]
    assert totals == ["sum ( [orders::Amount] )", "sum ( [refunds::Amount] )"]
    assert any(
        i["code"] == "TS-MODEL-DISPLAY-NAME-COLLISION" for i in result.issues.as_dicts()
    )


def test_a_dataset_metric_preserved_id_is_reserved_before_new_fields():
    model = _model()
    metric = model["datasets"][0]["metrics"][0]
    model["datasets"][0]["metrics"][0] = stash.write_stash(
        metric,
        {FIELD_STASH_FORMULA_ID: "formula_absolute"},
    )
    formulas = _formulas(convert(model))
    assert formulas["total"]["id"] == "formula_absolute"
    assert formulas["absolute"]["id"] != "formula_absolute"


def test_native_formula_wins_over_portable_context_and_survives_an_import_export():
    model = _model()
    metric = model["datasets"][0]["metrics"][0]
    metric["expression"] = {
        "sql": "SUM(missing)",
        "nonportable_dialects": [
            {"dialect": "THOUGHTSPOT", "expression": "sum ( [orders::Amount] )"},
        ],
    }
    exported = convert(model)
    imported = import_tml(exported.documents)
    exported_again = convert(imported.model)
    assert str(_formulas(exported)["total"]["expr"]) == "sum ( [orders::Amount] )"
    assert any(
        str(f["expr"]) == "sum ( [orders::Amount] )"
        for f in _formulas(exported_again).values()
    )


def test_unknown_source_columns_and_unsupported_formulas_are_reported():
    model = _model()
    model["datasets"][0]["fields"][1]["expression"] = {"sql": "ABS(unknown_raw)"}
    model["datasets"][0]["metrics"] = [
        {"name": "missing_field", "expression": {"sql": "SUM(absolute)"}},
        # SIGN is refused, not merely unimplemented: its template returns 0
        # for a NULL input where SQL returns NULL.
        {"name": "unsupported", "expression": {"sql": "SUM(SIGN(amount))"}},
    ]
    result = convert(model)
    assert not _formulas(result)
    assert result.issues.has_errors()


def test_model_metric_names_still_resolve_in_the_global_field_namespace():
    model = _model()
    model["metrics"] = [
        {"name": "global", "expression": {"sql": "SUM(orders.absolute)"}}
    ]
    formulas = _formulas(convert(model))
    assert str(formulas["global"]["expr"]) == f"sum ( [{formulas['absolute']['id']}] )"


@pytest.mark.parametrize("quote", ['"', ""])
def test_source_columns_keep_exact_warehouse_spelling_for_quoted_reads(quote):
    model = _model()
    model["datasets"][0]["fields"][0]["expression"] = {"sql": '"raw_amount"'}
    model["datasets"][0]["fields"][1]["expression"] = {
        "sql": f"ABS({quote}raw_amount{quote})"
    }
    model["datasets"][0]["metrics"] = [
        {
            "name": "raw",
            "expression": {"sql": f"SUM(source.{quote}raw_amount{quote})"},
        }
    ]
    formulas = _formulas(convert(model))
    assert str(formulas["absolute"]["expr"]) == "abs ( [orders::Amount] )"
    assert str(formulas["raw"]["expr"]) == "sum ( [orders::Amount] )"


def test_nested_scalar_templates_group_the_entire_translated_argument():
    model = _model()
    model["datasets"][0]["fields"][1]["expression"] = {"sql": "ABS(ABS(raw_amount))"}
    expression = str(_formulas(convert(model))["absolute"]["expr"])
    assert expression == "abs ( (abs ( [orders::Amount] )) )"


def test_scalar_rows_with_unverified_null_semantics_stay_unsupported():
    model = _model()
    model["datasets"][0]["fields"][1]["expression"] = {"sql": "SIGN(raw_amount)"}
    result = convert(model)
    assert "absolute" not in _formulas(result)
    assert "total" in _formulas(result)
    assert any(i["code"] == "TS-EXPR-ANSI-UNMATCHED" for i in result.issues.as_dicts())


def test_multiple_aliases_of_the_same_source_column_are_one_physical_binding():
    model = _model()
    model["datasets"][0]["fields"].append(
        {
            "name": "second_amount",
            "label": "Second Amount",
            "datatype": "Decimal",
            "expression": {"sql": "raw_amount"},
        }
    )
    model["datasets"][0]["metrics"].append(
        {
            "name": "physical",
            "expression": {"sql": "SUM(source.raw_amount)"},
        }
    )
    result = convert(model)
    formulas = _formulas(result)
    assert str(formulas["absolute"]["expr"]) == "abs ( [orders::Amount] )"
    assert str(formulas["physical"]["expr"]) == "sum ( [orders::Amount] )"
    assert not result.issues.has_errors(), result.issues.as_dicts()


def test_unquoted_source_reads_cannot_choose_between_case_sensitive_columns():
    model = _model()
    model["datasets"][0]["fields"].append(
        {
            "name": "other",
            "datatype": "Decimal",
            "expression": {"sql": '"RAW_AMOUNT"'},
        }
    )
    result = convert(model)
    assert "absolute" not in _formulas(result)
    assert result.issues.has_errors()


@pytest.mark.parametrize(
    "function,native",
    [
        ("ZEROIFNULL", "ifnull ( [orders::Amount] , 0 )"),
        # Not a mirror of the above: ThoughtSpot has no nullif (live-probed
        # se-thoughtspot 2026-10-06), so NULLIFZERO composes a conditional.
        (
            "NULLIFZERO",
            "if ( [orders::Amount] = 0 ) then null else [orders::Amount]",
        ),
    ],
)
@pytest.mark.parametrize("dialect", ["sql", "ANSI_SQL", "OSSIE_SQL_2026"])
def test_existing_null_handling_functions_work_in_all_expression_scopes(
    function, native, dialect
):
    model = _model(dialect)
    model["datasets"][0]["fields"][1]["expression"] = _expression(
        f"{function}(raw_amount)", dialect
    )
    model["datasets"][0]["metrics"][0]["expression"] = _expression(
        f"SUM({function}(amount))", dialect
    )
    model["metrics"] = [
        {
            "name": "global",
            "expression": _expression(f"SUM({function}(orders.amount))", dialect),
        }
    ]
    result = convert(model)
    formulas = _formulas(result)
    assert str(formulas["absolute"]["expr"]) == native
    for name in ("total", "global"):
        assert str(formulas[name]["expr"]) == f"sum ( ({native}) )"
    assert not result.issues.has_errors(), result.issues.as_dicts()


def test_scalar_formula_bindings_preserve_pre_aggregated_measure_siblings():
    model = _model()
    model["datasets"][0]["metrics"] += [
        {"name": "computed", "expression": {"sql": "SUM(absolute)"}},
        {
            "name": "saved",
            "datatype": "Decimal",
            "expression": {"sql": "AGG(source.saved_total)"},
        },
        {"name": "ordinary", "expression": {"sql": "SUM(source.saved_total)"}},
    ]
    result = convert(model)
    formulas = _formulas(result)
    assert (
        str(formulas["computed"]["expr"]) == f"sum ( [{formulas['absolute']['id']}] )"
    )
    columns = {c["name"]: c for c in result.documents.model.body["columns"]}
    assert columns["saved"]["column_id"] == "orders::saved_total"
    assert columns["saved"]["properties"]["aggregation"] == "AGGREGATE"
    assert "saved" not in formulas and "ordinary" not in formulas
    table_columns = {c["name"]: c for c in result.documents.tables[0].body["columns"]}
    assert (
        table_columns["saved_total"]["properties"]["is_pre_aggregated_measure"] is True
    )
    assert any(
        i["code"] == "TS-MODEL-METRIC-UNTRANSLATABLE" for i in result.issues.as_dicts()
    )


def test_ambiguous_source_read_cannot_fall_back_to_a_same_named_formula():
    model = _model()
    fields = model["datasets"][0]["fields"]
    fields.insert(
        1,
        {"name": "other", "datatype": "Decimal", "expression": {"sql": '"RAW_AMOUNT"'}},
    )
    fields.insert(
        2,
        {
            "name": "raw_amount",
            "datatype": "Decimal",
            "expression": {"sql": 'ABS("raw_amount")'},
        },
    )
    result = convert(model)
    formulas = _formulas(result)
    assert "raw_amount" in formulas
    assert "absolute" not in formulas
    assert result.issues.has_errors()


def _issues(result, code):
    return [i for i in result.issues.as_dicts() if i["code"] == code]


@pytest.mark.parametrize("computed_first", [True, False])
def test_a_field_reads_the_same_whichever_order_fields_are_declared_in(computed_first):
    # A field expression refers to source columns, not to other fields, with
    # declared physical fields kept as a legacy fallback. Whether a reference
    # to a computed field resolves must not depend on which is declared first.
    model = _model()
    fields = model["datasets"][0]["fields"]
    reader = {
        "name": "reader",
        "datatype": "Decimal",
        "expression": {"sql": "ABS(absolute)"},
    }
    legacy = {
        "name": "legacy",
        "datatype": "Decimal",
        "expression": {"sql": "ZEROIFNULL(amount)"},
    }
    if computed_first:
        fields += [reader, legacy]
    else:
        fields[0:0] = [legacy, reader]
    result = convert(model)
    formulas = _formulas(result)
    assert "reader" not in formulas
    [untranslatable] = [
        i for i in _issues(result, "TS-MODEL-FIELD-UNTRANSLATABLE")
        if i["object_ref"] == "field:reader"
    ]
    assert untranslatable["severity"] == "ERROR"
    assert str(formulas["legacy"]["expr"]) == "ifnull ( [orders::Amount] , 0 )"
    assert str(formulas["total"]["expr"]) == "sum ( [orders::Amount] )"


@pytest.mark.parametrize("reader_first", [True, False])
def test_a_qualified_field_read_does_not_depend_on_dataset_order(reader_first):
    model = _model()
    refunds = {
        "name": "refunds",
        "source": "db.sch.refunds",
        "fields": [
            {"name": "ref_amount", "label": "Ref Amount", "datatype": "Decimal",
             "expression": {"sql": "raw_refund"}},
            {"name": "ref_abs", "datatype": "Decimal",
             "expression": {"sql": "ABS(raw_refund)"}},
        ],
    }
    model["datasets"][0]["fields"].append(
        {"name": "reader", "datatype": "Decimal",
         "expression": {"sql": "ABS(refunds.ref_abs)"}}
    )
    if reader_first:
        model["datasets"].append(refunds)
    else:
        model["datasets"].insert(0, refunds)
    formulas = _formulas(convert(model))
    assert "ref_abs" in formulas
    assert "reader" not in formulas


def test_metrics_still_read_computed_fields_by_formula_id():
    model = _model()
    model["datasets"][0]["fields"].reverse()
    model["datasets"][0]["metrics"] = [
        {"name": "total_absolute", "expression": {"sql": "SUM(absolute)"}}
    ]
    model["metrics"] = [
        {"name": "global", "expression": {"sql": "SUM(orders.absolute)"}}
    ]
    formulas = _formulas(convert(model))
    absolute_id = formulas["absolute"]["id"]
    assert str(formulas["total_absolute"]["expr"]) == f"sum ( [{absolute_id}] )"
    assert str(formulas["global"]["expr"]) == f"sum ( [{absolute_id}] )"


@pytest.mark.parametrize(
    "expression",
    [{"sql": "ABS(helper)"}, {"sql": "ABS(raw_amount)"}],
)
def test_a_stashed_column_without_a_name_does_not_abort_the_document(expression):
    # `unsurfaced_columns` is restored verbatim, so a hand-edited entry can
    # lack a name. It cannot be referenced; everything else still converts.
    model = _model()
    dataset = model["datasets"][0]
    dataset["fields"][1]["expression"] = expression
    dataset["metrics"].append(
        {"name": "helper_total", "expression": {"sql": "SUM(source.helper)"}}
    )
    model["datasets"][0] = stash.write_stash(
        dataset,
        {DATASET_STASH_UNSURFACED_COLUMNS: [
            {"db_column_name": "helper", "data_type": "INT64"},
        ]},
    )
    result = convert(model)
    formulas = _formulas(result)
    assert "helper_total" not in formulas
    assert str(formulas["total"]["expr"]) == "sum ( [orders::Amount] )"
    if expression["sql"] == "ABS(raw_amount)":
        assert str(formulas["absolute"]["expr"]) == "abs ( [orders::Amount] )"
    else:
        assert "absolute" not in formulas


@pytest.mark.parametrize("name", ["missing", None, ""])
def test_a_field_without_a_usable_name_is_not_a_crash(name):
    # The schema requires a non-empty name, so this document is invalid; it
    # is still converted field by field, as it was before scoped references.
    model = _model()
    unnamed = {"label": "Nameless", "datatype": "Decimal",
               "expression": {"sql": "other_col"}}
    if name != "missing":
        unnamed["name"] = name
    model["datasets"][0]["fields"].append(unnamed)
    model["datasets"][0]["metrics"].append(
        {"name": "raw", "expression": {"sql": "SUM(source.raw_amount)"}}
    )
    result = convert(model)
    formulas = _formulas(result)
    assert str(formulas["total"]["expr"]) == "sum ( [orders::Amount] )"
    assert str(formulas["raw"]["expr"]) == "sum ( [orders::Amount] )"
    assert str(formulas["absolute"]["expr"]) == "abs ( [orders::Amount] )"
    assert "Nameless" in {c["name"] for c in result.documents.model.body["columns"]}


def test_a_dataset_without_a_name_is_not_a_crash():
    model = _model()
    del model["datasets"][0]["name"]
    result = convert(model)
    columns = {c["name"]: c for c in result.documents.model.body["columns"]}
    assert columns["Amount"]["column_id"] == "<unnamed>::Amount"
    assert str(_formulas(result)["absolute"]["expr"]) == "abs ( [<unnamed>::Amount] )"


def test_an_ambiguous_source_read_in_a_metric_is_not_reported_as_undeclared():
    model = _model()
    model["datasets"][0]["fields"].append(
        {"name": "other", "datatype": "Decimal", "expression": {"sql": '"RAW_AMOUNT"'}}
    )
    model["datasets"][0]["metrics"] = [
        {"name": "raw", "expression": {"sql": "SUM(source.raw_amount)"}}
    ]
    result = convert(model)
    assert "raw" not in _formulas(result)
    assert _issues(result, "TS-METRIC-SOURCE-COLUMN-UNDECLARED") == []
    assert _issues(result, "TS-EXPR-ANSI-UNRESOLVED")
    assert _issues(result, "TS-MODEL-METRIC-UNTRANSLATABLE")


@pytest.mark.parametrize("quote", ['"', ""])
def test_an_undeclared_source_column_over_128_characters_is_named(quote):
    column = "c" * 140
    model = _model()
    model["datasets"][0]["metrics"] = [
        {"name": "long", "expression": {"sql": f"SUM(source.{quote}{column}{quote})"}}
    ]
    [issue] = _issues(convert(model), "TS-METRIC-SOURCE-COLUMN-UNDECLARED")
    assert column in issue["message"]
    assert "None" not in issue["message"]
