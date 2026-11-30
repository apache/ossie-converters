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

"""
Converts LookML (Looker's semantic modeling language) to an Ossie YAML semantic
model. Pure offline conversion: no Looker or BigQuery connection required.

Input is a LookML project as a mapping of {relative filename: LookML string},
so views and explores can live in separate files, as they do in Looker.

Mapping summary:
    LookML view           -> Ossie dataset (sql_table_name or derived_table sql
                             becomes the dataset source)
    LookML dimension      -> Ossie field marked as a dimension (`is_time` for
                             temporal ones); `${TABLE}.col` becomes `col`, and
                             `${other_dimension}` is replaced by that
                             dimension's SQL, since Ossie field expressions
                             reference columns, not other fields
    LookML dimension_group-> one temporal Ossie field holding the raw value.
                             Ossie has no time grain, so the timeframes
                             (date, week, month, ...) are not carried over.
                             See _group_field_name for how the field is named
    LookML measure        -> Ossie dataset-scoped metric. Metrics reference
                             fields, so a column no dimension exposes gets a
                             field of its own. `type: number` measures inline
                             the measures they reference, since Ossie metrics
                             cannot reference metrics. `filters:` become
                             `FILTER (WHERE ...)`. A measure that reads
                             another view of the explore becomes a
                             model-scoped metric over `dataset.field`
    LookML explore        -> Ossie model: the base view and every joined view
                             become datasets (named by their alias)
    LookML join           -> Ossie relationship from the many side to the one
                             side, keyed by the sql_on or foreign_key columns

One Ossie model per explore: with several explores, pick one, or merge them
all into one model (`all_explores`). Without any explore, every view becomes
a dataset and the model has no relationships.

Refinements (`view: +orders`, `explore: +orders`) are merged into what they
refine, in include order, as Looker does: they add fields and joins, and
their parameters override the original's. Then `extends:` is resolved: a view
or explore starts as a copy of those it extends, in order, and its own
definition merges on top. `extension: required` marks a view or explore that
exists only to be extended, so it gets no dataset or model of its own.

Only the views a Looker model can see are converted: the files its
`include:` statements reach, transitively. Two files may define the same view
as long as no model includes both, as in Looker. Without a .model.lkml file,
every file is read.

Every expression is given twice: BIGQUERY, as written in LookML, and ANSI_SQL,
transpiled by sqlglot, which is the dialect most Ossie consumers read. A
metric with a `FILTER (WHERE ...)` clause is ANSI_SQL and OSSIE_SQL_2026
instead: BigQuery has no FILTER clause, and SQL:2003 and Ossie's expression
language both do.

Where the expression translates exactly, it also has a DAX dialect, which
Power BI evaluates. Measures and calculated columns that have none become
BLANK() in the Power BI export. LookML labels, formats, folders and visibility
are kept as Ossie nonportable_extensions: POWER_BI settings that the Power BI
exporter applies, and LOOKML settings that keep the rest.
"""

import posixpath
import re
import warnings
from functools import wraps
from threading import RLock
from decimal import Decimal, InvalidOperation
from datetime import date

import lkml
import sqlglot
import yaml
from sqlglot import exp

from .ossie_to_lookml import OssieConversionError
from . import _lookml_fields as field_mappings
from . import _lookml_filters as filter_mappings

# Apache Ossie specification version this converter writes.
SUPPORTED_VERSION = "0.3.0.dev0"


DEFAULT_MODEL_NAME = "lookml_model"

DIALECT = "BIGQUERY"
ANSI_DIALECT = "ANSI_SQL"
OSSIE_DIALECT = "OSSIE_SQL_2026"

# LookML dimension `type` -> Ossie `datatype`. LookML does not say whether a `number`
# is an integer or a decimal, so it is `Decimal`, which holds either exactly.
# `date_time` is a timestamp whose display timezone Looker converts, so the
# value is the same instant. `type: date` is not here: Looker converts the
# timestamp's timezone and then truncates it to a date, which the raw SQL
# does not do.
_DATATYPES = {
    "string": "String",
    "number": "Decimal",
    "yesno": "Boolean",
    "zipcode": "String",
    "date_time": "DateTimeTz",
}

# LookML types whose `sql` is a plain value Ossie can hold. Other types
# (tier, location, distance, duration, bin, ...) compute their value from
# `sql` or have none, so they are skipped.
_VALUE_TYPES = set(_DATATYPES) | {"number"}

_TEMPORAL_DATATYPES = {"Date", "DateTime", "DateTimeTz"}

# dimension_group `datatype` -> Ossie `datatype`. Looker's default is
# timestamp. epoch and yyyymmdd store a number, not a temporal value.
_GROUP_DATATYPES = {
    "date": "Date",
    "datetime": "DateTime",
    "timestamp": "DateTimeTz",
}

# A LookML substitution: ${TABLE}, ${field}, ${view.field}, ${field._sql}.
_SUBSTITUTION = re.compile(r"\$\{([^}]*)\}")


# LookML measure `type` -> SQL aggregate over the measure's `sql`.
_AGGREGATES = {
    "sum": "SUM({})",
    "average": "AVG({})",
    "min": "MIN({})",
    "max": "MAX({})",
    "count_distinct": "COUNT(DISTINCT {})",
}

# Measure types that always return a whole number.
_INTEGER_MEASURES = {"count", "count_distinct"}

# A plain number in a Looker filter, with an optional comparison.
_NUMBER_FILTER = re.compile(r"(>=|<=|>|<)?\s*(-?\d+(?:\.\d+)?)")

# ${TABLE}.col, with the column bare or backtick-quoted.
_TABLE_COLUMN = re.compile(r"\$\{\s*TABLE\s*\}\.(`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)")
_NESTED_TABLE_COLUMN = re.compile(
    r"\$\{\s*TABLE\s*\}\.((?:`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)(?:\.(?:`[^`]+`|[A-Za-z_][A-Za-z0-9_]*))*)")


def _ansi_loses_week_start(tree):
    """True when the expression has a week that does not start on Monday. ANSI_SQL
    has no week start to write, so its copy would move the week boundary.
    BigQuery's WEEK with no argument starts on Sunday."""
    for week in tree.find_all(exp.WeekStart):
        day = week.this.name.upper() if week.this is not None else "SUNDAY"
        if day != "MONDAY":
            return True
    return False


def _expression_dialects(sql, tree):
    """The Ossie `expression` for SQL read as BigQuery (`tree` is its parse):
    BIGQUERY as written plus ANSI_SQL, or, with a FILTER clause, which
    BigQuery lacks, ANSI_SQL plus OSSIE_SQL_2026. An expression whose ANSI_SQL
    copy would change its meaning (a Sunday week) keeps only the BIGQUERY form;
    its DAX form, where there is one, is exact and added later."""
    if _PROFILE:
        # A transpiled string is not evidence of portable semantics.
        if tree.find(exp.Median, exp.WithinGroup) is not None:
            return {"dialects": [{"dialect": OSSIE_DIALECT, "expression": sql}]}
        return {"dialects": [{"dialect": DIALECT, "expression": tree.sql(
            "bigquery", unsupported_level=sqlglot.ErrorLevel.RAISE)}]}
    if _ansi_loses_week_start(tree):
        _warn("expression", "a week that starts on Sunday has no ANSI_SQL form, so the ANSI_SQL copy "
                            "is omitted; the BIGQUERY form and DAX stay exact")
        return {"dialects": [{"dialect": DIALECT, "expression": sql}]}
    ansi = tree.sql()
    if tree.find(exp.Filter) is not None:
        dialects = [(ANSI_DIALECT, ansi), (OSSIE_DIALECT, ansi)]
    else:
        dialects = [(DIALECT, sql), (ANSI_DIALECT, ansi)]
    return {"dialects": [{"dialect": d, "expression": e} for d, e in dialects]}


# Looker's named number formats -> the Excel-style format string Power BI uses.
_VALUE_FORMATS = {
    "usd": "$#,##0.00",
    "usd_0": "$#,##0",
    "percent_0": "0%",
    "percent_1": "0.0%",
    "percent_2": "0.00%",
    "decimal_0": "#,##0",
    "decimal_1": "#,##0.0",
    "decimal_2": "#,##0.00",
    "decimal_3": "#,##0.000",
    "id": "0",
}


def _presentation(item, has_description):
    """The presentation settings of a LookML dimension or measure, as
    (Power BI settings, LookML settings). Power BI settings are applied by
    the Power BI exporter; the LookML settings keep what Power BI cannot hold."""
    power_bi, lookml = {}, {}
    for key in ("label", "group_label", "value_format", "value_format_name",
                "drill_fields", "html", "link", "hidden"):
        if key in item:
            lookml[key] = item[key]
    if "value_format" in item:
        power_bi["formatString"] = item["value_format"]
    elif item.get("value_format_name") in _VALUE_FORMATS:
        power_bi["formatString"] = _VALUE_FORMATS[item["value_format_name"]]
    if "group_label" in item:
        power_bi["displayFolder"] = item["group_label"]
    if item.get("hidden") == "yes":
        power_bi["isHidden"] = True
    if "label" in item and not has_description:
        # Power BI has no display label; the label stands in for a missing description.
        power_bi["description"] = item["label"]
    return power_bi, lookml


def _extensions(power_bi, lookml, base):
    """The nonportable_extensions of an Ossie field or metric. `base` holds
    the POWER_BI keys that identify the object (its table and name)."""
    extensions = []
    data = {**base, **power_bi}
    if data:
        extensions.append({"vendor_name": "POWER_BI", "data": {"_v": 2, **data}})
    if lookml:
        extensions.append({"vendor_name": "LOOKML", "data": lookml})
    return extensions



class _Unsupported(Exception):
    """A LookML construct with no Ossie form. The message says which."""


class _CrossView(_Unsupported):
    """A measure that reads another view: not dataset-scoped, but it can be
    a model-scoped metric when the explore joins that view."""


def _warn(scope, msg):
    _WARNED.append((scope, msg))
    warnings.warn(f"[{scope}] {msg}")


# Inventory: every LookML object the conversion looked at, with its outcome.
# `exact` converted with no warning, `approximated` converted with a warning,
# `dropped` has no Ossie form. The reasons are the warnings for its scope.
_WARNED = []
_INVENTORY = {}
_UNHANDLED = {}  # scope -> LookML keys the converter does not read
_DROPPED_JOINS = {}  # explore name -> joins with no Ossie relationship, kept as written
_ALWAYS_FILTERS = {}  # explore name -> [{"dataset", "field", "filter"}]: always_filter on Ossie fields
_DAX_REFUSALS = []  # {"kind", "name", "reason"}: fields and metrics left without an exact DAX form
_PREAMBLE_INPUTS = {}  # explore name -> (sql_preamble, {alias: {LookML field: Ossie field}})
_PREAMBLE_VARS = {}  # sql_preamble variable -> DAX scalar; None when explores disagree
_PROFILE = {}
_CONVERSION_LOCK = RLock()


def _serialized(function):
    @wraps(function)
    def call(*args, **kwargs):
        with _CONVERSION_LOCK:
            return function(*args, **kwargs)
    return call


def _register(kind, scope, dropped=False, preserved=False):
    if _PROFILE:
        return  # The strict API builds its own indexed, per-output inventory.
    reasons = []
    for warned_scope, message in _WARNED:
        if warned_scope == scope and message not in reasons:
            reasons.append(message)
    if scope in _UNHANDLED:
        reasons.append("LookML keys with no Ossie form, kept in the LOOKML extension: "
                       + ", ".join(_UNHANDLED[scope]))
        preserved = True
    if preserved:
        status = "preserved"
    elif dropped:
        status = "dropped"
        reasons = reasons or ["no Ossie form"]
    else:
        status = "approximated" if reasons else "exact"
    _INVENTORY[(kind, scope)] = {"kind": kind, "scope": scope, "status": status, "reasons": reasons}


def inventory():
    """Every object registered by the last conversion, in the order registered,
    then any warning that no object owns (kind "message")."""
    entries = list(_INVENTORY.values())
    owned = {scope for _, scope in _INVENTORY}
    seen = set()
    for scope, message in _WARNED:
        if scope in owned or (scope, message) in seen:
            continue
        seen.add((scope, message))
        entries.append({"kind": "message", "scope": scope, "status": "approximated", "reasons": [message]})
    return entries


def dax_refusals():
    """The fields and metrics the last conversion left without an exact DAX form,
    with the reason. Power Bi shows BLANK() for each of them."""
    return [dict(refusal) for refusal in _DAX_REFUSALS]


# LookML keys the converter reads, per object kind. Any other key of an object is
# kept in its LOOKML extension as `unhandled` and reported as preserved, so no key
# is lost without a record. Adding a converter for a key means adding it here.
_HANDLED_KEYS = {
    "view": {"name", "sql_table_name", "derived_table", "dimensions", "dimension_groups", "measures",
             "label", "parameters", "extends__all", "extension", "extends"},
    "dimension": {"name", "type", "sql", "label", "description", "hidden", "primary_key", "datatype",
                  "value_format", "value_format_name", "view_label", "group_label", "html", "drill_fields",
                  "case", "convert_tz"},
    "dimension_group": {"name", "type", "sql", "datatype", "timeframes", "convert_tz", "label", "description",
                        "view_label", "group_label", "hidden", "sql_start", "sql_end", "intervals"},
    "measure": {"name", "type", "sql", "label", "description", "hidden", "value_format", "value_format_name",
                "html", "drill_fields", "view_label", "group_label", "filters__all", "sql_distinct_key"},
    "explore": {"name", "from", "view_name", "joins", "always_filter", "sql_always_where",
                "conditionally_filter", "extends__all", "extension", "extends", "sql_preamble"},
    "join": {"name", "type", "relationship", "sql_on", "from"},
}


def _unhandled(scope, kind, source):
    """The keys of a LookML object the converter does not read. They are recorded
    under `scope` for the inventory and returned for the object's extension."""
    keys = sorted(set(source) - _HANDLED_KEYS[kind])
    if not keys:
        return {}
    extra = {key: source[key] for key in keys}
    _UNHANDLED[scope] = keys
    return extra


def _keep_lookml(obj, data):
    """Merges `data` into the LOOKML extension of an Ossie object (nothing if empty)."""
    if not data:
        return
    extensions = obj.setdefault("nonportable_extensions", [])
    for ext in extensions:
        if ext.get("vendor_name") == "LOOKML":
            ext.setdefault("data", {}).update(data)
            return
    extensions.append({"vendor_name": "LOOKML", "data": dict(data)})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _emit_model(model):
    return model if _PROFILE.get("return_document") else yaml.safe_dump(model, sort_keys=False)


@_serialized
def convert_lookml_to_ossie(files, explore=None, model_name=None, model=None,
                            all_explores=False, *, _profile=None, _parsed=None):
    """Top-level entry point. Parses LookML files, converts them, returns an
    Ossie document as a YAML string.

    Args:
        files: {relative filename: LookML string}.
        explore: Name of the explore to convert. Optional when the files
            define at most one explore.
        model_name: Name of the Ossie semantic model. Defaults to the
            explore's name.
        model: Name of the Looker model (`<model>.model.lkml`) whose
            includes define the views. Optional unless the explore is in
            several models.
        all_explores: Merge every explore into one model instead of
            converting one: the datasets of all of them, and their
            relationships and metrics without duplicates. This reads back a
            whole Ossie model exported by ossie_to_lookml, which makes one
            explore per dataset on the many side of a relationship.

    Returns:
        Ossie YAML string.

    Raises:
        OssieConversionError: If the input cannot be converted.
    """
    if not isinstance(files, dict) or not files:
        raise OssieConversionError("Expected a non-empty mapping of {filename: LookML}")

    _WARNED.clear()
    _INVENTORY.clear()
    _UNHANDLED.clear()
    _DROPPED_JOINS.clear()
    _ALWAYS_FILTERS.clear()
    _DAX_REFUSALS.clear()
    _PREAMBLE_INPUTS.clear()
    _PROJECT.clear()
    _PROFILE.clear()
    _PROFILE.update(_profile or {})

    if all_explores and explore is not None:
        raise OssieConversionError("Choose an explore or all_explores, not both")
    views, explores = _Project(files, parsed=_parsed).scope(model, explore)
    _register_parameters(views)
    _PROJECT["views"], _PROJECT["explores"] = views, explores
    if explore is None:
        # Explores that exist only to be extended are not choices.
        explores = {n: e for n, e in explores.items() if e.get("extension") != "required"}
    if all_explores and explores:
        return _emit_model(_merge_explores(explores, views, model_name))
    if explore is None and len(explores) > 1:
        raise OssieConversionError(
            f"Found {len(explores)} explores; choose one to convert ("
            + ", ".join(sorted(explores)) + "), or merge them with all_explores"
        )
    if explore is None and explores:
        explore = next(iter(explores))
    if explore is not None and explore not in explores:
        raise OssieConversionError(
            f"Explore '{explore}' not found. Explores: "
            + (", ".join(sorted(explores)) or "none")
        )

    model = {
        "version": SUPPORTED_VERSION,
        "name": model_name or explore or DEFAULT_MODEL_NAME,
    }
    if explore is None:
        converted = {name: _convert_view(view) for name, view in views.items()
                     if view.get("extension") != "required"}
        model["datasets"] = [ds for ds, _, _ in converted.values() if ds is not None]
        for _, _, builder in converted.values():
            for measure, reason in builder.deferred if builder else ():
                _warn(f"measure '{builder.view_name}.{measure['name']}'",
                      f"{reason}; without an explore there is no join to reach it; skipping")
        return _emit_model(model)

    spec = explores[explore]
    if _PROFILE and spec.get("extension") == "required":
        raise OssieConversionError(f"Explore '{explore}' is an abstract extension, not a queryable Explore")
    if "description" in spec:
        model["description"] = spec["description"]
    datasets, relationships, metrics = _convert_explore(spec, views)
    model["datasets"] = datasets
    if relationships:
        model["relationships"] = relationships
    if metrics:
        model["metrics"] = metrics
    extensions = _explore_filter_extensions({explore: spec})
    if extensions:
        model["nonportable_extensions"] = extensions
    if not _PROFILE:
        _add_dax(model)
    return _emit_model(model)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

