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

"""Exported metrics also carry the portable ``sql`` (``OSSIE_SQL_2026``) where it has a form.

Each Ossie metric keeps its ``ANSI_SQL`` expression and gains a top-level ``sql`` in
Apache Ossie's own expression language, rendered in that language's forms and checked
node by node against the subset ``core-spec/expression_language.md`` defines.
A metric with no such form keeps ``ANSI_SQL`` only.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

import ossie_orionbelt.converter as conv
from ossie_orionbelt._ossie_sql import _FUNCTIONS, ossie_sql, subset_violations


def _filter(operator: str, value: Any, data_type: str = "string") -> dict[str, Any]:
    key = {"string": "valueString", "timestamp": "valueDate"}[data_type]
    return {
        "column": {"dataObject": "Orders", "column": "Status"},
        "operator": operator,
        "values": [{"dataType": data_type, key: value}],
    }


def _measure(aggregation: str = "sum", **extra: Any) -> dict[str, Any]:
    return {
        "columns": [{"dataObject": "Orders", "column": "Amount"}],
        "resultType": "float",
        "aggregation": aggregation,
        **extra,
    }


_OBML: dict[str, Any] = {
    "version": 1.0,
    "dataObjects": {
        "Orders": {
            "code": "orders",
            "columns": {
                "Amount": {"code": "amount", "abstractType": "float"},
                "Status": {"code": "status", "abstractType": "string"},
            },
        }
    },
    "measures": {
        "Revenue": _measure(),
        "Discounted": _measure(filters=[_filter("contains", "50%")]),
        "Prefixed": _measure(filters=[_filter("starts_with", "web_")]),
        "Not Void": _measure(filters=[_filter("notcontains", "void")]),
        "Pattern": _measure(filters=[_filter("like", "VOID%")]),
        "Escaped": _measure(filters=[_filter("like", "VOID\\_%")]),
        "Since": _measure(filters=[_filter("gte", "2024-01-01 00:00:00", "timestamp")]),
        "Typical": _measure("mode"),
        "Hashed": {
            "expression": "MD5({[Orders].[Status]})",
            "resultType": "int",
            "aggregation": "count",
        },
    },
    "metrics": {"Share": {"expression": "{[Discounted]} / {[Revenue]} * 100"}},
}


def _forms(metric: dict[str, Any]) -> dict[str, str]:
    """A metric's expression forms: each dialect entry by its tag, and the portable ``sql``."""
    expression = metric["expression"]
    forms = {d["dialect"]: d["expression"] for d in expression.get("nonportable_dialects") or []}
    if "sql" in expression:
        forms["sql"] = expression["sql"]
    return forms


def _dialects() -> dict[str, dict[str, str]]:
    ossie = conv.OBMLtoOssie(copy.deepcopy(_OBML), "sales").convert()
    return {m["name"]: _forms(m) for m in ossie["metrics"]}


class TestBothDialects:
    def test_plain_measure_carries_both(self) -> None:
        revenue = _dialects()["Revenue"]
        # The portable form is the top-level `sql`, not an OSSIE_SQL_2026 entry.
        assert list(revenue) == ["ANSI_SQL", "sql"]
        assert revenue["sql"] == revenue["ANSI_SQL"] == "SUM(Orders.Amount)"

    def test_substring_filters_use_the_language_functions(self) -> None:
        d = _dialects()
        assert "ESCAPE" in d["Discounted"]["ANSI_SQL"]
        assert d["Discounted"]["sql"] == (
            "SUM(CASE WHEN CONTAINS(Orders.Status, '50%') THEN Orders.Amount END)"
        )
        assert "STARTSWITH(Orders.Status, 'web_')" in d["Prefixed"]["sql"]
        assert "NOT CONTAINS(Orders.Status, 'void')" in d["Not Void"]["sql"]

    def test_like_is_kept(self) -> None:
        d = _dialects()["Pattern"]
        assert d["ANSI_SQL"] == d["sql"]
        assert "Orders.Status LIKE 'VOID%'" in d["sql"]

    def test_timestamp_literal_is_a_cast(self) -> None:
        d = _dialects()["Since"]
        assert "TIMESTAMP '2024-01-01 00:00:00'" in d["ANSI_SQL"]
        assert "CAST('2024-01-01 00:00:00' AS TIMESTAMP)" in d["sql"]

    def test_metric_over_measures_carries_both(self) -> None:
        share = _dialects()["Share"]
        assert share["sql"] == (
            "SUM(CASE WHEN CONTAINS(Orders.Status, '50%') THEN Orders.Amount END) "
            "/ SUM(Orders.Amount) * 100"
        )

    def test_every_ossie_expression_is_inside_the_subset(self) -> None:
        for name, dialects in _dialects().items():
            if "sql" in dialects:
                assert subset_violations(dialects["sql"]) == [], name


