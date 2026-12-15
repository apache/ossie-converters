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

"""Convert an Apache Ossie semantic model to a Cube data model.

Pure offline conversion. Produces the Cube model-directory layout: one
`model/cubes/<name>.yml` per dataset and a `model/views/<name>.yml` for the model
itself, plus -- when a prior import stashed them -- the original file paths and
every Cube-only construct restored verbatim.

Ossie features Cube has no field for (`unique_keys`, foreign-vendor
`nonportable_extensions`, the structured form of `ai_context`) are parked under
`meta.ossie` rather than dropped, since Cube has a `meta` field at every level.
That keeps `Ossie -> Cube -> Ossie` lossless as well.

Usage (CLI):
    ossie-cube export -i model.yaml -o model/ [--dialect SNOWFLAKE] [--base-cube orders]
"""

import dataclasses
import functools
import re

import sqlglot

from ._common import (
    AGG_TO_RESULT_DATATYPE,
    BACKTICK_DIALECTS,
    CALCULATED_MEASURE_TYPES,
    DATATYPE_TO_DIM_TYPE,
    DEFAULT_DATATYPE_FOR_CUBE_TYPE,
    DEFAULT_MODEL_NAME,
    DIALECT_ANSI,
    DIALECT_OSSIE_SQL,
    OSSIE_VERSION,
    _OssieYamlLoader,
    SQL_DIALECT_READERS,
    ConversionError,
    classify_metric_expression,
    cube_file,
    dump_yaml,
    escape_braces_for_cube,
    examples_of,
    foreign_vendor_extensions,
    generated_view_cubes,
    instructions_of,
    is_referenceable_name,
    is_simple_identifier,
    join_roots,
    load_yaml,
    ReferenceTables,
    ossie_expr_to_cube_sql,
    parse_source,
    pick_expression,
    primary_key_operand,
    requalify_self_refs,
    read_stash,
    write_stash,
    relationship_binding,
    DOTTED_REF_RE,
    lookup_map,
    match_keys,
    normalize_identifier,
    native_expression_signature,
    resolve_identifier,
    quoted_runs,
    split_dotted_ref,
    require_str,
    safe_relative_path,
    sanitize_name,
    synonyms_of,
    uncollided_view_name,
    unescape_braces_from_cube,
    view_file,
)
from ._dataset_metric import (count_key_signature, expression_fields, field_signatures,
                              local_columns, origin_signature)
from .converter_issues import IssueLog, IssueType
from .expressions import (UnattributableSQL, aggregate_spans, date_unit_spans, has_dayofweek_part, native_tokens,
                          parse as parse_expression, qualify_bare_columns,
                          replace_bare_identifiers, unqualified_column_names,
                          unsplittable_aggregate_datasets)

from .source_sql import restore_source_templates

# The order Cube's own YAML documentation and generators use, so exported files
# read the way a hand-authored model does.
_CUBE_KEY_ORDER = [
    "name", "sql_table", "sql", "title", "description", "meta", "joins",
    "dimensions", "measures", "segments",
]
_DIM_KEY_ORDER = [
    "name", "sql", "type", "primary_key", "title", "description", "meta",
]
_MEASURE_KEY_ORDER = [
    "name", "sql", "type", "filters", "title", "description", "meta",
]


def convert_ossie_to_cube(ossie_yaml_str, dialect=None, base_cube=None):
    """Parse Ossie YAML and return Cube model files as {relative filename: YAML str}.

    Returns (files, IssueLog). `dialect` prepends a warehouse dialect (e.g.
    SNOWFLAKE) to the expression preference order; ANSI_SQL is always the fallback.
    `base_cube` names the dataset a generated view is rooted at, and is only
    consulted for a hand-authored Ossie model with no stashed views.
    """
    root = load_yaml(ossie_yaml_str, "Ossie model", loader=_OssieYamlLoader)
    if not isinstance(root, dict):
        raise ConversionError("Invalid Ossie YAML: expected a mapping at the root")
    version = str(root.get("version", ""))
    if version != OSSIE_VERSION:
        raise ConversionError(
            f"Unsupported Ossie version '{version}'. Supported: {OSSIE_VERSION}")
    # One semantic model per document, its fields directly at the root.
    return _convert_model(root, dialect, base_cube, IssueLog())


def _convert_model(model, dialect, base_cube, issues):
    name = model.get("name", "<unnamed>")
    dataset_list = model.get("datasets") or []
    if not dataset_list:
        raise ConversionError(f"Model '{name}' has no datasets")

    # Dataset -> cube names. A collision (including a case-insensitive duplicate,
    # which sanitizes identically) fails loudly rather than merging.
    cube_names = {}
    taken = set()
    for ds in dataset_list:
        ds_name = require_str(ds, "name", f"Model '{name}': dataset")
        cube_names[ds_name] = sanitize_name(
            ds_name, f"Model '{name}': dataset", taken)
        taken.add(cube_names[ds_name].lower())
    # Earlier imports use key_only fields for physical key and join columns.
    # Rebuild those columns through the legacy resolver below.
    for ds in dataset_list:
        if ds.get("fields"):
            ds["fields"] = [f for f in ds["fields"]
                            if not read_stash(f).get("key_only")]
    datasets = {ds["name"]: ds for ds in dataset_list}
    relationships = model.get("relationships") or []
    _declare_legacy_columns(datasets, relationships, model.get("metrics") or [], issues)
    local_fields = {}
    for ds_name, metric, scope in _dataset_metrics(datasets):
        fields = datasets[ds_name].get("fields") or []
        if not any(read_stash(field).get("raw_column") for field in fields):
            continue
        if pick_expression(metric.get("expression"), dialect)[0] is None:
            continue
        try:
            used_fields = expression_fields(metric["expression"], [f["name"] for f in fields], scope)
        except ConversionError:
            continue  # The measure builder reports unusable local expressions.
        local_fields.setdefault(ds_name, set()).update(used_fields)
    for ds in dataset_list:
        for field in ds.get("fields") or []:
            stash = read_stash(field)
            if not stash.get("raw_column"):
                continue
            expr, _ = pick_expression(field.get("expression"), dialect)
            described = set(field) - {"name", "expression", "nonportable_extensions"}
            if (described or set(stash) - {"raw_column"} or foreign_vendor_extensions(field)
                    or field["name"] in local_fields.get(ds["name"], ())
                    or (expr is not None and not is_simple_identifier(expr))):
                # A local metric needs its field to survive import even if the
                # join that originally declared the raw column is later removed.
                stash.pop("raw_column")
                stash.setdefault("public", False)
                write_stash(field, stash)

    for rel in relationships:
        scope = f"Model '{name}': relationship '{rel.get('name', '<unnamed>')}'"
        if (require_str(rel, "from", scope) not in datasets
                or require_str(rel, "to", scope) not in datasets):
            raise ConversionError(f"{scope} references an unknown dataset")

    model_stash = read_stash(model)

    # What every later stage needs to know about each cube, worked out once. Resolving
    # any of it per stage would let the stages disagree -- about which names collide,
    # about which members exist, and so about `{CUBE.member}` vs `{CUBE}.column` and
    # where a measure lands.
    plan = {cube_names[ds_name]: _CubePlan.of(ds, cube_names[ds_name], dialect,
                                              f"Model '{name}': dataset '{ds_name}'", issues)
            for ds_name, ds in datasets.items()}

    tables = _reference_tables(plan, cube_names)

    base_relationships = relationships
    joins_by_cube, join_parked_by_cube, relationships = _build_joins(
        relationships, cube_names, issues, datasets, plan)
    measures_by_cube = _build_measures(
        model, cube_names, plan, tables, datasets, relationships, base_cube, dialect,
        issues, joins_by_cube, base_relationships=base_relationships)

    # Cubes, grouped by the file they belong in: several datasets can share one
    # stashed original path, in which case they go back into the same file.
    stashed_paths = model_stash.get("cube_files") or {}
    files_content = {}
    emitted_members = {}
    cubes_by_name = {}
    for ds_name, ds in datasets.items():
        cname = cube_names[ds_name]
        cube = _build_cube(ds, plan[cname], tables, joins_by_cube.get(cname),
                           measures_by_cube.get(cname),
                           join_parked_by_cube.get(cname), dialect, issues)
        cubes_by_name[cname] = cube
        stashed = stashed_paths.get(cname)
        path = (safe_relative_path(stashed, f"cube '{cname}'") if stashed
                else cube_file(cname))
        files_content.setdefault(path, {}).setdefault("cubes", []).append(cube)
        # The members the cube really carries -- including a synthesized primary key, a
        # merged geo dimension and measures restored from the stash -- which is what a
        # generated view has to disambiguate against.
        emitted_members[cname] = [
            m["name"] for key in ("dimensions", "measures", "segments")
            for m in _member_entries(cube.get(key))
            if isinstance(m, dict) and m.get("name")]

    restore_source_templates(cubes_by_name, datasets, cube_names)

    # Cubes a previous import set aside because their source has no static form (a
    # runtime template) go back verbatim, into the file they came from.
    for cname, cube in (model_stash.get("templated_cubes") or {}).items():
        if cname.lower() in {emitted.lower() for emitted in cubes_by_name}:
            # Cube refuses two cubes of one name, so the stashed one cannot ride along.
            raise ConversionError(
                f"stashed cube '{cname}' has the name of a dataset in this model; "
                f"rename the dataset or remove the stashed cube")
        stashed = stashed_paths.get(cname)
        path = (safe_relative_path(stashed, f"cube '{cname}'") if stashed
                else cube_file(cname))
        files_content.setdefault(path, {}).setdefault("cubes", []).append(cube)

    for vpath, views in _build_views(model, model_stash, cube_names, relationships,
                                     datasets, base_cube, emitted_members,
                                     issues, cubes_by_name, base_relationships=base_relationships).items():
        if any(p.dropped for p in plan.values()):
            _drop_unavailable_view_members(views, cubes_by_name, emitted_members, issues)
        files_content.setdefault(vpath, {}).setdefault("views", []).extend(views)

    if not _a_view_carries_the_model(model_stash):
        _carry_model_on_a_cube(model, cubes_by_name, issues)

    # Snapshot the final native definition, after key flags and stash overrides.
    # Import can then report a Cube edit before restoring an authoritative saved
    # expression. Presentation-only edits do not invalidate this record.
    for cube in cubes_by_name.values():
        for key in ("dimensions", "measures"):
            for member in _member_entries(cube.get(key)):
                parked = (member.get("meta") or {}).get("ossie") or {}
                if parked.get("expression"):
                    parked["expression_signature"] = native_expression_signature(member)

    files = {path: dump_yaml(content) for path, content in files_content.items()}

    # Files a prior import could not convert (`.js` models, Jinja-templated YAML,
    # non-model YAML) restore verbatim.
    for fname, text in (model_stash.get("extra_files") or {}).items():
        path = safe_relative_path(fname, "stashed extra file")
        if path in files:
            # These restore verbatim, so letting one land on a generated path would
            # replace a converted cube or view with arbitrary text and report nothing.
            raise ConversionError(
                f"stashed extra file '{path}' would overwrite the generated model "
                f"file of the same name; rename the dataset or the stashed file.")
        files[path] = text
    return files, issues


def _declare_legacy_columns(datasets, relationships, model_metrics, issues):
    """Keep accepting older warehouse documents whose keys name source columns.

    Declared fields always win. Only an undeclared bare identifier receives the
    old source-column interpretation; no datatype or calculation is inferred.
    """
    legacy_fields = {}
    # Model metric placement depends on the declared fields. Reserve its possible
    # measure names before creating any legacy fields.
    model_metric_names = _model_metric_measure_names(model_metrics)

    def declare(ds_name, names, scope):
        ds = datasets.get(ds_name)
        if ds is None or not isinstance(names, list):
            return  # The ordinary structural validation diagnoses this.
        lookup = lookup_map(f["name"] for f in ds.get("fields") or [])
        aliases = legacy_fields.setdefault(ds_name, {})
        metrics = ds.get("metrics")
        metrics = metrics if isinstance(metrics, list) else []
        metric_names = model_metric_names | _model_metric_measure_names(metrics) | {
            sanitize_name(m["name"], "metric", set()).lower() for m in metrics
            if isinstance(m, dict) and isinstance(m.get("name"), str)}
        for index, name in enumerate(names):
            if not is_simple_identifier(name) or resolve_identifier(lookup, name) is not None:
                continue
            key = normalize_identifier(name)
            if key in aliases:
                names[index] = aliases[key]
                continue
            field_name = name
            if sanitize_name(name, scope, set()).lower() in metric_names:
                base, suffix = f"source__{name}", 2
                field_name = base
                while (sanitize_name(field_name, scope, set()).lower() in metric_names
                       or resolve_identifier(lookup, field_name) is not None):
                    field_name, suffix = f"{base}_{suffix}", suffix + 1
                aliases[key] = names[index] = field_name
            field = {"name": field_name, "expression": {"nonportable_dialects": [
                {"dialect": DIALECT_ANSI, "expression": name}]}}
            write_stash(field, {"raw_column": True})
            ds.setdefault("fields", []).append(field)
            lookup = lookup_map(f["name"] for f in ds["fields"])
            issues.add(IssueType.APPROXIMATED, scope,
                       f"undeclared field '{ds_name}.{name}' interpreted as a legacy source "
                       "column; declared a column-only field (key dimensions are private)")

    for ds_name, ds in datasets.items():
        declare(ds_name, ds.get("primary_key"), f"dataset '{ds_name}': primary_key")
        if isinstance(ds.get("unique_keys"), list):
            for index, key in enumerate(ds["unique_keys"]):
                declare(ds_name, key, f"dataset '{ds_name}': unique_keys[{index}]")
    for rel in relationships:
        for side in ("from", "to"):
            declare(rel.get(side), rel.get(side + "_columns"),
                    f"relationship '{rel.get('name', '<unnamed>')}'")


