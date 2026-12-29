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

"""Convert an Ossie semantic model to Omni semantic model files.

Pure offline conversion -- no Omni connection required. Produces the Omni
model-directory layout: one `views/<name>.view.yaml` per dataset, a
`relationships.yaml` join list, one generated `topics/<name>.topic.yaml`
(base view chosen like a fact table), and -- when a prior import stashed one --
the original `model.yaml`. See README.md for the capability summary.

Usage (CLI):
    ossie-omni export -i model.yaml -o omni_model/ [--base-view orders] [--dialect SNOWFLAKE]
"""

import re
import warnings

from ._common import (
    DEFAULT_TIMEFRAMES,
    MODEL_FILE,
    OSSIE_VERSION,
    REL_MANY_TO_ONE,
    REL_ONE_TO_MANY,
    REL_ONE_TO_ONE,
    RELATIONSHIPS_FILE,
    ConversionError,
    dump_yaml,
    foreign_vendor_extensions,
    instructions_of,
    is_simple_identifier,
    load_yaml,
    omni_sql_to_ossie,
    ossie_expr_refs_to_omni,
    parse_source,
    pick_expression,
    pick_expression_with_dialect,
    sql_string_pattern,
    sql_text_pattern,
    read_stash,
    require_str,
    safe_relative_path,
    sanitize_name,
    synonyms_of,
    topic_file,
    view_file,
    write_stash,
)
from .omni_to_ossie import _convert_relationship as _import_relationship
from ._window import WindowUnmappable, function_name, over_to_window, split_over


def _warn(scope, msg):
    warnings.warn(f"[{scope}] {msg}")


# Dimension-level stash keys restored verbatim onto the exported dimension.
# `sql` is handled separately (it replaces the derived expression).
_DIM_STASH_PASSTHROUGH_EXCLUDE = {"sql"}

# One Ossie metric aggregate call maps to a structured Omni measure.
_AGG_TO_OMNI = {
    "SUM": "sum",
    "COUNT": "count",
    "AVG": "average",
    "MIN": "min",
    "MAX": "max",
    "MEDIAN": "median",
}

_AGG_CALL_RE = re.compile(
    r"^\s*(SUM|COUNT|AVG|MIN|MAX|MEDIAN)\s*\((.*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)

# `view.column` -- a dotted reference an Ossie metric uses to point into a dataset.
_DOTTED_REF_RE = re.compile(
    r"(?<![\w.$])([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)(?![\w.])"
)

# Only match the entire operand of a simple aggregate. A quoted field
# may itself contain dots and escaped quotes.
_AGG_FIELD_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\.([^\W\d][\w$]*|"(?:""|[^"])+")')


# A bare identifier that is not a function name or the head of a dotted reference.
_BARE_NAME_RE = re.compile(r"(?<![\w.$\"])([A-Za-z_]\w*)(?![\w.])(?!\s*\()")
_WINDOW_ARG_KEYWORDS = {"ALL", "DISTINCT", "FALSE", "NULL", "TRUE"}


def _non_measure_window_arg(head, views, metric_names):
    """Why a window function's arguments are not all metrics, or None when they are.
    Omni reads a window measure's sql as a function over other measures, so only
    view-qualified metric names (or no argument, as in `RANK()`) map to `window:`."""
    if re.search(r"\(\s*\*\s*\)", head):
        return "'*' counts rows, not a measure"
    for m in _DOTTED_REF_RE.finditer(head):
        if m.group(1) in views and m.group(2) not in metric_names:
            return f"{m.group(2)!r} is not a metric"
    for m in _BARE_NAME_RE.finditer(head):
        if m.group(1).upper() not in _WINDOW_ARG_KEYWORDS:
            return f"{m.group(1)!r} is not a view-qualified metric"
    return None


def convert_ossie_to_omni(ossie_yaml_str, base_view=None, dialect=None):
    """Parse Ossie YAML and return Omni model files as {relative filename: YAML str}.

    `base_view` names the dataset the generated topic is rooted at. When omitted,
    it is the dataset that is never a relationship `to` (the FK sink of a plain
    many-to-one star). `dialect` prepends a warehouse dialect (e.g. SNOWFLAKE) to
    the expression preference order. Other supported SQL dialects can supply
    fields and metrics when both the preferred and ANSI_SQL entries are absent.
    """
    root = load_yaml(ossie_yaml_str, "Ossie model")
    if not isinstance(root, dict):
        raise ConversionError("Invalid Ossie YAML: expected a mapping at the root")

    version = str(root.get("version", ""))
    if version != OSSIE_VERSION:
        raise ConversionError(
            f"Unsupported Ossie version '{version}'. Supported: {OSSIE_VERSION}"
        )

    if "semantic_model" in root:
        raise ConversionError(
            "Legacy 'semantic_model' wrappers are not supported; "
            "place the model properties directly at the document root"
        )

    if "dialects" in root or "vendors" in root:
        raise ConversionError("Root dialects and vendors are not supported by the Ossie spec")
    if not isinstance(root.get("name"), str):
        raise ConversionError("Ossie model requires a string 'name' at the document root")

    return _convert_model(root, base_view, dialect)


