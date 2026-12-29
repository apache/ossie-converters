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

from pathlib import Path

import pytest
import yaml
from ossie_starburst import (
    ConversionError,
    convert_ossie_to_starburst,
    convert_starburst_to_ossie,
)
from ossie_starburst.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "sales.yaml"


def test_context_studio_round_trip():
    original = yaml.safe_load(FIXTURE.read_text())
    ossie = convert_starburst_to_ossie(FIXTURE.read_text())
    model = yaml.safe_load(ossie)
    orders, buyers = model["datasets"]
    assert model["name"] == "Commerce Sales"
    assert orders["source"] == "commerce.sales.orders"
    assert orders["fields"][0]["ai_context"] == {"synonyms": ["net sales"]}
    assert orders["metrics"][0]["expression"]["sql"] == "SUM(source.net_amount)"
    assert buyers["source"] == "commerce.sales.buyers"
    assert model["relationships"][0]["from"] == "buyers"
    assert model["relationships"][0]["from_columns"] == ["buyer_key", "tenant_key"]
    assert model["relationships"][0]["cardinality"] == "OneToMany"

    roundtrip = yaml.safe_load(convert_ossie_to_starburst(ossie))
    assert roundtrip["joins"] == original["joins"]
    assert roundtrip["semantics"] == original["semantics"]
    schema = roundtrip["catalogs"][0]["schemas"][0]
    assert (
        schema["tables"][0]["columns"]
        == original["catalogs"][0]["schemas"][0]["tables"][0]["columns"]
    )
    assert schema["views"][0]["columns"][0]["description"] == "Stable buyer identifier"
    assert roundtrip["catalogs"][0]["summary"] == "Commerce catalog"


@pytest.mark.parametrize(
    ("native_cardinality", "ossie_cardinality"),
    [("MANY_TO_ONE", "ManyToOne"), ("ONE_TO_ONE", "OneToOne")],
)
def test_import_uses_portable_cardinality(native_cardinality, ossie_cardinality):
    native = yaml.safe_load(FIXTURE.read_text())
    native["joins"][0]["cardinality"] = native_cardinality
    ossie = convert_starburst_to_ossie(yaml.safe_dump(native))
    relationship = yaml.safe_load(ossie)["relationships"][0]
    assert relationship["cardinality"] == ossie_cardinality
    assert relationship["from"] == "buyers"
    assert relationship["to"] == "orders"
    assert "cardinality" not in relationship["nonportable_extensions"][0]["data"]
    assert yaml.safe_load(convert_ossie_to_starburst(ossie))["joins"] == native["joins"]


@pytest.mark.parametrize(
    ("ossie_cardinality", "native_cardinality"),
    [("OneToMany", "ONE_TO_MANY"), ("OneToOne", "ONE_TO_ONE"), (None, "MANY_TO_ONE")],
)
def test_export_preserves_portable_cardinality_direction(
    ossie_cardinality, native_cardinality
):
    native = yaml.safe_load(FIXTURE.read_text())
    ossie = yaml.safe_load(convert_starburst_to_ossie(yaml.safe_dump(native)))
    relationship = ossie["relationships"][0]
    relationship.update(
        {
            "from": "buyers",
            "to": "orders",
            "from_columns": ["buyer_key", "tenant_key"],
            "to_columns": ["buyer_key", "tenant_key"],
        }
    )
    if ossie_cardinality is None:
        relationship.pop("cardinality", None)
        relationship.pop("nonportable_extensions", None)
    else:
        relationship["cardinality"] = ossie_cardinality
        if ossie_cardinality == "OneToOne":
            relationship["nonportable_extensions"][0]["data"]["cardinality"] = (
                "ONE_TO_MANY"
            )
        else:
            relationship.pop("nonportable_extensions", None)

    join = yaml.safe_load(convert_ossie_to_starburst(yaml.safe_dump(ossie)))["joins"][0]
    assert join["cardinality"] == native_cardinality
    assert join["from"] == native["joins"][0]["from"]
    assert join["to"] == native["joins"][0]["to"]