def _drop_unavailable_view_members(views, cubes, emitted_members, issues):
    """A restored view must not reference fields or joins just dropped by export."""
    for view in views:
        if not isinstance(view.get("cubes"), list):
            continue
        kept = []
        for entry in view.get("cubes") or []:
            path = str(entry.get("join_path", "")).split(".")
            if any(name not in cubes for name in path):
                # Cubes in verbatim JS/Jinja files have no static member inventory.
                kept.append(entry)
                continue
            unavailable = any(
                right not in {j["name"] for j in cubes[left].get("joins") or []}
                for left, right in zip(path, path[1:]))
            if unavailable:
                issues.add(IssueType.DROPPED_INVALID_REFERENCE, f"view '{view['name']}'",
                           f"join_path '{entry.get('join_path')}' dropped because its join "
                           "is unavailable after dropping fields without a usable dialect")
                continue
            members = set(emitted_members[path[-1]])
            entry = dict(entry)
            for key in ("includes", "excludes"):
                values = entry.get(key)
                if not isinstance(values, list):
                    continue
                retained = [v for v in values if (v.get("name") if isinstance(v, dict) else v)
                            in members | {"*"}]
                if retained != values:
                    issues.add(IssueType.DROPPED_INVALID_REFERENCE, f"view '{view['name']}'",
                               f"{key} on '{entry['join_path']}' dropped references to "
                               "members that did not export")
                entry[key] = retained
            if entry.get("includes") != []:
                kept.append(entry)
        view["cubes"] = kept


# --- ai_context -----------------------------------------------------------------

def _ai_context_to_meta(ai_context):
    """Split an Ossie `ai_context` into (Cube prose, parked original).

    Cube's `meta.ai_context` is free text, so the instructions go there verbatim
    and any synonyms are appended as prose -- which is how Cube's own
    documentation expresses them ("Common acronyms: LC = Lucky Charms"). The
    structured original is parked under `meta.ossie.ai_context` whenever the prose
    alone would not restore it, so the Ossie round trip stays exact.
    """
    if not ai_context:
        return None, None
    instructions = instructions_of(ai_context)
    synonyms = synonyms_of(ai_context)
    examples = examples_of(ai_context)

    parts = [instructions] if instructions else []
    if synonyms:
        parts.append("Also known as: " + ", ".join(str(s) for s in synonyms) + ".")
    if examples:
        parts.append("Example questions: "
                     + " ".join(str(e) for e in examples))
    prose = "\n".join(parts) if parts else None

    # Import reads a bare prose value back as {"instructions": prose}. Anything
    # else -- a plain string, synonyms, examples, extra keys -- needs the original.
    round_trips = (isinstance(ai_context, dict)
                   and set(ai_context) == {"instructions"}
                   and ai_context.get("instructions") == prose)
    return prose, (None if round_trips else ai_context)


def _build_meta(ai_context, stashed_meta, parked_extra):
    """Assemble a Cube `meta` from the Ossie AI context, a stashed original meta,
    and anything Ossie-only that needs parking.

    Braces are escaped in everything sourced from Ossie: Cube compiles every string in
    a model as a Python f-string, so an unescaped `{` -- routine in a parked JSON blob,
    and plausible in AI instructions -- makes the whole model fail to compile. The
    stashed original meta is left byte-identical; it was written for Cube already.
    """
    prose, parked_ai = _ai_context_to_meta(ai_context)
    meta = {}
    if prose:
        meta["ai_context"] = escape_braces_for_cube(prose)
    for key, value in (stashed_meta or {}).items():
        meta[key] = value
    parked = dict(parked_extra or {})
    if parked_ai is not None:
        parked["ai_context"] = parked_ai
    if parked:
        meta["ossie"] = escape_braces_for_cube(parked)
    return meta


def _apply_member_labels(member, field):
    """Put an Ossie field's label/description/ai_context back on a Cube member.

    Only the merged `geo` dimension needs this as a step of its own: every other
    dimension is assembled in one place that already does it. Its `meta` is merged
    rather than replaced, since the stashed host may carry Cube-side keys of its own.
    """
    if field.get("label"):
        member["title"] = escape_braces_for_cube(field["label"])
    if field.get("description"):
        member["description"] = escape_braces_for_cube(field["description"])
    meta = _build_meta(field.get("ai_context"), member.get("meta"), {})
    if meta:
        member["meta"] = meta


def _ordered(obj, order):
    """Re-key a dict so the well-known Cube keys come first, in their documented
    order, with anything restored from the stash following."""
    out = {k: obj[k] for k in order if k in obj}
    for key, value in obj.items():
        if key not in out:
            out[key] = value
    return out


# --- cubes ----------------------------------------------------------------------

def _build_cube(ds, plan, tables, joins, measures, join_extensions, dialect,
                issues):
    cname = plan.cname
    ds_name = ds["name"]
    scope = f"dataset '{ds_name}'"
    stash = read_stash(ds)
    cube = {"name": cname}

    kind, value = parse_source(ds.get("source"), ds_name)
    cube[kind] = escape_braces_for_cube(value)
    if ds.get("description"):
        cube["description"] = escape_braces_for_cube(ds["description"])

    parked = {}
    if plan.unique_keys:
        parked["unique_keys"] = [[plan.restored_fields[n] for n in k]
                                 for k in plan.unique_keys]
        # Same-named source columns retain the legacy spelling. Aliases,
        # calculations, geo halves and column-only fields need explicit field
        # semantics so import cannot reinterpret a field name as a column.
        if any(n in plan.references or n in plan.inline_sql
               for key in plan.unique_keys for n in key):
            parked["key_fields"] = True
        issues.add(IssueType.PARKED_IN_META, scope,
                   "unique_keys have no Cube field; parked under meta.ossie")
    foreign = foreign_vendor_extensions(ds)
    if foreign:
        parked["nonportable_extensions"] = foreign
    if plan.key_from_unique_keys:
        # Recorded before the meta is assembled, so re-import does not hand back a
        # `primary_key` the Ossie model never declared: `unique_keys` is restored on its
        # own, and promoting it was a Cube requirement rather than something the document
        # said.
        parked["key_from_unique_keys"] = True
    if join_extensions:
        parked["join_extensions"] = join_extensions
        issues.add(IssueType.PARKED_IN_META, scope,
                   f"a Cube join carries no metadata field, so relationship "
                   f"nonportable_extensions for {', '.join(sorted(join_extensions))} are "
                   f"parked under meta.ossie.join_extensions")
    cube_extras = dict(stash.get("cube_extras") or {})
    stashed_meta = cube_extras.pop("meta", None)

    output_joins = list(joins or [])
    # Joins a prior import could not represent go back at their original indices.
    # Merge them before primary-key validation: Cube requires a key for these joins
    # just as it does for relationships represented natively in Ossie.
    for item in sorted(stash.get("extra_joins") or [], key=lambda x: x.get("index", 0)):
        output_joins.insert(min(item.get("index", 0), len(output_joins)), item["join"])

    dimensions = _build_dimensions(ds, plan, tables, dialect, issues)
    # Keys name declared fields, including computed fields. A geo coordinate is
    # the exception: its merged Cube dimension has no scalar SQL to mark as a key.
    pk_names = []
    taken = {d["name"].lower() for d in dimensions}
    # Measures have already been allocated. A private key dimension can choose a
    # new name, whereas renaming those measures here would break view references.
    taken.update(m["name"].lower() for m in (measures or []))
    taken.update(n.lower() for n in plan.members)
    # `plan.primary_key`, not the dataset's own field: the plan is where the fallback to
    # `unique_keys` is resolved, and every stage has to agree on the answer.
    for entry in plan.primary_key:
        field = entry
        if field in plan.dropped:
            raise ConversionError(f"{scope}: key field '{entry}' has no usable expression")
        member = plan.names.get(field)
        match = next((d["name"] for d in dimensions if d["name"] == member
                      and d.get("type") != "geo"), None)
        if match:
            pk_names.append(match)
            continue
        preferred = (stash.get("key_dimensions") or {}).get(plan.restored_fields[field], entry)
        name = _unique_pk_dimension_name(preferred, taken)
        taken.add(name.lower())
        field_def = next(f for f in ds["fields"] if f["name"] == field)
        ctype = _dimension_type(field_def, read_stash(field_def), f"{ds_name}.{field}", issues)
        dimensions.append({
            "name": name, "sql": plan.inline_sql[field], "type": ctype,
            "primary_key": True, "public": False,
            "meta": {"ossie": {"key_field": plan.restored_fields[field]}},
        })
        pk_names.append(name)
    for dim in dimensions:
        if dim["name"] in pk_names:
            dim["primary_key"] = True
    # Native dimension names normally recover the field key directly. A merged
    # geo coordinate needs the coordinate field name recorded instead.
    key_fields = [plan.restored_fields[n] for n in plan.primary_key]
    if key_fields and pk_names != key_fields:
        parked["primary_key"] = key_fields
        parked["key_fields"] = True
    if plan.key_from_unique_keys and pk_names:
        issues.add(IssueType.APPROXIMATED, scope,
                   f"no primary_key, so the first unique_keys entry "
                   f"({', '.join(plan.primary_key)}) is marked as the Cube primary key; "
                   f"Cube requires one on any cube that declares a join")
    if output_joins and not pk_names:
        issues.add(IssueType.DROPPED_NO_CUBE_EQUIVALENT, scope,
                   "declares a relationship but no primary_key or unique_keys, and Cube "
                   "requires a primary key on any cube with a join ('primary key for "
                   "<cube> is required when join is defined') -- the model will not "
                   "compile until the dataset declares one")

    meta = _build_meta(ds.get("ai_context"), stashed_meta, parked)
    if meta:
        cube["meta"] = meta
        if "ai_context" in meta:
            issues.add(IssueType.CUBE_LEVEL_AI_CONTEXT_INERT, scope,
                       "Cube's agent reads ai_context only on views and members, "
                       "so this cube-level value has no effect in Cube")

    # Dimensions a prior import could not express as an Ossie field (a `switch` one,
    # which has no sql) go back at their original positions.
    for item in sorted(stash.get("extra_dimensions") or [],
                       key=lambda x: x.get("index", 0)):
        dimensions.insert(min(item.get("index", 0), len(dimensions)),
                          item["dimension"])
    if dimensions:
        cube["dimensions"] = [_ordered(d, _DIM_KEY_ORDER) for d in dimensions]

    if output_joins:
        cube["joins"] = output_joins
    measures = [_ordered(m, _MEASURE_KEY_ORDER) for m in (measures or [])]
    bindings = None
    for measure in measures:
        parked = (measure.get("meta") or {}).get("ossie") or {}
        origin = parked.get("dataset_metric")
        if isinstance(origin, dict) and "signature" not in origin:
            if bindings is None:
                bindings = field_signatures(dimensions, cname)
            origin = unescape_braces_from_cube(origin)
            used_fields = expression_fields(origin["expression"], bindings, f"{cname}.{measure['name']}")
            origin["bindings"] = {f: bindings[f] for f in sorted(used_fields)}
            if key_signature := count_key_signature(measure, cube, dimensions):
                origin["key_signature"] = key_signature
            origin["signature"] = origin_signature(measure, origin)
            parked["dataset_metric"] = escape_braces_for_cube(origin)
    # Measures a prior import could not express in Ossie (multi-stage ones) go back
    # at their original indices, interleaved with the ones rebuilt from metrics.
    for item in sorted(stash.get("extra_measures") or [],
                       key=lambda x: x.get("index", 0)):
        measures.insert(min(item.get("index", 0), len(measures)), item["measure"])
    if measures:
        cube["measures"] = measures

    # Cube keeps one namespace per cube for dimensions, measures and segments alike
    # ("orders cube: revenue defined more than once"), so a field and a metric of the
    # same name make a model Cube refuses to compile. Checked here, where every
    # member the cube will carry is known -- including a synthesized primary key, a
    # merged geo dimension, and measures restored from the stash.
    _reject_member_collisions(cname, dimensions, measures, cube_extras, issues)

    for key, value in cube_extras.items():
        cube[key] = value
    return _ordered(cube, _CUBE_KEY_ORDER)


def _reject_member_collisions(cname, dimensions, measures, cube_extras, issues):
    seen = {}
    segments = cube_extras.get("segments")
    if isinstance(segments, dict):
        # The mapping form: keyed by name, with the body as the value.
        segments = [{"name": name} for name in segments]
    groups = [("dimension", dimensions), ("measure", measures),
              ("segment", segments or [])]
    for kind, members in groups:
        for member in members:
            if not isinstance(member, dict) or not member.get("name"):
                continue
            key = str(member["name"]).lower()
            if key in seen:
                first_kind, first_name = seen[key]
                raise ConversionError(
                    f"Cube '{cname}': {first_kind} '{first_name}' and {kind} "
                    f"'{member['name']}' share a name; Cube keeps one member "
                    f"namespace per cube, so rename one in the Ossie model.")
            seen[key] = (kind, member["name"])


@dataclasses.dataclass(frozen=True)
class _CubePlan:
    """Everything the later stages need to know about one cube.

    These seven facts were seven parallel dicts keyed by cube name, threaded through the
    build functions one parameter at a time -- `_build_measures` took thirteen. They are
    all answers about the same cube, so they travel together.

    `names`     Ossie field name -> the Cube dimension name it becomes.
    `restored_fields` the field names import emits (geo dimensions split again).
    `inline_sql` Ossie field name -> Cube SQL to substitute for it (a split geo half,
                which exists only in Ossie and so has no member to reference).
    `references` the members that must be addressed as `{CUBE.member}`, keyed by every
                accepted spelling.
    `lookup`    every field/dimension name, keyed by every accepted spelling, for
                canonicalizing a reference.
    `members`   every member name the cube will carry, stashed ones included -- what a
                generated name has to avoid.
    `dropped`   fields with no expression in a usable dialect, which become no dimension.
    `primary_key` the dataset's declared key fields.
    `unique_keys` every canonical unique-key entry, including secondary keys.
    `key_fields`  all fields needed to preserve either kind of key.
    """

    cname: str
    names: dict
    inline_sql: dict
    restored_fields: dict
    references: dict
    lookup: dict
    members: frozenset
    dropped: frozenset
    primary_key: tuple
    unique_keys: tuple
    key_fields: frozenset
    key_from_unique_keys: bool

    @classmethod
    def of(cls, ds, cname, dialect, scope, issues):
        names, inline_sql = _resolve_dimension_names(ds, dialect, scope)
        stash = read_stash(ds)
        dropped = frozenset(_undialected_fields(ds, dialect))
        key, unique_keys, from_unique = _primary_key_fields(ds, dropped, issues)
        key_fields = frozenset(key) | frozenset(n for k in unique_keys for n in k)
        lookup = dict(names)
        lookup.update({dname: dname for dname in names.values()})
        return cls(
            cname=cname,
            names=names,
            inline_sql=inline_sql,
            restored_fields={f["name"]: (f"{names[f['name']]}_{read_stash(f)['geo']['part']}"
                                        if read_stash(f).get("geo") else names[f["name"]])
                             for f in ds.get("fields") or []},
            references=_reference_members(ds, names, dialect),
            lookup=lookup,
            members=frozenset(
                {names[f["name"]] for f in ds.get("fields") or []
                 if not read_stash(f).get("raw_column") or f["name"] in key_fields}
                | {str(item["dimension"]["name"])
                   for item in (stash.get("extra_dimensions") or [])
                   if (item.get("dimension") or {}).get("name")}
                | {str(item["measure"]["name"])
                   for item in (stash.get("extra_measures") or [])
                   if (item.get("measure") or {}).get("name")}
                | _stashed_segment_names(stash)),
            dropped=dropped,
            primary_key=key,
            unique_keys=unique_keys,
            key_fields=key_fields,
            key_from_unique_keys=from_unique,
        )