class TestAnsiOnly:
    @pytest.mark.parametrize(
        "name",
        [
            "Escaped",  # needs ESCAPE, which the language does not have
            "Typical",  # MODE is not in the language
            "Hashed",  # an authored expression outside the subset
        ],
    )
    def test_no_ossie_form_keeps_ansi_only(self, name: str) -> None:
        assert list(_dialects()[name]) == ["ANSI_SQL"]

    def test_untokenizable_expression_keeps_ansi_only(self) -> None:
        # An unterminated string does not tokenize; the export must not fail.
        obml = copy.deepcopy(_OBML)
        obml["measures"] = {
            "Broken": {
                "expression": "{[Orders].[Status]} || 'x",
                "resultType": "int",
                "aggregation": "count",
            }
        }
        obml["metrics"] = {}
        ossie = conv.OBMLtoOssie(obml, "sales").convert()
        assert [d["dialect"] for d in ossie["metrics"][0]["expression"]["nonportable_dialects"]] == ["ANSI_SQL"]


def _hello_world(metric_sql: str) -> dict[str, Any]:
    """The hello-world model of apache/ossie#576, tagged OSSIE_SQL_2026."""

    def expr(sql: str) -> dict[str, Any]:
        return {"nonportable_dialects": [{"dialect": "OSSIE_SQL_2026", "expression": sql}]}

    return {
        "version": "0.3.0.dev0",
        "name": "hello_world",
        "datasets": [
            {
                "name": "sales",
                "source": "hello.public.sales",
                "fields": [
                    {"name": "amount", "datatype": "Decimal", "expression": expr("amount")},
                    {"name": "status", "datatype": "String", "expression": expr("status")},
                ],
            }
        ],
        "metrics": [
            {"name": "total_amount", "datatype": "Decimal", "expression": expr(metric_sql)}
        ],
    }


class TestRoundTrip:
    def test_import_reads_the_ansi_form(self) -> None:
        ossie = conv.OBMLtoOssie(copy.deepcopy(_OBML), "sales").convert()
        back = conv.OssietoOBML(ossie).convert()
        assert (
            back["measures"]["Discounted"]["filters"] == _OBML["measures"]["Discounted"]["filters"]
        )

    def test_ossie_first_scalar_function_keeps_its_tag(self) -> None:
        # ROUND is REQUIRED by the spec; dropping the tag would retag it again.
        doc = _hello_world("ROUND(SUM(sales.amount), 2)")
        back = conv.OBMLtoOssie(conv.OssietoOBML(doc).convert()).convert()
        dialects = _forms(next(m for m in back["metrics"] if m["name"] == "total_amount"))
        assert subset_violations(dialects["sql"]) == []
        assert "ROUND(" in dialects["sql"]

    @pytest.mark.parametrize(
        ("written", "exported"),
        [
            ("SUM(CHARINDEX('a', sales.amount))", "SUM(CHARINDEX('a', sales.amount))"),
            ("SUM(POSITION('a' IN sales.amount))", "SUM(POSITION('a' IN sales.amount))"),
            ("VAR_POP(sales.amount)", "VAR_POP(sales.amount)"),
            ("SUM(CAST(sales.amount AS STRING))", "SUM(CAST(sales.amount AS STRING))"),
            ("SUM(CASE WHEN STARTSWITH(sales.status, 'w') THEN sales.amount END)", None),
            ("SUM(CASE WHEN ENDSWITH(sales.status, 'w') THEN sales.amount END)", None),
        ],
    )
    def test_imported_functions_keep_the_tag(self, written: str, exported: str | None) -> None:
        back = conv.OBMLtoOssie(conv.OssietoOBML(_hello_world(written)).convert()).convert()
        metric = next(m for m in back["metrics"] if m["name"] == "total_amount")
        assert _forms(metric)["sql"] == (exported or written)

    @pytest.mark.parametrize(
        ("sql", "respelled"),
        [
            ("CAST(t.x AS TIMESTAMPNTZ(3))", "CAST(t.x AS TIMESTAMP_NTZ(3))"),
            ("CAST(t.x AS TEXT(2))", "CAST(t.x AS STRING(2))"),
            ("CAST(t.x AS TEXT)", "CAST(t.x AS STRING)"),
        ],
    )
    def test_respelled_types_keep_their_parameters(self, sql: str, respelled: str) -> None:
        assert ossie_sql(sql) == respelled

    def test_ossie_first_metric_keeps_its_tag(self) -> None:
        doc = _hello_world("SUM(sales.amount)")
        back = conv.OBMLtoOssie(conv.OssietoOBML(doc).convert()).convert()
        assert _forms(back["metrics"][0])["sql"] == "SUM(sales.amount)"

    def test_ossie_first_metric_written_as_sql_round_trips_to_sql(self) -> None:
        doc = _hello_world("SUM(sales.amount)")
        doc["metrics"][0]["expression"] = {"sql": "SUM(sales.amount)"}
        back = conv.OBMLtoOssie(conv.OssietoOBML(doc).convert()).convert()
        forms = _forms(back["metrics"][0])
        assert forms["sql"] == "SUM(sales.amount)"
        assert "OSSIE_SQL_2026" not in forms