class _Project:
    """A LookML project as {path: text}, parsed on demand, with Looker's
    include resolution."""

    def __init__(self, files, parsed=None):
        self.files = {_normalize_path(path): text for path, text in files.items()}
        self._parsed = dict(parsed or {})

    def parsed(self, path):
        if path not in self._parsed:
            try:
                self._parsed[path] = lkml.load(self.files[path])
            except SyntaxError as e:
                raise OssieConversionError(f"File '{path}': invalid LookML: {e}")
        return self._parsed[path]

    def scope(self, model, explore):
        """Returns (views, explores) by name, as the chosen Looker model
        sees them. Without model files, every file is in scope."""
        models = {
            posixpath.basename(path)[: -len(".model.lkml")]: path
            for path in sorted(self.files) if path.endswith(".model.lkml")
        }
        if model is not None:
            if model not in models:
                raise OssieConversionError(
                    f"Model '{model}' not found. Models: {', '.join(models) or 'none'}"
                )
            return self._collect(self._closure(models[model]))
        if not models:
            return self._collect(sorted(self.files))

        # Pick the model whose includes define the explore (or any explore).
        found = {}
        for name, path in models.items():
            for p in self._closure(path):
                for e in self.parsed(p).get("explores", []):
                    if explore in (None, e["name"]):
                        found.setdefault(name, e["name"])
        if not found:
            if explore is None:
                return self._collect(sorted(self.files))
            raise OssieConversionError(
                f"Explore '{explore}' not found in any model. Models: {', '.join(models)}"
            )
        if len(found) > 1:
            what = f"Explore '{explore}' is" if explore else "Explores are"
            raise OssieConversionError(
                f"{what} in models {', '.join(found)}; choose one with model="
            )
        return self._collect(self._closure(models[next(iter(found))]))

    def _closure(self, path):
        """The files `path` includes, transitively, starting with itself."""
        seen = [path]
        for current in seen:
            for pattern in self.parsed(current).get("includes", []):
                for match in self._resolve(pattern, current):
                    if match not in seen:
                        seen.append(match)
        return seen

    def _resolve(self, pattern, from_path):
        """The project files an `include:` pattern matches, in path order.

        A leading `/` starts at the project root, anything else at the
        including file's folder. `*` stays within a folder, `**` crosses
        folders, and a pattern may leave off `.lkml` (`*.view`).
        """
        scope = f"file '{from_path}'"
        if pattern.endswith((".lookml", ".dashboard")):
            return []  # dashboards are not part of the semantic model
        if pattern.startswith("//"):
            _warn(scope, f"include '{pattern}' is in another project; skipping")
            return []
        if pattern.startswith("/"):
            full = pattern.lstrip("/")
        else:
            full = posixpath.normpath(posixpath.join(posixpath.dirname(from_path), pattern))
        regex = _include_regex(full)
        matches = [p for p in sorted(self.files)
                   if regex.fullmatch(p) or regex.fullmatch(p.removesuffix(".lkml"))]
        if not matches:
            _warn(scope, f"include '{pattern}' matches no files")
        return matches

    def _collect(self, paths):
        """Returns the views and explores defined in `paths`, with their
        refinements merged in, rejecting a name defined twice (Looker
        rejects it too)."""
        views = {}
        explores = {}
        refinements = []
        _PROJECT["files"] = {path: self.parsed(path) for path in paths}
        _PROJECT["settings"] = {
            key: value for path in paths for key, value in self.parsed(path).items()
            if key in ("week_start_day", "fiscal_month_offset", "connection")
        }
        for fname in paths:
            parsed = self.parsed(fname)
            for kind, found in (("view", views), ("explore", explores)):
                for entry in parsed.get(f"{kind}s", []):
                    name = entry["name"]
                    if name.startswith("+"):
                        refinements.append((kind, found, fname, entry))
                        continue
                    if name in found:
                        raise OssieConversionError(
                            f"{kind.capitalize()} '{name}' is defined in both "
                            f"'{found[name][0]}' and '{fname}'"
                        )
                    found[name] = (fname, entry)

        # Refinements apply after every definition is known, in the order
        # their files are included, so a later one wins.
        for kind, found, fname, refinement in refinements:
            name = refinement["name"][1:]
            if name not in found:
                _warn(f"{kind} '+{name}'", f"refines a {kind} the model does not "
                                           f"define or include; skipping")
                continue
            base_file, base = found[name]
            found[name] = (base_file, _merge(base, refinement))

        # extends is resolved after refinements, so a refinement can add one.
        for kind, found in (("view", views), ("explore", explores)):
            resolved = {}
            for name in found:
                _resolve_extends(kind, name, found, resolved, ())
            for name, entry in resolved.items():
                found[name] = (found[name][0], entry)
        return (
            {name: view for name, (_, view) in views.items()},
            {name: explore for name, (_, explore) in explores.items()},
        )


# LookML parameters that hold named entries, which a refinement merges by
# name instead of replacing.
_NAMED_LISTS = (
    "dimensions", "dimension_groups", "measures", "filters", "parameters",
    "sets", "joins",
)


def _merge(base, refinement):
    """Merges a refinement into a view or explore, as Looker does: a named
    entry (field, join) is merged parameter by parameter, so the refinement
    can add or override parameters; any other parameter is replaced."""
    merged = dict(base)
    for key, value in refinement.items():
        if key == "name":
            continue
        if key in _NAMED_LISTS:
            entries = {entry["name"]: entry for entry in merged.get(key, [])}
            for entry in value:
                entries[entry["name"]] = {**entries.get(entry["name"], {}), **entry}
            merged[key] = list(entries.values())
        else:
            merged[key] = value
    return merged


def _resolve_extends(kind, name, found, resolved, path):
    """Returns the view or explore `name` with what it extends merged in,
    memoized in `resolved`. A missing or circular parent is skipped with a
    warning, so the entry keeps only its own definition from it."""
    if name in resolved:
        return resolved[name]
    entry = found[name][1]
    parents = [p for group in entry.get("extends__all", []) for p in group]
    result = {}
    for parent in parents:
        scope = f"{kind} '{name}'"
        if parent in path + (name,):
            _warn(scope, f"extends '{parent}' in a cycle; ignoring that extends")
            continue
        if parent not in found:
            _warn(scope, f"extends '{parent}', which the model does not define or "
                         f"include; its fields are missing")
            continue
        inherited = dict(_resolve_extends(kind, parent, found, resolved, path + (name,)))
        # Being abstract is not inherited.
        inherited.pop("extension", None)
        result = _merge(result, inherited)
    own = {k: v for k, v in entry.items() if k != "extends__all"}
    resolved[name] = _merge(result, own) if result else own
    resolved[name]["name"] = name
    return resolved[name]


def _normalize_path(path):
    path = path.replace("\\", "/")
    return posixpath.normpath(path).lstrip("/")


