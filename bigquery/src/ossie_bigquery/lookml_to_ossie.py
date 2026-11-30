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

"""Strict, offline LookML (BigQuery Standard SQL) import.

Conversion success describes the declared model, not warehouse execution or
Looker query parity. Unsupported behavior is blocking by default.
"""

from __future__ import annotations

import copy
import json
import re
import warnings
from collections.abc import Mapping
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import lkml
import sqlglot
import yaml
from sqlglot import exp

from . import _lookml_import as core
from ._lookml_config import ConfigurationError, load_lookml_config, resolve_config
from .ossie_to_lookml import OssieConversionError


@dataclass(frozen=True)
class Diagnostic:
    code: str
    severity: str
    scope: str
    message: str


@dataclass
class ConversionResult:
    document: dict[str, Any] | None
    diagnostics: list[Diagnostic] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)
    configuration: dict[str, Any] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.document is not None and not any(d.severity == "error" for d in self.diagnostics)

    def report(self) -> dict[str, Any]:
        by_kind = {}
        for entry in self.entries:
            counts = by_kind.setdefault(entry["kind"], Counter())
            counts[entry["status"]] += 1
        return {
            "report_version": 1,
            "spec_version": core.SUPPORTED_VERSION,
            "source_dialect": "BIGQUERY",
            "configuration": copy.deepcopy(self.configuration),
            "complete": self.complete,
            "output_available": self.document is not None,
            "entries": copy.deepcopy(self.entries),
            "diagnostics": [asdict(d) for d in self.diagnostics],
            "summary": {
                "scoped_objects": len(self.entries),
                "by_kind": {kind: dict(sorted(counts.items())) for kind, counts in sorted(by_kind.items())},
                "diagnostics_by_code": dict(sorted(Counter(d.code for d in self.diagnostics).items())),
            },
        }

    def to_yaml(self, *, allow_partial: bool = False) -> str:
        if self.document is None or (not self.complete and not allow_partial):
            raise LookMLConversionError(self)
        return yaml.safe_dump(self.document, sort_keys=False, allow_unicode=True)


class LookMLConversionError(OssieConversionError):
    def __init__(self, result: ConversionResult):
        self.result = result
        errors = [d for d in result.diagnostics if d.severity == "error"]
        detail = "; ".join(f"{d.scope}: {d.message}" for d in errors[:3])
        super().__init__(f"LookML conversion blocked by {len(errors)} issue(s). {detail}")


_PRESENTATION = {
    "label", "description", "hidden", "view_label", "group_label", "group_item_label",
    "value_format", "value_format_name", "html", "links", "link", "drill_fields",
    "tags", "suggestions", "suggestable", "suggest_dimension", "suggest_explore",
    "suggest_persist_for", "full_suggestions", "bypass_suggest_restrictions",
    "description", "label_short", "order_by_field", "map_layer_name", "allow_fill",
}
_KEYS = {
    "view": {"name", "sql_table_name", "derived_table", "dimensions", "dimension_groups",
             "measures", "sets", "extends", "extends__all", "extension"},
    "dimension": {"name", "type", "sql", "primary_key", "datatype", "case", "convert_tz",
                  "tiers", "bins", "style", "sql_latitude", "sql_longitude"},
    "dimension_group": {"name", "type", "sql", "datatype", "timeframes", "convert_tz",
                        "sql_start", "sql_end", "intervals"},
    "measure": {"name", "type", "sql", "filters__all", "sql_distinct_key", "list_field",
                "percentile", "datatype", "convert_tz"},
    "explore": {"name", "from", "view_name", "joins", "extends", "extends__all",
                "extension", "symmetric_aggregates", "sql_always_where"},
    "join": {"name", "from", "type", "relationship", "sql_on", "foreign_key"},
    "file": {"views", "explores", "includes", "connection", "week_start_day", "fiscal_month_offset"},
}
_EXCLUDED = {"parameters", "access_filters", "access_filter", "access_grants",
             "required_access_grants", "user_attributes"}
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")


