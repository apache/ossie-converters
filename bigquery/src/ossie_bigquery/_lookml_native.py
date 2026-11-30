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

"""Compile a static native derived table at its explicitly selected grain."""

import copy
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sqlglot
from sqlglot import exp

from . import _lookml_import as core
from ._lookml_filters import FilterMappingError, filter_sql


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_PRESENTATION = {"label", "description", "hidden", "view_label", "group_label", "tags"}


def _check_keys(value, keys, scope):
    unknown = set(value) - keys - _PRESENTATION
    if unknown:
        raise core._Unsupported(f"{scope}: unsupported parameters {', '.join(sorted(unknown))}")


def _sql_strings(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "sql" or key.startswith("sql_"):
                if isinstance(child, str):
                    yield child
            elif isinstance(child, (list, dict)):
                yield from _sql_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _sql_strings(child)


class NativeCompiler:
    def __init__(self, source):
        self.source = source
        _check_keys(source, {"name", "columns", "derived_columns", "filters__all", "sorts", "limit", "timezone"},
                    "explore_source")
        original = core._PROJECT["explores"].get(source.get("name"))
        if original is None:
            raise core._Unsupported(f"source Explore '{source.get('name')}' is not defined")
        if original.get("extension") == "required":
            raise core._Unsupported("native source Explore is an abstract extension")
        self.spec = copy.deepcopy(original)
        _check_keys(self.spec, {"name", "from", "view_name", "joins", "extends", "extends__all",
                               "extension", "symmetric_aggregates", "sql_always_where"}, "source Explore")
        self.base = self.spec["name"] if "from" in self.spec else self.spec.get("view_name", self.spec["name"])
        self.aliases = {self.base: self.spec.get("from", self.spec.get("view_name", self.spec["name"]))}
        self.aliases.update({join["name"]: join.get("from", join["name"]) for join in self.spec.get("joins", [])})
        if any(not _NAME.fullmatch(alias) for alias in self.aliases):
            raise core._Unsupported("source Explore aliases must be SQL identifiers")
        self.selected = {}
        self.groups = {}
        self.seen = set()
        self.needed = {self.base}
        self.columns = source.get("columns", [])
        if not self.columns:
            raise core._Unsupported("explore_source requires at least one column")
        for column in self.columns:
            _check_keys(column, {"name", "field"}, "native column")
            self.require(column.get("field", f"{self.base}.{column['name']}"))
        for ref, _ in core._filter_entries(source):
            self.require(ref)
        if "sql_always_where" in self.spec:
            self.require_sql(self.spec["sql_always_where"], self.base)
        self.select_joins()
        for alias in list(self.needed):
            view = self.view(alias)
            for dim in view.get("dimensions", []):
                if dim.get("primary_key") == "yes":
                    self.require(f"{alias}.{dim['name']}")

    def view(self, alias):
        name = self.aliases.get(alias)
        view = core._PROJECT["views"].get(name)
        if view is None:
            raise core._Unsupported(f"native source view for '{alias}' is not defined")
        return view

    def split(self, ref, default=None):
        parts = ref.split(".")
        if len(parts) == 1:
            return default or self.base, parts[0]
        if len(parts) == 2 and default is not None and parts[0] == self.aliases.get(default):
            return default, parts[1]
        if len(parts) != 2 or parts[0] not in self.aliases:
            raise core._Unsupported(f"native source reference '{ref}' is not in its Explore")
        return parts

    def require_sql(self, sql, alias):
        if "{%" in sql or "{{" in sql:
            raise core._Unsupported("Liquid in native sources is outside the static profile")
        for match in core._SUBSTITUTION.finditer(sql):
            if match[1] != "TABLE":
                self.require(match[1], alias)

    def require(self, ref, default=None):
        if "::" in ref:
            ref, target_type = ref.rsplit("::", 1)
            if target_type not in ("date", "datetime"):
                raise core._Unsupported(f"unsupported native typed reference '{target_type}'")
        alias, name = self.split(ref, default)
        key = (alias, name)
        if key in self.seen:
            return
        self.seen.add(key)
        self.needed.add(alias)
        view = self.view(alias)
        for kind in ("dimensions", "measures"):
            obj = next((f for f in view.get(kind, []) if f["name"] == name), None)
            if obj:
                self.selected.setdefault((alias, kind), set()).add(name)
                for sql in _sql_strings(obj):
                    self.require_sql(sql, alias)
                for field, _ in core._filter_entries(obj):
                    self.require(field, alias)
                if "list_field" in obj:
                    self.require(obj["list_field"], alias)
                return
        for group in sorted(view.get("dimension_groups", []), key=lambda g: -len(g["name"])):
            if group.get("type", "time") == "time":
                frame = name[len(group["name"]) + 1:] if name.startswith(group["name"] + "_") else None
                if name == group["name"] and "yesno" in group.get("timeframes", []):
                    frame = "yesno"
            else:
                frame = name[:-len(group["name"]) - 2] if name.endswith("s_" + group["name"]) else None
            if frame:
                allowed = (group.get("intervals") or ["second", "minute", "hour", "day", "week", "month", "quarter", "year"]
                           if group.get("type") == "duration" else group.get("timeframes") or core.field_mappings.DEFAULT_TIMEFRAMES)
                if frame != "raw" and frame not in allowed:
                    raise core._Unsupported(f"native source reference '{ref}' names an undeclared timeframe")
                self.groups.setdefault((alias, group["name"]), set()).add(frame)
                for sql in _sql_strings(group):
                    self.require_sql(sql, alias)
                return
        raise core._Unsupported(f"native source field '{alias}.{name}' is not defined")

    def select_joins(self):
        selected = set()
        joins = self.spec.get("joins", [])
        while True:
            pending = [join for join in joins if join["name"] in self.needed and join["name"] not in selected]
            if not pending:
                break
            for join in pending:
                _check_keys(join, {"name", "from", "sql_on", "relationship", "type", "foreign_key"}, "native join")
                if join.get("type", "left_outer") not in ("left_outer", "inner", "full_outer"):
                    raise core._Unsupported("native joins support left_outer, inner and full_outer")
                if "sql_on" not in join:
                    raise core._Unsupported("native joins currently require sql_on")
                selected.add(join["name"])
                self.require_sql(join["sql_on"], self.base)
        self.spec["joins"] = [join for join in joins if join["name"] in selected]
        unreachable = self.needed - {self.base} - selected
        if unreachable:
            raise core._Unsupported(f"unreachable native source aliases: {', '.join(sorted(unreachable))}")

    def pruned_views(self):
        # Two role-playing aliases may require different fields of the same view.
        views = {}
        for alias in sorted(self.needed):
            original = self.view(alias)
            name = self.aliases[alias]
            target = views.setdefault(name, {k: copy.deepcopy(v) for k, v in original.items()
                                            if k not in ("dimensions", "dimension_groups", "measures")})
            for kind in ("dimensions", "measures"):
                names = self.selected.get((alias, kind), set())
                existing = {obj["name"] for obj in target.get(kind, [])}
                target.setdefault(kind, []).extend(copy.deepcopy(obj) for obj in original.get(kind, [])
                                                   if obj["name"] in names - existing)
            for group in original.get("dimension_groups", []):
                frames = self.groups.get((alias, group["name"]))
                if not frames:
                    continue
                key = "intervals" if group.get("type") == "duration" else "timeframes"
                existing = next((g for g in target.get("dimension_groups", []) if g["name"] == group["name"]), None)
                if existing:
                    existing[key] = sorted(set(existing[key]) | frames)
                else:
                    target.setdefault("dimension_groups", []).append({**copy.deepcopy(group), key: sorted(frames)})
        return views

    def compile(self):
        views = self.pruned_views()
        # Audits run on the transitive source dependencies as well as output views.
        core._PROJECT.setdefault("native_dependencies", []).append((
            core._PROJECT["source_stack"][-1], copy.deepcopy(views), copy.deepcopy(self.spec)))
        generation_spec = {k: v for k, v in self.spec.items() if k != "sql_always_where"}
        datasets, relationships, metrics = core._convert_explore(generation_spec, views)
        if len(relationships) != len(self.spec.get("joins", [])):
            raise core._Unsupported("native query contains an unconverted relationship")
        self.datasets = {ds["name"]: ds for ds in datasets}
        self.field_sql = {}
        self.types = {}
        for alias, dataset in self.datasets.items():
            for field in dataset.get("fields", []):
                dialect = field["expression"]["dialects"][0]
                if dialect["dialect"] != "BIGQUERY":
                    raise core._Unsupported("native fields require executable BigQuery SQL")
                tree = sqlglot.parse_one(dialect["expression"], read="bigquery")
                if tree.find(exp.Query, exp.Window, exp.AggFunc) is not None:
                    raise core._Unsupported("native source dimensions must be row-level expressions")
                for column in tree.find_all(exp.Column):
                    if column.table:
                        raise core._Unsupported("qualified source columns need explicit STRUCT/source handling")
                    column.set("table", exp.to_identifier(alias))
                self.field_sql[(alias, field["name"])] = tree
                self.types[(alias, field["name"])] = field.get("datatype")
        self.metric_sql = {}
        risky = ({alias for alias in self.needed if core._has_fanout(alias, self.base, self.spec)}
                 if self.spec.get("symmetric_aggregates", "yes") != "no" else set())
        for metric in metrics:
            metadata = next(e["data"] for e in metric["nonportable_extensions"] if e["vendor_name"] == "POWER_BI")
            dialect = metric["expression"]["dialects"][0]
            if dialect["dialect"] != "BIGQUERY":
                raise core._Unsupported("native metric needs a BigQuery aggregate, not a portable-only dialect")
            tree = sqlglot.parse_one(dialect["expression"], read="bigquery")
            if tree.find(exp.Query, exp.Window) is not None:
                raise core._Unsupported("query-dependent native measures require a separate query plan")
            if core._metric_fanout_aliases(tree, risky):
                raise core._Unsupported("native metric needs symmetric aggregation across joins")
            self.metric_sql[(metadata["table"], metadata["name"])] = self.expand(tree)
            self.types[(metadata["table"], metadata["name"])] = metric.get("datatype", "Decimal")

        selected, groups, names, references = [], [], set(), {}
        for column in self.columns:
            name = column["name"]
            if not _NAME.fullmatch(name) or name.upper() in names:
                raise core._Unsupported("native column names must be distinct SQL identifiers")
            names.add(name.upper())
            ref = column.get("field", f"{self.base}.{name}")
            key = tuple(self.split(ref))
            tree = self.expression(key)
            references[ref] = name
            selected.append(tree.as_(name))
            if key not in self.metric_sql:
                groups.append(exp.Literal.number(len(selected)))
        query = exp.select(*selected).from_(self.table(self.base))
        joined = {self.base}
        for join in self.spec.get("joins", []):
            condition = self.substitute(join["sql_on"])
            dependencies = {c.table for c in condition.find_all(exp.Column)} - {join["name"]}
            if not dependencies <= joined:
                raise core._Unsupported("native join order contains an unresolved/cyclic dependency")
            query = query.join(self.table(join["name"]), on=condition,
                               join_type={"left_outer": "LEFT", "inner": "INNER", "full_outer": "FULL"}[
                                   join.get("type", "left_outer")])
            joined.add(join["name"])
        where, having = [], []
        for ref, value in core._filter_entries(self.source):
            key = tuple(self.split(ref))
            if key not in self.metric_sql:
                view = self.view(key[0])
                core._check_temporal_filter(key[1], {d["name"]: d for d in view.get("dimensions", [])},
                                            {g["name"]: g for g in view.get("dimension_groups", [])}, value)
            predicate = sqlglot.parse_one(filter_sql(
                self.expression(key), self.types.get(key), value,
                query_timezone=core._PROFILE.get("query_timezone"),
                week_start_day=core._PROJECT.get("settings", {}).get("week_start_day", "monday")), read="bigquery")
            (having if key in self.metric_sql else where).append(predicate)
        if "sql_always_where" in self.spec:
            where.append(self.substitute(self.spec["sql_always_where"]))
        if where:
            query = query.where(exp.and_(*where))
        if groups:
            query = query.group_by(*groups)
        if having:
            query = query.having(exp.and_(*having))
        outer = exp.select(*(exp.column(column["name"]) for column in self.columns)).from_(query.subquery("_native"))
        inner_names = {column["name"] for column in self.columns}
        for derived in self.source.get("derived_columns", []):
            _check_keys(derived, {"name", "sql"}, "derived_column")
            name = derived["name"]
            if not _NAME.fullmatch(name) or name.upper() in names:
                raise core._Unsupported("derived column names must be distinct SQL identifiers")
            names.add(name.upper())
            if "${" in derived.get("sql", "") or "{%" in derived.get("sql", "") or "{{" in derived.get("sql", ""):
                raise core._Unsupported("derived_column must use inner column names, not LookML/Liquid substitutions")
            tree = core._parse_lookml_sql(derived.get("sql", ""))
            if tree.find(exp.Query) is not None or any(c.table or c.name not in inner_names for c in tree.find_all(exp.Column)):
                raise core._Unsupported("derived_column references something outside the inner columns")
            if any(aggregate.find_ancestor(exp.Window) is None for aggregate in tree.find_all(exp.AggFunc)):
                raise core._Unsupported("derived_column cannot contain an unwindowed aggregate")
            outer = outer.select(tree.as_(name))
        for sort in self.source.get("sorts", []):
            for ref, direction in sort.items():
                if ref not in references or direction.lower() not in ("asc", "desc"):
                    raise core._Unsupported("native sorts must reference selected fields with asc/desc direction")
                outer = outer.order_by(exp.Ordered(this=exp.column(references[ref]), desc=direction.lower() == "desc",
                                                  nulls_first=direction.lower() == "asc"))
        if "limit" in self.source:
            if not re.fullmatch(r"[1-9]\d*", str(self.source["limit"])):
                raise core._Unsupported("native limit must be a positive integer")
            outer = outer.limit(int(self.source["limit"]))
        return outer.sql("bigquery", unsupported_level=sqlglot.ErrorLevel.RAISE)

    def expression(self, key):
        value = self.metric_sql.get(key, self.field_sql.get(key))
        if value is None:
            raise core._Unsupported(f"native source field '{'.'.join(key)}' could not be converted")
        return value.copy()

    def expand(self, tree):
        def replace(node):
            if isinstance(node, exp.Column):
                key = (node.table, node.name)
                if key not in self.field_sql:
                    raise core._Unsupported(f"unresolved native metric reference '{node.sql()}'")
                return exp.Paren(this=self.field_sql[key].copy())
            return node
        return tree.transform(replace)

    def substitute(self, text):
        def replacement(match):
            key = tuple(self.split(match[1]))
            if key in self.metric_sql:
                raise core._Unsupported("row predicates cannot reference measures")
            return f"({self.expression(key).sql('bigquery')})"
        sql = core._SUBSTITUTION.sub(replacement, text)
        tree = core._parse_lookml_sql(sql)
        if tree.find(exp.Query, exp.Window, exp.AggFunc) is not None:
            raise core._Unsupported("native row predicates must be scalar")
        return tree

    def table(self, alias):
        if alias not in self.datasets:
            raise core._Unsupported(f"native source dataset '{alias}' was not converted")
        source = self.datasets[alias]["source"]
        return core._source_relation(source, alias)


def compile_native(source):
    previous = core._PROFILE.get("query_timezone")
    timezone = source.get("timezone")
    timezone = previous if timezone == "query_timezone" else timezone or core._PROFILE.get("database_timezone")
    if timezone:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise core._Unsupported(f"invalid native source timezone '{timezone}'") from exc
    core._PROFILE["query_timezone"] = timezone
    try:
        return NativeCompiler(source).compile()
    except FilterMappingError as exc:
        raise core._Unsupported(str(exc)) from exc
    finally:
        core._PROFILE["query_timezone"] = previous