def _include_regex(pattern):
    """Translates an include glob to a regex over project paths."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

def _convert_view(view, alias=None):
    """Converts one LookML view to an Ossie dataset named `alias` (default:
    the view's name).

    Returns (dataset, ref_names, builder): `ref_names` maps each LookML field
    name the view exposes (`created_raw` for a group) to its Ossie field name;
    `builder` holds the measures that read other views, for the explore to
    convert as model-scoped metrics. The dataset is None if the view has no
    SQL source Ossie can express.
    """
    name = view["name"]
    view_scope = f"view '{name}'"
    if _PROFILE and view.get("extension") == "required":
        _warn(view_scope, "abstract views must be extended before they can be queried")
        return None, {}, None
    view_extra = _unhandled(view_scope, "view", view)
    source = _convert_source(view)
    if source is None:
        _register("view", view_scope, dropped=True)
        return None, {}, None
    dataset = {"name": alias or name, "source": source}
    _keep_lookml(dataset, {"unhandled": view_extra} if view_extra else {})
    _register("view", view_scope)

    dimensions = {d["name"]: d for d in view.get("dimensions", [])}
    groups = {g["name"]: g for g in view.get("dimension_groups", [])}
    fields = []
    primary_key = []
    for dim_name, dim in dimensions.items():
        scope = f"dimension '{name}.{dim_name}'"
        extra = _unhandled(scope, "dimension", dim)
        field = _convert_dimension(name, dim, dimensions, groups)
        if field is not None:
            _keep_lookml(field, {"unhandled": extra} if extra else {})
        _register("dimension", scope, dropped=field is None)
        if field is None:
            continue
        fields.append(field)
        if dim.get("primary_key") == "yes":
            primary_key.append(dim_name)
    # How a measure's `${ref}` reads each converted dimension: its field name.
    ref_names = {f["name"]: f["name"] for f in fields}
    taken = set(dimensions)
    unmapped_groups = []
    for group in groups.values():
        group_scope = f"dimension_group '{name}.{group['name']}'"
        group_extra = _unhandled(group_scope, "dimension_group", group)
        if _PROFILE:
            for field, lookml_name in _profile_group_fields(name, group, dimensions, groups):
                if field["name"] in taken:
                    _warn(group_scope, f"generated field '{field['name']}' collides with another field")
                    continue
                fields.append(field)
                taken.add(field["name"])
                ref_names[lookml_name] = field["name"]
            _register("dimension_group", group_scope)
            continue
        if group.get("type") == "duration":
            _register("dimension_group", group_scope)
            for duration in _duration_fields(name, group, dimensions, groups, taken):
                fields.append(duration)
                taken.add(duration["name"])
                ref_names[duration["name"]] = duration["name"]
            continue
        field = _convert_dimension_group(name, group, dimensions, groups, taken)
        if field is not None:
            _keep_lookml(field, {"unhandled": group_extra} if group_extra else {})
        _register("dimension_group", group_scope, dropped=field is None,
                  preserved=field is None and bool(_RE_CROSS_VIEW.search(group.get("sql", ""))))
        if field is None and _RE_CROSS_VIEW.search(group.get("sql", "")):
            unmapped_groups.append({"name": group["name"], "sql": group["sql"]})
        if field is not None:
            fields.append(field)
            taken.add(field["name"])
            ref_names[f"{group['name']}_raw"] = field["name"]
            scope = f"dimension_group '{name}.{group['name']}'"
            for timeframe in _group_timeframes(group):
                ref = f"{group['name']}_{timeframe}"
                if timeframe == "time" or (timeframe == "date" and group.get("datatype") == "date"):
                    # The same value as the raw field.
                    ref_names[ref] = field["name"]
                    continue
                sql = _timeframe_sql(group, timeframe)
                if sql is None:
                    _warn(scope, f"timeframe '{timeframe}' needs the fiscal calendar, which has no Ossie form; skipping")
                    continue
                if ref in taken:
                    continue
                timeframe_field = _build_field(name, {"name": ref, "sql": sql}, ref, "Date", scope,
                                               dimensions, groups)
                if timeframe_field is None:
                    continue
                timeframe_field["dimension"]["is_time"] = True
                fields.append(timeframe_field)
                taken.add(ref)
                ref_names[ref] = ref

    if not _PROFILE:
        _settle_column_fields(fields, ref_names)
    primary_key = [ref_names.get(key, key) for key in primary_key]
    measures = {m["name"]: m for m in view.get("measures", [])}
    builder = _MetricBuilder(name, dataset, measures, dimensions, groups, fields, ref_names)
    metrics = []
    for measure in measures.values():
        metric = builder.convert(measure)
        if metric:
            metrics.append(metric)
        if _PROFILE:
            _register("measure", f"measure '{name}.{measure['name']}'", dropped=metric is None)

    if primary_key:
        dataset["primary_key"] = primary_key
    if fields:
        dataset["fields"] = fields
    if metrics:
        dataset["metrics"] = metrics
    if unmapped_groups:
        # A field cannot read another dataset (spec 0.3), so these groups are kept as
        # round-trip state instead.
        _keep_lookml(dataset, {"dimension_groups": unmapped_groups} if unmapped_groups else {})
    return dataset, ref_names, builder


_JOIN_KEYWORDS = {"left_outer": "LEFT OUTER JOIN", "inner": "INNER JOIN", "full_outer": "FULL OUTER JOIN"}
_SQL_AGGREGATES = {"sum": "SUM({})", "average": "AVG({})", "min": "MIN({})", "max": "MAX({})",
                   "count_distinct": "COUNT(DISTINCT {})"}
_RE_LOOKML_REF = re.compile(r"\$\{([\w.]+)\}")
_RE_TABLE_ALIAS_COLUMN = re.compile(r"\$\{TABLE\}\.(\w+)")
_RE_NUMBER = re.compile(r"-?\d+(\.\d+)?")
# A reference to another view's field, `${view.field}`.
_RE_CROSS_VIEW = re.compile(r"\$\{\w+\.\w+\}")

# The project's views and explores, set per conversion (see convert_lookml_to_ossie).
# A native derived table is compiled from them.
_PROJECT: dict[str, dict] = {"views": {}, "explores": {}}


class _ExploreSourceCompiler:
    """Compiles a native derived table's `explore_source` to a SELECT.

    The explore's joins that its columns and filters need are kept, in the explore's
    order. Looker's bind_filters come from the query's selections, which a derived
    table has no value for, so they are not applied: the table is unfiltered by them.
    Measures become aggregates, grouped by the other columns.
    """

    def __init__(self, source):
        self.source = source
        self.explore_name = source.get("name")
        spec = _PROJECT["explores"].get(self.explore_name)
        if spec is None:
            raise _Unsupported(f"explore '{self.explore_name}' is not in the model")
        self.spec = spec
        if "from" in spec:
            self.base = self.explore_name
            base_view = spec["from"]
        else:
            self.base = spec.get("view_name", self.explore_name)
            base_view = self.base
        self.aliases = {self.base: base_view}
        self.joins = {}
        for join in spec.get("joins", []):
            self.aliases[join["name"]] = join.get("from", join["name"])
            self.joins[join["name"]] = join
        self.needed = {self.base}

    def view(self, alias):
        view = _PROJECT["views"].get(self.aliases.get(alias))
        if view is None:
            raise _Unsupported(f"view for '{alias}' is not in the model")
        return view

    def alias_for(self, name):
        if name in self.aliases:
            return name
        for alias, view_name in self.aliases.items():
            if view_name == name:
                return alias
        raise _Unsupported(f"'{name}' is not in the explore")

    def field_sql(self, alias, field, seen=()):
        key = (alias, field)
        if key in seen:
            raise _Unsupported(f"circular reference {alias}.{field}")
        self.needed.add(alias)
        view = self.view(alias)
        dims = {d["name"]: d for d in view.get("dimensions", [])}
        groups = {g["name"]: g for g in view.get("dimension_groups", [])}
        measures = {m["name"]: m for m in view.get("measures", [])}
        if field in dims:
            sql = dims[field].get("sql", f"${{TABLE}}.{field}")
        elif field in measures:
            return self.measure_sql(alias, measures[field], seen + (key,))
        else:
            group, _, timeframe = field.rpartition("_")
            if group not in groups or timeframe not in ("raw", "date"):
                raise _Unsupported(f"'{alias}.{field}' is not a dimension, measure or dimension_group timeframe")
            if timeframe == "date" and groups[group].get("datatype") != "date":
                # Query timezone assumed UTC: DATE(timestamp) in BigQuery.
                return f"DATE({self.substitute(groups[group].get('sql', ''), alias, seen + (key,))})"
            sql = groups[group].get("sql", "")
        return self.substitute(sql, alias, seen + (key,))

    def measure_sql(self, alias, measure, seen):
        typ = measure.get("type", "count")
        if typ == "count":
            keys = [d["name"] for d in self.view(alias).get("dimensions", []) if d.get("primary_key") == "yes"]
            return f"COUNT({alias}.{keys[0]})" if keys else "COUNT(*)"
        if typ not in _SQL_AGGREGATES:
            raise _Unsupported(f"measure type '{typ}' is not supported in a derived table")
        sql = measure.get("sql", "").strip()
        if not sql:
            raise _Unsupported(f"measure type '{typ}' without sql")
        return _SQL_AGGREGATES[typ].format(self.substitute(sql, alias, seen))

    def is_measure(self, alias, field):
        return field in {m["name"] for m in self.view(alias).get("measures", [])}

    def substitute(self, sql, alias, seen=()):
        sql = _render_liquid(sql)
        if "{%" in sql or "{{" in sql:
            raise _Unsupported("Liquid templating has no Ossie form")
        if alias is not None:
            sql = _RE_TABLE_ALIAS_COLUMN.sub(lambda m: f"{alias}.{m.group(1)}", sql)
            if "${TABLE}" in sql:
                raise _Unsupported("'${TABLE}' is used without a column")

        def ref(match):
            parts = match.group(1).split(".")
            if len(parts) == 2:
                return f"({self.field_sql(self.alias_for(parts[0]), parts[1], seen)})"
            if len(parts) == 1 and alias is not None:
                return f"({self.field_sql(alias, parts[0], seen)})"
            raise _Unsupported(f"'${{{match.group(1)}}}' cannot be resolved")

        return _RE_LOOKML_REF.sub(ref, sql)

    def table(self, alias):
        view = self.view(alias)
        if "sql_table_name" in view:
            return view["sql_table_name"].strip()
        derived = view.get("derived_table", {})
        if "sql" in derived:
            return f"({derived['sql'].strip()})"
        raise _Unsupported(f"view '{self.aliases[alias]}' has no SQL source")

    def filter_sql(self, field_ref, value):
        alias, _, field = field_ref.rpartition(".")
        alias = self.alias_for(alias) if alias else self.base
        expr = self.field_sql(alias, field)
        if value == "NULL":
            return f"{expr} IS NULL"
        if value == "-NULL":
            return f"{expr} IS NOT NULL"
        if value.startswith(("after ", "before ")):
            op = ">=" if value.startswith("after ") else "<="
            date = value.split(" ", 1)[1].strip().replace("/", "-")
            return f"{expr} {op} '{date}'"
        items = [v.strip() for v in value.split(",")]
        if len(items) > 1:
            return f"{expr} IN ({', '.join(self.literal(v) for v in items)})"
        if value.startswith("-"):
            return f"{expr} <> {self.literal(value[1:])}"
        return f"{expr} = {self.literal(value)}"

    @staticmethod
    def literal(value):
        return value if _RE_NUMBER.fullmatch(value) else "'" + value.replace("'", "''") + "'"

    def compile(self):
        select, aggregated = [], False
        for col in self.source.get("columns", []):
            name = col["name"]
            field = col.get("field", f"{self.base}.{name}")
            alias, _, field_name = field.rpartition(".")
            alias = self.alias_for(alias)
            if self.is_measure(alias, field_name):
                aggregated = True
                select.append((name, self.field_sql(alias, field_name), True))
            else:
                select.append((name, self.field_sql(alias, field_name), False))
        for derived in self.source.get("derived_columns", []):
            select.append((derived["name"], derived["sql"].strip(), False))
        where = [self.filter_sql(f["field"], f["value"]) for f in self.source.get("filters__all", [])]

        on_sql = {}
        changed = True
        while changed:
            changed = False
            for alias, join in self.joins.items():
                if alias in self.needed and alias not in on_sql:
                    if "sql_on" not in join:
                        raise _Unsupported(f"join '{alias}' has no sql_on")
                    kind = join.get("type", "left_outer")
                    if kind not in _JOIN_KEYWORDS:
                        raise _Unsupported(f"join type '{kind}' is not supported in a derived table")
                    on_sql[alias] = (kind, self.rewrite_on(join["sql_on"]))
                    changed = True

        items = [f"{expr} AS {name}" for name, expr, _ in select]
        sql = "SELECT\n  " + ",\n  ".join(items)
        sql += f"\nFROM {self.table(self.base)} AS {self.base}"
        for alias in self.joins:
            if alias in on_sql:
                kind, condition = on_sql[alias]
                sql += f"\n{_JOIN_KEYWORDS[kind]} {self.table(alias)} AS {alias} ON {condition}"
        if where:
            sql += "\nWHERE " + "\n  AND ".join(where)
        if aggregated:
            positions = [str(i) for i, (_, _, agg) in enumerate(select, 1) if not agg]
            if positions:
                sql += "\nGROUP BY " + ", ".join(positions)
        return sql

    def rewrite_on(self, sql_on):
        return " ".join(self.substitute(sql_on, None).split())


def _source_relation(source, alias=None):
    """Parse one source without dropping statements; preserve quoted identifiers."""
    source = source.strip()
    identifier = r"(?:`[^`]+`|[A-Za-z_][A-Za-z0-9_$-]*)(?:\.(?:`[^`]+`|[A-Za-z_][A-Za-z0-9_$-]*)){0,2}"
    if re.fullmatch(identifier, source.strip()):
        table = exp.to_table(source if source.startswith("`") else f"`{source}`", dialect="bigquery")
        return table.as_(alias) if alias else table
    statements = sqlglot.parse(source, read="bigquery")
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise _Unsupported("SQL sources must contain exactly one SELECT query")
    return statements[0].subquery(alias)


def _convert_source(view):
    if not _PROFILE:
        return _convert_source_body(view)
    name = view["name"]
    stack = _PROJECT.setdefault("source_stack", [])
    if name in stack:
        _warn(f"view '{name}'", f"circular native source/source dependency {' -> '.join([*stack, name])}")
        return None
    stack.append(name)
    try:
        source = _convert_source_body(view)
        if source is not None:
            relation = _source_relation(source)
            if "derived_table" in view and isinstance(relation, exp.Table):
                raise _Unsupported("derived_table SQL must be a SELECT query, not a table name")
        return source
    except (_Unsupported, sqlglot.errors.SqlglotError) as exc:
        kind = "native derived table" if "explore_source" in view.get("derived_table", {}) else "source"
        _warn(f"view '{name}'", f"{kind}: {exc}; skipping")
        return None
    finally:
        stack.pop()


def _source_table_references(sql, owner):
    def replace(match):
        ref = match[1]
        name, _, attribute = ref.rpartition(".")
        if attribute != "SQL_TABLE_NAME" or name not in _PROJECT["views"]:
            raise _Unsupported(f"unresolved source reference '${{{ref}}}'")
        view = _PROJECT["views"][name]
        _PROJECT.setdefault("source_dependencies", []).append((
            owner, {k: v for k, v in view.items() if k not in ("dimensions", "dimension_groups", "measures")}))
        source = _convert_source(view)
        if source is None:
            raise _Unsupported(f"source dependency '{name}' did not convert")
        return _source_relation(source).sql("bigquery")
    return _SUBSTITUTION.sub(replace, sql)


def _convert_source_body(view):
    """Returns the Ossie `source` for a view: its table name, or the SQL of its
    derived table.

    A view with neither uses its own name as the table, as Looker does.
    A native derived table (`explore_source`) is compiled to SQL from its explore;
    if that is not possible the view is skipped with a warning.
    """
    name = view["name"]
    derived = view.get("derived_table")
    if derived is not None:
        if "sql" in derived:
            sql = derived["sql"].strip()
            return _source_table_references(sql, name) if _PROFILE else sql
        if "explore_source" in derived:
            if _PROFILE:
                from ._lookml_native import compile_native
                return compile_native(derived["explore_source"])
            try:
                return _ExploreSourceCompiler(derived["explore_source"]).compile()
            except _Unsupported as e:
                _warn(f"view '{name}'", f"native derived table: {e}; skipping")
                return None
        _warn(f"view '{name}'", "derived table has neither sql nor explore_source; skipping")
        return None

    table = view.get("sql_table_name", name).strip()
    if _PROFILE:
        return _source_table_references(table, name)
    # Backticks are BigQuery quoting, not part of the name.
    return table.replace("`", "")


# ---------------------------------------------------------------------------
# Dimensions
# ---------------------------------------------------------------------------

def _sql_string(value):
    """A SQL string literal for a LookML label or else-value (NULL when absent)."""
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def _convert_dimension(view_name, dim, dimensions, groups):
    """Converts one LookML dimension to an Ossie field, or None (with a
    warning) if it has no Ossie form."""
    name = dim["name"]
    scope = f"dimension '{view_name}.{name}'"
    lookml_type = dim.get("type", "string")  # Looker's default
    if _PROFILE and (dim.get("case") or lookml_type in _VALUE_TYPES | {"date", "tier", "bin", "location"}
                     or lookml_type.startswith("date_")):
        try:
            sql, datatype = field_mappings.dimension(
                dim, _PROJECT.get("settings", {}), _PROFILE.get("query_timezone"),
                _PROFILE.get("database_timezone"))
        except field_mappings.FieldMappingError as exc:
            _warn(scope, str(exc))
            return None
        return _build_field(view_name, {**dim, "sql": sql, "_compiled": True}, name,
                            datatype, scope, dimensions, groups)
    if dim.get("case"):
        # A case dimension is a CASE over its when-clauses, each returning its label.
        case = dim["case"]
        arms = [f"WHEN {w['sql']} THEN {_sql_string(w.get('label'))}" for w in case.get("whens") or []]
        default = f" ELSE {_sql_string(case['else'])}" if "else" in case else ""
        sql = "CASE " + " ".join(arms) + default + " END"
        return _build_field(view_name, {"name": name, "sql": sql}, name, "String", scope, dimensions, groups)
    if lookml_type == "date" and dim.get("datatype") == "date":
        # The column already holds a date, so no timezone conversion or truncation applies.
        return _build_field(view_name, dim, name, "Date", scope, dimensions, groups)
    if lookml_type == "date":
        # The query timezone is assumed to be UTC, so truncating the timestamp is DATE(sql).
        return _build_field(view_name, dim, name, "Date", scope, dimensions, groups, wrap="DATE({})")
    if lookml_type == "location":
        # A point: longitude and latitude, as BigQuery's geography value.
        latitude, longitude = dim.get("sql_latitude"), dim.get("sql_longitude")
        if not latitude or not longitude:
            _warn(scope, "location needs sql_latitude and sql_longitude; skipping")
            return None
        return _build_field(view_name, {"name": name, "sql": f"ST_GEOGPOINT({longitude}, {latitude})"},
                            name, None, scope, dimensions, groups)
    if lookml_type not in _VALUE_TYPES:
        _warn(scope, f"type '{lookml_type}' has no Ossie form; skipping")
        return None
    datatype = _DATATYPES.get(lookml_type)
    if "type" not in dim:
        # Looker treats an untyped dimension as a string, but the column's real type is
        # unknown; the spec says to omit datatype in that case.
        datatype = None
    return _build_field(view_name, dim, name, datatype, scope, dimensions, groups)


_DURATION_UNITS = {"day": "DAY", "week": "WEEK(SUNDAY)", "month": "MONTH", "quarter": "QUARTER", "year": "YEAR"}


def _profile_duration_sql(group, interval):
    seconds = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
    calendar = {"month": 1, "quarter": 3, "year": 12}
    if interval not in seconds and interval not in calendar:
        raise _Unsupported(f"unknown duration interval '{interval}'")
    mode = _PROFILE.get("calendar_duration_mode", "strict")
    if interval in calendar and mode == "strict":
        raise _Unsupported(f"calendar duration '{interval}' needs a verified calendar mapping; "
                           "an explicit calendar_duration_mode override is available")
    if not group.get("sql_start") or not group.get("sql_end"):
        raise _Unsupported("duration requires sql_start and sql_end")
    try:
        start, datatype = field_mappings.temporal_base({**group, "sql": group["sql_start"]})
        end, _ = field_mappings.temporal_base({**group, "sql": group["sql_end"]})
    except field_mappings.FieldMappingError as exc:
        raise _Unsupported(str(exc)) from exc
    if interval in calendar:
        if datatype == "timestamp":
            zone = _PROFILE.get("calendar_timezone") or _PROFILE.get("database_timezone")
            if zone is None:
                raise _Unsupported("timestamp calendar durations require calendar_timezone or database_timezone")
            start = f"DATETIME({start}, {field_mappings.literal(zone)})"
            end = f"DATETIME({end}, {field_mappings.literal(zone)})"
        else:
            start, end = f"DATETIME({start})", f"DATETIME({end})"
        if mode == "powerbi_boundaries":
            return f"DATETIME_DIFF({end}, {start}, {interval.upper()})"
        if mode != "completed_months":
            raise _Unsupported(f"unsupported calendar duration mode '{mode}'")
        boundaries = f"DATETIME_DIFF({end}, {start}, MONTH)"
        anniversary = f"DATETIME_ADD({start}, INTERVAL ({boundaries}) MONTH)"
        months = f"({boundaries}) - IF(({anniversary}) > ({end}), 1, 0)"
        return f"CAST(FLOOR(({months}) / {calendar[interval]}) AS INT64)"
    if datatype == "timestamp":
        difference = f"TIMESTAMP_DIFF({end}, {start}, MICROSECOND)"
    else:
        difference = f"DATETIME_DIFF(DATETIME({end}), DATETIME({start}), MICROSECOND)"
    return f"CAST(FLOOR(({difference}) / {seconds[interval] * 1000000}) AS INT64)"


def _profile_group_fields(view_name, group, dimensions, groups):
    scope = f"dimension_group '{view_name}.{group['name']}'"
    duration = group.get("type", "time") == "duration"
    if group.get("type", "time") not in ("time", "duration"):
        _warn(scope, f"dimension group type '{group['type']}' has no verified mapping")
        return
    frames = (group.get("intervals") or ["second", "minute", "hour", "day", "week", "month", "quarter", "year"]
              if duration else ["raw", *(group.get("timeframes") or field_mappings.DEFAULT_TIMEFRAMES)])
    for frame in dict.fromkeys(frames):
        name = (f"{frame}s_{group['name']}" if duration else group["name"] if frame == "yesno"
                else f"{group['name']}_{frame}")
        try:
            if duration:
                sql, datatype = _profile_duration_sql(group, frame), "Integer"
            else:
                sql, datatype = field_mappings.timeframe(
                    group, frame, _PROJECT.get("settings", {}), _PROFILE.get("query_timezone"),
                    _PROFILE.get("database_timezone"))
        except (field_mappings.FieldMappingError, _Unsupported) as exc:
            _warn(scope, f"{frame}: {exc}")
            continue
        entry = {**group, "name": name, "sql": sql, "_compiled": True, "_source_group": group["name"]}
        field = _build_field(view_name, entry, name, datatype, scope, dimensions, groups)
        if field is not None:
            field["dimension"]["is_time"] = not duration
            yield field, name


def _duration_fields(view_name, group, dimensions, groups, taken):
    """One Integer field per interval of a duration dimension_group: the number of
    whole intervals from sql_start to sql_end, counted on dates (the query timezone
    is assumed to be UTC)."""
    scope = f"dimension_group '{view_name}.{group['name']}'"
    start, end = group.get("sql_start"), group.get("sql_end")
    if not start or not end:
        _warn(scope, "duration needs sql_start and sql_end; skipping")
        return []
    fields = []
    for interval in group.get("intervals") or ["day"]:
        unit = _DURATION_UNITS.get(interval)
        if unit is None:
            _warn(scope, f"interval '{interval}' has no Ossie form; skipping")
            continue
        field_name = f"{group['name']}_{interval}s"
        if field_name in taken:
            continue
        sql = f"DATE_DIFF(DATE({end}), DATE({start}), {unit})"
        field = _build_field(view_name, {"name": field_name, "sql": sql}, field_name, "Integer", scope,
                             dimensions, groups)
        if field is not None:
            fields.append(field)
    return fields


def _convert_dimension_group(view_name, group, dimensions, groups, taken):
    """Converts one LookML dimension_group to a single temporal Ossie field,
    or None (with a warning) if it has no Ossie form."""
    name = group["name"]
    scope = f"dimension_group '{view_name}.{name}'"
    if group.get("type", "time") != "time":
        _warn(scope, f"type '{group['type']}' has no Ossie form; skipping")
        return None
    lookml_datatype = group.get("datatype", "timestamp")  # Looker's default
    datatype = _GROUP_DATATYPES.get(lookml_datatype)
    if datatype is None:
        _warn(scope, f"datatype '{lookml_datatype}' stores a number, not a "
                     "temporal value; skipping")
        return None
    field = _build_field(view_name, group, None, datatype, scope, dimensions, groups)
    if field is not None:
        field["name"] = _group_field_name(group["name"], field, taken)
    return field


def _group_field_name(group_name, field, taken):
    """Names the Ossie field for a dimension_group.

    The group name itself (`created`) would read as a different thing than a
    timestamp, so the field takes the name of the column the group reads
    (`created_at`) when its SQL is a plain column. This also round-trips with
    ossie_to_lookml, which turns field `order_date` into group `order` over
    `${TABLE}.order_date`.

    Otherwise (computed SQL, or a column name another field already uses) it
    falls back to `<group>_raw`, Looker's own name for the group's raw value.
    Open for review: other naming schemes are easy to swap in here.
    """
    sql = field["expression"]["dialects"][0]["expression"]
    if _is_identifier(sql) and not sql.startswith("`") and sql not in taken:
        return sql
    return f"{group_name}_raw"


def _build_field(view_name, entry, name, datatype, scope, dimensions, groups, wrap=None):
    """Builds an Ossie field from a dimension or dimension_group, resolving
    its SQL. `wrap` is a format string applied to the SQL (e.g. "DATE({})").
    Returns None (with a warning) if the SQL has no Ossie form."""
    try:
        sql = _resolve_sql(view_name, entry, dimensions, groups, ())
    except _Unsupported as e:
        _warn(scope, f"{e}; skipping")
        return None
    if wrap:
        sql = wrap.format(sql)
    try:
        tree = _parse_lookml_sql(sql)
    except sqlglot.errors.ParseError:
        _warn(scope, f"SQL '{sql}' could not be parsed; skipping")
        return None

    # A LookML dimension can be grouped and filtered by, which is what
    # Ossie's `dimension` marks. Fields added for measure columns are not.
    field = {
        "name": name,
        "expression": _expression_dialects(sql, tree),
        "dimension": {"is_time": datatype in _TEMPORAL_DATATYPES},
    }
    if datatype is not None:
        field["datatype"] = datatype
    for key in ("label", "description"):
        if key in entry:
            field[key] = entry[key]
    power_bi, lookml = _presentation(entry, "description" in field)
    if power_bi or lookml:
        field["nonportable_extensions"] = _extensions(power_bi, lookml, {})
    if _PROFILE:
        _keep_lookml(field, {"source_name": entry.get("_source_group", entry["name"]),
                            "source_kind": "dimension_group" if "_source_group" in entry else "dimension"})
    return field


def _parse_lookml_sql(sql):
    if not _PROFILE:
        return sqlglot.parse_one(sql, read="bigquery")
    trees = sqlglot.parse(sql, read="bigquery")
    if len(trees) != 1 or trees[0] is None:
        raise sqlglot.errors.ParseError("Expected one nonempty expression")
    return trees[0]


def _resolve_sql(view_name, entry, dimensions, groups, path):
    """Returns the SQL of a dimension or dimension_group with every LookML
    substitution replaced, so it reads as a plain expression over the view's
    columns.

    `path` is the chain of names being resolved, to catch cycles.
    Raises _Unsupported for references Ossie cannot express.
    """
    name = entry["name"]
    if name in path:
        raise _Unsupported(f"circular reference {' -> '.join(path + (name,))}")

    # A dimension without `sql` reads the column of the same name.
    sql = entry.get("sql", f"${{TABLE}}.{name}").strip()
    if _PROFILE and not entry.get("_compiled"):
        try:
            sql, _ = field_mappings.dimension(
                entry, _PROJECT.get("settings", {}), _PROFILE.get("query_timezone"),
                _PROFILE.get("database_timezone"))
        except field_mappings.FieldMappingError as exc:
            raise _Unsupported(str(exc)) from exc
    if not _PROFILE:
        sql = _render_liquid(sql)
    if "{%" in sql or "{{" in sql:
        raise _Unsupported("Liquid templating has no Ossie form")

    def substitute(match):
        ref = match.group(1).strip()
        if ref == "TABLE":
            return "${TABLE}"  # handled below, with the column after it
        parts = ref.split(".")
        if len(parts) == 2 and parts[0] == view_name:
            parts = parts[1:]  # ${this_view.field} is ${field}
        if len(parts) != 1:
            raise _Unsupported(f"'${{{ref}}}' references another view or a "
                               f"field property")
        target = _lookup(parts[0], dimensions, groups)
        inner = _resolve_sql(view_name, target, dimensions, groups, path + (name,))
        # Parenthesize so the inlined SQL keeps its precedence.
        return inner if _is_identifier(inner) else f"({inner})"

    sql = _SUBSTITUTION.sub(substitute, sql)
    # ${TABLE}.col is the source column `col`, which is what a bare name
    # means in an Ossie field expression.
    sql = sql.replace("${TABLE}.", "")
    if "${TABLE}" in sql:
        raise _Unsupported("'${TABLE}' is used without a column")
    return sql


def _lookup(ref, dimensions, groups):
    """Returns the dimension, or the dimension_group, that `${ref}` reads.

    A group is referenced by timeframe (`${created_date}`). The timeframe's
    expression is built by _timeframe_sql; a timeframe without an Ossie form
    (the fiscal ones) is reported.
    """
    if _PROFILE and "::" in ref:
        base, target_type = ref.rsplit("::", 1)
        if target_type not in ("date", "datetime"):
            raise _Unsupported(f"unsupported typed reference '{ref}'")
        try:
            for group_name in sorted(groups, key=len, reverse=True):
                if base.startswith(group_name + "_"):
                    group = groups[group_name]
                    frame = base[len(group_name) + 1:]
                    if group.get("type", "time") != "time" or (
                            frame != "raw" and frame not in (group.get("timeframes") or field_mappings.DEFAULT_TIMEFRAMES)):
                        raise _Unsupported(f"typed reference '{ref}' names an undeclared timeframe")
                    sql = field_mappings.typed_timeframe(
                        group, frame, target_type, _PROJECT.get("settings", {}),
                        _PROFILE.get("query_timezone"), _PROFILE.get("database_timezone"))
                    return {"name": ref, "sql": sql, "_compiled": True}
            target = dimensions.get(base)
            if target and target.get("type", "").startswith("date"):
                kind = target["type"]
                sql = field_mappings.typed_timeframe(
                    target, "date" if kind == "date" else kind[5:], target_type, _PROJECT.get("settings", {}),
                    _PROFILE.get("query_timezone"), _PROFILE.get("database_timezone"))
                return {"name": ref, "sql": sql, "_compiled": True}
        except field_mappings.FieldMappingError as exc:
            raise _Unsupported(str(exc)) from exc
        raise _Unsupported(f"typed reference '{ref}' must name a supported temporal field")
    if ref in dimensions:
        if _PROFILE:
            dimension = dimensions[ref]
            kind = dimension.get("type", "string")
            if not (dimension.get("case") or kind in _VALUE_TYPES | {"date", "tier", "bin", "location"}
                    or kind.startswith("date_")):
                raise _Unsupported(f"referenced dimension '{ref}' has unsupported type '{kind}'")
        return dimensions[ref]
    if _PROFILE:
        for group in groups.values():
            if group.get("type") == "duration":
                for interval in group.get("intervals") or ["second", "minute", "hour", "day", "week", "month", "quarter", "year"]:
                    if ref == f"{interval}s_{group['name']}":
                        return {"name": ref, "sql": _profile_duration_sql(group, interval), "_compiled": True}
            if ref == group["name"] and "yesno" in group.get("timeframes", []):
                return {"name": ref, "sql": f"({group.get('sql', '${TABLE}.' + ref)}) IS NOT NULL",
                        "_compiled": True}
    # Longest group name first, so `created_at_raw` prefers group `created_at`.
    for group in sorted(groups, key=len, reverse=True):
        if ref.startswith(f"{group}_"):
            timeframe = ref[len(group) + 1:]
            if _PROFILE:
                if groups[group].get("type", "time") != "time" or (
                        timeframe != "raw" and timeframe not in (
                            groups[group].get("timeframes") or field_mappings.DEFAULT_TIMEFRAMES)):
                    raise _Unsupported(f"reference '{ref}' names an undeclared timeframe")
                try:
                    sql, _ = field_mappings.timeframe(
                        groups[group], timeframe, _PROJECT.get("settings", {}),
                        _PROFILE.get("query_timezone"), _PROFILE.get("database_timezone"))
                except field_mappings.FieldMappingError as exc:
                    raise _Unsupported(str(exc)) from exc
                return {"name": ref, "sql": sql, "_compiled": True}
            if timeframe == "raw":
                return groups[group]
            sql = _timeframe_sql(groups[group], timeframe)
            if sql is not None:
                return {"name": ref, "sql": sql}
            raise _Unsupported(
                f"references '${{{ref}}}', the '{timeframe}' timeframe of "
                f"dimension_group '{group}', which has no Ossie form"
            )
    raise _Unsupported(f"references '${{{ref}}}', which is not a dimension of this view")


# Looker's default timeframes for a dimension_group, and the BigQuery truncation that
# each derived timeframe applies to the group's date. Weeks start on Sunday, as the
# project's `week_start_day: sunday` says.
_DEFAULT_TIMEFRAMES = ["raw", "time", "date", "week", "month", "quarter", "year"]
_TIMEFRAME_TRUNC = {"week": "WEEK(SUNDAY)", "month": "MONTH", "quarter": "QUARTER", "year": "YEAR"}


def _timeframe_sql(group, timeframe):
    """SQL for one timeframe of a dimension_group, or None if it has no Ossie form.

    A timestamp's date is DATE(sql), in UTC (the query timezone is assumed to be UTC).
    """
    base = group.get("sql", f"${{TABLE}}.{group['name']}")
    if timeframe in ("raw", "time"):
        return base
    if group.get("datatype") != "date":
        base = f"DATE({base})"
    if timeframe == "date":
        return base
    if timeframe in _TIMEFRAME_TRUNC:
        return f"DATE_TRUNC({base}, {_TIMEFRAME_TRUNC[timeframe]})"
    return None


def _group_timeframes(group):
    return [t for t in (group.get("timeframes") or _DEFAULT_TIMEFRAMES) if t != "raw"]


def _is_identifier(sql):
    return re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*|`[^`]+`", sql) is not None


# Liquid is rendered with assumed values, not with the user's query-time selections:
# a condition block is taken as unfiltered (TRUE), and a parameter takes its default.
_LIQUID_PARAMETERS: dict[str, str] = {}
_LIQUID_CONDITION = re.compile(r"\{%-?\s*condition\s[^%]*-?%\}.*?\{%-?\s*endcondition\s*-?%\}", re.S)
_LIQUID_PARAMETER = re.compile(r"\{%-?\s*parameter\s+(\w+)\s*-?%\}")
_LIQUID_ASSIGN = re.compile(r"\{%-?\s*assign\s+(\w+)\s*=\s*(.*?)\s*-?%\}", re.S)
_LIQUID_VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")
# An innermost if block (its body holds no other if), with its elsif/else branches.
_LIQUID_IF_BLOCK = re.compile(r"\{%-?\s*if\s+(.*?)\s*-?%\}((?:(?!\{%-?\s*if\s).)*?)\{%-?\s*endif\s*-?%\}", re.S)
_LIQUID_BRANCH = re.compile(r"\{%-?\s*(elsif|else)\b\s*(.*?)\s*-?%\}", re.S)
_LIQUID_COMPARE = re.compile(r"([\w.]+)\s*==\s*'([^']*)'")


def _parameter_name(ref):
    return ref[: -len("._parameter_value")] if ref.endswith("._parameter_value") else ref


def _render_liquid(sql):
    """Renders the Liquid this converter can assume a value for. Anything else is
    left in place, so the caller still reports it.

    Conditions are `parameter == 'value'` (parameter defaults are used); a block
    whose condition cannot be decided is left alone. `{% condition %}` blocks are
    unfiltered (TRUE), and `{% assign %}` variables are substituted.
    """
    sql = _LIQUID_CONDITION.sub("TRUE", sql)
    variables = {}
    for match in _LIQUID_ASSIGN.finditer(sql):
        variables[match.group(1)] = match.group(2).strip().strip("'\"")
    sql = _LIQUID_ASSIGN.sub("", sql)
    sql = _LIQUID_VARIABLE.sub(lambda m: variables.get(m.group(1), m.group(0)), sql)

    def choose(match):
        # The first branch is the `if`; elsif/else follow in order.
        condition, body = match.group(1), match.group(2)
        pieces = _LIQUID_BRANCH.split(body)
        branches = [(condition, pieces[0])]
        for i in range(1, len(pieces), 3):
            kind, cond, text = pieces[i], pieces[i + 1], pieces[i + 2]
            branches.append((cond if kind == "elsif" else None, text))
        for cond, text in branches:
            if cond is None:
                return text
            compare = _LIQUID_COMPARE.fullmatch(cond.strip())
            if compare is None:
                return match.group(0)
            name = _parameter_name(compare.group(1))
            if name not in _LIQUID_PARAMETERS:
                return match.group(0)
            if _LIQUID_PARAMETERS[name] == compare.group(2):
                return text
        return ""

    while True:
        rendered = _LIQUID_IF_BLOCK.sub(choose, sql)
        if rendered == sql:
            break
        sql = rendered
    return _LIQUID_PARAMETER.sub(
        lambda m: f"'{_LIQUID_PARAMETERS[m.group(1)]}'" if m.group(1) in _LIQUID_PARAMETERS else m.group(0),
        sql)


def _register_parameters(views):
    """Records each LookML parameter's default (or first allowed value) for _render_liquid."""
    _LIQUID_PARAMETERS.clear()
    for view in views.values():
        for param in view.get("parameters", []):
            allowed = param.get("allowed_value") or [{}]
            default = param.get("default_value", allowed[0].get("value"))
            if default is not None:
                _LIQUID_PARAMETERS.setdefault(param["name"], str(default))


# ---------------------------------------------------------------------------
# Measures
# ---------------------------------------------------------------------------

def _median(value):
    """Exact median as BigQuery SQL: ARRAY_AGG sorts the non-NULL values; the median
    is the middle one, or the mean of the two middle ones. Empty input gives NULL."""
    array = f"ARRAY_AGG(({value}) IGNORE NULLS ORDER BY ({value}))"
    count = f"ARRAY_LENGTH({array})"
    lower = f"{array}[SAFE_OFFSET(DIV({count} - 1, 2))]"
    upper = f"{array}[SAFE_OFFSET(DIV({count}, 2))]"
    return f"(({lower} + {upper}) / 2)"


def _sum_distinct(value, key):
    """Looker's sum_distinct as BigQuery SQL: each distinct key contributes once.

    Each key gets a 64-bit fingerprint F, so a (value, key) pair sums to
    round(value * scale) + F. SUM(DISTINCT ...) over those pairs, minus the
    fingerprints summed once per key, is the sum over keys; NUMERIC keeps it exact.
    Assumes a key has one value, as Looker's sql_distinct_key does.
    """
    scale = 1000000
    fingerprint = f"CAST(FARM_FINGERPRINT(CAST({key} AS STRING)) AS NUMERIC)"
    present = f"({value}) IS NOT NULL"
    total = f"SUM(DISTINCT CASE WHEN {present} THEN CAST(ROUND(({value}) * {scale}) AS NUMERIC) + {fingerprint} END)"
    offsets = f"SUM(DISTINCT CASE WHEN {present} THEN {fingerprint} END)"
    return f"(({total} - {offsets}) / {scale})"


def _average_distinct(value, key):
    """Looker's average_distinct: the sum over distinct keys divided by their count."""
    present = f"({value}) IS NOT NULL"
    keys = f"COUNT(DISTINCT CASE WHEN {present} THEN {key} END)"
    return f"({_sum_distinct(value, key)} / NULLIF({keys}, 0))"


class _MetricBuilder:
    """Converts the measures of one view to Ossie metrics.

    Ossie metric expressions reference the dataset's fields, never its source
    columns. A measure over `${TABLE}.col` uses the field that reads `col`;
    if there is none, a field for `col` is added to the dataset (only once the
    measure converts, so a skipped measure leaves no stray field).

    A measure that reads only its own view becomes a dataset-scoped metric
    over bare field names. One that reads another view is set aside in
    `deferred`; given the explore's builders (`explore`), `convert` turns it
    into a model-scoped metric over `dataset.field`.
    """

    def __init__(self, view_name, dataset, measures, dimensions, groups, fields, ref_names):
        self.view_name = view_name
        self.dataset = dataset
        self.alias = dataset["name"]
        self.measures = measures
        self.dimensions = dimensions
        self.groups = groups
        self.fields = fields          # the dataset's fields; added to in place
        self.ref_names = ref_names    # LookML reference -> Ossie field name
        self.by_column = {}           # column SQL -> name of the field reading it
        for field in fields:
            sql = field["expression"]["dialects"][0]["expression"]
            if _is_identifier(sql):
                self.by_column.setdefault(sql, field["name"])
        self.taken = {f["name"] for f in fields} | set(measures) | set(dimensions) | set(groups)
        self.deferred = []            # (measure, reason) for measures reading other views
        self._distinct_parts = {}     # (alias, measure) -> ("sum"|"average", value, key) SQL
        self.count_base = None        # base view when COUNT(*) over joins equals its rows
        self.fanout_risk = False
        self.typed_columns = {}

    def convert(self, measure, explore=None):
        """Returns the Ossie metric for `measure`, or None. Without `explore`
        it is dataset-scoped, and a measure reading another view is deferred;
        with `explore` ({alias: builder}) it is model-scoped."""
        name = measure["name"]
        scope = f"measure '{self.view_name}.{name}'"
        new_fields = {}  # builder -> {column SQL: field name}, added if the measure converts
        try:
            sql = self._expression(measure, (), new_fields, explore)
        except _CrossView as e:
            if explore is None:
                self.deferred.append((measure, str(e)))
                return None
            _warn(scope, f"{e}; skipping")
            return None
        except _Unsupported as e:
            _warn(scope, f"{e}; skipping")
            return None
        try:
            tree = _parse_lookml_sql(sql)
        except sqlglot.errors.ParseError:
            _warn(scope, f"SQL '{sql}' could not be parsed; skipping")
            return None

        numeric = {(c.table, c.name) for agg in tree.find_all(exp.Sum, exp.Avg)
                   for c in [agg.this.unnest()] if isinstance(c, exp.Column)}
        for builder, columns in new_fields.items():
            builder._add_fields(columns, numeric)

        metric = {"name": name, "expression": _expression_dialects(sql, tree)}
        if explore is not None and self.count_base is not None:
            metric["_count_base"] = self.count_base  # used by _add_dax, then removed
        parts = self._distinct_parts.pop((self.alias, name), None)
        if parts is not None:
            metric["_distinct_parts"] = parts  # used by _add_dax, then removed
        if measure.get("type") in _INTEGER_MEASURES:
            metric["datatype"] = "Integer"
        if _PROFILE:
            datatype = {"number": "Decimal", "yesno": "Boolean", "string": "String", "list": "String"}.get(
                measure.get("type", "string"))
            if datatype:
                metric["datatype"] = datatype
            metric.pop("_count_base", None)
            metric.pop("_distinct_parts", None)
        if "description" in measure:
            metric["description"] = measure["description"]
        return metric

    def _add_fields(self, columns, numeric=frozenset()):
        """Adds a field per column. A column a metric sums or averages directly is a number."""
        for column, field_name in columns.items():
            field = {
                "name": field_name,
                "expression": _expression_dialects(
                    column, sqlglot.parse_one(column, read="bigquery")),
            }
            if ("", field_name) in numeric or (self.alias, field_name) in numeric:
                field["datatype"] = "Decimal"
            if column in self.typed_columns:
                field["datatype"] = self.typed_columns[column]
            self.fields.append(field)
            self.by_column[column] = field_name
            self.taken.add(field_name)
        if self.fields:
            self.dataset["fields"] = self.fields

    def _ref(self, field, explore):
        """How a metric names one of this view's fields."""
        return f"{self.alias}.{field}" if explore is not None else field

    def _expression(self, measure, path, new_fields, explore):
        """Returns the SQL for a measure, over field names."""
        name = measure["name"]
        if (self.alias, name) in path:
            chain = " -> ".join(n for _, n in path + ((self.alias, name),))
            raise _Unsupported(f"circular reference {chain}")
        path = path + ((self.alias, name),)
        lookml_type = measure.get("type", "string" if _PROFILE else None)
        sql = measure.get("sql", "").strip()
        if _PROFILE:
            if self.fanout_risk and lookml_type not in (
                    "count", "count_distinct", "min", "max", "list", "number", "string", "yesno", "date"):
                raise _Unsupported("this metric can fan out across joins; symmetric aggregation is not represented")
            if lookml_type in ("sum_distinct", "average_distinct", "median_distinct", "percentile_distinct"):
                raise _Unsupported("key-distinct aggregation requires deduplication at query grain; no exact core mapping")
            if lookml_type in ("running_total", "percent_of_total", "percent_of_previous", "period_over_period"):
                raise _Unsupported("query-dependent calculation requires selected grain, ordering, or comparison period")
            if lookml_type == "list":
                if _filter_entries(measure):
                    raise _Unsupported("LookML list measures do not support filters")
                field = measure.get("list_field")
                if not field or sql:
                    raise _Unsupported("list requires list_field and must not supply sql")
                value = self._substitute("${" + field + "}", path, new_fields, explore, set())
                return f"STRING_AGG(DISTINCT CAST({value} AS STRING), ',')"
            if lookml_type in ("median", "percentile"):
                if not sql:
                    raise _Unsupported(f"type '{lookml_type}' requires sql")
                read = set()
                value = self._substitute(sql, path, new_fields, explore, read)
                conditions = [self._filter(field, val, explore, read)
                              for field, val in _filter_entries(measure)]
                if conditions:
                    value = f"CASE WHEN {' AND '.join(conditions)} THEN {value} END"
                if lookml_type == "median":
                    return f"MEDIAN({value})"
                try:
                    percentile = Decimal(measure.get("percentile", ""))
                except (InvalidOperation, TypeError, ValueError) as exc:
                    raise _Unsupported("percentile requires a number from 0 through 100") from exc
                if not percentile.is_finite() or not 0 <= percentile <= 100:
                    raise _Unsupported("percentile requires a number from 0 through 100")
                return f"PERCENTILE_CONT({percentile / 100}) WITHIN GROUP (ORDER BY {value})"
        if lookml_type is None and sql and "${TABLE}" not in sql and "${" in sql:
            # Looker requires a type; a measure whose SQL only combines other measures is a number.
            _warn(f"measure '{self.view_name}.{name}'", "has no type; inferred as 'number' from its SQL")
            lookml_type = "number"

        if lookml_type in ("number", "string") or (_PROFILE and lookml_type in ("yesno", "date")):
            # Both are expressions over other measures; `string` is formatted text.
            if not sql:
                raise _Unsupported(f"type '{lookml_type}' without sql")
            if _filter_entries(measure):
                raise _Unsupported(f"filters on a type '{lookml_type}' measure")
            expression = self._substitute(sql, path, new_fields, explore, set(), measures=True)
            return f"COALESCE(({expression}), FALSE)" if _PROFILE and lookml_type == "yesno" else expression

        if lookml_type == "median":
            if not sql:
                raise _Unsupported("type 'median' without sql")
            if _filter_entries(measure):
                raise _Unsupported("filters on a type 'median' measure")
            read = set()
            value = self._substitute(sql, path, new_fields, explore, read)
            if len(read) > 1 and explore is None:
                raise _CrossView(f"reads {', '.join(sorted(read))}")
            if explore is not None:
                self._distinct_parts[(self.alias, name)] = ("median", value, None)
            return _median(value)

        if lookml_type == "sum_distinct":
            if not sql or not measure.get("sql_distinct_key"):
                raise _Unsupported("type 'sum_distinct' needs sql and sql_distinct_key")
            if _filter_entries(measure):
                raise _Unsupported("filters on a type 'sum_distinct' measure")
            read = set()
            value = self._substitute(sql, path, new_fields, explore, read)
            key = self._substitute(measure["sql_distinct_key"].strip(), path, new_fields, explore, read)
            if len(read) > 1 and explore is None:
                raise _CrossView(f"reads {', '.join(sorted(read))}")
            if explore is not None:
                self._distinct_parts[(self.alias, name)] = ("sum", value, key)
            return _sum_distinct(value, key)

        if lookml_type == "average_distinct":
            if not sql or not measure.get("sql_distinct_key"):
                raise _Unsupported("type 'average_distinct' needs sql and sql_distinct_key")
            if _filter_entries(measure):
                raise _Unsupported("filters on a type 'average_distinct' measure")
            read = set()
            value = self._substitute(sql, path, new_fields, explore, read)
            key = self._substitute(measure["sql_distinct_key"].strip(), path, new_fields, explore, read)
            if len(read) > 1 and explore is None:
                raise _CrossView(f"reads {', '.join(sorted(read))}")
            if explore is not None:
                self._distinct_parts[(self.alias, name)] = ("average", value, key)
            return _average_distinct(value, key)

        read = {self.alias}
        inner = None
        if lookml_type == "count":
            body = "COUNT(*)" if explore is None else self._count_rows(explore)
        elif lookml_type in _AGGREGATES:
            if not sql:
                raise _Unsupported(f"type '{lookml_type}' without sql")
            read = set()
            inner = self._substitute(sql, path, new_fields, explore, read)
            body = _AGGREGATES[lookml_type].format(inner)
        else:
            raise _Unsupported(f"type '{lookml_type}' has no Ossie form")

        conditions = [self._filter(field, value, explore, read)
                      for field, value in _filter_entries(measure)]
        if conditions:
            predicate = " AND ".join(conditions)
            if len(read) > 1:
                # Ossie's FILTER predicate may read only the aggregate's dataset. Moving
                # the predicate into the aggregate as CASE gives the same result for
                # these aggregates, because NULLs are ignored.
                if lookml_type == "count":
                    return f"COUNT(DISTINCT CASE WHEN {predicate} THEN {self._count_key(explore)} END)"
                return _AGGREGATES[lookml_type].format(f"CASE WHEN {predicate} THEN {inner} END")
            body = f"{body} FILTER (WHERE {predicate})"
        return body

    def _count_key(self, explore):
        """The key a count over a model-scoped metric counts. COUNT(*) there would
        count joined rows, which a fanning join multiplies; Looker counts the view's
        primary keys."""
        keys = self.dataset.get("primary_key")
        if not keys:
            raise _Unsupported(f"count of view '{self.alias}' in a metric across "
                               "views needs its primary key")
        return self._ref(keys[0], explore)

    def _count_rows(self, explore):
        if not self.dataset.get("primary_key"):
            if _PROFILE and len(explore) > 1:
                raise _Unsupported("count across joined datasets requires a declared primary key")
            # Looker counts rows when the view has no primary key; joined rows may repeat.
            if self.count_base is None:
                _warn(f"view '{self.alias}'", "count without a primary key is COUNT(*) across joins; "
                                              "a fanning join can count rows more than once")
            return "COUNT(*)"
        return f"COUNT(DISTINCT {self._count_key(explore)})"

    def _substitute(self, sql, path, new_fields, explore, read, measures=False):
        """Replaces LookML substitutions in a measure's SQL with field names,
        and, when `measures` is set (type: number), `${measure}` with that
        measure's SQL. Adds the aliases it reads to `read`."""
        if not _PROFILE:
            sql = _render_liquid(sql)
        if "{%" in sql or "{{" in sql:
            raise _Unsupported("Liquid templating has no Ossie form")

        def column(match):
            read.add(self.alias)
            return self._ref(self._column_field(match.group(1), new_fields), explore)

        sql = (_NESTED_TABLE_COLUMN if _PROFILE else _TABLE_COLUMN).sub(column, sql)

        def substitute(match):
            ref = match.group(1).strip()
            if ref == "TABLE":
                raise _Unsupported("'${TABLE}' is used without a column")
            parts = ref.split(".")
            if len(parts) == 2 and parts[0] in (self.view_name, self.alias):
                parts = parts[1:]
            if len(parts) == 2:
                return self._other_view(parts, path, new_fields, explore, read, measures)
            if len(parts) != 1:
                raise _Unsupported(f"'${{{ref}}}' references a field property")
            return self._own(parts[0], path, new_fields, explore, read, measures)

        return _SUBSTITUTION.sub(substitute, sql)

    def _own(self, target, path, new_fields, explore, read, measures):
        """Resolves `${target}` in this view."""
        if _PROFILE and "::" in target:
            entry = _lookup(target, self.dimensions, self.groups)
            sql = _resolve_sql(self.view_name, entry, self.dimensions, self.groups, ())
            self.typed_columns[sql] = "Date" if target.endswith("::date") else "DateTime"
            read.add(self.alias)
            return self._ref(self._column_field(sql, new_fields), explore)
        if measures and target in self.measures:
            if _PROFILE and self.measures[target].get("type") == "list":
                raise _Unsupported("LookML list measures cannot be referenced by another measure")
            inner = self._expression(self.measures[target], path, new_fields, explore)
            return inner if _is_atom(inner) else f"({inner})"
        if target in self.ref_names:
            read.add(self.alias)
            return self._ref(self.ref_names[target], explore)
        if target in self.measures:
            raise _Unsupported(f"'${{{target}}}' is a measure inside an aggregate")
        _lookup(target, self.dimensions, self.groups)  # raises the reason
        raise _Unsupported(f"references '${{{target}}}', which was skipped")

    def _other_view(self, parts, path, new_fields, explore, read, measures):
        """Resolves `${view.target}` for another view of the explore."""
        alias, target = parts
        if target.startswith("_"):
            raise _Unsupported(f"'${{{alias}.{target}}}' references a field property")
        if explore is None:
            raise _CrossView(f"reads view '{alias}'")
        other = explore.get(alias)
        if other is None:
            raise _Unsupported(f"reads view '{alias}', which the explore does not join")
        return other._own(target, path, new_fields, explore, read, measures)

    def _column_field(self, column, new_fields):
        """Returns the name of the field that reads `column`, planning a new
        one if no field does."""
        planned = new_fields.setdefault(self, {})
        if column in self.by_column:
            return self.by_column[column]
        if column in planned:
            return planned[column]
        base = column.strip("`")
        if not _is_identifier(base):
            if not _PROFILE:
                raise _Unsupported(f"column {column} is not a valid field name")
            base = "source_column"
        taken = self.taken | set(planned.values())
        name = base if base not in taken else _unique(f"{base}_value", taken)
        planned[column] = name
        return name

    def _filter(self, field, value, explore, read):
        """Translates one `field: "value"` filter to a SQL condition."""
        ref = field.split(".")
        if len(ref) == 2 and ref[0] in (self.view_name, self.alias):
            ref = ref[1:]
        if len(ref) == 2:
            if explore is None:
                raise _CrossView(f"filters on view '{ref[0]}'")
            other = explore.get(ref[0])
            if other is None:
                raise _Unsupported(f"filters on view '{ref[0]}', which the explore does not join")
            return other._filter(ref[1], value, explore, read)
        if _PROFILE and len(ref) == 1 and ref[0] in self.ref_names:
            _check_temporal_filter(ref[0], self.dimensions, self.groups, value)
            converted_name = self.ref_names[ref[0]]
            converted_field = next(f for f in self.fields if f["name"] == converted_name)
            filter_type = converted_field.get("datatype")
            if filter_type:
                read.add(self.alias)
                return _filter_condition(converted_name, filter_type, value,
                                         self.alias if explore is not None else None)
        if len(ref) != 1 or ref[0] not in self.dimensions or ref[0] not in self.ref_names:
            raise _Unsupported(f"filter on '{field}', which is not a converted "
                               f"dimension of this view")
        read.add(self.alias)
        dim = self.dimensions[ref[0]]
        table = self.alias if explore is not None else None
        return _filter_condition(self.ref_names[ref[0]], dim.get("type", "string"), value, table)


def _check_temporal_filter(name, dimensions, groups, value):
    if value.strip().upper() in ("NULL", "-NULL", "NOT NULL"):
        return
    entry = dimensions.get(name)
    if entry is not None:
        kind = entry.get("type", "string")
        if kind != "date" and not kind.startswith("date_"):
            return
        frame = "date" if kind == "date" else kind[5:]
    else:
        matches = [group for group in groups.values()
                   if group.get("type", "time") == "time" and name.startswith(group["name"] + "_")]
        if not matches:
            return
        entry = max(matches, key=lambda group: len(group["name"]))
        frame = name[len(entry["name"]) + 1:]
    if frame in {"week", "month", "quarter", "fiscal_quarter", *field_mappings._FORMATS} - {
            "day_of_week", "month_name", "time_of_day"} or any(
                frame.startswith(unit) and frame[len(unit):].isdigit() for unit in field_mappings._BUCKETS):
        raise _Unsupported("filters on formatted/coarse timeframes need dedicated time-filter lowering; use a date field")
    datatype = entry.get("datatype", "timestamp")
    if datatype not in ("date", "yyyymmdd") and (
            entry.get("convert_tz") == "no" or (frame == "raw" and datatype == "datetime")):
        query_zone, database_zone = _PROFILE.get("query_timezone"), _PROFILE.get("database_timezone")
        if query_zone is None or database_zone is None or query_zone != database_zone:
            raise _Unsupported("time filters still convert timezone with convert_tz: no; matching explicit query/database timezones are required")


def _filter_entries(measure):
    """Returns a measure's filters as (field, value) pairs. lkml reads both
    `filters: [field: "value"]` and the older `filters: { field: value: }`."""
    entries = []
    for entry in measure.get("filters__all", []):
        for item in entry if isinstance(entry, list) else [entry]:
            if "field" in item and "value" in item:
                entries.append((item["field"], item["value"]))
            else:
                entries.extend(item.items())
    return entries


def _filter_condition(field, lookml_type, value, table=None):
    """Translates a Looker filter expression to SQL over `field`.

    Only the forms whose meaning is certain are translated: exact values,
    lists, numeric comparisons, wildcards, yes/no and NULL. Anything else
    (negation, whose NULL handling Looker does not document; ranges; dates;
    escapes) raises _Unsupported, since a wrong filter is a wrong number.
    """
    column = exp.column(field, table=table)
    if _PROFILE:
        try:
            return filter_mappings.filter_sql(
                column, lookml_type, value, query_timezone=_PROFILE.get("query_timezone"),
                week_start_day=_PROJECT.get("settings", {}).get("week_start_day", "monday"))
        except filter_mappings.FilterMappingError as exc:
            raise _Unsupported(str(exc)) from exc
    text = value.strip()
    unsupported = _Unsupported(f"filter '{field}: \"{value}\"' has no exact Ossie form")

    if text.upper() == "NULL":
        return column.is_(exp.Null()).sql("bigquery")
    if text.upper() in ("-NULL", "NOT NULL"):
        return exp.not_(column.is_(exp.Null())).sql("bigquery")

    if lookml_type == "yesno":
        if text.lower() == "yes":
            return column.sql("bigquery")
        if text.lower() == "no":
            # Looker's "No" is anything not true, NULL included.
            return f"NOT COALESCE({column.sql('bigquery')}, FALSE)"
        raise unsupported

    terms = [t.strip() for t in text.split(",")]
    if lookml_type == "number":
        matches = [_NUMBER_FILTER.fullmatch(t) for t in terms]
        if not all(matches):
            raise unsupported
        if len(terms) > 1:
            if any(m.group(1) for m in matches):
                raise unsupported
            return column.isin(*(exp.Literal.number(m.group(2)) for m in matches)).sql("bigquery")
        op, number = matches[0].group(1) or "=", exp.Literal.number(matches[0].group(2))
        return f"{column.sql('bigquery')} {op} {number.sql('bigquery')}"

    if lookml_type not in ("string", "zipcode"):
        raise unsupported
    if any(t.startswith("-") or t.upper() in ("EMPTY", "NULL") or "^" in t or '"' in t
           or not t for t in terms):
        raise unsupported
    wildcard = any("%" in t or "_" in t for t in terms)
    if len(terms) > 1:
        if wildcard:
            raise unsupported
        return column.isin(*(exp.Literal.string(t) for t in terms)).sql("bigquery")
    literal = exp.Literal.string(terms[0])
    condition = column.like(literal) if wildcard else column.eq(literal)
    return condition.sql("bigquery")


def _is_atom(sql):
    """True when `sql` needs no parentheses to keep its precedence when
    inlined: a column or a single function call, such as an aggregate."""
    try:
        tree = sqlglot.parse_one(sql, read="bigquery")
    except sqlglot.errors.ParseError:
        return False
    return isinstance(tree, (exp.Column, exp.Func)) and not isinstance(tree, exp.Filter)


# ---------------------------------------------------------------------------
# Explores and joins
# ---------------------------------------------------------------------------

# Explore parameters that change query results but have no Ossie form.
_EXPLORE_FILTERS = (
    "sql_always_where", "sql_always_having", "always_filter",
    "conditionally_filter", "access_filter", "sql_preamble",
)


def _explore_filter_extensions(explores):
    """Keeps each explore's filters (always_filter, sql_always_where, ...) and any
    key the converter does not read as the model's nonportable state: Ossie has no
    explore-level filters, and core semantics do not apply them."""
    entries = []
    for name, spec in explores.items():
        scope = f"explore '{name}'"
        extra = _unhandled(scope, "explore", spec)
        _register("explore", scope)
        filters = {param: spec[param] for param in _EXPLORE_FILTERS if param in spec}
        dropped = {"dropped_joins": _DROPPED_JOINS[name]} if name in _DROPPED_JOINS else {}
        if name in _ALWAYS_FILTERS:
            # The same filters on the Ossie datasets and fields, so a target can apply them.
            filters["always_filter_fields"] = _ALWAYS_FILTERS[name]
        if filters or extra or dropped:
            entries.append({"vendor_name": "LOOKML",
                            "data": {"explore": name, **filters, **dropped,
                                     **({"unhandled": extra} if extra else {})}})
    return entries


def _convert_explore(explore, views):
    """Returns (datasets, relationships, metrics) for an explore: one dataset
    per view alias in it (base view first), one relationship per join, and
    the model-scoped metrics for measures that read other views."""
    name = explore["name"]
    scope = f"explore '{name}'"

    # The base view: `from:` reads another view under the explore's name;
    # `view_name:` makes another view the base under its own name.
    if "from" in explore and _PROFILE:
        aliases = {name: explore["from"]}
    elif "from" in explore:
        # Joins and fields refer to the base by its view name, not the explore's name.
        aliases = {explore["from"]: explore["from"]}
    else:
        base = explore.get("view_name", name)
        aliases = {base: base}
    base_alias = next(iter(aliases))
    for join in explore.get("joins", []):
        aliases[join["name"]] = join.get("from", join["name"])

    datasets = []
    builders = {}  # alias -> _MetricBuilder
    ref_names = {}  # alias -> {LookML field name: Ossie field name}
    primary_keys = {}  # alias -> LookML primary key dimension name
    for alias, view_name in aliases.items():
        view = views.get(view_name)
        if view is None:
            raise OssieConversionError(
                f"Explore '{name}': view '{view_name}' is not defined in or "
                f"included by its model"
            )
        dataset, refs, builder = _convert_view(view, alias)
        if dataset is None:
            continue
        datasets.append(dataset)
        ref_names[alias] = refs
        builders[alias] = builder
        primary_keys[alias] = (dataset.get("primary_key") or [None])[0]

    if _PROFILE and "sql_always_where" in explore:
        try:
            _apply_base_predicate(explore["sql_always_where"], base_alias, builders)
        except (_Unsupported, sqlglot.errors.SqlglotError) as exc:
            _warn(scope, f"sql_always_where: {exc}")

    relationships = []
    used = set()
    for join in explore.get("joins", []):
        try:
            join_for_conversion = dict(join)
            if base_alias != name and "sql_on" in join:
                # Looker also accepts the explore's name for its base view in joins.
                join_for_conversion["sql_on"] = re.sub(
                    r"\$\{" + re.escape(name) + r"\.", "${" + base_alias + ".", join["sql_on"])
            relationship = _convert_join(join_for_conversion, base_alias, ref_names, primary_keys)
        except _Unsupported as e:
            _warn(f"join '{name}.{join['name']}'", f"{e}; skipping the relationship")
            _register("join", f"join '{name}.{join['name']}'", dropped=True)
            _DROPPED_JOINS.setdefault(name, []).append(dict(join))
            continue
        relationship_extra = _unhandled(f"join '{name}.{join['name']}'", "join", join)
        join_type = join.get("type", "left_outer")
        if join_type != "left_outer":
            # Ossie relationships have no join type; it is kept as round-trip state.
            _keep_lookml(relationship, {"join_type": join_type})
        _keep_lookml(relationship, {"unhandled": relationship_extra} if relationship_extra else {})
        _register("join", f"join '{name}.{join['name']}'")
        relationship["name"] = _unique(f"{relationship['from']}_to_{relationship['to']}", used)
        relationships.append(relationship)

    # Every measure becomes a model-scoped metric over `alias.field`, with its home table
    # recorded (Power BI needs it). Dataset-scoped metrics are dropped in explore mode.
    metrics = []
    names = set()
    for alias, builder in builders.items():
        builder.dataset.pop("metrics", None)
        builder.count_base = _exact_count_base(explore, base_alias)
        if _PROFILE and explore.get("symmetric_aggregates", "yes") != "no":
            builder.fanout_risk = _has_fanout(alias, base_alias, explore)
        for measure in builder.measures.values():
            measure_scope = f"measure '{builder.view_name}.{measure['name']}'"
            measure_extra = _unhandled(measure_scope, "measure", measure)
            metric = builder.convert(measure, explore=builders)
            _register("measure", measure_scope, dropped=metric is None)
            if metric is None:
                continue
            if metric["name"] in names:
                metric["name"] = _unique(f"{alias}_{metric['name']}", names)
            names.add(metric["name"])
            metric["nonportable_extensions"] = _extensions(
                *_presentation(measure, "description" in metric),
                {"table": alias, "name": measure["name"]})
            _keep_lookml(metric, {"unhandled": measure_extra} if measure_extra else {})
            metrics.append(metric)
    if "sql_preamble" in explore:
        _PREAMBLE_INPUTS[name] = (explore["sql_preamble"], ref_names)
    resolved = []
    for ref, value in _always_filter_pairs(explore.get("always_filter")):
        alias, _, field = ref.partition(".")
        if alias == name and alias not in ref_names:
            alias = base_alias
        if field in ref_names.get(alias, {}):
            resolved.append({"dataset": alias, "field": ref_names[alias][field], "filter": value})
    if resolved:
        _ALWAYS_FILTERS[name] = resolved
    return datasets, relationships, metrics


def _apply_base_predicate(sql, base, builders):
    builder = builders.get(base)
    if builder is None:
        raise _Unsupported("base dataset did not convert")
    known_columns = set()

    def replace(match):
        ref = match[1]
        parts = ref.split(".")
        if len(parts) == 2 and parts[0] in (base, builder.view_name):
            parts = parts[1:]
        if len(parts) != 1:
            raise _Unsupported("only base-view predicates can be pushed into the dataset source")
        target = _lookup(parts[0], builder.dimensions, builder.groups)
        resolved = _resolve_sql(builder.view_name, target, builder.dimensions, builder.groups, ())
        tree = _parse_lookml_sql(resolved)
        known_columns.update(c.name for c in tree.find_all(exp.Column) if not c.table)
        return f"({resolved})"

    predicate = _parse_lookml_sql(_SUBSTITUTION.sub(replace, sql))
    if predicate.find(exp.Query, exp.Window, exp.AggFunc, exp.Rand, exp.Uuid, exp.Anonymous) is not None:
        raise _Unsupported("predicate must be scalar and deterministic; subqueries, aggregates, windows and UDFs are not pushed down")
    for column in predicate.find_all(exp.Column):
        if column.table not in (base, builder.view_name) and (column.table or column.name not in known_columns):
            raise _Unsupported("raw predicate columns must be qualified by the base view")
        column.set("table", exp.to_identifier("_base"))
    source = builder.dataset["source"]
    table = _source_relation(source, "_base")
    builder.dataset["source"] = exp.select("*").from_(table).where(predicate).sql("bigquery")
    _keep_lookml(builder.dataset, {"applied_sql_always_where": sql})


def _has_fanout(alias, base, explore):
    graph = {}
    for join in explore.get("joins", []):
        target = join["name"]
        try:
            source = _parse_sql_on(join["sql_on"], target)[0] if "sql_on" in join else base
        except _Unsupported:
            return True
        kind = join.get("relationship", "many_to_one")
        graph.setdefault(source, []).append((target, kind not in ("many_to_one", "one_to_one")))
        graph.setdefault(target, []).append((source, kind not in ("one_to_many", "one_to_one")))
    seen = {alias}
    pending = [alias]
    for current in pending:
        for other, fans_out in graph.get(current, []):
            if other in seen:
                continue
            if fans_out:
                return True
            seen.add(other)
            pending.append(other)
    return False


def _metric_fanout_aliases(tree, risky):
    affected = set()
    for aggregate in tree.find_all(exp.AggFunc):
        if isinstance(aggregate, (exp.Min, exp.Max)):
            continue
        if isinstance(aggregate, (exp.Count, exp.GroupConcat)) and isinstance(aggregate.this, exp.Distinct):
            continue
        affected.update({c.table for c in aggregate.find_all(exp.Column)} & risky)
    return affected


def _always_filter_pairs(spec):
    """(view.field, Looker filter expression) pairs of an always_filter, in either syntax:
    `filters: [view.field: "value"]` or `filters: { field: view.field value: "value" }`."""
    pairs = []

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if "field" in node and "value" in node:
                pairs.append((str(node["field"]), str(node["value"])))
                return
            for key, value in node.items():
                if isinstance(value, (list, dict)):
                    walk(value)
                elif "." in str(key):
                    pairs.append((str(key), str(value)))

    walk(spec or {})
    return pairs


def _merge_explores(explores, views, model_name):
    """Merges every explore into one Ossie model. A dataset, relationship or
    metric that several explores share appears once. A metric name that the
    explores use for different expressions is kept for the first explore and
    prefixed with the explore's name for the others."""
    datasets, relationships, metrics = {}, {}, {}
    finals = {}  # (LookML metric name, expression) -> the name it was kept under
    rel_names = set()
    for name, spec in explores.items():
        ds_list, rel_list, metric_list = _convert_explore(spec, views)
        for dataset in ds_list:
            kept = datasets.setdefault(dataset["name"], dataset)
            if kept is dataset:
                continue
            if kept["source"] != dataset["source"]:
                _warn(f"explore '{name}'", f"'{dataset['name']}' is a different view "
                                           "than in an earlier explore; keeping the first")
                continue
            # The same view; a model-scoped metric may have added fields.
            have = {f["name"] for f in kept.get("fields", [])}
            extra = [f for f in dataset.get("fields", []) if f["name"] not in have]
            if extra:
                kept.setdefault("fields", []).extend(extra)
        for rel in rel_list:
            key = (rel["from"], rel["to"], tuple(rel["from_columns"]), tuple(rel["to_columns"]))
            if key not in relationships:
                rel["name"] = _unique(rel["name"], rel_names)
                relationships[key] = rel
        for metric in metric_list:
            base = metric["name"]
            expression_key = repr(metric["expression"])
            if (base, expression_key) in finals:
                continue
            final = base if base not in metrics else _unique(f"{name}_{base}", set(metrics))
            metric["name"] = final
            metrics[final] = metric
            finals[(base, expression_key)] = final

    model = {"version": SUPPORTED_VERSION, "name": model_name or DEFAULT_MODEL_NAME,
             "datasets": list(datasets.values())}
    if relationships:
        model["relationships"] = list(relationships.values())
    if metrics:
        model["metrics"] = list(metrics.values())
    extensions = _explore_filter_extensions(explores)
    if extensions:
        model["nonportable_extensions"] = extensions
    _add_dax(model)
    return model


def _convert_join(join, base_alias, ref_names, primary_keys):
    """Converts one join to an Ossie relationship (without its name)."""
    alias = join["name"]
    if alias not in ref_names:
        raise _Unsupported(f"view '{join.get('from', alias)}' has no Ossie dataset")
    kind = join.get("relationship", "many_to_one")  # Looker's default
    if kind not in ("many_to_one", "one_to_one", "one_to_many"):
        raise _Unsupported(f"relationship '{kind}' has no Ossie form")
    if "sql_on" in join:
        other, pairs = _parse_sql_on(join["sql_on"], alias)
    elif "foreign_key" in join:
        # foreign_key names a dimension of the base view (or view.dimension)
        # that matches the joined view's primary key.
        other, _, key = join["foreign_key"].rpartition(".")
        other = other or base_alias
        if primary_keys.get(alias) is None:
            raise _Unsupported("foreign_key needs a primary key on the joined view")
        pairs = [(key, primary_keys[alias])]
    else:
        raise _Unsupported("no sql_on or foreign_key")
    if other not in ref_names:
        raise _Unsupported(f"joins to '{other}', which is not in the explore")

    other_columns, join_columns = [], []
    for other_field, join_field in pairs:
        other_columns.append(_join_field(other, other_field, ref_names))
        join_columns.append(_join_field(alias, join_field, ref_names))

    # Ossie relationships point from the many side to the one side.
    if kind == "one_to_many":
        return {"from": alias, "to": other,
                "from_columns": join_columns, "to_columns": other_columns}
    return {"from": other, "to": alias,
            "from_columns": other_columns, "to_columns": join_columns}


def _parse_sql_on(sql_on, alias):
    """Parses `${a.x} = ${b.y} AND ...` into the other view's alias and the
    (other field, joined field) pairs. Raises _Unsupported for anything that
    is not a conjunction of equalities between the joined view and one
    other view."""
    unsupported = _Unsupported(f"sql_on '{sql_on.strip()}' is not equalities "
                               "between two views")
    # ${view.field} is LookML templating; as view.field it parses as a column.
    sql = _SUBSTITUTION.sub(lambda m: m.group(1).strip(), sql_on)
    try:
        tree = _parse_lookml_sql(sql)
    except sqlglot.errors.ParseError:
        raise unsupported
    def conjunctions(node):
        node = node.unnest()
        if isinstance(node, exp.And):
            return conjunctions(node.left) + conjunctions(node.right)
        return [node]
    conditions = conjunctions(tree)

    other, pairs = None, []
    for condition in conditions:
        if not (isinstance(condition, exp.EQ)
                and isinstance(condition.left.unnest(), exp.Column)
                and isinstance(condition.right.unnest(), exp.Column)):
            raise unsupported
        left, right = condition.left.unnest(), condition.right.unnest()
        sides = {left.table: left.name, right.table: right.name}
        if alias not in sides or len(sides) != 2:
            raise unsupported
        [this_other] = set(sides) - {alias}
        if other not in (None, this_other):
            raise unsupported
        other = this_other
        pairs.append((sides[other], sides[alias]))
    return other, pairs


def _join_field(alias, lookml_name, ref_names):
    """Returns the Ossie field a join key names, or raises _Unsupported."""
    field = ref_names[alias].get(lookml_name)
    if field is None:
        raise _Unsupported(f"key '{alias}.{lookml_name}' is not a converted "
                           "dimension (only a group's _raw timeframe can be a key)")
    return field


def _settle_column_fields(fields, ref_names):
    """Makes each field's source columns resolve to fields of the dataset.

    A field that reads a source column with its own name would refer to itself,
    so it is renamed (and LookML references to it follow). A source column that no
    field exposes becomes a plain field, so the expression can read it."""
    trees = {}
    for field in fields:
        try:
            trees[field["name"]] = sqlglot.parse_one(
                field["expression"]["dialects"][0]["expression"], read="bigquery")
        except sqlglot.errors.SqlglotError:
            continue
    names = {f["name"] for f in fields}
    for field in fields:
        tree = trees.get(field["name"])
        if tree is None or isinstance(tree, exp.Column):
            continue
        if field["name"] in {c.name for c in tree.find_all(exp.Column) if not c.table}:
            old = field["name"]
            field["name"] = _unique(f"{old}_value", names)
            # The source column keeps the old name, so it still needs a field below.
            names.discard(old)
            for key, value in ref_names.items():
                if value == old:
                    ref_names[key] = field["name"]
            names.add(field["name"])
    columns = set()
    for tree in trees.values():
        columns |= {c.name for c in tree.find_all(exp.Column) if not c.table}
    for column in sorted(columns - names):
        fields.append({"name": column, "expression": _expression_dialects(
            column, sqlglot.parse_one(column, read="bigquery"))})
        names.add(column)


def _unique(name, used):
    candidate, n = name, 2
    while candidate in used:
        candidate = f"{name}_{n}"
        n += 1
    used.add(candidate)
    return candidate


# DAX: Power BI evaluates measures and calculated columns only as DAX, and the
# Ossie-to-Power BI exporter translates little of the SQL it is given. So each
# field and metric the translator can express exactly also gets a DAX dialect.
# Anything else keeps its SQL dialects and the exporter writes BLANK() for it.

DAX_DIALECT = "DAX"

# BigQuery DATE_TRUNC units -> the first day of the period, row by row. (STARTOFMONTH and
# its kin are time-intelligence table functions: in a calculated column they read the
# whole column, so every row would get the same value.)
_DAX_TRUNC = {
    "MONTH": "DATE(YEAR({0}), MONTH({0}), 1)",
    "QUARTER": "DATE(YEAR({0}), QUARTER({0}) * 3 - 2, 1)",
    "YEAR": "DATE(YEAR({0}), 1, 1)",
}

# Ossie / BigQuery aggregate -> (scalar DAX, row-iterator DAX).
_DAX_AGGREGATES = {
    exp.Sum: ("SUM", "SUMX"),
    exp.Avg: ("AVERAGE", "AVERAGEX"),
    exp.Min: ("MIN", "MINX"),
    exp.Max: ("MAX", "MAXX"),
}

_DAX_DATE_UNITS = {"DAY", "WEEK", "MONTH", "QUARTER", "YEAR"}


class _NoDax(Exception):
    """An expression with no exact DAX form."""


def _dax_string(text):
    return '"' + text.replace('"', '""') + '"'


def _dax_table(name):
    return "'" + name.replace("'", "''") + "'"


def _dax_column(table, name):
    ident = "[" + name.replace("]", "]]") + "]"
    return ident if table is None else _dax_table(table) + ident


class _DaxTranslator:
    """Translates a BigQuery or OSSIE_SQL_2026 expression tree to DAX.

    `resolve(qualifier, name)` returns the DAX reference for a column (the
    qualifier is None for a bare name); `aggregates` says whether aggregate
    functions are allowed (they are not in a calculated column); `types(qualifier,
    name)` returns a column's Ossie datatype, or None when it is not known."""

    def __init__(self, resolve, aggregates, default_table=None, related=None, types=None):
        self.resolve = resolve
        self.aggregates = aggregates
        self.default_table = default_table  # table that COUNT(*) counts, when exact
        self.related = related  # (from table, to table) -> True for a many-to-one relationship
        self.types = types or (lambda qualifier, name: None)

    def translate(self, node):
        if isinstance(node, exp.Paren):
            return f"({self.translate(node.this)})"
        if isinstance(node, exp.Column):
            return self.resolve(node.table or None, node.name)
        if isinstance(node, exp.Literal):
            return _dax_string(node.this) if node.is_string else node.this
        if isinstance(node, exp.Boolean):
            return "TRUE()" if node.this else "FALSE()"
        if isinstance(node, exp.Null):
            return "BLANK()"
        if isinstance(node, exp.Neg):
            return f"-{self._operand(node.this)}"
        if isinstance(node, (exp.Add, exp.Sub, exp.Mul)):
            op = {exp.Add: "+", exp.Sub: "-", exp.Mul: "*"}[type(node)]
            return f"{self.translate(node.this)} {op} {self.translate(node.expression)}"
        if isinstance(node, (exp.Div, exp.SafeDivide)):
            return f"DIVIDE({self.translate(node.this)}, {self.translate(node.expression)})"
        if isinstance(node, exp.Nullif):
            value = self.translate(node.this)
            return f"IF({value} = {self.translate(node.expression)}, BLANK(), {value})"
        if isinstance(node, exp.Between):
            value = self.translate(node.this)
            return (f"AND({value} >= {self.translate(node.args['low'])}, "
                    f"{value} <= {self.translate(node.args['high'])})")
        if isinstance(node, exp.Like):
            return self._like(node)
        if isinstance(node, exp.Cast):
            return self._cast(node)
        if isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
            op = {exp.EQ: "=", exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=",
                  exp.LT: "<", exp.LTE: "<="}[type(node)]
            return f"{self.translate(node.this)} {op} {self.translate(node.expression)}"
        if isinstance(node, (exp.And, exp.Or)):
            fn = "AND" if isinstance(node, exp.And) else "OR"
            return f"{fn}({self.translate(node.this)}, {self.translate(node.expression)})"
        if isinstance(node, exp.Not):
            inner = node.this
            if isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):
                return f"NOT ISBLANK({self.translate(inner.this)})"
            return f"NOT ({self.translate(inner)})"
        if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
            return f"ISBLANK({self.translate(node.this)})"
        if isinstance(node, exp.In):
            values = ", ".join(self.translate(v) for v in node.expressions)
            return f"({self.translate(node.this)} IN {{{values}}})"
        if isinstance(node, exp.Case):
            return self._case(node)
        if isinstance(node, exp.Coalesce):
            return self._coalesce(node)
        if isinstance(node, exp.Concat):
            return " & ".join(self.translate(e) for e in node.expressions)
        if isinstance(node, exp.Upper):
            return f"UPPER({self.translate(node.this)})"
        if isinstance(node, exp.Trim):
            # DAX TRIM also collapses inner runs of spaces; BigQuery TRIM does not.
            return f"TRIM({self.translate(node.this)})"
        if isinstance(node, exp.Substring) and node.args.get("length") is not None:
            return (f"MID({self.translate(node.this)}, {self.translate(node.args['start'])}, "
                    f"{self.translate(node.args['length'])})")
        if isinstance(node, exp.Lower):
            return f"LOWER({self.translate(node.this)})"
        if isinstance(node, exp.Abs):
            return f"ABS({self.translate(node.this)})"
        if isinstance(node, exp.Round) and node.args.get("decimals") is None:
            return f"ROUND({self.translate(node.this)}, 0)"
        if isinstance(node, exp.Round):
            return f"ROUND({self.translate(node.this)}, {self.translate(node.args['decimals'])})"
        if isinstance(node, exp.Date):
            return f"INT({self.translate(node.this)})"
        if isinstance(node, exp.Format):
            return self._format_number(node)
        if isinstance(node, exp.TimeToStr):
            return self._format_date(node)
        if isinstance(node, (exp.Greatest, exp.Least)):
            return self._extreme(node)
        if isinstance(node, exp.Window):
            return self._window(node)
        if isinstance(node, exp.Subquery):
            return self._lookup(node)
        if isinstance(node, exp.Bracket):
            return self._array_element(node)
        if isinstance(node, exp.ArraySize):
            table, rows, _ = self._array_source(node.this)
            return f"COUNTROWS({rows})"
        if isinstance(node, exp.IntDiv):
            return f"TRUNC(({self.translate(node.this)}) / ({self.translate(node.expression)}))"
        if isinstance(node, exp.CurrentDate):
            return "TODAY()"
        if isinstance(node, exp.CurrentTimestamp):
            return "NOW()"
        if isinstance(node, exp.CurrentTime):
            # Power BI has no zone-aware clock; the server's clock is used.
            return "TIMEVALUE(NOW())"
        if isinstance(node, exp.DateTrunc):
            return self._date_trunc(node)
        if isinstance(node, exp.DateDiff):
            unit = self._unit(node.args.get("unit"))
            if unit not in _DAX_DATE_UNITS:
                raise _NoDax(f"DATE_DIFF unit {unit}")
            # BigQuery DATE_DIFF(a, b, unit) is a - b; DATEDIFF(start, end) is end - start.
            return (f"DATEDIFF({self.translate(node.expression)}, "
                    f"{self.translate(node.this)}, {unit})")
        if isinstance(node, exp.DateSub):
            return self._date_sub(node, sign="-")
        if isinstance(node, exp.DateAdd):
            return self._date_sub(node, sign="")
        if isinstance(node, exp.Filter):
            if not self.aggregates:
                raise _NoDax("aggregate in a calculated column")
            return self._aggregate(node)
        if isinstance(node, (exp.Count, *_DAX_AGGREGATES)):
            if not self.aggregates:
                raise _NoDax("aggregate in a calculated column")
            return self._aggregate(node)
        raise _NoDax(f"no DAX for {type(node).__name__}")

    def _case(self, node):
        branches = []
        for branch in node.args["ifs"]:
            if node.this is not None:
                # Simple CASE x WHEN v THEN r: the condition is x = v.
                cond = exp.EQ(this=node.this.copy(), expression=branch.this.copy())
            else:
                cond = branch.this
            branches.append(f"{self.translate(cond)}, {self.translate(branch.args['true'])}")
        default = node.args.get("default")
        tail = "BLANK()" if default is None or isinstance(default, exp.Null) else self.translate(default)
        return f"SWITCH(TRUE(), {', '.join(branches)}, {tail})"

    def _like(self, node):
        """LIKE patterns DAX can express exactly: a fixed-length pattern of
        literals and `_` (one character each), or a fragment between `%`
        signs. DAX text comparison ignores case, LIKE does not; that is
        documented."""
        pattern = node.expression
        if not (isinstance(pattern, exp.Literal) and pattern.is_string):
            raise _NoDax("LIKE with a non-literal pattern")
        text = pattern.this
        value = self.translate(node.this)
        if "%" not in text:
            checks = [f"LEN({value}) = {len(text)}"]
            checks += [f"MID({value}, {i + 1}, 1) = {_dax_string(ch)}"
                       for i, ch in enumerate(text) if ch != "_"]
            result = checks[-1]
            for check in reversed(checks[:-1]):
                result = f"AND({check}, {result})"
            return result
        inner = text[1:-1] if len(text) > 2 and text.startswith("%") and text.endswith("%") else None
        if inner and "%" not in inner and "_" not in inner:
            return f"CONTAINSSTRING({value}, {_dax_string(inner)})"
        if text.endswith("%") and "%" not in text[:-1] and "_" not in text[:-1]:
            prefix = text[:-1]
            return f"LEFT({value}, {len(prefix)}) = {_dax_string(prefix)}"
        if text.startswith("%") and "%" not in text[1:] and "_" not in text[1:]:
            suffix = text[1:]
            return f"RIGHT({value}, {len(suffix)}) = {_dax_string(suffix)}"
        raise _NoDax(f"LIKE pattern '{text}'")

    def _format_number(self, node):
        """FORMAT('%.Nf', x), BigQuery's fixed-decimal text. DAX FORMAT with
        a matching fixed-decimal pattern gives the same digits (rounding of
        exact .5 ties may differ)."""
        pattern = node.this
        if not (isinstance(pattern, exp.Literal) and pattern.is_string):
            raise _NoDax("FORMAT with a non-literal pattern")
        match = re.fullmatch(r"%\.(\d+)f", pattern.this)
        if not match:
            raise _NoDax(f"FORMAT pattern '{pattern.this}'")
        decimals = int(match.group(1))
        dax_format = "0" + ("." + "0" * decimals if decimals else "")
        value = self.translate(node.expressions[0])
        return f"FORMAT({value}, {_dax_string(dax_format)})"

    def _format_date(self, node):
        """FORMAT_DATE with a format built from the common specifiers."""
        value = node.this
        if isinstance(value, exp.TsOrDsToDate):
            value = value.this
        fmt = node.args.get("format")
        if not (isinstance(fmt, exp.Literal) and fmt.is_string):
            raise _NoDax("FORMAT_DATE with a non-literal format")
        tokens = {"%Y": "yyyy", "%y": "yy", "%m": "mm", "%d": "dd", "%b": "mmm", "%B": "mmmm",
                  "%a": "ddd", "%A": "dddd", "%H": "HH", "%M": "nn", "%S": "ss"}
        dax_format = ""
        text = fmt.this
        i = 0
        while i < len(text):
            if text[i] == "%":
                token = text[i:i + 2]
                if token not in tokens:
                    raise _NoDax(f"FORMAT_DATE specifier {token}")
                dax_format += tokens[token]
                i += 2
            elif text[i] in "-: ":
                dax_format += text[i]
                i += 1
            else:
                raise _NoDax(f"FORMAT_DATE literal '{text[i]}'")
        return f"FORMAT({self.translate(value)}, {_dax_string(dax_format)})"

    def _extreme(self, node):
        """GREATEST and LEAST: NULL when any argument is NULL, as in BigQuery."""
        args = [node.this, *node.expressions]
        op = ">" if isinstance(node, exp.Greatest) else "<"
        result = self.translate(args[0])
        for arg in args[1:]:
            other = self.translate(arg)
            result = (f"IF(OR(ISBLANK({result}), ISBLANK({other})), BLANK(), "
                      f"IF({other} {op} {result}, {other}, {result}))")
        return result

    def _lookup(self, node):
        """(SELECT expr FROM tbl WHERE key = value): the value of expr on the
        row whose key is `value`, from the model's table (see _lookup_datasets).
        A bare column is LOOKUPVALUE; an expression is CALCULATE over MAXX,
        which gives the same value for a unique key."""
        parts = _lookup_parts(node)
        if parts is None:
            raise _NoDax("subquery other than a single-row lookup")
        table, projected, key_col, value = parts
        key = _dax_column(table, key_col)
        dax_value = self.translate(value)
        if isinstance(projected, exp.Column):
            return f"LOOKUPVALUE({_dax_column(table, projected.name)}, {key}, {dax_value})"
        row = _DaxTranslator(lambda q, n: _dax_column(table, n), aggregates=False)
        return (f"CALCULATE(MAXX({_dax_table(table)}, {row.translate(projected)}), "
                f"{key} = {dax_value})")

    def _array_source(self, node):
        """ARRAY_AGG(x IGNORE NULLS ORDER BY x), the sorted non-NULL values of x.
        Returns (table, the rows that have a value, the value as DAX)."""
        if not self.aggregates:
            raise _NoDax("array aggregate in a calculated column")
        if isinstance(node, exp.IgnoreNulls):
            node = node.this
        if not isinstance(node, exp.ArrayAgg) or not isinstance(node.this, exp.Order):
            raise _NoDax("array expression other than ARRAY_AGG ... ORDER BY")
        order = node.this
        value = order.this
        ordered = order.expressions
        if len(ordered) != 1 or ordered[0].this.sql("bigquery") != value.sql("bigquery") \
                or ordered[0].args.get("desc"):
            raise _NoDax("ARRAY_AGG not ordered ascending by its own value")
        if isinstance(value, exp.Paren):
            value = value.this
        table = self._table(value)
        if table is None:
            raise _NoDax("ARRAY_AGG over several tables")
        dax_value = self.translate(value)
        rows = f"FILTER({_dax_table(table)}, NOT ISBLANK({dax_value}))"
        return table, rows, dax_value

    def _array_element(self, node):
        """ARRAY_AGG(...)[SAFE_OFFSET(n)]: the value at position n of the sorted
        values, from the n+1 smallest rows. BLANK() when n is out of range."""
        if not node.args.get("safe") or len(node.expressions) != 1:
            raise _NoDax("array element other than SAFE_OFFSET")
        _, rows, value = self._array_source(node.this)
        index = self.translate(node.expressions[0])
        return (f"IF(({index}) < COUNTROWS({rows}), "
                f"MAXX(TOPN(({index}) + 1, {rows}, {value}, ASC), {value}), BLANK())")

    def _window(self, node):
        """SUM(aggregate) OVER (): the aggregate over every row, that is over
        all the filters of the table, as CALCULATE(aggregate, ALL(table))."""
        if not self.aggregates:
            raise _NoDax("window function in a calculated column")
        if node.args.get("partition_by") or node.args.get("order"):
            raise _NoDax("window function with PARTITION BY or ORDER BY")
        inner = node.this
        if isinstance(inner, exp.Sum):
            inner = inner.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        table = self._table(inner)
        if table is None or not isinstance(inner, (exp.Sum, exp.Count, exp.Filter, exp.Avg,
                                                  exp.Min, exp.Max)):
            raise _NoDax("window function over a non-aggregate or several tables")
        return f"CALCULATE({self.translate(inner)}, ALL({_dax_table(table)}))"

    def _cast(self, node):
        """Numeric and date casts that DAX states exactly. BigQuery rounds
        to INT64 half away from zero, as DAX ROUND does."""
        target = node.to.sql("bigquery").upper()
        value = self.translate(node.this)
        if target in ("FLOAT64", "NUMERIC", "BIGNUMERIC"):
            return value
        if target == "INT64":
            return f"ROUND({value}, 0)"
        if target == "DATE":
            return f"INT({value})"
        if target == "TIME":
            return f"TIMEVALUE({value})"
        if target == "STRING":
            if isinstance(node.this, exp.Literal) and node.this.is_string:
                return value
            source = node.this.unnest()
            datatype = self.types(source.table or None, source.name) \
                if isinstance(source, exp.Column) else None
            if datatype == "String":
                return value
            if datatype == "Date":
                # BigQuery writes a DATE as YYYY-MM-DD.
                return f"FORMAT({value}, \"yyyy-mm-dd\")"
            if datatype in ("DateTime", "DateTimeTz", "Time"):
                raise _NoDax(f"CAST of a {datatype} to STRING")
            if datatype is None:
                # Unknown type: CONVERT keeps text as it is and writes a number's digits.
                return f"CONVERT({value}, STRING)"
            return f"FORMAT({value}, \"General Number\")"
        raise _NoDax(f"CAST to {target}")

    def _coalesce(self, node):
        args = [node.this, *node.expressions]
        result = self.translate(args[0])
        for arg in args[1:]:
            text = self.translate(arg)
            result = f"IF(ISBLANK({result}), {text}, {result})"
        return result

    def _unit(self, unit):
        if unit is None:
            raise _NoDax("missing date unit")
        if isinstance(unit, (exp.Var, exp.Literal)):
            return str(unit.name).upper()
        return unit.sql("bigquery").upper()

    def _date_trunc(self, node):
        unit = node.args["unit"]
        value = self.translate(node.this)
        if isinstance(unit, exp.WeekStart):
            day = unit.this.name.upper() if unit.this is not None else "SUNDAY"
            if day == "SUNDAY":
                return f"INT({value}) - WEEKDAY({value}, 1) + 1"
            if day == "MONDAY":
                return f"INT({value}) - WEEKDAY({value}, 2) + 1"
            raise _NoDax(f"DATE_TRUNC week start {day}")
        name = self._unit(unit)
        if name == "DAY":
            return f"INT({value})"
        if name in _DAX_TRUNC:
            return _DAX_TRUNC[name].format(value)
        raise _NoDax(f"DATE_TRUNC unit {name}")

    def _date_sub(self, node, sign):
        interval = node.expression
        if isinstance(interval, exp.Interval):
            amount = self.translate(interval.this)
            unit = self._unit(interval.args.get("unit"))
        else:
            # sqlglot reads DATE_SUB(d, 6 DAY) with the amount and unit as arguments.
            amount = interval.this if isinstance(interval, exp.Literal) else self.translate(interval)
            unit = self._unit(node.args.get("unit"))
        if unit not in {"DAY", "MONTH", "QUARTER", "YEAR"}:
            raise _NoDax(f"date arithmetic unit {unit}")
        amount = f"-{amount}" if sign == "-" else amount
        return f"DATEADD({self.translate(node.this)}, {amount}, {unit})"

    def _aggregate(self, node):
        """An aggregate, possibly under FILTER (WHERE ...) or a CASE that
        selects its rows: both become CALCULATE filters."""
        table = self._table(node)
        filters = []
        filter_nodes = []  # the conditions as parsed, to find the table they read
        if isinstance(node, exp.Filter):
            filters.append(self.translate(node.expression.this))
            filter_nodes.append(node.expression.this)
            node = node.this
        if isinstance(node, exp.Sum) and isinstance(node.this, exp.Distinct):
            # SUM(DISTINCT x) adds each distinct value once: iterate the distinct values.
            values = node.this.expressions
            if len(values) != 1:
                raise _NoDax("SUM(DISTINCT) of several values")
            value = values[0]
            if isinstance(value, exp.Case) and value.this is None and len(value.args["ifs"]) == 1 \
                    and (value.args.get("default") is None or isinstance(value.args["default"], exp.Null)):
                # SUM(DISTINCT CASE WHEN c THEN x END) is the distinct x over the rows where c holds.
                branch = value.args["ifs"][0]
                filters.append(self.translate(branch.this))
                value = branch.args["true"]
            if not isinstance(value, exp.Column) or not value.table:
                raise _NoDax("SUM(DISTINCT) of an expression without a table")
            column = self.translate(value)
            core = f"SUMX(DISTINCT({column}), {column})"
            if filters:
                core = f"CALCULATE({core}, {', '.join(filters)})"
            return core
        distinct = isinstance(node, exp.Count) and isinstance(node.this, exp.Distinct)
        arg = node.this
        if distinct:
            if len(arg.expressions) != 1:
                raise _NoDax("COUNT(DISTINCT) of several values")
            arg = arg.expressions[0]
        while isinstance(arg, exp.Case) and arg.this is None and len(arg.args["ifs"]) == 1 \
                and (arg.args.get("default") is None or isinstance(arg.args["default"], exp.Null)):
            branch = arg.args["ifs"][0]
            filters.append(self.translate(branch.this))
            filter_nodes.append(branch.this)
            arg = branch.args["true"]
        if isinstance(node, exp.Count):
            core = self._count(arg, table, distinct)
        else:
            scalar, iterator = _DAX_AGGREGATES[type(node)]
            if isinstance(arg, exp.Column):
                core = f"{scalar}({self.translate(arg)})"
            else:
                row_table = table or self._filter_table(filter_nodes)
                if row_table is None:
                    raise _NoDax("row expression without a single table")
                core = f"{iterator}({_dax_table(row_table)}, {self._row(arg, row_table)})"
        if filters:
            core = f"CALCULATE({core}, {', '.join(filters)})"
        return core

    def _count(self, arg, table, distinct):
        if distinct:
            if isinstance(arg, exp.Column):
                return f"DISTINCTCOUNTNOBLANK({self.translate(arg)})"
            raise _NoDax("COUNT(DISTINCT) of an expression")
        if isinstance(arg, exp.Star):
            table = table or self.default_table
            if table is None:
                raise _NoDax("COUNT(*) without a single table")
            return f"COUNTROWS({_dax_table(table)})"
        if isinstance(arg, exp.Column):
            return f"COUNTA({self.translate(arg)})"
        if table is None:
            raise _NoDax("row expression without a single table")
        return f"COUNTAX({_dax_table(table)}, {self._row(arg)})"

    def _row(self, node, row_table):
        """A row-level expression inside an iterator over `row_table`: no aggregates.
        A column of another table is read with RELATED when a many-to-one relationship
        leads from `row_table` to it, as RELATED requires."""
        def resolve(qualifier, name):
            if qualifier is None or qualifier == row_table:
                return self.resolve(qualifier, name)
            if self.related is not None and self.related(row_table, qualifier):
                return f"RELATED({self.resolve(qualifier, name)})"
            raise _NoDax(f"'{qualifier}.{name}' is not related to '{row_table}'")
        return _DaxTranslator(resolve, aggregates=False).translate(node)

    @staticmethod
    def _filter_table(conditions):
        """The one table that the filter conditions read, or None."""
        tables = {c.table for cond in conditions for c in cond.find_all(exp.Column) if c.table}
        return tables.pop() if len(tables) == 1 else None

    def _table(self, node):
        """The single table the node's columns come from, or None."""
        tables = {c.table for c in node.find_all(exp.Column) if c.table}
        if len(tables) == 1:
            return tables.pop()
        return None