def test_export_preserves_legacy_starburst_cardinality_extension():
    native = yaml.safe_load(FIXTURE.read_text())
    ossie = yaml.safe_load(convert_starburst_to_ossie(yaml.safe_dump(native)))
    relationship = ossie["relationships"][0]
    relationship.pop("cardinality", None)
    relationship["from"] = "orders"
    relationship["to"] = "buyers"
    relationship["nonportable_extensions"][0]["data"]["cardinality"] = "ONE_TO_MANY"
    assert (
        yaml.safe_load(convert_ossie_to_starburst(yaml.safe_dump(ossie)))["joins"]
        == native["joins"]
    )


def test_export_resolves_aliases_and_calculated_fields():
    model = {
        "version": "0.3.0.dev0",
        "name": "sales",
        "datasets": [
            {
                "name": "orders",
                "source": 'iceberg."sales.region".orders',
                "fields": [
                    {"name": "quantity", "expression": {"sql": "units"}},
                    {
                        "name": "net",
                        "expression": {"sql": "amount - discount"},
                        "label": "Net amount",
                    },
                ],
                "metrics": [
                    {
                        "name": "gross",
                        "expression": {"sql": "SUM(net * quantity + source.tax)"},
                    }
                ],
            }
        ],
        "metrics": [
            {"name": "total_units", "expression": {"sql": "SUM(orders.quantity)"}}
        ],
    }
    result = yaml.safe_load(
        convert_ossie_to_starburst(yaml.safe_dump(model), domain="Commerce")
    )
    assert result["semantics"]["domain"] == "Commerce"
    assert [metric["sql"] for metric in result["semantics"]["metrics"]] == [
        "SUM((amount - discount) * units + tax)",
        "SUM(units)",
    ]
    assert result["semantics"]["dimensions"][1]["label"] == "Net amount"
    assert (
        result["semantics"]["dimensions"][1]["table"] == r"iceberg.sales\.region.orders"
    )


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("SUM(orders.amount) + SUM(buyers.amount)", "exactly one identifiable dataset"),
        ("SUM(orders.amount) / 100", "explicit TRINO expression"),
        ("SUM(orders.amount[1])", "subscripts need an explicit TRINO expression"),
        (
            "SUM(ELEMENT_AT(orders.amount, 1))",
            "subscripts need an explicit TRINO expression",
        ),
        ("AGG(orders.revenue)", "no Context Studio equivalent"),
    ],
)
def test_unsupported_metric_reports_reason(sql, message):
    model = {
        "version": "0.3.0.dev0",
        "name": "sales",
        "datasets": [
            {
                "name": table,
                "source": f"iceberg.sales.{table}",
                "fields": [{"name": "amount", "expression": {"sql": "amount"}}],
            }
            for table in ("orders", "buyers")
        ],
        "metrics": [{"name": "bad_metric", "expression": {"sql": sql}}],
    }
    with pytest.raises(ConversionError, match=message):
        convert_ossie_to_starburst(yaml.safe_dump(model))


def test_unrepresentable_native_entries_are_restored():
    original = yaml.safe_load(FIXTURE.read_text())
    original["joins"][0]["cardinality"] = "MANY_TO_MANY"
    original["semantics"]["metrics"].append(
        {"name": "unbound_total", "sql": "COUNT(*)"}
    )
    with pytest.warns(UserWarning) as notices:
        ossie = convert_starburst_to_ossie(yaml.safe_dump(original))
    assert len(notices) == 2
    assert "relationships" not in yaml.safe_load(ossie)
    restored = yaml.safe_load(convert_ossie_to_starburst(ossie))
    assert restored["joins"] == original["joins"]
    assert (
        sorted(restored["semantics"]["metrics"], key=lambda entry: entry["name"])
        == original["semantics"]["metrics"]
    )


