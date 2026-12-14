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

"""Tests for the Apache Ossie -> Power BI (TMSL ``model.bim``) converter."""

import copy
import json
import warnings
from pathlib import Path

import jsonschema
import pytest
import yaml

from ossie_microsoft import convert_ossie_to_semantic_model, convert_semantic_model_to_ossie
from ossie_microsoft._common import (
    DEFAULT_COMPATIBILITY_LEVEL,
    OSSIE_VERSION,
    ConversionError,
    make_expression,
    read_stash,
    write_stash,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def bim_out(model):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return convert_ossie_to_semantic_model(
            {"version": OSSIE_VERSION, **model}
        )


def _table(bim, name):
    return next(t for t in bim["model"]["tables"] if t["name"] == name)


def _column(table, name):
    return next(c for c in table["columns"] if c["name"] == name)


def _annotation(target, name):
    return next(a["value"] for a in target["annotations"] if a["name"] == name)


def _convert(semantic_model):
    return convert_ossie_to_semantic_model(
        {"version": OSSIE_VERSION, **semantic_model}
    )


def _minimal(**overrides):
    semantic_model = {
        "name": "m",
        "datasets": [
            {
                "name": "T",
                "source": "dbo.t",
                "fields": [
                    {
                        "name": "C",
                        "datatype": "String",
                        "expression": make_expression("c", "ANSI_SQL"),
                    }
                ],
            }
        ],
    }
    semantic_model.update(overrides)
    return semantic_model


def _mixed_partition_model(expressions, existing_expression_source="DatabaseQuery"):
    semantic_model = _minimal()
    existing = semantic_model["datasets"][0]
    existing["name"] = "Existing"
    existing_partition = {
        "name": "Existing",
        "mode": "directLake",
        "source": {
            "type": "entity",
            "entityName": "old_table",
            "expressionSource": existing_expression_source,
        },
    }
    write_stash(existing, {"partitions": [existing_partition]})
    semantic_model["datasets"].append(
        {"name": "New", "source": "curated.new_table", "fields": []}
    )
    write_stash(semantic_model, {"expressions": expressions})
    return semantic_model, existing_partition


def _database_query(workspace, item, name="DatabaseQuery"):
    return {
        "name": name,
        "kind": "m",
        "expression": [
            "let",
            "    Source = AzureStorage.DataLake("
            f'"https://onelake.dfs.fabric.microsoft.com/{workspace}/{item}")',
            "in",
            "    Source",
        ],
    }


# --- input handling --------------------------------------------------------


def test_a_non_document_is_rejected():
    with pytest.raises(TypeError):
        convert_ossie_to_semantic_model("not a document")


def test_a_document_without_a_model_is_rejected():
    with pytest.raises(ValueError):
        convert_ossie_to_semantic_model({"version": OSSIE_VERSION})


def test_a_foreign_spec_version_warns():
    with pytest.warns(UserWarning, match="targets Apache Ossie spec"):
        convert_ossie_to_semantic_model(
            {"version": "9.9.9", **_minimal()}
        )


@pytest.mark.parametrize("wrapper", [None, [], {}, [_minimal()], [_minimal(), _minimal()]])
@pytest.mark.parametrize("include_root_model", [False, True])
def test_legacy_wrappers_are_rejected(wrapper, include_root_model):
    document = {"version": OSSIE_VERSION, "semantic_model": wrapper}
    if include_root_model:
        document.update(_minimal())
    with pytest.raises(ValueError, match="Legacy 'semantic_model'"):
        convert_ossie_to_semantic_model(document)


def test_0_1_1_wrapper_accepts_root_dialect_and_vendor_declarations():
    model = _minimal()
    document = {
        "version": "0.1.1",
        "dialects": ["ANSI_SQL"],
        "vendors": ["SNOWFLAKE"],
        "semantic_model": [model],
    }

    with pytest.warns(UserWarning, match="declaration is discarded") as recorded:
        result = convert_ossie_to_semantic_model(document)
    assert {str(w.message) for w in recorded if "declaration is discarded" in str(w.message)} == {
        "[document] legacy root 'dialects' declaration is discarded during migration",
        "[document] legacy root 'vendors' declaration is discarded during migration",
    }
    assert result == _convert(model)
    assert "version" not in model


@pytest.mark.parametrize("wrapper", [None, [], _minimal(), [None], [_minimal(), _minimal()]])
def test_0_1_1_wrapper_requires_exactly_one_model_object(wrapper):
    document = {"version": "0.1.1", "semantic_model": wrapper}
    with pytest.raises(ValueError, match="exactly one model object"):
        convert_ossie_to_semantic_model(document)


def test_0_1_1_wrapper_rejects_model_properties_at_the_root():
    document = {"version": "0.1.1", "semantic_model": [_minimal()], "name": "another"}
    with pytest.raises(ValueError, match="model properties inside 'semantic_model'"):
        convert_ossie_to_semantic_model(document)


@pytest.mark.parametrize("property_name", ["version", "semantic_model", "dialects", "vendors"])
def test_0_1_1_wrapper_rejects_document_properties_inside_the_model(property_name):
    document = {"version": "0.1.1", "semantic_model": [_minimal(**{property_name: []})]}
    with pytest.raises(ValueError, match="document properties outside its model"):
        convert_ossie_to_semantic_model(document)


@pytest.mark.parametrize("property_name", ["dialects", "vendors"])
def test_removed_root_metadata_is_rejected(property_name):
    document = {"version": OSSIE_VERSION, **_minimal(), property_name: []}
    with pytest.raises(ValueError, match="Root dialects and vendors"):
        convert_ossie_to_semantic_model(document)


def test_tmsl_is_the_default_and_can_be_selected_explicitly():
    document = {"version": OSSIE_VERSION, **_minimal()}

    assert convert_ossie_to_semantic_model(document) == convert_ossie_to_semantic_model(
        document, output_format="tmsl"
    )


def test_tmdl_serializes_the_completed_tmsl_model(monkeypatch):
    document = {"version": OSSIE_VERSION, **_minimal()}
    expected = "database Model\n\n\tmodel Model\n"
    received = []

    def fake_serialize_tmdl(tmsl):
        received.append(tmsl)
        return expected

    monkeypatch.setattr("ossie_microsoft.tom.serialize_tmdl", fake_serialize_tmdl)

    assert convert_ossie_to_semantic_model(document, output_format="tmdl") == expected
    assert received[0]["model"]["tables"][0]["name"] == "T"


def test_an_unknown_output_format_is_rejected():
    with pytest.raises(ValueError, match="output_format must be 'TMSL' or 'TMDL'"):
        convert_ossie_to_semantic_model({}, output_format="xmla")


# --- structure -------------------------------------------------------------


def test_the_model_header_is_restored_from_the_stash(bim_out):
    assert bim_out["name"] == "sales_model"
    assert bim_out["compatibilityLevel"] == 1702
    assert bim_out["model"]["culture"] == "en-US"
    assert bim_out["model"]["description"] == "Retail sales semantic model"


def test_a_model_without_a_stash_gets_documented_defaults():
    bim = _convert(_minimal())
    assert bim["compatibilityLevel"] == 1702
    assert bim["model"]["culture"] == "en-US"
    assert bim["model"]["defaultPowerBIDataSourceVersion"] == "powerBI_V3"


def _with_m_partition(semantic_model, compatibility_level=None):
    write_stash(
        semantic_model["datasets"][0],
        {
            "partitions": [
                {
                    "name": "T",
                    "mode": "import",
                    "source": {"type": "m", "expression": "let Source = 1 in Source"},
                }
            ]
        },
    )
    if compatibility_level is not None:
        write_stash(
            semantic_model, {"document": {"compatibilityLevel": compatibility_level}}
        )
    return semantic_model


def test_an_import_model_uses_the_enhanced_metadata_format():
    # Without it Power BI Desktop opens the model as legacy: modeling is blocked, and
    # refresh looks for each table's query in a mashup document the export has none of.
    bim = _convert(_with_m_partition(_minimal()))
    assert bim["compatibilityLevel"] == DEFAULT_COMPATIBILITY_LEVEL
    assert bim["model"]["defaultPowerBIDataSourceVersion"] == "powerBI_V3"


def test_a_stashed_power_bi_data_source_version_is_kept():
    semantic_model = _with_m_partition(_minimal())
    write_stash(semantic_model, {"defaultPowerBIDataSourceVersion": "powerBI_V2"})
    bim = _convert(semantic_model)
    assert bim["model"]["defaultPowerBIDataSourceVersion"] == "powerBI_V2"


@pytest.mark.parametrize(
    ("stashed_level", "has_version"),
    [(1200, False), (1400, False), (1464, False), (1465, True), (1550, True),
     ("1550", False)],
)
def test_the_enhanced_metadata_format_needs_compatibility_level_1465(
    stashed_level, has_version
):
    # TOM rejects the property below 1465, so a model kept at an older level, such as one
    # imported from an Analysis Services .bim, is exported as it was.
    bim = _convert(_with_m_partition(_minimal(), stashed_level))
    assert bim["compatibilityLevel"] == stashed_level
    assert ("defaultPowerBIDataSourceVersion" in bim["model"]) is has_version


@pytest.mark.parametrize(
    ("stashed_level", "expected_level"),
    [(1500, 1702), (1702, 1702), (1800, 1800)],
)
def test_generated_direct_lake_partitions_require_a_minimum_compatibility_level(
    stashed_level, expected_level
):
    semantic_model = _minimal()
    write_stash(
        semantic_model, {"document": {"compatibilityLevel": stashed_level}}
    )

    assert _convert(semantic_model)["compatibilityLevel"] == expected_level


@pytest.mark.parametrize("stashed_level", ["1702", 1702.0, True, None])
def test_generated_direct_lake_partitions_reject_invalid_compatibility_levels(
    stashed_level,
):
    semantic_model = _minimal()
    write_stash(
        semantic_model, {"document": {"compatibilityLevel": stashed_level}}
    )

    with pytest.raises(ConversionError, match="'compatibilityLevel' must be an integer"):
        _convert(semantic_model)


def test_without_generated_direct_lake_partitions_compatibility_behavior_is_preserved():
    semantic_model = _minimal()
    write_stash(
        semantic_model["datasets"][0],
        {
            "partitions": [
                {
                    "name": "T",
                    "mode": "import",
                    "source": {"type": "m", "expression": "let Source = 1 in Source"},
                }
            ]
        },
    )
    write_stash(semantic_model, {"document": {"compatibilityLevel": 1500}})

    assert _convert(semantic_model)["compatibilityLevel"] == 1500

    semantic_model["nonportable_extensions"] = []
    assert (
        _convert(semantic_model)["compatibilityLevel"]
        == DEFAULT_COMPATIBILITY_LEVEL
    )


def test_datasets_become_tables(bim_out):
    assert {t["name"] for t in bim_out["model"]["tables"]} >= {
        "Sales",
        "Customer",
        "Calendar",
    }


def test_excluded_tables_are_restored_verbatim(bim_out, bim):
    original = next(t for t in bim["model"]["tables"] if t["name"] == "Internal Staging")
    assert _table(bim_out, "Internal Staging") == original


def test_a_primary_key_column_is_marked(bim_out):
    assert _column(_table(bim_out, "Sales"), "SalesKey")["isKey"] is True


def test_a_composite_primary_key_is_reported_as_unsupported():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["primary_key"] = ["A", "B"]
    with pytest.warns(UserWarning, match="no composite key"):
        bim = _convert(semantic_model)
    assert "isKey" not in _column(_table(bim, "T"), "C")


# --- columns ---------------------------------------------------------------


def test_a_plain_expression_becomes_a_source_column(bim_out):
    assert _column(_table(bim_out, "Sales"), "Amount")["sourceColumn"] == "amount"


def test_a_quoted_identifier_without_stash_exports_as_source_column():
    # Issue 407: a portable SQL field carrying a single quoted identifier without a
    # POWER_BI stash must export as a source column, not a BLANK() calculated column.
    document = {
        "version": OSSIE_VERSION,
        "name": "m",
        "datasets": [
            {
                "name": "f",
                "source": "physical_fact",
                "fields": [
                    {"name": "id", "expression": {"sql": '"Physical Id"'}},
                    {"name": "x", "expression": {"sql": "x"}},
                ],
                "primary_key": ["id"],
            }
        ],
    }
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        bim = convert_ossie_to_semantic_model(
            document, source={"workspaceId": "ws", "itemId": "item"}
        )
    column = _column(_table(bim, "f"), "id")
    assert column == {"name": "id", "sourceColumn": "Physical Id", "isKey": True}


@pytest.mark.parametrize(
    ("expression", "expected_source_column"),
    [
        # Issue 407 & core-spec/expression_language.md: double-quoted identifiers in
        # ANSI / OSSIE_SQL_2026 / Snowflake unescape "" to " and preserve exact spelling.
        ({"sql": '"Unit Physical Id"'}, "Unit Physical Id"),
        ({"sql": '  "Physical Id"  '}, "Physical Id"),
        ({"sql": '" Order Date "'}, " Order Date "),
        ({"sql": '"a""b"'}, 'a"b'),
        ({"sql": '""""'}, '"'),
        ({"sql": '"a.b"'}, "a.b"),
        ({"sql": '"id"'}, "id"),
        ({"sql": '"Кол-во (шт)"'}, "Кол-во (шт)"),
        (make_expression('"Sales-Amount"', "ANSI_SQL"), "Sales-Amount"),
        (make_expression('"Order Date"', "SNOWFLAKE"), "Order Date"),
        # Databricks backticks unescape `` to ` and allow dots in a single column name;
        # BigQuery backticks unescape \` and \\ without allowing dotted paths.
        (make_expression("`Physical Id`", "BIGQUERY"), "Physical Id"),
        (make_expression("`order_date`", "BIGQUERY"), "order_date"),
        (make_expression(r"`a\`b`", "BIGQUERY"), "a`b"),
        (make_expression(r"`a\\b`", "BIGQUERY"), r"a\b"),
        (make_expression(r"`a\\\`b`", "BIGQUERY"), r"a\`b"),
        (make_expression("`Physical Id`", "DATABRICKS"), "Physical Id"),
        (make_expression("`a.b`", "DATABRICKS"), "a.b"),
        (make_expression("`a``b`", "DATABRICKS"), "a`b"),
    ],
)
def test_quoted_identifier_variants_export_as_source_column(expression, expected_source_column):
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["expression"] = expression
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        bim = convert_ossie_to_semantic_model(
            {"version": OSSIE_VERSION, **semantic_model},
            source={"workspaceId": "ws", "itemId": "item"},
        )
    column = _column(_table(bim, "T"), "C")
    assert column["sourceColumn"] == expected_source_column
    assert "type" not in column


@pytest.mark.parametrize(
    "expression",
    [
        # ISO SQL:2003: empty quoted identifiers are invalid SQL, not empty names.
        {"sql": '""'},
        make_expression('  ""  ', "ANSI_SQL"),
        make_expression("``", "BIGQUERY"),
        make_expression("``", "DATABRICKS"),
        # Backticks are invalid in ANSI_SQL / OSSIE_SQL_2026 (ossie validation/validate.py).
        make_expression("`Physical Id`", "ANSI_SQL"),
        {"sql": "`Physical Id`"},
        # BigQuery rejects Databricks doubled backticks, dotted multi-part paths,
        # and ambiguous or unterminated backslash escapes (GoogleSQL identifier rules).
        make_expression("`a``b`", "BIGQUERY"),
        make_expression("`a.b`", "BIGQUERY"),
        make_expression(r"`a\nb`", "BIGQUERY"),
        make_expression(r"`abc\`", "BIGQUERY"),
        # Malformed or multi-token expressions bounded by quotes must stay calculated.
        make_expression('"""', "ANSI_SQL"),
        make_expression('"a"b"', "ANSI_SQL"),
        make_expression('"unterminated', "ANSI_SQL"),
        make_expression('"a" + "b"', "ANSI_SQL"),
        make_expression('"a"."b"', "ANSI_SQL"),
        make_expression('"a" "b"', "ANSI_SQL"),
        # String literals (single quotes in ANSI/Ossie, double quotes in BigQuery,
        # Databricks, MySQL, and non-SQL dialects) and array literals stay calculated.
        {"sql": "'Physical Id'"},
        make_expression('"Physical Id"', "BIGQUERY"),
        make_expression('"Physical Id"', "DATABRICKS"),
        make_expression('"Physical Id"', "MYSQL"),
        make_expression('"Physical Id"', "TABLEAU"),
        make_expression('"Physical Id"', "SIGMA"),
        make_expression('"Physical Id"', "MDX"),
        make_expression('"Physical Id"', "MAQL"),
        {"sql": "[order_date]"},
        make_expression("[1, 2]", "ANSI_SQL"),
    ],
)
def test_invalid_and_non_identifier_quoted_expressions_stay_calculated(expression):
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["expression"] = expression
    with pytest.warns(UserWarning, match="could not be translated to DAX"):
        column = _column(_table(_convert(semantic_model), "T"), "C")
    assert "sourceColumn" not in column
    assert column["type"] == "calculated"
    assert column["expression"] == "BLANK()"


def test_empty_stashed_source_column_does_not_emit_empty_source_column():
    # Even with an empty stashed sourceColumn alongside empty "", export must refuse it.
    semantic_model = _minimal()
    field = semantic_model["datasets"][0]["fields"][0]
    field["expression"] = {"sql": '""'}
    write_stash(field, {"sourceColumn": ""})
    with pytest.warns(UserWarning, match="could not be translated to DAX"):
        column = _column(_table(_convert(semantic_model), "T"), "C")
    assert "sourceColumn" not in column
    assert column["type"] == "calculated"
    assert column["expression"] == "BLANK()"


def test_concatenation_resolves_quoted_source_column_aliases():
    # _dataset_column_index must decode quoted field expressions so concatenations
    # referencing quoted physical columns resolve to their model field names.
    semantic_model = _minimal()
    semantic_model["datasets"][0].update(
        {
            "name": "Customer",
            "fields": [
                {
                    "name": "FirstName",
                    "datatype": "String",
                    "expression": {"sql": '"First Name"'},
                },
                {
                    "name": "LastName",
                    "datatype": "String",
                    "expression": {"sql": '"Last Name"'},
                },
                {
                    "name": "FullName",
                    "datatype": "String",
                    "expression": {"sql": "\"First Name\" || ' ' || \"Last Name\""},
                },
                {
                    "name": "QualifiedFullName",
                    "datatype": "String",
                    "expression": {
                        "sql": "\"Customer\".\"First Name\" || ' ' || \"Customer\".\"Last Name\""
                    },
                },
            ],
        }
    )
    table = _table(_convert(semantic_model), "Customer")
    assert _column(table, "FirstName")["sourceColumn"] == "First Name"
    assert (
        _column(table, "FullName")["expression"]
        == "'Customer'[FirstName] & \" \" & 'Customer'[LastName]"
    )
    assert (
        _column(table, "QualifiedFullName")["expression"]
        == "'Customer'[FirstName] & \" \" & 'Customer'[LastName]"
    )


def test_databricks_concatenation_resolves_backtick_source_column_aliases():
    # _dataset_column_index must decode Databricks backtick identifiers so a
    # concatenation referencing those physical columns translates to DAX.
    semantic_model = _minimal()
    semantic_model["datasets"][0].update(
        {
            "name": "Customer",
            "fields": [
                {
                    "name": "FirstName",
                    "datatype": "String",
                    "expression": make_expression("`First Name`", "DATABRICKS"),
                },
                {
                    "name": "LastName",
                    "datatype": "String",
                    "expression": make_expression("`Last Name`", "DATABRICKS"),
                },
                {
                    "name": "FullName",
                    "datatype": "String",
                    "expression": make_expression(
                        "`First Name` || ' ' || `Last Name`", "DATABRICKS"
                    ),
                },
            ],
        }
    )
    table = _table(_convert(semantic_model), "Customer")
    assert _column(table, "FirstName")["sourceColumn"] == "First Name"
    assert (
        _column(table, "FullName")["expression"]
        == "'Customer'[FirstName] & \" \" & 'Customer'[LastName]"
    )


def test_metric_resolves_quoted_source_column_field():
    # Exporting a quoted field as sourceColumn makes its physical name available to
    # metric SQL-to-DAX translation as well.
    semantic_model = _minimal(
        metrics=[{"name": "Total", "expression": {"sql": 'SUM("Physical Amount")'}}]
    )
    semantic_model["datasets"][0]["fields"][0] = {
        "name": "Amount",
        "datatype": "Float",
        "expression": {"sql": '"Physical Amount"'},
    }
    with pytest.warns(UserWarning, match="no home table recorded"):
        table = _table(_convert(semantic_model), "T")
    assert _column(table, "Amount")["sourceColumn"] == "Physical Amount"
    assert table["measures"][0]["expression"] == "SUM('T'[Amount])"


def test_a_dax_expression_becomes_a_calculated_column(bim_out):
    column = _column(_table(bim_out, "Sales"), "AmountWithTax")
    assert column["type"] == "calculated"
    assert column["expression"] == "Sales[Amount] * 1.2"
    # DAX is written straight into `expression`, so annotating it would duplicate the
    # expression and make a model that merely round-tripped differ from the original.
    assert "annotations" not in column


def test_a_computed_sql_expression_uses_blank_and_annotations():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["expression"] = make_expression(
        "SUM(amount) / COUNT(*)", "ANSI_SQL"
    )
    with pytest.warns(UserWarning, match="could not be translated to DAX"):
        table = _table(_convert(semantic_model), "T")
    column = _column(table, "C")
    assert column["type"] == "calculated"
    assert column["expression"] == "BLANK()"
    assert _annotation(column, "OssieExpressionDialect") == "ANSI_SQL"
    assert _annotation(column, "OssieExpression") == "SUM(amount) / COUNT(*)"


def test_a_sql_concatenation_becomes_a_table_qualified_calculated_column():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"] = [
        {
            "name": "FirstName",
            "datatype": "String",
            "expression": make_expression("customer_name", "ANSI_SQL"),
        },
        {
            "name": "LastName",
            "datatype": "String",
            "expression": make_expression("customer_last_name", "ANSI_SQL"),
        },
        {
            "name": "FullName",
            "datatype": "String",
            "expression": make_expression(
                "customer_name || ' ' || customer_last_name", "ANSI_SQL"
            ),
        },
    ]

    column = _column(_table(_convert(semantic_model), "T"), "FullName")
    assert column["type"] == "calculated"
    assert column["expression"] == "'T'[FirstName] & \" \" & 'T'[LastName]"
    assert _annotation(column, "OssieExpressionDialect") == "ANSI_SQL"
    assert (
        _annotation(column, "OssieExpression")
        == "customer_name || ' ' || customer_last_name"
    )


