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

"""Third-party Ossie metrics must never be silently lost on import.

Regression coverage for the review on Ossie PR #153: the converter only emits
``ANSI_SQL`` on the OBML -> Ossie path, so our own roundtrip corpus never exercised
the import drop paths. A genuinely foreign Ossie model (Snowflake/Databricks
authored, or a non-SQL dialect) hit them and lost metrics with only a warning.

Two guarantees are tested here:

1. **Dialect catching** - a metric whose only expression is ``SNOWFLAKE`` or
   ``DATABRICKS`` (SQL engines OrionBelt targets) is converted, not dropped.
2. **No silent loss** - a metric with only a non-SQL dialect (``MDX``), or an
   expression OBML can't decompose, is preserved verbatim (re-emitted on the way
   back) and raises a loud ``LOSSY:`` warning.
"""

from __future__ import annotations

from typing import Any

import pytest

import ossie_orionbelt.converter as conv


def _ossie_model(metrics: list[dict[str, Any]]) -> dict[str, Any]:
    """Minimal single-dataset Ossie v0.2 model carrying the given metrics."""
    return {
        "version": "0.3.0.dev0",
        "name": "sales",
        "datasets": [
            {
                "name": "Orders",
                "source": "ANALYTICS.PUBLIC.ORDERS",
                "fields": [
                    {"name": "amount", "data_type": "number"},
                    {"name": "id", "data_type": "integer"},
                ],
            }
        ],
        "metrics": metrics,
    }


def _expr(sql: str) -> dict[str, Any]:
    return {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}


def _metric(name: str, dialect: str, expression: str, **extra: Any) -> dict[str, Any]:
    m: dict[str, Any] = {
        "name": name,
        "expression": {"nonportable_dialects": [{"dialect": dialect, "expression": expression}]},
    }
    m.update(extra)
    return m


