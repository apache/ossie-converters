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

import os
import stat
from pathlib import Path

import pytest
import sqlglot
import yaml
from ossie.models import OssieSemanticModel
from ossie_prestodb.cli import main
from ossie_prestodb.exporter import export_views

from test_support.cli_encoding import TEXT, _model, _run, _write

ROOT = Path(__file__).resolve().parents[2]


def project(data):
    return export_views(OssieSemanticModel.model_validate(data), "memory", "publish")


def test_dataset_description_warns_without_changing_the_view():
    doc = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": "raw.orders",
                "fields": [{"name": "id", "expression": {"sql": "id"}}],
            }
        ],
    }
    before = project(doc)
    assert not any("omitted metadata" in note for note in before.diagnostics)

    doc["datasets"][0]["description"] = "one row per order"
    after = project(doc)
    assert after.ddl == before.ddl
    assert after.diagnostics == (
        *before.diagnostics,
        "warning: omitted metadata on dataset orders: description",
    )


def test_cli_groups_omitted_metadata_by_object(tmp_path, capsys):
    doc = _model()
    dataset = doc["datasets"][0]
    field = dataset["fields"][0]
    for item in (doc, dataset, field):
        item["ai_context"] = "private context"
        item["nonportable_extensions"] = [{"vendor_name": "example", "data": {"note": "private value"}}]
    field.update(label="Order", display_name="Order ID", dimension={}, extended_metadata={"hidden": False})
    dataset["fields"].append({"name": "amount", "expression": {"sql": "amount"}, "dimension": {}})
    src, out = tmp_path / "in.yaml", tmp_path / "out.sql"
    _write(src, doc, "utf-8")

    assert main(["-i", str(src), "-o", str(out), "--catalog", "memory", "--schema", "publish"]) == 0

    captured = capsys.readouterr()
    assert not captured.out
    assert "private" not in captured.err and TEXT not in captured.err
    assert "warning: omitted primary key orders ['id']" in captured.err
    assert [line for line in captured.err.splitlines() if "omitted metadata" in line] == [
        "warning: omitted metadata on model shop: description, ai_context, nonportable_extensions",
        "warning: omitted metadata on dataset orders: description, ai_context, nonportable_extensions",
        (
            "warning: omitted metadata on field orders.id: description, ai_context, nonportable_extensions, "
            "dimension, label, display_name, extended_metadata"
        ),
        "warning: omitted metadata on field orders.amount: dimension",
    ]
    ddl = out.read_text(encoding="utf-8")
    assert "private" not in ddl and TEXT not in ddl
    assert ddl == project(doc).ddl


def test_type_checks_do_not_report_view_metadata_omissions():
    model = OssieSemanticModel.model_validate(_model())
    result = export_views(model, "memory", "publish", check_types=True)
    assert not any("omitted metadata" in note for note in result.diagnostics)


def test_type_check_with_no_decimal_fields_is_executable():
    model = OssieSemanticModel.model_validate(_model())
    result = export_views(model, "memory", "publish", check_types=True)
    assert result.ddl == 'SELECT TRUE AS "no_declared_decimal_fields";\n'


def test_type_checks_do_not_warn_about_omitted_metrics_or_relationships():
    path = ROOT / "ossie/examples/tpcds_semantic_model.yaml"
    model = OssieSemanticModel.from_ossie_yaml(path.read_text(encoding="utf-8"))
    assert model.metrics and model.relationships
    checks = export_views(model, "memory", "analytics", check_types=True)
    assert not any("omitted" in note for note in checks.diagnostics)


@pytest.mark.parametrize("sql", ["UPPER(NULL)", "COALESCE(NULL, UPPER((NULL)))"])
def test_upper_gives_null_a_string_type(sql):
    doc = _model()
    doc["datasets"][0]["fields"][0]["expression"] = {"sql": sql}
    assert f'{sql} AS "id"' in project(doc).ddl


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("NULL || label", 'CAST(NULL AS VARCHAR) || "label"'),
        ("label || (NULL)", '"label" || CAST((NULL) AS VARCHAR)'),
        ("COALESCE(NULL, (NULL)) || label", 'CAST(COALESCE(NULL, (NULL)) AS VARCHAR) || "label"'),
        ("label || COALESCE(other, NULL)", '"label" || COALESCE("other", NULL)'),
        ("'NULL || ;' || label", "'NULL || ;' || \"label\""),
    ],
)
def test_concat_types_only_untyped_null_operands(sql, expected):
    doc = _model()
    doc["datasets"][0]["fields"][0]["expression"] = {"sql": sql}
    assert f'{expected} AS "id"' in project(doc).ddl