def test_a_dax_identifier_is_not_indexed_as_a_physical_column_alias():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"] = [
        {
            "name": "Calculated",
            "datatype": "String",
            "expression": make_expression("source_alias", "DAX"),
        },
        {
            "name": "Label",
            "datatype": "String",
            "expression": make_expression("source_alias || ' suffix'", "ANSI_SQL"),
        },
    ]

    with pytest.warns(UserWarning, match="source_alias"):
        column = _column(_table(_convert(semantic_model), "T"), "Label")
    assert column["expression"] == "BLANK()"


def test_an_ossie_sql_concatenation_becomes_a_calculated_column():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"] = [
        {
            "name": "FirstName",
            "datatype": "String",
            "expression": make_expression("customer_name", "OSSIE_SQL_2026"),
        },
        {
            "name": "LastName",
            "datatype": "String",
            "expression": make_expression("customer_last_name", "OSSIE_SQL_2026"),
        },
        {
            "name": "FullName",
            "datatype": "String",
            "expression": make_expression(
                "customer_name || ' ' || customer_last_name", "OSSIE_SQL_2026"
            ),
        },
    ]

    column = _column(_table(_convert(semantic_model), "T"), "FullName")
    assert column["expression"] == "'T'[FirstName] & \" \" & 'T'[LastName]"
    assert _annotation(column, "OssieExpressionDialect") == "OSSIE_SQL_2026"


def test_an_ossie_sql_calculated_column_wins_over_a_vendor_expression():
    semantic_model = _minimal()
    field = {"name": "Label", "datatype": "String"}
    field["expression"] = {
        "nonportable_dialects": [
            {"dialect": "BIGQUERY", "expression": "UNSUPPORTED(c)"},
            {"dialect": "OSSIE_SQL_2026", "expression": "c || ' suffix'"},
        ]
    }
    semantic_model["datasets"][0]["fields"].append(field)

    column = _column(_table(_convert(semantic_model), "T"), "Label")
    assert column["expression"] == "'T'[C] & \" suffix\""
    assert _annotation(column, "OssieExpressionDialect") == "OSSIE_SQL_2026"


def _customer_name_model(expression):
    semantic_model = _minimal()
    semantic_model["datasets"][0].update(
        {
            "name": "Customer",
            "fields": [
                {
                    "name": "FirstName",
                    "datatype": "String",
                    "expression": make_expression("first_name", "ANSI_SQL"),
                },
                {
                    "name": "LastName",
                    "datatype": "String",
                    "expression": make_expression("last_name", "ANSI_SQL"),
                },
                {
                    "name": "FullName",
                    "datatype": "String",
                    "expression": make_expression(expression, "ANSI_SQL"),
                },
            ],
        }
    )
    return semantic_model


def test_a_dataset_qualified_concatenation_resolves_model_field_names():
    semantic_model = _customer_name_model(
        "Customer.FirstName || ' ' || Customer.LastName"
    )

    column = _column(_table(_convert(semantic_model), "Customer"), "FullName")
    assert column["expression"] == "'Customer'[FirstName] & \" \" & 'Customer'[LastName]"


def test_a_dataset_qualified_concatenation_resolves_source_column_aliases():
    semantic_model = _customer_name_model(
        "Customer.first_name || ' ' || Customer.last_name"
    )

    column = _column(_table(_convert(semantic_model), "Customer"), "FullName")
    assert column["expression"] == "'Customer'[FirstName] & \" \" & 'Customer'[LastName]"


def test_dataset_qualified_column_resolution_is_case_insensitive():
    semantic_model = _customer_name_model(
        '"CUSTOMER"."FIRST_NAME" || \' \' || customer.LAST_NAME'
    )

    column = _column(_table(_convert(semantic_model), "Customer"), "FullName")
    assert column["expression"] == "'Customer'[FirstName] & \" \" & 'Customer'[LastName]"


@pytest.mark.parametrize(
    "expression",
    [
        "Other.first_name || ' ' || Other.last_name",
        "catalog.Customer.first_name || ' ' || Customer.last_name",
    ],
)
def test_an_invalid_dataset_qualified_column_falls_back_safely(expression):
    semantic_model = _customer_name_model(expression)

    with pytest.warns(UserWarning, match="does not resolve to exactly one dataset field"):
        column = _column(_table(_convert(semantic_model), "Customer"), "FullName")
    assert column["expression"] == "BLANK()"


