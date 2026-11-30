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

"""Plan paired queries and compare supplied raw results without live access."""

from decimal import Decimal, InvalidOperation
import copy
from fractions import Fraction
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .lookml_validation import (
    ValidationInputError, build_dataset_query, fingerprint, nonempty_string, object_keys, read_query, timestamp, versioned,
)


def load_json(path):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValidationInputError(f"Duplicate JSON key: {key!r}.")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValidationInputError(f"Nonfinite JSON number: {value}.")

    try:
        with open(path, encoding="utf-8-sig") as stream:
            return json.load(stream, parse_float=Decimal, parse_constant=invalid_constant, object_pairs_hook=pairs)
    except ValidationInputError:
        raise
    except ValueError as exc:
        raise ValidationInputError(f"Invalid JSON: {exc}") from exc


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValidationInputError(f"Expected a raw numeric value, got {type(value).__name__}.")
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", str(value)):
        raise ValidationInputError("Expected an unformatted, finite decimal value.")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValidationInputError("Invalid numeric value; formatted values are not accepted.") from exc
    if not result.is_finite() or abs(result.as_tuple().exponent) > 10000 or len(result.as_tuple().digits) > 10000:
        raise ValidationInputError("Numeric value is nonfinite or exceeds supported precision/exponent limits.")
    return Fraction(result)


def _scalar(value):
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, (int, float, Decimal)):
        return ("number", _number(value))
    raise ValidationInputError("Grain and exact-value results must be JSON scalars, not objects/arrays.")