def _primary_key_fields(ds, dropped, issues):
    """(canonical primary key, unique keys, whether primary came from unique keys).

    Cube needs a primary key on any cube that declares a join, and several source
    formats have no primary-key concept at all -- a Databricks metric view does not --
    so the converter falls back to the first `unique_keys` entry, which identifies a row
    just as well. Without that fallback the information sat parked in `meta.ossie` while
    Cube refused the model for want of exactly it.
    """
    names = lookup_map(f["name"] for f in ds.get("fields") or [])
    def checked(key, label):
        if not isinstance(key, list):
            raise ConversionError(f"Dataset '{ds['name']}': {label} must be a list of field names")
        resolved = []
        for name in key:
            field = resolve_identifier(names, name) if isinstance(name, str) else None
            if field is None:
                raise ConversionError(f"Dataset '{ds['name']}': {label} references undeclared "
                                      f"field '{name}'")
            resolved.append(field)
        unavailable = [n for n in resolved if n in dropped]
        if unavailable:
            issues.add(IssueType.NO_USABLE_DIALECT, f"dataset '{ds['name']}': {label}",
                       f"key dropped: fields {', '.join(unavailable)} have no usable "
                       "expression; the entire constraint is dropped")
            return []
        return resolved
    declared = checked(ds.get("primary_key") if ds.get("primary_key") is not None else [],
                       "primary_key")
    unique_keys = ds.get("unique_keys") if ds.get("unique_keys") is not None else []
    if not isinstance(unique_keys, list):
        raise ConversionError(f"Dataset '{ds['name']}': unique_keys must be a list of field lists")
    unique = tuple(key for index, k in enumerate(unique_keys)
                   if (key := tuple(checked(k, f"unique_keys[{index}]"))))
    if declared:
        return tuple(declared), unique, False
    for candidate in unique:
        columns = candidate
        if columns:
            return tuple(columns), unique, True
    return (), unique, False


def _reference_members(ds, dim_names, dialect):
    """Members that must be addressed as `{CUBE.member}` rather than `{CUBE}.column`.

    Only a member whose expression is something other than its own same-named column
    needs the reference form, because that form makes Cube inline the member's SQL. A
    plain member is identical either way, and the raw-column form is what survives a
    round trip without stashing the spelling.
    """
    needed = {}
    for field in (ds.get("fields") or []):
        fname = field.get("name")
        dname = dim_names.get(fname)
        if not dname:
            continue
        if read_stash(field).get("raw_column"):
            continue
        expr, _ = pick_expression(field.get("expression"), dialect)
        if expr is None:
            # No usable dialect: this field becomes no dimension at all, so claiming
            # it as a member would make a metric over it emit `{CUBE.name}` --
            # "orders.legacy_amount cannot be resolved", in Cube's words.
            continue
        if not is_simple_identifier(expr) or expr.strip() != dname:
            # Both spellings map to the Cube name: an expression is authored against the
            # Ossie field name, which for a sanitized name is not the Cube one --
            # `Gross Amount` becomes the dimension `gross_amount`.
            needed[dname] = dname
            needed[fname] = dname
    return needed


def _park_expression(parked, expression, used):
    """Record what it takes to hand this expression back unchanged.

    Cube holds one `sql` per member, so only the dialect export chose survives natively.
    Two things can be lost on the way back:

    - the *label*: vendor SQL emitted as Cube's `sql` would be re-imported as `ANSI_SQL`,
      which misleads the next converter. Recording the dialect name is enough for that.
    - the *alternatives*: an Ossie expression may carry several dialects, and the others
      have nowhere to go in Cube at all. Nothing short of the whole object brings them
      back, so a multi-dialect expression is parked entire.
    """
    dialects = (expression or {}).get("nonportable_dialects") or []
    if (expression or {}).get("sql") is not None or len(dialects) > 1:
        parked["expression"] = expression
        return
    if used is None and len(dialects) == 1:
        # The verbatim-restore path hands back the Cube SQL a previous import stashed
        # rather than picking a dialect, so it has no `used` to pass -- but the label
        # still has to survive, or Cube's `sql` is re-imported as ANSI_SQL. A
        # `DATABRICKS` metric restored from the stash lost its label on exactly this
        # path, one cycle later than the label loss already fixed for the direct one.
        used = dialects[0].get("dialect")
    if used not in (None, DIALECT_ANSI):
        parked["dialect"] = used


def _report_dialect_fallback(issues, scope, used, preferred):
    """Note when an expression came from a dialect that was not asked for.

    Emitted rather than dropped: a model whose only expressions are `DATABRICKS` still
    converts, and Cube passes SQL through to the data source, so it is right whenever the
    Cube model reads that warehouse. Pass `--dialect` to make the choice explicit.
    """
    if used in (None, DIALECT_ANSI, DIALECT_OSSIE_SQL, preferred):
        return
    issues.add(IssueType.APPROXIMATED, scope,
               f"no ANSI_SQL expression; used the first warehouse dialect on offer "
               f"('{used}'). "
               f"Cube passes SQL to the data source, so this is correct where the "
               f"model reads that warehouse -- pass --dialect {used} to say so.")


def _report_weekday_numbering(issues, scope, expression, used, member, *, decomposed=False):
    if used != DIALECT_OSSIE_SQL or not has_dayofweek_part(expression.get("sql")):
        return
    # Restored native SQL or filters can replace the portable expression entirely.
    # A decomposed metric distributes its expression across generated measures.
    def contains_weekday_sql(value):
        if isinstance(value, list):
            return any(contains_weekday_sql(item) for item in value)
        if isinstance(value, dict):
            return any(has_dayofweek_part(item) if key == "sql" else contains_weekday_sql(item)
                       for key, item in value.items())
        return False

    if (decomposed or has_dayofweek_part(member.get("sql"))
            or contains_weekday_sql(member.get("filters")) or contains_weekday_sql(member.get("case"))):
        issues.add(IssueType.APPROXIMATED, scope,
                   "portable DAYOFWEEK uses ISO weekdays (Monday = 1, Sunday = 7); "
                   "Cube passes it through to the warehouse, whose weekday numbering may differ")


def _undialected_fields(ds, dialect):
    """Field names with no expression in a usable dialect, so no Cube dimension."""
    return {field.get("name") for field in (ds.get("fields") or [])
            if field.get("name")
            and pick_expression(field.get("expression"), dialect)[0] is None}


def _geo_half_sql(field, geo, dialect, scope, issues=None, element=None):
    """The Cube SQL a split geo half reads: the stashed spelling when import
    recorded one, else the raw column the field's expression names.

    Import records the spelling only when the expression would not regenerate it,
    so the common `{CUBE}.lat` case travels with no `sql` in the stash at all.
    `{CUBE}` rather than bare on the way back, so the snippet stays correct when a
    reference inlines it into another cube's SQL (`requalify_self_refs` renames
    the alias as it crosses).

    With `issues`, a portable weekday extraction is reported under `element`,
    the `dataset.field` name the other dimension issues use."""
    if geo.get("sql") is not None:
        return geo["sql"]
    expr, used = pick_expression(field.get("expression"), dialect)
    if expr is None:
        raise ConversionError(
            f"{scope}: geo half '{field.get('name')}' has no stashed sql and no "
            f"expression in a usable dialect")
    expr = expr.strip()
    if is_simple_identifier(expr):
        return "{CUBE}." + expr
    sql = qualify_bare_columns(expr, used)
    if issues is not None:
        _report_weekday_numbering(issues, element, field["expression"], used, {"sql": sql})
    return sql


def _resolve_dimension_names(ds, dialect, scope):
    """Map each of a dataset's fields to the Cube dimension name it becomes.

    Sanitization and collision detection happen here and nowhere else, so every
    stage agrees on the result. Two subtleties the mapping has to get right:

    - A collision is an error, not a silent merge. Sanitizing with a fresh `taken`
      set per field would hide one.
    - The two halves of a split `geo` dimension map back to the *single* dimension
      they merge into, so `location_latitude` resolves to `location`.

    Returns (names, inline_sql). `inline_sql` holds the fields whose name exists
    only in Ossie -- the two halves of a split geo dimension -- mapped to the Cube
    SQL a reference to them must be replaced by, since Cube has neither a column nor
    a member of that name.
    """
    names, inline_sql = {}, {}
    taken = set()
    geo_halves = {}  # base -> {part: field name}, for validating the pair
    # Real members keep their names; column-only dependencies take an unused
    # private member name if materializing one would otherwise collide.
    for field in sorted(ds.get("fields") or [], key=lambda f: bool(read_stash(f).get("raw_column"))):
        fname = require_str(field, "name", f"{scope}: field")
        geo = read_stash(field).get("geo")
        if geo:
            base, part = geo.get("of"), geo.get("part")
            if part not in ("latitude", "longitude"):
                raise ConversionError(
                    f"{scope}: field '{fname}' has a geo part '{part}'; expected "
                    f"'latitude' or 'longitude'")
            if not base:
                raise ConversionError(
                    f"{scope}: field '{fname}' has a geo stash with no 'of'")
            seen = geo_halves.setdefault(base, {})
            if part in seen:
                raise ConversionError(
                    f"{scope}: fields '{seen[part]}' and '{fname}' both claim the "
                    f"{part} of geo dimension '{base}'")
            if not seen and base.lower() in taken:
                # The base is the name of the merged Cube dimension, so it cannot
                # also be an ordinary dimension -- that would emit two members of
                # the same name. Order must not decide whether this is caught, so
                # it is checked here rather than left to sanitize_name.
                raise ConversionError(
                    f"{scope}: geo dimension '{base}' collides with another field "
                    f"of that name; rename one in the Ossie model.")
            seen[part] = fname
            taken.add(base.lower())
            names[fname] = base
            inline_sql[fname] = _geo_half_sql(field, geo, dialect, scope)
            continue
        dname = (_unique_pk_dimension_name(fname, taken) if read_stash(field).get("raw_column")
                 else sanitize_name(fname, f"{scope}: field", taken))
        taken.add(dname.lower())
        names[fname] = dname
        if read_stash(field).get("raw_column"):
            expr, _ = pick_expression(field.get("expression"), dialect)
            if expr is not None:
                inline_sql[fname] = ("{CUBE}." + expr if is_simple_identifier(expr)
                                     else qualify_bare_columns(expr))
    for base, seen in geo_halves.items():
        missing = {"latitude", "longitude"} - set(seen)
        if missing:
            raise ConversionError(
                f"{scope}: geo dimension '{base}' is missing its "
                f"{' and '.join(sorted(missing))} half")
    return names, inline_sql


def _build_dimensions(ds, plan, tables, dialect, issues):
    """Build a cube's dimensions from an Ossie dataset's fields.

    Fields carrying a `geo` stash are re-merged into the single Cube dimension they
    were split from.
    Dimension names come from `plan.names` (see `_resolve_dimension_names`) rather
    than being sanitized again here.
    """
    ds_name = ds["name"]
    cname = plan.cname
    dim_names = plan.names
    # Built by target dimension name rather than by list position: a geo dimension
    # is assembled from two fields that may appear in either order and need not be
    # adjacent, so an insertion index computed mid-loop is not a safe way to hold
    # its place. `order` records first appearance of each target name, which is
    # well defined however the halves are arranged.
    order, built, geo_parts = [], {}, {}
    for field in (ds.get("fields") or []):
        fname = require_str(field, "name", f"dataset '{ds_name}': field")
        stash = read_stash(field)
        dname = dim_names[fname]
        if stash.get("raw_column"):
            if fname not in plan.key_fields and fname not in plan.dropped:
                continue
            stash = {k: v for k, v in stash.items() if k != "raw_column"}
            stash["public"] = False
        if dname not in order:
            order.append(dname)
        if "geo" in stash:
            geo = stash["geo"]
            slot = geo_parts.setdefault(dname, {})
            slot[geo["part"]] = _geo_half_sql(field, geo, dialect,
                                              f"dataset '{ds_name}'", issues,
                                              f"{ds_name}.{fname}")
            if "host" in geo:
                slot["host"] = geo["host"]
            if geo["part"] == "latitude":
                # The half the host rides on is also where the merged dimension's
                # label, description and ai_context are read back from: import puts
                # them on both halves natively rather than in the stash, so one of
                # the two has to be nominated.
                slot["labels"] = field
            continue

        expr, used = pick_expression(field.get("expression"), dialect)
        if expr is None:
            issues.add(IssueType.NO_USABLE_DIALECT, f"{ds_name}.{fname}",
                       "no ANSI_SQL expression and no warehouse dialect Cube could "
                       "pass through; field dropped")
            continue
        _report_dialect_fallback(issues, f"{ds_name}.{fname}", used, dialect)

        dim = {"name": dname}
        if "sql" in stash:
            # The exact Cube spelling a prior import saw.
            dim["sql"] = stash["sql"]
        elif is_simple_identifier(expr):
            # A single-column dimension keeps the bare form (`sql: status`), the
            # style Cube's own documentation uses for plain dimensions.
            dim["sql"] = ossie_expr_to_cube_sql(expr, cname, tables)
        else:
            # A computed expression qualifies its raw columns as `{CUBE}.column`:
            # Cube interpolates the sql verbatim into generated queries, so a bare
            # column is ambiguous the moment the cube is joined against a table
            # sharing the name. `{CUBE}` is the reference Cube's documentation
            # recommends -- and, unlike a `{member}` reference, it means the same
            # thing whether or not a field shadows the column's name.
            dim["sql"] = qualify_bare_columns(
                ossie_expr_to_cube_sql(expr, cname, tables), used)
        if stash.get("case") is not None:
            # A `case` dimension carries its conditions instead of `sql`, and Cube
            # rejects a dimension declaring both ("dimensions.size does not match any
            # of the allowed types"). The generated sql is redundant anyway: the CASE
            # expression it holds is what `case` says.
            dim.pop("sql", None)
        dim["type"] = _dimension_type(field, stash, f"{ds_name}.{fname}", issues)
        if field.get("label"):
            dim["title"] = escape_braces_for_cube(field["label"])
        if field.get("description"):
            dim["description"] = escape_braces_for_cube(field["description"])
        parked = {}
        if stash.get("synthetic_key"):
            parked["synthetic_key"] = True
        foreign = foreign_vendor_extensions(field)
        if foreign:
            parked["nonportable_extensions"] = foreign
        # Cube's `type` is coarser than Ossie's `datatype` (Integer/Decimal/Float all
        # become `number`), so the precise one is parked whenever importing would not
        # recover it. `meta.ossie` is Cube-side, so this costs the Ossie document
        # nothing -- unlike a custom_extension, which every other spoke would warn
        # about and discard.
        if "dimension" not in field:
            # The Ossie field carried no dimension role -- it is a fact. Cube has one
            # kind of dimension, so the block is emitted regardless; recording its
            # absence is what stops re-import handing back a dimension.
            parked["no_role"] = True
        _park_expression(parked, field.get("expression"), used)
        dt = field.get("datatype")
        if dt and DEFAULT_DATATYPE_FOR_CUBE_TYPE.get(dim["type"]) != dt:
            parked["datatype"] = dt
        elif not dt:
            # Ossie says not to infer a scalar type from `is_time` alone, so the
            # absence is recorded: Cube's `type: time` would otherwise come back as
            # `datatype: DateTime`, asserting something the model never said.
            parked["untyped"] = True
        # Keys the exporter consumes itself rather than writing onto the dimension:
        # `sql`/`type` are an older stash shape, `dim_type` supplies the Cube type,
        # and `geo` was used to merge the halves back together.
        extras = {k: v for k, v in stash.items()
                  if k not in ("sql", "type", "dim_type", "meta", "geo", "synthetic_key")}
        meta = _build_meta(field.get("ai_context"), stash.get("meta"), parked)
        if meta:
            dim["meta"] = meta
        for key, value in extras.items():
            dim[key] = value

        _report_weekday_numbering(issues, f"{ds_name}.{fname}", field["expression"], used, dim)
        built[dname] = dim
    # Both halves are guaranteed present by _resolve_dimension_names, which
    # validates the pair before anything is built.
    for base, slot in geo_parts.items():
        dim = {"name": base, "type": "geo",
               "latitude": {"sql": slot["latitude"]},
               "longitude": {"sql": slot["longitude"]}}
        for key, value in (slot.get("host") or {}).items():
            dim[key] = value
        _apply_member_labels(dim, slot.get("labels") or {})
        built[base] = dim

    # A name in `order` with nothing built is a field dropped for want of a usable
    # dialect; it simply does not appear.
    return [built[n] for n in order if n in built]