def test_source_overrides_and_delimiters_are_scoped_per_dataset():
    doc = _model()
    ds = doc["datasets"][0]
    doc["datasets"] = [
        {**ds, "name": "a", "source": "single"},
        {**ds, "name": "b", "source": 'raw."two.parts"'},
        {**ds, "name": "c", "source": '`la``ke`.raw."base"'},
    ]
    model = OssieSemanticModel.model_validate(doc)
    for options, catalog, schema in [
        ({"source_catalog": "warehouse"}, "warehouse", "out"),
        ({"source_schema": "private"}, "memory", "private"),
    ]:
        views = sqlglot.parse(export_views(model, "memory", "out", **options).ddl, read="presto")
        assert [[p.name for p in v.expression.args["from_"].this.parts] for v in views] == [
            [catalog, schema, "single"], [catalog, "raw", "two.parts"], ["la`ke", "raw", "base"]
        ]


def test_canonical_tpcds_and_diagnostics():
    path = ROOT / "ossie/examples/tpcds_semantic_model.yaml"
    model = OssieSemanticModel.from_ossie_yaml(path.read_text(encoding="utf-8"))
    result = export_views(model, "memory", "analytics")
    views = sqlglot.parse(result.ddl, read="presto")
    assert [view.this.name for view in views] == [d.name for d in model.datasets]
    assert len(views) == 5
    for view, dataset in zip(views, model.datasets, strict=True):
        assert view.kind == "VIEW"
        assert [field.alias for field in view.expression.expressions] == [f.name for f in dataset.fields]
        assert view.expression.args["from_"].this.sql(dialect="presto").replace('"', "") == dataset.source
        for field in dataset.fields:
            assert f"rendered {dataset.name}.{field.name} from OSSIE_SQL_2026" in result.diagnostics
        for metric in dataset.metrics or []:
            assert f"warning: omitted metric {dataset.name}.{metric.name}" in result.diagnostics
        if dataset.primary_key:
            assert (
                f"warning: omitted primary key {dataset.name} {dataset.primary_key!r}" in result.diagnostics
            )
        for key in dataset.unique_keys or []:
            assert f"warning: omitted unique key {dataset.name} {key!r}" in result.diagnostics
    for metric in model.metrics:
        assert f"warning: omitted metric {metric.name}" in result.diagnostics
    for rel in model.relationships:
        assert f"warning: omitted relationship {rel.name}" in result.diagnostics
    assert export_views(model, "memory", "analytics") == result


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("orders", '"warehouse"."raw"."orders"'),
        ("sales.orders", '"warehouse"."sales"."orders"'),
        ('"odd.catalog" . "two""words".orders', '"odd.catalog"."two""words"."orders"'),
        ({"kind": "table", "identifier": ["sales.orders"]}, '"warehouse"."raw"."sales.orders"'),
        ({"kind": "table", "identifier": ["Sales", "Orders"]}, '"warehouse"."Sales"."Orders"'),
        (
            {"kind": "table", "identifier": ["lake.house", "raw data", 'Net "Pay"']},
            '"lake.house"."raw data"."Net ""Pay"""',
        ),
        ({"kind": "table", "identifier": ['"Orders"']}, '"warehouse"."raw"."""Orders"""'),
        ({"kind": "table", "identifier": ["`Orders`"]}, '"warehouse"."raw"."`Orders`"'),
        ({"kind": "table", "identifier": [' x"; -- ']}, '"warehouse"."raw"." x""; -- "'),
    ],
)
def test_source_binding(source, expected):
    doc = _model()
    dataset = doc["datasets"][0]
    dataset.update(
        source=source,
        name="Order",
        fields=[{"name": '"Net ""value"""', "expression": {"sql": '"select" + COALESCE(discount, 0)'}}],
    )
    result = export_views(
        OssieSemanticModel.model_validate(doc),
        "lake.house",
        "publish",
        source_catalog="warehouse",
        source_schema="raw",
    )
    assert f"FROM {expected};" in result.ddl
    assert 'CREATE VIEW "lake.house"."publish"."Order"' in result.ddl
    assert '"select" + COALESCE("discount", 0) AS ' in result.ddl
    view = sqlglot.parse_one(result.ddl, read="presto")
    assert view.expression.expressions[0].alias == '"Net ""value"""'


