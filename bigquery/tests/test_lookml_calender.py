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

import calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import sqlite3
from zoneinfo import ZoneInfo

import pytest
import sqlglot
from sqlglot import exp

from ossie_bigquery.cli import main
from ossie_bigquery.lookml_to_ossie import analyze_lookml, load_lookml_config
from .test_lookml_import import converted, expression, project
from .test_lookml_coverage import native_project


def duration_project(datatype="datetime", intervals="month, quarter, year", extra=""):
    return project(f"""dimension_group: elapsed {{
      type: duration datatype: {datatype} intervals: [{intervals}]
      sql_start: ${{TABLE}}.started ;; sql_end: ${{TABLE}}.ended ;;
    }} {extra}""")


def add_months(start, months):
    month_index = start.year * 12 + start.month - 1 + months
    year, month = divmod(month_index, 12)
    month += 1
    return start.replace(year=year, month=month, day=min(start.day, calendar.monthrange(year, month)[1]))


def sqlite_calendar_sql(sql):
    # Adapt BigQuery calendar primitives, not the converter's duration formula.
    # SQLite's native month addition does not clamp at month end.
    tree = exp.Paren(this=sqlglot.parse_one(sql, read="bigquery"))
    for node in list(tree.walk(bfs=False))[::-1]:
        if isinstance(node, (exp.DatetimeDiff, exp.DatetimeAdd)):
            node.replace(exp.Anonymous(
                this="bq_diff" if isinstance(node, exp.DatetimeDiff) else "bq_add",
                expressions=[node.this.copy(), node.expression.copy(), exp.Literal.string(node.args["unit"].name)]))
        elif isinstance(node, (exp.TsOrDsToDatetime, exp.Datetime)):
            node.replace(exp.Anonymous(this="bq_civil", expressions=[
                node.this.copy(), node.expression.copy() if node.expression is not None else exp.Null()]))
    return tree.sql("sqlite")


def database():
    db = sqlite3.connect(":memory:")

    def civil(value, zone):
        if value is None:
            return None
        value = datetime.fromisoformat(value)
        if zone is not None:
            value = value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(ZoneInfo(zone))
        return value.replace(tzinfo=None).isoformat(" ")

    def diff(end, start, unit):
        if end is None or start is None:
            return None
        end, start = datetime.fromisoformat(end), datetime.fromisoformat(start)
        if unit == "MONTH":
            return (end.year - start.year) * 12 + end.month - start.month
        if unit == "QUARTER":
            return (end.year - start.year) * 4 + (end.month - 1) // 3 - (start.month - 1) // 3
        if unit == "YEAR":
            return end.year - start.year
        raise AssertionError(unit)

    def add(start, months, unit):
        assert unit == "MONTH"
        return None if start is None or months is None else add_months(
            datetime.fromisoformat(start), months).isoformat(" ")

    db.create_function("bq_civil", 2, civil)
    db.create_function("bq_diff", 3, diff)
    db.create_function("bq_add", 3, add)
    return db


def duration_sql(mode, **options):
    result = converted(duration_project(options.pop("datatype", "datetime")),
                       config={"calendar_duration_mode": mode, **options})
    return ", ".join(sqlite_calendar_sql(expression(result, unit + "s_elapsed", "fields"))
                     for unit in ("month", "quarter", "year"))


CASES = [
    ("2024-01-31", "2024-02-01", (0, 0, 0), (1, 0, 0)),
    ("2024-03-31", "2024-04-01", (0, 0, 0), (1, 1, 0)),
    ("2023-12-31", "2024-01-01", (0, 0, 0), (1, 1, 1)),
    ("2024-01-31", "2024-02-29", (1, 0, 0), (1, 0, 0)),
    ("2023-01-31", "2023-02-28", (1, 0, 0), (1, 0, 0)),
    ("2024-02-29", "2025-02-28", (12, 4, 1), (12, 4, 1)),
    ("2024-02-29 12:00:00", "2025-02-28 11:59:59.999999", (11, 3, 0), (12, 4, 1)),
    ("2024-01-31 12:00:00", "2024-02-29 11:59:59.999999", (0, 0, 0), (1, 0, 0)),
    ("2024-01-15", "2024-04-14", (2, 0, 0), (3, 1, 0)),
    ("2024-05-15", "2024-05-14", (-1, -1, -1), (0, 0, 0)),
    ("2024-02-01", "2024-01-31", (-1, -1, -1), (-1, 0, 0)),
    ("2024-03-31", "2024-02-29", (-1, -1, -1), (-1, 0, 0)),
    ("2024-01-01", "2023-12-31", (-1, -1, -1), (-1, -1, -1)),
    ("2024-09-30", "2024-12-31", (3, 1, 0), (3, 1, 0)),
    ("2024-01-01", "2024-01-01", (0, 0, 0), (0, 0, 0)),
    ("0001-01-01", "9999-12-31", (119987, 39995, 9998), (119987, 39995, 9998)),
    (None, "2024-01-01", (None, None, None), (None, None, None)),
    ("2024-01-01", None, (None, None, None), (None, None, None)),
    (None, None, (None, None, None), (None, None, None)),
]


