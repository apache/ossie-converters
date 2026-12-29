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

"""Extract simple SQL aggregates from Metabase pMBQL / native queries.

v1 understands the basic Metabase aggregations documented in
https://www.metabase.com/docs/latest/questions/query-builder/expressions-list
(Count, Sum, Average, Min, Max, Distinct, StandardDeviation, Variance) when
they appear as a single-stage MBQL aggregation with no filters/joins/breakouts.

Conditional aggregates (CountIf, SumIf, DistinctIf), Median, Percentile,
CumulativeCount/Sum, Share, and multi-stage queries are not mapped — MBQL is
never rewritten into OSSIE_SQL_2026.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ._common import field_ref_parts, table_ref_parts

# Ops we refuse with an explicit reason (Metabase docs name these aggregations).
_REFUSED_OPS = {
    "count-where": "CountIf / count-where is not mapped in v1",
    "sum-where": "SumIf / sum-where is not mapped in v1",
    "distinct-where": "DistinctIf / distinct-where is not mapped in v1",
    "share": "Share is not mapped in v1",
    "cum-count": "CumulativeCount is not mapped in v1",
    "cum-sum": "CumulativeSum is not mapped in v1",
    "median": "Median is not mapped in v1",
    "percentile": "Percentile is not mapped in v1",
}


@dataclass(frozen=True)
class SimpleAggregate:
    """A SQL aggregate this converter can emit."""

    sql: str
    source_table: tuple[str | None, str | None, str | None] | None = None
    field_name: str | None = None
    op: str | None = None


@dataclass(frozen=True)
class AggregateFailure:
    reason: str


def _field_name_from_ref(node: Any) -> str | None:
    """Parse a pMBQL field clause: ["field", opts?, id] or ["field", id, opts]."""
    if not isinstance(node, list) or not node or node[0] != "field":
        return None
    for part in node[1:]:
        if isinstance(part, list) and len(part) >= 4:
            *_db_schema_table, field = field_ref_parts(part)
            return field
        if isinstance(part, str) and not part.startswith("type/"):
            return part
    return None


def _first_field_in_clause(clause: list[Any]) -> str | None:
    for part in clause[1:]:
        if isinstance(part, list) and part and part[0] == "field":
            return _field_name_from_ref(part)
    return None


def _aggregation_to_sql(
    clause: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (sql, op, field_name, refuse_reason)."""
    if not isinstance(clause, list) or not clause:
        return None, None, None, "empty aggregation clause"
    op = clause[0]
    if not isinstance(op, str):
        return None, None, None, "aggregation op is not a string"
    op_l = op.lower().replace("_", "-")

    if op_l in _REFUSED_OPS:
        return None, None, None, _REFUSED_OPS[op_l]

    if op_l == "count":
        field_name = _first_field_in_clause(clause)
        if field_name:
            return f"COUNT({field_name})", "count", field_name, None
        return "COUNT(*)", "count", None, None

    if op_l == "distinct":
        field_name = _first_field_in_clause(clause)
        if not field_name:
            return None, None, None, "distinct aggregation missing field"
        return f"COUNT(DISTINCT {field_name})", "distinct", field_name, None

    if op_l in {"sum", "avg", "min", "max", "stddev", "standarddeviation", "var", "variance"}:
        field_name = _first_field_in_clause(clause)
        if not field_name:
            return None, None, None, f"{op_l} aggregation missing field"
        fn = {
            "sum": "SUM",
            "avg": "AVG",
            "min": "MIN",
            "max": "MAX",
            "stddev": "STDDEV",
            "standarddeviation": "STDDEV",
            "var": "VARIANCE",
            "variance": "VARIANCE",
        }[op_l]
        norm = {
            "standarddeviation": "stddev",
            "variance": "var",
        }.get(op_l, op_l)
        return f"{fn}({field_name})", norm, field_name, None

    return None, None, None, f"aggregation op {op!r} is not mapped in v1"


def _source_table_from_stage(
    stage: dict[str, Any],
) -> tuple[str | None, str | None, str | None] | None:
    source = stage.get("source-table")
    if source is None:
        return None
    return table_ref_parts(source)


def extract_simple_aggregate_from_mbql(
    query: dict[str, Any],
) -> SimpleAggregate | AggregateFailure:
    """Pull one simple aggregate from a single-stage MBQL query."""
    if not isinstance(query, dict):
        return AggregateFailure("query is not a mapping")

    if query.get("type") == "native":
        return AggregateFailure("native query; use extract_native_sql")

    lib_type = query.get("lib/type")
    if lib_type and lib_type not in {"mbql/query", "mbql"}:
        return AggregateFailure(f"unsupported query lib/type {lib_type!r}")

    stages = query.get("stages")
    if not isinstance(stages, list) or len(stages) != 1:
        return AggregateFailure("only a single MBQL stage is supported in v1")

    stage = stages[0]
    if not isinstance(stage, dict):
        return AggregateFailure("MBQL stage is not a mapping")

    stage_type = stage.get("lib/type")
    if stage_type == "mbql.stage/native":
        return AggregateFailure("native stage; use extract_native_sql")

    for banned in ("filters", "breakout", "joins", "expressions", "order-by"):
        if stage.get(banned):
            return AggregateFailure(f"stage has {banned}; not mapped in v1")

    aggregations = stage.get("aggregation")
    if not isinstance(aggregations, list) or len(aggregations) != 1:
        return AggregateFailure("exactly one aggregation clause is required")

    sql, op, field_name, refuse = _aggregation_to_sql(aggregations[0])
    if refuse or not sql:
        return AggregateFailure(refuse or f"aggregation clause not mapped: {aggregations[0]!r}")

    return SimpleAggregate(
        sql=sql,
        source_table=_source_table_from_stage(stage),
        field_name=field_name,
        op=op,
    )


def extract_native_sql(query: dict[str, Any]) -> str | AggregateFailure:
    """Return native SQL text when the query is a plain native query.

    Supports:
    - legacy ``{type: native, native: {query: ...}}``
    - pMBQL ``stages: [{lib/type: mbql.stage/native, native: ...}]``
    - ``native: {query: ...}`` alongside ``lib/type: mbql/query``
    """
    if not isinstance(query, dict):
        return AggregateFailure("query is not a mapping")

    def _check_sql(sql: str) -> str | AggregateFailure:
        text = sql.strip()
        if not text:
            return AggregateFailure("empty native SQL")
        if "{{" in text or "}}" in text:
            return AggregateFailure("native SQL has template tags; not mapped in v1")
        return text

    stages = query.get("stages")
    if isinstance(stages, list) and len(stages) == 1 and isinstance(stages[0], dict):
        stage = stages[0]
        if stage.get("lib/type") == "mbql.stage/native":
            native = stage.get("native")
            if isinstance(native, str):
                return _check_sql(native)
            if isinstance(native, dict) and isinstance(native.get("query"), str):
                return _check_sql(native["query"])

    native = query.get("native")
    if isinstance(native, dict) and isinstance(native.get("query"), str):
        return _check_sql(native["query"])
    if isinstance(native, str):
        return _check_sql(native)

    if query.get("type") == "native" and isinstance(query.get("native"), str):
        return _check_sql(query["native"])

    return AggregateFailure("not a native SQL query")