def _join_projection(rel, stash, view_names):
    left = [view_names[rel["from"]], rel["from_columns"]]
    right = [view_names[rel["to"]], rel["to_columns"]]
    return right + left if stash.get("relationship_type") == REL_ONE_TO_MANY else left + right


def _convert_model(model, explicit_base_view, dialect):
    name = model.get("name", "<unnamed>")
    dataset_list = model.get("datasets", []) or []
    if not dataset_list:
        raise ConversionError(f"Model '{name}' has no datasets")

    # Dataset -> Omni view names. Sanitization collisions (and case-insensitive
    # duplicates, which sanitize identically) fail loudly rather than merging.
    view_names = {}
    taken = set()
    for d in dataset_list:
        ds_name = require_str(d, "name", f"Model '{name}': dataset")
        view_names[ds_name] = sanitize_name(ds_name, f"Model '{name}': dataset", taken)
        taken.add(view_names[ds_name].lower())
    datasets = {d["name"]: d for d in dataset_list}
    relationships = model.get("relationships", []) or []
    for rel in relationships:
        scope = f"Model '{name}': relationship '{rel.get('name', '<unnamed>')}'"
        if (require_str(rel, "from", scope) not in datasets
                or require_str(rel, "to", scope) not in datasets):
            raise ConversionError(f"{scope} references an unknown dataset")

    model_stash = read_stash(model)

    files = {}

    # model.yaml: only a stashed original (a fresh model needs no model file;
    # model-wide Omni settings have no Ossie source to generate from).
    if model_stash.get("model_file") is not None:
        files[MODEL_FILE] = dump_yaml(model_stash["model_file"])

    # Views (and the per-view dimension name maps the other stages need). A
    # stashed original file path (e.g. `DELIGHTED/response.view`) wins over the
    # canonical `views/<name>.view.yaml` layout.
    dims_by_view = {}
    view_paths = {}
    views = {}
    for ds_name, ds in datasets.items():
        vname = view_names[ds_name]
        stashed_file = read_stash(ds).get("file")
        # Only a missing/null entry means "canonical path"; any other value,
        # including an empty string, must pass validation.
        view_paths[vname] = (
            safe_relative_path(stashed_file, f"dataset '{ds_name}' file")
            if stashed_file is not None else view_file(vname))
        view, dim_names = _convert_dataset(ds, vname, view_names, dialect)
        files[view_paths[vname]] = dump_yaml(view)
        dims_by_view[vname] = dim_names
        views[vname] = view

    # Earlier imports saved the exact SQL without its modeled endpoints.
    # Replay the same parser against the emitted dimensions so that reversed
    # clauses, aliases and one_to_many use the same rules as a fresh import.
    for index, rel in enumerate(relationships):
        saved = read_stash(rel)
        if "on_sql" not in saved or "imported_join" in saved:
            continue
        left, right = view_names[rel["from"]], view_names[rel["to"]]
        if saved.get("relationship_type") == REL_ONE_TO_MANY:
            left, right = right, left
        original = _import_relationship(
            dict(saved, join_from_view=left, join_to_view=right), index, views)
        if original is not None:
            saved["imported_join"] = _join_projection(original, saved, view_names)
            write_stash(rel, saved)

    # Relationships: converted Ossie relationships in order, with any joins a
    # prior import could not map (they touch a query/extends view) reinserted
    # verbatim at their original positions.
    imported = "topics" in model_stash
    rel_entries = [
        _convert_relationship(rel, view_names, dims_by_view, imported) for rel in relationships
    ]
    for item in sorted(model_stash.get("extra_relationships") or [],
                       key=lambda x: x.get("index", 0)):
        rel_entries.insert(min(item.get("index", 0), len(rel_entries)),
                           item["entry"])
    if rel_entries:
        files[RELATIONSHIPS_FILE] = dump_yaml(rel_entries)

    # Base view: explicit flag > stashed original > FK-sink heuristic. Resolved
    # lazily -- a model whose topics are stashed and whose metrics all carry (or
    # derive) their own placement never needs one, so the multi-root error only
    # fires when a base view is genuinely required.
    base_hint = explicit_base_view or model_stash.get("base_view")
    base_cache = []

    def resolve_base():
        if not base_cache:
            base_cache.append(
                view_names[_pick_base_view(name, datasets, relationships, base_hint)])
        return base_cache[0]

    # Model metrics derive their view; dataset metrics always belong to their
    # dataset, including COUNT(*) and expressions with only bare field names.
    measures_by_view = {}
    metric_sources = [(None, m) for m in model.get("metrics", []) or []]
    for ds_name, ds in datasets.items():
        metric_sources.extend((view_names[ds_name], m)
                              for m in ds.get("metrics", []) or [])
    metric_names = {m.get("name") for _, m in metric_sources}
    for own_view, metric in metric_sources:
        placed = _convert_metric(metric, resolve_base, view_names, dims_by_view,
                                 dialect, own_view, metric_names)
        if placed is None:
            continue
        target_view, mname, measure = placed
        if own_view and mname.lower() in {
                n.lower() for n in dims_by_view[own_view]["names"]}:
            raise ConversionError(
                f"Dataset '{own_view}': metric '{mname}' collides with a field; "
                "field and metric names must be unique")
        target = measures_by_view.setdefault(target_view, {})
        if mname.lower() in {m.lower() for m in target}:
            raise ConversionError(
                f"Model '{name}': two metrics map to measure '{mname}' on view "
                f"'{target_view}'; rename one in the Ossie model.")
        target[mname] = measure
    for vname, measures in measures_by_view.items():
        view = load_yaml(files[view_paths[vname]], f"view '{vname}'") or {}
        clashes = set(measures) & set(view.get("dimensions") or {})
        for c in sorted(clashes):
            _warn(f"measure '{c}'",
                  f"name collides with a dimension on view '{vname}'; Omni requires "
                  f"unique field names per view -- rename before use")
        existing = view.setdefault("measures", {})
        existing.update(measures)
        files[view_paths[vname]] = dump_yaml(view)

    # Topics: stashed originals restore verbatim (with natively-mapped properties
    # re-injected on the mapped topic). The `topics` stash key being *present* --
    # even empty -- means the original Omni model's topic set is known, so a
    # fresh topic is only generated for hand-authored Ossie (no stash).
    if "topics" in model_stash:
        mapped = model_stash.get("mapped_topic")
        topic_paths = model_stash.get("topic_files") or {}
        for tname, topic in (model_stash["topics"] or {}).items():
            topic = dict(topic)
            if tname == mapped:
                if model.get("description"):
                    topic["description"] = model["description"]
                instructions = instructions_of(model.get("ai_context"))
                if instructions:
                    topic["ai_context"] = instructions
            tpath = topic_paths.get(tname)
            tpath = (safe_relative_path(tpath, f"topic '{tname}' file")
                     if tpath is not None else topic_file(tname))
            files[tpath] = dump_yaml(topic)
    else:
        tname = sanitize_name(name, f"Model '{name}'", set())
        files[topic_file(tname)] = dump_yaml(
            _build_topic(model, resolve_base(), view_names, relationships))

    # Files a prior import could not convert (query views, unrecognized files)
    # restore verbatim.
    for fname, text in (model_stash.get("extra_files") or {}).items():
        files[safe_relative_path(fname, "extra_files entry")] = text

    _warn_dropped_model(model)
    return files


