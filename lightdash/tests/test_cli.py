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
"""Command line round trips through both output formats."""

import json
import os
from pathlib import Path

import pytest
import yaml

from ossie import OssieSemanticModel
from ossie_lightdash.cli import main

from tests.conftest import LIGHTDASH_CLI, TPCDS_PATH, needs_lightdash_cli


@pytest.mark.parametrize("suffix", [".yaml", ".json"])
def test_import_writes_a_loadable_document(tmp_path, suffix):
    schema_yml = tmp_path / "schema.yml"
    assert main(["export", str(TPCDS_PATH), str(schema_yml), "--format", "dbt-meta"]) == 0

    document_path = tmp_path / f"semantic_model{suffix}"
    assert main(["import", str(schema_yml), str(document_path), "--schema", "public"]) == 0

    text = document_path.read_text(encoding="utf-8")
    raw = yaml.safe_load(text)
    assert "semantic_model" not in raw
    assert raw["name"] == "lightdash_semantic_model"
    if suffix == ".json":
        document = OssieSemanticModel.model_validate_json(text)
    else:
        document = OssieSemanticModel.model_validate(yaml.safe_load(text))
    assert {dataset.name for dataset in document.datasets} == {
        "store_sales", "date_dim", "customer", "item", "store"
    }

def test_export_writes_a_lightdash_project(tmp_path, capsys):
    project = tmp_path / "project"
    assert main(["export", "-i", str(TPCDS_PATH), "-o", str(project), "--dialect", "BIGQUERY"]) == 0
    captured = capsys.readouterr()
    # Like the other converters: stdout stays clean, stderr carries the report.
    assert captured.out == ""
    assert captured.err.splitlines()[-1].startswith("Wrote 5 model file(s) to ")
    # The one loss is named, explained, and counted.
    assert captured.err.splitlines()[:5] == [
        "TIME_ROLE_NOT_REPRESENTABLE  (1 element)",
        "  is_time on a non-date type (for example, an integer year); Lightdash has no such marker, "
        "so the column is a plain dimension",
        "    d_year",
        "",
        "1 issue(s); everything else converted cleanly. Pass --verbose to list every element.",
    ]
    files = sorted(p.name for p in (project / "lightdash" / "models").iterdir())
    assert files == ["customer.yml", "date_dim.yml", "item.yml", "store.yml", "store_sales.yml"]
    model = yaml.safe_load((project / "lightdash" / "models" / "store_sales.yml").read_text())
    assert model["type"] == "model"
    assert model["sql_from"] == "tpcds.public.store_sales"
    assert all({"name", "type", "sql"} <= set(d) for d in model["dimensions"])
    config = yaml.safe_load((project / "lightdash.config.yml").read_text())
    assert config["warehouse"] == {"type": "bigquery"}
    assert config["name"] == "tpcds_retail_model"
    # A config that someone has given a real warehouse type is kept ...
    (project / "lightdash.config.yml").write_text("name: mine\nversion: '1.0'\nwarehouse:\n  type: postgres\n")
    assert main(["export", str(TPCDS_PATH), str(project)]) == 0
    assert yaml.safe_load((project / "lightdash.config.yml").read_text())["name"] == "mine"


def test_placeholder_config_is_replaced_on_the_next_run(tmp_path):
    project = tmp_path / "project"
    # ... but the placeholder we wrote ourselves is not.
    assert main(["export", "-i", str(TPCDS_PATH), "-o", str(project)]) == 0
    assert yaml.safe_load((project / "lightdash.config.yml").read_text())["warehouse"] == {"type": "CHANGE_ME"}
    assert main(["export", "-i", str(TPCDS_PATH), "-o", str(project), "--dialect", "BIGQUERY"]) == 0
    assert yaml.safe_load((project / "lightdash.config.yml").read_text())["warehouse"] == {"type": "bigquery"}


def test_export_dbt_meta_still_writes_one_schema_file(tmp_path):
    schema_yml = tmp_path / "schema.yml"
    assert main(["export", str(TPCDS_PATH), str(schema_yml), "--format", "dbt-meta"]) == 0
    assert yaml.safe_load(schema_yml.read_text())["version"] == 2

