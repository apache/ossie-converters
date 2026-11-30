i need # Licensed to the Apache Software Foundation (ASF) under one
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

"""Offline source assessment and read-only BigQuery probe planning.

This module never connects to Looker or a warehouse. Evidence is supplied by the
caller and is not an attestation of live execution or current production state.
"""

from datetime import datetime
from hashlib import sha256
import json
import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify
from sqlglot.schema import MappingSchema

from . import _lookml_import as core
from .ossie_to_lookml import OssieConversionError


class ValidationInputError(OssieConversionError):
    pass


def fingerprint(value):
    try:
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValidationInputError("Fingerprint input must contain finite JSON values.") from exc
    return sha256(text.encode("utf-8")).hexdigest()


def object_keys(value, allowed, required=()):
    if not isinstance(value, dict):
        raise ValidationInputError("Expected a JSON object.")
    if set(value) - set(allowed) or set(required) - set(value):
        raise ValidationInputError(f"Expected keys {sorted(allowed)}; required {sorted(required)}.")


def versioned(value, allowed, required=()):
    object_keys(value, {"version", *allowed}, {"version", *required})
    if type(value["version"]) is not int or value["version"] != 1:
        raise ValidationInputError("Expected version 1.")


def timestamp(value):
    if not isinstance(value, str):
        raise ValidationInputError("Evidence timestamps must be ISO strings with timezone offsets.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationInputError(f"Invalid evidence timestamp: {value!r}") from exc
    if parsed.utcoffset() is None:
        raise ValidationInputError("Evidence timestamps must include a timezone.")


def nonempty_string(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValidationInputError(f"{label} must be a nonempty string.")
    return value


def read_query(sql):
    nonempty_string(sql, "SQL")
    try:
        trees = sqlglot.parse(sql, read="bigquery")
    except sqlglot.errors.SqlglotError as exc:
        raise ValidationInputError(str(exc)) from exc
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        raise ValidationInputError("Expected exactly one SELECT query, not a script or mutation.")
    if trees[0].find(exp.Into, exp.DDL, exp.DML, exp.Command) is not None:
        raise ValidationInputError("Query contains a mutation or command.")
    return trees[0]


def _expression(field, *, metric=False):
    expression = field.get("expression")
    if not isinstance(expression, dict) or not isinstance(expression.get("dialects"), list):
        raise ValidationInputError("Expected a dialect-tagged expression.")
    for dialect in expression["dialects"]:
        if isinstance(dialect, dict) and dialect.get("dialect") == "BIGQUERY":
            text = nonempty_string(dialect.get("expression"), "BigQuery expression")
            trees = sqlglot.parse(text, read="bigquery")
            if len(trees) != 1 or trees[0] is None or trees[0].find(
                    exp.Query, exp.DDL, exp.DML, exp.Command, exp.Window) is not None:
                raise ValidationInputError("Expected one scalar/aggregate expression, without query-dependent behavior.")
            if not metric and trees[0].find(exp.AggFunc) is not None:
                raise ValidationInputError("Source fields must be row-level expressions.")
            return text
    raise ValidationInputError(f"Field {field.get('name')!r} has no executable BigQuery expression.")


def _source_field(field):
    tree = exp.Paren(this=sqlglot.parse_one(_expression(field), read="bigquery"))
    for column in list(tree.find_all(exp.Column)):
        column.replace(sqlglot.parse_one(f"_input.{column.sql('bigquery')}", read="bigquery"))
    return tree.this.copy()


_TYPES = {
    "INTEGER": "INT64", "INT64": "INT64", "FLOAT": "FLOAT64", "FLOAT64": "FLOAT64",
    "NUMERIC": "NUMERIC", "BIGNUMERIC": "BIGNUMERIC", "BOOLEAN": "BOOL", "BOOL": "BOOL",
    "STRING": "STRING", "BYTES": "BYTES", "DATE": "DATE", "DATETIME": "DATETIME",
    "TIMESTAMP": "TIMESTAMP", "TIME": "TIME", "GEOGRAPHY": "GEOGRAPHY", "JSON": "JSON",
}
_COMPATIBLE = {
    "Integer": {"BIGINT", "INT", "SMALLINT", "TINYINT"},
    "Decimal": {"DECIMAL", "BIGDECIMAL", "BIGINT", "INT", "SMALLINT", "TINYINT"},
    "Float": {"FLOAT", "DOUBLE", "BIGINT", "INT", "SMALLINT", "TINYINT"},
    "String": {"TEXT", "VARCHAR", "CHAR"}, "Boolean": {"BOOLEAN"},
    "Date": {"DATE"}, "DateTime": {"DATETIME", "TIMESTAMP"},
    "DateTimeTz": {"TIMESTAMPTZ", "TIMESTAMPLTZ"}, "Time": {"TIME"},
    "Opaque": {"GEOGRAPHY", "JSON", "BINARY", "VARBINARY", "STRUCT", "ARRAY"},
}


def _columns(columns):
    if not isinstance(columns, list) or not columns:
        raise ValidationInputError("Schema columns must be a nonempty list.")
    result = {}
    seen = set()
    for column in columns:
        object_keys(column, {"name", "type", "mode", "fields", "description"}, {"name", "type"})
        name = nonempty_string(column["name"], "Column name")
        if name.casefold() in seen:
            raise ValidationInputError(f"Duplicate schema column {name!r}.")
        seen.add(name.casefold())
        kind = column["type"]
        if kind in ("RECORD", "STRUCT"):
            nested = _columns(column.get("fields"))
            kind = "STRUCT<" + ", ".join(
                f"{exp.to_identifier(key, quoted=True).sql('bigquery')} {value}" for key, value in nested.items()) + ">"
        elif isinstance(kind, str) and kind in _TYPES:
            if "fields" in column:
                raise ValidationInputError("Only STRUCT/RECORD columns can declare nested fields.")
            kind = _TYPES[kind]
        else:
            raise ValidationInputError(f"Unsupported BigQuery source type: {kind!r}.")
        mode = column.get("mode", "NULLABLE")
        if mode not in ("NULLABLE", "REQUIRED", "REPEATED"):
            raise ValidationInputError(f"Invalid column mode: {mode!r}.")
        result[name] = f"ARRAY<{kind}>" if mode == "REPEATED" else kind
    return result


def _projection(dataset, names):
    fields = {field["name"]: field for field in dataset.get("fields", [])}
    if not names or any(name not in fields for name in names):
        raise ValidationInputError(f"Key in dataset {dataset['name']!r} refers to missing fields.")
    return exp.select(*(
        _source_field(fields[name]).as_(f"_k{i}")
        for i, name in enumerate(names)
    )).from_(core._source_relation(dataset["source"], "_input")).sql("bigquery")


def _key_probe(dataset, names):
    projection = _projection(dataset, names)
    keys = ", ".join(f"_k{i}" for i in range(len(names)))
    nulls = " OR ".join(f"_k{i} IS NULL" for i in range(len(names)))
    return (
        f"WITH _rows AS ({projection}) SELECT COUNT(*) AS row_count, "
        f"COUNTIF({nulls}) AS null_key_rows, "
        f"(SELECT COUNT(*) FROM (SELECT {keys} FROM _rows WHERE NOT ({nulls}) "
        f"GROUP BY {keys} HAVING COUNT(*) > 1)) AS duplicate_key_groups FROM _rows"
    )


def _foreign_probe(left, right, left_names, right_names):
    if len(left_names) != len(right_names) or not left_names:
        raise ValidationInputError("Relationship key lengths must match and be nonempty.")
    nulls = " OR ".join(f"_left._k{i} IS NULL" for i in range(len(left_names)))
    condition = " AND ".join(f"_left._k{i} = _right._k{i}" for i in range(len(left_names)))
    return (
        f"WITH _left AS ({_projection(left, left_names)}), "
        f"_right AS (SELECT DISTINCT *, TRUE AS _matched FROM ({_projection(right, right_names)})) "
        f"SELECT COUNT(*) AS row_count, COUNTIF({nulls}) AS null_foreign_key_rows, "
        f"COUNTIF(NOT ({nulls}) AND _right._matched IS NULL) AS orphan_rows "
        f"FROM _left LEFT JOIN _right ON {condition}"
    )


def assess_model(document, schema=None, evidence=None):
    """Assess converted output against exact-source schemas and supplied scans."""
    if not isinstance(document, dict) or not isinstance(document.get("datasets"), list) or not document["datasets"]:
        raise ValidationInputError("Expected a nonempty converted Ossie model.")
    for ds in document["datasets"]:
        if not isinstance(ds, dict) or not isinstance(ds.get("name"), str) or not isinstance(ds.get("source"), str):
            raise ValidationInputError("Each dataset requires string name and source.")
        if not isinstance(ds.get("fields", []), list) or not isinstance(ds.get("primary_key", []), list):
            raise ValidationInputError("Dataset fields and primary_key must be lists.")
        for field in ds.get("fields", []):
            if not isinstance(field, dict) or not isinstance(field.get("name"), str):
                raise ValidationInputError("Each field requires a name.")
            if field.get("datatype") is not None and not isinstance(field["datatype"], str):
                raise ValidationInputError("Field datatype must be a string when supplied.")
        names = [field["name"] for field in ds.get("fields", [])]
        if len(set(name.casefold() for name in names)) != len(names) or any(
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) for name in [ds["name"], *names]):
            raise ValidationInputError("Dataset/field names must be distinct SQL identifiers.")
        if any(not isinstance(key, str) for key in ds.get("primary_key", [])):
            raise ValidationInputError("Key names must be strings.")
    datasets = {ds["name"]: ds for ds in document["datasets"]}
    if len(datasets) != len(document["datasets"]):
        raise ValidationInputError("Duplicate dataset names.")
    report = {"version": 1, "model_sha256": fingerprint(document), "passed": False,
              "live_execution": "not_performed", "production_ready": False,
              "evidence_origin": "caller_supplied", "type_validation": "static_inference",
              "issues": [], "fields": [], "metrics": [], "probes": [],
              "source_contracts": {name: {"source_sha256": fingerprint(ds["source"])}
                                   for name, ds in datasets.items()}}

    def issue(code, scope, message):
        report["issues"].append({"code": code, "scope": scope, "message": message})

    inferred_fields, field_schemas = {}, {}
    for extension in document.get("custom_extensions", []):
        if extension.get("vendor_name") == "LOOKML":
            metadata = json.loads(extension["data"])
            if metadata.get("conversion_report", {}).get("complete") is False:
                issue("incomplete_conversion", "model", "The model was emitted with blocking conversion gaps.")
    snapshot_id = None
    schemas = {}
    if schema is not None:
        versioned(schema, {"snapshot_id", "datasets"}, {"snapshot_id", "datasets"})
        snapshot_id = nonempty_string(schema["snapshot_id"], "snapshot_id")
        if not isinstance(schema["datasets"], dict):
            raise ValidationInputError("Schema datasets must be an object.")
        schemas = schema["datasets"]
        if set(schemas) - set(datasets):
            raise ValidationInputError("Schema contains unknown dataset names.")
    for name, ds in datasets.items():
        snapshot = schemas.get(name)
        if snapshot is None:
            issue("schema_missing", name, "No schema snapshot for this exact dataset source.")
            continue
        object_keys(snapshot, {"source_sha256", "captured_at", "columns"}, {"source_sha256", "captured_at", "columns"})
        timestamp(snapshot["captured_at"])
        report["source_contracts"][name]["schema_captured_at"] = snapshot["captured_at"]
        if snapshot["source_sha256"] != fingerprint(ds["source"]):
            issue("schema_source_mismatch", name, "Schema snapshot belongs to a different source expression.")
            continue
        columns = _columns(snapshot["columns"])
        typing_schema = MappingSchema({"_input": columns}, dialect="bigquery")
        field_schemas[name] = {}
        for field in ds.get("fields", []):
            scope = f"{name}.{field['name']}"
            try:
                tree = _source_field(field)
                query = exp.select(tree.as_("_value")).from_("_input")
                query = qualify(query, dialect="bigquery", schema=typing_schema)
                annotate_types(query, dialect="bigquery", schema=typing_schema)
                inferred = query.selects[0].type
                actual = inferred.this.value if inferred is not None else "UNKNOWN"
                inferred_fields[(name, field["name"])] = actual
                field_schemas[name][field["name"]] = inferred.sql("bigquery") if inferred else "UNKNOWN"
                report["fields"].append({"field": scope, "declared": field.get("datatype"),
                                         "inferred": inferred.sql("bigquery") if inferred else "UNKNOWN"})
                if actual == "UNKNOWN":
                    issue("type_unverified", scope, "Expression type is unknown; warehouse dry-run needed.")
                elif field.get("datatype") is not None and actual not in _COMPATIBLE.get(field["datatype"], set()):
                    issue("type_mismatch", scope, f"Declared {field['datatype']}; inferred {actual}.")
            except (sqlglot.errors.SqlglotError, ValidationInputError) as exc:
                issue("source_expression_invalid", scope, str(exc))

    metric_schema = MappingSchema(field_schemas, dialect="bigquery") if field_schemas else None
    metric_scopes = [(None, metric) for metric in document.get("metrics", [])]
    metric_scopes.extend((name, metric) for name, ds in datasets.items() for metric in ds.get("metrics", []))
    for home, metric in metric_scopes:
        scope = f"{home + '.' if home else ''}{metric['name']}"
        try:
            tree = sqlglot.parse_one(_expression(metric, metric=True), read="bigquery")
            sources = ({home} if home else {column.table for column in tree.find_all(exp.Column) if column.table})
            sources = sorted(sources or {next(iter(datasets))})
            if metric_schema is None or any(source not in field_schemas for source in sources):
                raise ValidationInputError("Source schemas are incomplete for this metric.")
            query = exp.select(tree.as_("_value")).from_(sources[0])
            for source in sources[1:]:
                query = query.join(source, join_type="CROSS")
            # Joins here supply type namespaces only; this is never an execution plan.
            query = qualify(query, dialect="bigquery", schema=metric_schema)
            annotate_types(query, dialect="bigquery", schema=metric_schema)
            inferred = query.selects[0].type
            actual = inferred.this.value if inferred is not None else "UNKNOWN"
            report["metrics"].append({"metric": scope, "declared": metric.get("datatype"),
                                      "inferred": inferred.sql("bigquery") if inferred else "UNKNOWN"})
            if actual == "UNKNOWN":
                issue("metric_type_unverified", scope, "Metric type requires warehouse/consumer validation.")
            elif metric.get("datatype") is not None and actual not in _COMPATIBLE.get(metric["datatype"], set()):
                issue("metric_type_mismatch", scope, f"Declared {metric['datatype']}; inferred {actual}.")
        except (sqlglot.errors.SqlglotError, ValidationInputError) as exc:
            issue("metric_type_unverified", scope, str(exc))

    def probe(identifier, sql, checks):
        read_query(sql)
        report["probes"].append({"id": identifier, "sql": sql, "sql_sha256": fingerprint(sql),
                                 "checks": checks, "execution": "not_performed"})

    def key_types(dataset, names):
        for name in names:
            actual = inferred_fields.get((dataset, name))
            if actual in {"FLOAT", "DOUBLE", "GEOGRAPHY", "JSON", "ARRAY", "STRUCT"}:
                issue("unsupported_key_type", f"{dataset}.{name}",
                      f"{actual} keys require explicit, stable scalar normalization.")

    for name, ds in datasets.items():
        try:
            relation = core._source_relation(ds["source"], "_input")
            report["source_contracts"][name]["schema_sql"] = exp.select("*").from_(
                relation.copy()).limit(0).sql("bigquery")
            if ds.get("primary_key"):
                key_types(name, ds["primary_key"])
                probe(f"primary_key:{name}", _key_probe(ds, ds["primary_key"]),
                      ["null_key_rows", "duplicate_key_groups"])
            # A warehouse dry-run of this projection verifies expressions against real source types.
            expressions = [_source_field(field).as_(field["name"])
                           for field in ds.get("fields", [])]
            projection = exp.select(*(expressions or [exp.Literal.number(1).as_("_row")]))
            projection = projection.from_(relation).limit(0)
            report["source_contracts"][name]["dry_run_sql"] = projection.sql("bigquery")
        except (sqlglot.errors.SqlglotError, core._Unsupported, ValidationInputError) as exc:
            issue("probe_unavailable", name, str(exc))
    if not isinstance(document.get("relationships", []), list):
        raise ValidationInputError("Relationships must be a list.")
    for rel in document.get("relationships", []):
        if not isinstance(rel, dict) or any(key not in rel for key in ("name", "from", "to", "from_columns", "to_columns")):
            raise ValidationInputError("Relationship must declare endpoints and key columns.")
        for key in ("from_columns", "to_columns"):
            if not isinstance(rel[key], list) or any(not isinstance(column, str) for column in rel[key]):
                raise ValidationInputError("Relationship key columns must be lists of names.")
        name = rel["name"]
        try:
            if rel["from"] not in datasets or rel["to"] not in datasets:
                raise ValidationInputError("Relationship references a missing dataset.")
            left, right = datasets[rel["from"]], datasets[rel["to"]]
            key_types(rel["from"], rel["from_columns"])
            key_types(rel["to"], rel["to_columns"])
            for a, b in zip(rel["from_columns"], rel["to_columns"]):
                types = {inferred_fields.get((rel["from"], a)), inferred_fields.get((rel["to"], b))}
                numeric = _COMPATIBLE["Decimal"] | _COMPATIBLE["Float"]
                if None not in types and len(types) > 1 and not types <= numeric:
                    issue("relationship_type_mismatch", name, f"Join key types differ for {a} and {b}.")
            probe(f"relationship_key:{name}", _key_probe(right, rel["to_columns"]),
                  ["null_key_rows", "duplicate_key_groups"])
            probe(f"foreign_key:{name}", _foreign_probe(left, right, rel["from_columns"], rel["to_columns"]),
                  ["orphan_rows"])
        except (sqlglot.errors.SqlglotError, core._Unsupported, ValidationInputError) as exc:
            issue("probe_unavailable", name, str(exc))

    observed = {}
    if evidence is not None:
        versioned(evidence, {"model_sha256", "snapshot_id", "checks"},
                  {"model_sha256", "snapshot_id", "checks"})
        if evidence["model_sha256"] != report["model_sha256"] or evidence["snapshot_id"] != snapshot_id:
            issue("evidence_context_mismatch", "model", "Evidence must match this model and schema snapshot.")
        elif not isinstance(evidence["checks"], dict):
            raise ValidationInputError("Evidence checks must be an object.")
        else:
            observed = evidence["checks"]
        if set(observed) - {p["id"] for p in report["probes"]}:
            raise ValidationInputError("Evidence contains unknown probe IDs.")
    for item in report["probes"]:
        supplied = observed.get(item["id"])
        if supplied is None:
            issue("key_evidence_missing", item["id"], "Full-scan evidence has not been supplied; SQL was only planned.")
            continue
        object_keys(supplied, {"sql_sha256", "executed_at", "complete", "statistics"},
                    {"sql_sha256", "executed_at", "complete", "statistics"})
        timestamp(supplied["executed_at"])
        if supplied["sql_sha256"] != item["sql_sha256"] or supplied["complete"] is not True:
            issue("key_evidence_invalid", item["id"], "Wrong query fingerprint or incomplete scan.")
            continue
        stats = supplied["statistics"]
        expected = ({"row_count", "null_foreign_key_rows", "orphan_rows"}
                    if item["checks"] == ["orphan_rows"] else {"row_count", "null_key_rows", "duplicate_key_groups"})
        object_keys(stats, expected, expected)
        if any(type(value) is not int or value < 0 for value in stats.values()):
            raise ValidationInputError("Probe statistics must be nonnegative integers.")
        nulls = stats.get("null_key_rows", stats.get("null_foreign_key_rows", 0))
        if (nulls > stats["row_count"] or stats.get("orphan_rows", 0) > stats["row_count"] - nulls
                or stats.get("duplicate_key_groups", 0) * 2 > stats["row_count"] - nulls):
            raise ValidationInputError("Probe statistics are internally inconsistent.")
        item["evidence_status"] = "supplied_full_scan"
        item["evidence_executed_at"] = supplied["executed_at"]
        item["statistics"] = dict(stats)
        if stats["row_count"] == 0:
            issue("empty_key_evidence", item["id"], "An empty scan does not establish key behavior on populated data.")
        for check in item["checks"]:
            if stats[check]:
                issue("key_violation", item["id"], f"{check} = {stats[check]}.")
    report["snapshot_id"] = snapshot_id
    report["passed"] = not report["issues"]
    return report


def build_dataset_query(document, dataset, dimensions, metrics):
    """Compile a bounded, single-dataset aggregate query from converted expressions."""
    datasets = {ds["name"]: ds for ds in document.get("datasets", [])}
    if dataset not in datasets:
        raise ValidationInputError("Unknown target dataset.")
    if (not isinstance(dimensions, list) or not isinstance(metrics, list) or
            any(not isinstance(name, str) for name in [*dimensions, *metrics])):
        raise ValidationInputError("Target dimensions and metrics must be lists of names.")
    names = [*dimensions, *metrics]
    if not names or len(set(names)) != len(names):
        raise ValidationInputError("Target output names must be nonempty and unique.")
    ds = datasets[dataset]
    fields = {f["name"]: f for f in ds.get("fields", [])}
    candidates = [*ds.get("metrics", []), *document.get("metrics", [])]
    selected = []
    for name in dimensions:
        if name not in fields:
            raise ValidationInputError(f"Unknown target dimension {name!r}.")
        selected.append(_source_field(fields[name]).as_(name))
    for name in metrics:
        matches = [metric for metric in candidates if metric["name"] == name]
        if len(matches) != 1:
            raise ValidationInputError(f"Missing or ambiguous target metric {name!r}.")
        tree = sqlglot.parse_one(_expression(matches[0], metric=True), read="bigquery")
        if tree.find(exp.Query, exp.Window) is not None:
            raise ValidationInputError("Target compiler does not implement query-dependent metrics.")

        def expand(node):
            if isinstance(node, exp.Column):
                if (node.table and node.table != dataset) or node.name not in fields:
                    raise ValidationInputError("Cross-dataset metric requires a separately reviewed target query.")
                return exp.Paren(this=_source_field(fields[node.name]))
            return node
        selected.append(tree.transform(expand).as_(name))
    query = exp.select(*selected).from_(core._source_relation(ds["source"], "_input"))
    if dimensions:
        query = query.group_by(*(exp.Literal.number(i + 1) for i in range(len(dimensions))))
    elif query.find(exp.AggFunc) is None:
        raise ValidationInputError("Ungrouped target queries require an aggregate.")
    sql = query.sql("bigquery", unsupported_level=sqlglot.ErrorLevel.RAISE)
    read_query(sql)
    return sql