def _lookup_dimension(fields, key, scope, name):
    matches = fields.get(key)
    if not matches:
        return None
    if name in matches:
        dimension = matches[name]
    elif len(matches) == 1:
        dimension = next(iter(matches.values()))
    else:
        raise ConversionError(f"{scope}: ambiguous field name '{name}'")
    if dimension is None:
        raise ConversionError(f"{scope}: field '{name}' has no usable expression")
    return dimension


def _convert_dataset(ds, vname, view_names, dialect):
    """Build one Omni view dict from an Ossie dataset. Returns (view, dims) where
    dims = {"cols": {column: dimension name}, "names": set of dimension names}
    (used to resolve primary keys and metric references)."""
    ds_name = ds["name"]
    scope = f"dataset '{ds_name}'"
    stash = read_stash(ds)

    view = {}
    parsed = parse_source(ds.get("source"), ds_name)
    if parsed[0] == "sql":
        view["sql"] = parsed[1]
    else:
        _, catalog, schema, table = parsed
        if catalog:
            view["catalog"] = catalog
        view["schema"] = schema
        # table_name defaults to the *file's* name -- the basename of the
        # stashed original path when there is one (a schema-folder layout names
        # the view `schema__table` but the file `SCHEMA/table.view`), else the
        # view name. Emit only when it differs.
        default_table = vname
        if stash.get("file"):
            base = stash["file"].rsplit("/", 1)[-1]
            default_table = re.sub(r"\.view(\.ya?ml)?$", "", base)
        if "table_name" in stash:  # was spelled out even though redundant
            view["table_name"] = stash["table_name"]
        elif table != default_table:
            view["table_name"] = table
    if ds.get("description"):
        view["description"] = ds["description"]
    instructions = instructions_of(ds.get("ai_context"))
    if instructions:
        view["ai_context"] = instructions
    if synonyms_of(ds.get("ai_context")):
        _warn(scope, "dataset ai_context synonyms have no Omni view-level home; dropped")

    # Restore stashed Omni view extras (label, hidden, tags, filters:, ...)
    # verbatim. Keys the converter derives itself are not stashed on import.
    for key, value in (stash.get("view_extras") or {}).items():
        view[key] = value

    dimensions = {}
    col_to_dim = {}
    field_to_dim = {}
    declared = set()
    taken = set()
    for field in ds.get("fields", []) or []:
        fname = require_str(field, "name", f"{scope}: field")
        declared.add(fname)
        fscope = f"field '{fname}'"
        dname = sanitize_name(fname, f"{scope}: field", taken)
        taken.add(dname.lower())
        expr = pick_expression(field.get("expression"), dialect, scope=f"{scope}: {fscope}")
        if expr is None:
            _warn(fscope, "no usable SQL expression; dropping field")
            continue
        dim = _convert_field(field, dname, expr, fscope)
        dimensions[dname] = dim
        field_to_dim[fname] = dname
        if is_simple_identifier(expr):
            # Legacy models can use a physical name. It only identifies a
            # dimension when exactly one field reads that column.
            col = expr.strip()
            col_to_dim[col] = None if col in col_to_dim else dname

    # Keys and join endpoints compare field names case-insensitively. In
    # SQL, regular declarations fold to uppercase and delimited names stay exact.
    key_fields = {}
    sql_fields = {}
    # A collision only matters when a reference needs the folded lookup.
    for name in declared:
        folded = name.casefold()
        normalized = name.upper() if name.replace("$", "_").isidentifier() else name
        key_fields.setdefault(folded, {})[name] = field_to_dim.get(name)
        sql_fields.setdefault(normalized, {})[name] = field_to_dim.get(name)

    # primary_key: mark the matching dimension (creating a hidden one for a key
    # column no field covers); a composite key becomes the view-level
    # custom_compound_primary_key_sql list of field names -- restored verbatim
    # when a prior import stashed the original (`${view.field}`-form) list.
    pk = ds.get("primary_key") or []
    raw_key = stash.get("custom_compound_primary_key_sql")
    original_key = stash.get("imported_primary_key")
    if raw_key and original_key is None:
        # Legacy documents may use either dimension names or physical columns.
        original_key = [omni_sql_to_ossie(str(c), vname)[0].strip() for c in raw_key]
        if original_key == [col_to_dim.get(c, c) for c in pk]:
            original_key = pk
    if raw_key and original_key == pk:
        view["custom_compound_primary_key_sql"] = \
            stash["custom_compound_primary_key_sql"]
    elif pk:
        pk_dims = []
        for col in pk:
            dname = _lookup_dimension(key_fields, col.casefold(), scope, col) or col_to_dim.get(col)
            if dname is None:
                dname = sanitize_name(col, f"{scope}: primary key column", taken)
                taken.add(dname.lower())
                dim = {"hidden": True}
                if dname != col:
                    dim["sql"] = col
                dimensions[dname] = dim
                col_to_dim[col] = dname
            pk_dims.append(dname)
        if len(pk_dims) == 1:
            dimensions[pk_dims[0]]["primary_key"] = True
        else:
            view["custom_compound_primary_key_sql"] = pk_dims

    if ds.get("unique_keys"):
        # A unique key that merely restates the primary key (the same columns,
        # in any order) is redundant, not lost.
        primary = {c.casefold() for c in pk}
        extra = [k for k in ds["unique_keys"] if {c.casefold() for c in k} != primary]
        if extra:
            _warn(scope, "unique_keys have no Omni home; dropped")

    # Fields a prior import could not convert (Omni template syntax in sql)
    # restore verbatim alongside the mapped ones.
    dimensions.update(stash.get("extra_dimensions") or {})
    if stash.get("extra_measures"):
        view["measures"] = dict(stash["extra_measures"])
    if dimensions:
        view["dimensions"] = dimensions
    if foreign_vendor_extensions(ds):
        _warn(scope, "foreign-vendor nonportable_extensions dropped")
    return view, {"cols": col_to_dim, "names": set(dimensions),
                  "fields": field_to_dim,
                  "declared": declared,
                  "keys": key_fields, "sql": sql_fields}