def _parse_expression(expression):
    """The tree of a field or metric expression: BigQuery as written, else
    the ANSI or OSSIE_SQL_2026 form, which sqlglot reads with its default
    dialect (it knows FILTER)."""
    dialects = {d["dialect"]: d["expression"] for d in expression.get("dialects", [])}
    if DIALECT in dialects:
        return sqlglot.parse_one(dialects[DIALECT], read="bigquery")
    for name in (ANSI_DIALECT, OSSIE_DIALECT):
        if name in dialects:
            return sqlglot.parse_one(dialects[name])
    return None


def _lookup_parts(node):
    """(table name, projected expression, key column, key value) for a scalar
    subquery SELECT <expression> FROM table WHERE key = <value>, where the
    expression reads only the table and the value reads no column of it. None
    for any other subquery."""
    select = node.this if isinstance(node, exp.Subquery) else node
    if not isinstance(select, exp.Select) or len(select.expressions) != 1:
        return None
    projected = select.expressions[0]
    source = select.args.get("from_") or select.args.get("from")
    where = select.args.get("where")
    if source is None or where is None or list(projected.find_all(exp.Subquery)):
        return None
    table = source.this
    if not isinstance(table, exp.Table):
        return None
    condition = where.this
    if not isinstance(condition, exp.EQ):
        return None
    left, right = condition.this, condition.expression
    if not isinstance(left, exp.Column):
        left, right = right, left
    outer = [c for c in right.find_all(exp.Column) if not _inside_subquery(c, right)]
    if not isinstance(left, exp.Column) or outer:
        return None
    return table.name, projected, left.name, right