def _diagnose(result, code, scope, message, severity="error"):
    diagnostic = Diagnostic(code, severity, scope, message)
    if diagnostic not in result.diagnostics:
        result.diagnostics.append(diagnostic)


def _audit_keys(result, kind, scope, obj, handled=()):
    for key in sorted(set(obj) - _KEYS[kind] - set(handled)):
        if key in _PRESENTATION or (kind == "file" and key == "named_value_formats"):
            _diagnose(result, "presentation_preserved", scope,
                      f"'{key}' is retained in source metadata; presentation beyond core labels/descriptions is not applied.",
                      "info")
        else:
            code = "excluded_feature" if key in _EXCLUDED else "unsupported_parameter"
            _diagnose(result, code, scope, f"'{key}' has no applied mapping; its source is preserved.")


def _audit_objects(result, views, explores, selected_files, *, native=False):
    for path, parsed in selected_files.items():
        _audit_keys(result, "file", f"file '{path}'", parsed)
    for name, view in views.items():
        if view.get("extension") == "required":
            continue
        scope = f"view '{name}'"
        _audit_keys(result, "view", scope, view)
        derived = view.get("derived_table")
        if derived is not None:
            for key in sorted(set(derived) - {"sql", "explore_source"}):
                _diagnose(result, "derived_table_semantics", scope,
                          f"derived_table.{key} requires execution/planning outside a plain SQL source.")
        keys = [d for d in view.get("dimensions", []) if d.get("primary_key") == "yes"]
        if len(keys) > 1:
            _diagnose(result, "multiple_primary_keys", scope,
                      "LookML permits one primary-key dimension; multiple declarations are not a composite key.")
        for kind in ("dimension", "dimension_group", "measure"):
            for obj in view.get(kind + "s", []):
                item_scope = f"{kind} '{name}.{obj['name']}'"
                _audit_keys(result, kind, item_scope, obj)
                if kind == "measure" and obj.get("type") == "date" and obj.get("convert_tz") != "no":
                    _diagnose(result, "measure_timezone", item_scope,
                              "Date measures need convert_tz: no and timezone handling in their source expression.")
                if kind == "dimension" and obj.get("type") in ("tier", "bin"):
                    _diagnose(result, "tier_null_display", item_scope,
                              "Tier SQL preserves NULL; Looker null-bucket display/fill behavior is not reproduced.")
    for name, explore in explores.items():
        scope = f"explore '{name}'"
        _audit_keys(result, "explore", scope, explore, {"sql_always_where"} if native else ())
        for join in explore.get("joins", []):
            join_scope = f"join '{name}.{join['name']}'"
            _audit_keys(result, "join", join_scope, join)
            if not native and join.get("type", "left_outer") != "left_outer":
                _diagnose(result, "join_type", join_scope,
                          f"'{join['type']}' row-preservation semantics are not an Ossie relationship.")


def _metadata(obj, vendor):
    for extension in obj.get("nonportable_extensions", []):
        if extension["vendor_name"] == vendor:
            return extension["data"]
    return {}