def _convert_field(field, dname, expr, fscope):
    stash = read_stash(field)
    dim = {}

    # A stashed original Omni `sql` (import rewrote its ${...} refs) wins, so
    # Omni -> Ossie -> Omni restores the exact expression.
    if "sql" in stash:
        dim["sql"] = stash["sql"]
    elif is_simple_identifier(expr):
        if expr.strip() != dname:
            dim["sql"] = expr.strip()
        # else: the dimension inherits the same-named schema column -- no sql key.
    else:
        # Raw SQL over the view's own columns is legal in Omni sql. References to
        # other views would need ${view.field} form; Ossie field expressions are
        # dataset-scoped, so this is emitted as-is.
        dim["sql"] = expr

    if field.get("label"):
        dim["label"] = field["label"]
    if field.get("description"):
        dim["description"] = field["description"]
    syns = synonyms_of(field.get("ai_context"))
    if syns:
        dim["synonyms"] = syns
    instructions = instructions_of(field.get("ai_context"))
    if instructions:
        dim["ai_context"] = instructions

    dimension = field.get("dimension")
    is_time = False
    if dimension is not None:
        is_time_explicit = dimension.get("is_time")
        if is_time_explicit is not None:
            is_time = bool(is_time_explicit)
        else:
            is_time = field.get("datatype") in ("Date", "Time", "DateTime", "DateTimeTz")
    if is_time:
        # The stashed list wins even when empty (`timeframes: []` is a real
        # Omni value); the default list is only for hand-authored Ossie.
        dim["timeframes"] = (stash["timeframes"] if "timeframes" in stash
                             else list(DEFAULT_TIMEFRAMES))
    elif "timeframes" in stash:
        dim["timeframes"] = stash["timeframes"]

    for key, value in stash.items():
        if key in ("sql", "timeframes") or key in dim:
            continue
        dim[key] = value

    if foreign_vendor_extensions(field):
        _warn(fscope, "foreign-vendor nonportable_extensions dropped")
    return dim