def _unique_pk_dimension_name(entry, taken):
    """A valid, unused Cube identifier for a synthesized primary-key dimension.

    The obvious name is the primary-key entry itself, but a computed or geo
    dimension may already own it -- in which case emitting a second dimension of
    that name would produce an invalid cube, and overwriting the existing one would
    lose a member. So a suffix is added until the name is free.
    """
    base = sanitize_name(entry, "primary key", set())
    if base.lower() not in taken:
        return base
    for n in range(1, 100):
        candidate = f"{base}_pk" if n == 1 else f"{base}_pk_{n}"
        if candidate.lower() not in taken:
            return candidate
    raise ConversionError(
        f"cannot find a free dimension name for primary key '{entry}'; rename the "
        f"colliding members in the Ossie model.")


def _dimension_type(field, stash, scope, issues):
    """Choose the Cube `type`, which every dimension must declare."""
    if "type" in stash:
        # An older stash from before datatypes were mapped natively.
        return stash["type"]
    if stash.get("dim_type"):
        # A Cube type the datatype cannot regenerate (`switch` maps to String like an
        # ordinary dimension, and String maps back to `string`), recorded on import.
        return stash["dim_type"]
    datatype = field.get("datatype")
    explicit_is_time = (field.get("dimension") or {}).get("is_time")
    if datatype:
        ctype = DATATYPE_TO_DIM_TYPE.get(datatype)
        if ctype is None:
            raise ConversionError(f"{scope}: unknown datatype '{datatype}'")
        if explicit_is_time is True and ctype != "time":
            issues.add(IssueType.DROPPED_NO_CUBE_EQUIVALENT, scope,
                       f"is_time is true but datatype '{datatype}' maps to Cube "
                       f"type '{ctype}'; Cube marks time dimensions by type, so "
                       f"the temporal role is not carried")
        elif explicit_is_time is False and ctype == "time":
            issues.add(IssueType.DROPPED_NO_CUBE_EQUIVALENT, scope,
                       f"is_time is false but datatype '{datatype}' maps to Cube "
                       f"type 'time', which Cube always treats as a time dimension; "
                       f"the opt-out is not carried")
        return ctype
    if explicit_is_time:
        return "time"
    issues.add(IssueType.APPROXIMATED, scope,
               "no datatype; emitted as Cube type 'string', which Cube requires")
    return "string"


# --- joins ----------------------------------------------------------------------

def _member_entries(collection):
    """A member collection as a list of entries, from either Cube spelling.

    `dimensions`/`measures`/`segments` may be a list of entries carrying `name` or a
    mapping keyed by name. Assuming a list meant mapping-form segments were skipped when
    collecting the members a generated view has to disambiguate -- so a segment named
    `users_id` and a prefixed `users.id` both reached the view as `users_id`.
    """
    if isinstance(collection, dict):
        return [{"name": name} for name in collection]
    return list(collection or [])


def _stashed_segment_names(stash):
    """Names of the segments a stash carries, in either Cube spelling.

    Cube accepts `segments:` as a list of entries carrying `name` *or* as a mapping keyed
    by name. Handling only the list form meant a mapping iterated as bare strings and was
    skipped -- so a generated measure could take a name a restored segment also uses, and
    the collision check missed it for the same reason, emitting a model Cube rejects.
    """
    segments = (stash.get("cube_extras") or {}).get("segments")
    if isinstance(segments, dict):
        return {str(name) for name in segments}
    return {str(seg["name"]) for seg in (segments or [])
            if isinstance(seg, dict) and seg.get("name")}


def _build_joins(relationships, cube_names, issues, datasets, plan):
    """Group Ossie relationships into per-cube `joins` lists.

    A stashed `declared_on`/`relationship` restores the original declaring side and
    type. Without either metadata or a portable cardinality, the join defaults to
    `many_to_one` on `from`. An explicit portable cardinality takes precedence
    over the saved type and follows the join's emitted endpoint order.

    Returns (joins_by_cube, parked_by_cube). A Cube join entry takes only
    name/sql/relationship, so a relationship's foreign-vendor extensions have nowhere
    to go on the join itself; they ride on the declaring cube's `meta.ossie` keyed by
    the join target, which keeps a multi-vendor model lossless.
    """
    joins_by_cube = {}
    parked_by_cube = {}
    declared_targets = {}
    kept_relationships = []
    for rel in relationships:
        rname = rel.get("name", "<unnamed>")
        from_cols = rel.get("from_columns") or []
        to_cols = rel.get("to_columns") or []
        if not isinstance(from_cols, list) or not isinstance(to_cols, list) \
                or not from_cols or not to_cols:
            raise ConversionError(
                f"Relationship '{rname}': from_columns and to_columns are required "
                f"lists")
        if len(from_cols) != len(to_cols):
            raise ConversionError(
                f"Relationship '{rname}': from_columns ({len(from_cols)}) and "
                f"to_columns ({len(to_cols)}) must have the same length")

        unavailable = []
        for side, columns in (("from", from_cols), ("to", to_cols)):
            target = plan[cube_names[rel[side]]]
            for column in columns:
                field = resolve_identifier(lookup_map(list(target.names)), str(column))
                if field in target.dropped:
                    unavailable.append(f"{rel[side]}.{field}")
        if unavailable:
            issues.add(IssueType.NO_USABLE_DIALECT, f"relationship '{rname}'",
                       f"relationship dropped: fields {', '.join(unavailable)} have no "
                       "usable expression; the entire join is dropped")
            continue

        stash = read_stash(rel)
        from_cube = cube_names[rel["from"]]
        to_cube = cube_names[rel["to"]]
        declared_on = stash.get("declared_on")
        relationship = stash.get("relationship", "many_to_one")
        if declared_on is not None and declared_on not in (from_cube, to_cube):
            # The saved type was relative to the original declaring cube.
            # Discard both records if that cube is no longer an endpoint.
            issues.add(
                IssueType.APPROXIMATED, f"relationship '{rname}'",
                f"the stash records this join as declared on cube '{declared_on}', "
                f"which is neither '{from_cube}' nor '{to_cube}' -- the dataset was "
                f"renamed since import, so the recorded orientation and "
                f"'{relationship}' cardinality are both dropped; using the Ossie relationship")
            declared_on, relationship = None, "many_to_one"

        reversed_endpoints = declared_on == to_cube
        if reversed_endpoints:
            own, other = to_cube, from_cube
            own_cols, other_cols = to_cols, from_cols
            own_ds, other_ds = rel["to"], rel["from"]
        else:
            own, other = from_cube, to_cube
            own_cols, other_cols = from_cols, to_cols
            own_ds, other_ds = rel["from"], rel["to"]

        if "cardinality" in rel:
            cardinalities = {
                "ManyToOne": ("many_to_one", "one_to_many"),
                "OneToMany": ("one_to_many", "many_to_one"),
                "OneToOne": ("one_to_one", "one_to_one"),
            }
            try:
                forward, backward = cardinalities[rel["cardinality"]]
            except (KeyError, TypeError):
                raise ConversionError(
                    f"Relationship '{rname}': cardinality must be ManyToOne, "
                    "OneToMany, or OneToOne") from None
            relationship = backward if reversed_endpoints else forward
        ds = datasets[own_ds]
        if (not plan[own].primary_key and plan[own].dropped
                and (ds.get("primary_key") or ds.get("unique_keys"))):
            issues.add(IssueType.NO_USABLE_DIALECT, f"relationship '{rname}'",
                       "join dropped: the declaring cube's required key was dropped "
                       "because it has no usable expression")
            continue

        join = {"name": other, "relationship": relationship}
        def reference(dataset_name, column):
            ds = datasets[dataset_name]
            field = resolve_identifier(lookup_map(f["name"] for f in ds.get("fields") or []),
                                       str(column))
            if field is None:
                raise ConversionError(f"Relationship '{rname}': '{column}' is not a "
                                      f"declared field of '{dataset_name}'")
            target = cube_names[dataset_name]
            if field in plan[target].dropped:
                raise ConversionError(f"Relationship '{rname}': field '{dataset_name}.{field}' "
                                      "has no usable expression")
            if field in plan[target].inline_sql:
                sql = plan[target].inline_sql[field]
                return sql if target == own else requalify_self_refs(sql, target)
            alias = "CUBE" if target == own else target
            member = plan[target].names[field]
            return ("{" + alias + "." + member + "}" if field in plan[target].references
                    else "{" + alias + "}." + member)
        generated_sql = " AND ".join(
            reference(own_ds, a) + " = " + reference(other_ds, b)
            for a, b in zip(own_cols, other_cols))
        unchanged = ("field_binding" not in stash
                     or stash["field_binding"] == relationship_binding(rel, datasets))
        join["sql"] = stash["sql"] if "sql" in stash and unchanged else generated_sql
        if "sql" in stash and not unchanged:
            issues.add(IssueType.APPROXIMATED, f"relationship '{rname}'",
                       "declared field bindings changed; regenerated the native join SQL")
        for key, value in stash.items():
            if key not in ("declared_on", "relationship", "sql", "field_binding"):
                join[key] = value
        if rel.get("ai_context"):
            # A Cube join entry takes only name/sql/relationship -- no `meta` -- so
            # unlike every other level there is nowhere to park this.
            issues.add(IssueType.DROPPED_NO_CUBE_EQUIVALENT,
                       f"relationship '{rname}'",
                       "a Cube join carries no metadata field, so relationship "
                       "ai_context has nowhere to go and is dropped")
        foreign = foreign_vendor_extensions(rel)
        if foreign:
            parked_by_cube.setdefault(own, {})[other] = foreign
        # A Cube cube's `joins` are keyed by target cube name, so it can hold exactly
        # one join per target. Emitting two does not fail: the transpiler keeps the
        # last and silently discards the first, and every query through the lost
        # relationship then joins on the surviving predicate instead -- so a `buyer`
        # query returns seller-joined numbers. Wrong numbers are worse than no output,
        # which is the same reasoning the fan-out mapping follows.
        existing = declared_targets.setdefault(own, {})
        if other in existing:
            raise ConversionError(
                f"Model: relationships '{existing[other]}' and '{rname}' both join "
                f"dataset '{own}' to '{other}'. A Cube cube can declare one join per "
                f"target, and emitting both would silently keep only the second. "
                f"Model the second path as its own dataset (a view over the same "
                f"table) so each join has a distinct target.")
        existing[other] = rname
        joins_by_cube.setdefault(own, []).append(
            _ordered(join, ["name", "sql", "relationship"]))
        kept_relationships.append(rel)
    return joins_by_cube, parked_by_cube, kept_relationships


# --- measures -------------------------------------------------------------------

def _model_metric_measure_names(metrics):
    names = set()
    for metric in metrics:
        if not isinstance(metric, dict) or not isinstance(metric.get("name"), str):
            continue
        stash = read_stash(metric)
        # Dataset imports record their native member separately from a name
        # override. Use the same precedence as _build_dataset_measures so a
        # legacy key cannot claim the member selected by a saved view.
        pinned = stash.get("name") or stash.get("dataset_metric_member")
        names.add((pinned or sanitize_name(metric["name"], "metric", set())).lower())
        measure = stash.get("measure")
        if isinstance(measure, dict) and measure.get("name"):
            names.add(str(measure["name"]).lower())
    return names


def _joined_datasets(joins_by_cube, root):
    """The cubes reachable through the joins actually emitted for this export."""
    seen, pending = set(), [root]
    while pending:
        cube = pending.pop()
        if cube not in seen:
            seen.add(cube)
            pending.extend(join["name"] for join in joins_by_cube.get(cube, ()))
    return seen