@pytest.mark.parametrize("mode,index", [("completed_months", 2), ("powerbi_boundaries", 3)])
def test_calendar_numerical_boundaries(mode, index):
    sql = duration_sql(mode)
    with database() as db:
        for case in CASES:
            actual = db.execute(f"SELECT {sql} FROM (SELECT ? AS started, ? AS ended)", case[:2]).fetchone()
            assert actual == case[index], (mode, case, actual)


def test_completed_months_obey_anniversary_floor_in_both_directions():
    sql = duration_sql("completed_months")
    rng = random.Random(37)
    with database() as db:
        for _ in range(300):
            start = datetime(2019, 1, 1) + timedelta(days=rng.randrange(2000), seconds=rng.randrange(86400))
            end = start + timedelta(days=rng.randrange(-700, 701), microseconds=rng.randrange(1000000))
            months, quarters, years = db.execute(
                f"SELECT {sql} FROM (SELECT ? AS started, ? AS ended)",
                (start.isoformat(" "), end.isoformat(" "))).fetchone()
            assert add_months(start, months) <= end < add_months(start, months + 1)
            assert quarters == months // 3
            assert years == months // 12


@pytest.mark.parametrize("mode", ["completed_months", "powerbi_boundaries"])
def test_timestamp_calendar_zone_is_explicit_and_changes_local_boundaries(mode):
    files = duration_project("timestamp")
    result = analyze_lookml(files, config={"calendar_duration_mode": mode})
    assert not result.complete
    assert any("require calendar_timezone" in d.message for d in result.diagnostics)
    # Both instants fall on January 31 in New York, but cross midnight/month in UTC.
    with database() as db:
        for zone, expected in [("UTC", 1 if mode == "powerbi_boundaries" else 0), ("America/New_York", 0)]:
            sql = duration_sql(mode, datatype="timestamp", calendar_timezone=zone)
            actual = db.execute(f"SELECT {sql} FROM (SELECT ? AS started, ? AS ended)",
                                ("2024-01-31 23:30:00+00:00", "2024-02-01 00:30:00+00:00")).fetchone()
            assert actual[0] == expected


def test_completed_months_use_local_clock_across_dst():
    sql = duration_sql("completed_months", datatype="timestamp", calendar_timezone="America/New_York")
    with database() as db:
        for end, expected in [("2024-03-10 15:59:59+00:00", 0), ("2024-03-10 16:00:00+00:00", 1)]:
            actual = db.execute(f"SELECT {sql} FROM (SELECT ? AS started, ? AS ended)",
                                ("2024-02-10 17:00:00+00:00", end)).fetchone()
            assert actual[0] == expected


def test_defaults_preserve_existing_fixed_units_and_block_calendar():
    template = load_lookml_config(Path(__file__).parents[1] / "lookml-import.toml")
    files = duration_project(intervals="hour, day, week")
    assert analyze_lookml(files).document == analyze_lookml(files, config=template).document
    baseline = converted(files)
    for mode in ("completed_months", "powerbi_boundaries"):
        changed = converted(files, config={"calendar_duration_mode": mode})
        for unit in ("hour", "day", "week"):
            assert expression(changed, unit + "s_elapsed", "fields") == expression(baseline, unit + "s_elapsed", "fields")
    assert not analyze_lookml(duration_project()).complete


def test_calendar_dependencies_and_recorded_policy():
    files = duration_project(extra="""
      dimension: double_months { type: number sql: ${months_elapsed} * 2 ;; }
      measure: average_years { type: average sql: ${years_elapsed} ;; }
    """)
    result = converted(files, config={"calendar_duration_mode": "completed_months"})
    assert "DATETIME_ADD" in expression(result, "double_months", "fields")
    assert expression(result, "average_years") == "AVG(t.years_elapsed)"
    assert result.report()["configuration"]["calendar_duration_mode"] == "completed_months"
    assert any(d.code == "calendar_duration_override" and d.severity == "warning" for d in result.diagnostics)
    metadata = json.loads(result.document["custom_extensions"][-1]["data"])
    assert metadata["configuration"] == result.report()["configuration"]


def test_calendar_duration_in_native_source():
    files = native_project("column: age { field: orders.months_elapsed }")
    files["orders.view.lkml"] = files["orders.view.lkml"].replace("measure: revenue", """
      dimension_group: elapsed { type: duration datatype: date intervals: [month]
        sql_start: ${TABLE}.started ;; sql_end: ${TABLE}.ended ;;
      }
      measure: revenue""")
    result = converted(files, explore="summary", config={"calendar_duration_mode": "completed_months"})
    assert "DATETIME_ADD" in result.document["datasets"][0]["source"]