def _convert_relationship(rel, view_names, dims_by_view, imported=False):
    rname = rel.get("name", "<unnamed>")
    scope = f"relationship '{rname}'"
    from_cols = rel.get("from_columns") or []
    to_cols = rel.get("to_columns") or []
    if not isinstance(from_cols, list) or not isinstance(to_cols, list) \
            or not from_cols or not to_cols:
        raise ConversionError(
            f"Relationship '{rname}': from_columns and to_columns are required lists")
    if len(from_cols) != len(to_cols):
        raise ConversionError(
            f"Relationship '{rname}': from_columns ({len(from_cols)}) and "
            f"to_columns ({len(to_cols)}) must have the same length")

    stash = read_stash(rel)
    from_view, to_view = view_names[rel["from"]], view_names[rel["to"]]
    # Import flips a one_to_many join so Ossie `from` is the many side and
    # stashes the type; flip back first. Portable cardinality (below) is relative
    # to the live Ossie endpoints and follows that restored orientation.
    restore_otm_orientation = stash.get("relationship_type") == REL_ONE_TO_MANY
    if restore_otm_orientation:
        from_view, to_view = to_view, from_view
        from_cols, to_cols = to_cols, from_cols
    entry = {"join_from_view": from_view, "join_to_view": to_view}
    # Aliased joins (join_*_view_as) are Omni-only; restore before on_sql so the
    # stashed on_sql (which may reference the alias) stays consistent.
    for key in ("join_from_view_as", "join_from_view_as_label",
                "join_to_view_as", "join_to_view_as_label"):
        if key in stash:
            entry[key] = stash[key]

    join = _join_projection(rel, stash, view_names)
    if "on_sql" in stash and stash.get("imported_join", join) == join:
        entry["on_sql"] = stash["on_sql"]
    elif "join_from_view_as" in entry or "join_to_view_as" in entry:
        # A self-join can use two different aliases of the same view.
        left = entry.get("join_from_view_as") or from_view
        right = entry.get("join_to_view_as") or to_view
        entry["on_sql"] = " AND ".join(
            "${" + f"{left}.{fc}" + "} = ${" + f"{right}.{tc}" + "}"
            for fc, tc in zip(from_cols, to_cols)
        )
    else:
        def endpoint(view, field):
            dim = _lookup_dimension(dims_by_view[view]["keys"], field.casefold(), scope, field)
            return f"${{{view}.{dim or field}}}"

        entry["on_sql"] = " AND ".join(
            f"{endpoint(from_view, fc)} = {endpoint(to_view, tc)}"
            for fc, tc in zip(from_cols, to_cols)
        )
    # Precedence: portable cardinality > stashed relationship_type > fresh
    # many_to_one. An imported join with neither omitted the type, or had its
    # portable OneToOne removed; Omni's default reads as many_to_one either way.
    if "cardinality" in rel:
        cardinalities = {
            "ManyToOne": (REL_MANY_TO_ONE, REL_ONE_TO_MANY),
            "OneToMany": (REL_ONE_TO_MANY, REL_MANY_TO_ONE),
            "OneToOne": (REL_ONE_TO_ONE, REL_ONE_TO_ONE),
        }
        try:
            forward, backward = cardinalities[rel["cardinality"]]
        except (KeyError, TypeError):
            raise ConversionError(
                f"Relationship '{rname}': cardinality must be ManyToOne, "
                "OneToMany, or OneToOne") from None
        entry["relationship_type"] = backward if restore_otm_orientation else forward
        stashed = stash.get("relationship_type")
        if stashed is not None and stashed != entry["relationship_type"]:
            _warn(scope, f"cardinality {rel['cardinality']} replaces the stashed "
                         f"relationship_type '{stashed}' with "
                         f"'{entry['relationship_type']}'")
    elif "relationship_type" in stash:
        entry["relationship_type"] = stash["relationship_type"]
    elif not imported:
        entry["relationship_type"] = REL_MANY_TO_ONE
    if stash.get("join_type"):
        entry["join_type"] = stash["join_type"]
    for key in ("reversible", "where_sql", "id"):
        if key in stash:
            entry[key] = stash[key]

    if rel.get("ai_context"):
        _warn(scope, "relationship ai_context has no Omni home; dropped")
    if foreign_vendor_extensions(rel):
        _warn(scope, "foreign-vendor nonportable_extensions dropped")
    return entry