def _build_measures(model, cube_names, plan, tables, datasets, relationships,
                    base_cube, dialect, issues, joins_by_cube, *, base_relationships=None):
    """Group Ossie metrics into per-cube `measures` lists."""
    name = model.get("name", "<unnamed>")
    base_cache = []
    def resolve_base():
        if not base_cache:
            base_cache.append(cube_names[_pick_base_cube(
                name, datasets, (relationships if base_relationships is None
                                 else base_relationships), base_cube, cube_names)])
        return base_cache[0]

    # Every measure name the metrics will produce, reserved up front. Allocating part
    # names against only the measures built *so far* made the conversion order-
    # dependent: a composite `ratio` ahead of a metric named `ratio_part_1` took that
    # name first and the later metric then collided, while the reverse order worked.
    reserved = _model_metric_measure_names(model.get("metrics") or [])
    for _, metric, scope in _dataset_metrics(datasets):
        reserved.add(sanitize_name(metric["name"], scope, set()).lower())

    # Which datasets declare each field name, for attributing an unqualified
    # column in a metric expression. Both spellings count -- the Ossie field name
    # and the Cube dimension name it becomes -- since either may be written.
    field_owners = {}
    for cname, cube_plan in plan.items():
        for fname in set(cube_plan.names) | set(cube_plan.names.values()):
            for key in match_keys(fname):
                field_owners.setdefault(key, set()).add(cname)

    refs = _MetricReferences(model, dialect, tables, resolve_base, name,
                             field_owners, set(cube_names.values()), issues)

    restored_fields = _restored_field_names(datasets, cube_names, plan)
    measures_by_cube = {}
    _build_dataset_measures(datasets, cube_names, plan, tables, measures_by_cube,
                            dialect, issues, name, refs)
    refs.reserve_dataset_members(measures_by_cube, plan, reserved)
    for metric in (model.get("metrics") or []):
        mname_raw = require_str(metric, "name", "metric")
        scope = f"metric '{mname_raw}'"
        stash = read_stash(metric)
        # An empty `taken` on purpose: a measure name only has to be unique within
        # its own cube, and which cube this lands on is not known yet. `_place`
        # rejects a collision once the target is decided.
        mname = stash.get("name") or sanitize_name(mname_raw, scope, set())

        if "measure" in stash:
            # The whole-measure record older documents carry (current imports record
            # only the spellings regeneration would not reproduce); restore it
            # verbatim and re-inject the natively mapped metadata.
            measure = dict(stash["measure"])
            target = refs.cube_of_metric(mname_raw)
            measure["name"] = refs.native_name(mname_raw)
            _apply_measure_metadata(
                _restored_model_metric(metric, restored_fields, tables, cube_names), measure, stash)
            _record_model_metric_name(measure, mname_raw, mname, stash, issues, target)
            _place(measures_by_cube, target, measure, name)
            continue

        expr, expression_dialect = pick_expression(metric.get("expression"), dialect)
        if expr is None:
            issues.add(IssueType.NO_USABLE_DIALECT, scope,
                       "no ANSI_SQL expression and no warehouse dialect Cube could "
                       "pass through; metric dropped")
            continue
        _report_dialect_fallback(issues, scope, expression_dialect, dialect)

        missing = _references_a_dropped_field(
            expr, tables, cube_names, plan, expression_dialect)
        if missing:
            # The field has no expression in a usable dialect, so Cube gets no
            # dimension for it -- and a measure referencing one it did not get is a
            # model Cube refuses to compile. The metric goes with the field.
            issues.add(IssueType.NO_USABLE_DIALECT, scope,
                       f"references {', '.join(sorted(missing))}, which has no "
                       f"expression in a usable dialect and so becomes no Cube "
                       f"dimension; the metric is dropped with it")
            continue
        dropped_refs = refs.dropped_references(expr, expression_dialect)
        if dropped_refs:
            # Same reasoning one level up: the referenced *metric* produces no
            # measure, so a `{name}` reference to it is a model Cube refuses.
            issues.add(IssueType.NO_USABLE_DIALECT, scope,
                       f"references metric(s) {', '.join(sorted(dropped_refs))}, "
                       f"which drop for want of a usable dialect and so become no "
                       f"Cube measure; the metric is dropped with them")
            continue
        referenced = refs.datasets_pointed_at(expr, expression_dialect)
        target = refs.cube_of_metric(mname_raw)
        original_name, mname = mname, refs.native_name(mname_raw)

        if len(referenced) > 1 and not (
            stash.get("sql") and referenced <= _joined_datasets(joins_by_cube, target)
        ):
            # Cube resolves a cross-cube member reference by adding an implicit join,
            # so the model needs a join path between these cubes -- which Ossie's
            # expression does not state and this converter cannot verify. Reported for
            # generated measures and for restored SQL whose joins cannot be verified.
            issues.add(IssueType.APPROXIMATED, scope,
                       f"expression spans datasets {', '.join(sorted(referenced))}; "
                       f"Cube reaches the others from '{target}' through an implicit "
                       f"join, so verify a join path exists")

        spans = []
        if not stash.get("sql"):
            spans = aggregate_spans(expr, expression_dialect)
            _report_unsplittable_aggregates(
                issues, scope, expr, target, tables, expression_dialect)
        # Decompose only when some aggregate belongs on another cube than the
        # public measure's. That is where splitting buys correctness: each part is
        # corrected for row multiplication on its own cube. A composite whose
        # aggregates all read the public cube gains nothing from hidden parts --
        # the correction would key on the same cube either way -- so it stays one
        # calculated measure and round-trips verbatim.
        #
        # One such aggregate is enough, and an empty span list satisfies nothing, so
        # the rule needs no count alongside it. Requiring two spans as well meant a
        # lone foreign aggregate in a larger expression went uncorrected:
        # `SUM(users.ltv) + orders.amount` names two datasets, which puts the measure
        # on the base cube, and the sum over `users` was then corrected on `orders`.
        decomposed = any(
            _span_target(refs, expr[s:e], target, expression_dialect) != target for s, e in spans)
        if decomposed:
            public_sql = _decompose_measure(
                expr, spans, mname, target, measures_by_cube, plan,
                name, reserved, refs, expression_dialect=expression_dialect)
            measure = {"name": mname, "sql": public_sql, "type": "number"}
        else:
            measure = _measure_from_expression(
                expr, target, mname, stash, plan, refs,
                expression_dialect=expression_dialect)
        _apply_measure_metadata(_restored_model_metric(metric, restored_fields, tables, cube_names),
                                measure, stash, expression_dialect, decomposed=decomposed)
        # Cube-only keys import found on the measure (`format`, `drill_members`,
        # `public`, ...) ride flat in the stash -- the same protocol dimensions
        # use -- and go back onto the rebuilt measure as written.
        for key, value in stash.items():
            if key not in _METRIC_STASH_CONSUMED:
                measure[key] = value
        _report_weekday_numbering(issues, scope, metric["expression"], expression_dialect,
                                 measure, decomposed=decomposed)
        _record_model_metric_name(measure, mname_raw, original_name, stash, issues, target)
        _place(measures_by_cube, target, measure, name)
    return measures_by_cube


def _record_model_metric_name(measure, raw_name, requested_name, stash, issues, target):
    """Keep the Ossie name when its native slot belongs to a dataset metric."""
    native_name = measure["name"]
    parked = measure.setdefault("meta", {}).setdefault("ossie", {})
    parked["model_scoped"] = True
    if native_name != requested_name or stash.get("model_metric_name"):
        parked["model_metric_name"] = escape_braces_for_cube(raw_name)
    if native_name != requested_name:
        issues.add(IssueType.APPROXIMATED, f"metric '{raw_name}'",
                   f"dataset metric keeps its Cube member name; model metric exported as "
                   f"'{target}.{native_name}'")


def _dataset_metrics(datasets):
    """Dataset metrics have a local namespace shared with the dataset's fields."""
    for ds_name, ds in datasets.items():
        metrics = ds.get("metrics", [])
        if metrics is None:
            metrics = []
        if not isinstance(metrics, list):
            raise ConversionError(f"Dataset '{ds_name}': 'metrics' must be a list")
        taken = {normalize_identifier(f["name"]) for f in ds.get("fields") or []}
        for metric in metrics:
            scope = f"dataset '{ds_name}' metric"
            if not isinstance(metric, dict):
                raise ConversionError(f"{scope} must be a mapping")
            raw = require_str(metric, "name", scope)
            scope += f" '{raw}'"
            key = normalize_identifier(raw)
            if key in taken:
                raise ConversionError(
                    f"{scope}: fields and metrics share one dataset namespace; "
                    f"name '{raw}' is declared more than once")
            taken.add(key)
            yield ds_name, metric, scope


def _qualify_dataset_metric(expr, dialect, dataset, fields, scope, renamed_fields=None,
                            raw_columns=None):
    """Rewrite only parsed column spans, preserving literals and SQL spelling."""
    expr = expr.strip()
    quote = "`" if dialect in BACKTICK_DIALECTS else '"'

    def reference(name, quoted=False):
        return (name if not quoted and is_referenceable_name(name)
                else quote + name.replace(quote, quote * 2) + quote)

    replacements = {}
    for column, field in local_columns(expr, dialect, fields, scope):
        ident = column.this
        start, end = ident.meta.get("start"), ident.meta.get("end")
        if field is None:
            if raw_columns is None:
                continue  # Preserve source.column in the restored Ossie expression.
            first = column.parts[0].meta.get("start")
            if not all(isinstance(i, int) for i in (first, start, end)):
                raise ConversionError(f"{scope}: cannot resolve '{column.sql()}' in SQL")
            sentinel = f"__ossie_source_{len(raw_columns)}__"
            while sentinel.casefold() in expr.casefold():
                sentinel += "_"
            raw_columns[sentinel] = "{CUBE}." + escape_braces_for_cube(expr[start:end + 1])
            replacements[first, end + 1] = sentinel
            continue
        if not isinstance(start, int) or not isinstance(end, int):
            raise ConversionError(f"{scope}: cannot resolve field '{ident.name}' in SQL")
        field = (renamed_fields or {}).get(field, field)
        replacements[start, end + 1] = (
            reference(dataset) + "." + reference(field) if dataset is not None
            else reference(field, quoted=bool(ident.args.get("quoted"))))
    for (start, end), replacement in sorted(replacements.items(), reverse=True):
        expr = expr[:start] + replacement + expr[end:]
    return expr


def _restored_field_names(datasets, cube_names, plan):
    # The field resolver also knows declared keys, legacy columns and split geo
    # fields. Use the same final aliases for dataset and saved model metrics.
    return {cname: {field: member for field, member in p.restored_fields.items()
                    if field not in p.dropped}
            for cname, p in plan.items()}


def _restored_model_metric(metric, restored_fields, tables, cube_names):
    """Rebind saved SQL to the field and dataset names emitted on re-import."""
    renamed_datasets = lookup_map({name: cube for name, cube in cube_names.items() if name != cube})

    def rewrite(sql, dialect):
        tree = parse_expression(sql, dialect)
        if tree is None:
            return sql
        replacements = {}
        leading = len(sql) - len(sql.lstrip())
        for column in tree.find_all(sqlglot.exp.Column):
            if len(column.parts) != 2:
                continue
            owner, field = column.parts
            def written(identifier):
                return ('"' + identifier.name.replace('"', '""') + '"'
                        if identifier.args.get("quoted") else identifier.name)
            cube = resolve_identifier(tables.datasets, written(owner))
            names = restored_fields.get(cube)
            if names is None:
                continue
            original = resolve_identifier(lookup_map(names.keys()), written(field))
            if original is None:
                continue
            replacements_to_make = []
            if names[original] != original:
                replacements_to_make.append((field, names[original]))
            renamed_owner = resolve_identifier(renamed_datasets, written(owner))
            if renamed_owner is not None:
                replacements_to_make.append((owner, renamed_owner))
            for identifier, replacement in replacements_to_make:
                start, end = identifier.meta.get("start"), identifier.meta.get("end")
                if not isinstance(start, int) or not isinstance(end, int):
                    continue
                quote = "`" if dialect in BACKTICK_DIALECTS else '"'
                if identifier.args.get("quoted") or not is_referenceable_name(replacement):
                    replacement = quote + replacement.replace(quote, quote * 2) + quote
                replacements[start + leading, end + leading + 1] = replacement
        for (start, end), replacement in sorted(replacements.items(), reverse=True):
            sql = sql[:start] + replacement + sql[end:]
        return sql

    expression = metric.get("expression") or {}
    restored = dict(expression)
    if expression.get("sql") is not None:
        restored["sql"] = rewrite(expression["sql"], DIALECT_OSSIE_SQL)
    if expression.get("nonportable_dialects") is not None:
        restored["nonportable_dialects"] = [
            {**entry, "expression": rewrite(entry["expression"], entry["dialect"])}
            if entry["dialect"] in SQL_DIALECT_READERS else dict(entry)
            for entry in expression["nonportable_dialects"]
        ]
    return {**metric, "expression": restored}