def test_reference_only_join_does_not_create_native_annotations():
    original = yaml.safe_load(FIXTURE.read_text())
    original.pop("catalogs")
    original.pop("semantics")
    ossie = yaml.safe_load(convert_starburst_to_ossie(yaml.safe_dump(original)))
    assert len(ossie["datasets"]) == 2
    native = yaml.safe_load(convert_ossie_to_starburst(yaml.safe_dump(ossie)))
    assert not native["catalogs"]
    assert native["joins"] == original["joins"]


def test_native_references_preserve_literal_dots_and_backslashes():
    original = yaml.safe_load(FIXTURE.read_text())
    original["catalogs"][0]["schemas"][0]["name"] = "sales.region"
    original["catalogs"][0]["schemas"][0]["tables"][0]["name"] = r"order\history"
    table = r"commerce.sales\.region.order\\history"
    for kind in ("metrics", "dimensions"):
        original["semantics"][kind][0]["table"] = table
    original.pop("joins")
    ossie = convert_starburst_to_ossie(yaml.safe_dump(original))
    assert (
        yaml.safe_load(ossie)["datasets"][0]["source"]
        == r'commerce."sales.region"."order\history"'
    )
    restored = yaml.safe_load(convert_ossie_to_starburst(ossie))
    assert restored["semantics"]["metrics"][0]["table"] == table


def test_skip_unsupported_metrics_keeps_convertible_columns_and_metrics():
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    orders = model["datasets"][0]
    orders["fields"].append({"name": "comment", "expression": {"sql": "comment"}})
    orders["metrics"].append(
        {"name": "bad_metric", "expression": {"sql": "SUM(source.amount) / 100"}}
    )
    with pytest.warns(UserWarning, match="skipping metric bad_metric"):
        native = yaml.safe_load(
            convert_ossie_to_starburst(
                yaml.safe_dump(model), skip_unsupported_metrics=True
            )
        )
    assert [entry["name"] for entry in native["semantics"]["metrics"]] == [
        "total_sales"
    ]
    assert (
        native["catalogs"][0]["schemas"][0]["tables"][0]["columns"][-1]["name"]
        == "comment"
    )


def test_cli_writes_yaml_and_rejects_invalid_input(tmp_path, capsys):
    converted = tmp_path / "ossie.yaml"
    assert (
        main(["import", "-i", str(FIXTURE), "-o", str(converted), "--name", "sales"])
        == 0
    )
    assert yaml.safe_load(converted.read_text())["name"] == "sales"
    assert main(["export", "-i", str(converted), "--domain", "Analytics"]) == 0
    output = capsys.readouterr()
    assert yaml.safe_load(output.out)["semantics"]["domain"] == "Analytics"
    assert not output.err

    converted.write_text("version: duplicate\nversion: duplicate\n")
    assert main(["export", "-i", str(converted)]) == 1
    assert "duplicate mapping key" in capsys.readouterr().err


def test_reversed_composite_join_is_duplicate():
    native = yaml.safe_load(FIXTURE.read_text())
    join = native["joins"][0]
    native["joins"].append(
        {
            "name": "orders_to_buyers",
            "from": list(reversed(join["to"])),
            "to": list(reversed(join["from"])),
            "cardinality": "MANY_TO_ONE",
        }
    )
    with pytest.raises(ConversionError, match="duplicate join column pairs"):
        convert_starburst_to_ossie(yaml.safe_dump(native))


def test_import_metric_resolves_declared_columns_when_source_is_shadowed():
    native = yaml.safe_load(FIXTURE.read_text())
    semantics = native["semantics"]
    table = semantics["metrics"][0]["table"]
    semantics["dimensions"].append(
        {"name": "source", "table": table, "sql": "tenant_key"}
    )
    semantics["metrics"].append(
        {"name": "total_units", "table": table, "sql": "SUM(units)"}
    )
    with pytest.warns(UserWarning, match="total_units.*source.*preserved"):
        ossie = convert_starburst_to_ossie(yaml.safe_dump(native))
    orders = yaml.safe_load(ossie)["datasets"][0]
    assert [metric["name"] for metric in orders["metrics"]] == ["total_sales"]
    assert orders["metrics"][0]["expression"]["sql"] == "SUM(net_amount)"
    restored = yaml.safe_load(convert_ossie_to_starburst(ossie))
    assert (
        sorted(restored["semantics"]["metrics"], key=lambda item: item["name"])
        == semantics["metrics"]
    )