def test_stored_quotes_survive_view_and_type_check_binding():
    doc = _model()
    dataset = doc["datasets"][0]
    dataset.update(
        name='"orders"',
        source='"orders"',
        fields=[
            {"name": name, "datatype": "Decimal", "expression": {"sql": sql}}
            for name, sql in [("Bill", "a"), ('"Bill"', "b"), ('"open', "c")]
        ],
    )
    model = OssieSemanticModel.model_validate(doc)
    view = sqlglot.parse_one(export_views(model, "memory", "publish").ddl, read="presto")
    assert view.this.name == '"orders"'
    assert view.expression.args["from_"].this.name == "orders"
    expected = ["Bill", '"Bill"', '"open']
    assert [col.alias for col in view.expression.expressions] == expected
    checks = export_views(model, "memory", "publish", check_types=True).ddl
    check = sqlglot.parse_one(checks, read="presto")
    assert [col.alias for col in check.expressions] == expected
    assert [col.alias for col in check.args["joins"][0].this.this.expressions] == expected
    assert 'types."""Bill"""' in checks

    dataset["source"] = {"kind": "table", "identifier": ['"orders"']}
    with pytest.raises(ValueError, match="collides"):
        project(doc)


@pytest.mark.parametrize(
    "source", ["", "missing.", "a.b.c.d", "SELECT * FROM foo", "s.t AS alias", "a JOIN b", 'a."unterminated']
)
def test_non_table_source(source):
    doc = _model()
    doc["datasets"][0]["source"] = source
    with pytest.raises(ValueError):
        project(doc)


@pytest.mark.parametrize(
    "sql",
    [
        "SUM(amount)",
        "ROW_NUMBER() OVER ()",
        "(SELECT 2)",
        "*",
        "a.b",
        "cost / quantity",
        "DATEDIFF(day, ordered, shipped)",
        "ROUND(amount, 2)",
        "7 / 2",
        "GREATEST(amount, NULL)",
        "LEAST(amount, NULL)",
        "x; SELECT 2",
        "a +",
        "unknown_fn(v)",
        "COALESCE(id)",
        "NULL",
        "COALESCE(NULL, NULL)",
    ],
)
def test_unsupported_field_is_diagnostic(sql):
    doc = _model()
    doc["datasets"][0]["fields"][0]["expression"] = {"sql": sql}
    with pytest.raises(ValueError, match=r"orders\.id:"):
        project(doc)