class TestSubsetChecker:
    @pytest.mark.parametrize(
        "sql",
        [
            "SUM(t.x)",
            "COUNT(*)",
            "COUNT(DISTINCT t.x)",
            "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY t.x)",
            "COALESCE(SUM(t.x), 0)",
            "CAST(DATE_TRUNC('month', t.d) AS DATE)",
            "LAG(SUM(t.x), 1, 0) OVER (ORDER BY t.d ASC)",
            "SUM(SUM(t.x)) OVER (PARTITION BY t.r ORDER BY t.d"
            " ROWS BETWEEN 2 PRECEDING AND CURRENT ROW)",
            "SUM(CASE WHEN t.a IN ('x', 'y') AND NOT (t.b IS NULL) THEN t.c END)",
        ],
    )
    def test_allowed(self, sql: str) -> None:
        assert subset_violations(sql) == []

    @pytest.mark.parametrize("name", sorted(_FUNCTIONS))
    def test_every_spec_function_sample_is_allowed(self, name: str) -> None:
        # The samples define both the names and the node types; each must pass.
        assert subset_violations(_FUNCTIONS[name]) == []

    @pytest.mark.parametrize(
        "sql",
        [
            "ROUND(SUM(t.x), 2) + ABS(t.y) + CEIL(t.z) + TRUNCATE(t.x, 1) + LOG10(t.x)",
            "DATEADD(day, 7, t.d) + DATEDIFF(month, t.a, t.b) + EXTRACT(YEAR FROM t.d)",
            "IFF(t.c, 1, 0) + ZEROIFNULL(t.x) + NVL2(t.a, 1, 2) + CHARINDEX('a', t.s)",
            "CAST(t.x AS STRING) + TRY_CAST(t.y AS DECIMAL(10, 2)) + TIMESTAMP_NTZ '2024-01-01'",
            "t.a || t.b",
            "t.a IS NOT DISTINCT FROM t.b",
            "CASE WHEN t.a LIKE 'x%' THEN 'y' ELSE 'z' END",
        ],
    )
    def test_required_scalar_functions_and_syntax(self, sql: str) -> None:
        assert subset_violations(sql) == []

    @pytest.mark.parametrize(
        "sql",
        [
            # A string or a quoted name is not a keyword.
            "SUM(CASE WHEN t.status = 'AS' THEN t.amount END)",
            "SUM(CASE WHEN t.status = 'ESCAPE' THEN t.amount END)",
            'SUM(t."AS") + SUM(t."Escape") + SUM(t."Date")',
            # A parenthesized argument is still one argument.
            "TO_DATE((MAX(t.s)))",
            # A leading TRUNCATE is a function, not a statement.
            "TRUNCATE(t.x, 2) + CEILING(t.x)",
        ],
    )
    def test_no_false_violations(self, sql: str) -> None:
        assert subset_violations(sql) == []

    def test_a_clause_after_the_expression_is_refused(self) -> None:
        assert subset_violations("SUM(t.x) FROM t") == ["the expression does not parse"]

    @pytest.mark.parametrize("name", sorted(_FUNCTIONS))
    def test_written_back_samples_stay_in_the_language(self, name: str) -> None:
        # The import keeps sqlglot's spelling (VAR_POP as VARIANCE_POP); the
        # export respells it through ossie_sql, or an imported metric loses its
        # OSSIE_SQL_2026 form.
        import sqlglot

        written = sqlglot.parse_one(f"SELECT {_FUNCTIONS[name]}").expressions[0].sql()
        assert subset_violations(ossie_sql(written)) == []

    @pytest.mark.parametrize(
        ("sql", "reason"),
        [
            ("MODE(t.x)", "Mode"),
            ("LISTAGG(t.x, ',')", "LISTAGG"),
            ("ANY_VALUE(t.x)", "AnyValue"),
            ("t.a LIKE 'x' ESCAPE '\\'", "Escape"),
            ("AVG(DISTINCT t.x)", "DISTINCT"),
            ("SUM(t.x) + (SELECT 1)", "Subquery"),
            ("CAST(t.x AS INTERVAL)", "INTERVAL"),
            # Written forms sqlglot would normalize into allowed nodes.
            ("SUM(SAFE_CAST(t.x AS INT))", "SAFE_CAST"),
            ("CAST(t.x AS INT64)", "INT64"),
            ("STR_POSITION(t.s, 'a')", "STR_POSITION"),
            # Constructs the spec does not list.
            ("TIMESTAMP '2024-01-01'", "TIMESTAMP"),
            ("INTERVAL '1' DAY", "INTERVAL"),
            ("t.a::int", "::"),
            ("t.a[1]", "["),
            ("CURRENT_USER", "CurrentUser"),
            ("TO_DATE(t.s, 'YYYY')", "EXPERIMENTAL"),
            ("EXTRACT(DECADE FROM t.d)", "EXTRACT"),
            ("DATE_TRUNC('decade', t.d)", "DATE_TRUNC"),
            ("SUM(", "does not parse"),
        ],
    )
    def test_rejected(self, sql: str, reason: str) -> None:
        assert any(reason in v for v in subset_violations(sql))