def _inside_subquery(node, root):
    """True when `node` lies inside a subquery that is `root` or inside `root`."""
    current = node.parent
    while current is not None:
        if isinstance(current, exp.Subquery):
            return True
        if current is root:
            return False
        current = current.parent
    return False


def _lookup_datasets(model):
    """Adds a dataset for each table a scalar lookup reads, with the columns the
    lookups use. Power BI resolves LOOKUPVALUE against model tables only."""
    names = {d["name"] for d in model.get("datasets", [])}
    columns = {}
    sources = {}
    items = [f for d in model.get("datasets", []) for f in d.get("fields", [])]
    items += model.get("metrics", [])
    for item in items:
        for node in _expression_trees(item):
            for sub in node.find_all(exp.Subquery):
                parts = _lookup_parts(sub)
                if parts is None:
                    continue
                table, projected, key_col, _ = parts
                sources[table] = sub.find(exp.Table).sql("bigquery").replace("`", "")
                columns.setdefault(table, set()).update(
                    {c.name for c in projected.find_all(exp.Column)} | {key_col})
    for table, cols in columns.items():
        if table in names:
            continue
        model.setdefault("datasets", []).append({
            "name": table,
            "source": sources[table],
            "fields": [{"name": c, "expression": _expression_dialects(c, sqlglot.parse_one(c, read="bigquery"))}
                       for c in sorted(cols)],
        })
        names.add(table)