@pytest.mark.parametrize(
    ("expression", "snippet"),
    [
        (
            {"sql": "id", "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "old"}]},
            '"id" AS "id"',
        ),
        ({"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "old"}]}, '"old" AS "id"'),
        (
            {
                "nonportable_dialects": [
                    {"dialect": "OSSIE_SQL_2026", "expression": "wrong"},
                    {"dialect": "ANSI_SQL", "expression": "id"},
                ]
            },
            '"id" AS "id"',
        ),
    ],
)
def test_portable_sql_then_ansi(expression, snippet):
    doc = _model()
    doc["datasets"][0]["fields"][0]["expression"] = expression
    result = project(doc)
    assert snippet in result.ddl
    assert ("ANSI_SQL" if "sql" not in expression else "OSSIE_SQL_2026") in result.diagnostics[0]


@pytest.mark.parametrize("dialects", [["TRINO"], ["OSSIE_SQL_2026"], ["ANSI_SQL", "ANSI_SQL"]])
def test_no_unambiguous_portable_expression(dialects):
    doc = _model()
    doc["datasets"][0]["fields"][0]["expression"] = {
        "nonportable_dialects": [{"dialect": d, "expression": "a"} for d in dialects]
    }
    with pytest.raises(ValueError, match="orders.id: expected portable"):
        project(doc)


@pytest.mark.parametrize(
    "problem", ["self", "other source", "duplicate view", "duplicate field", "no fields"]
)
def test_unrepresentable_projection(problem):
    doc = _model()
    ds = doc["datasets"][0]
    if problem == "self":
        ds["source"] = "memory.publish.ORDERS"
    elif problem == "other source":
        doc["datasets"].append({**ds, "name": "other", "source": "orders"})
    elif problem == "duplicate view":
        doc["datasets"].append({**ds, "name": "Orders"})
    elif problem == "duplicate field":
        ds["fields"].append({**ds["fields"][0], "name": "ID"})
    else:
        ds["fields"] = []
    with pytest.raises(ValueError, match=r"collides|duplicate|declared field"):
        project(doc)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "escaped"])
def test_real_cli_unicode(tmp_path, encoding):
    data = _model()
    data["datasets"][0]["fields"][0]["name"] = TEXT
    src, out = tmp_path / "in.yaml", tmp_path / "out.sql"
    _write(src, data, encoding)
    _run("ossie_prestodb.cli", "-i", src, "-o", out, "--catalog", "lake", "--schema", "analytics")
    assert TEXT in out.read_bytes().decode("utf-8")
    assert not out.read_bytes().startswith(b"\xef\xbb\xbf")


@pytest.mark.parametrize("failure", ["late expression", "duplicate key", "wrong version", "input as output"])
def test_failed_cli_preserves_input_and_previous_output(tmp_path, capsys, failure):
    doc = _model()
    if failure == "late expression":
        doc["datasets"].append(
            {
                "name": "later",
                "source": "raw.data",
                "fields": [{"name": "bad", "expression": {"sql": "sum(amount)"}}],
            }
        )
    if failure == "wrong version":
        doc["version"] = "0.1.1"
    text = yaml.safe_dump(doc)
    if failure == "duplicate key":
        text += "name: another\n"
    src, out = tmp_path / "in.yaml", tmp_path / "out.sql"
    src.write_text(text, encoding="utf-8")
    out.write_text("previous", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main(
            [
                "-i",
                str(src),
                "-o",
                str(src if failure == "input as output" else out),
                "--catalog",
                "memory",
                "--schema",
                "pub",
            ]
        )
    assert error.value.code == 1
    assert capsys.readouterr().err
    assert src.read_text(encoding="utf-8") == text
    assert out.read_text(encoding="utf-8") == "previous"
    assert set(tmp_path.iterdir()) == {src, out}


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX permission bits")
@pytest.mark.parametrize("mode", [None, 0o600, 0o640, 0o660, 0o750])
def test_output_permissions_at_publication(tmp_path, monkeypatch, mode):
    source, dest = tmp_path / "model.yaml", tmp_path / "view.sql"
    _write(source, _model(), "utf-8")
    if mode is not None:
        dest.write_bytes(b"private")
        dest.chmod(mode)
    expected = 0o644 if mode is None else mode
    replace = os.replace

    def publish(staging, output):
        assert stat.S_IMODE(staging.stat().st_mode) == expected
        replace(staging, output)

    monkeypatch.setattr(os, "replace", publish)
    previous = os.umask(0o022)
    try:
        assert main(["-i", str(source), "-o", str(dest), "--catalog", "memory", "--schema", "publish"]) == 0
    finally:
        os.umask(previous)
    assert stat.S_IMODE(dest.stat().st_mode) == expected
    assert dest.read_text(encoding="utf-8") == project(_model()).ddl


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX symlinks and permission bits")
def test_replacing_output_symlink_does_not_copy_its_targets_mode(tmp_path):
    source, dest, target = tmp_path / "model.yaml", tmp_path / "view.sql", tmp_path / "other"
    _write(source, _model(), "utf-8")
    target.write_bytes(b"unrelated")
    target.chmod(0o666)
    dest.symlink_to(target)
    previous = os.umask(0o077)
    try:
        assert main(["-i", str(source), "-o", str(dest), "--catalog", "memory", "--schema", "publish"]) == 0
    finally:
        os.umask(previous)
    assert not dest.is_symlink()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert target.read_bytes() == b"unrelated"
    assert stat.S_IMODE(target.stat().st_mode) == 0o666


@pytest.mark.parametrize("operation", ["chmod", "replace"])
def test_output_write_failure_leaves_previous_file(tmp_path, monkeypatch, operation):
    source, dest = tmp_path / "model.yaml", tmp_path / "view.sql"
    _write(source, _model(), "utf-8")
    dest.write_bytes(b"prior output")

    def fail_publish(*args, **kwargs):
        raise OSError("destination unavailable")

    args = ["-i", str(source), "-o", str(dest), "--catalog", "memory", "--schema", "publish"]
    with monkeypatch.context() as patch:
        patch.setattr(os, operation, fail_publish)
        with pytest.raises(SystemExit) as error:
            main(args)
    assert error.value.code == 1
    assert dest.read_bytes() == b"prior output"
    assert set(tmp_path.iterdir()) == {source, dest}
    assert main(args) == 0
    assert dest.read_text(encoding="utf-8") == project(_model()).ddl
    assert set(tmp_path.iterdir()) == {source, dest}


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("dialect-databricks-only", None),
        ("dialect-snowflake-only", None),
        ("dialect-ossie-sql-2026-only", '"order_id" AS "order_id"'),
        ("keys-single", "warning: omitted primary key orders ['order_id']"),
        ("keys-composite", "warning: omitted primary key orders ['order_id', 'line_no']"),
        ("keys-unique-only", "warning: omitted unique key orders ['tenant_id', 'external_order_id']"),
        ("keys-joined", "warning: omitted relationship"),
        ("source-two-part", 'FROM "memory"."public"."orders"'),
        ("source-three-part", 'FROM "analytics"."public"."orders"'),
        ("source-quoted-parts", 'FROM "analytics.prod"."sales.area"."Orders"'),
        ("portable-sql-only", '"amount" * 0.9 AS "net_amount"'),
        ("portable-sql-precedence", '"amount" * 0.9 AS "net_amount"'),
    ],
)
def test_shared_converter_contracts(fixture, expected):
    path = ROOT / "interop/fixtures/contracts" / fixture / "input.yaml"
    model = OssieSemanticModel.from_ossie_yaml(path.read_text(encoding="utf-8"))
    if expected is None:
        with pytest.raises(ValueError, match=r"orders\.order_id: expected portable"):
            export_views(model, "memory", "published")
    else:
        result = export_views(model, "memory", "published")
        if fixture.startswith("portable-sql-"):
            from sqlglot import exp

            views = sqlglot.parse(result.ddl, read="presto")
            (field,) = (
                col for view in views for col in view.expression.expressions if col.alias == "net_amount"
            )
            assert isinstance(field.this, exp.If)
            assert field.this.args["true"].sql(dialect="presto") == '"amount" * 0.9'
        else:
            assert expected in result.ddl or any(expected in note for note in result.diagnostics)


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("source-tag", '"memory"."published"."tag"'),
        ("source-customer", '"memory"."schema_a"."customer"'),
        ("source-table-parts", '"memory"."schema_a"."customer"'),
        ("source-table-dot", '"memory"."published"."schema_a.customer"'),
    ],
)
def test_shared_table_sources_in_views_and_type_checks(fixture, expected):
    path = ROOT / "interop/fixtures/contracts" / fixture / "input.yaml"
    model = OssieSemanticModel.from_ossie_yaml(path.read_text(encoding="utf-8"))
    view = export_views(model, "memory", "published")
    check = export_views(model, "memory", "published", check_types=True)
    assert f"FROM {expected};" in view.ddl
    assert f"FROM {expected} LIMIT 0" in check.ddl