def test_import_reads_a_whole_dbt_project(tmp_path, capsys):
    project = tmp_path / "dbt"
    (project / "models" / "marts").mkdir(parents=True)
    (project / "target").mkdir()
    (project / "dbt_project.yml").write_text("name: p\nmodels:\n  p:\n    +materialized: table\n")
    (project / "models" / "orders.yml").write_text(
        "models:\n  - name: orders\n    columns:\n      - name: amount\n        meta:\n          metrics:\n            total: {type: sum}\n"
    )
    (project / "models" / "marts" / "customers.yaml").write_text(
        "models:\n  - name: customers\n    columns:\n      - name: id\n"
    )
    (project / "data.yml").write_text("seeds:\n  - name: statuses\n    columns:\n      - name: code\n")
    (project / "target" / "stale.yml").write_text("models:\n  - name: stale\n")
    (project / "models" / "template.yml").write_text("{project_name}:\n  +materialized: view\n")

    document_path = tmp_path / "model.yaml"
    assert main(["import", "--input", str(project), "--output", str(document_path), "--schema", "marts"]) == 0
    document = OssieSemanticModel.model_validate(yaml.safe_load(document_path.read_text()))
    assert [d.name for d in document.datasets] == ["customers", "orders", "statuses"]
    err = capsys.readouterr().err
    assert "Skipped" in err and "template.yml" in err
    assert document.metrics[0].name == "orders_total"

def test_import_takes_types_from_a_dbt_catalog(tmp_path):
    schema_yml = tmp_path / "schema.yml"
    schema_yml.write_text("models:\n  - name: races\n    columns:\n      - name: race_date\n      - name: laps\n")
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({
        "nodes": {
            "model.demo.races": {"columns": {"race_date": {"type": "DATE"}, "LAPS": {"type": "INT64"}}}
        }
    }))
    out = tmp_path / "model.yaml"
    assert main(["import", str(schema_yml), str(out), "--schema", "marts", "--catalog", str(catalog)]) == 0
    fields = {f["name"]: f for f in yaml.safe_load(out.read_text())["datasets"][0]["fields"]}
    assert fields["race_date"]["datatype"] == "Date"
    assert fields["laps"]["datatype"] == "Integer"

def test_input_and_output_are_required(capsys):
    with pytest.raises(SystemExit):
        main(["export", "-i", str(TPCDS_PATH)])
    assert "both --input and --output are required" in capsys.readouterr().err


def test_export_rejects_duplicate_ossie_yaml_keys(tmp_path, capsys):
    source = tmp_path / "duplicate-expression.yaml"
    fixture = Path(__file__).parents[2] / "ossie/compliance/portability/m0/m0_ansi_qualified.ossie.yaml"
    source.write_text(
        fixture.read_text(encoding="utf-8").replace(
            "          expression: SUM(sales.amount)\n",
            "          expression: SUM(sales.amount)\n          expression: MAX(sales.amount)\n",
        ),
        encoding="utf-8",
    )
    output = tmp_path / "project"

    with pytest.raises(SystemExit) as error:
        main(["export", "-i", str(source), "-o", str(output)])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert "not valid YAML" in captured.err
    assert "duplicate key 'expression'" in captured.err
    assert not output.exists()


@pytest.mark.parametrize(
    "second_key",
    [
        '"expression"',
        '"expr\\u0065ssion"',
    ],
)
def test_export_rejects_duplicate_ossie_json_keys(tmp_path, capsys, second_key):
    source = tmp_path / "duplicate-expression.json"
    fixture = Path(__file__).parents[2] / "ossie/compliance/portability/m0/m0_ansi_qualified.ossie.yaml"
    document = json.dumps(yaml.safe_load(fixture.read_text(encoding="utf-8")))
    source.write_text(
        document.replace(
            '"expression": "SUM(sales.amount)"',
            '"expression": "SUM(sales.amount)", '
            + second_key
            + ': "MAX(sales.amount)"',
            1,
        ),
        encoding="utf-8",
    )
    output = tmp_path / "project"

    with pytest.raises(SystemExit) as error:
        main(["export", "-i", str(source), "-o", str(output)])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert "document contains duplicate key 'expression'" in captured.err
    assert not output.exists()