@pytest.mark.parametrize("datatype,fragment", [
    ("date", "DATETIME(started)"),
    ("yyyymmdd", "PARSE_DATE('%Y%m%d', CAST(started AS STRING))"),
    ("epoch", "TIMESTAMP_SECONDS(CAST(started AS INT64))"),
])
def test_calendar_source_types_and_encodings(datatype, fragment):
    result = converted(duration_project(datatype), config={
        "calendar_duration_mode": "completed_months", "calendar_timezone": "UTC"})
    assert fragment in expression(result, "months_elapsed", "fields")


def test_default_interval_expansion_includes_calendar_only_with_explicit_policy():
    files = duration_project().copy()
    files["t.view.lkml"] = files["t.view.lkml"].replace("intervals: [month, quarter, year]", "")
    result = converted(files, config={"calendar_duration_mode": "completed_months"})
    names = {field["name"] for field in result.document["datasets"][0]["fields"]}
    assert names >= {unit + "s_elapsed" for unit in ("second", "minute", "hour", "day", "week", "month", "quarter", "year")}


@pytest.mark.parametrize("config", [
    {"unknown": 1}, {"version": True}, {"version": 2}, {"calendar_duration_mode": "looker"},
    {"calendar_duration_mode": []}, {"calendar_timezone": ""}, {"calendar_timezone": 1},
    {"calendar_timezone": "Bad/Zone"}, [],
])
def test_invalid_configuration_is_reported_not_ignored(config):
    result = analyze_lookml(duration_project(), config=config)
    assert not result.complete
    assert result.document is None
    assert any(d.code in ("invalid_configuration", "invalid_timezone") for d in result.diagnostics)


def test_configuration_isolation_and_explicit_timezone_precedence():
    def run(mode):
        return analyze_lookml(duration_project("timestamp"), query_timezone="UTC", database_timezone="UTC",
                              config={"calendar_duration_mode": mode, "query_timezone": "Asia/Kolkata",
                                      "database_timezone": "America/New_York"})
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, ["strict", "completed_months", "powerbi_boundaries"] * 3))
    for i, result in enumerate(results):
        assert result.complete == (i % 3 != 0)
        assert result.configuration["query_timezone"] == "UTC"
        assert result.configuration["database_timezone"] == "UTC"
        if result.complete:
            assert "'UTC'" in expression(result, "months_elapsed", "fields")


def test_cli_configuration_and_input_protection(tmp_path):
    source = tmp_path / "source.view.lkml"
    source.write_text(next(text for path, text in duration_project().items() if path.endswith(".view.lkml")))
    config = tmp_path / "conversion.toml"
    config.write_text('version = 1\ncalendar_duration_mode = "completed_months"\n')
    output = tmp_path / "output.yaml"
    args = ["import", "-i", str(source), "--config", str(config)]
    assert main([*args, "-o", str(output)]) == 0
    report = json.loads(output.with_name("output.yaml.report.json").read_text())
    assert report["configuration"]["calendar_duration_mode"] == "completed_months"
    original_config = config.read_text()
    assert main([*args, "-o", str(config)]) == 1
    assert main([*args, "-o", str(output), "--report", str(config)]) == 1
    assert config.read_text() == original_config
    original_output = output.read_text()
    config.write_text('calendar_duration_mode = "typo"')
    assert main([*args, "-o", str(output)]) == 1
    assert output.read_text() == original_output
    config.write_text('calendar_duration_mode = [')
    assert main([*args, "-o", str(output)]) == 1
    assert output.read_text() == original_output
    config.write_text('calendar_duration_mode = "strict"\ncalendar_duration_mode = "completed_months"')
    assert main([*args, "-o", str(output)]) == 1
    assert output.read_text() == original_output


def test_cli_timezone_flags_override_file_values(tmp_path):
    source = tmp_path / "source.view.lkml"
    source.write_text(next(text for path, text in duration_project("timestamp").items() if path.endswith(".view.lkml")))
    config = tmp_path / "conversion.toml"
    config.write_text('calendar_duration_mode = "powerbi_boundaries"\ndatabase_timezone = "Asia/Kolkata"')
    output = tmp_path / "output.yaml"
    assert main(["import", "-i", str(source), "-o", str(output), "--config", str(config),
                 "--database-timezone", "UTC"]) == 0
    report = json.loads(output.with_name("output.yaml.report.json").read_text())
    assert report["configuration"]["database_timezone"] == "UTC"
    assert "'UTC'" in output.read_text()
    assert "Asia/Kolkata" not in output.read_text()