def _expression_trees(item):
    """The parsed trees of a field's or metric's dialects that sqlglot reads."""
    trees = []
    for d in item.get("expression", {}).get("dialects", []):
        if d["dialect"] in (DIALECT, ANSI_DIALECT, OSSIE_DIALECT):
            try:
                trees.append(sqlglot.parse_one(d["expression"], read="bigquery"))
            except sqlglot.errors.SqlglotError:
                continue
    return trees


def _exact_count_base(explore, base_alias):
    """The base view when COUNT(*) over the explore's joined rows equals the
    base view's row count: every join is a left outer join (the LookML default)
    that matches at most one row (many_to_one or one_to_one). Else None."""
    for join in explore.get("joins", []):
        if join.get("relationship", "many_to_one") not in ("many_to_one", "one_to_one"):
            return None
        if join.get("type", "left_outer") != "left_outer":
            return None
    return base_alias


def _refuse(kind, item, reason):
    _DAX_REFUSALS.append({"kind": kind, "name": item.get("name"), "reason": reason})


_LIQUID_ASSIGN = re.compile(r"\{%-?\s*assign\s+(\w+)\s*=\s*(.*?)\s*-?%\}", re.S)
_LIQUID_CONDITION = re.compile(r"\{%-?\s*condition\s+([\w.]+)\s*-?%\}(.*?)\{%-?\s*endcondition\s*-?%\}", re.S)
_LIQUID_VALUE = re.compile(r"\{\{-?\s*([\w.]+)\s*-?\}\}")
_DECLARE = re.compile(r"DECLARE\s+(\w+)\s+\w+(?:\s+DEFAULT\s+(.+))?", re.S | re.I)
_SET_TUPLE = re.compile(r"SET\s*\(([^)]*)\)\s*=\s*(.+)", re.S | re.I)
_SET_ONE = re.compile(r"SET\s+(\w+)\s*=\s*(.+)", re.S | re.I)
_SLICER = "SELECTED_OF"  # stands in for a Looker {% condition %} block until it is translated