def _inventory(result, views, explores):
    datasets = {d["name"]: d for d in (result.document or {}).get("datasets", [])}
    metrics = (result.document or {}).get("metrics", [])
    metric_outputs = defaultdict(list)
    for metric in metrics:
        metadata = _metadata(metric, "POWER_BI")
        metric_outputs[(metadata.get("table"), metadata.get("name"))].append(f"metrics.{metric['name']}")
    errors_by_scope = defaultdict(list)
    for diagnostic in result.diagnostics:
        if diagnostic.severity == "error":
            errors_by_scope[diagnostic.scope].append(diagnostic.message)
    aliases = {}
    for name, explore in explores.items():
        aliases[name if "from" in explore else explore.get("view_name", name)] = explore.get(
            "from", explore.get("view_name", name))
        aliases.update({j["name"]: j.get("from", j["name"]) for j in explore.get("joins", [])})
    if not explores:
        aliases = {name: name for name, view in views.items() if view.get("extension") != "required"}
    for alias, name in aliases.items():
        view = views.get(name, {})
        dataset = datasets.get(alias, {})
        fields = dataset.get("fields", [])
        field_outputs = defaultdict(list)
        for obj in fields:
            metadata = _metadata(obj, "LOOKML")
            if "source_kind" in metadata:
                field_outputs[(metadata["source_kind"], metadata["source_name"])].append(
                    f"datasets.{alias}.fields.{obj['name']}")
        local_metrics = {m["name"] for m in dataset.get("metrics", [])}
        for kind in ("view", "dimension", "dimension_group", "measure"):
            objects = [view] if kind == "view" else view.get(kind + "s", [])
            for obj in objects:
                source_name = obj.get("name", name)
                scope = f"view '{name}'" if kind == "view" else f"{kind} '{name}.{source_name}'"
                outputs = []
                if kind == "view" and dataset:
                    outputs = [f"datasets.{alias}"]
                elif kind == "measure":
                    outputs = list(metric_outputs[(alias, source_name)])
                    if source_name in local_metrics:
                        outputs.append(f"datasets.{alias}.metrics.{source_name}")
                else:
                    outputs = field_outputs[(kind, source_name)]
                errors = list(errors_by_scope[scope])
                target_scopes = {
                    f"field '{alias}.{path.rsplit('.', 1)[1]}'" for path in outputs if ".fields." in path
                } | {f"metric '{path.removeprefix('metrics.')}'" for path in outputs if path.startswith("metrics.")}
                errors.extend(message for target in target_scopes for message in errors_by_scope[target])
                if not outputs and not errors:
                    _diagnose(result, "object_not_emitted", scope, "No output object was produced.")
                    errors = ["No output object was produced."]
                result.entries.append({"kind": kind, "scope": scope, "dataset": alias,
                                       "status": "blocked" if errors or not outputs else "converted",
                                       "outputs": outputs, "reasons": errors})
    for name, explore in explores.items():
        for kind, obj, scope in [("explore", explore, f"explore '{name}'"), *[
            ("join", join, f"join '{name}.{join['name']}'") for join in explore.get("joins", [])]]:
            errors = errors_by_scope[scope]
            result.entries.append({"kind": kind, "scope": scope,
                                   "status": "blocked" if errors else "converted", "reasons": errors})


def _normalize_extensions(obj):
    if isinstance(obj, dict):
        extensions = obj.pop("nonportable_extensions", [])
        if extensions:
            obj["custom_extensions"] = [
                {"vendor_name": e["vendor_name"], "data": json.dumps(e["data"], sort_keys=True)}
                for e in extensions if e["vendor_name"] != "POWER_BI"
            ]
            if not obj["custom_extensions"]:
                obj.pop("custom_extensions")
        for value in obj.values():
            _normalize_extensions(value)
    elif isinstance(obj, list):
        for value in obj:
            _normalize_extensions(value)