def _build_dataset_measures(datasets, cube_names, plan, tables, measures_by_cube,
                            dialect, issues, model_name, model_refs):
    # Local expressions contain no metric references, so model-level metric names
    # must never shadow their fields. Ownership comes from the declaring dataset,
    # including COUNT(*) and other expressions with no field reference.
    # Import splits merged geo dimensions back into coordinate fields. Those
    # names, rather than the merged member name, define the restored namespace.
    restored_fields = _restored_field_names(datasets, cube_names, plan)
    restored_names = {c: {normalize_identifier(n) for n in fields.values()}
                      for c, fields in restored_fields.items()}
    pinned_members = {}
    for ds_name, metric, _ in _dataset_metrics(datasets):
        stash = read_stash(metric)
        if pinned := stash.get("name") or stash.get("dataset_metric_member"):
            pinned_members.setdefault(ds_name, set()).add(pinned.lower())
    for ds_name, metric, scope in _dataset_metrics(datasets):
        target = cube_names[ds_name]
        fields = [f["name"] for f in datasets[ds_name].get("fields") or []]
        aliases = {field: member for field, member in restored_fields[target].items()
                   if field != member}
        expression = metric["expression"]
        restored_expression = expression
        if expression.get("sql") is not None:
            try:
                sql = _qualify_dataset_metric(expression["sql"], DIALECT_OSSIE_SQL,
                                              None, fields, scope, aliases)
            except ConversionError as exc:
                expression = {key: value for key, value in expression.items() if key != "sql"}
                restored_expression = expression
                issues.add(IssueType.APPROXIMATED, scope,
                           f"{exc}; ignored the primary SQL expression")
            else:
                if aliases:
                    restored_expression = {**expression, "sql": sql}
        expr, used = pick_expression(expression, dialect)
        if expr is None:
            issues.add(IssueType.NO_USABLE_DIALECT, scope,
                       "no ANSI_SQL expression and no warehouse dialect Cube could "
                       "pass through; metric dropped")
            continue
        _report_dialect_fallback(issues, scope, used, dialect)
        raw_columns = {}
        try:
            qualified = _qualify_dataset_metric(expr, used, ds_name, fields, scope,
                                                raw_columns=raw_columns)
        except ConversionError as exc:
            issues.add(IssueType.DROPPED_NO_CUBE_EQUIVALENT, scope, f"{exc}; metric dropped")
            continue
        refs = _MetricReferences({}, dialect, tables, lambda: None, model_name,
                                 {}, set(cube_names.values()), issues, raw_columns=raw_columns)
        missing = _references_a_dropped_field(qualified, tables, cube_names, plan, used)
        if missing:
            issues.add(IssueType.NO_USABLE_DIALECT, scope,
                       f"references {', '.join(sorted(missing))}, which has no "
                       "expression in a usable dialect; metric dropped")
            continue
        stash = read_stash(metric)
        pinned = stash.get("name") or stash.get("dataset_metric_member")
        mname = pinned or sanitize_name(metric["name"], scope, set())
        taken = {m["name"].lower() for m in measures_by_cube.get(target, [])}
        taken.update(n.lower() for n in plan[target].members)
        if not pinned:
            taken.update(pinned_members.get(ds_name, ()))

        def occupied(candidate):
            return (candidate.lower() in taken or
                    (not pinned and model_refs.requests_member(target, candidate)))

        # A restored local identity has priority. For newly authored names keep
        # the original rule: a model-level measure gets its requested slot.
        if occupied(mname):
            base = f"{target}__{mname}"
            mname, suffix = base, 2
            while occupied(mname):
                mname, suffix = f"{base}_{suffix}", suffix + 1
        if "measure" in stash:
            measure = {**stash["measure"], "name": mname}
        else:
            measure = _measure_from_expression(
                qualified, target, mname, stash, plan, refs, expression_dialect=used)
        # Store the local expression with its scope, rather than handing the
        # model-level importer an unqualified expression in the wrong namespace.
        # The local origin below preserves top-level sql. If a native edit invalidates
        # it, the new Cube formula must use the import dialect, never an opaque label.
        native_dialect = None if used == DIALECT_OSSIE_SQL else used
        _apply_measure_metadata({**metric, "expression": {}}, measure, stash, native_dialect)
        if aliases and restored_expression.get("nonportable_dialects"):
            # Fields re-import under their sanitized Cube identifiers. A local
            # expression must name those fields too, rather than restore dangling
            # references such as "Net Amount" when its field is now net_amount.
            entries = []
            for entry in restored_expression.get("nonportable_dialects") or []:
                if entry["dialect"] not in SQL_DIALECT_READERS:
                    issues.add(
                        IssueType.APPROXIMATED, scope,
                        f"field names were sanitized, but the opaque "
                        f"{entry['dialect']} alternative cannot be rewritten; "
                        "preserved unchanged for review")
                    entries.append(entry)
                    continue
                try:
                    rewritten = _qualify_dataset_metric(entry["expression"], entry["dialect"],
                                                        None, fields, scope, aliases)
                except ConversionError as exc:
                    issues.add(IssueType.DROPPED_NO_CUBE_EQUIVALENT, scope, f"{exc}; metric dropped")
                    break
                entries.append({**entry, "expression": rewritten})
            else:
                restored_expression = {**restored_expression, "nonportable_dialects": entries}
            if len(entries) != len(restored_expression["nonportable_dialects"]):
                continue
        try:
            expression_fields(restored_expression, restored_fields[target].values(), scope)
        except ConversionError as exc:
            issues.add(IssueType.DROPPED_NO_CUBE_EQUIVALENT, scope, f"{exc}; metric dropped")
            continue
        for key, value in stash.items():
            if key not in _METRIC_STASH_CONSUMED:
                measure[key] = value
        local_name = metric["name"]
        if normalize_identifier(local_name) in restored_names[target]:
            local_name, suffix = mname, 2
            while normalize_identifier(local_name) in restored_names[target]:
                local_name, suffix = f"{mname}_{suffix}", suffix + 1
            issues.add(
                IssueType.APPROXIMATED, scope,
                f"restored field names would collide with this metric's name; "
                f"the restored dataset metric is named '{local_name}'")
        restored_names[target].add(normalize_identifier(local_name))
        origin = {"name": local_name, "expression": restored_expression}
        overrides = {k: stash[k] for k in ("name", "sql", "type", "filters", "measure")
                     if k in stash}
        if local_name != metric["name"] and local_name != mname:
            # A restored field (for example a geo half) can occupy the original
            # local metric name without occupying its Cube measure name. Keep
            # that native identity when the Ossie-only name must change.
            overrides.setdefault("name", mname)
        if overrides:
            origin["overrides"] = overrides
        measure.setdefault("meta", {}).setdefault("ossie", {})["dataset_metric"] = (
            escape_braces_for_cube(origin))
        _report_weekday_numbering(issues, scope, expression, used, measure)
        _place(measures_by_cube, target, measure, model_name)


# Metric stash keys the exporter consumes itself rather than writing onto the
# measure: identity (`cube`, `name`), spellings regeneration would not reproduce
# (`sql`, `filters`, `type`), natively mapped metadata (`title`, `meta`), and the
# legacy whole-measure record (`measure`).
_METRIC_STASH_CONSUMED = frozenset(
    {"cube", "measure", "sql", "filters", "type", "name", "title", "meta",
     "model_metric_name", "dataset_metric_member", "integer_sum_grain", "integer_sum_keys"})


def _pinned_cube(stash, metric_name, known_cubes, issues):
    """The cube a metric's stash pins its measure to, when that cube still exists.

    The recorded name is a *cube* name written by the import that produced this
    document, and nothing re-checked it against the model as it now stands. A dataset
    renamed since then left the measure keyed to a cube no longer built, while the
    per-dataset loop collects buckets by current name -- so the metric vanished from
    the output with nothing said. Dropping the stale pin falls back to the derivation
    an unpinned metric already uses, which puts the measure on a cube that exists.
    """
    cube = stash.get("cube")
    if cube is None or cube in known_cubes:
        return cube
    issues.add(
        IssueType.APPROXIMATED, f"metric '{metric_name}'",
        f"the stash pins this metric to cube '{cube}', which this model no longer "
        f"has -- the dataset was renamed since import, so the owning cube is derived "
        f"from the expression instead")
    return None


@functools.lru_cache(maxsize=256)
def _native_columns(text, source_dialect):
    """Columns requiring native parsing before portable reference rewriting."""
    if source_dialect not in BACKTICK_DIALECTS:
        return ()
    tree = parse_expression(text, source_dialect)
    return tuple(tree.find_all(sqlglot.exp.Column)) if tree is not None else ()


def _mask_native_literals(text, source_dialect, substitutions):
    """Hide native literals and comments from portable identifier rewrites."""
    try:
        tokens = native_tokens(text, source_dialect)
    except UnattributableSQL:
        # Export retains its existing opaque fallback for unparseable SQL.
        return text
    spans, cursor = [], 0
    for token in tokens:
        if text[cursor:token.start].strip():
            spans.append((cursor, token.start, False))
        if token.token_type.name.endswith("STRING"):
            spans.append((token.start, token.end + 1, True))
        cursor = token.end + 1
    if text[cursor:].strip():
        spans.append((cursor, len(text), False))
    for start, end, literal in reversed(spans):
        name = f"__ossie_literal_{len(substitutions)}__"
        marker = f"'{name}'" if literal else f"/*{name}*/"
        substitutions[marker] = escape_braces_for_cube(text[start:end])
        text = text[:start] + marker + text[end:]
    return text