def _render_preamble(sql, notes):
    """Renders the Looker Liquid in a sql_preamble. Quoted assigns become constants;
    values only Looker knows at query time become NULL and are noted."""
    constants = {}

    def assign(match):
        name, value = match.group(1), match.group(2)
        if len(value) > 1 and value[0] == value[-1] == "'":
            constants[name] = value[1:-1]
        else:
            constants[name] = "NULL"
            notes.append(f"{name} = {value} is a Looker value with no conversion-time value; treated as NULL")
        return ""

    sql = _LIQUID_ASSIGN.sub(assign, sql)
    sql = _LIQUID_CONDITION.sub(lambda m: f"{_SLICER}({m.group(2).strip()}, {m.group(1)})", sql)

    def value(match):
        if match.group(1) in constants:
            return constants[match.group(1)]
        notes.append(f"{match.group(1)} is a Looker value with no conversion-time value; treated as NULL")
        return "NULL"

    return _LIQUID_VALUE.sub(value, sql)


class _PreambleTranslator(_DaxTranslator):
    """Translates a sql_preamble expression. Variables are inlined; scalar subqueries
    become MINX/MAXX over FILTER; a Looker slicer becomes CONTAINS over VALUES."""

    def __init__(self, compiler, resolve):
        super().__init__(resolve, aggregates=False)
        self.compiler = compiler

    def translate(self, node):
        if isinstance(node, exp.Column) and not node.table and node.name in self.compiler.env:
            return f"({self.compiler.env[node.name]})"
        if isinstance(node, exp.Date):
            return self._date(node.this)
        if isinstance(node, (exp.DateSub, exp.DateAdd)):
            return self._shift(node)
        if isinstance(node, exp.Coalesce):
            return self._preamble_coalesce([node.this, *node.expressions])
        if isinstance(node, exp.Subquery):
            return self.compiler.scalar(node.this)
        if isinstance(node, exp.Select):
            return self.compiler.scalar(node)
        if isinstance(node, exp.Anonymous) and node.name.upper() == _SLICER:
            value, field = node.expressions
            return self._selected(value, field)
        return super().translate(node)

    def _date(self, inner):
        if isinstance(inner, exp.Null):
            return "BLANK()"
        if isinstance(inner, exp.Literal) and inner.is_string:
            try:
                year, month, day = (int(part) for part in inner.this.split("-"))
            except ValueError:
                raise _NoDax(f"date literal '{inner.this}' is not yyyy-mm-dd")
            return f"DATE({year}, {month}, {day})"
        raise _NoDax("DATE() of a value that is not a literal")

    def _shift(self, node):
        unit = node.args.get("unit")
        if unit is None or unit.name.upper() != "DAY":
            raise _NoDax("date arithmetic in units other than DAY")
        days = int(node.expression.this) * (-1 if isinstance(node, exp.DateSub) else 1)
        value = self.translate(node.this)
        return (f"IF(ISBLANK({value}), BLANK(), "
                f"DATE(YEAR({value}), MONTH({value}), DAY({value}) + {days}))")

    def _preamble_coalesce(self, args):
        values = [v for v in (self.translate(a) for a in args) if v != "BLANK()"]
        if not values:
            return "BLANK()"
        result = values[-1]
        for value in reversed(values[:-1]):
            result = f"IF(ISBLANK({value}), {result}, {value})"
        return result

    def _selected(self, value, field):
        if not isinstance(field, exp.Column) or not field.table:
            raise _NoDax("a condition must name a view field")
        alias = field.table
        column = self.compiler.refs.get(alias, {}).get(field.name, field.name)
        dataset = self.compiler.datasets.get(alias)
        if dataset is None or column not in {f["name"] for f in dataset.get("fields", [])}:
            raise _NoDax(f"'{alias}.{field.name}' is not a field of the converted model")
        selected = _dax_column(alias, column)
        return f"CONTAINS(VALUES({selected}), {selected}, {self.translate(value)})"