def _validate_document(result):
    document = result.document
    if not document or not document.get("datasets"):
        _diagnose(result, "empty_model", "model", "A valid Ossie model requires at least one dataset.")
        result.document = None
        return
    datasets = {ds["name"]: ds for ds in document["datasets"]}
    for scope, names in [
        ("model", list(datasets)),
        ("metrics", [m["name"] for m in document.get("metrics", [])]),
        *[(f"dataset '{name}'", [x["name"] for x in ds.get("fields", []) + ds.get("metrics", [])])
          for name, ds in datasets.items()],
    ]:
        if len(set(n.upper() for n in names)) != len(names) or any(not _NAME.fullmatch(n) for n in names):
            _diagnose(result, "invalid_names", scope, "Names must be unique, case-insensitive SQL identifiers (1-128 characters).")
            result.document = None
            return
    fields = {name: {f["name"] for f in ds.get("fields", [])} for name, ds in datasets.items()}
    for name, ds in datasets.items():
        if not ds.get("source", "").strip() or "${" in ds["source"] or "{%" in ds["source"] or "{{" in ds["source"]:
            _diagnose(result, "invalid_source", f"dataset '{name}'", "Source is empty or contains unresolved LookML/Liquid.")
            result.document = None
        else:
            try:
                core._source_relation(ds["source"])
            except (core._Unsupported, sqlglot.errors.SqlglotError) as exc:
                _diagnose(result, "invalid_source", f"dataset '{name}'", str(exc))
                result.document = None
        for key in ds.get("primary_key", []):
            if key not in fields[name]:
                _diagnose(result, "invalid_key", f"dataset '{name}'", f"Primary-key field '{key}' is missing.")
                result.document = None
        for item in ds.get("fields", []):
            _validate_expression(result, item, name, fields, metric=False)
        for item in ds.get("metrics", []):
            _validate_expression(result, item, name, fields, metric=True)
    for item in document.get("metrics", []):
        _validate_expression(result, item, None, fields, metric=True)
    for rel in document.get("relationships", []):
        for side in ("from", "to"):
            if rel[side] not in fields or any(c not in fields[rel[side]] for c in rel[f"{side}_columns"]):
                _diagnose(result, "invalid_relationship", f"relationship '{rel['name']}'", "Relationship refers to a missing dataset or field.")
                result.document = None


def _validate_expression(result, item, dataset, fields, *, metric):
    scope = f"{'metric' if metric else 'field'} '{dataset + '.' if dataset else ''}{item['name']}'"
    for dialect in item["expression"]["dialects"]:
        text = dialect["expression"]
        try:
            trees = sqlglot.parse(text, read="bigquery" if dialect["dialect"] == "BIGQUERY" else None)
            if len(trees) != 1 or trees[0] is None:
                raise ValueError("expected one SQL expression")
            tree = trees[0]
        except (sqlglot.errors.SqlglotError, ValueError) as exc:
            _diagnose(result, "invalid_expression", scope, str(exc))
            result.document = None
            continue
        if tree.find(exp.Query, exp.Window) is not None:
            _diagnose(result, "query_dependent_expression", scope,
                      "Subqueries and window expressions need explicit query-grain/runtime semantics.")
        if not metric and tree.find(exp.AggFunc) is not None:
            _diagnose(result, "aggregate_dimension", scope, "A dimension must be a row-level expression.")
        if metric:
            for column in tree.find_all(exp.Column):
                home = column.table or dataset
                if home not in fields or column.name not in fields[home]:
                    _diagnose(result, "unresolved_reference", scope, f"'{column.sql()}' is not a declared field in this metric's scope.")
                    result.document = None
        if "${" in text or "{%" in text or "{{" in text:
            _diagnose(result, "unresolved_template", scope, "Expression contains unresolved LookML/Liquid.")
            result.document = None


def _check_declarations(result, parsed):
    for path, content in parsed.items():
        for view in content.get("views", []):
            names = []
            for kind in ("dimensions", "dimension_groups", "measures"):
                for obj in view.get(kind, []):
                    names.append(obj["name"])
            if len(set(name.upper() for name in names)) != len(names):
                _diagnose(result, "duplicate_declaration", f"view '{view['name']}'",
                          f"Duplicate field/measure names in {path}; declarations must not overwrite each other.")