def _pick_base_view(model_name, datasets, relationships, hint):
    """Choose the topic's base view: an explicit hint if given, else the dataset
    that is never a relationship `to` (the FK sink of a many-to-one star)."""
    if hint is not None:
        if hint not in datasets:
            raise ConversionError(
                f"Model '{model_name}': requested base view '{hint}' is not a dataset")
        return hint
    if len(datasets) == 1:
        return next(iter(datasets))
    if not relationships:
        raise ConversionError(
            f"Model '{model_name}': {len(datasets)} datasets but no relationships; "
            f"name the topic's base view with --base-view.")
    incoming = {name: 0 for name in datasets}
    for rel in relationships:
        incoming[rel["to"]] += 1
    roots = [n for n in datasets if incoming[n] == 0]
    if not roots:
        raise ConversionError(
            f"Model '{model_name}': every dataset is a relationship target (the "
            f"graph has a cycle); name the topic's base view with --base-view.")
    if len(roots) > 1:
        raise ConversionError(
            f"Model '{model_name}': multiple candidate base views {sorted(roots)}; "
            f"name the topic's base view with --base-view.")
    return roots[0]


def _dataset_field_resolver(dims, scope):
    """Resolve a dataset field the same way in a metric and its window."""
    by_upper = {}
    for name in dims["declared"]:
        by_upper.setdefault(name.upper(), []).append(name)

    def resolve(name, *, quoted=False):
        # Unicode uppercase can collapse distinct names such as masse and maße.
        if name in dims["declared"]:
            declared = name
        elif quoted:
            return None
        else:
            matches = by_upper.get(name.upper(), [])
            if not matches:
                return None
            if len(matches) > 1:
                raise ConversionError(f"{scope}: ambiguous field name '{name}'")
            declared = matches[0]
        if declared not in dims["fields"]:
            raise ConversionError(f"{scope}: field '{name}' has no usable expression")
        return dims["fields"][declared]

    return resolve


def _build_topic(model, base_vname, view_names, relationships):
    """Generate the topic for a fresh export: base view + the nested join map of
    every view reachable from it, plus the model's description/AI context."""
    topic = {"base_view": base_vname}
    if model.get("description"):
        topic["description"] = model["description"]
    instructions = instructions_of(model.get("ai_context"))
    if instructions:
        topic["ai_context"] = instructions

    # BFS the (undirected) relationship graph out from the base view; each view
    # joins once, on its first-discovered (shortest) path. Views left unreachable
    # simply stay out of the topic -- they are still exported and joinable, and
    # every relationship remains in relationships.yaml either way.
    adj = {}
    for rel in relationships:
        a, b = view_names[rel["from"]], view_names[rel["to"]]
        adj.setdefault(a, []).append(b)
        adj.setdefault(b, []).append(a)
    children = {base_vname: {}}
    seen = {base_vname}
    queue = [base_vname]
    while queue:
        cur = queue.pop(0)
        for neighbor in adj.get(cur, []):
            if neighbor not in seen:
                seen.add(neighbor)
                children[cur][neighbor] = {}
                children[neighbor] = children[cur][neighbor]
                queue.append(neighbor)
    if children[base_vname]:
        topic["joins"] = children[base_vname]
    return topic