def test_export_reports_invalid_ossie_json(tmp_path, capsys):
    source = tmp_path / "model.json"
    source.write_text('{"version": ', encoding="utf-8")

    with pytest.raises(SystemExit) as error:
        main(["export", "-i", str(source), "-o", str(tmp_path / "project")])

    captured = capsys.readouterr()
    assert error.value.code == 2
    assert f"{source}: not valid JSON" in captured.err


def test_export_rejects_deeply_nested_json(tmp_path, capsys):
    source = tmp_path / "model.json"
    depth = 2048
    metadata = "[" * depth + "0" + "]" * depth
    source.write_text(
        '{"version":"0.3.0.dev0","name":"sales","datasets":[{"name":"orders","source":"orders"}],'
        '"ai_context":{"metadata":' + metadata + "}}",
        encoding="utf-8",
    )
    output = tmp_path / "project"

    with pytest.raises(SystemExit) as error:
        main(["export", "-i", str(source), "-o", str(output)])

    assert error.value.code == 2
    # The decoder's nesting limit varies by Python version. If it accepts
    # this input, the model validator enforces its own limit instead.
    try:
        json.loads(source.read_text(encoding="utf-8"))
    except RecursionError:
        expected = f"{source}: not valid JSON: nesting is too deep"
    else:
        expected = f"{source} is not a valid Ossie document: document: Invalid JSON: recursion limit"
    assert expected in capsys.readouterr().err
    assert not output.exists()


def test_export_reports_json_decoder_recursion_limit(tmp_path, capsys, monkeypatch):
    source = tmp_path / "model.json"
    source.write_text("{}", encoding="utf-8")
    output = tmp_path / "project"

    def nesting_limit(*args, **kwargs):
        raise RecursionError

    monkeypatch.setattr("ossie_lightdash.cli.json.loads", nesting_limit)
    with pytest.raises(SystemExit) as error:
        main(["export", "-i", str(source), "-o", str(output)])

    assert error.value.code == 2
    assert f"{source}: not valid JSON: nesting is too deep" in capsys.readouterr().err
    assert not output.exists()


def test_issues_are_grouped_by_type_unless_verbose(tmp_path, capsys):
    schema_yml = tmp_path / "schema.yml"
    columns = "".join(
        f"      - name: c{i}\n        meta:\n          metrics:\n            m{i}: {{type: sum, filters: [{{x: y}}]}}\n"
        for i in range(11)
    )
    schema_yml.write_text("models:\n  - name: t\n    columns:\n" + columns)
    assert main(["import", "-i", str(schema_yml), "-o", str(tmp_path / "a.yaml"), "--schema", "s"]) == 0
    grouped = capsys.readouterr().err.splitlines()
    assert grouped[0] == "METRIC_FILTER_NOT_PORTABLE  (11 elements)"
    assert grouped[2] == "    m0, m1, m2, m3, m4, m5, m6, m7"
    assert grouped[3] == "    ... and 3 more"
    assert main(["import", "-i", str(schema_yml), "-o", str(tmp_path / "b.yaml"), "--schema", "s", "--verbose"]) == 0
    verbose = capsys.readouterr().err.splitlines()
    assert verbose[2] == "    m0, m1, m2, m3, m4, m5, m6, m7, m8, m9, m10"
    assert "... and" not in "\n".join(verbose)

def test_missing_input_is_an_error(tmp_path, capsys):
    with pytest.raises(SystemExit):
        main(["import", "-i", str(tmp_path / "nope"), "-o", str(tmp_path / "out.yaml")])
    assert "input not found" in capsys.readouterr().err