def _audit_metric_grain(result, explores):
    if result.document is None:
        return
    for name, explore in explores.items():
        if explore.get("symmetric_aggregates", "yes") == "no":
            continue
        base = name if "from" in explore else explore.get("view_name", name)
        aliases = [base, *[j["name"] for j in explore.get("joins", [])]]
        risky = {alias for alias in aliases if core._has_fanout(alias, base, explore)}
        for metric in result.document.get("metrics", []):
            dialect = metric["expression"]["dialects"][0]
            tree = sqlglot.parse_one(dialect["expression"],
                                    read="bigquery" if dialect["dialect"] == "BIGQUERY" else None)
            affected = core._metric_fanout_aliases(tree, risky)
            if affected:
                _diagnose(result, "fanout", f"metric '{metric['name']}'",
                          f"Aggregation over {', '.join(sorted(affected))} needs symmetric aggregation across joins.")


def analyze_lookml(
    files: Mapping[str, str], *, model: str | None = None, explore: str | None = None,
    model_name: str | None = None, query_timezone: str | None = None,
    database_timezone: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> ConversionResult:
    """Return an independent document and full diagnostics without accepting loss.

    One Explore produces one model. Multiple Explores require explicit selection.
    Timezone values must be supplied when the selected expressions require them.
    The caller declares that source SQL uses BigQuery Standard SQL.
    """
    result = ConversionResult(None)
    try:
        settings = resolve_config(config)
    except ConfigurationError as exc:
        _diagnose(result, "invalid_configuration", "project", str(exc))
        return result
    query_timezone = query_timezone if query_timezone is not None else settings.query_timezone
    database_timezone = database_timezone if database_timezone is not None else settings.database_timezone
    result.configuration = {**asdict(settings), "query_timezone": query_timezone,
                            "database_timezone": database_timezone}
    for label, value in (("model", model), ("explore", explore), ("model_name", model_name)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            _diagnose(result, "invalid_option", "project", f"{label} must be a nonempty string.")
    if not isinstance(files, Mapping) or not files:
        _diagnose(result, "invalid_input", "project", "Expected a nonempty mapping of relative filenames to LookML text.")
        return result
    normalized = {}
    for path, text in files.items():
        if not isinstance(path, str) or not isinstance(text, str):
            _diagnose(result, "invalid_input", "project", "Filenames and contents must be strings.")
            continue
        path = path.replace("\\", "/")
        pure = PurePosixPath(path)
        if pure.is_absolute() or ".." in pure.parts or not pure.name or str(pure) in normalized:
            _diagnose(result, "invalid_path", path, "Expected a unique, project-relative path without traversal.")
            continue
        normalized[str(pure)] = text
    for label, zone in (("query_timezone", query_timezone), ("database_timezone", database_timezone),
                        ("calendar_timezone", settings.calendar_timezone)):
        if zone is not None:
            try:
                ZoneInfo(zone)
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                _diagnose(result, "invalid_timezone", "project", f"Invalid {label}: {zone!r}.")
    if result.diagnostics:
        return result
    if settings.calendar_duration_mode != "strict":
        _diagnose(result, "calendar_duration_override", "project",
                  f"Explicit {settings.calendar_duration_mode} calendar arithmetic selected; "
                  "this is not verified LookML parity. Fixed-unit durations and SQL NULL behavior are unchanged.",
                  "warning")
    parsed = {}
    for path, text in sorted(normalized.items()):
        if path.endswith((".dashboard.lkml", ".dashboard.lookml")):
            _diagnose(result, "dashboard_excluded", path, "Dashboard/query layout is outside model conversion.", "info")
            continue
        try:
            parsed[path] = lkml.load(text)
        except (SyntaxError, ValueError, KeyError, IndexError) as exc:
            _diagnose(result, "invalid_lookml", f"file '{path}'", str(exc))
    usable = {path: normalized[path] for path in parsed if path != "manifest.lkml"}
    _check_declarations(result, parsed)
    if not usable:
        _diagnose(result, "empty_project", "project", "No parseable semantic LookML files were supplied.")
        return result
    # The compatibility engine has mutable state; hold its lock through snapshotting,
    # not just through YAML generation. Results never read last-conversion globals.
    with core._CONVERSION_LOCK, warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        try:
            result.document = core.convert_lookml_to_ossie(
                usable, model=model, explore=explore, model_name=model_name,
                _parsed=parsed, _profile={**result.configuration, "strict": True, "return_document": True})
        except (OssieConversionError, sqlglot.errors.SqlglotError) as exc:
            _diagnose(result, "conversion_error", "project", str(exc))
        for scope, message in core._WARNED:
            _diagnose(result, "translation_gap", scope, message)
        views = copy.deepcopy(core._PROJECT.get("views", {}))
        explores = copy.deepcopy(core._PROJECT.get("explores", {}))
        selected_files = copy.deepcopy(core._PROJECT.get("files", parsed))
        dependencies = copy.deepcopy(core._PROJECT.get("native_dependencies", []))
        source_dependencies = copy.deepcopy(core._PROJECT.get("source_dependencies", []))
    if explore is not None:
        explores = {name: obj for name, obj in explores.items() if name == explore}
    else:
        explores = {name: obj for name, obj in explores.items() if obj.get("extension") != "required"}
    selected_views = set()
    for name, obj in explores.items():
        selected_views.add(obj.get("from", obj.get("view_name", name)))
        selected_views.update(j.get("from", j["name"]) for j in obj.get("joins", []))
    if explores:
        views = {name: obj for name, obj in views.items() if name in selected_views}
    _audit_objects(result, views, explores, selected_files)
    dependants = defaultdict(list)
    for owner, source_view in source_dependencies:
        _audit_objects(result, {source_view["name"]: source_view}, {}, {})
        dependants[f"view '{source_view['name']}'"].append((
            owner, "source_dependency_gap", "A SQL_TABLE_NAME dependency has blocking conversion diagnostics."))
    for owner, source_views, source_explore in dependencies:
        _audit_objects(result, source_views, {source_explore["name"]: source_explore}, {}, native=True)
        scopes = {f"view '{name}'" for name in source_views}
        scopes.update(f"{kind} '{name}.{obj['name']}'" for name, view in source_views.items()
                      for kind in ("dimension", "dimension_group", "measure")
                      for obj in view.get(kind + "s", []))
        scopes.add(f"explore '{source_explore['name']}'")
        scopes.update(f"join '{source_explore['name']}.{join['name']}'" for join in source_explore.get("joins", []))
        for scope in sorted(scopes):
            dependants[scope].append((
                owner, "native_dependency_gap", "A native source dependency has blocking conversion diagnostics."))
    blocked = {d.scope for d in result.diagnostics if d.severity == "error"}
    pending = deque(sorted(blocked))
    while pending:
        for owner, code, message in dependants[pending.popleft()]:
            scope = f"view '{owner}'"
            _diagnose(result, code, scope, message)
            if scope not in blocked:
                blocked.add(scope)
                pending.append(scope)
    _audit_metric_grain(result, explores)
    if result.document is not None:
        _validate_document(result)
    _inventory(result, views, explores)
    if result.document is not None:
        _normalize_extensions(result.document)
        result.document.setdefault("custom_extensions", []).append({
            "vendor_name": "LOOKML",
            "data": json.dumps({"source_files": normalized, "model": model, "explore": explore,
                                "query_timezone": query_timezone, "database_timezone": database_timezone,
                                "configuration": result.configuration,
                                "conversion_report": result.report()}, sort_keys=True),
        })
    return result


def convert_lookml_to_ossie(files: Mapping[str, str], *, allow_partial: bool = False, **options) -> str:
    """Convert to YAML; raise LookMLConversionError with the full report on loss."""
    result = analyze_lookml(files, **options)
    if allow_partial and not result.complete:
        warnings.warn("Emitting explicitly requested partial Ossie; inspect the embedded conversion report.",
                      UserWarning, stacklevel=2)
    return result.to_yaml(allow_partial=allow_partial)