def test_an_ambiguous_dataset_qualified_column_falls_back_safely():
    semantic_model = _customer_name_model("Customer.first_name || Customer.LastName")
    semantic_model["datasets"][0]["fields"].insert(
        1,
        {
            "name": "PreferredName",
            "datatype": "String",
            "expression": make_expression("first_name", "ANSI_SQL"),
        },
    )

    with pytest.warns(UserWarning, match="does not resolve to exactly one dataset field"):
        column = _column(_table(_convert(semantic_model), "Customer"), "FullName")
    assert column["expression"] == "BLANK()"


def test_a_date_field_carries_a_date_only_format_string():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["datatype"] = "Date"
    column = _column(_table(_convert(semantic_model), "T"), "C")
    # Power BI has no date-only data type; the format string carries the intent.
    assert column["dataType"] == "dateTime"
    assert column["formatString"] == "yyyy-mm-dd"


@pytest.mark.parametrize(
    "datatype,expected", [("Time", "time-only"), ("DateTimeTz", "timezone-aware")]
)
def test_temporal_types_power_bi_lacks_are_reported(datatype, expected):
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["datatype"] = datatype
    with pytest.warns(UserWarning, match=expected):
        bim = _convert(semantic_model)
    assert _column(_table(bim, "T"), "C")["dataType"] == "dateTime"


def test_a_time_field_round_trips_through_power_bi_datetime_metadata():
    semantic_model = _minimal()
    field = semantic_model["datasets"][0]["fields"][0]
    field["datatype"] = "Time"
    with pytest.warns(UserWarning, match="time-only data type"):
        bim = _convert(semantic_model)
    column = _column(_table(bim, "T"), "C")
    assert column["formatString"] == "Long Time"
    assert _annotation(column, "UnderlyingDateTimeDataType") == "Time"

    imported = yaml.safe_load(convert_semantic_model_to_ossie(bim))
    field = imported["datasets"][0]["fields"][0]
    assert field["datatype"] == "Time"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _column(_table(convert_ossie_to_semantic_model(imported), "T"), "C") == column

    field["datatype"] = "DateTime"
    edited = convert_ossie_to_semantic_model(imported)
    reimported = yaml.safe_load(convert_semantic_model_to_ossie(edited))
    assert reimported["datasets"][0]["fields"][0]["datatype"] == "DateTime"


def test_a_datetime_annotation_takes_precedence_over_its_format():
    column = {
        "name": "C",
        "sourceColumn": "c",
        "dataType": "dateTime",
        "formatString": "Long Date",
        "annotations": [{"name": "UnderlyingDateTimeDataType", "value": "Time"}],
    }
    bim = {"name": "m", "model": {"tables": [{"name": "T", "columns": [column]}]}}
    imported = yaml.safe_load(convert_semantic_model_to_ossie(bim))
    assert imported["datasets"][0]["fields"][0]["datatype"] == "Time"
    assert _column(_table(convert_ossie_to_semantic_model(imported), "T"), "C") == column


@pytest.mark.parametrize(
    ("column", "imported_type"),
    [
        # The annotation wins on import, so this column is Time despite "Long Date".
        (
            {
                "name": "C",
                "sourceColumn": "c",
                "dataType": "dateTime",
                "formatString": "Long Date",
                "annotations": [{"name": "UnderlyingDateTimeDataType", "value": "Time"}],
            },
            "Time",
        ),
        # No annotation: the date-only format itself is what made the import a Date.
        (
            {
                "name": "C",
                "sourceColumn": "c",
                "dataType": "dateTime",
                "formatString": "Long Date",
            },
            "Date",
        ),
    ],
)
def test_a_date_only_format_does_not_undo_an_edit_to_datetime(column, imported_type):
    # Editing either column to DateTime has to drop the date-only format. Left in
    # place, the next import infers Date and silently undoes the edit.
    bim = {"name": "m", "model": {"tables": [{"name": "T", "columns": [column]}]}}
    imported = yaml.safe_load(convert_semantic_model_to_ossie(bim))
    field = imported["datasets"][0]["fields"][0]
    assert field["datatype"] == imported_type

    field["datatype"] = "DateTime"
    edited = convert_ossie_to_semantic_model(imported)
    exported = _column(_table(edited, "T"), "C")
    assert exported["dataType"] == "dateTime"
    assert "formatString" not in exported
    assert "annotations" not in exported

    reimported = yaml.safe_load(convert_semantic_model_to_ossie(edited))
    assert reimported["datasets"][0]["fields"][0]["datatype"] == "DateTime"


def test_decimal_precision_power_bi_cannot_guarantee_is_reported():
    """Power BI keeps 4 decimal places; the Ossie `Decimal` leaves scale unspecified.

    The converter cannot prove a column fits, so exporting one is a lossy step and
    must report itself like every other branch that cannot be represented.
    """
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["datatype"] = "Decimal"
    with pytest.warns(UserWarning, match="4 decimal places"):
        bim = _convert(semantic_model)
    assert _column(_table(bim, "T"), "C")["dataType"] == "decimal"


def test_an_opaque_field_leaves_the_data_type_unspecified():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["datatype"] = "Opaque"
    with pytest.warns(UserWarning, match="'Opaque' has no Power BI equivalent"):
        bim = _convert(semantic_model)
    assert "dataType" not in _column(_table(bim, "T"), "C")


# --- partitions ------------------------------------------------------------


def test_a_preserved_partition_is_replayed(bim_out):
    partition = _table(bim_out, "Sales")["partitions"][0]
    assert partition["source"]["type"] == "m"
    assert "Sql.Database" in "\n".join(partition["source"]["expression"])


def test_yaml_text_and_source_parameters_generate_a_direct_lake_partition():
    document = {"version": OSSIE_VERSION, **_minimal()}
    bim = convert_ossie_to_semantic_model(
        yaml.safe_dump(document),
        source={"workspaceId": "workspace", "itemId": "item"},
    )

    partition = _table(bim, "T")["partitions"][0]
    assert partition == {
        "name": "T",
        "mode": "directLake",
        "source": {
            "type": "entity",
            "entityName": "t",
            "schemaName": "dbo",
            "expressionSource": "DatabaseQuery",
        },
    }
    assert bim["compatibilityLevel"] == 1702
    expression = bim["model"]["expressions"][0]
    assert expression["name"] == "DatabaseQuery"
    assert "https://onelake.dfs.fabric.microsoft.com/workspace/item" in expression[
        "expression"
    ][1]


def test_a_query_source_uses_an_import_partition():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["source"] = "SELECT c FROM dbo.t;"
    with pytest.warns(UserWarning, match="Direct Lake cannot read a query source"):
        bim = _convert(semantic_model)

    partition = _table(bim, "T")["partitions"][0]
    assert partition["mode"] == "import"
    assert "Sql.Database" in "\n".join(partition["source"]["expression"])


@pytest.mark.parametrize(
    ("source", "schema", "entity"),
    [
        ("warehouse.sales.orders", "sales", "orders"),
        ('"my schema"."my table"', "my schema", "my table"),
        ("[bracketed schema].[bracketed table]", "bracketed schema", "bracketed table"),
        ("`backtick schema`.`backtick table`", "backtick schema", "backtick table"),
    ],
)
def test_a_delimited_qualified_source_keeps_its_parts(source, schema, entity):
    """A dot inside a delimiter is part of the name, not a separator."""
    semantic_model = _minimal()
    semantic_model["datasets"][0]["source"] = source
    partition = _table(_convert(semantic_model), "T")["partitions"][0]

    assert partition["mode"] == "directLake"
    assert partition["source"]["schemaName"] == schema
    assert partition["source"]["entityName"] == entity


def test_an_over_qualified_source_falls_back_to_an_import_partition():
    """More than database.schema.table is not a reference this converter can resolve."""
    semantic_model = _minimal()
    semantic_model["datasets"][0]["source"] = "a.b.c.d"
    with pytest.warns(UserWarning, match="Direct Lake cannot read a query source"):
        bim = _convert(semantic_model)

    assert _table(bim, "T")["partitions"][0]["mode"] == "import"


def test_an_unqualified_source_names_the_entity_without_inventing_a_schema():
    """Direct Lake resolves the default schema itself; guessing one could be wrong."""
    semantic_model = _minimal()
    semantic_model["datasets"][0]["source"] = "orders"
    partition = _table(_convert(semantic_model), "T")["partitions"][0]

    assert partition["source"]["entityName"] == "orders"
    assert "schemaName" not in partition["source"]


def test_a_missing_onelake_location_is_reported_rather_than_assumed():
    document = {"version": OSSIE_VERSION, **_minimal()}
    with pytest.warns(UserWarning, match="placeholder ids"):
        bim = convert_ossie_to_semantic_model(document, source={"workspaceId": "w"})

    assert "expression" in bim["model"]["expressions"][0]


def test_a_non_mapping_onelake_location_is_rejected():
    document = {"version": OSSIE_VERSION, **_minimal()}
    with pytest.raises(TypeError, match="workspaceId and itemId"):
        convert_ossie_to_semantic_model(document, source="workspace/item")


def test_a_stashed_database_query_is_reused_without_redirecting_old_partitions():
    expressions = [
        _database_query("old-workspace", "old-item"),
        {"name": "UnrelatedParameter", "kind": "m", "expression": '"keep me"'},
    ]
    semantic_model, existing_partition = _mixed_partition_model(
        expressions, existing_expression_source="UnrelatedParameter"
    )

    bim = _convert(semantic_model)

    assert bim["model"]["expressions"] == expressions
    assert _table(bim, "Existing")["partitions"] == [existing_partition]
    new_partition = _table(bim, "New")["partitions"][0]
    assert new_partition["source"]["expressionSource"] == "DatabaseQuery"
    assert new_partition["source"]["schemaName"] == "curated"
    assert new_partition["source"]["entityName"] == "new_table"


def test_an_explicit_compatible_source_reuses_the_preserved_database_query():
    source = {"workspaceId": "workspace", "itemId": "item"}
    expressions = [
        _database_query("workspace", "item"),
        {"name": "Other", "kind": "m", "expression": "42"},
    ]
    semantic_model, existing_partition = _mixed_partition_model(expressions)
    document = {"version": OSSIE_VERSION, **semantic_model}

    bim = convert_ossie_to_semantic_model(document, source=source)

    assert bim["model"]["expressions"] == expressions
    assert _table(bim, "Existing")["partitions"] == [existing_partition]
    assert (
        _table(bim, "New")["partitions"][0]["source"]["expressionSource"]
        == "DatabaseQuery"
    )


def test_a_conflicting_database_query_gets_a_collision_free_name():
    expressions = [
        _database_query("old-workspace", "old-item"),
        _database_query("another-workspace", "another-item", "DatabaseQuery_1"),
        {"name": "Unrelated", "kind": "m", "expression": "let X = 1 in X"},
    ]
    semantic_model, existing_partition = _mixed_partition_model(expressions)
    document = {"version": OSSIE_VERSION, **semantic_model}

    bim = convert_ossie_to_semantic_model(
        document, source={"workspaceId": "current-workspace", "itemId": "current-item"}
    )

    merged = bim["model"]["expressions"]
    assert merged[:3] == expressions
    assert [expression["name"] for expression in merged] == [
        "DatabaseQuery",
        "DatabaseQuery_1",
        "Unrelated",
        "DatabaseQuery_2",
    ]
    assert "current-workspace/current-item" in "\n".join(merged[-1]["expression"])
    assert _table(bim, "Existing")["partitions"] == [existing_partition]
    new_partition = _table(bim, "New")["partitions"][0]
    assert new_partition["source"]["expressionSource"] == "DatabaseQuery_2"
    assert new_partition["source"]["entityName"] == "new_table"


def test_a_non_m_database_query_is_not_reused_for_new_partitions():
    expressions = [
        {"name": "DatabaseQuery", "kind": "parameter", "expression": '"old"'}
    ]
    semantic_model, _ = _mixed_partition_model(expressions)
    document = {"version": OSSIE_VERSION, **semantic_model}

    bim = convert_ossie_to_semantic_model(
        document, source={"workspaceId": "workspace", "itemId": "item"}
    )

    assert [expression["name"] for expression in bim["model"]["expressions"]] == [
        "DatabaseQuery",
        "DatabaseQuery_1",
    ]
    assert (
        _table(bim, "New")["partitions"][0]["source"]["expressionSource"]
        == "DatabaseQuery_1"
    )


def test_a_scalar_database_query_expression_can_be_reused():
    generated = _database_query("workspace", "item")
    generated["expression"] = "\n".join(generated["expression"])
    semantic_model, _ = _mixed_partition_model([generated])
    document = {"version": OSSIE_VERSION, **semantic_model}

    bim = convert_ossie_to_semantic_model(
        document, source={"workspaceId": "workspace", "itemId": "item"}
    )

    assert bim["model"]["expressions"] == [generated]
    assert (
        _table(bim, "New")["partitions"][0]["source"]["expressionSource"]
        == "DatabaseQuery"
    )


# --- measures --------------------------------------------------------------


def test_a_metric_returns_to_its_home_table(bim_out):
    measures = {m["name"]: m for m in _table(bim_out, "Sales")["measures"]}
    assert measures["Total Sales"]["expression"] == "SUM ( Sales[Amount] )"
    assert measures["Total Sales"]["formatString"] == "\\$#,0.00"
    # A DAX measure needs no annotation; see the calculated column test above.
    assert "annotations" not in measures["Total Sales"]