def plan_parity(document, suite):
    versioned(suite, {"model_sha256", "snapshot_id", "query_timezone", "cases"},
              {"model_sha256", "snapshot_id", "query_timezone", "cases"})
    if suite["model_sha256"] != fingerprint(document):
        raise ValidationInputError("Parity suite fingerprint does not match the converted model.")
    nonempty_string(suite["snapshot_id"], "snapshot_id")
    try:
        ZoneInfo(suite["query_timezone"])
    except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
        raise ValidationInputError("Parity query_timezone must be an IANA timezone.") from exc
    if not isinstance(suite["cases"], list) or not suite["cases"]:
        raise ValidationInputError("Parity suite must contain at least one case.")
    plan = {"version": 1, "model_sha256": suite["model_sha256"], "snapshot_id": suite["snapshot_id"],
            "query_timezone": suite["query_timezone"], "execution": "not_performed", "cases": []}
    ids = set()
    for case in suite["cases"]:
        object_keys(case, {"id", "grain", "metrics", "looker_query", "target_sql", "target_query", "tags"},
                    {"id", "grain", "metrics", "looker_query"})
        if ("target_sql" in case) == ("target_query" in case):
            raise ValidationInputError("Specify exactly one of target_sql or target_query.")
        identifier = nonempty_string(case["id"], "Case id")
        if identifier in ids:
            raise ValidationInputError("Duplicate parity case id.")
        ids.add(identifier)
        if not isinstance(case["grain"], list) or not isinstance(case["metrics"], list):
            raise ValidationInputError("grain and metrics must be lists.")
        columns = {"source": [], "target": []}
        for mapping in case["grain"]:
            object_keys(mapping, {"source", "target", "type"}, {"source", "target"})
            if mapping.get("type", "exact") not in ("numeric", "exact"):
                raise ValidationInputError("Grain type must be numeric or exact.")
        for metric in case["metrics"]:
            object_keys(metric, {"source", "target", "type", "absolute_tolerance", "relative_tolerance"},
                        {"source", "target"})
            if metric.get("type", "numeric") not in ("numeric", "exact"):
                raise ValidationInputError("Metric type must be numeric or exact.")
            for key in ("absolute_tolerance", "relative_tolerance"):
                if not isinstance(metric.get(key, "0"), str):
                    raise ValidationInputError("Tolerances must be decimal strings to preserve precision.")
                tolerance = _number(metric.get(key, "0"))
                if tolerance < 0 or (metric.get("type") == "exact" and tolerance != 0):
                    raise ValidationInputError("Tolerances must be nonnegative and zero for exact metrics.")
        for mapping in [*case["grain"], *case["metrics"]]:
            for side in columns:
                columns[side].append(nonempty_string(mapping[side], f"{side} column"))
        if not columns["source"] or any(len(names) != len(set(names)) for names in columns.values()):
            raise ValidationInputError("Each compared output column must have one unique mapping.")
        query = case["looker_query"]
        object_keys(query, {"model", "view", "fields", "filters", "sorts", "limit", "query_timezone"},
                    {"model", "view", "fields", "query_timezone", "limit"})
        nonempty_string(query["model"], "Looker model")
        nonempty_string(query["view"], "Looker Explore")
        if (not isinstance(query["fields"], list) or any(not isinstance(f, str) for f in query["fields"])
                or set(query["fields"]) != set(columns["source"]) or len(query["fields"]) != len(columns["source"])):
            raise ValidationInputError("All Looker query fields must have exactly one comparison mapping.")
        if query["query_timezone"] != suite["query_timezone"]:
            raise ValidationInputError("Looker query timezone differs from suite timezone.")
        if "filters" in query and (not isinstance(query["filters"], dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in query["filters"].items())):
            raise ValidationInputError("Looker filters must map field names to expression strings.")
        if "sorts" in query and (not isinstance(query["sorts"], list) or any(not isinstance(v, str) for v in query["sorts"])):
            raise ValidationInputError("Looker sorts must be strings.")
        if "limit" in query and (not isinstance(query["limit"], str) or not (
                query["limit"] == "-1" or query["limit"].isdigit() and int(query["limit"]) > 0)):
            raise ValidationInputError("Looker limit must be '-1' or a positive integer string.")
        if "target_query" in case:
            target_query = case["target_query"]
            object_keys(target_query, {"dataset", "dimensions", "metrics"}, {"dataset", "dimensions", "metrics"})
            if query.get("filters") or query["limit"] != "-1":
                raise ValidationInputError("Automatic target queries require unfiltered, unlimited Looker queries.")
            target_sql = build_dataset_query(document, **target_query)
            if set(target_query["dimensions"]) != {g["target"] for g in case["grain"]} or set(
                    target_query["metrics"]) != {m["target"] for m in case["metrics"]}:
                raise ValidationInputError("Target query outputs must match the comparison grain and metrics.")
        else:
            target_sql = case["target_sql"]
        read_query(target_sql)
        tags = case.get("tags", [])
        if not isinstance(tags, list) or any(not isinstance(tag, str) or not tag for tag in tags):
            raise ValidationInputError("Coverage tags must be nonempty strings.")
        plan["cases"].append({
            "id": identifier, "looker_query": copy.deepcopy(query), "target_sql": target_sql,
            "target_origin": "compiled_from_ossie" if "target_query" in case else "supplied_sql_requires_review",
            "source_query_sha256": fingerprint(query), "target_query_sha256": fingerprint(target_sql),
            "expected_columns": columns, "tags": list(tags),
        })
    plan["suite_sha256"] = fingerprint(suite)
    return plan