class _MetricReferences:
    """The namespace a model-level expression's bare identifiers resolve in.

    The expression language's namespacing: a bare identifier in a metric expression
    is a reference to another metric (columns are addressed as `dataset.column`
    there). Cube's form for that is a *measure* reference -- `{measure}` on the same
    cube, `{cube.measure}` across cubes -- so rendering an expression needs to know,
    for every metric name, the measure name it becomes and the cube that measure
    lands on.

    A bare identifier that is *not* a metric but is a declared field of exactly one
    dataset is attributed to that dataset. Converters commonly emit a source table's
    columns unqualified -- the Databricks importer writes `SUM(ss_ext_sales_price)`,
    because in a metric view an unqualified column *means* the source -- and reading
    that as opaque SQL placed the aggregate on whatever cube the rest of the
    expression suggested: a measure over a column that cube does not even have. The
    declared fields say which dataset the name can only belong to; a name declared
    on several datasets stays untouched.

    The cube is resolved recursively: a metric defined purely over other metrics
    (`avg_order_value = total_amount / orders__count`) belongs where its references
    point, when they all point one place. A reference cycle is rejected -- Cube
    itself refuses cyclic member references.
    """

    def __init__(self, model, dialect, tables, resolve_base, model_name,
                 field_owners, known_cubes, issues, *, raw_columns=None):
        self._tables = tables
        self._raw_columns = raw_columns or {}
        self._resolve_base = resolve_base
        self._model_name = model_name
        self._field_owners = field_owners  # match key -> {cubes declaring the field}
        self._index = {}     # match key -> canonical key
        self._native_masks = {}  # (text, target, dialect) -> native reference masks
        self._details = {}   # canonical key -> {measure, stash_cube, expr, cube}
        self._local_members = {}
        self._reserved_names = set()
        self._allocated_names = {}
        for metric in (model.get("metrics") or []):
            raw = metric.get("name")
            if not isinstance(raw, str):
                continue
            stash = read_stash(metric)
            expr, expression_dialect = None, None
            if "measure" not in stash:
                expr, expression_dialect = pick_expression(metric.get("expression"), dialect)
            canonical = normalize_identifier(raw)
            for key in match_keys(raw):
                self._index.setdefault(key, canonical)
            self._details[canonical] = {
                "name": raw,
                "measure": stash.get("name") or sanitize_name(
                    raw, f"metric '{raw}'", set()),
                "stash_cube": _pinned_cube(stash, raw, known_cubes, issues),
                # None means no usable dialect; a verbatim-restored measure has no
                # expression to scan but still exists to be referenced.
                "expr": expr,
                "dialect": expression_dialect,
                "verbatim": "measure" in stash,
                "cube": None,
            }

    def requests_member(self, target, name):
        """Whether an unallocated model metric wants this native slot."""
        return any(detail["measure"].lower() == name.lower()
                   and (detail["expr"] is not None or detail["verbatim"])
                   and self._cube_of(key, ()) == target
                   for key, detail in self._details.items())

    def reserve_dataset_members(self, measures_by_cube, plan, reserved):
        self._local_members = {c: {m["name"].lower() for m in measures}
                               for c, measures in measures_by_cube.items()}
        self._reserved_names = reserved
        reserved.update(n for members in self._local_members.values() for n in members)
        self._occupied_members = {c: {n.lower() for n in p.members} for c, p in plan.items()}

    def native_name(self, written_name):
        return self._native_name(resolve_identifier(self._index, written_name))

    def _native_name(self, key):
        name = self._details[key]["measure"]
        if not self._local_members:
            return name
        target = self._cube_of(key, ())
        if name.lower() not in self._local_members.get(target, ()):
            return name
        slot = (target, name.lower())
        if slot not in self._allocated_names:
            base = f"{target}__{name}"
            alias, suffix = base, 2
            while (alias.lower() in self._reserved_names
                   or alias.lower() in self._occupied_members[target]):
                alias, suffix = f"{base}_{suffix}", suffix + 1
            self._allocated_names[slot] = alias
            self._reserved_names.add(alias.lower())
        return self._allocated_names[slot]

    def _referenced_in(self, text, source_dialect=None):
        """{bare identifier -> canonical metric key} for `text`'s metric references.

        Parser-based: only names sqlglot reads as unqualified columns count, so a
        keyword, a function name, or a `dataset.column` head is never mistaken for
        a metric. An unparseable expression yields nothing, leaving its bare names
        as the raw SQL they already were.
        """
        found = {}
        for name in (unqualified_column_names(text, source_dialect) or ()):
            canonical = resolve_identifier(self._index, name)
            if canonical is not None:
                found[name] = canonical
        return found

    def _fields_in(self, text, source_dialect=None):
        """{bare identifier -> the sole dataset declaring it} for `text`.

        The metric namespace wins -- a name that resolves as a metric is never
        read as a field -- and only an unambiguous owner counts: a name declared
        on several datasets is left as the raw SQL it was.
        """
        found = {}
        for name in (unqualified_column_names(text, source_dialect) or ()):
            if resolve_identifier(self._index, name) is not None:
                continue
            owners = None
            for key in match_keys(name):
                if key in self._field_owners:
                    owners = self._field_owners[key]
                    break
            if owners is not None and len(owners) == 1:
                found[name] = next(iter(owners))
        return found

    def datasets_pointed_at(self, text, source_dialect=None):
        """Every dataset `text` reads: dotted references plus attributed fields.

        What decides which cube an aggregate lands on when a metric is decomposed
        -- so an unqualified source column places its aggregate on the dataset
        that declares it, not on whichever cube the rest of the expression named.
        """
        native = {resolve_identifier(self._tables.datasets, c.parts[0].name)
                  for c in _native_columns(text, source_dialect)
                  if len(c.parts) > 1}
        native.discard(None)
        return (set(self._tables.datasets_in(text)) | native
                | set(self._fields_in(text, source_dialect).values()))

    def _native_reference_masks(self, text, target, source_dialect):
        """Bridge backtick identifiers to Cube references without changing literals.

        The portable reference regex intentionally treats backticks as opaque.
        Native column nodes provide the exact spans and decoded identifier names
        needed to resolve those references, including columns absent from fields.
        """
        key = (text, target, source_dialect)
        if key in self._native_masks:
            return self._native_masks[key]
        out = {}
        columns = _native_columns(text, source_dialect)
        tokens = native_tokens(text, source_dialect) if columns else []
        for column in columns:
            parts = column.parts
            if len(parts) < 2:
                continue
            cube = resolve_identifier(self._tables.datasets, parts[0].name)
            if cube is None:
                continue
            start, end = parts[0].meta.get("start"), parts[-1].meta.get("end")
            tail_start = parts[1].meta.get("start")
            tail = None
            if not all(isinstance(i, int) for i in (start, end, tail_start)):
                # SQLGlot's BigQuery parser synthesizes identifiers for quoted
                # dotted paths, dropping positions even on an unquoted prefix.
                # Recover spans from contiguous identifier tokens for safe replacement.
                # Recheck this fallback on SQLGlot upgrades; remove it if the parser
                # retains positions for every part of these paths.
                wanted = [p.name for p in parts]
                def names(token):
                    return (token.text.split(".") if source_dialect == "BIGQUERY"
                            and token.token_type is sqlglot.TokenType.IDENTIFIER
                            else [token.text])
                for i, token in enumerate(tokens):
                    if i and tokens[i - 1].text == ".":
                        continue  # the middle of a longer path
                    found, last = names(token), i
                    while last + 2 < len(tokens) and tokens[last + 1].text == ".":
                        last += 2
                        found += names(tokens[last])
                    # Only a run holding a quoted dotted identifier lost its positions;
                    # an unquoted spelling of the same path is another column node.
                    if found != wanted or all(
                            len(names(t)) == 1 for t in tokens[i:last + 1:2]):
                        continue
                    start, end = token.start, tokens[last].end
                    if len(names(token)) == 1:
                        tail_start = tokens[i + 2].start
                    else:
                        # The head shares its token with the tail's first parts.
                        tail = ".".join(sqlglot.exp.Identifier(
                            this=p.name, quoted=True).sql(dialect="bigquery")
                            for p in parts[1:])
                    break
            if not isinstance(start, int) or not isinstance(end, int):
                continue
            if tail is None:
                if not isinstance(tail_start, int):
                    continue
                tail = text[tail_start:end + 1]
            raw = text[start:end + 1]
            if raw in out:
                continue
            own = cube == target
            alias = "CUBE" if own else cube
            replacement = "{" + alias + "}." + escape_braces_for_cube(tail)
            if len(parts) == 2:
                name = parts[1].name
                inline = resolve_identifier(self._tables.for_cube(cube, "inline_sql"), name)
                member = resolve_identifier(self._tables.for_cube(
                    cube, "references" if own else "columns"), name)
                canonical = resolve_identifier(self._tables.for_cube(cube, "columns"), name)
                if inline is not None:
                    replacement = str(inline) if own else requalify_self_refs(inline, cube)
                elif member is not None:
                    replacement = "{" + alias + "." + member + "}"
                elif own and canonical is not None:
                    replacement = "{CUBE}." + canonical
            out[raw] = (f"__ossie_nref_{len(out)}__", replacement)
        self._native_masks[key] = out
        return out

    def dropped_references(self, expr, source_dialect=None):
        """Names of referenced metrics that produce no measure, transitively."""
        return {self._details[key]["name"]
                for key in self._referenced_in(expr, source_dialect).values()
                if self._drops(key, ())}

    def _drops(self, key, visiting):
        detail = self._details[key]
        if key in visiting:
            self._cycle(visiting + (key,))
        if detail["verbatim"]:
            return False
        if detail["expr"] is None:
            return True
        return any(self._drops(ref, visiting + (key,))
                   for ref in self._referenced_in(detail["expr"], detail["dialect"]).values())

    def cube_of_metric(self, written_name):
        key = resolve_identifier(self._index, written_name)
        return self._cube_of(key, ()) if key else self._resolve_base()

    def _cube_of(self, key, visiting):
        detail = self._details[key]
        if detail["cube"] is not None:
            return detail["cube"]
        if key in visiting:
            self._cycle(visiting + (key,))
        cube = detail["stash_cube"]
        if not cube and detail["expr"] is not None:
            pointed = self.datasets_pointed_at(detail["expr"], detail["dialect"])
            for ref in set(self._referenced_in(detail["expr"], detail["dialect"]).values()):
                pointed.add(self._cube_of(ref, visiting + (key,)))
            cube = next(iter(pointed)) if len(pointed) == 1 else None
        detail["cube"] = cube or self._resolve_base()
        return detail["cube"]

    def _cycle(self, chain):
        named = " -> ".join(self._details[k]["name"] for k in chain)
        raise ConversionError(
            f"Model '{self._model_name}': metric reference cycle: {named}. Cube "
            f"refuses cyclic member references; break the cycle in the Ossie model.")

    def to_cube_sql(self, text, target, context=None, source_dialect=None, context_offset=None):
        """`ossie_expr_to_cube_sql`, with metric references rendered as measures.

        Each referenced name is masked with a sentinel identifier first, so the
        dataset/column rewriting (and its brace escaping) cannot touch it, then the
        sentinel becomes `{measure}` or `{cube.measure}` -- cross-cube when the
        referenced metric's measure lands somewhere other than `target`.

        An attributed field is rewritten to its dotted form first (`ss_ext` ->
        `store_sales.ss_ext`), so the ordinary reference machinery renders it --
        `{CUBE}.column`, `{CUBE.member}`, or the cross-cube `{other.member}` that
        carries the implicit join, whichever the name turns out to be.

        `context` supplies the parseable whole when `text` is a fragment of it --
        a decomposition segment such as `" / ("` cannot be parsed for references
        on its own, but the names found in the whole apply to every fragment. That
        holds for column qualification as much as for references: a fragment is not
        a standalone expression, and reading one as if it were misclassified its
        trailing syntax. The tail of a safe-division ratio,
        `CASE WHEN COUNT(...) = 0 THEN 0 ELSE SUM(...) / COUNT(...) END`, is the
        fragment `" END"`, which parses alone as a bare column named `END` -- so the
        keyword was replaced by `{CUBE}.END`, leaving the CASE unterminated and
        nothing for import to recover. Against the whole, `END` is the terminator it
        is, while a genuine bare column in glue text still qualifies.
        """
        whole = context if context is not None else text
        units = date_unit_spans(whole, source_dialect) if context_offset is not None else []
        attributed = {name: f"{cube}.{name}"
                      for name, cube in self._fields_in(whole, source_dialect).items()}
        unit_marker = "__ossie_unit_"
        if units:
            # Avoid markers present in the expression or introduced by field/reference rewriting.
            avoid = [
                whole,
                *attributed.values(),
                *self._tables.datasets.values(),
                *(v for mapping in (self._tables.references, self._tables.columns,
                                    self._tables.inline_sql)
                  for fields in mapping.values() for v in fields.values()),
            ]
            while any(unit_marker in s for s in avoid):
                unit_marker += "alt_"
        masks, substitutions = {}, {}
        for i, (written, key) in enumerate(
                sorted(self._referenced_in(whole, source_dialect).items())):
            sentinel = f"__ossie_mref_{i}__"
            masks[written] = sentinel
            cube = self._cube_of(key, ())
            member = self._native_name(key)
            substitutions[sentinel] = (
                "{" + member + "}" if cube == target else "{" + cube + "." + member + "}")

        native = self._native_reference_masks(whole, target, source_dialect)
        native_pattern = (re.compile("|".join(map(re.escape, sorted(native, key=len,
                                                                  reverse=True))))
                          if native else None)

        def convert(fragment, offset=None):
            if offset is not None:
                for start, end in reversed(units):
                    if offset <= start and end <= offset + len(fragment):
                        sentinel = f"{unit_marker}{start}__"
                        substitutions[sentinel] = whole[start:end]
                        fragment = fragment[:start - offset] + sentinel + fragment[end - offset:]
            if native_pattern:
                # Token starts exclude text inside native (including raw/triple)
                # literals, even if it contains an otherwise identical reference.
                starts = {t.start for t in native_tokens(fragment, source_dialect)}
                def replace(match):
                    if match.start() not in starts:
                        return match.group(0)
                    sentinel, replacement = native[match.group(0)]
                    substitutions[sentinel] = replacement
                    return sentinel
                fragment = native_pattern.sub(replace, fragment)
            fragment = _mask_native_literals(fragment, source_dialect, substitutions)
            fragment = replace_bare_identifiers(fragment, attributed, source_dialect)
            fragment = replace_bare_identifiers(fragment, masks, source_dialect)
            return ossie_expr_to_cube_sql(fragment, target, self._tables)

        out = convert(text, context_offset)
        # Whatever bare identifiers remain are raw columns (the metric references
        # are sentinels at this point), so they get the same `{CUBE}.column`
        # qualification every other generated member SQL does. The names are taken
        # from the converted whole and only *applied* to the fragment, which is the
        # part `qualify_bare_columns` cannot do for itself.
        names = unqualified_column_names(
            out if context is None else convert(whole, 0), source_dialect)
        out = replace_bare_identifiers(
            out, {name: "{CUBE}." + name for name in names or ()}, source_dialect)
        for sentinel, raw in self._raw_columns.items():
            substitutions[f"{{CUBE}}.{sentinel}"] = raw
            substitutions[sentinel] = raw
        if substitutions:
            # One pass keeps restored literal data from being rewritten again.
            pattern = "|".join(map(re.escape, sorted(substitutions, key=len, reverse=True)))
            out = re.sub(pattern, lambda match: substitutions[match.group(0)], out)
        return out


def _references_a_dropped_field(expr, tables, cube_names, plan, source_dialect=None):
    """`dataset.field` references in `expr` naming a field that becomes no dimension."""
    by_cube_name = {cname: ds_name for ds_name, cname in cube_names.items()}
    canonical = tables.datasets
    dropped_norm = {
        cname: lookup_map(fields)
        for cname, fields in ((c, p.dropped) for c, p in plan.items())
    }
    missing = set()
    for text, quoted in quoted_runs(expr):
        if quoted:
            continue
        # The quoted-reference parser, so `orders."LEGACY_AMOUNT"` is seen as well:
        # matching only unquoted references let a metric over a dropped field survive
        # with a reference to a dimension that was never created.
        for match in DOTTED_REF_RE.finditer(text):
            head, field = split_dotted_ref(match.group(0))
            cname = resolve_identifier(canonical, head)
            if cname is None:
                continue
            fname = resolve_identifier(dropped_norm.get(cname) or {}, field)
            if fname is not None:
                missing.add(f"'{by_cube_name.get(cname, cname)}.{fname}'")
    for column in _native_columns(expr, source_dialect):
        if len(column.parts) != 2:
            continue
        cube = resolve_identifier(canonical, column.parts[0].name)
        if cube is None:
            continue
        field = resolve_identifier(dropped_norm.get(cube) or {}, column.name)
        if field is not None:
            missing.add(f"'{by_cube_name.get(cube, cube)}.{field}'")
    return missing


def _report_unsplittable_aggregates(issues, scope, expr, target, tables,
                                    source_dialect=None):
    """Report an aggregate that has to stay on `target` while reading another dataset.

    Decomposition exists so each aggregate lands on the cube its operand reads and
    Cube corrects it for row multiplication there. The calls named here cannot be
    moved -- an unmodelled call, which may equally be a scalar UDF, or the aggregate
    half of a window function; `unsplittable_aggregate_datasets` says why -- so their
    correction keys on whichever cube the measure happens to sit on.

    Nothing is lost and nothing is hidden, which is what APPROXIMATED is for: the
    output is a fair rendering that simply asserts a placement the converter could not
    verify. Silence was the wrong answer, because this is precisely the case the
    per-measure correction cannot cover.
    """
    stranded = {resolve_identifier(tables.datasets, name) or name
                for name in unsplittable_aggregate_datasets(expr, source_dialect)}
    stranded.discard(target)
    if not stranded:
        return
    named = ", ".join(sorted(stranded))
    issues.add(
        IssueType.APPROXIMATED, scope,
        f"an aggregate reading {named} cannot be lifted onto its own cube -- it is "
        f"an unrecognized call, or a window function -- so it stays on '{target}' "
        f"and Cube corrects it for row multiplication there rather than on {named}; "
        f"verify the value if a join fans {named} out")


def _span_target(refs, piece, fallback, source_dialect=None):
    """The cube one aggregate span belongs on: the sole dataset its operand
    reads (dotted or attributed), else the public measure's own cube."""
    pointed = refs.datasets_pointed_at(piece, source_dialect)
    return next(iter(pointed)) if len(pointed) == 1 else fallback


def _decompose_measure(expr, spans, mname, fallback, measures_by_cube, plan,
                       model_name, reserved, refs, *, expression_dialect=None):
    """Emit one `public: false` measure per aggregate; return the sql referencing them.

    Cube corrects for row multiplication per measure, keyed on the cube that measure
    sits on. A cross-dataset ratio emitted as a single calculated measure gets one
    correction for the whole expression; split into a measure per aggregate, each on
    the cube its operand comes from, each aggregate is corrected on its own terms.
    That is why this is a correctness change and not a formatting one.

    Each part carries `meta.ossie.part_of` so import knows it is generated and skips
    it, recovering the original expression by inlining the references instead.
    """
    # A part name has to be free on whichever cube it lands on, and a Cube member name
    # is unique across dimensions and measures alike -- so the check is over both, and
    # over every cube rather than the one part it happens to land on.
    taken = {m["name"].lower() for ms in measures_by_cube.values() for m in ms}
    taken |= {n.lower() for p in plan.values() for n in p.members}
    # Names later metrics will claim, so allocation does not depend on metric order.
    taken |= {n for n in reserved if n != mname.lower()}
    out, cursor, index = [], 0, 0
    for start, end in spans:
        piece = expr[start:end]
        # Each aggregate lands on the cube its own operand references -- an
        # unqualified column included, when exactly one dataset declares it.
        part_target = _span_target(refs, piece, fallback, expression_dialect)

        index += 1
        part_name = f"{mname}_part_{index}"
        while part_name.lower() in taken:
            index += 1
            part_name = f"{mname}_part_{index}"
        taken.add(part_name.lower())

        part = _measure_from_expression(
            piece, part_target, part_name, {}, plan, refs,
            expression_dialect=expression_dialect)
        part["public"] = False
        part["meta"] = {"ossie": {"part_of": mname}}
        if expression_dialect and expression_dialect != DIALECT_ANSI:
            # A bare count has no SQL carrying its native string casts. Keep
            # provenance on hidden parts too, so default reimport can rebuild it.
            part["meta"]["ossie"]["dialect"] = expression_dialect
        _place(measures_by_cube, part_target, part, model_name)

        out.append(refs.to_cube_sql(expr[cursor:start], fallback, context=expr,
                                    source_dialect=expression_dialect, context_offset=cursor))
        # `{CUBE.x}` for a part on the same cube as the public measure: an explicit
        # name pins the reference to this cube and breaks if it is extended.
        qualifier = "CUBE" if part_target == fallback else part_target
        out.append("{" + f"{qualifier}.{part_name}" + "}")
        cursor = end
    out.append(refs.to_cube_sql(expr[cursor:], fallback, context=expr,
                                source_dialect=expression_dialect, context_offset=cursor))
    return "".join(out)