def test_lightdash_model_files_import_and_round_trip(tmp_path):
    project = tmp_path / "project"
    assert main(["export", "-i", str(TPCDS_PATH), "-o", str(project), "--dialect", "SNOWFLAKE"]) == 0
    back = tmp_path / "back.yaml"
    # No --database/--schema: the model files name their own sources.
    assert main(["import", "-i", str(project), "-o", str(back), "--dialect", "SNOWFLAKE"]) == 0
    original = OssieSemanticModel.model_validate(yaml.safe_load(TPCDS_PATH.read_text()))
    roundtripped = OssieSemanticModel.model_validate(yaml.safe_load(back.read_text()))
    assert {d.name: d.source for d in roundtripped.datasets} == {d.name: d.source for d in original.datasets}
    assert {d.name: d.primary_key for d in roundtripped.datasets} == {d.name: d.primary_key for d in original.datasets}
    assert {(d.name, f.name): f.dimension is not None for d in roundtripped.datasets for f in d.fields} == {
        (d.name, f.name): f.dimension is not None for d in original.datasets for f in d.fields
    }
    assert {(r.from_dataset, r.to) for r in roundtripped.relationships} == {
        (r.from_dataset, r.to) for r in original.relationships
    }
    # A dataset-scoped metric comes back model-scoped, so count both.
    assert len(roundtripped.metrics) == len(original.metrics) + sum(
        len(dataset.metrics or []) for dataset in original.datasets
    )


@pytest.mark.parametrize("output_format", ["lightdash-yml", "dbt-meta"])
@pytest.mark.parametrize("table", ["orders", "Orders"])
def test_export_collision_fails_before_writing(tmp_path, capsys, output_format, table):
    source = tmp_path / "collision.yaml"
    source.write_text(yaml.safe_dump({
        "version": "0.3.0.dev0", "name": "collision", "datasets": [
            {"name": "sales_orders", "source": "sales.orders"},
            {"name": "archived_orders", "source": f"archive.{table}"},
        ],
    }))
    output = tmp_path / ("project" if output_format == "lightdash-yml" else "schema.yml")
    if output_format == "lightdash-yml":
        existing = output / "lightdash" / "models" / "orders.yml"
        existing.parent.mkdir(parents=True)
    else:
        existing = output
    existing.write_text("keep this file\n")
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(SystemExit) as error:
        main(["export", "-i", str(source), "-o", str(output), "--format", output_format])
    assert error.value.code == 2
    assert "both export to Lightdash model" in capsys.readouterr().err
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@needs_lightdash_cli
def test_exported_project_compiles_with_the_lightdash_cli(tmp_path):
    """The README's end-to-end check: the exported project is one `lightdash
    compile` accepts as it is, with no server, warehouse or credentials."""
    import subprocess

    project = tmp_path / "project"
    assert main(["export", "-i", str(TPCDS_PATH), "-o", str(project), "--dialect", "SNOWFLAKE"]) == 0
    completed = subprocess.run(
        [
            LIGHTDASH_CLI,
            "compile",
            "--project-dir", str(project),
            "--no-warehouse-credentials",
            "--no-version-check",
            "--no-partial-compilation",
        ],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=600,
        env={**os.environ, "CI": "true"},
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    assert "Compiled 5 explores, SUCCESS=5 ERRORS=0" in output, output

@pytest.mark.parametrize("suffix", [".yaml", ".json"])
def test_export_rejects_python_relationship_key(tmp_path, capsys, suffix):
    source = Path(__file__).resolve().parents[2] / "ossie/examples/renamed_fields.yaml"
    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    rel = document["relationships"][0]
    rel["from_dataset"] = rel.pop("from")
    model = tmp_path / f"model{suffix}"
    model.write_text(json.dumps(document) if suffix == ".json" else yaml.safe_dump(document), encoding="utf-8")
    output = tmp_path / "project"

    with pytest.raises(SystemExit) as error:
        main(["export", "-i", str(model), "-o", str(output)])
    assert error.value.code == 2
    assert "relationships.0.from" in capsys.readouterr().err
    assert not output.exists()