def test_a_dataset_scoped_metric_becomes_a_measure_on_its_dataset():
    semantic_model = {
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": "shop.orders",
                "primary_key": ["order_id"],
                "fields": [
                    {
                        "name": "order_id",
                        "expression": {"sql": "order_id"},
                        "datatype": "Integer",
                        "dimension": {"is_time": False},
                    },
                    {
                        "name": "customer_id",
                        "expression": {"sql": "customer_id"},
                        "datatype": "Integer",
                        "dimension": {"is_time": False},
                    },
                    {
                        "name": "amount",
                        "expression": {"sql": "amount"},
                        "datatype": "Decimal",
                    },
                ],
                "metrics": [
                    {"name": "total_amount", "expression": {"sql": "SUM(amount)"}},
                ],
            },
            {
                "name": "customers",
                "source": "shop.customers",
                "primary_key": ["customer_id"],
                "fields": [
                    {
                        "name": "customer_id",
                        "expression": {"sql": "customer_id"},
                        "datatype": "Integer",
                        "dimension": {"is_time": False},
                    },
                ],
            },
        ],
        "relationships": [
            {
                "name": "orders_to_customers",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
            }
        ],
        "metrics": [
            {"name": "order_count", "expression": {"sql": "COUNT(orders.order_id)"}},
        ],
    }
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        bim = _convert(semantic_model)
    assert not any("dataset-scoped metric" in str(w.message) for w in caught)
    orders_measures = {m["name"]: m for m in _table(bim, "orders").get("measures") or []}
    assert orders_measures["total_amount"]["expression"] == "SUM('orders'[amount])"
    assert _annotation(orders_measures["total_amount"], "OssieExpression") == "SUM(amount)"
    assert "total_amount" not in {
        m["name"] for m in (_table(bim, "customers").get("measures") or [])
    }
    assert "order_count" in {
        m["name"] for table in bim["model"]["tables"] for m in table.get("measures") or []
    }


def test_dataset_scoped_unqualified_names_prefer_the_home_table():
    semantic_model = {
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": "shop.orders",
                "fields": [
                    {
                        "name": "amount",
                        "expression": {"sql": "amount"},
                        "datatype": "Decimal",
                    },
                ],
                "metrics": [
                    {"name": "order_amount", "expression": {"sql": "SUM(amount)"}},
                    {"name": "order_rows", "expression": {"sql": "COUNT(*)"}},
                ],
            },
            {
                "name": "refunds",
                "source": "shop.refunds",
                "fields": [
                    {
                        "name": "amount",
                        "expression": {"sql": "amount"},
                        "datatype": "Decimal",
                    },
                ],
                "metrics": [
                    {"name": "refund_amount", "expression": {"sql": "SUM(amount)"}},
                ],
            },
        ],
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bim = _convert(semantic_model)
    assert _table(bim, "orders")["measures"] == [
        {
            "name": "order_amount",
            "expression": "SUM('orders'[amount])",
            "annotations": [
                {"name": "OssieExpressionDialect", "value": "OSSIE_SQL_2026"},
                {"name": "OssieExpression", "value": "SUM(amount)"},
            ],
        },
        {
            "name": "order_rows",
            "expression": "COUNTROWS('orders')",
            "annotations": [
                {"name": "OssieExpressionDialect", "value": "OSSIE_SQL_2026"},
                {"name": "OssieExpression", "value": "COUNT(*)"},
            ],
        },
    ]
    assert _table(bim, "refunds")["measures"][0]["expression"] == "SUM('refunds'[amount])"


def test_dataset_scoped_source_column_resolves_on_the_home_table():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["metrics"] = [
        {"name": "total", "expression": {"sql": "SUM(source.c)"}},
    ]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bim = _convert(semantic_model)
    assert _table(bim, "T")["measures"][0]["expression"] == "SUM('T'[C])"


def test_a_root_metric_that_reuses_a_dataset_metric_name_is_renamed():
    semantic_model = _minimal(
        metrics=[{"name": "total", "expression": make_expression("SUM(C)", "ANSI_SQL")}]
    )
    semantic_model["datasets"][0]["metrics"] = [
        {"name": "total", "expression": {"sql": "SUM(c)"}},
    ]
    with pytest.warns(
        UserWarning,
        match=r"measure name 'total' collides with dataset-scoped metric 'T.total'; "
        r"renamed to 'total_2'",
    ):
        bim = _convert(semantic_model)
    measures = {m["name"]: m for m in _table(bim, "T")["measures"]}
    assert measures["total"]["expression"] == "SUM('T'[C])"
    assert measures["total_2"]["expression"] == "SUM('T'[C])"


def test_cross_table_dataset_metric_name_collisions_are_renamed():
    semantic_model = {
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": "shop.orders",
                "fields": [
                    {
                        "name": "amount",
                        "expression": {"sql": "amount"},
                        "datatype": "Decimal",
                    },
                ],
                "metrics": [{"name": "total", "expression": {"sql": "SUM(amount)"}}],
            },
            {
                "name": "refunds",
                "source": "shop.refunds",
                "fields": [
                    {
                        "name": "amount",
                        "expression": {"sql": "amount"},
                        "datatype": "Decimal",
                    },
                ],
                "metrics": [{"name": "total", "expression": {"sql": "SUM(amount)"}}],
            },
        ],
    }
    with pytest.warns(
        UserWarning,
        match=r"measure name 'total' collides with dataset-scoped metric 'orders.total'; "
        r"renamed to 'total_2'",
    ):
        bim = _convert(semantic_model)
    assert _table(bim, "orders")["measures"][0]["name"] == "total"
    assert _table(bim, "orders")["measures"][0]["expression"] == "SUM('orders'[amount])"
    assert _table(bim, "refunds")["measures"][0]["name"] == "total_2"
    assert _table(bim, "refunds")["measures"][0]["expression"] == "SUM('refunds'[amount])"


def test_malformed_excluded_measures_are_skipped_or_restored_safely():
    semantic_model = _minimal()
    write_stash(
        semantic_model,
        {
            "excludedMeasures": [
                None,
                {"table": "T", "measure": {}},
                {
                    "table": "T",
                    "measure": {"name": "Recovered", "expression": ""},
                    "index": False,
                },
            ]
        },
    )

    with pytest.warns(UserWarning, match="preserved measure has no name"):
        bim = _convert(semantic_model)

    assert _table(bim, "T")["measures"] == [
        {"name": "Recovered", "expression": ""}
    ]


def test_a_metric_with_an_untranslatable_expression_uses_blank_and_annotations():
    semantic_model = _minimal(
        metrics=[
            {
                "name": "Revenue",
                "expression": make_expression("SUM(amount) / COUNT(*)", "ANSI_SQL"),
            }
        ]
    )
    with pytest.warns(UserWarning, match="could not be translated to DAX"):
        bim = _convert(semantic_model)
    measure = _table(bim, "T")["measures"][0]
    assert measure["expression"] == "BLANK()"
    assert _annotation(measure, "OssieExpressionDialect") == "ANSI_SQL"
    assert _annotation(measure, "OssieExpression") == "SUM(amount) / COUNT(*)"