def _sql_only(metric_sql: str, **fields: dict[str, Any]) -> dict[str, Any]:
    """The hello-world model with every expression written as the top-level ``sql`` only."""
    doc = _hello_world(metric_sql)
    for field in doc["datasets"][0]["fields"]:
        field["expression"] = {"sql": field["expression"]["nonportable_dialects"][0]["expression"]}
        field["expression"].update(fields.get(field["name"], {}))
    doc["metrics"][0]["expression"] = {"sql": metric_sql}
    return doc


class TestTopLevelSqlRead:
    """The import reads the portable ``sql``, not only the dialect entries."""

    def test_field_written_only_as_sql_keeps_its_code(self) -> None:
        doc = _sql_only("SUM(sales.amount)")
        doc["datasets"][0]["fields"][1]["expression"] = {"sql": "INITCAP(status)"}
        obml = conv.OssietoOBML(doc).convert()
        assert obml["dataObjects"]["sales"]["columns"]["status"]["code"] == "INITCAP(status)"

    def test_fragment_fields_written_only_as_sql_keep_their_codes(self) -> None:
        # The shape of atlan/tests/fixtures/fragment_join_qualified once the
        # ANSI_SQL copies are dropped (apache/ossie-converters#360, JB 2026-12-03).
        doc = _sql_only("SUM(store_sales.ss_ext_sales_price)")
        doc["datasets"] = [
            {
                "name": "store_sales",
                "source": "TPCDS.PUBLIC.STORE_SALES",
                "fields": [
                    {
                        "name": "sale_date",
                        "datatype": "Date",
                        "expression": {"sql": "SS_SOLD_TIMESTAMP"},
                    },
                    {"name": "store", "datatype": "String", "expression": {"sql": "SS_STORE_SK"}},
                    {
                        "name": "channel",
                        "datatype": "String",
                        "expression": {"sql": "INITCAP(SS_CHANNEL)"},
                    },
                ],
            }
        ]
        doc["metrics"][0]["expression"] = {"sql": "SUM(store_sales.ss_ext_sales_price)"}
        obml = conv.OssietoOBML(doc).convert()
        codes = {k: v["code"] for k, v in obml["dataObjects"]["store_sales"]["columns"].items()}
        assert codes == {
            "sale_date": "SS_SOLD_TIMESTAMP",
            "store": "SS_STORE_SK",
            "channel": "INITCAP(SS_CHANNEL)",
        }

    def test_sql_wins_over_a_non_sql_first_entry(self) -> None:
        # A field translated from another language keeps that text as the only
        # dialect entry; the column code comes from the portable `sql`.
        doc = _sql_only("SUM(sales.amount)")
        doc["datasets"][0]["fields"][0]["expression"] = {
            "sql": "amount * 1.2",
            "nonportable_dialects": [{"dialect": "DAX", "expression": "Sales[Amount] * 1.2"}],
        }
        obml = conv.OssietoOBML(doc).convert()
        assert obml["dataObjects"]["sales"]["columns"]["amount"]["code"] == "amount * 1.2"

    def test_sql_wins_over_a_conflicting_ansi_entry_for_a_field(self) -> None:
        # The ANSI_SQL copy beside the portable form may be stale (ossie#80).
        doc = _sql_only("SUM(sales.amount)")
        doc["datasets"][0]["fields"][0]["expression"] = {
            "sql": "amount",
            "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "AMT"}],
        }
        obml = conv.OssietoOBML(doc).convert()
        assert obml["dataObjects"]["sales"]["columns"]["amount"]["code"] == "amount"

    def test_empty_sql_does_not_count_for_a_field(self) -> None:
        doc = _sql_only("SUM(sales.amount)")
        doc["datasets"][0]["fields"][0]["expression"] = {
            "sql": "",
            "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "AMT"}],
        }
        obml = conv.OssietoOBML(doc).convert()
        assert obml["dataObjects"]["sales"]["columns"]["amount"]["code"] == "AMT"

    def test_ansi_entry_still_wins_for_a_field_without_sql(self) -> None:
        # Lesson 6: a document without the top-level sql reads as before.
        doc = _hello_world("SUM(sales.amount)")
        doc["datasets"][0]["fields"][0]["expression"] = {
            "nonportable_dialects": [
                {"dialect": "DAX", "expression": "Sales[Amount]"},
                {"dialect": "ANSI_SQL", "expression": "AMT"},
            ]
        }
        obml = conv.OssietoOBML(doc).convert()
        assert obml["dataObjects"]["sales"]["columns"]["amount"]["code"] == "AMT"

    def test_a_dialect_named_sql_is_not_the_portable_form(self) -> None:
        # Dialect names are free-form (#617): a dialect called "sql" is an
        # ordinary entry, so the top-level sql still wins over it.
        doc = _sql_only("SUM(sales.amount)")
        doc["datasets"][0]["fields"][0]["expression"] = {
            "sql": "amount * 2",
            "nonportable_dialects": [{"dialect": "sql", "expression": "WRONG"}],
        }
        obml = conv.OssietoOBML(doc).convert()
        assert obml["dataObjects"]["sales"]["columns"]["amount"]["code"] == "amount * 2"

    def test_empty_sql_does_not_hide_a_dialect_for_a_field_reference(self) -> None:
        field = {
            "name": "amount",
            "expression": {
                "sql": "",
                "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "amount"}],
            },
        }
        assert conv.OssietoOBML._field_expr_identifier(field) == "amount"

    def test_computed_sql_is_not_resolved_as_a_column_code(self) -> None:
        # A computed top-level sql must not fall through to an identifier-shaped
        # dialect copy when metric references are resolved to fields.
        field = {
            "name": "amount_with_tax",
            "expression": {
                "sql": "amount * 1.2",
                "nonportable_dialects": [{"dialect": "DAX", "expression": "amount"}],
            },
        }
        assert conv.OssietoOBML._field_expr_identifier(field) is None

    @pytest.mark.parametrize(
        "entries",
        [[], [{"dialect": "DAX", "expression": "SUM(Sales[Amount])"}]],
        ids=["sql-only", "sql-and-non-sql-entry"],
    )
    def test_metric_written_as_sql_converts(self, entries: list[dict[str, str]]) -> None:
        doc = _sql_only("SUM(sales.amount)")
        if entries:
            doc["metrics"][0]["expression"]["nonportable_dialects"] = entries
        converter = conv.OssietoOBML(doc)
        obml = converter.convert()
        assert "total_amount" in obml["measures"]
        assert not any("total_amount" in w and "LOSSY" in w for w in converter.warnings)

    def test_sql_wins_over_an_ossie_sql_2026_entry(self) -> None:
        doc = _sql_only("SUM(sales.amount)")
        doc["metrics"][0]["expression"]["nonportable_dialects"] = [
            {"dialect": "OSSIE_SQL_2026", "expression": "SUM(sales.status)"}
        ]
        obml = conv.OssietoOBML(doc).convert()
        assert obml["measures"]["total_amount"]["columns"] == [
            {"dataObject": "sales", "column": "amount"}
        ]

    def test_sql_wins_over_a_conflicting_ansi_entry_for_a_metric(self) -> None:
        doc = _sql_only("SUM(sales.amount)")
        doc["metrics"][0]["expression"]["nonportable_dialects"] = [
            {"dialect": "ANSI_SQL", "expression": "SUM(sales.status)"}
        ]
        obml = conv.OssietoOBML(doc).convert()
        assert obml["measures"]["total_amount"]["columns"] == [
            {"dataObject": "sales", "column": "amount"}
        ]