def test_structured_source_cannot_shadow_another_view():
    doc = _model()
    orders = doc["datasets"][0]
    doc["datasets"].append(
        {**orders, "name": "other", "source": {"kind": "table", "identifier": ["PUBLISH", "Orders"]}}
    )
    with pytest.raises(ValueError, match="target view collides"):
        project(doc)


@pytest.mark.parametrize(
    "invalid",
    [
        {"kind": "table", "identifier": ["a", "b", "c", "d"]},
        {"kind": "table", "identifier": ["raw", " "]},
        {"kind": "table", "identifier": ["raw\norders"]},
        {"kind": "table", "identifier": []},
        {"kind": "table", "identifier": [""]},
        {"kind": "table", "identifier": "raw.orders"},
        {"kind": "table", "identifier": ["orders"], "extra": "invalid"},
        {"kind": "query", "identifier": ["orders"]},
    ],
)
def test_invalid_structured_source_preserves_existing_output(tmp_path, capsys, invalid):
    doc = _model()
    later = {**doc["datasets"][0], "name": "later", "source": invalid}
    doc["datasets"].append(later)
    source, dest = tmp_path / "model.yaml", tmp_path / "views.sql"
    source.write_text(yaml.safe_dump(doc), encoding="utf-8")
    dest.write_text("previous", encoding="utf-8")
    args = ["-i", str(source), "-o", str(dest), "--catalog", "memory", "--schema", "publish"]
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert "datasets.1.source" in message or "later:" in message
    assert "Traceback" not in message
    assert dest.read_text(encoding="utf-8") == "previous"

    later["source"] = {"kind": "table", "identifier": ["raw", "orders"]}
    source.write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert main(args) == 0
    ddl = dest.read_text(encoding="utf-8")
    assert 'FROM "db"."sch"."orders";' in ddl
    assert 'FROM "memory"."raw"."orders";' in ddl