def _place(measures_by_cube, target, measure, model_name):
    bucket = measures_by_cube.setdefault(target, [])
    if any(m["name"].lower() == measure["name"].lower() for m in bucket):
        raise ConversionError(
            f"Model '{model_name}': two metrics map to measure "
            f"'{measure['name']}' on cube '{target}'; rename one in the Ossie model.")
    bucket.append(measure)


def _reference_tables(plan, cube_names):
    """The prepared reference lookups for a whole model.

    A dataset resolves from either spelling -- its Ossie name or the Cube name it
    sanitizes to -- because a metric is authored against the former and everything
    downstream needs the latter.
    """
    datasets = dict(cube_names)
    datasets.update({cname: cname for cname in cube_names.values()})
    return ReferenceTables.of(
        cube_names=datasets,
        references_by_cube={c: p.references for c, p in plan.items()},
        columns_by_cube={c: p.lookup for c, p in plan.items()},
        inline_sql_by_cube={c: p.inline_sql for c, p in plan.items()})


def _measure_from_expression(expr, target, mname, stash, plan, refs, *,
                             expression_dialect=None):
    """Turn an Ossie metric expression back into a structured Cube measure.

    `COUNT(DISTINCT <the cube's primary key>)` is Cube's bare `type: count` --
    which is how import renders it, precisely because that form stays correct
    whether or not the cube is fanned out. A recognized aggregate over a single
    operand becomes the matching `type` plus `sql`; a canonical filter fold
    (`AGG(CASE WHEN (…) THEN … END)`, exactly the shape Cube's own
    `applyMeasureFilters` renders) is unfolded back into structured `filters`;
    anything else becomes a calculated `type: number` measure carrying the whole
    expression, with metric references rendered as `{measure}` references.

    A stashed `type` wins over the classified one. It is recorded only when the
    two differ -- a `type: number` measure whose sql is a single aggregate, or a
    `count_distinct` declared over the primary key, both of which would otherwise
    come back as the other spelling of the same value.
    """
    measure = {"name": mname}
    key = list(plan[target].primary_key) if target in plan else []
    # The picked expression's label, not the export's preferred warehouse, decides the
    # key casts: only the matching canonical key collapses to Cube's bare count.
    pk_operand = (primary_key_operand(target, key, source_dialect=expression_dialect)
                  if key else None)
    mtype, operand, filters = classify_metric_expression(expr, pk_operand)
    declared = stash.get("type")
    if declared:
        if declared in CALCULATED_MEASURE_TYPES and not filters:
            # A single aggregate the declared type overrides: the whole expression
            # rides as the calculated measure's sql.
            operand = str(expr).strip()
        elif mtype == "count" and operand is None:
            # Declared `count_distinct` over the primary key: the operand is the key
            # itself, which the bare-count collapse set aside.
            operand = pk_operand
        mtype = declared
    if mtype == "count" and operand is None:
        measure["type"] = "count"
    else:
        stashed_sql = stash.get("sql")
        measure["sql"] = (stashed_sql if stashed_sql is not None
                          else refs.to_cube_sql(operand, target, context=expr,
                                                source_dialect=expression_dialect))
        measure["type"] = mtype
    if stash.get("filters"):
        # The original spellings, recorded because regeneration would not
        # reproduce them (a non-canonical reference, an extra key on an entry).
        measure["filters"] = stash["filters"]
    elif filters:
        measure["filters"] = [
            {"sql": refs.to_cube_sql(f, target, context=expr,
                                     source_dialect=expression_dialect)} for f in filters]
    return measure


def _apply_measure_metadata(metric, measure, stash, used_dialect=None,
                            decomposed=False):
    if stash.get("title"):
        # Not escaped: this came out of the stash, so it is already whatever Cube
        # needs it to be. Escaping it again turned a valid `Revenue \{USD\}` into
        # `Revenue \\{USD\\}`. Only Ossie-sourced strings are escaped.
        measure["title"] = stash["title"]
    if metric.get("description"):
        measure["description"] = escape_braces_for_cube(metric["description"])
    parked = {}
    foreign = foreign_vendor_extensions(metric)
    if foreign:
        parked["nonportable_extensions"] = foreign
    # Cube has no field for a measure's result type. Import infers one only for the
    # count family, whose result type does not depend on the operand, so anything else
    # (a `Decimal` sum) would be lost without parking it.
    datatype = metric.get("datatype")
    if datatype and datatype != AGG_TO_RESULT_DATATYPE.get(measure.get("type")):
        parked["datatype"] = datatype
    _park_expression(parked, metric.get("expression"), used_dialect)
    if decomposed:
        # The public half of a decomposition. Recorded so a re-import rebuilds it from its
        # expression instead of restoring it verbatim: restoring kept its references to
        # hidden parts the next export no longer generates, and Cube then refused the
        # model -- "fact.crossing_part_1 cannot be resolved".
        parked["decomposed"] = True
    meta = _build_meta(metric.get("ai_context"), stash.get("meta"), parked)
    if meta:
        measure["meta"] = meta


# --- views ----------------------------------------------------------------------

def _a_view_carries_the_model(model_stash):
    """Whether some view will hold the model's own name, description and AI context.

    Model-level metadata has no Cube field of its own, so it rides on the view that
    represents the model. There are two ways that happens: a hand-authored Ossie document
    has no stashed view set, so export generates a view; or a stashed set records which
    view the model was mapped from. Neither holds for a Cube model that has no views at
    all -- which Cube does not require -- or one with several where none was chosen.
    """
    if "views" not in model_stash:
        return True  # export generates one
    return model_stash.get("mapped_view") is not None


def _carry_model_on_a_cube(model, cubes_by_name, issues):
    """Park model-level metadata on a cube when no view can hold it.

    Without this the metadata was dropped in silence: a cube-only Cube model imported with
    `--name 'Sales Model'` exported to cubes alone, and re-importing had nothing to read
    the name from, so it came back as the synthesized `cube_model`. A description or AI
    context added on the Ossie side went the same way. That contradicts the documented
    lossless `Ossie -> Cube -> Ossie` round trip, and Cube models without views are
    ordinary.

    The carrier is the alphabetically first cube -- deterministic, and independent of both
    dataset ordering and the relationship graph, so export picks the same one every time.
    Import does not depend on the choice: it reads whichever cube carries the record.

    Only genuinely unrecoverable values are parked, so a Cube model that had no
    model-level metadata to begin with still round-trips to a byte-identical document
    rather than gaining a `meta.ossie` key it never had. A name equal to the one import
    synthesizes is recoverable by definition.
    """
    metadata = {}
    if model.get("name") and model["name"] != DEFAULT_MODEL_NAME:
        metadata["name"] = model["name"]
    if model.get("description"):
        metadata["description"] = model["description"]
    if model.get("ai_context"):
        metadata["ai_context"] = model["ai_context"]
    if not metadata or not cubes_by_name:
        return

    carrier = sorted(cubes_by_name)[0]
    cube = cubes_by_name[carrier]
    # Escaped here rather than by `_build_meta`, which has already run for this cube:
    # Cube compiles every string in a model as a Python f-string, so an unescaped brace
    # in a description or in AI instructions fails the whole compile.
    cube.setdefault("meta", {}).setdefault("ossie", {})["model"] = (
        escape_braces_for_cube(metadata))
    issues.add(
        IssueType.PARKED_IN_META, f"cube '{carrier}'",
        f"the model has no view to carry its metadata ("
        f"{', '.join(sorted(metadata))}), because the Cube model it came from has no "
        f"view mapped to it; parked on this cube under meta.ossie.model so a re-import "
        f"can recover it")


def _record_model_name(parked, model, view_name, issues, collided=False):
    """Preserve the model's own name when the view carrying it is named something else.

    The mapped view's name *is* the model's name on re-import, so any difference at all
    has to be recorded or the name silently changes. Keying this on the difference rather
    than on the reason for it is the point: a cube/view collision is only one cause, and
    scoping the record to that one let the ordinary ones through. `Sales Model` is a
    legal Ossie name and can only be a Cube view named `sales_model`, so it came back
    sanitized; likewise `--name 'Sales Model'` over a stashed view already called
    `sales_model`, where the sanitized forms matched and the raw name did not.
    """
    raw = model.get("name")
    if raw is None or raw == view_name:
        return
    parked["model_name"] = raw
    why = (f"the model name '{raw}' is also a cube name, and Cube keeps cubes and views "
           f"in one namespace, so " if collided else "")
    issues.add(
        IssueType.PARKED_IN_META, f"view '{view_name}'",
        f"{why}the view is emitted as '{view_name}' rather than '{raw}'; the model's "
        f"name is preserved under meta.ossie.model_name")


def _build_views(model, model_stash, cube_names, relationships, datasets,
                 base_cube, emitted_members, issues, cubes_by_name, *, base_relationships=None):
    """Return {file path: [view dict, ...]}.

    A list per path, not a single view: several views can share one YAML file, and
    keying one view per path silently kept only the last.

    Stashed views restore verbatim, with the natively mapped description and AI
    context re-injected on the mapped one. The `views` stash key being *present* --
    even empty -- means the original Cube model's view set is known, so a view is
    only generated for hand-authored Ossie.
    """
    # The model's foreign-vendor extensions have no Cube field, so they ride on the
    # view that represents the model -- the mapped one, or the generated one.
    parked = {}
    foreign = foreign_vendor_extensions(model)
    if foreign:
        parked["nonportable_extensions"] = foreign

    # Cube keeps cubes and views in one global namespace, so a view may not share a
    # name with a cube. The model name and a dataset name being equal is not exotic --
    # it is what the Databricks metric-view converter produces, a metric view `orders`
    # over a table `orders` -- and the collision made Cube reject the whole model with
    # `Cannot read properties of undefined`. The view is what gets renamed: cubes are
    # referred to by joins and by every member reference, the view by nothing.
    model_vname = sanitize_name(model.get("name", "model"), "Model", set())

    out = {}
    if "views" in model_stash:
        mapped = model_stash.get("mapped_view")
        paths = model_stash.get("view_files") or {}
        # Compared against the *raw* name, not the sanitized one: a stashed view named
        # `sales_model` and a model named `Sales Model` have equal sanitized forms, so
        # comparing those saw no difference and the name came back sanitized. This is
        # also what keeps a renamed view stable across a second cycle -- the rename is
        # not re-derived from the stash, and `meta.ossie` does not survive stashing.
        if mapped is not None:
            _record_model_name(parked, model, mapped, issues)
        if foreign and mapped is None:
            # The model's own metadata rides on the view that represents it, and
            # there isn't one: the source Cube model had several views and none was
            # chosen. Dropping the extensions would be silent data loss, and
            # picking a view arbitrarily would not survive a re-import (only the
            # mapped view's parked extensions are restored). So this is refused
            # with the fix in the message.
            vendors = ", ".join(
                sorted({str(e.get("vendor_name")) for e in foreign}))
            raise ConversionError(
                f"Model carries nonportable_extensions for {vendors}, which have no Cube "
                f"field and ride on the view representing the model -- but no view "
                f"is mapped, so there is nowhere to put them without losing them. "
                f"Re-import naming the view the model maps to (`--view <name>`), or "
                f"remove the foreign-vendor extensions.")
        for vname, view in (model_stash["views"] or {}).items():
            view = dict(view)
            if vname == mapped:
                if model.get("description"):
                    view["description"] = escape_braces_for_cube(
                        model["description"])
                meta = _build_meta(model.get("ai_context"), view.get("meta"), parked)
                if meta:
                    view["meta"] = meta
            stashed = paths.get(vname)
            path = (safe_relative_path(stashed, f"view '{vname}'") if stashed
                    else view_file(vname))
            out.setdefault(path, []).append(view)
        return out

    vname = uncollided_view_name(model_vname, cube_names)
    _record_model_name(parked, model, vname, issues, collided=vname != model_vname)
    view = {"name": vname}
    if model.get("description"):
        view["description"] = escape_braces_for_cube(model["description"])
    meta = _build_meta(model.get("ai_context"), None, parked)
    if meta:
        view["meta"] = meta
    view["cubes"] = generated_view_cubes(
        cube_names, {name: [join["name"] for join in _member_entries(cube.get("joins"))]
                     for name, cube in cubes_by_name.items()},
        cube_names[_pick_base_cube(model.get("name", "<unnamed>"), datasets,
                                  (relationships if base_relationships is None
                                   else base_relationships), base_cube, cube_names)],
        emitted_members, vname, issues)
    out[view_file(vname)] = [view]
    return out


def _pick_base_cube(model_name, datasets, relationships, hint, cube_names):
    """Choose the cube a generated view is rooted at: an explicit hint, else the
    one dataset that no Cube join targets.

    A join is declared on `from` unless the CUBE stash puts it on `to`
    (`declared_join_ends`), so for plain many-to-one relationships this is the FK
    sink of the star. Counting `to` instead rooted the view on the wrong side of a
    join declared on `to`, and Cube cannot follow that join from there."""
    if hint is not None:
        if hint not in datasets:
            raise ConversionError(
                f"Model '{model_name}': requested base cube '{hint}' is not a dataset")
        return hint
    if len(datasets) == 1:
        return next(iter(datasets))
    if not relationships:
        raise ConversionError(
            f"Model '{model_name}': {len(datasets)} datasets but no relationships; "
            f"name the view's base cube with --base-cube.")
    roots = join_roots(datasets, relationships, cube_names)
    if not roots:
        raise ConversionError(
            f"Model '{model_name}': every dataset is the target of a Cube join (the "
            f"join graph has a cycle); name the view's base cube with --base-cube.")
    if len(roots) > 1:
        raise ConversionError(
            f"Model '{model_name}': multiple candidate base cubes {sorted(roots)}; "
            f"name the view's base cube with --base-cube.")
    return roots[0]