@pytest.mark.parametrize(
    ("sql", "portable"),
    [
        ("CAST(payload AS JSON)", False),
        ("CAST(payload AS VARCHAR(10))", True),
        ("tags[1]", False),
        ("ELEMENT_AT(tags, 1)", False),
        ("UPPER(tags[1])", False),
        ("UPPER('tags[1]')", True),
    ],
)
def test_import_marks_only_portable_dimension_expressions_as_sql(sql, portable):
    native = yaml.safe_load(FIXTURE.read_text())
    native["semantics"]["dimensions"][0]["sql"] = sql
    ossie = convert_starburst_to_ossie(yaml.safe_dump(native))
    fields = yaml.safe_load(ossie)["datasets"][0]["fields"]
    expression = next(
        field["expression"] for field in fields if field["name"] == "sale_month"
    )
    assert ("sql" in expression) == portable
    assert expression["nonportable_dialects"] == [
        {"dialect": "TRINO", "expression": sql}
    ]
    restored = yaml.safe_load(convert_ossie_to_starburst(ossie))
    assert restored["semantics"]["dimensions"][0]["sql"] == sql


@pytest.mark.parametrize(
    "sql", ["SUM(net_amount)", "SUM(orders.net_amount + net_amount)"]
)
def test_export_requires_qualified_model_metric_fields(sql):
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    model.pop("relationships")
    model["datasets"] = model["datasets"][:1]
    model["metrics"] = [{"name": "gross_sales", "expression": {"sql": sql}}]
    with pytest.raises(ConversionError, match="must include a dataset qualifier"):
        convert_ossie_to_starburst(yaml.safe_dump(model))


def test_export_rejects_shadowed_source_qualifier():
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    model["datasets"][0]["fields"].append(
        {"name": "source", "expression": {"sql": "source"}}
    )
    with pytest.raises(ConversionError, match="field named source shadows"):
        convert_ossie_to_starburst(yaml.safe_dump(model))


def test_import_rejects_case_equivalent_column_annotations():
    native = yaml.safe_load(FIXTURE.read_text())
    columns = native["catalogs"][0]["schemas"][0]["tables"][0]["columns"]
    columns.append({"name": "NET_AMOUNT"})
    with pytest.raises(ConversionError, match="duplicate column 'NET_AMOUNT'"):
        convert_starburst_to_ossie(yaml.safe_dump(native))


def test_import_joins_use_declared_column_spelling():
    native = yaml.safe_load(FIXTURE.read_text())
    original = native["joins"][0]["from"][0]
    native["joins"][0]["from"][0] = original.removesuffix("buyer_key") + "BUYER_KEY"
    ossie = convert_starburst_to_ossie(yaml.safe_dump(native))
    model = yaml.safe_load(ossie)
    buyers = model["datasets"][1]
    assert [field["name"] for field in buyers["fields"]] == ["buyer_key", "tenant_key"]
    assert model["relationships"][0]["from_columns"] == ["buyer_key", "tenant_key"]
    restored = yaml.safe_load(convert_ossie_to_starburst(ossie))
    assert restored["joins"][0]["from"][0] == original