class TestDialectCatching:
    """SNOWFLAKE / DATABRICKS aggregations convert like ANSI_SQL."""

    def test_snowflake_simple_agg_becomes_measure(self) -> None:
        ossie = _ossie_model([_metric("Total Amount", "SNOWFLAKE", "SUM(Orders.amount)")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        assert "Total Amount" in obml.get("measures", {})
        assert obml["measures"]["Total Amount"]["aggregation"] == "sum"
        # Converted cleanly - no loss warning, nothing stashed.
        assert not any(w.startswith("LOSSY:") for w in converter.warnings)
        assert "customExtensions" not in obml or all(
            "obml_unconverted_metrics" not in ext.get("data", "")
            for ext in obml["customExtensions"]
        )

    def test_databricks_expression_agg_becomes_measure(self) -> None:
        ossie = _ossie_model([_metric("Net", "DATABRICKS", "SUM(Orders.amount * Orders.amount)")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        assert "Net" in obml.get("measures", {})
        assert not any(w.startswith("LOSSY:") for w in converter.warnings)

    def test_ossie_sql_2026_only_agg_becomes_measure(self) -> None:
        # OSSIE_SQL_2026 is the spec's portable ANSI-compatible language; a
        # metric expressed only in it must convert, not be preserved as lossy.
        ossie = _ossie_model([_metric("Total Amount", "OSSIE_SQL_2026", "SUM(Orders.amount)")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        measure = obml["measures"]["Total Amount"]
        assert measure["aggregation"] == "sum"
        assert measure["columns"][0] == {"dataObject": "Orders", "column": "amount"}
        assert not any(w.startswith("LOSSY:") for w in converter.warnings)

    @pytest.mark.parametrize("dialect", ["CLICKHOUSE", "POSTGRES", "REDSHIFT"])
    def test_other_sql_engine_only_agg_becomes_measure(self, dialect: str) -> None:
        # A model exported for one of these engines may carry no ANSI_SQL
        # expression. Its aggregation reads like ANSI, so it converts.
        ossie = _ossie_model([_metric("Total Amount", dialect, "SUM(Orders.amount)")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        measure = obml["measures"]["Total Amount"]
        assert measure["aggregation"] == "sum"
        assert measure["columns"][0] == {"dataObject": "Orders", "column": "amount"}
        assert not any(w.startswith("LOSSY:") for w in converter.warnings)

    def test_snowflake_uppercased_identifiers_resolve_to_canonical(self) -> None:
        # Snowflake commonly upper-cases identifiers. They must resolve back to
        # the real Ossie dataset/field names, not produce refs to ORDERS.AMOUNT.
        ossie = _ossie_model([_metric("Total Amount", "SNOWFLAKE", "SUM(ORDERS.AMOUNT)")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        ref = obml["measures"]["Total Amount"]["columns"][0]
        assert ref == {"dataObject": "Orders", "column": "amount"}
        assert not any(w.startswith("LOSSY:") for w in converter.warnings)

    def test_quoted_identifiers_resolve_to_canonical(self) -> None:
        # Quoted forms must be unquoted and resolved, not fall through to an
        # expression measure containing raw "Orders"."amount".
        ossie = _ossie_model([_metric("Total Amount", "SNOWFLAKE", 'SUM("Orders"."amount")')])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        measure = obml["measures"]["Total Amount"]
        assert measure["columns"][0] == {"dataObject": "Orders", "column": "amount"}
        assert "expression" not in measure  # resolved to a simple-agg measure
        assert not any(w.startswith("LOSSY:") for w in converter.warnings)

    @pytest.mark.parametrize(
        "literal",
        [
            "Orders.amount",
            "orders.AMOUNT",
            "example.com",
            "Orders.absent",
            "Joe''s Orders.amount",
            'see "Orders"."amount" here',
            "SUM(Orders.amount)",
            "Orders.amount)",
        ],
    )
    def test_reference_like_literal_in_measure(self, literal: str) -> None:
        sql = f"SUM(CASE WHEN Orders.place = '{literal}' THEN ORDERS.AMOUNT ELSE 0 END)"
        model = _ossie_model([{"name": "Total", "expression": {"sql": sql}}])
        model["datasets"][0]["fields"].append({"name": "place", "datatype": "String"})
        converter = conv.OssietoOBML(model)
        obml = converter.convert()
        measure = obml["measures"]["Total"]
        assert measure["expression"] == (
            "CASE WHEN {[Orders].[place]} = '" + literal + "' THEN {[Orders].[amount]} ELSE 0 END"
        )
        assert not any(w.startswith("LOSSY:") for w in converter.warnings)
        assert conv.validate_obml(obml).valid

    @pytest.mark.parametrize("comment", ["/* unknown.field */", "-- unknown.field\n"])
    def test_references_in_comments(self, comment: str) -> None:
        sql = f"SUM(Orders.amount {comment} * Orders.id)"
        obml = conv.OssietoOBML(_ossie_model([_metric("Total", "ANSI_SQL", sql)])).convert()
        assert obml["measures"]["Total"]["expression"] == (
            "{[Orders].[amount]} " + comment + " * {[Orders].[id]}"
        )

    @pytest.mark.parametrize(
        "dialect, literal, expected",
        [
            (dialect, "'it''s'", "'it''s'")
            for dialect in conv._SQL_PARSEABLE_DIALECTS
        ]
        + [
            (dialect, literal, expected)
            for dialect in ("CLICKHOUSE", "DATABRICKS", "REDSHIFT", "SNOWFLAKE")
            for literal, expected in (
                (r"'it\'s'", "'it''s'"),
                (r"'it\'s Orders.absent)'", "'it''s Orders.absent)'"),
                (r"'ends in \\'", r"'ends in \\'"),
            )
        ]
        + [
            (dialect, r"'ends in \'", r"'ends in \'")
            for dialect in ("ANSI_SQL", "OSSIE_SQL_2026", "POSTGRES", "TRINO")
        ],
    )
    def test_literal_escapes_follow_the_selected_dialect(
        self, dialect: str, literal: str, expected: str
    ) -> None:
        sql = (
            f"SUM(CASE WHEN Orders.place = {literal} THEN Orders.amount END) + "
            "SUM(CASE WHEN Orders.place = 'x' THEN Orders.id END)"
        )
        model = _ossie_model([_metric("Total", dialect, sql)])
        model["datasets"][0]["fields"].append({"name": "place", "datatype": "String"})
        obml = conv.OssietoOBML(model).convert()
        measures = obml["measures"]
        assert len(measures) == 2
        assert [m["expression"] for m in measures.values()] == [
            "CASE WHEN {[Orders].[place]} = " + expected + " THEN {[Orders].[amount]} END",
            "CASE WHEN {[Orders].[place]} = 'x' THEN {[Orders].[id]} END",
        ]
        left, right = measures
        assert obml["metrics"]["Total"]["expression"] == f"{{[{left}]}} + {{[{right}]}}"
        assert conv.validate_obml(obml).valid

    @pytest.mark.parametrize("dialect", ["ANSI_SQL", "OSSIE_SQL_2026", "POSTGRES", "TRINO"])
    @pytest.mark.parametrize("both", [False, True])
    def test_invalid_apostrophe_cannot_merge_aggregates(self, dialect: str, both: bool) -> None:
        second = r"'that\'s'" if both else "'x'"
        sql = (
            r"SUM(CASE WHEN Orders.place = 'it\'s' THEN Orders.amount END) + "
            f"SUM(CASE WHEN Orders.place = {second} THEN Orders.id END)"
        )
        metric = _metric("Total", dialect, sql)
        model = _ossie_model([metric, _metric("Count", dialect, "COUNT(Orders.id)")])
        model["datasets"][0]["fields"].append({"name": "place", "datatype": "String"})
        converter = conv.OssietoOBML(model)
        obml = converter.convert()

        assert list(obml["measures"]) == ["Count"]
        assert "Total" not in obml.get("metrics", {})
        assert _unconverted_stash(obml)[0]["expression"] == metric["expression"]
        assert any("Total" in warning and "literal" in warning for warning in converter.warnings)

    @pytest.mark.parametrize("dialect", conv._SQL_PARSEABLE_DIALECTS)
    def test_backslash_in_comment_does_not_hide_measures(self, dialect: str) -> None:
        sql = r"SUM(Orders.amount) /* it\'s SUM(Orders.ghost) */ + SUM(Orders.id)"
        converter = conv.OssietoOBML(_ossie_model([_metric("Total", dialect, sql)]))
        obml = converter.convert()
        assert len(obml["measures"]) == 2
        assert not converter.warnings

    def test_unterminated_escaped_string_preserves_the_metric(self) -> None:
        metric = _metric(
            "Total", "DATABRICKS", r"SUM(CASE WHEN Orders.id = 'it\'s THEN Orders.amount END)"
        )
        converter = conv.OssietoOBML(_ossie_model([metric]))
        obml = converter.convert()
        assert "Total" not in obml.get("measures", {})
        assert _unconverted_stash(obml)[0]["expression"] == metric["expression"]
        assert any("cannot tokenize" in warning for warning in converter.warnings)

    @pytest.mark.parametrize("literal", [")", "(", "MAX(Orders.id)", "x) + MIN(Orders.id)"])
    def test_complex_aggregates_ignore_parentheses_inside_literals(self, literal: str) -> None:
        sql = f"SUM(CASE WHEN Orders.place = '{literal}' THEN Orders.amount END) + MAX(Orders.id)"
        model = _ossie_model([_metric("Total", "ANSI_SQL", sql)])
        model["datasets"][0]["fields"].append({"name": "place", "datatype": "String"})
        obml = conv.OssietoOBML(model).convert()
        first, second = obml["measures"].values()
        assert first["expression"] == (
            "CASE WHEN {[Orders].[place]} = '" + literal + "' THEN {[Orders].[amount]} END"
        )
        assert second["aggregation"] == "max"
        assert second["columns"] == [{"dataObject": "Orders", "column": "id"}]

    @pytest.mark.parametrize(
        "left", ["'SUM(Orders.amount)'", "COALESCE('SUM(Orders.amount)', 'x')"]
    )
    def test_complex_metric_replaces_only_the_real_aggregate(self, left: str) -> None:
        sql = f"CASE WHEN {left} = 'a.b' THEN SUM(Orders.amount) ELSE MAX(Orders.id) END"
        obml = conv.OssietoOBML(_ossie_model([_metric("Total", "ANSI_SQL", sql)])).convert()
        assert obml["metrics"]["Total"]["expression"] == (
            f"CASE WHEN {left} = 'a.b' THEN {{[_Orders_amount_sum]}} ELSE {{[_Orders_id_max]}} END"
        )

    def test_decimal_literals_not_rewritten_as_refs(self) -> None:
        # A decimal literal inside an expression measure must stay literal, not
        # become an OBML ref like {[1].[23]} (which fails validate_obml).
        ossie = _ossie_model([_metric("Scaled", "ANSI_SQL", "SUM(Orders.amount * 1.23)")])
        obml = conv.OssietoOBML(ossie).convert()
        measure = (obml.get("measures") or {}).get("Scaled") or (obml.get("metrics") or {})[
            "Scaled"
        ]
        assert "1.23" in measure["expression"]
        assert "{[1]" not in measure["expression"]
        assert conv.validate_obml(obml).valid

    def test_expression_agg_identifiers_resolved(self) -> None:
        # Canonical refs inside an expression measure, from upper-cased input.
        ossie = _ossie_model([_metric("Net", "SNOWFLAKE", "SUM(ORDERS.AMOUNT * ORDERS.ID)")])
        obml = conv.OssietoOBML(ossie).convert()
        expr = obml["measures"]["Net"]["expression"]
        assert "{[Orders].[amount]}" in expr and "{[Orders].[id]}" in expr
        assert "ORDERS" not in expr

    def test_unmappable_reference_is_preserved_not_dangling(self) -> None:
        # A column that does not exist in the model must not become a dangling
        # OBML reference; the metric is preserved verbatim with a LOSSY warning.
        ossie = _ossie_model([_metric("Bogus", "SNOWFLAKE", "SUM(Orders.nonexistent)")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        assert "Bogus" not in obml.get("measures", {})
        assert "Bogus" not in obml.get("metrics", {})
        assert any(m["name"] == "Bogus" for m in _unconverted_stash(obml))
        assert any(w.startswith("LOSSY:") and "Bogus" in w for w in converter.warnings)

    def test_unknown_dataset_reference_is_preserved(self) -> None:
        ossie = _ossie_model([_metric("Cross", "SNOWFLAKE", "SUM(Unknown.amount)")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()
        assert "Cross" not in obml.get("measures", {})
        assert any(m["name"] == "Cross" for m in _unconverted_stash(obml))

    def test_ansi_preferred_over_other_dialects(self) -> None:
        ossie = _ossie_model(
            [
                {
                    "name": "Total Amount",
                    "expression": {
                        "nonportable_dialects": [
                            {"dialect": "SNOWFLAKE", "expression": "SUM(Orders.amount)"},
                            {"dialect": "ANSI_SQL", "expression": "SUM(Orders.id)"},
                        ]
                    },
                }
            ]
        )
        obml = conv.OssietoOBML(ossie).convert()
        # ANSI_SQL wins regardless of ordering -> column is `id`, not `amount`.
        assert obml["measures"]["Total Amount"]["columns"][0]["column"] == "id"

    def test_ossie_sql_2026_preferred_over_vendor_dialects(self) -> None:
        ossie = _ossie_model(
            [
                {
                    "name": "Total Amount",
                    "expression": {
                        "nonportable_dialects": [
                            {"dialect": "SNOWFLAKE", "expression": "SUM(Orders.amount)"},
                            {"dialect": "OSSIE_SQL_2026", "expression": "SUM(Orders.id)"},
                        ]
                    },
                }
            ]
        )
        obml = conv.OssietoOBML(ossie).convert()
        assert obml["measures"]["Total Amount"]["columns"][0]["column"] == "id"


class TestNoSilentLoss:
    """Non-convertible metrics are preserved + warned, never dropped."""

    def test_non_sql_dialect_is_preserved_not_dropped(self) -> None:
        ossie = _ossie_model([_metric("Mdx Thing", "MDX", "[Measures].[Amount]")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        # Not emitted as an OBML measure/metric...
        assert "Mdx Thing" not in obml.get("measures", {})
        assert "Mdx Thing" not in obml.get("metrics", {})
        # ...but preserved verbatim under the Ossie vendor...
        stash = _unconverted_stash(obml)
        assert any(m["name"] == "Mdx Thing" for m in stash)
        # ...and loudly flagged.
        assert any(w.startswith("LOSSY:") and "Mdx Thing" in w for w in converter.warnings)

    def test_real_maql_metric_syntax_is_preserved(self) -> None:
        # MAQL is an analytical query language, not SQL, with `{fact/...}` /
        # `{metric/...}` object references. A MAQL-only metric must be preserved
        # verbatim, not mis-parsed as SQL and dropped.
        maql = "SELECT SUM({fact/store_sales.fact.store_sales.ss_net_profit})"
        ossie = _ossie_model([_metric("Total Profit", "MAQL", maql)])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        assert "Total Profit" not in obml.get("measures", {})
        preserved = next((m for m in _unconverted_stash(obml) if m["name"] == "Total Profit"), None)
        assert preserved is not None
        # Verbatim: the MAQL expression survives untouched for the round trip.
        assert preserved["expression"]["nonportable_dialects"][0]["expression"] == maql
        assert any(w.startswith("LOSSY:") and "Total Profit" in w for w in converter.warnings)

    def test_undecomposable_sql_is_preserved_not_dropped(self) -> None:
        # A non-aggregated expression: no AGG(...) to lift into a measure, so
        # it decomposes into nothing and cannot become an OBML metric.
        ossie = _ossie_model([_metric("Ratio", "ANSI_SQL", "Orders.amount / Orders.id")])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        assert "Ratio" not in obml.get("measures", {})
        assert "Ratio" not in obml.get("metrics", {})
        assert any(m["name"] == "Ratio" for m in _unconverted_stash(obml))
        assert any(w.startswith("LOSSY:") and "Ratio" in w for w in converter.warnings)

    @pytest.mark.parametrize(
        "expression",
        [
            # The subquery's own alias "Orders" is not the dataset.
            'SUM("Orders".amount) + (SELECT MAX("Orders".amount) FROM adjustments AS "Orders")',
            "SUM(Orders.amount) / (SELECT COUNT(*) FROM Orders)",
            "SUM(Orders.amount) - (SELECT 1 UNION ALL SELECT 2)",
            # Bracket-quoted, which sqlglot reads only once rewritten as "name".
            "SUM([Orders].[amount]) + (SELECT MAX([Orders].[amount]) FROM adjustments AS [Orders])",
        ],
    )
    def test_sql_with_a_query_is_preserved_not_decomposed(self, expression: str) -> None:
        # A metric formula is over measures; a query inside it has no OBML
        # form, so its aggregates must not be lifted into measures.
        ossie = _ossie_model([_metric("Adjusted", "ANSI_SQL", expression)])
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        assert "Adjusted" not in obml.get("metrics", {})
        assert not obml.get("measures")
        stash = _unconverted_stash(obml)
        assert [m["expression"]["nonportable_dialects"][0]["expression"] for m in stash] == [expression]
        assert any(w.startswith("LOSSY:") and "Adjusted" in w for w in converter.warnings)

    def test_roundtrip_restores_preserved_metric(self) -> None:
        original = _metric("Mdx Thing", "MDX", "[Measures].[Amount]", description="from cube")
        ossie = _ossie_model([original])

        obml = conv.OssietoOBML(ossie).convert()
        ossie_again = conv.OBMLtoOssie(obml, "sales").convert()

        metrics = ossie_again.get("metrics", [])
        restored = next((m for m in metrics if m["name"] == "Mdx Thing"), None)
        assert restored is not None
        # Verbatim: expression dialect + description survive the round trip.
        assert restored["description"] == "from cube"
        assert restored["expression"]["nonportable_dialects"][0]["dialect"] == "MDX"

    def test_mixed_model_keeps_convertible_and_preserves_rest(self) -> None:
        ossie = _ossie_model(
            [
                _metric("Total Amount", "SNOWFLAKE", "SUM(Orders.amount)"),
                _metric("Mdx Thing", "MDX", "[Measures].[Amount]"),
            ]
        )
        converter = conv.OssietoOBML(ossie)
        obml = converter.convert()

        assert "Total Amount" in obml["measures"]
        assert any(m["name"] == "Mdx Thing" for m in _unconverted_stash(obml))
        lossy = [w for w in converter.warnings if w.startswith("LOSSY:")]
        assert len(lossy) == 1 and "Mdx Thing" in lossy[0]


class TestRestoredMetricMetadata:
    """A preserved metric's dialect/vendor survive on the metric itself, not in
    a (non-conformant) root array. See Ossie PR #148."""

    def test_preserved_metric_keeps_dialect_and_vendor_on_the_metric(self) -> None:
        # MDX metric carrying a GOODDATA custom extension. After Ossie -> OBML ->
        # Ossie the metric round-trips with its dialect on expression.nonportable_dialects[]
        # and its vendor on nonportable_extensions - the schema-valid homes.
        metric = _metric("Cube Metric", "MDX", "[Measures].[Amount]")
        metric["nonportable_extensions"] = [{"vendor_name": "GOODDATA", "data": "{}"}]
        ossie = _ossie_model([metric])

        obml = conv.OssietoOBML(ossie).convert()
        ossie_again = conv.OBMLtoOssie(obml, "sales").convert()

        restored = next(
            m for m in ossie_again["metrics"] if m["name"] == "Cube Metric"
        )
        assert [d["dialect"] for d in restored["expression"]["nonportable_dialects"]] == ["MDX"]
        assert any(e["vendor_name"] == "GOODDATA" for e in restored["nonportable_extensions"])

    def test_no_root_dialects_or_vendors_emitted(self) -> None:
        # The output must stay schema-conformant: no root-level dialects/vendors,
        # whether or not a preserved metric is present.
        ossie = _ossie_model(
            [
                _metric("Total", "ANSI_SQL", "SUM(Orders.amount)"),
                _metric("Cube Metric", "MDX", "[Measures].[Amount]"),
            ]
        )
        obml = conv.OssietoOBML(ossie).convert()
        ossie_again = conv.OBMLtoOssie(obml, "sales").convert()
        assert "nonportable_dialects" not in ossie_again
        assert "vendors" not in ossie_again


class TestStaleStashNameCollision:
    """A queryable OBML metric wins over a stale preserved metric of same name."""

    def test_collision_drops_preserved_copy_not_duplicate(self) -> None:
        # Import an unconvertible metric named "Revenue"...
        ossie = _ossie_model([_metric("Revenue", "MDX", "[Measures].[Rev]")])
        obml = conv.OssietoOBML(ossie).convert()
        assert any(m["name"] == "Revenue" for m in _unconverted_stash(obml))

        # ...then the user adds a real OBML measure with the same name.
        obml["measures"] = {
            "Revenue": {
                "columns": [{"dataObject": "Orders", "column": "amount"}],
                "resultType": "float",
                "aggregation": "sum",
            }
        }

        converter = conv.OBMLtoOssie(obml, "sales")
        ossie_again = converter.convert()

        metrics = ossie_again.get("metrics", [])
        revenue = [m for m in metrics if m["name"] == "Revenue"]
        # Exactly one "Revenue" — no duplicate that would fail validation.
        assert len(revenue) == 1
        # The queryable (converted) one wins: it has a real SQL expression.
        assert revenue[0]["expression"]["nonportable_dialects"][0]["dialect"] == "ANSI_SQL"
        # And the drop is reported.
        assert any("Revenue" in w and "dropped on export" in w for w in converter.warnings)

    def test_output_passes_ossie_validation_after_collision(self) -> None:
        pytest.importorskip("jsonschema")  # validate_ossie needs it
        ossie = _ossie_model([_metric("Revenue", "MDX", "[Measures].[Rev]")])
        obml = conv.OssietoOBML(ossie).convert()
        obml["measures"] = {
            "Revenue": {
                "columns": [{"dataObject": "Orders", "column": "amount"}],
                "resultType": "float",
                "aggregation": "sum",
            }
        }
        ossie_again = conv.OBMLtoOssie(obml, "sales").convert()
        result = conv.validate_ossie(ossie_again)
        assert result.valid, result.summary_lines()


class TestIdempotency:
    """convert() may be called twice on one instance without duplication."""

    def test_ossie_to_obml_convert_is_idempotent(self) -> None:
        ossie = _ossie_model(
            [
                _metric("Total Amount", "ANSI_SQL", "SUM(Orders.amount)"),
                _metric("Mdx Thing", "MDX", "[Measures].[Amount]"),
            ]
        )
        converter = conv.OssietoOBML(ossie)
        first = converter.convert()
        first_warnings = list(converter.warnings)
        second = converter.convert()

        # Preserved-metric stash is not duplicated on the second pass.
        assert len(_unconverted_stash(first)) == 1
        assert len(_unconverted_stash(second)) == 1
        # Warnings do not accumulate across calls.
        assert converter.warnings == first_warnings

    def test_obml_to_ossie_convert_is_idempotent(self) -> None:
        obml = conv.OssietoOBML(
            _ossie_model([_metric("Mdx Thing", "MDX", "[Measures].[Amount]")])
        ).convert()
        converter = conv.OBMLtoOssie(obml, "sales")
        converter.convert()
        warnings_after_first = list(converter.warnings)
        ossie_again = converter.convert()

        metrics = ossie_again.get("metrics", [])
        assert [m["name"] for m in metrics].count("Mdx Thing") == 1
        assert converter.warnings == warnings_after_first


def _unconverted_stash(obml: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull the preserved Ossie metrics out of the Ossie-vendor customExtension."""
    import json

    for ext in obml.get("customExtensions", []) or []:
        if ext.get("vendor") in ("Ossie", "OBSL"):
            data = json.loads(ext.get("data", "{}"))
            if "obml_unconverted_metrics" in data:
                return data["obml_unconverted_metrics"]
    return []


def test_explicit_datatype_roundtrips() -> None:
    """A field's spec `datatype` survives both directions (apache/ossie#409)."""
    _, col = conv.OssietoOBML(ossie={})._convert_field(
        {"name": "total_amount", "datatype": "String"}
    )
    assert col["abstractType"] == "string"
    field = conv.OBMLtoOssie(obml={})._convert_column(
        "total_amount", {"code": "total_amount", "abstractType": "string"}, "Orders", {}
    )
    assert field.get("datatype") == "String"


class TestReferencesResolveLikeTheSpec:
    """A metric reference resolves to exactly one field, as the expression language
    resolves identifiers, or the metric is preserved."""

    @staticmethod
    def _convert(fields: list[str], sql: str) -> tuple[dict[str, Any], list[str]]:
        ossie = _ossie_model([_metric("m", "OSSIE_SQL_2026", sql)])
        ossie["datasets"][0]["fields"] = [
            {"name": name, "expression": _expr(f"col_{i}")} for i, name in enumerate(fields)
        ]
        converter = conv.OssietoOBML(ossie)
        return converter.convert(), converter.warnings

    @pytest.mark.parametrize("column", ["Amount", "amount"])
    def test_quoted_reference_matches_exactly(self, column: str) -> None:
        obml, _ = self._convert(["Amount", "amount"], f'SUM(Orders."{column}")')
        assert obml["measures"]["m"]["columns"] == [{"dataObject": "Orders", "column": column}]

    @pytest.mark.parametrize("sql", ["SUM(Orders.amount)", 'SUM(Orders."AMOUNT")'])
    def test_reference_matching_two_fields_is_preserved(self, sql: str) -> None:
        obml, warnings = self._convert(["Amount", "amount"], sql)
        assert "m" not in obml.get("measures", {})
        assert [m["name"] for m in _unconverted_stash(obml)] == ["m"]
        assert any(w.startswith("LOSSY:") and "ambiguous" in w for w in warnings)

    def test_quoted_normalized_form_matches_a_regular_name(self) -> None:
        # A regular identifier is normalized to upper case: "AMOUNT" is amount.
        obml, _ = self._convert(["amount"], 'SUM(Orders."AMOUNT")')
        assert obml["measures"]["m"]["columns"] == [{"dataObject": "Orders", "column": "amount"}]

    def test_quoted_reference_in_another_case_is_preserved(self) -> None:
        # "Amount" is taken as written; the regular name amount is AMOUNT.
        obml, _ = self._convert(["amount"], 'SUM(Orders."Amount")')
        assert "m" not in obml.get("measures", {})
        assert [m["name"] for m in _unconverted_stash(obml)] == ["m"]

    def test_bare_reference_matches_regardless_of_case(self) -> None:
        obml, _ = self._convert(["amount"], "SUM(ORDERS.AMOUNT)")
        assert obml["measures"]["m"]["columns"] == [{"dataObject": "Orders", "column": "amount"}]