class _PreambleCompiler:
    """Compiles a Looker sql_preamble (BigQuery DECLARE/SET script) into one DAX
    scalar per variable, in statement order, so each variable holds the value its
    SET gave it. Statements it cannot compile leave their variable undefined."""

    def __init__(self, datasets, refs):
        self.datasets = datasets  # dataset name -> dataset
        self.refs = refs  # view alias -> {LookML field: Ossie field}
        self.env = {}  # variable -> DAX scalar
        self.notes = []

    def run(self, sql):
        sql = re.sub(r"--[^\n]*", "", _render_preamble(sql, self.notes))
        for raw in sql.split(";"):
            stmt = raw.strip()
            if not stmt:
                continue
            try:
                self._statement(stmt)
            except (_NoDax, sqlglot.errors.SqlglotError) as exc:
                self.notes.append(f"{stmt.splitlines()[0][:60]}: {exc}; variable left undefined")

    def _statement(self, stmt):
        declare, tuple_set, single = (p.fullmatch(stmt) for p in (_DECLARE, _SET_TUPLE, _SET_ONE))
        if declare:
            default = declare.group(2)
            self.env[declare.group(1)] = "BLANK()" if default is None else self._value(default)
        elif single:
            self.env[single.group(1)] = self._value(single.group(2))
        elif tuple_set:
            names = [n.strip() for n in tuple_set.group(1).split(",")]
            rhs = tuple_set.group(2).strip()
            if rhs.startswith("(") and rhs.endswith(")"):
                rhs = rhs[1:-1]
            values = self._projections(sqlglot.parse_one(rhs, read="bigquery"))
            if len(values) != len(names):
                raise _NoDax(f"{len(names)} variables but {len(values)} values")
            self.env.update(zip(names, values))
        else:
            raise _NoDax("statement is not DECLARE or SET")

    def _value(self, sql):
        return self._translator(self._no_column).translate(sqlglot.parse_one(sql, read="bigquery"))

    def _translator(self, resolve):
        return _PreambleTranslator(self, resolve)

    @staticmethod
    def _no_column(qualifier, name):
        raise _NoDax(f"'{name}' is neither a variable nor a column of a FROM table")

    def scalar(self, select):
        values = self._projections(select)
        if len(values) != 1:
            raise _NoDax("a scalar subquery must project one value")
        return values[0]

    def _projections(self, select):
        """DAX for each projected expression of a select, as one row of values."""
        source = select.args.get("from_") or select.args.get("from")
        if source is None:
            return [self._value_of(e) for e in select.expressions]
        table = self._dataset_for(source.this, select)

        def resolve(qualifier, name):
            if qualifier not in (None, table["name"]):
                raise _NoDax(f"'{qualifier}.{name}' is outside the FROM table")
            if name not in {f["name"] for f in table.get("fields", [])}:
                raise _NoDax(f"'{name}' is not a field of '{table['name']}'")
            return _dax_column(table["name"], name)

        translator = self._translator(resolve)
        where = select.args.get("where")
        rows = _dax_table(table["name"])
        if where is not None:
            rows = f"FILTER({rows}, {translator.translate(where.this)})"
        values = []
        for expression in select.expressions:
            if isinstance(expression, (exp.Min, exp.Max, exp.Sum, exp.Avg)):
                fn = {exp.Min: "MINX", exp.Max: "MAXX", exp.Sum: "SUMX", exp.Avg: "AVERAGEX"}[type(expression)]
                values.append(f"{fn}({rows}, {translator.translate(expression.this)})")
            elif isinstance(expression, exp.Count):
                raise _NoDax("COUNT in a scalar subquery")
            else:
                values.append(f"MAXX({rows}, {translator.translate(expression)})")
        return values

    def _value_of(self, expression):
        return self._translator(self._no_column).translate(expression)

    def _dataset_for(self, table_node, select):
        source = ".".join(part for part in (table_node.catalog, table_node.db, table_node.name) if part)
        needed = {c.name for c in select.find_all(exp.Column) if not c.table and c.name not in self.env}
        candidates = [d for d in self.datasets.values()
                      if d.get("source") == source
                      and needed <= {f["name"] for f in d.get("fields", [])}]
        if len(candidates) > 1:
            candidates = [d for d in candidates if d["name"] == table_node.name]
        if len(candidates) != 1:
            raise _NoDax(f"no single dataset for '{source}' with columns {sorted(needed)}")
        return candidates[0]


def _compile_preambles(model):
    """Compiles each explore's sql_preamble into the DAX variables that window
    measures read. A variable that two explores set differently is left undefined."""
    _PREAMBLE_VARS.clear()
    datasets = {d["name"]: d for d in model.get("datasets", [])}
    for explore, (sql, refs) in _PREAMBLE_INPUTS.items():
        compiler = _PreambleCompiler(datasets, refs)
        compiler.run(sql)
        for note in compiler.notes:
            _warn(f"explore '{explore}' sql_preamble", note)
        for name, dax in compiler.env.items():
            if name in _PREAMBLE_VARS and _PREAMBLE_VARS[name] != dax:
                _PREAMBLE_VARS[name] = None
            elif name not in _PREAMBLE_VARS:
                _PREAMBLE_VARS[name] = dax


def _add_dax(model):
    """Adds a DAX dialect to every field and metric that translates exactly."""
    _compile_preambles(model)
    _lookup_datasets(model)
    datasets = {d["name"]: d for d in model.get("datasets", [])}
    dataset_fields = {name: {f["name"] for f in d.get("fields", [])}
                      for name, d in datasets.items()}
    field_types = {name: {f["name"]: f.get("datatype") for f in d.get("fields", [])}
                   for name, d in datasets.items()}
    metric_names = {m["name"] for m in model.get("metrics", [])}
    # Single-column relationships from many to one, as the Power BI export writes them.
    direct = {(r["from"], r["to"]) for r in model.get("relationships", [])
              if len(r.get("from_columns", [])) == 1 and len(r.get("to_columns", [])) == 1}
    # RELATED follows chains of many-to-one relationships, so reachability counts.
    many_to_one_sides = set(direct)
    changed = True
    while changed:
        changed = False
        for a, b in list(many_to_one_sides):
            for c, d in direct:
                if b == c and (a, d) not in many_to_one_sides:
                    many_to_one_sides.add((a, d))
                    changed = True

    def related(from_table, to_table):
        return (from_table, to_table) in many_to_one_sides

    def metric_resolver(qualifier, name):
        if qualifier is None and name in _PREAMBLE_VARS:
            if _PREAMBLE_VARS[name] is None:
                raise _NoDax(f"'{name}' is set differently by more than one sql_preamble")
            return f"({_PREAMBLE_VARS[name]})"
        if qualifier is not None and name in dataset_fields.get(qualifier, ()):
            return _dax_column(qualifier, name)
        if name in metric_names and (qualifier is None or qualifier in dataset_fields):
            return _dax_column(None, name)
        raise _NoDax(f"'{qualifier + '.' if qualifier else ''}{name}' is not a field or metric")

    for dataset in datasets.values():
        table = dataset["name"]

        def field_resolver(qualifier, name, table=table):
            if qualifier is None or qualifier == table:
                return _dax_column(None, name)
            if qualifier in dataset_fields and name in dataset_fields[qualifier] \
                    and (table, qualifier) in many_to_one_sides:
                # A many-to-one relationship from this table: RELATED reads the one side's row.
                return f"RELATED({_dax_column(qualifier, name)})"
            raise _NoDax(f"'{qualifier}.{name}' is in another table")

        def field_type(qualifier, name, table=table):
            return field_types.get(qualifier or table, {}).get(name)

        for field in dataset.get("fields", []):
            _add_dax_to(field, _DaxTranslator(field_resolver, aggregates=False, types=field_type), "field")

    def metric_type(qualifier, name):
        return field_types.get(qualifier, {}).get(name) if qualifier else None

    for metric in model.get("metrics", []):
        parts = metric.pop("_distinct_parts", None)
        count_base = metric.pop("_count_base", None)
        # Power BI measure names are unique across the model; the Ossie metric name is.
        for ext in metric.get("nonportable_extensions", []):
            if ext.get("vendor_name") == "POWER_BI":
                ext["data"]["name"] = metric["name"]
        if parts is not None:
            _add_distinct_dax(metric, parts, metric_resolver)
        else:
            _add_dax_to(metric, _DaxTranslator(metric_resolver, aggregates=True, related=related,
                                               default_table=count_base, types=metric_type), "metric")
            _add_column_average(metric, metric_resolver)


def _add_distinct_dax(metric, parts, resolver):
    """DAX for model-scoped metrics whose value is a per-row expression
    aggregated over keys or rows:

    - sum_distinct / average_distinct: each distinct key contributes once,
      through its largest value (one value per key, as sql_distinct_key assumes);
    - median: the middle value of the non-NULL rows, which DAX MEDIAN gives.

    Refuses when the value or key is not a single table's expression."""
    kind, value_sql, key_sql = parts
    expression = metric["expression"]
    if any(d["dialect"] == DAX_DIALECT for d in expression["dialects"]):
        return
    try:
        row = _DaxTranslator(resolver, aggregates=False)
        value_tree = sqlglot.parse_one(value_sql, read="bigquery")
        trees = [value_tree]
        if key_sql is not None:
            trees.append(sqlglot.parse_one(key_sql, read="bigquery"))
        tables = {c.table for tree in trees for c in tree.find_all(exp.Column)}
        if len(tables) != 1 or "" in tables:
            _refuse("metric", metric, f"{kind} over a value that does not read exactly one table")
            return
        table = _dax_table(tables.pop())
        value = row.translate(value_tree)
        keys = row.translate(trees[1]) if key_sql is not None else None
        if key_sql is not None and not isinstance(trees[1], exp.Column):
            _refuse("metric", metric, f"{kind} key is an expression, not a column")
            return
    except _NoDax as exc:
        _refuse("metric", metric, str(exc))
        return
    except sqlglot.errors.SqlglotError as exc:
        _refuse("metric", metric, f"SQL does not parse: {exc}")
        return
    rows = f"FILTER({table}, NOT ISBLANK({value}))"
    if kind == "median":
        dax = f"MEDIANX({rows}, {value})"
    else:
        grouped = f"SUMMARIZE({rows}, {keys})"
        total = f"SUMX({grouped}, CALCULATE(MAXX({table}, {value})))"
        dax = total if kind == "sum" else f"DIVIDE({total}, COUNTROWS({grouped}))"
    expression["dialects"].append({"dialect": DAX_DIALECT, "expression": dax})


def _add_column_average(metric, resolver):
    """A `type: number` measure that is a bare column has no aggregate of its
    own. The converter gives it AVERAGE, as its use of averages in the data
    implies; see the README."""
    expression = metric["expression"]
    if any(d["dialect"] == DAX_DIALECT for d in expression["dialects"]):
        return
    try:
        tree = _parse_expression(expression)
    except sqlglot.errors.SqlglotError:
        return  # _add_dax_to has recorded the parse error
    if not isinstance(tree, exp.Column):
        return
    if not tree.table:
        _refuse("metric", metric, f"column '{tree.name}' has no table")
        return
    try:
        column = resolver(tree.table, tree.name)
    except _NoDax as exc:
        _refuse("metric", metric, str(exc))
        return
    expression["dialects"].append({"dialect": DAX_DIALECT, "expression": f"AVERAGE({column})"})


def _add_dax_to(item, translator, kind):
    expression = item.get("expression")
    if not expression or any(d["dialect"] == DAX_DIALECT for d in expression["dialects"]):
        return
    try:
        tree = _parse_expression(expression)
        if tree is None:
            _refuse(kind, item, "no SQL dialect to translate")
            return
        if isinstance(tree, exp.Column):
            return  # a plain column stays a source column
        dax = translator.translate(tree)
    except _NoDax as exc:
        _refuse(kind, item, str(exc))
        return
    except sqlglot.errors.SqlglotError as exc:
        _refuse(kind, item, f"SQL does not parse: {exc}")
        return
    expression["dialects"].append({"dialect": DAX_DIALECT, "expression": dax})