def _dataset_metric_expression(expr, dims, scope, dialect):
    """Bind unqualified declared fields to Omni dimensions, not source columns.

    Preserve SQL strings, comments and temporal syntax. Quoted field names are
    resolved before sanitization just like their unquoted counterparts.
    """
    identifier = r'(?:"(?:""|[^"])*"|[A-Za-z_]\w*)'
    string = sql_string_pattern(dialect)
    trivia = r"(?:\s|--[^\n]*|/\*.*?\*/)*"
    typed_literal = rf"(?i:DATE|TIME|TIMESTAMP)\b{trivia}{string}"
    extract_prefix = rf"(?i:EXTRACT)\b{trivia}\({trivia}(?:{identifier}|{string}){trivia}(?i:FROM)\b"
    tokens = re.compile(
        rf"{string}|--[^\n]*|/\*.*?\*/|(?<![\w.$])"
        rf"(?:{typed_literal}|{extract_prefix}|(?P<name>{identifier}(?:{trivia}\.{trivia}{identifier})*))",
        re.DOTALL)
    keywords = {"ALL", "AND", "AS", "BETWEEN", "CASE", "DISTINCT", "ELSE", "END",
                "FALSE", "IN", "IS", "LIKE", "NOT", "NULL", "OR", "THEN", "TRUE", "WHEN"}

    resolve_field = _dataset_field_resolver(dims, scope)

    def replace(match):
        name = match.group("name")
        if name is None:
            return match.group(0)
        if re.match(trivia + r"\(", expr[match.end():], re.DOTALL):
            return name  # SUM(amount) is a function call, even with a field named SUM.
        if re.search(r"(?:\bAS|::)" + trivia + r"$", expr[:match.start()],
                     re.IGNORECASE | re.DOTALL):
            return name  # CAST(value AS type) / value::type: this is a type, not a field.
        if not re.fullmatch(identifier, name):
            raise ConversionError(
                f"{scope}: dataset-scoped metrics require unqualified fields "
                "of their own dataset")
        quoted = name.startswith('"')
        if quoted:
            name = name[1:-1].replace('""', '"')
        elif name.upper() in keywords:
            return name
        field = resolve_field(name, quoted=quoted)
        return "${" + field + "}" if field is not None else match.group(0)

    return tokens.sub(replace, expr)