def _translated_model() -> dict[str, Any]:
    """A model shaped as the microsoft importer writes it with translation on.

    A translated calculated column and a translated measure carry the portable
    form as the top-level ``sql`` and the original DAX as the only dialect entry
    (apache/ossie-converters#613). No ``ANSI_SQL`` entry is written.
    """
    return {
        "version": "0.3.0.dev0",
        "name": "sales_model",
        "datasets": [
            {
                "name": "Sales",
                "source": "sales_model.public.sales",
                "fields": [
                    {"name": "Amount", "datatype": "Decimal", "expression": {"sql": "amount"}},
                    {
                        "name": "AmountWithTax",
                        "datatype": "Float",
                        "expression": {
                            "sql": "amount * 1.2",
                            "nonportable_dialects": [
                                {"dialect": "DAX", "expression": "Sales[Amount] * 1.2"}
                            ],
                        },
                    },
                ],
            }
        ],
        "metrics": [
            {
                "name": "Total Sales",
                "datatype": "Decimal",
                "expression": {
                    "sql": "SUM(Sales.Amount)",
                    "nonportable_dialects": [
                        {"dialect": "DAX", "expression": "SUM ( Sales[Amount] )"}
                    ],
                },
            }
        ],
    }


class TestTranslatedModelRegression:
    """Translated DAX written as top-level sql reads back as queryable OBML."""

    def test_translated_calculated_field_keeps_its_sql_as_code(self) -> None:
        obml = conv.OssietoOBML(_translated_model()).convert()
        columns = obml["dataObjects"]["Sales"]["columns"]
        assert columns["AmountWithTax"]["code"] == "amount * 1.2"

    def test_translated_measure_is_queryable(self) -> None:
        converter = conv.OssietoOBML(_translated_model())
        obml = converter.convert()
        assert obml["measures"]["Total Sales"]["columns"] == [
            {"dataObject": "Sales", "column": "Amount"}
        ]
        assert not any("Total Sales" in w and "LOSSY" in w for w in converter.warnings)

    def test_translated_model_round_trips_to_the_same_obml(self) -> None:
        first = conv.OssietoOBML(_translated_model()).convert()
        ossie = conv.OBMLtoOssie(copy.deepcopy(first), "sales_model").convert()
        second = conv.OssietoOBML(ossie).convert()
        assert second["measures"] == first["measures"]
        assert second["dataObjects"] == first["dataObjects"]