def compare_results(document, suite, source, target):
    plan = plan_parity(document, suite)
    report = {"version": 1, "model_sha256": plan["model_sha256"], "suite_sha256": plan["suite_sha256"],
              "snapshot_id": plan["snapshot_id"], "query_timezone": plan["query_timezone"],
              "passed": False, "production_ready": False, "live_execution": "not_performed",
              "evidence_origin": "caller_supplied", "issues": [], "cases": [],
              "coverage_tags": sorted({tag for case in plan["cases"] for tag in case["tags"]})}
    ids = {case["id"] for case in plan["cases"]}
    valid = {}
    for side, snapshot in (("source", source), ("target", target)):
        versioned(snapshot, {"model_sha256", "suite_sha256", "snapshot_id", "query_timezone", "results"},
                  {"model_sha256", "suite_sha256", "snapshot_id", "query_timezone", "results"})
        if any(snapshot[key] != report[key] for key in ("model_sha256", "suite_sha256", "snapshot_id", "query_timezone")):
            report["issues"].append({"code": "context_mismatch", "side": side})
            continue
        if not isinstance(snapshot["results"], dict) or set(snapshot["results"]) != ids:
            report["issues"].append({"code": "case_set_mismatch", "side": side})
            continue
        valid[side] = snapshot["results"]
    if len(valid) != 2:
        return report
    for case, planned in zip(suite["cases"], plan["cases"]):
        outcome = {"id": case["id"], "passed": False, "issues": [], "missing_rows": 0,
                   "extra_rows": 0, "value_mismatches": 0, "target_origin": planned["target_origin"],
                   "source_query_sha256": planned["source_query_sha256"],
                   "target_query_sha256": planned["target_query_sha256"]}
        report["cases"].append(outcome)
        indexed = {}
        for side in ("source", "target"):
            batch = valid[side][case["id"]]
            object_keys(batch, {"query_sha256", "complete", "executed_at", "columns", "rows"},
                        {"query_sha256", "complete", "executed_at", "columns", "rows"})
            timestamp(batch["executed_at"])
            outcome[f"{side}_executed_at"] = batch["executed_at"]
            if batch["complete"] is not True or batch["query_sha256"] != planned[f"{side}_query_sha256"]:
                outcome["issues"].append({"code": "incomplete_or_wrong_query", "side": side})
                continue
            expected = planned["expected_columns"][side]
            if (not isinstance(batch["columns"], list) or any(not isinstance(c, str) for c in batch["columns"])
                    or set(batch["columns"]) != set(expected) or len(batch["columns"]) != len(expected)):
                outcome["issues"].append({"code": "column_mismatch", "side": side})
                continue
            if not isinstance(batch["rows"], list):
                raise ValidationInputError("Result rows must be a list.")
            rows, duplicates = {}, 0
            for row in batch["rows"]:
                object_keys(row, expected, expected)
                key = tuple(("number", _number(row[mapping[side]]))
                            if mapping.get("type") == "numeric" and row[mapping[side]] is not None
                            else _scalar(row[mapping[side]]) for mapping in case["grain"])
                if key in rows:
                    duplicates += 1
                rows[key] = row
            if duplicates:
                outcome["issues"].append({"code": "duplicate_grain", "side": side, "count": duplicates})
            if not case["grain"] and len(batch["rows"]) != 1:
                outcome["issues"].append({"code": "aggregate_row_count", "side": side})
            indexed[side] = rows
            outcome[f"{side}_rows"] = len(batch["rows"])
        if len(indexed) != 2:
            continue
        left, right = indexed["source"], indexed["target"]
        outcome["missing_rows"] = len(left.keys() - right.keys())
        outcome["extra_rows"] = len(right.keys() - left.keys())
        metrics = [(metric, _number(metric.get("absolute_tolerance", "0")),
                    _number(metric.get("relative_tolerance", "0"))) for metric in case["metrics"]]
        for key in left.keys() & right.keys():
            for metric, absolute, relative in metrics:
                a, b = left[key][metric["source"]], right[key][metric["target"]]
                if a is None or b is None:
                    matches = a is None and b is None
                elif metric.get("type", "numeric") == "exact":
                    matches = _scalar(a) == _scalar(b)
                else:
                    a, b = _number(a), _number(b)
                    matches = abs(a - b) <= max(absolute, relative * max(abs(a), abs(b)))
                if not matches:
                    outcome["value_mismatches"] += 1
        outcome["passed"] = not (outcome["issues"] or outcome["missing_rows"] or
                                  outcome["extra_rows"] or outcome["value_mismatches"])
    report["passed"] = not report["issues"] and all(case["passed"] for case in report["cases"])
    return report