def _metric_dax(sql, dialect="ANSI_SQL"):
    """Convert a single-metric model and return the DAX the measure was given."""
    semantic_model = _minimal(
        metrics=[{"name": "M", "expression": make_expression(sql, dialect)}]
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bim = _convert(semantic_model)
    measures = _table(bim, "T").get("measures") or []
    return measures[0]["expression"] if measures else None


@pytest.mark.parametrize(
    ("sql", "dax"),
    [
        ("SUM(c)", "SUM('T'[C])"),
        ("MIN(c)", "MIN('T'[C])"),
        ("MAX(c)", "MAX('T'[C])"),
        ("COUNT(c)", "COUNTA('T'[C])"),
        # DAX renames these, so a passthrough would be silently wrong.
        ("AVG(c)", "AVERAGE('T'[C])"),
        ("STDDEV(c)", "STDEV.S('T'[C])"),
        ("STDDEV_POP(c)", "STDEV.P('T'[C])"),
        ("VARIANCE(c)", "VAR.S('T'[C])"),
        ("VAR_POP(c)", "VAR.P('T'[C])"),
        ("MEDIAN(c)", "MEDIAN('T'[C])"),
        ("COUNT(DISTINCT c)", "DISTINCTCOUNTNOBLANK('T'[C])"),
        ("COUNT(*)", "COUNTROWS('T')"),
        ("SUM(c) / COUNT(*)", "DIVIDE(SUM('T'[C]), COUNTROWS('T'))"),
        ("SUM(t.c)", "SUM('T'[C])"),
        # The field is named `C` but its source column is `c`; DAX must use the
        # model name, not the physical one.
        ("sum(C)", "SUM('T'[C])"),
    ],
)
def test_a_supported_sql_aggregate_is_translated_to_dax(sql, dax):
    assert _metric_dax(sql) == dax


def test_an_ossie_sql_metric_is_translated_to_dax():
    assert _metric_dax("SUM(c)", "OSSIE_SQL_2026") == "SUM('T'[C])"


def _metric_dax_for(expression):
    """Convert a single-metric model with the given expression object; return its DAX."""
    semantic_model = _minimal(metrics=[{"name": "M", "expression": expression}])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bim = _convert(semantic_model)
    measures = _table(bim, "T").get("measures") or []
    return measures[0]["expression"] if measures else None


def test_a_portable_sql_metric_is_translated_to_dax():
    assert _metric_dax_for({"sql": "SUM(c)"}) == "SUM('T'[C])"


def test_the_portable_sql_form_wins_over_an_ossie_sql_dialect_entry():
    expression = {
        "sql": "SUM(c)",
        "nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "MIN(c)"}],
    }
    assert _metric_dax_for(expression) == "SUM('T'[C])"


def test_the_portable_sql_form_wins_over_a_stale_ansi_sql_entry():
    # The spec's examples carry `sql` plus an ANSI_SQL "default" copy; if only `sql`
    # was edited, exporting the ANSI text would silently use the stale expression.
    semantic_model = _minimal(
        metrics=[
            {
                "name": "M",
                "expression": {
                    "sql": "SUM(c)",
                    "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "MIN(c)"}],
                },
            }
        ]
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bim = _convert(semantic_model)
    measure = _table(bim, "T")["measures"][0]
    assert measure["expression"] == "SUM('T'[C])"
    assert _annotation(measure, "OssieExpressionDialect") == "OSSIE_SQL_2026"


def test_a_dialect_entry_named_sql_is_opaque_not_the_portable_form():
    # Any non-empty string is a valid dialect name, so `dialect: sql` is an opaque
    # dialect like any other: the ANSI_SQL entry is exported, as without `sql` support.
    semantic_model = _minimal(
        metrics=[
            {
                "name": "M",
                "expression": {
                    "nonportable_dialects": [
                        {"dialect": "sql", "expression": "SUM(c)"},
                        {"dialect": "ANSI_SQL", "expression": "MIN(c)"},
                    ]
                },
            }
        ]
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bim = _convert(semantic_model)
    measure = _table(bim, "T")["measures"][0]
    assert measure["expression"] == "MIN('T'[C])"
    assert _annotation(measure, "OssieExpressionDialect") == "ANSI_SQL"


def test_a_dax_variant_is_still_preferred_over_the_portable_sql_form():
    expression = {
        "sql": "SUM(c)",
        "nonportable_dialects": [{"dialect": "DAX", "expression": "SUMX('T', 'T'[C])"}],
    }
    assert _metric_dax_for(expression) == "SUMX('T', 'T'[C])"


def test_a_portable_sql_field_becomes_a_source_column():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["expression"] = {"sql": "c"}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bim = _convert(semantic_model)
    assert _column(_table(bim, "T"), "C")["sourceColumn"] == "c"


def test_a_non_string_portable_sql_form_is_rejected():
    with pytest.raises(ConversionError, match="sql must be a string"):
        _metric_dax_for({"sql": 42})


@pytest.mark.parametrize(
    ("dialects", "expected_dax", "expected_dialect"),
    [
        (
            [
                {"dialect": "BIGQUERY", "expression": "SUM(c + c)"},
                {"dialect": "OSSIE_SQL_2026", "expression": "SUM(c)"},
            ],
            "SUM('T'[C])",
            "OSSIE_SQL_2026",
        ),
        (
            [
                {"dialect": "OSSIE_SQL_2026", "expression": "SUM(c)"},
                {"dialect": "ANSI_SQL", "expression": "COUNT(c)"},
            ],
            "COUNTA('T'[C])",
            "ANSI_SQL",
        ),
        (
            [
                {"dialect": "MAQL", "expression": "Count(C)"},
                {"dialect": "BIGQUERY", "expression": "SUM(c)"},
            ],
            "SUM('T'[C])",
            "BIGQUERY",
        ),
    ],
)
def test_the_best_readable_metric_dialect_is_selected(
    dialects, expected_dax, expected_dialect
):
    semantic_model = _minimal(
        metrics=[{"name": "M", "expression": {"nonportable_dialects": dialects}}]
    )
    with pytest.warns(UserWarning, match="no home table recorded"):
        bim = _convert(semantic_model)
    measure = _table(bim, "T")["measures"][0]
    assert measure["expression"] == expected_dax
    assert _annotation(measure, "OssieExpressionDialect") == expected_dialect
    assert _annotation(measure, "OssieExpression") == next(
        entry["expression"] for entry in dialects if entry["dialect"] == expected_dialect
    )


def test_an_untranslatable_preferred_expression_is_not_replaced_without_warning():
    semantic_model = _minimal(
        metrics=[
            {
                "name": "M",
                "expression": {
                    "nonportable_dialects": [
                        {"dialect": "ANSI_SQL", "expression": "SUM(c + c)"},
                        {"dialect": "OSSIE_SQL_2026", "expression": "SUM(c)"},
                    ]
                },
            }
        ]
    )
    with pytest.warns(UserWarning, match="a 'ANSI_SQL' expression could not be translated"):
        bim = _convert(semantic_model)
    measure = _table(bim, "T")["measures"][0]
    assert measure["expression"] == "BLANK()"
    assert _annotation(measure, "OssieExpressionDialect") == "ANSI_SQL"
    assert _annotation(measure, "OssieExpression") == "SUM(c + c)"


def test_an_unsupported_ossie_sql_metric_is_reported_and_preserved():
    semantic_model = _minimal(
        metrics=[
            {"name": "M", "expression": make_expression("SUM(c + c)", "OSSIE_SQL_2026")}
        ]
    )
    with pytest.warns(
        UserWarning, match="a 'OSSIE_SQL_2026' expression could not be translated"
    ):
        bim = _convert(semantic_model)
    measure = _table(bim, "T")["measures"][0]
    assert measure["expression"] == "BLANK()"
    assert _annotation(measure, "OssieExpressionDialect") == "OSSIE_SQL_2026"
    assert _annotation(measure, "OssieExpression") == "SUM(c + c)"


def test_dax_is_preferred_over_ossie_sql():
    semantic_model = _minimal(
        metrics=[
            {
                "name": "M",
                "expression": {
                    "nonportable_dialects": [
                        {"dialect": "OSSIE_SQL_2026", "expression": "SUM(c)"},
                        {"dialect": "DAX", "expression": "COUNTROWS(T)"},
                    ]
                },
            }
        ]
    )

    with pytest.warns(UserWarning, match="no home table recorded"):
        bim = _convert(semantic_model)
    measure = _table(bim, "T")["measures"][0]
    assert measure["expression"] == "COUNTROWS(T)"
    assert "annotations" not in measure


def _core_schema():
    return json.loads(
        (FIXTURES / "ossie-schema-0.3.0.dev0.json").read_text(encoding="utf-8")
    )


def test_the_tpcds_example_in_the_sql_form_is_valid_against_the_spec(tpcds_osi):
    schema = _core_schema()
    ossie = tpcds_osi
    for element in [f for d in ossie["datasets"] for f in d["fields"]] + ossie["metrics"]:
        element["expression"] = _sql_form(element["expression"])
    jsonschema.validate(ossie, schema)


def _sql_form(expression):
    """Use portable SQL directly, or rewrite a legacy example's ANSI_SQL entry."""
    if "sql" in expression:
        return {"sql": expression["sql"]}
    text = next(
        e["expression"] for e in expression["nonportable_dialects"] if e["dialect"] == "ANSI_SQL"
    )
    return {"sql": text}


@pytest.mark.parametrize("form", ["ANSI_SQL", "OSSIE_SQL_2026", "sql"])
def test_all_tpcds_example_metrics_translate_to_dax(form, tpcds_osi):
    ossie = tpcds_osi
    elements = [field for dataset in ossie["datasets"] for field in dataset["fields"]]
    elements += ossie["metrics"]
    for element in elements:
        expression = _sql_form(element["expression"])
        element["expression"] = (
            expression if form == "sql" else make_expression(expression["sql"], form)
        )
    # The portable `sql` form reads as OSSIE_SQL_2026.
    dialect = "OSSIE_SQL_2026" if form == "sql" else form
    jsonschema.validate(ossie, _core_schema())

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bim = convert_ossie_to_semantic_model(ossie)

    column = _column(_table(bim, "customer"), "customer_full_name")
    assert column["expression"] == (
        "'customer'[c_first_name] & \" \" & 'customer'[c_last_name]"
    )
    assert _annotation(column, "OssieExpressionDialect") == dialect

    measures = {
        measure["name"]: measure
        for table in bim["model"]["tables"]
        for measure in table.get("measures") or []
    }
    assert measures["total_sales"]["expression"] == (
        "SUM('store_sales'[ss_ext_sales_price])"
    )
    assert measures["total_profit"]["expression"] == (
        "SUM('store_sales'[ss_net_profit])"
    )
    assert measures["customer_lifetime_value"]["expression"] == (
        "DIVIDE(SUM('store_sales'[ss_ext_sales_price]), "
        "DISTINCTCOUNTNOBLANK('customer'[c_customer_sk]))"
    )
    assert measures["sales_by_brand"]["expression"] == (
        "SUM('store_sales'[ss_ext_sales_price])"
    )
    assert measures["store_productivity"]["expression"] == (
        "DIVIDE(SUM('store_sales'[ss_ext_sales_price]), "
        "SUM('store'[s_number_employees]))"
    )
    assert _annotation(measures["total_sales"], "OssieExpressionDialect") == dialect
    # cumulative_sales, brand_rank_in_store, and monthly_sales_change each wrap an
    # aggregate in a window (OVER/PARTITION BY/RANK/LAG), which this translator
    # refuses rather than guesses at -- BLANK() is the correct, documented outcome.
    window_function_metrics = {
        "cumulative_sales",
        "brand_rank_in_store",
        "monthly_sales_change",
    }
    for name, measure in measures.items():
        if name in window_function_metrics:
            assert measure["expression"] == "BLANK()"
        else:
            assert measure["expression"] != "BLANK()"


def test_a_translated_sql_measure_preserves_its_source_expression():
    semantic_model = _minimal(
        metrics=[{"name": "M", "expression": make_expression("SUM(c)", "ANSI_SQL")}]
    )

    with pytest.warns(UserWarning, match="no home table recorded"):
        bim = _convert(semantic_model)
    measure = _table(bim, "T")["measures"][0]
    assert measure["expression"] == "SUM('T'[C])"
    assert _annotation(measure, "OssieExpressionDialect") == "ANSI_SQL"
    assert _annotation(measure, "OssieExpression") == "SUM(c)"


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(c + c)",  # aggregate over an expression
        "SUM(DISTINCT c)",  # no DAX equivalent
        "COUNT(DISTINCT c, c)",  # multi-column DISTINCT
        "PERCENTILE_CONT(c, 0.5)",  # DAX spells this differently per interpolation
        "SUM(c) FILTER (WHERE c > 1)",
        "COUNT(c) OVER ()",
        "SUM(nonexistent)",  # does not resolve to a modelled column
        "CASE WHEN c THEN 1 END",
        "c",  # not an aggregate at all
    ],
)
def test_an_unsupported_sql_expression_is_never_guessed(sql):
    """Anything outside the curated set must use a visible placeholder, never a guess."""
    assert _metric_dax(sql) == "BLANK()"


def test_a_column_in_two_datasets_is_too_ambiguous_to_translate():
    semantic_model = _minimal(
        metrics=[{"name": "M", "expression": make_expression("SUM(c)", "ANSI_SQL")}]
    )
    # A second dataset exposing the same column name: DAX must name one table, and
    # guessing which was meant is exactly what this converter refuses to do.
    semantic_model["datasets"].append(
        {
            "name": "T2",
            "source": "dbo.t2",
            "fields": [
                {
                    "name": "C",
                    "datatype": "String",
                    "expression": make_expression("c", "ANSI_SQL"),
                }
            ],
        }
    )
    with pytest.warns(UserWarning, match="does not resolve to exactly one"):
        bim = _convert(semantic_model)
    assert _table(bim, "T")["measures"][0]["expression"] == "BLANK()"


def test_a_non_sql_dialect_is_not_parsed_as_sql():
    assert _metric_dax("SUM([Measures].[x])", "MDX") == "BLANK()"


def test_a_metric_without_a_home_table_lands_on_the_first_table():
    semantic_model = _minimal(
        metrics=[{"name": "Rows", "expression": make_expression("COUNTROWS(T)", "DAX")}]
    )
    with pytest.warns(UserWarning, match="no home table recorded"):
        bim = _convert(semantic_model)
    assert _table(bim, "T")["measures"][0]["name"] == "Rows"


# --- relationships ---------------------------------------------------------


def test_relationships_are_restored_with_their_original_orientation(bim_out, bim):
    by_name = {r["name"]: r for r in bim_out["model"]["relationships"]}
    original = {r["name"]: r for r in bim["model"]["relationships"]}
    # "e5f6a7b8" is authored many-to-one and must survive the round trip verbatim.
    assert by_name["e5f6a7b8"] == original["e5f6a7b8"]
    assert by_name["a1b2c3d4"] == original["a1b2c3d4"]


def test_a_composite_relationship_is_reported_as_unsupported():
    semantic_model = _minimal(
        relationships=[
            {
                "name": "r",
                "from": "T",
                "to": "T",
                "from_columns": ["A", "B"],
                "to_columns": ["A", "B"],
            }
        ]
    )
    with pytest.warns(UserWarning, match="single column pair"):
        bim = _convert(semantic_model)
    assert "relationships" not in bim["model"]


def test_a_relationship_to_a_missing_column_is_skipped():
    semantic_model = _minimal(
        relationships=[
            {
                "name": "r",
                "from": "T",
                "to": "T",
                "from_columns": ["C"],
                "to_columns": ["Nope"],
            }
        ]
    )
    with pytest.warns(UserWarning, match="is not in the model"):
        bim = _convert(semantic_model)
    assert "relationships" not in bim["model"]


def test_a_legacy_relationship_stash_keeps_non_cardinality_metadata():
    semantic_model = {
        "name": "m",
        "datasets": [
            {
                "name": "A",
                "source": "a",
                "fields": [{"name": "K", "expression": make_expression("k", "ANSI_SQL")}],
            },
            {
                "name": "B",
                "source": "b",
                "fields": [{"name": "K", "expression": make_expression("k", "ANSI_SQL")}],
            },
        ],
        "relationships": [
            {
                "name": "customer_sales",
                "from": "A",
                "to": "B",
                "from_columns": ["K"],
                "to_columns": ["K"],
            }
        ],
    }
    write_stash(
        semantic_model["relationships"][0],
        {
            "fromCardinality": "many",
            "toCardinality": "one",
            "isActive": True,
            "crossFilteringBehavior": "bothDirections",
            "relyOnReferentialIntegrity": True,
        },
    )

    relationship = _convert(semantic_model)["model"]["relationships"][0]
    assert "fromCardinality" not in relationship
    assert "toCardinality" not in relationship
    assert relationship["isActive"] is True
    assert relationship["crossFilteringBehavior"] == "bothDirections"
    assert relationship["relyOnReferentialIntegrity"] is True


# --- stashed references to edited objects -----------------------------------
#
# Perspectives, roles, hierarchies and the other objects Apache Ossie cannot represent
# are replayed from the stash. After an edit to the Ossie document, export removes and
# reports whatever names an object that is no longer in the model.


def _export_edited(model, *edits):
    document = copy.deepcopy(model)
    for edit in edits:
        edit(document)
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        bim = _convert(document)
    return bim, [str(warning.message) for warning in recorded]


def _without_metric(name):
    def edit(document):
        document["metrics"] = [m for m in document["metrics"] if m["name"] != name]

    return edit


def _renamed_metric(old, new):
    def edit(document):
        next(m for m in document["metrics"] if m["name"] == old)["name"] = new

    return edit


def _without_field(dataset, field):
    def edit(document):
        owner = next(d for d in document["datasets"] if d["name"] == dataset)
        owner["fields"] = [f for f in owner["fields"] if f["name"] != field]

    return edit


def _renamed_field(dataset, old, new):
    def edit(document):
        owner = next(d for d in document["datasets"] if d["name"] == dataset)
        next(f for f in owner["fields"] if f["name"] == old)["name"] = new

    return edit


def _without_dataset(name):
    """Delete a dataset with its relationships and the metrics that live on it."""

    def edit(document):
        document["datasets"] = [d for d in document["datasets"] if d["name"] != name]
        document["relationships"] = [
            r for r in document["relationships"] if name not in (r["from"], r["to"])
        ]
        document["metrics"] = [
            m for m in document["metrics"] if read_stash(m).get("table") != name
        ]

    return edit


def _with_model_stash(change):
    def edit(document):
        stash = read_stash(document)
        change(stash)
        write_stash(document, stash)

    return edit


def _excluded_table(stash, name):
    return next(t for t in stash["excludedTables"] if t["name"] == name)


def _relationship_names(bim):
    return {r["name"] for r in bim["model"].get("relationships", [])}


def test_an_unedited_round_trip_removes_no_stashed_reference(model):
    _, reports = _export_edited(model)
    assert not [r for r in reports if "is not in the model" in r]


@pytest.mark.parametrize(
    "edit",
    [_without_metric("Total Sales"), _renamed_metric("Total Sales", "Revenue")],
    ids=["deleted", "renamed"],
)
def test_a_perspective_loses_a_metric_that_is_gone(model, edit):
    bim, reports = _export_edited(model, edit)

    (perspective,) = bim["model"]["perspectives"]
    assert perspective["tables"] == [{"name": "Sales", "measures": []}]
    assert (
        "[perspective 'Executive'] measure 'Sales'[Total Sales] is not in the model; "
        "removed from the perspective" in reports
    )


def test_a_deleted_sort_by_column_is_cleared(model):
    bim, reports = _export_edited(model, _without_field("Calendar", "Date"))

    assert "sortByColumn" not in _column(_table(bim, "Calendar"), "FiscalYear")
    assert (
        "[table 'Calendar' column 'FiscalYear'] sort-by column 'Date' is not in the "
        "model; sortByColumn removed" in reports
    )


def test_a_hierarchy_loses_the_level_of_a_deleted_column(model):
    bim, reports = _export_edited(model, _without_field("Calendar", "FiscalYear"))

    (hierarchy,) = _table(bim, "Calendar")["hierarchies"]
    assert hierarchy["levels"] == [{"name": "Date", "ordinal": 1, "column": "Date"}]
    assert (
        "[table 'Calendar' hierarchy 'Calendar Drilldown'] column 'FiscalYear' is not in "
        "the model; level 'Year' removed" in reports
    )


def test_a_hierarchy_with_no_level_left_is_removed_everywhere(model):
    def list_the_calendar_in_the_perspective(stash):
        stash["perspectives"][0]["tables"].append(
            {
                "name": "Calendar",
                "columns": [{"name": "Date"}],
                "hierarchies": [{"name": "Calendar Drilldown"}],
            }
        )

    bim, reports = _export_edited(
        model,
        _with_model_stash(list_the_calendar_in_the_perspective),
        _without_field("Calendar", "FiscalYear"),
        _without_field("Calendar", "Date"),
    )

    assert not _table(bim, "Calendar").get("hierarchies")
    assert bim["model"]["perspectives"][0]["tables"][1] == {
        "name": "Calendar",
        "columns": [],
        "hierarchies": [],
    }
    assert (
        "[table 'Calendar' hierarchy 'Calendar Drilldown'] no level is left; "
        "hierarchy removed" in reports
    )
    assert (
        "[perspective 'Executive'] hierarchy 'Calendar'[Calendar Drilldown] is not in the "
        "model; removed from the perspective" in reports
    )


@pytest.mark.parametrize(
    ("dataset", "field", "relationship", "endpoint"),
    [
        ("Sales", "ShipDate", "inactive-one", "'Sales'[ShipDate]"),
        ("Sales", "Amount", "many-to-many", "'Sales'[Amount]"),
        ("Customer", "Country", "many-to-many", "'Customer'[Country]"),
        ("Calendar", "Date", "calendar-to-localdate", "'Calendar'[Date]"),
    ],
)
def test_a_relationship_kept_aside_is_removed_with_its_endpoint(
    model, dataset, field, relationship, endpoint
):
    bim, reports = _export_edited(model, _without_field(dataset, field))

    assert relationship not in _relationship_names(bim)
    assert (
        f"[relationship '{relationship}'] column {endpoint} is not in the model; "
        "relationship removed" in reports
    )


def _without_role_permissions(stash):
    stash["roles"][0]["tablePermissions"] = []


def test_a_deleted_dataset_is_removed_from_perspectives_and_relationships(model):
    bim, reports = _export_edited(
        model, _with_model_stash(_without_role_permissions), _without_dataset("Sales")
    )

    assert bim["model"]["perspectives"] == [{"name": "Executive", "tables": []}]
    assert _relationship_names(bim) == {"calendar-to-localdate"}
    for report in (
        "[perspective 'Executive'] table 'Sales' is not in the model; removed from the "
        "perspective",
        "[relationship 'inactive-one'] table 'Sales' is not in the model; relationship "
        "removed",
    ):
        assert report in reports


# A role permission is security, and a rename cannot be told apart from a deletion: once
# the object is renamed, dropping its permission would show the renamed column to the role,
# or lift the row filter from the renamed table. So export stops instead of removing it.


def test_a_table_permission_on_a_dataset_that_is_gone_stops_the_export(model):
    with pytest.raises(
        ConversionError,
        match=r"role 'Regional Manager' has a table permission on 'Sales', which is not "
        r"in the model",
    ):
        _export_edited(model, _without_dataset("Sales"))


def test_a_column_permission_on_a_renamed_field_stops_the_export(model):
    def hide_the_email(stash):
        stash["roles"][0]["tablePermissions"].append(
            {"name": "Customer", "columnPermissions": [
                {"name": "Email", "metadataPermission": "none"}
            ]}
        )

    with pytest.raises(
        ConversionError,
        match=r"role 'Regional Manager' has a column permission on 'Customer'\[Email\], "
        r"which is not in the model",
    ):
        _export_edited(
            model,
            _with_model_stash(hide_the_email),
            _renamed_field("Customer", "Email", "EmailAddress"),
        )


def test_every_stale_role_permission_is_named_in_one_error(model):
    def add_roles(stash):
        stash["roles"][0]["tablePermissions"].append(
            {"name": "Customer", "columnPermissions": [
                {"name": "Email", "metadataPermission": "none"},
                {"name": "Country", "metadataPermission": "none"},
            ]}
        )
        stash["roles"].append(
            {"name": "Auditor", "modelPermission": "read", "tablePermissions": [
                {"name": "Calendar", "filterExpression": "TRUE()"},
                {"name": "Sales", "columnPermissions": [
                    {"name": "ShipDate", "metadataPermission": "none"}
                ]},
            ]}
        )

    with pytest.raises(ConversionError) as raised:
        _export_edited(
            model,
            _with_model_stash(add_roles),
            _without_field("Customer", "Email"),
            _without_field("Sales", "ShipDate"),
            _without_dataset("Calendar"),
        )

    message = str(raised.value)
    for stale in (
        "role 'Regional Manager' has a column permission on 'Customer'[Email]",
        "role 'Auditor' has a table permission on 'Calendar'",
        "role 'Auditor' has a column permission on 'Sales'[ShipDate]",
    ):
        assert stale in message
    assert "Country" not in message
    assert "POWER_BI" in message


# Row-level security filters travel through active relationships, so removing a stale
# relationship that carries a role's filter would lift it from the table it reaches. As
# with permissions, a rename cannot be told apart from a deletion, so export stops.


def _with_role_filter(table, role="By Table"):
    def add_role(stash):
        stash["roles"].append(
            {"name": role, "modelPermission": "read", "tablePermissions": [
                {"name": table, "filterExpression": "TRUE()"}
            ]}
        )

    return _with_model_stash(add_role)


def _with_relationship_kept_aside(name, **properties):
    def change(stash):
        next(r for r in stash["excludedRelationships"] if r["name"] == name).update(
            properties
        )

    return _with_model_stash(change)


def test_a_stale_relationship_that_carries_a_role_filter_stops_the_export(model):
    with pytest.raises(
        ConversionError,
        match=r"relationship 'many-to-many' carries the filter of role 'By Country' from "
        r"'Customer' to 'Sales', and column 'Sales'\[Amount\] is not in the model",
    ):
        _export_edited(
            model,
            _with_role_filter("Customer", role="By Country"),
            _renamed_field("Sales", "Amount", "Revenue"),
        )


@pytest.mark.parametrize(
    "properties",
    [
        {"securityFilteringBehavior": "bothDirections"},
        {"fromCardinality": "one", "toCardinality": "one"},
    ],
    ids=["both-directions", "one-to-one"],
)
def test_a_relationship_that_filters_both_ways_carries_a_filter_from_the_many_side(
    model, properties
):
    with pytest.raises(
        ConversionError,
        match=r"relationship 'many-to-many' carries the filter of role 'Regional Manager' "
        r"from 'Sales' to 'Customer', and column 'Customer'\[Country\] is not in the model",
    ):
        _export_edited(
            model,
            _with_relationship_kept_aside("many-to-many", **properties),
            _without_field("Customer", "Country"),
        )


def test_a_role_filter_is_followed_through_the_tables_it_reaches(model):
    # Calendar filters Sales through an Apache Ossie relationship, and Sales filters
    # Customer through the many-to-many relationship kept aside on import.
    with pytest.raises(
        ConversionError,
        match=r"relationship 'many-to-many' carries the filter of role 'By Calendar' from "
        r"'Sales' to 'Customer'",
    ):
        _export_edited(
            model,
            _with_model_stash(_without_role_permissions),
            _with_role_filter("Calendar", role="By Calendar"),
            _with_relationship_kept_aside(
                "many-to-many", securityFilteringBehavior="bothDirections"
            ),
            _without_field("Customer", "Country"),
        )


def test_a_stale_relationship_that_carries_no_role_filter_is_removed(model):
    # The inactive relationship carries no filter, and the many-to-many one filters
    # Sales from Customer, not the other way, so neither carries the role's filter.
    bim, reports = _export_edited(
        model,
        _with_role_filter("Calendar"),
        _without_field("Sales", "ShipDate"),
        _without_field("Customer", "Country"),
    )

    assert not {"inactive-one", "many-to-many"} & _relationship_names(bim)
    for report in (
        "[relationship 'inactive-one'] column 'Sales'[ShipDate] is not in the model; "
        "relationship removed",
        "[relationship 'many-to-many'] column 'Customer'[Country] is not in the model; "
        "relationship removed",
    ):
        assert report in reports


def test_an_ossie_relationship_on_a_renamed_field_that_carries_a_role_filter_stops_the_export(
    model,
):
    # The relationship itself is in the Apache Ossie document, and skipped on export
    # because the field it names is gone.
    with pytest.raises(
        ConversionError,
        match=r"relationship 'Sales_CustomerKey_to_Customer_CustomerKey' carries the filter "
        r"of role 'By Customer' from 'Customer' to 'Sales', and column "
        r"'Sales'\[CustomerKey\] is not in the model",
    ):
        _export_edited(
            model,
            _with_role_filter("Customer", role="By Customer"),
            _renamed_field("Sales", "CustomerKey", "CustKey"),
        )


def test_an_ossie_relationship_that_carries_no_role_filter_is_skipped(model):
    # The role filters Sales, the many side, so the relationship carries no filter.
    bim, reports = _export_edited(model, _renamed_field("Sales", "CustomerKey", "CustKey"))

    assert "a1b2c3d4" not in _relationship_names(bim)
    assert (
        "[relationship 'Sales_CustomerKey_to_Customer_CustomerKey'] column "
        "'Sales'[CustomerKey] is not in the model; relationship skipped" in reports
    )


def test_stale_permissions_and_relationships_are_named_in_one_error(model):
    with pytest.raises(ConversionError) as raised:
        _export_edited(
            model,
            _with_role_filter("Customer", role="By Country"),
            _with_role_filter("Calendar", role="By Calendar"),
            _renamed_field("Sales", "Amount", "Revenue"),
            _without_dataset("Calendar"),
        )

    message = str(raised.value)
    for stale in (
        "role 'By Calendar' has a table permission on 'Calendar', which is not in the model",
        "relationship 'many-to-many' carries the filter of role 'By Country'",
    ):
        assert stale in message
    assert "excludedRelationships" in message


def test_a_variation_is_removed_with_its_relationship(model):
    def remove_the_local_date_table(stash):
        stash["excludedTables"].remove(
            _excluded_table(stash, "LocalDateTable_9f2a1b3c")
        )

    bim, reports = _export_edited(model, _with_model_stash(remove_the_local_date_table))

    assert "variations" not in _column(_table(bim, "Calendar"), "Date")
    assert (
        "[table 'Calendar' column 'Date' variation 'Variation'] relationship "
        "'calendar-to-localdate' is not in the model; variation removed" in reports
    )


def test_a_variation_keeps_its_relationship_when_only_its_hierarchy_is_gone(model):
    def remove_the_date_hierarchy(stash):
        del _excluded_table(stash, "LocalDateTable_9f2a1b3c")["hierarchies"]

    bim, reports = _export_edited(model, _with_model_stash(remove_the_date_hierarchy))

    (variation,) = _column(_table(bim, "Calendar"), "Date")["variations"]
    assert variation == {
        "name": "Variation",
        "isDefault": True,
        "relationship": "calendar-to-localdate",
    }
    assert (
        "[table 'Calendar' column 'Date' variation 'Variation'] hierarchy "
        "'LocalDateTable_9f2a1b3c'[Date Hierarchy] is not in the model; default "
        "hierarchy removed" in reports
    )


def test_translations_lose_objects_that_are_gone(model):
    def add_translations(stash):
        stash["cultures"][0]["translations"] = {
            "model": {
                "name": "Model",
                "tables": [
                    {
                        "name": "Sales",
                        "columns": [
                            {"name": "ShipDate", "translatedCaption": "Versanddatum"},
                            {"name": "Amount", "translatedCaption": "Betrag"},
                        ],
                        "measures": [{"name": "Total Sales", "translatedCaption": "Umsatz"}],
                    },
                    {
                        "name": "Calendar",
                        "hierarchies": [
                            {
                                "name": "Calendar Drilldown",
                                "levels": [
                                    {"name": "Year", "translatedCaption": "Jahr"},
                                    {"name": "Date", "translatedCaption": "Datum"},
                                ],
                            }
                        ],
                    },
                    {"name": "Customer", "translatedCaption": "Kunde"},
                ],
            }
        }

    bim, reports = _export_edited(
        model,
        _with_model_stash(add_translations),
        _without_field("Sales", "ShipDate"),
        _without_metric("Total Sales"),
        _without_field("Calendar", "FiscalYear"),
        _without_dataset("Customer"),
    )

    tables = bim["model"]["cultures"][0]["translations"]["model"]["tables"]
    assert tables == [
        {
            "name": "Sales",
            "columns": [{"name": "Amount", "translatedCaption": "Betrag"}],
            "measures": [],
        },
        {
            "name": "Calendar",
            "hierarchies": [
                {
                    "name": "Calendar Drilldown",
                    "levels": [{"name": "Date", "translatedCaption": "Datum"}],
                }
            ],
        },
    ]
    for report in (
        "[culture 'en-US'] column 'Sales'[ShipDate] is not in the model; "
        "translation removed",
        "[culture 'en-US'] measure 'Sales'[Total Sales] is not in the model; "
        "translation removed",
        "[culture 'en-US'] level 'Year' of hierarchy 'Calendar'[Calendar Drilldown] is "
        "not in the model; translation removed",
        "[culture 'en-US'] table 'Customer' is not in the model; translation removed",
    ):
        assert report in reports


def test_stashed_references_match_names_case_insensitively(model):
    """Power BI resolves object names case-insensitively, so a differently cased
    reference still names the object and is kept."""

    def recase(stash):
        stash["perspectives"][0]["tables"][0] = {
            "name": "SALES",
            "measures": [{"name": "total sales"}],
        }
        stash["roles"][0]["tablePermissions"][0]["name"] = "sales"

    bim, reports = _export_edited(model, _with_model_stash(recase))

    assert bim["model"]["perspectives"][0]["tables"][0]["measures"] == [
        {"name": "total sales"}
    ]
    assert bim["model"]["roles"][0]["tablePermissions"][0]["name"] == "sales"
    assert not [r for r in reports if "is not in the model" in r]


@pytest.mark.parametrize(
    "edit",
    [_without_metric("Order Count"), _without_field("Sales", "SalesKey")],
    ids=["metric", "field"],
)
def test_deleting_an_object_nothing_references_reports_nothing_stale(model, edit):
    _, reports = _export_edited(model, edit)
    assert not [r for r in reports if "is not in the model" in r]


# --- other vendors ---------------------------------------------------------


def test_another_vendors_extensions_are_reported_as_dropped():
    semantic_model = _minimal()
    write_stash_for_other_vendor(semantic_model["datasets"][0])
    with pytest.warns(
        UserWarning, match="foreign nonportable_extensions for vendor 'DATABRICKS'"
    ):
        _convert(semantic_model)


@pytest.mark.parametrize(("extension", "vendor"), [
    ({"vendor_name": None, "vendor": "SNOWFLAKE"}, "SNOWFLAKE"),
    ({"vendor_name": "", "vendor": "SNOWFLAKE"}, "SNOWFLAKE"),
    ({}, "<unknown>"),
])
def test_legacy_extension_vendor_is_reported_in_warning(extension, vendor):
    semantic_model = _minimal()
    semantic_model["datasets"][0]["custom_extensions"] = [extension]
    document = {"version": "0.1.1", "semantic_model": [semantic_model]}
    with pytest.warns(UserWarning, match=f"vendor '{vendor}'"):
        convert_ossie_to_semantic_model(document)
    assert semantic_model["datasets"][0]["custom_extensions"] == [extension]


def test_wrapped_native_extension_is_replayed():
    model = _minimal(custom_extensions=[{
        "vendor": "POWER_BI", "content": '{"culture":"fr-FR"}',
    }])
    result = convert_ossie_to_semantic_model({"version": "0.1.1", "semantic_model": [model]})
    assert result["model"]["culture"] == "fr-FR"


def test_wrapped_field_extension_is_replayed_without_mutating_input():
    model = _minimal()
    field = model["datasets"][0]["fields"][0]
    extension = {"vendor_name": "POWER_BI", "data": '{"formatString":"0.00"}'}
    field["custom_extensions"] = [extension]
    result = convert_ossie_to_semantic_model({"version": "0.1.1", "semantic_model": [model]})
    assert _column(_table(result, "T"), "C")["formatString"] == "0.00"
    assert field["custom_extensions"] == [extension]
    assert "nonportable_extensions" not in field


@pytest.mark.parametrize("entry", [None, 42, "invalid"])
def test_wrapped_non_mapping_extension_is_rejected(entry):
    model = _minimal(custom_extensions=[entry])
    with pytest.raises(ConversionError, match="entries must be mappings"):
        convert_ossie_to_semantic_model({"version": "0.1.1", "semantic_model": [model]})


@pytest.mark.parametrize("payload_key", ["data", "content"])
def test_wrapped_invalid_native_json_is_rejected(payload_key):
    model = _minimal(custom_extensions=[{"vendor_name": "POWER_BI", payload_key: "{invalid"}])
    with pytest.raises(ConversionError, match="invalid JSON"):
        convert_ossie_to_semantic_model({"version": "0.1.1", "semantic_model": [model]})


def test_wrapped_mixed_extension_formats_are_rejected():
    model = _minimal(custom_extensions=[], nonportable_extensions=[])
    with pytest.raises(ConversionError, match="cannot mix legacy and current extensions"):
        convert_ossie_to_semantic_model({"version": "0.1.1", "semantic_model": [model]})


def test_wrapped_legacy_dialects_are_read_without_mutating_input():
    model = _minimal()
    field = model["datasets"][0]["fields"][0]
    field["expression"] = {"dialects": [{"dialect": "ANSI_SQL", "expression": "c_legacy"}]}
    result = convert_ossie_to_semantic_model({"version": "0.1.1", "semantic_model": [model]})
    assert _column(_table(result, "T"), "C")["sourceColumn"] == "c_legacy"
    assert field["expression"] == {
        "dialects": [{"dialect": "ANSI_SQL", "expression": "c_legacy"}]
    }


def test_wrapped_mixed_dialect_formats_are_rejected():
    model = _minimal()
    model["datasets"][0]["fields"][0]["expression"] = {
        "dialects": [{"dialect": "ANSI_SQL", "expression": "c"}],
        "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "c"}],
    }
    with pytest.raises(ConversionError, match="cannot mix legacy dialects"):
        convert_ossie_to_semantic_model({"version": "0.1.1", "semantic_model": [model]})


def write_stash_for_other_vendor(obj):
    obj.setdefault("nonportable_extensions", []).append(
        {"vendor_name": "DATABRICKS", "data": {}}
    )


# --- round trip ------------------------------------------------------------


def test_a_model_survives_a_round_trip(bim, bim_out):
    """A ``model.bim`` converted to Apache Ossie and back is the same model."""
    original = {t["name"]: t for t in bim["model"]["tables"]}
    result = {t["name"]: t for t in bim_out["model"]["tables"]}
    assert set(original) == set(result)

    for name, table in original.items():
        assert _normalize(table) == _normalize(result[name]), name

    assert _normalize(bim["model"]["relationships"]) == _normalize(
        bim_out["model"]["relationships"]
    )


def _normalize(node):
    """Compare TMSL structurally, ignoring key order and the string/array text form."""
    if isinstance(node, dict):
        return {key: _normalize(value) for key, value in sorted(node.items())}
    if isinstance(node, list):
        if node and all(isinstance(item, str) for item in node):
            return "\n".join(node)
        return [_normalize(item) for item in node]
    return node


def test_cli_round_trip(tmp_path):
    from ossie_microsoft.cli import main

    osi_path = tmp_path / "model.yaml"
    bim_path = tmp_path / "model.bim"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert main(["import", "-i", str(FIXTURES / "sales_model.bim"), "-o", str(osi_path)]) == 0
        assert main(["export", "-i", str(osi_path), "-o", str(bim_path)]) == 0

    written = json.loads(bim_path.read_text(encoding="utf-8"))
    assert written["name"] == "sales_model"
    assert bim_path.read_text(encoding="utf-8").endswith("\n")


def test_cli_exports_a_wrapped_snowflake_0_1_1_model(tmp_path, capsys):
    from ossie_microsoft.cli import main

    source = FIXTURES / "snowflake_semantic_view_0_1_1.yaml"
    output = tmp_path / "model.bim"
    assert main(["export", "-i", str(source), "-o", str(output)]) == 0

    bim = json.loads(output.read_text(encoding="utf-8"))
    assert bim["name"] == "retail_sales"
    assert bim["model"]["description"] == "Retail orders and revenue"
    orders = _table(bim, "orders")
    assert orders["partitions"][0]["source"]["entityName"] == "sales_orders"
    assert _column(orders, "order_id")["isKey"] is True
    assert _column(orders, "net_amount")["sourceColumn"] == "net_amount"
    assert orders["measures"][0]["name"] == "net_revenue"
    assert orders["measures"][0]["expression"] == "SUM('orders'[net_amount])"
    diagnostics = capsys.readouterr().err
    assert "vendor 'SNOWFLAKE'" in diagnostics
    assert "targets Apache Ossie spec" not in diagnostics


def test_cli_export_reports_errors_without_traceback(tmp_path, capsys):
    from ossie_microsoft.cli import main

    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 0.3.0.dev0\n", encoding="utf-8")
    assert main(["export", "-i", str(bad)]) == 1
    assert "Error:" in capsys.readouterr().err


def test_stash_data_that_is_a_json_string_is_rejected():
    from ossie_microsoft import ConversionError

    semantic_model = _minimal()
    semantic_model["nonportable_extensions"] = [
        {"vendor_name": "POWER_BI", "data": '{"lineageTag": "abc"}'}
    ]
    with pytest.raises(ConversionError):
        _convert(semantic_model)


def test_a_written_stash_round_trips():
    obj = {}
    write_stash(obj, {"a": 1})
    restored = yaml.safe_load(yaml.safe_dump(obj))
    assert restored["nonportable_extensions"][0]["data"] == {"_v": 2, "a": 1}
    assert read_stash(restored) == {"a": 1}


def test_import_export_is_stable_across_two_passes(bim):
    """Converting twice produces the same model, so the pipeline has no drift."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        first = convert_ossie_to_semantic_model(
            yaml.safe_load(convert_semantic_model_to_ossie(bim))
        )
        second = convert_ossie_to_semantic_model(
            yaml.safe_load(convert_semantic_model_to_ossie(first))
        )
    assert first == second


def test_an_unknown_tmsl_property_is_preserved():
    # The stash is a deny-list, so TMSL properties this converter has never heard of
    # still survive a round trip.
    bim = {
        "name": "m",
        "someFutureDocumentProperty": 7,
        "model": {
            "someFutureModelProperty": "x",
            "tables": [
                {
                    "name": "T",
                    "someFutureTableProperty": True,
                    "columns": [
                        {
                            "name": "C",
                            "dataType": "string",
                            "sourceColumn": "c",
                            "keepUniqueRows": True,
                            "alignment": "right",
                            "displayOrdinal": 7,
                            "sourceProviderType": "bigint",
                        }
                    ],
                }
            ],
        },
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert_ossie_to_semantic_model(
            yaml.safe_load(convert_semantic_model_to_ossie(bim))
        )
    assert result["someFutureDocumentProperty"] == 7
    assert result["model"]["someFutureModelProperty"] == "x"
    table = _table(result, "T")
    assert table["someFutureTableProperty"] is True
    column = _column(table, "C")
    assert column["keepUniqueRows"] is True
    assert column["alignment"] == "right"
    assert column["displayOrdinal"] == 7
    assert column["sourceProviderType"] == "bigint"


def test_a_row_number_column_is_restored():
    # It is kept out of the vendor-neutral model but is not lost.
    bim = {
        "name": "m",
        "model": {
            "tables": [
                {
                    "name": "T",
                    "columns": [
                        {"name": "RowNumber", "type": "rowNumber", "dataType": "int64"},
                        {"name": "C", "dataType": "string", "sourceColumn": "c"},
                    ],
                }
            ]
        },
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        osi = yaml.safe_load(convert_semantic_model_to_ossie(bim))
        result = convert_ossie_to_semantic_model(osi)
    assert [f["name"] for f in osi["datasets"][0]["fields"]] == ["C"]
    assert [c["name"] for c in _table(result, "T")["columns"]] == ["RowNumber", "C"]


def test_a_one_to_one_relationship_keeps_its_cardinality():
    # TMSL defaults to many-to-one, so a one-to-one has to be recorded explicitly or the
    # export would silently widen it.
    bim = {
        "name": "m",
        "model": {
            "tables": [
                {"name": "A", "columns": [{"name": "K", "dataType": "int64", "sourceColumn": "k"}]},
                {"name": "B", "columns": [{"name": "K", "dataType": "int64", "sourceColumn": "k"}]},
            ],
            "relationships": [
                {
                    "name": "r",
                    "fromTable": "A",
                    "fromColumn": "K",
                    "toTable": "B",
                    "toColumn": "K",
                    "fromCardinality": "one",
                    "toCardinality": "one",
                }
            ],
        },
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        osi = yaml.safe_load(convert_semantic_model_to_ossie(bim))
        result = convert_ossie_to_semantic_model(osi)
    assert osi["relationships"][0]["cardinality"] == "OneToOne"
    assert result["model"]["relationships"] == [bim["model"]["relationships"][0]]


def _two_table_relationship_model(**relationship_overrides):
    relationship = {
        "name": "A_K_to_B_K",
        "from": "A",
        "to": "B",
        "from_columns": ["K"],
        "to_columns": ["K"],
    }
    relationship.update(relationship_overrides)
    return {
        "name": "m",
        "datasets": [
            {
                "name": "A",
                "source": "a",
                "fields": [{"name": "K", "expression": make_expression("k", "ANSI_SQL")}],
            },
            {
                "name": "B",
                "source": "b",
                "fields": [{"name": "K", "expression": make_expression("k", "ANSI_SQL")}],
            },
        ],
        "relationships": [relationship],
    }


def test_authored_one_to_many_exports_tmsl_cardinalities():
    result = _convert(_two_table_relationship_model(cardinality="OneToMany"))
    relationship = result["model"]["relationships"][0]
    assert (relationship["fromTable"], relationship["toTable"]) == ("A", "B")
    assert relationship["fromCardinality"] == "one"
    assert relationship["toCardinality"] == "many"


def test_authored_one_to_one_exports_tmsl_cardinalities():
    result = _convert(_two_table_relationship_model(cardinality="OneToOne"))
    relationship = result["model"]["relationships"][0]
    assert relationship["fromCardinality"] == "one"
    assert relationship["toCardinality"] == "one"


def test_authored_many_to_one_exports_tmsl_cardinalities():
    result = _convert(_two_table_relationship_model(cardinality="ManyToOne"))
    relationship = result["model"]["relationships"][0]
    assert relationship["fromCardinality"] == "many"
    assert relationship["toCardinality"] == "one"


def test_absent_portable_cardinality_omits_tmsl_default():
    result = _convert(_two_table_relationship_model())
    relationship = result["model"]["relationships"][0]
    assert "fromCardinality" not in relationship
    assert "toCardinality" not in relationship


def test_portable_cardinality_overrides_stale_stash():
    semantic_model = _two_table_relationship_model(cardinality="OneToOne")
    write_stash(
        semantic_model["relationships"][0],
        {"fromCardinality": "many", "toCardinality": "one"},
    )
    relationship = _convert(semantic_model)["model"]["relationships"][0]
    assert relationship["fromCardinality"] == "one"
    assert relationship["toCardinality"] == "one"


def test_invalid_portable_cardinality_falls_back_to_stash():
    semantic_model = _two_table_relationship_model(cardinality="Nope")
    write_stash(
        semantic_model["relationships"][0],
        {
            "fromCardinality": "many",
            "toCardinality": "one",
            "normalizedEndpoints": ["A", "K", "B", "K"],
        },
    )
    with pytest.warns(UserWarning, match="invalid Ossie cardinality"):
        relationship = _convert(semantic_model)["model"]["relationships"][0]
    assert relationship["fromCardinality"] == "many"
    assert relationship["toCardinality"] == "one"


def test_portable_cardinality_is_inverted_when_export_unflips():
    # Import flipped one/many into Ossie many/one. Explicit ManyToOne on those
    # endpoints must become one/many again on the restored TMSL orientation.
    osi = {
        "name": "flip",
        "datasets": [
            {
                "name": "Sales",
                "source": "sales",
                "fields": [
                    {
                        "name": "OrderDate",
                        "expression": make_expression("order_date", "ANSI_SQL"),
                    }
                ],
            },
            {
                "name": "Calendar",
                "source": "calendar",
                "fields": [
                    {"name": "Date", "expression": make_expression("date", "ANSI_SQL")}
                ],
            },
        ],
        "relationships": [
            {
                "name": "Sales_OrderDate_to_Calendar_Date",
                "from": "Sales",
                "to": "Calendar",
                "from_columns": ["OrderDate"],
                "to_columns": ["Date"],
                "cardinality": "ManyToOne",
            }
        ],
    }
    write_stash(
        osi["relationships"][0],
        {
            "name": "flipme",
            "fromCardinality": "one",
            "toCardinality": "many",
            "flipped": True,
            "normalizedEndpoints": ["Sales", "OrderDate", "Calendar", "Date"],
        },
    )
    relationship = _convert(osi)["model"]["relationships"][0]
    assert (relationship["fromTable"], relationship["toTable"]) == ("Calendar", "Sales")
    assert relationship["fromCardinality"] == "one"
    assert relationship["toCardinality"] == "many"


@pytest.mark.parametrize("tmsl_type", ["binary", "variant", "automatic", "unknown"])
def test_a_data_type_with_no_portable_equivalent_is_restored(tmsl_type):
    bim = {
        "name": "m",
        "model": {
            "tables": [
                {
                    "name": "T",
                    "columns": [{"name": "C", "dataType": tmsl_type, "sourceColumn": "c"}],
                }
            ]
        },
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert_ossie_to_semantic_model(
            yaml.safe_load(convert_semantic_model_to_ossie(bim))
        )
    assert _column(_table(result, "T"), "C")["dataType"] == tmsl_type


def test_a_stale_stash_cannot_contradict_an_edited_expression():
    # Someone imports a data column, then edits the Ossie field to hold DAX. The
    # preserved `type: data` must not override what the expression now implies.
    semantic_model = _minimal()
    field = semantic_model["datasets"][0]["fields"][0]
    field["expression"] = make_expression("1 + 1", "DAX")
    write_stash(field, {"type": "data", "isHidden": True})
    column = _column(_table(_convert(semantic_model), "T"), "C")
    assert column["type"] == "calculated"
    assert column["isHidden"] is True


def test_a_stale_stash_cannot_override_a_core_description():
    semantic_model = _minimal()
    semantic_model["datasets"][0]["description"] = "current"
    write_stash(semantic_model["datasets"][0], {"description": "stale"})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert _table(_convert(semantic_model), "T")["description"] == "current"


def test_a_document_description_returns_to_the_document():
    # TMSL allows a description on both the document and the model; the Apache Ossie
    # model has one, so the import records which one it came from.
    bim = {
        "name": "m",
        "description": "document description",
        "model": {"tables": [{"name": "T", "columns": []}]},
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert_ossie_to_semantic_model(
            yaml.safe_load(convert_semantic_model_to_ossie(bim))
        )
    assert result["description"] == "document description"
    assert "description" not in result["model"]


def test_both_descriptions_survive():
    bim = {
        "name": "m",
        "description": "document description",
        "model": {
            "description": "model description",
            "tables": [{"name": "T", "columns": []}],
        },
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert_ossie_to_semantic_model(
            yaml.safe_load(convert_semantic_model_to_ossie(bim))
        )
    assert result["description"] == "document description"
    assert result["model"]["description"] == "model description"


def test_a_metric_datatype_is_not_forced_onto_a_measure():
    # A Power BI measure has no writable data type; the engine infers the result type
    # from the DAX, so emitting one would claim a property the model does not own.
    semantic_model = _minimal(
        metrics=[
            {
                "name": "Rows",
                "datatype": "Integer",
                "expression": make_expression("COUNTROWS(T)", "DAX"),
            }
        ]
    )
    with pytest.warns(UserWarning, match="infers a measure's data type"):
        bim = _convert(semantic_model)
    assert "dataType" not in _table(bim, "T")["measures"][0]


@pytest.mark.parametrize("tmsl_type", ["binary", "variant", "automatic", "unknown"])
def test_an_edited_datatype_beats_the_preserved_one(tmsl_type):
    # The stashed TMSL type is only replayed while the portable type still agrees with
    # it. Once someone edits the Apache Ossie datatype, the edit is authoritative.
    semantic_model = _minimal()
    field = semantic_model["datasets"][0]["fields"][0]
    field["datatype"] = "String"
    write_stash(field, {"dataType": tmsl_type})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert _column(_table(_convert(semantic_model), "T"), "C")["dataType"] == "string"


@pytest.mark.parametrize(
    "source_column",
    ["Unit Physical Id", "Order Date", "Sales-Amount", "123Code", "col%", 'a"b', "a.b"],
)
def test_a_source_column_that_is_not_a_sql_identifier_survives(source_column):
    # A TMSL sourceColumn names a column in the source query, which may be spelled in
    # ways SQL would need to quote.
    bim = {
        "name": "m",
        "model": {
            "tables": [
                {
                    "name": "T",
                    "columns": [
                        {"name": "C", "dataType": "string", "sourceColumn": source_column}
                    ],
                    "partitions": [
                        {
                            "name": "T",
                            "mode": "import",
                            "source": {"type": "entity", "entityName": "t"},
                        }
                    ],
                }
            ]
        },
    }
    with warnings.catch_warnings():
        # Nothing about this model is lossy, so any warning at all is a failure.
        warnings.simplefilter("error")
        result = convert_ossie_to_semantic_model(
            yaml.safe_load(convert_semantic_model_to_ossie(bim))
        )
    assert _column(_table(result, "T"), "C")["sourceColumn"] == source_column


@pytest.mark.parametrize("expression", ['"Order Date"', "Order Date"])
def test_unedited_quoted_and_legacy_unquoted_source_column_stashes_replay(expression):
    # Both current quoted imports ('"Order Date"') and earlier unquoted imports
    # ('Order Date') match the preserved stash and replay the unquoted column name.
    semantic_model = _minimal()
    field = semantic_model["datasets"][0]["fields"][0]
    field["expression"] = make_expression(expression, "ANSI_SQL")
    write_stash(field, {"sourceColumn": "Order Date"})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        bim = convert_ossie_to_semantic_model(
            {"version": OSSIE_VERSION, **semantic_model},
            source={"workspaceId": "ws", "itemId": "item"},
        )
    assert _column(_table(bim, "T"), "C")["sourceColumn"] == "Order Date"


@pytest.mark.parametrize(
    ("edited_expression", "expected_source_column"),
    [
        ("other_column", "other_column"),
        ('"Other Date"', "Other Date"),
    ],
)
def test_an_edited_expression_beats_a_preserved_source_column(
    edited_expression, expected_source_column
):
    semantic_model = _minimal()
    field = semantic_model["datasets"][0]["fields"][0]
    field["expression"] = make_expression(edited_expression, "ANSI_SQL")
    write_stash(field, {"sourceColumn": "Order Date"})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        column = _column(_table(_convert(semantic_model), "T"), "C")
    assert column["sourceColumn"] == expected_source_column


def test_an_edited_computed_expression_beats_a_preserved_source_column():
    # Core expression edits are authoritative over the Power BI stash; changing a
    # stashed column into computed SQL must export as a calculated column, not replay.
    semantic_model = _minimal()
    field = semantic_model["datasets"][0]["fields"][0]
    field["expression"] = make_expression('"Order Date" + 1', "ANSI_SQL")
    write_stash(field, {"sourceColumn": "Order Date"})
    with pytest.warns(UserWarning, match="could not be translated to DAX"):
        column = _column(_table(_convert(semantic_model), "T"), "C")
    assert "sourceColumn" not in column
    assert column["type"] == "calculated"
    assert column["expression"] == "BLANK()"


@pytest.mark.parametrize(
    ("dialect", "expression"),
    [
        # Double quotes in BIGQUERY/TABLEAU are string literals, and non-SQL dialects
        # do not share ANSI_SQL quoting, so an old POWER_BI stash must not replay.
        ("BIGQUERY", '"Order Date"'),
        ("TABLEAU", '"Order Date"'),
        ("TABLEAU", "Order Date"),
    ],
)
def test_non_double_quoted_dialect_expression_does_not_replay_stashed_source_column(
    dialect, expression
):
    semantic_model = _minimal()
    field = semantic_model["datasets"][0]["fields"][0]
    field["expression"] = make_expression(expression, dialect)
    write_stash(field, {"sourceColumn": "Order Date"})
    with pytest.warns(UserWarning, match="could not be translated to DAX"):
        column = _column(_table(_convert(semantic_model), "T"), "C")
    assert "sourceColumn" not in column
    assert column["type"] == "calculated"
    assert column["expression"] == "BLANK()"


def test_a_stash_written_by_a_newer_converter_is_refused():
    """Replaying a payload we may misunderstand is worse than failing loudly."""
    from ossie_microsoft._common import STASH_VERSION, VENDOR, ConversionError

    obj = {
        "nonportable_extensions": [
            {"vendor_name": VENDOR, "data": {"_v": STASH_VERSION + 1}}
        ]
    }
    with pytest.raises(ConversionError, match="newer converter"):
        read_stash(obj)


def test_a_stash_with_a_non_integer_version_is_refused():
    from ossie_microsoft._common import VENDOR, ConversionError

    obj = {
        "nonportable_extensions": [
            {"vendor_name": VENDOR, "data": {"_v": "1"}}
        ]
    }
    with pytest.raises(ConversionError, match="non-integer version"):
        read_stash(obj)


def test_a_stash_this_converter_understands_is_replayed():
    from ossie_microsoft._common import STASH_VERSION, VENDOR

    obj = {
        "nonportable_extensions": [
            {
                "vendor_name": VENDOR,
                "data": {"_v": STASH_VERSION, "lineageTag": "abc"},
            }
        ]
    }
    assert read_stash(obj) == {"lineageTag": "abc"}


# ---------------------------------------------------------------------------
# Reporting Apache Ossie constructs Power BI cannot hold
# ---------------------------------------------------------------------------


def test_an_ossie_field_construct_power_bi_cannot_hold_is_reported():
    """These are dropped outright, so silence would be real data loss."""
    semantic_model = _minimal()
    semantic_model["datasets"][0]["fields"][0]["label"] = "something"
    with pytest.warns(UserWarning, match="label"):
        _convert(semantic_model)


def test_ai_context_is_saved_as_annotations_on_semantic_model_objects():
    semantic_model = _minimal()
    semantic_model["ai_context"] = "model level"
    dataset = semantic_model["datasets"][0]
    dataset["ai_context"] = {"instructions": "dataset level"}
    dataset["fields"][0]["ai_context"] = "field level"
    semantic_model["metrics"] = [
        {
            "name": "Rows",
            "expression": make_expression("COUNTROWS(T)", "DAX"),
            "ai_context": "metric level",
        }
    ]

    with pytest.warns(UserWarning, match="no home table recorded"):
        bim = _convert(semantic_model)
    table = _table(bim, "T")
    assert _annotation(bim["model"], "OssieAIContext") == "model level"
    assert _annotation(table, "OssieAIContext") == '{"instructions": "dataset level"}'
    assert _annotation(_column(table, "C"), "OssieAIContext") == "field level"
    assert _annotation(table["measures"][0], "OssieAIContext") == "metric level"


def test_current_ai_context_replaces_a_stashed_annotation():
    semantic_model = _minimal()
    dataset = semantic_model["datasets"][0]
    dataset["ai_context"] = "current context"
    write_stash(
        dataset,
        {"annotations": [{"name": "OssieAIContext", "value": "stale context"}]},
    )

    table = _table(_convert(semantic_model), "T")

    annotations = [
        annotation
        for annotation in table["annotations"]
        if annotation["name"] == "OssieAIContext"
    ]
    assert annotations == [{"name": "OssieAIContext", "value": "current context"}]


def test_non_mapping_relationship_entries_are_ignored():
    semantic_model = _minimal(relationships=[None, "not a relationship"])
    assert "relationships" not in _convert(semantic_model)["model"]