@pytest.mark.parametrize(
    ("sql", "column_name"),
    [("CUSTOMER_ID", "customer_id"), ('"CUSTOMER_ID"', "CUSTOMER_ID")],
)
def test_export_keeps_uppercase_physical_fields_as_columns(sql, column_name):
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    model["datasets"][0]["fields"].append(
        {"name": "CUSTOMER_ID", "expression": {"sql": sql}}
    )
    native = yaml.safe_load(convert_ossie_to_starburst(yaml.safe_dump(model)))
    columns = native["catalogs"][0]["schemas"][0]["tables"][0]["columns"]
    assert {"name": column_name} in columns
    assert [item["name"] for item in native["semantics"]["dimensions"]] == [
        "sale_month"
    ]


def test_export_supports_portable_case_with_logical_operators():
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    model["datasets"][0]["metrics"][0]["expression"] = {
        "sql": "SUM(CASE WHEN source.status = 'completed' AND "
        "(source.channel = 'web' OR source.channel = 'store') THEN net_amount END)"
    }
    native = yaml.safe_load(convert_ossie_to_starburst(yaml.safe_dump(model)))
    assert native["semantics"]["metrics"][0]["sql"] == (
        "SUM(CASE WHEN status = 'completed' AND "
        "(channel = 'web' OR channel = 'store') THEN net_amount END)"
    )


@pytest.mark.parametrize(
    ("kind", "sql"),
    [
        ("fields", "tags[1]"),
        ("fields", "UPPER(tags[1])"),
        ("metrics", "SUM(source.amounts[1])"),
    ],
)
def test_export_rejects_subscripts_in_ansi_sql_fallback(kind, sql):
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    model["datasets"][0][kind][0]["expression"] = {
        "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]
    }

    with pytest.raises(
        ConversionError, match="subscripts need an explicit TRINO expression"
    ):
        convert_ossie_to_starburst(yaml.safe_dump(model))


def test_export_prefers_explicit_trino_subscript_over_ansi_sql():
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    model["datasets"][0]["metrics"][0]["expression"] = {
        "nonportable_dialects": [
            {"dialect": "ANSI_SQL", "expression": "SUM(net_amount[2])"},
            {"dialect": "TRINO", "expression": "SUM(net_amount[1])"},
        ]
    }

    native = yaml.safe_load(convert_ossie_to_starburst(yaml.safe_dump(model)))
    assert native["semantics"]["metrics"][0]["sql"] == "SUM(net_amount[1])"


@pytest.mark.parametrize(
    ("dialects", "portable", "expected"),
    [
        (["ANSI_SQL"], None, "SUM(net_amount)"),
        (["OSSIE_SQL_2026", "ANSI_SQL"], None, "SUM(net_amount)"),
        (["ANSI_SQL", "OSSIE_SQL_2026"], None, "SUM(net_amount)"),
        (["OSSIE_SQL_2026", "ANSI_SQL"], "SUM(net_amount * 3)", "SUM(net_amount * 3)"),
        (
            ["ANSI_SQL", "TRINO", "OSSIE_SQL_2026"],
            "SUM(net_amount * 3)",
            "SUM(net_amount * 2)",
        ),
    ],
)
def test_metric_expression_precedence(dialects, portable, expected):
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    alternatives = {
        "ANSI_SQL": "SUM(net_amount)",
        "TRINO": "SUM(net_amount * 2)",
        "OSSIE_SQL_2026": "SUM(net_amount * 100)",
    }
    expression = {
        "nonportable_dialects": [
            {"dialect": dialect, "expression": alternatives[dialect]}
            for dialect in dialects
        ]
    }
    if portable:
        expression["sql"] = portable
    model["datasets"][0]["metrics"][0]["expression"] = expression

    native = convert_ossie_to_starburst(yaml.safe_dump(model))
    assert yaml.safe_load(native)["semantics"]["metrics"][0]["sql"] == expected
    returned = yaml.safe_load(convert_starburst_to_ossie(native))
    metric = returned["datasets"][0]["metrics"][0]
    assert metric["expression"]["sql"] == expected.replace(
        "net_amount", "source.net_amount"
    )