def _convert_metric(metric, resolve_base, view_names, dims_by_view, dialect,
                    own_view=None, metric_names=None):
    """Map one Ossie metric to an Omni measure. Returns (view_name, measure_name,
    measure_dict), or None when the metric has no usable expression."""
    mname_raw = require_str(metric, "name", "metric")
    scope = f"metric '{mname_raw}'"
    stash = read_stash(metric)
    # The import qualifies a colliding measure name as `<view>__<name>` and
    # stashes the original; restore it, else sanitize the Ossie name.
    mname = stash.get("name") or sanitize_name(mname_raw, scope, set())

    if "measure" in stash:
        # A prior import stashed the original Omni measure (a filtered, exotic,
        # or otherwise non-reconstructible one) -- restore it verbatim and
        # re-inject the natively-mapped properties.
        measure = dict(stash["measure"])
        _apply_metric_metadata(metric, measure)
        return own_view or stash.get("view") or resolve_base(), mname, measure

    expr, selected = pick_expression_with_dialect(metric.get("expression"), dialect, scope=scope)
    if expr is None:
        _warn(scope, "no usable SQL expression; dropping metric")
        return None
    sanitized_views = set(view_names.values())
    window = None
    text = sql_text_pattern(selected)
    masked = text.sub(lambda m: " " * len(m[0]), expr)
    split = split_over(expr, masked)
    if split:
        head, body = split
        try:
            fields = _dataset_field_resolver(dims_by_view[own_view], scope) if own_view else None
            window = over_to_window(body, own_view, sanitized_views, function_name(head),
                                    fields)
            reason = _non_measure_window_arg(text.sub(" ", head), sanitized_views,
                                             metric_names or set())
            if reason:
                window = None
                raise WindowUnmappable(f"Omni window sql must reference measures, but {reason}")
            expr = head
        except WindowUnmappable as exc:
            _warn(scope, f"window not mapped to Omni window parameters ({exc}); "
                         f"emitted as raw SQL")
    elif re.search(r"\bOVER\s*\(", masked, re.IGNORECASE):
        _warn(scope, "window is not a trailing OVER clause on one function call; "
                     "emitted as raw SQL, not Omni window parameters")
    if own_view:
        expr = _dataset_metric_expression(expr, dims_by_view[own_view], scope, selected)

    referenced = {
        m.group(1)
        for m in _DOTTED_REF_RE.finditer(text.sub(" ", expr))
        if m.group(1) in sanitized_views
    }

    measure = None
    target = None
    if window is not None:
        # `RANK()` names no view; place it like the rest by the views its window uses.
        homes = referenced or {f.split(".")[0] for f in window.get("partition_by", [])} | {
            e["field"].split(".")[0] for e in window.get("order_by", [])}
        target = next(iter(homes)) if len(homes) == 1 else None
        measure = {"sql": ossie_expr_refs_to_omni(expr, sanitized_views, text), "window": window}
    m = None if window is not None else _AGG_CALL_RE.match(expr)
    if m and _balanced(text.sub(" ", m.group(2))):
        func, inner = m.group(1).upper(), m.group(2).strip()
        distinct = re.match(r"(?i)^DISTINCT\s+(.+)$", inner, re.DOTALL)
        if func == "COUNT" and distinct:
            func, inner = "COUNT_DISTINCT", distinct.group(1).strip()
        agg = "count_distinct" if func == "COUNT_DISTINCT" else _AGG_TO_OMNI[func]
        if func == "COUNT" and inner == "*":
            measure, target = {"aggregate_type": "count"}, None
        else:
            dotted = _AGG_FIELD_RE.fullmatch(inner)
            if dotted and dotted.group(1) in sanitized_views:
                # AGG(view.name): a structured measure on that view. `name` may be
                # a modeled field (referenced as ${name}) or a raw column covered
                # by a field; only an unmodeled name stays a raw column ref.
                vname, ref = dotted.group(1), dotted.group(2)
                dims = dims_by_view[vname]
                quoted = ref.startswith('"')
                key = ref[1:-1].replace('""', '"') if quoted else ref.upper()
                dim = _lookup_dimension(dims["sql"], key, scope, key if quoted else ref)
                if not quoted:
                    dim = dim or dims["cols"].get(ref)
                raw = inner if quoted else ref
                measure = {"sql": "${" + dim + "}" if dim else raw, "aggregate_type": agg}
                target = vname
            elif not referenced:
                # AGG over the base view's own columns (bare or computed).
                measure = {"sql": inner, "aggregate_type": agg}
                target = None
            elif len(referenced) == 1:
                measure = {"sql": ossie_expr_refs_to_omni(inner, sanitized_views, text),
                           "aggregate_type": agg}
                target = next(iter(referenced))

    if measure is None:
        # Anything else (a ratio, a multi-view aggregate, window SQL) becomes a
        # raw-SQL measure; `view.col` references switch to `${view.col}` form.
        target = next(iter(referenced)) if len(referenced) == 1 else None
        measure = {"sql": ossie_expr_refs_to_omni(expr, sanitized_views, text)}
        if len(referenced) > 1:
            _warn(scope, f"expression spans views {sorted(referenced)}; emitted as a "
                         f"raw-SQL measure on the base view -- verify the join path")

    # Stashed placement (from import) wins; else the derived view; else base.
    target = own_view or stash.get("view") or target or resolve_base()
    _apply_metric_metadata(metric, measure)
    if foreign_vendor_extensions(metric):
        _warn(scope, "foreign-vendor nonportable_extensions dropped")
    return target, mname, measure


def _apply_metric_metadata(metric, measure):
    if metric.get("description"):
        measure["description"] = metric["description"]
    syns = synonyms_of(metric.get("ai_context"))
    if syns:
        measure["synonyms"] = syns
    instructions = instructions_of(metric.get("ai_context"))
    if instructions:
        measure["ai_context"] = instructions


def _balanced(s):
    depth = 0
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _warn_dropped_model(model):
    if foreign_vendor_extensions(model):
        _warn("model", "foreign-vendor nonportable_extensions dropped")
    ai = model.get("ai_context")
    if isinstance(ai, dict):
        if ai.get("synonyms"):
            _warn("model", "model ai_context synonyms have no Omni home; dropped")
        if ai.get("examples"):
            _warn("model", "model ai_context examples have no Omni home (Omni "
                           "sample_queries need a full query definition); dropped")