@pytest.mark.parametrize("skip", [False, True])
def test_cli_opaque_only_metric(tmp_path, capsys, skip):
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    model["datasets"][0]["metrics"].append(
        {
            "name": "opaque",
            "expression": {
                "nonportable_dialects": [
                    {"dialect": "OSSIE_SQL_2026", "expression": "SUM(net_amount * 100)"}
                ]
            },
        }
    )
    path = tmp_path / "model.yaml"
    path.write_text(yaml.safe_dump(model))
    args = ["export", "-i", str(path)]
    if skip:
        args.append("--skip-unsupported-metrics")
    status = main(args)
    captured = capsys.readouterr()
    if skip:
        assert status == 0
        assert captured.err.count("skipping metric opaque") == 1
        metrics = yaml.safe_load(captured.out)["semantics"]["metrics"]
        assert [metric["name"] for metric in metrics] == ["total_sales"]
    else:
        assert status == 1
        assert "opaque" in captured.err
        assert not captured.out


@pytest.mark.parametrize("skip", [False, True])
def test_cli_opaque_only_field_aborts_export_even_when_skipping_metrics(tmp_path, capsys, skip):
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    model["datasets"][0]["fields"][0]["expression"] = {
        "nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": "net_amount"}]
    }
    path = tmp_path / "model.yaml"
    path.write_text(yaml.safe_dump(model))
    args = ["export", "-i", str(path)]
    if skip:
        args.append("--skip-unsupported-metrics")

    assert main(args) == 1
    captured = capsys.readouterr()
    assert "expression needs TRINO, top-level sql, or ANSI_SQL" in captured.err
    assert not captured.out


@pytest.mark.parametrize("skip", [False, True])
def test_unsupported_source_is_not_a_skippable_metric(skip):
    model = yaml.safe_load(convert_starburst_to_ossie(FIXTURE.read_text()))
    dataset = model["datasets"][-1]
    dataset["source"] = {"kind": "table", "identifier": ["shop", "public", "sales.orders"]}
    with pytest.raises(ConversionError) as error:
        convert_ossie_to_starburst(yaml.safe_dump(model), skip_unsupported_metrics=skip)
    assert str(error.value) == f"Dataset {dataset['name']!r} requires a source string for Starburst export"


@pytest.mark.parametrize("column", ["current_date", "localtime", "skip", "order"])
def test_import_quotes_reserved_column_names(column):
    """An unquoted CURRENT_DATE is the current date, not the column of that name."""
    native = yaml.safe_load(FIXTURE.read_text())
    columns = native["catalogs"][0]["schemas"][0]["tables"][0]["columns"]
    columns.append({"name": column, "description": "A reserved word"})
    ossie = convert_starburst_to_ossie(yaml.safe_dump(native))
    fields = yaml.safe_load(ossie)["datasets"][0]["fields"]
    [field] = [item for item in fields if item["name"] == column]
    assert field["expression"] == {"sql": f'"{column}"'}
    restored = yaml.safe_load(convert_ossie_to_starburst(ossie))
    assert restored["catalogs"] == native["catalogs"]


@pytest.mark.parametrize("relation", ["cube", "current_schema", "table"])
def test_import_quotes_reserved_relation_names(relation):
    native = yaml.safe_load(FIXTURE.read_text())
    native["catalogs"][0]["schemas"][0]["tables"][0]["name"] = relation
    for join in native["joins"]:
        join["to"] = [item.replace(".orders.", f".{relation}.") for item in join["to"]]
    for entry in (*native["semantics"]["metrics"], *native["semantics"]["dimensions"]):
        entry["table"] = f"commerce.sales.{relation}"
    ossie = convert_starburst_to_ossie(yaml.safe_dump(native))
    dataset = yaml.safe_load(ossie)["datasets"][0]
    assert dataset["source"] == f'commerce.sales."{relation}"'
    restored = yaml.safe_load(convert_ossie_to_starburst(ossie))
    assert restored["catalogs"] == native["catalogs"]
    assert restored["joins"] == native["joins"]
