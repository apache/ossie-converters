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

"""Shared helpers for the Apache Ossie <-> Cube converters.

Both directions are pure offline YAML transforms. The cross-cutting concerns
live here: version constants, the `nonportable_extensions` stash protocol, Cube
identifier rules, key-spelling normalization, the type/aggregate mapping tables,
and the member-reference translation between Cube's f-string SQL and the plain
column references Ossie expressions use.
"""

import copy
import dataclasses
import datetime
import hashlib
import json
import re
from collections import deque

import yaml

from .converter_issues import IssueType

# Ossie semantic model spec version this converter targets (see core-spec).
OSSIE_VERSION = "0.3.0.dev0"

# Vendor id used for the `nonportable_extensions` stash.
VENDOR = "CUBE"

# The Ossie model name import synthesizes when the Cube model offers none -- no view is
# mapped and `--name` was not given. Shared so export can recognize a name it did *not*
# synthesize and therefore has to preserve; two copies of the literal would drift.
DEFAULT_MODEL_NAME = "cube_model"

# Cube SQL is the SQL of the model's data source, so there is no CUBE entry in
# the Ossie dialect enum. Import defaults to ANSI_SQL; export prefers ANSI_SQL and lets
# the caller prepend a warehouse dialect the actual data source would accept.
DIALECT_ANSI = "ANSI_SQL"
# Ossie's own portable SQL expression language (see core-spec/expression_language.md).
# This label identifies top-level sql internally. A dialect entry with this name is opaque.
DIALECT_OSSIE_SQL = "OSSIE_SQL_2026"

# Dialects whose expressions are SQL a warehouse executes, so Cube can pass them
# straight to the data source. The spec's enum also contains MDX, TABLEAU and MAQL,
# which are query or calculation languages rather than warehouse SQL -- an expression
# in one of those is not usable as a Cube `sql` at all.
SQL_DIALECT_READERS = {
    # None selects SQLGlot's generic SQL grammar, including its tokenizer.
    DIALECT_ANSI: None,
    "SNOWFLAKE": "snowflake",
    "DATABRICKS": "databricks",
    "BIGQUERY": "bigquery",
}
WAREHOUSE_DIALECTS = frozenset(SQL_DIALECT_READERS)
# Warehouses that quote identifiers with backticks (`"..."` is a string there) and
# name their text type STRING.
BACKTICK_DIALECTS = frozenset({"BIGQUERY", "DATABRICKS"})

# Bump when the shape of a stashed `data` blob changes.
STASH_VERSION = 1

# Cube's default data model directory layout (`CUBEJS_SCHEMA_PATH` defaults to
# `model`, and `cube create` scaffolds these two subdirectories).
CUBE_DIR = "model/cubes"
VIEW_DIR = "model/views"

# A valid Cube identifier -- `identifierRegex` in Cube's CubeValidator.
# `\Z`, not `$`: Python's `$` also matches just before a single trailing newline, so
# `orders\n` passed as a valid identifier and reached a file path through `cube_file`,
# and `total\n` spliced a raw newline into generated expression text.
_CUBE_NAME_RE = re.compile(r"\A[_a-zA-Z][_a-zA-Z0-9]*\Z")

# A bare SQL identifier (single column reference), e.g. `c_name`.
_IDENTIFIER_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")

# One identifier: a regular one, or an ANSI double-quoted one (with `""` escaping an
# embedded quote).
_IDENT_PART = r'(?:"(?:[^"]|"")*"|[A-Za-z_][A-Za-z0-9_]*)'

# `cube.member`, where either part may be quoted: `orders.amount`, `"Orders"."Amount"`,
# `orders."Amount"`. The guards stop `a.b.c` and `1.5` from matching.
DOTTED_REF_RE = re.compile(
    rf'(?<![\w.$"]){_IDENT_PART}\s*\.\s*{_IDENT_PART}(?![\w.])'
)

# A Cube member reference: `{...}` in YAML models, `${...}` in JavaScript ones --
# the YAML compiler rewrites the former into the latter, so they mean the same
# thing. Group 1 is the reference body.
_CUBE_REF_RE = re.compile(r"\$?\{\s*([^{}]*?)\s*\}")

# Cube's own-cube constants (CURRENT_CUBE_CONSTANTS in CubeSymbols): both stand
# for the cube the member is declared on.
_SELF_REFS = ("CUBE", "TABLE")

# Sentinels used while translating, so escaped braces and consumed `{CUBE}.`
# prefixes cannot collide with real content.
_ESC_OPEN = "\x00ossie_lbrace\x00"
_ESC_CLOSE = "\x00ossie_rbrace\x00"
_SELF_MARK = "\x00ossie_self\x00"

# Only opening delimiters indicate Jinja. Closing braces also occur in static
# YAML, e.g. a nested flow mapping: `meta: {owner: {team: example}}`.
JINJA_RE = re.compile(r"{%|{{")


class ConversionError(Exception):
    """Raised when an input cannot be converted."""


def require(obj, key, what):
    """Return `obj[key]`, or raise a clean ConversionError if it's missing/empty --
    so malformed input surfaces as an error message rather than a raw KeyError.

    Presence is tested by key (not truthiness), so a legitimately falsy value such
    as `0` or `False` is returned; a missing key, a null, or an empty/whitespace
    string is rejected.
    """
    if not isinstance(obj, dict) or key not in obj or obj[key] is None:
        raise ConversionError(f"{what} is missing required '{key}'")
    value = obj[key]
    if isinstance(value, str) and not value.strip():
        raise ConversionError(f"{what} has an empty '{key}'")
    return value


def require_str(obj, key, what):
    """Like require(), but also enforce the value is a string -- so a non-string
    scalar (e.g. a YAML number for a name) raises a clean ConversionError instead
    of crashing later in a string operation."""
    value = require(obj, key, what)
    if not isinstance(value, str):
        raise ConversionError(
            f"{what}: '{key}' must be a string, got {type(value).__name__}")
    return value


# PyYAML's default YAML 1.1 semantics turn bare on/off/yes/no into booleans, which
# would corrupt Cube string values (a title "On", a status synonym, a segment
# name). The Loader below uses YAML 1.2 booleans (only true/false); the Dumper
# force-quotes bool-like string tokens so the output round-trips through a 1.1
# reader too. Same approach as the ossie-omni and ossie-databricks converters.
class _Yaml12Loader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2 boolean semantics."""


class _OssieYamlLoader(_Yaml12Loader):
    """YAML 1.2 loader that rejects repeated explicit Ossie object keys."""

    def compose_mapping_node(self, anchor):
        node = super().compose_mapping_node(anchor)
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            if not isinstance(key_node, yaml.ScalarNode):
                continue
            # SafeLoader normalizes `!!value` keys to strings while flattening
            # mappings, so compare them as strings here as well.  Constructing
            # every other scalar preserves YAML's normal key equivalence.
            if key_node.tag == "tag:yaml.org,2002:value":
                key = self.construct_scalar(key_node)
            else:
                key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    "while composing a mapping", node.start_mark,
                    f"found duplicate key {key!r}", key_node.start_mark)
            seen.add(key)
        return node


class _Yaml12Dumper(yaml.SafeDumper):
    """SafeDumper with YAML 1.2 boolean semantics."""


_YAML12_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
for _cls in (_Yaml12Loader, _Yaml12Dumper):
    # Drop the YAML 1.1 bool resolver (yes/no/on/off/y/n) and re-add a 1.2 one.
    _cls.yaml_implicit_resolvers = {
        ch: [(tag, rx) for (tag, rx) in resolvers if tag != "tag:yaml.org,2002:bool"]
        for ch, resolvers in _cls.yaml_implicit_resolvers.items()
    }
    _cls.add_implicit_resolver("tag:yaml.org,2002:bool", _YAML12_BOOL, list("tTfF"))


_YAML11_BOOL_STRS = frozenset(
    variant
    for word in ("y", "n", "yes", "no", "on", "off", "true", "false")
    for variant in (word, word.capitalize(), word.upper())
)


def _represent_str(dumper, data):
    style = "'" if data in _YAML11_BOOL_STRS else None
    if "\n" in data:
        style = "|"
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Yaml12Dumper.add_representer(str, _represent_str)


def load_yaml(text, what="input", loader=_Yaml12Loader):
    """Parse YAML with 1.2 boolean semantics. A syntax error is surfaced as a
    ConversionError so callers (and the CLI) get a clean message."""
    try:
        return yaml.load(text, Loader=loader)
    except yaml.YAMLError as e:
        raise ConversionError(f"Invalid YAML in {what}: {e}") from e


def dump_yaml(obj):
    """Serialize to YAML with 1.2 boolean semantics; bool-like string tokens are
    force-quoted so a YAML 1.1 reader of this output sees strings, not booleans."""
    return yaml.dump(obj, Dumper=_Yaml12Dumper, sort_keys=False,
                     default_flow_style=False, allow_unicode=True)


# --- identifiers ----------------------------------------------------------------

def is_simple_identifier(expr):
    """True if `expr` is a single bare column reference (no operators/functions)."""
    return isinstance(expr, str) and bool(_IDENTIFIER_RE.match(expr.strip()))


# Reserved words a bare identifier cannot stand as in an expression. A metric whose
# name is one of these cannot be addressed by name -- rewriting `END * 2` would
# corrupt every CASE in the model -- so its references are inlined instead.
_SQL_KEYWORDS = frozenset("""
    ALL AND ANY AS ASC BETWEEN BY CASE CAST COLLATE CROSS CURRENT DESC DISTINCT
    ELSE END ESCAPE EXCEPT EXISTS FALSE FILTER FOLLOWING FROM FULL GROUP HAVING
    ILIKE IN INNER INTERSECT INTERVAL IS JOIN LEFT LIKE LIMIT NATURAL NOT NULL
    ON OR ORDER OUTER OVER PARTITION PRECEDING RANGE RIGHT ROW ROWS SELECT SOME
    THEN TRUE UNBOUNDED UNION USING WHEN WHERE WINDOW WITH WITHIN
""".split())


def is_referenceable_name(name):
    """Whether a metric name can stand as a bare identifier in an expression.

    The expression language resolves a bare identifier in a model-level metric
    expression against the metric namespace, so this is what decides whether a
    metric can be *referenced* rather than inlined.
    """
    return bool(_IDENTIFIER_RE.match(str(name))) \
        and str(name).upper() not in _SQL_KEYWORDS


def sanitize_name(name, what, taken):
    """Coerce an Ossie name into a valid Cube identifier.

    A name that already matches Cube's `identifierRegex` passes through
    untouched; anything else is lowercased with every invalid character run
    replaced by `_`. A result colliding case-insensitively with one already in
    `taken` (a set of casefolded names) is an error rather than a silent merge;
    the caller adds `result.lower()` to `taken`.
    """
    raw = str(name)
    if _CUBE_NAME_RE.match(raw):
        out = raw
    else:
        out = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")
        if not out or out[0].isdigit():
            out = f"c_{out}" if out else "c"
    if out.lower() in taken:
        raise ConversionError(
            f"{what} '{name}' sanitizes to '{out}', which collides with another "
            f"name; rename it in the Ossie model."
        )
    return out


_CAMEL_RE = re.compile(r"(?<=[a-z0-9])([A-Z])")


def snake(key):
    """Normalize a Cube model key to its snake_case spelling.

    Cube accepts both spellings in YAML (`sqlTable` and `sql_table`, `primaryKey`
    and `primary_key`) because the compiler camelizes on load. Import normalizes
    so the mapping code only has to know one form; export always emits
    snake_case, which is what Cube's own YAML documentation and generators use.
    """
    return _CAMEL_RE.sub(r"_\1", str(key)).lower()


def snake_keys(obj):
    """Shallow-normalize a mapping's keys to snake_case."""
    if not isinstance(obj, dict):
        return obj
    return {snake(k): v for k, v in obj.items()}


def cube_file(cube_name):
    return f"{CUBE_DIR}/{cube_name}.yml"


def view_file(view_name):
    return f"{VIEW_DIR}/{view_name}.yml"


# --- stash protocol -------------------------------------------------------------

def read_stash(obj):
    """Return the CUBE stash dict on an Ossie object, or {} if absent.

    The `_v` version marker is stripped from the returned dict.

    The entry is input like any other -- hand-authored, or written by some other
    tool that picked the same vendor id -- so its `data` is validated rather than
    trusted: a non-object (a list, a string) would otherwise raise an
    `AttributeError` the CLI does not catch, surfacing as a traceback instead of a
    message.
    """
    for ext in (obj or {}).get("nonportable_extensions") or []:
        if ext.get("vendor_name") == VENDOR:
            data = ext.get("data") or {}
            if not isinstance(data, dict):
                raise ConversionError(
                    f"nonportable_extensions entry for vendor '{VENDOR}' has a "
                    f"'data' of {type(data).__name__}, expected an object")
            data = copy.deepcopy(data)
            data.pop("_v", None)
            return data
    return {}


def json_safe(value):
    """Coerce YAML scalars JSON cannot hold into strings, recursively.

    Stash data must hold JSON values only, and PyYAML resolves an unquoted
    `2022-01-01` to a `datetime.date` -- which Ossie validation rejects under `data`,
    and `json.dumps` refuses outright. Dates become ISO
    strings, which is what Cube compares against anyway (every value in a policy
    filter reaches SQL as text).
    """
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    if isinstance(value, list):
        return [json_safe(v) for v in value]
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    return value


def measure_signature(measure):
    """Change guard for parked metric origins, excluding descriptive metadata."""
    definition = {k: v for k, v in measure.items()
                  if k not in {"meta", "description", "title"}}
    encoded = json.dumps(json_safe(definition), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def native_expression_signature(member):
    """Fingerprint the native expression without labels or other presentation keys."""
    keys = {"sql", "type", "filters", "case", "latitude", "longitude", "sub_query",
            "multi_stage", "time_shift", "rolling_window", "group_by", "reduce_by",
            "add_group_by"}
    return measure_signature({k: v for k, v in member.items() if k in keys})


def write_stash(obj, data):
    """Attach a CUBE `nonportable_extensions` entry holding `data` (a dict).

    No-op when `data` is empty, so hand-authored Ossie stays clean. Merges into an
    existing CUBE entry if one is already present.
    """
    if not data:
        return
    payload = {"_v": STASH_VERSION}
    payload.update(json_safe(data))
    exts = obj.setdefault("nonportable_extensions", [])
    for ext in exts:
        if ext.get("vendor_name") == VENDOR:
            ext["data"] = payload
            return
    exts.append({"vendor_name": VENDOR, "data": payload})


def foreign_vendor_extensions(obj):
    """Return non-CUBE nonportable_extensions.

    Unlike Omni, Cube has a `meta` field at every level, so export parks these
    under `meta.ossie.nonportable_extensions` instead of dropping them -- which keeps
    `Ossie -> Cube -> Ossie` lossless for models carrying several vendors.
    """
    return [
        ext
        for ext in (obj or {}).get("nonportable_extensions") or []
        if ext.get("vendor_name") != VENDOR
    ]


def relationship_binding(relationship, datasets):
    """The declared field expressions a saved native join SQL was imported against."""
    binding = []
    for side in ("from", "to"):
        name = relationship[side]
        fields = lookup_map({f["name"]: f for f in datasets[name].get("fields") or []})
        for column in relationship[side + "_columns"]:
            field = resolve_identifier(fields, column)
            binding.append([name, field["name"], field["expression"]])
    return binding


# --- expressions ----------------------------------------------------------------

def sql_expressions(expression):
    """Yield SQL we can parse, keeping opaque alternatives out of validation and binding."""
    if expression.get("sql") is not None:
        yield DIALECT_OSSIE_SQL, expression["sql"]
    for entry in expression.get("nonportable_dialects") or []:
        dialect = entry.get("dialect")
        if dialect in SQL_DIALECT_READERS:
            yield dialect, entry.get("expression")


def pick_expression(ossie_expression, preferred=None):
    """Choose the SQL string for an Ossie expression. Returns (sql, dialect).

    Preference order: the caller-chosen warehouse dialect (Cube passes SQL through to
    the data source, so e.g. SNOWFLAKE SQL is valid on a Snowflake-backed Cube model),
    then primary portable SQL, ANSI_SQL, and the first
    warehouse SQL alternative.

    The last step matters for real interop. Converters commonly emit their own dialect
    and no ANSI: everything from the Databricks converter is `DATABRICKS`. Requiring
    ANSI meant a Databricks-authored model exported to an *empty* Cube model, every
    field and metric dropped.

    Only `WAREHOUSE_DIALECTS` qualify. An expression in MDX, TABLEAU or MAQL is not SQL
    a warehouse can run, so there is nothing to fall back *to* -- those still drop, with
    the issue saying so. `(None, None)` means nothing usable was found.

    Taking the *first* rather than insisting on a sole candidate matters: an expression
    offering SNOWFLAKE and BIGQUERY but no ANSI has no single obvious choice, and requiring
    one dropped the field altogether. Cube passes SQL to one data source, so picking in
    document order and reporting it keeps the model; the alternatives are parked, so
    nothing is lost on the way back.
    """
    expression = ossie_expression or {}
    dialects = [(d.get("dialect"), d["expression"])
                for d in expression.get("nonportable_dialects") or []
                if d.get("expression") is not None
                and str(d.get("dialect")).upper() != DIALECT_OSSIE_SQL]
    by_dialect = dict(dialects)
    if preferred and preferred in by_dialect:
        return _checked_expression(by_dialect[preferred]), preferred
    if expression.get("sql") is not None:
        return _checked_expression(expression["sql"]), DIALECT_OSSIE_SQL
    if DIALECT_ANSI in by_dialect:
        return _checked_expression(by_dialect[DIALECT_ANSI]), DIALECT_ANSI
    for dialect, expr in dialects:
        if dialect in WAREHOUSE_DIALECTS:
            return _checked_expression(expr), dialect
    return None, None


def _checked_expression(expr):
    if not isinstance(expr, str):
        raise ConversionError(
            f"expression must be a string, got {type(expr).__name__}")
    return expr


def synonyms_of(ai_context):
    """Extract the synonyms list from an Ossie ai_context (object form only)."""
    if isinstance(ai_context, dict):
        return list(ai_context.get("synonyms") or [])
    return []


def examples_of(ai_context):
    if isinstance(ai_context, dict):
        return list(ai_context.get("examples") or [])
    return []


def instructions_of(ai_context):
    """The free-text part of an Ossie ai_context: the string itself, or the
    object form's `instructions`."""
    if isinstance(ai_context, str) and ai_context.strip():
        return ai_context
    if isinstance(ai_context, dict):
        text = ai_context.get("instructions")
        if isinstance(text, str) and text.strip():
            return text
    return None


def cube_sql_to_ossie(sql, own_cube, resolve_ref=None, self_prefix=None,
                      cube_names=()):
    """Translate Cube member references in a SQL string to the plain references
    Ossie expressions use. Returns (translated, changed).

    - `{CUBE}.col` / `{TABLE}.col` -> `col`        (a raw column of the own cube)
    - `{CUBE.member}`              -> `member`     (own-cube member reference)
    - `{member}`                   -> `member`     (same, unqualified)
    - `{other.member}`             -> `other.member`
    - `{own_cube.member}`          -> `member`

    Ossie has no field-vs-column distinction, so both flavors flatten to names.
    `\\{` / `\\}` (Cube's escape for a literal brace) survive as plain braces.

    `self_prefix`, when given, qualifies own-cube references with it instead of
    reducing them to a bare name -- so `{CUBE}.col` becomes `orders.col`. Ossie
    field expressions are dataset-scoped and want the bare form, but model-level
    metric expressions address columns as `dataset.column`, so measure conversion
    passes the owning cube's name here.

    `resolve_ref`, when given, is called with each raw reference body before the
    rules above are applied; returning a string uses it verbatim instead, and
    returning None falls through. Measure conversion uses this to inline a
    `{other_measure}` reference, which Cube resolves to that measure's own
    aggregate SQL and Ossie has no reference form for.
    """
    if not isinstance(sql, str):
        sql = str(sql)
    changed = False
    known_cubes = set(cube_names)
    protected = sql.replace("\\{", _ESC_OPEN).replace("\\}", _ESC_CLOSE)

    def repl(m):
        nonlocal changed
        body = m.group(1).strip()
        if resolve_ref is not None:
            override = resolve_ref(body)
            if override is not None:
                changed = True
                return override
        changed = True
        head, _, rest = body.partition(".")
        if not rest:
            # A lone `{name}`: either `{CUBE}`/`{TABLE}`, the cube's own name
            # spelled out, or an unqualified member reference. The first two are
            # an alias that a trailing `.column` attaches to, so they are marked
            # for removal along with that dot; a member name is an own-cube
            # reference.
            if body in _SELF_REFS or (own_cube and body == own_cube):
                return _SELF_MARK
            if body in known_cubes:
                # Another cube's alias (`{users}.ltv` -- a raw column of the joined
                # cube), so the trailing `.column` hangs off *that* cube. Prefixing it
                # with the own cube produced `orders.users.ltv`, a three-part name no
                # reference matches -- which also hid it from the fan-out analysis.
                return body
            return f"{self_prefix}.{body}" if self_prefix else body
        if head in _SELF_REFS or (own_cube and head == own_cube):
            return f"{self_prefix}.{rest}" if self_prefix else rest
        return body

    out = _CUBE_REF_RE.sub(repl, protected)
    # `{CUBE}.column` -- the alias marker plus the dot the column hangs off.
    out = out.replace(f"{_SELF_MARK}.", f"{self_prefix}." if self_prefix else "")
    out = out.replace(_SELF_MARK, "")
    out = out.replace(_ESC_OPEN, "{").replace(_ESC_CLOSE, "}")
    return out, changed


def safe_relative_path(path, what):
    """Validate a stashed file path before it is used as an output filename.

    The stash is part of the input document, so a path in it is untrusted: an entry
    like `../../etc/thing.yml` in `cube_files` would make export write outside the
    directory the caller named. Refuses anything that is not a plain relative path
    inside the output root.
    """
    if not isinstance(path, str):
        raise ConversionError(
            f"{what}: stashed file path must be a string, got {type(path).__name__}")
    raw = path
    if "\x00" in raw:
        raise ConversionError(f"{what}: stashed file path contains a NUL byte")
    if not raw.strip():
        raise ConversionError(f"{what}: stashed file path is empty")
    if raw.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw):
        raise ConversionError(
            f"{what}: stashed file path '{raw}' is absolute; expected a path "
            f"relative to the output directory")
    parts = [p for p in raw.replace("\\", "/").split("/") if p not in ("", ".")]
    # A drive on any component makes ntpath.join reset to it, so check each one.
    if any(re.match(r"^[A-Za-z]:", p) for p in parts):
        raise ConversionError(
            f"{what}: stashed file path '{raw}' is absolute; expected a path "
            f"relative to the output directory")
    if any(p == ".." for p in parts):
        raise ConversionError(
            f"{what}: stashed file path '{raw}' escapes the output directory")
    if not parts:
        raise ConversionError(f"{what}: stashed file path '{raw}' names no file")
    return "/".join(parts)


def escape_braces_for_cube(value):
    """Escape `{`/`}` in every string of `value` (recursing into lists and dicts).

    Cube compiles *every* string in a YAML model as a Python f-string -- only the
    handful of boolean-ish keys in the compiler's `nonStringFields` are exempt -- so
    an unescaped brace in a description, an AI context, or a parked JSON blob is read
    as an interpolation and the model fails to compile. `\\{` / `\\}` is Cube's escape
    for a literal brace.

    Applied only to strings this converter puts there from Ossie. Content restored
    from a Cube stash is left byte-identical: it was written for Cube in the first
    place, so its braces are already whatever Cube needs them to be.
    """
    if isinstance(value, str):
        return value.replace("{", "\\{").replace("}", "\\}")
    if isinstance(value, list):
        return [escape_braces_for_cube(v) for v in value]
    if isinstance(value, dict):
        return {k: escape_braces_for_cube(v) for k, v in value.items()}
    return value


def unescape_braces_from_cube(value):
    """Undo `escape_braces_for_cube` when reading a Cube model back."""
    if isinstance(value, str):
        return value.replace("\\{", "{").replace("\\}", "}")
    if isinstance(value, list):
        return [unescape_braces_from_cube(v) for v in value]
    if isinstance(value, dict):
        return {k: unescape_braces_from_cube(v) for k, v in value.items()}
    return value


def quoted_runs(sql):
    """Split SQL into (text, is_quoted) runs, delimiters included in the quoted run.

    Used by the **export** direction only, to keep a rewrite out of string literals
    and delimited identifiers. Import deliberately does not do this: a Cube YAML
    `sql` is compiled as a Python f-string (`f"<sql>"` in YamlCompiler), so `{CUBE}`
    interpolates anywhere in the value -- SQL's own quotes are ordinary characters to
    it. Skipping quoted text on the way in would therefore *lose* a reference Cube
    really does resolve.

    Only a *string literal* counts: `'` and backtick open a run. An ANSI double-quoted
    run is a quoted *identifier* -- a name, not text -- so it stays parseable, and
    `DOTTED_REF_RE` matches it as one identifier part. Treating it as opaque left
    a valid `SUM("Orders"."Amount")` as raw SQL, bypassing the member it names.

    A run is closed by its own delimiter, and an unterminated one runs to the end
    (reported quoted, so nothing in it is rewritten). SQL's `''` doubling needs no
    special case: it reads as a close immediately followed by an open, leaving an empty
    unquoted run between.
    """
    runs, buf, quote = [], [], None
    for ch in str(sql):
        if quote:
            buf.append(ch)
            if ch == quote:
                runs.append(("".join(buf), True))
                buf, quote = [], None
        elif ch in "'`":
            if buf:
                runs.append(("".join(buf), False))
            buf, quote = [ch], ch
        else:
            buf.append(ch)
    if buf:
        runs.append(("".join(buf), quote is not None))
    return runs


def sub_outside_quotes(sql, transform):
    """Apply `transform` to the parts of `sql` outside quoted runs."""
    return "".join(text if quoted else transform(text)
                   for text, quoted in quoted_runs(sql))


# --- identifiers -----------------------------------------------------------------
#
# Resolving a reference means matching what someone *wrote* against what the model
# *declares*, and Ossie's rules make those two different strings: a regular identifier is
# case-insensitive while a quoted one is exact. Both sides are reduced to the same small
# set of match keys, so there is one notion of "could these be the same identifier"
# rather than one per call site.

def _unquoted(text):
    """(content, was_quoted) for an ANSI-quoted identifier, with `""` unescaped."""
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        return text[1:-1].replace('""', '"'), True
    return text, False


def normalize_identifier(name):
    """An Ossie identifier in the spec's *normalized* form.

    From core-spec/expression_language.md: "Regular identifiers (unquoted) should be
    case insensitive [...] Regular identifiers are upper cased; quoted identifiers have
    their quotes stripped". So `orders.AMOUNT` addresses the field `amount`, and matching
    them exactly -- as this converter used to -- emitted `{CUBE}.AMOUNT`, a raw column
    that bypasses the member's own expression entirely.

    Cube identifiers, by contrast, *are* case-sensitive, so the canonical Cube spelling
    is what gets emitted; this form is only used to find it.
    """
    content, quoted = _unquoted(str(name).strip())
    return content if quoted else content.upper()


def match_keys(identifier):
    """Every key this identifier can be matched by, most specific first.

    A quoted identifier matches on its content alone -- that is what "exact" means, and
    it is also how a name that *must* be quoted stays referenceable: `"Order Items"` is
    the only way to write that dataset's name. An unquoted one matches its own spelling
    (so a declared name spelled the same way is found) and its normalized form (so any
    casing is).
    """
    content, quoted = _unquoted(str(identifier).strip())
    if quoted:
        return (content,)
    return (content, content.upper())


def normalized_expression(expr):
    """`expr` with every `dataset.member` reference in its normalized form.

    For comparing two expressions that mean the same thing. Ossie identifiers are
    case-insensitive, so `COUNT(DISTINCT DIM_0.ID)` and `COUNT(DISTINCT dim_0.id)` are one
    expression -- and comparing them exactly made the primary-key count go unrecognized
    whenever the metric spelled the key in another case.
    """
    return DOTTED_REF_RE.sub(
        lambda m: ".".join(normalize_identifier(part)
                           for part in split_dotted_ref(m.group(0))),
        str(expr))


def datasets_in_expression(expr, prepared):
    """Dataset names referenced in `expr`, resolved against a prepared lookup map.

    Split from `referenced_datasets` so a caller holding prepared tables does not rebuild
    the map for every expression.
    """
    found = set()
    for text, quoted in quoted_runs(expr):
        if quoted:
            continue
        for match in DOTTED_REF_RE.finditer(text):
            head, _ = split_dotted_ref(match.group(0))
            name = resolve_identifier(prepared, head)
            if name is not None:
                found.add(name)
    return found


def referenced_datasets(expr, known):
    """The dataset names an Ossie expression references, ignoring quoted text.

    Decides which cube a measure lands on and whether it crosses cubes, so a name
    that only appears inside a string literal must not count -- otherwise
    `SUM(orders.amount) || ' per users.id unit'` reads as a two-dataset metric and
    gets attributed to the base cube rather than to `orders`.
    """
    # What callers need back is the *canonical* name -- one they can place a measure
    # under. Returning the spelling as written filed it under a cube that does not exist,
    # and the measure vanished with no issue reported.
    return datasets_in_expression(expr, lookup_map(known))


def split_dotted_ref(text):
    """Split a matched `cube.member` reference into its two identifier parts.

    Done on the match rather than with capture groups because either part may be a
    quoted identifier containing a dot (`"My.Cube".amount`).
    """
    depth_quote, split_at = False, None
    for i, ch in enumerate(text):
        if ch == '"':
            depth_quote = not depth_quote
        elif ch == "." and not depth_quote:
            split_at = i
            break
    if split_at is None:
        return text.strip(), ""
    return text[:split_at].strip(), text[split_at + 1:].strip()


def quoted_char_mask(sql):
    """One flag per character: True where it sits inside *any* quoted region.

    Deliberately wider than `quoted_runs`, and the two are not interchangeable. Rewriting
    a reference must look inside a double-quoted identifier, because that is a name.
    *Finding an aggregate call* must not: `orders."SUM(X)"` is a column whose name happens
    to contain `SUM(`, and treating it as a call produced a bogus hidden measure and
    malformed SQL. So single quotes, double quotes and backticks are all opaque here.
    """
    text = str(sql)
    mask, quote = [], None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            mask.append(True)
            if ch == quote:
                # SQL escapes a quote delimiter by doubling it. Both characters
                # remain inside the quoted run; neither closes and immediately
                # reopens it, which would expose the text between later delimiters.
                if i + 1 < len(text) and text[i + 1] == quote:
                    mask.append(True)
                    i += 2
                    continue
                quote = None
        elif ch in "'\"`":
            mask.append(True)
            quote = ch
        else:
            mask.append(False)
        i += 1
    return mask


def lookup_map(names):
    """{match key: the name to emit}, from a set of names or a mapping of spellings.

    A mapping lets several accepted spellings resolve to one canonical name -- which is
    how an Ossie dataset name and the Cube name it sanitizes to both reach the Cube one.
    """
    pairs = names.items() if isinstance(names, dict) else ((n, n) for n in names)
    out = {}
    for spelling, canonical in pairs:
        for key in match_keys(spelling):
            out.setdefault(key, canonical)
    return out


def resolve_identifier(mapping, written):
    """What `written` names in a `lookup_map`, or None."""
    for key in match_keys(written):
        if key in mapping:
            return mapping[key]
    return None


# A query keyword is not the start of an identifier such as Snowflake's
# `with$prod` or a part of a dotted table path.
_SOURCE_QUERY_HEAD_RE = re.compile(r"^(?:select|with)(?![\w$.])", re.IGNORECASE)


def source_part_count(source, source_dialect=None):
    """How many identifier parts a dotted dataset `source` has, or None for a query.

    Dots inside single quotes, double quotes or backticks belong to a quoted identifier,
    not to the path -- `"My.Catalog".public.t` is three parts, not four. BigQuery
    also allows backticks around an entire path, where those dots are separators.
    """
    s = str(source).strip()
    if _SOURCE_QUERY_HEAD_RE.match(s):
        return None
    if source_dialect == "BIGQUERY":
        parsed = _static_source_path(s, source_dialect)
        if parsed is not None:
            return parsed[1]
    mask = quoted_char_mask(s)
    return 1 + sum(ch == "." and not mask[i] for i, ch in enumerate(s))


def cube_reference_bodies(sql):
    """The body of each `{...}` member reference in a Cube SQL string, in order.

    Escaped braces (`\\{`, Cube's own escape for a literal one) are dropped first, so
    a literal brace is never read as a reference.
    """
    if sql is None:
        return []
    protected = str(sql).replace("\\{", "").replace("\\}", "")
    return [m.group(1).strip() for m in _CUBE_REF_RE.finditer(protected)]


def sql_is_reversible(sql, plain_members=(), own_cube=None, own_measures=(),
                      measures_by_cube=None, member_lookup_by_cube=None):
    """True if translating this Cube SQL to Ossie and back reproduces it.

    `{CUBE}.column` / `{TABLE}.column` -- a raw physical column of the owning cube --
    always survives, because Ossie expressions address columns and the exporter
    re-emits them in that form.

    A *member* reference (`{CUBE.member}`, `{member}`) survives only when the member
    is **plain**: its own `sql` is just the same-named column, so the reference and
    the raw column are the same thing. Otherwise Cube inlines the member's own SQL,
    which a bare column name would not reproduce, and the original spelling has to be
    kept.

    A **measure** reference survives when it is spelled the way export re-emits it:
    `{measure}` for a referenceable measure of the own cube (`own_measures`), and
    `{other.measure}` for one on another cube (`measures_by_cube`). The Ossie
    expression carries the referenced metric's *name*, and export renders that back
    as exactly these two forms -- so `{CUBE.measure}`, which means the same thing in
    Cube but is not the canonical spelling, is kept in the stash instead.

    A **cross-cube member** reference (`{other.member}`) survives when the caller
    supplies `member_lookup_by_cube` ({exact cube name: lookup_map of its member
    names}) and the spelling is already export's canonical one: the head names the
    cube exactly, and the member either resolves to itself (the canonical spelling
    was written) or resolves to nothing (export passes it through verbatim). This is
    only sound for *model-level* metric SQL, where export renders `other.member`
    back as `{other.member}` -- a dataset-scoped dimension expression stays
    conservative, so callers for those simply omit the parameter. The raw
    `{other}.column` form never survives: it flattens to the same Ossie text as the
    member form, and export re-emits the member form.
    """
    if not isinstance(sql, str):
        sql = str(sql)
    plain = set(plain_members)
    measures = set(own_measures)
    protected = sql.replace("\\{", "").replace("\\}", "")
    for m in _CUBE_REF_RE.finditer(protected):
        body = m.group(1).strip()
        head, _, rest = body.partition(".")
        if not rest:
            if body in _SELF_REFS or (own_cube and body == own_cube):
                # A bare alias only makes sense followed by `.column`.
                if not protected[m.end():].startswith("."):
                    return False
                continue
            # `{member}` -- an unqualified own-cube member reference.
            if body in measures:
                continue
            if body not in plain:
                return False
            continue
        if head in _SELF_REFS or (own_cube and head == own_cube):
            if rest not in plain:
                return False
            continue
        if measures_by_cube and rest in (measures_by_cube.get(head) or ()):
            continue
        if member_lookup_by_cube is not None and head in member_lookup_by_cube:
            resolved = resolve_identifier(member_lookup_by_cube[head], rest)
            if resolved is None or resolved == rest:
                continue
        return False  # cross-cube reference; carries join semantics
    return True


def requalify_self_refs(sql, cube_name):
    """Rewrite `{CUBE}` / `{TABLE}` in a Cube SQL snippet to name `cube_name`.

    Needed when a snippet written for one cube is inlined into another cube's SQL:
    `{CUBE}` means "the cube this is declared on", so it changes meaning on the
    move, while `{orders}.col` is explicit and does not.
    """
    return re.sub(
        r"\$?\{\s*(?:CUBE|TABLE)\s*(\.\s*[A-Za-z_][A-Za-z0-9_]*\s*)?\}",
        lambda m: "{" + cube_name + (m.group(1).strip() if m.group(1) else "") + "}",
        str(sql),
    )


@dataclasses.dataclass(frozen=True)
class ReferenceTables:
    """The prepared lookups `ossie_expr_to_cube_sql` resolves a reference against.

    Built once per model rather than per expression. Passing the raw name collections
    instead meant every measure rewrite rebuilt a lookup map for every cube's members --
    six maps per call, over the same names each time -- which is the cost of threading
    collections through a signature rather than preparing them once.
    """

    datasets: dict           # match key -> Cube cube name
    references: dict         # cube -> match key -> member needing `{CUBE.member}`
    columns: dict            # cube -> match key -> canonical column/dimension name
    inline_sql: dict         # cube -> match key -> Cube SQL to substitute

    @classmethod
    def of(cls, cube_names=(), references_by_cube=None, columns_by_cube=None,
           inline_sql_by_cube=None):
        def per_cube(source, prepare):
            return {normalize_identifier(cube): prepare(value)
                    for cube, value in (source or {}).items()}

        return cls(
            datasets=lookup_map(cube_names),
            references=per_cube(references_by_cube, lookup_map),
            columns=per_cube(columns_by_cube, lookup_map),
            # Keyed with the same match logic as every other table. Using only the
            # normalized form meant an exact-quoted reference to a split geo half --
            # `users."home_latitude"` -- missed its substitution and came out as a raw
            # column of that name, which exists in Ossie and not in the database.
            inline_sql=per_cube(
                inline_sql_by_cube,
                lambda fields: {key: sql for f, sql in fields.items()
                                for key in match_keys(f)}),
        )

    def for_cube(self, cube, attribute):
        return getattr(self, attribute).get(normalize_identifier(cube)) or {}

    def datasets_in(self, expr):
        """The datasets `expr` references, by canonical Cube name."""
        return datasets_in_expression(expr, self.datasets)


def ossie_expr_to_cube_sql(expr, own_cube, tables):
    """Rewrite an Ossie expression into Cube member-reference form.

    Only *dotted* `cube.name` references are rewritten -- a bare identifier stays
    bare, because in Ossie it is a physical column of the owning dataset and
    rewriting it to `{CUBE.name}` would make a member's own `sql` self-referential.

    A dotted reference resolves to whichever form Cube expects:
    - `own_cube.member` where `member` is declared -> `{CUBE.member}`
      (compile-time checked, and inlines the member's own SQL)
    - `own_cube.column` where it is not           -> `{CUBE}.column`
      (a raw physical column, passed through to the database)
    - `other_cube.member`                         -> `{other_cube.member}`
      (which is also what triggers the implicit join a cross-dataset metric needs)

    The own cube is always referenced as `{CUBE}` rather than by name, so the
    model keeps working when the cube is extended. Literal braces in the incoming
    expression are escaped.

    `inline_sql` maps `{cube: {field: cube_sql}}` for Ossie fields that have no
    addressable Cube counterpart, and whose SQL therefore has to be substituted
    inline. The case that needs it is a split `geo` dimension: `location_latitude`
    exists only in Ossie -- Cube has neither a column nor a member by that name --
    so a reference to it becomes the half's own SQL (`{CUBE}.lat`), requalified when
    it crosses cubes.

    A dotted token inside a string literal is left alone. This matters more than it
    looks: Cube compiles a YAML `sql` as a Python f-string, so a `{...}` it emitted
    into a literal would be interpolated at compile time and replace the literal's
    own text with a column reference.
    """
    escaped = str(expr).replace("{", "\\{").replace("}", "\\}")
    known = tables.datasets
    members = tables.for_cube(own_cube, "references")
    own_columns = tables.for_cube(own_cube, "columns")
    own_norm = normalize_identifier(own_cube) if own_cube else None

    def repl(m):
        head, name = split_dotted_ref(m.group(0))
        # Ossie regular identifiers are case-insensitive, so the reference is matched
        # in normalized form; what is *emitted* is the canonical Cube spelling, since
        # Cube's own member lookup is case-sensitive.
        head_keys = match_keys(head)
        # Resolve the dataset first, then decide which branch applies. Comparing the
        # written spelling against `own_cube` directly was wrong once the two could
        # differ: dataset `Order Items` becomes cube `order_items`, so a reference to
        # `"ORDER ITEMS"` took the cross-cube branch on its own cube.
        target = resolve_identifier(known, head)
        is_own = target == own_cube or (target is None and own_norm in head_keys)
        # Keyed on the *resolved* cube, not the token as written: a sanitized dataset name
        # differs from the Ossie one, and looking inline SQL up by the written token meant
        # a split geo half referenced through the Ossie name was never substituted.
        inline_for = tables.for_cube(target, "inline_sql") if target else {}
        substitute = resolve_identifier(inline_for, name)
        if substitute is not None:
            # Already-Cube SQL, so it bypasses the escaping above; `{CUBE}` inside
            # it means `head`, which only stays true while head is the own cube.
            return (str(substitute) if is_own
                    else requalify_self_refs(substitute, target or head))
        if is_own:
            member = resolve_identifier(members, name)
            if member is not None:
                return "{CUBE." + member + "}"
            # A plain member is the same thing either way, but the *column* still has a
            # canonical spelling -- emitting `"AMOUNT"` as written would force an exact
            # uppercase match in the database against a column named `amount`.
            column = resolve_identifier(own_columns, name)
            return "{CUBE}." + (column if column is not None else name)
        if target is not None:
            # A cross-cube member needs the target cube's own spelling for the same
            # reason: `{users.ID}` does not resolve when the member is declared `id`.
            member = resolve_identifier(tables.for_cube(target, "columns"), name)
            return "{" + target + "." + (member if member is not None else name) + "}"
        # Not a dataset in this model -- a genuine schema-qualified table
        # reference or an unrelated dotted token. Leave it alone.
        return m.group(0)

    return sub_outside_quotes(
        escaped, lambda run: DOTTED_REF_RE.sub(repl, run))


# --- generated view ---------------------------------------------------------------
#
# Lives here rather than in the exporter because *both* directions need it:
# export builds the view a hand-authored model lacks, and import predicts that
# exact view so a round trip does not stash a record of something regeneration
# produces on its own -- the same predict-what-export-does pattern the measure
# classification uses.

def declared_join_ends(rel, cube_names):
    """(declaring, target): the datasets a relationship's Cube join goes between.

    Export declares the join on `from` unless the CUBE stash records it on `to`
    (an imported `one_to_many` join, or a `one_to_one` declared there). A stash
    naming neither endpoint is ignored, as the join builder ignores it. Cube follows
    a join only from the cube it is declared on, so the root of a generated view and
    its join paths have to follow this direction too.
    """
    declared_on = read_stash(rel).get("declared_on")
    if declared_on is not None and declared_on == cube_names[rel["to"]]:
        return rel["to"], rel["from"]
    return rel["from"], rel["to"]


def join_roots(names, relationships, cube_names):
    """The datasets in `names` that no Cube join targets, in `names` order.

    These are the candidate roots of a generated view: a view's join paths start
    at its root and follow joins from their declaring cube, so a dataset that some
    join targets is reached from that join's declaring side instead.
    """
    targeted = {declared_join_ends(rel, cube_names)[1] for rel in relationships}
    return [name for name in names if name not in targeted]


def generated_view_cubes(cube_names, adjacency, base, emitted_members, view_name,
                issues):
    """Build a generated view's `cubes:` list: the base cube plus every cube
    reachable from it, each addressed by its full `join_path`.

    A join path follows each join from the cube it is declared on, the only
    direction Cube can follow: Cube rejects every query on a view whose path runs
    the other way ("Can't find join path"). A cube that is related to the base only
    against that direction is left out and reported.

    A view flattens every included member into one namespace, and Cube refuses one
    where two members collide ("Included member 'id' conflicts with existing member").
    Two datasets both having an `id` is the normal case, not a corner one, so a cube
    whose members would collide gets `prefix: true` -- Cube's own remedy, which renames
    its members to `<cube>_<member>` within the view only.
    """
    linked = {}
    for own, neighbors in adjacency.items():
        for other in neighbors:
            if other in cube_names.values():
                linked.setdefault(own, set()).add(other)
                linked.setdefault(other, set()).add(own)

    def members(cname):
        return emitted_members.get(cname) or []

    entries = [{"join_path": base, "includes": "*"}]
    claimed = {m.lower() for m in members(base)}
    paths = {base: base}
    queue = deque([base])
    while queue:
        current = queue.popleft()
        for neighbor in adjacency.get(current, []):
            if neighbor not in cube_names.values() or neighbor in paths:
                continue
            paths[neighbor] = f"{paths[current]}.{neighbor}"
            own = members(neighbor)
            entry = {"join_path": paths[neighbor], "includes": "*"}
            prefixed = any(m.lower() in claimed for m in own)
            if prefixed:
                entry["prefix"] = True
            # A prefix can collide in its own right: in a star schema the fact carries
            # `dim_0_id` as its foreign key, and prefixing `dim_0`'s `id` produces that
            # same name. Cube holds one member per name, so the ones that still clash are
            # excluded rather than refused -- the model is ordinary, and the excluded
            # member is reachable on the cube itself.
            kept, dropped = [], []
            for member in own:
                emitted = f"{neighbor}_{member}" if prefixed else member
                if emitted.lower() in claimed:
                    dropped.append(member)
                else:
                    kept.append(emitted)
            if dropped:
                entry["excludes"] = sorted(dropped)
                issues.add(
                    IssueType.APPROXIMATED, f"view '{view_name}'",
                    f"member(s) {', '.join(sorted(dropped))} of dataset '{neighbor}' "
                    f"are excluded from the generated view: their names collide with "
                    f"another dataset's and a Cube view keeps one member namespace. "
                    f"They remain queryable on the cube itself.")
            claimed.update(n.lower() for n in kept)
            entries.append(entry)
            queue.append(neighbor)
    # A cube no relationship reaches cannot be addressed by a join path, so it is
    # simply not part of the generated view; it is still exported and joinable.
    # One that is related to the base, but only against a join's declared
    # direction, is left out too. That one is reported: the model relates it, and
    # without a note it would vanish from the view silently.
    related, pending = {base}, [base]
    while pending:
        for neighbor in linked.get(pending.pop(), ()):
            if neighbor not in related:
                related.add(neighbor)
                pending.append(neighbor)
    unreachable = sorted(related - set(paths))
    if unreachable:
        issues.add(
            IssueType.APPROXIMATED, f"view '{view_name}'",
            f"dataset(s) {', '.join(unreachable)} are left out of the generated view: "
            f"they relate to its base '{base}' only against the direction a Cube join "
            f"is declared in, and a view's join path can follow a join only from its "
            f"declaring cube. They remain queryable on their own cubes.")
    return entries


def uncollided_view_name(vname, cube_names):
    """A generated view name that no cube already owns.

    Returns `vname` untouched when it is free, otherwise appends `_view` (then
    `_view_2`, ...). Renaming rather than refusing: an Ossie model whose name matches one
    of its own datasets is a perfectly ordinary document -- every Databricks metric view
    over a same-named table produces one -- and it is the model most worth converting.
    """
    taken = {str(name).lower() for name in cube_names.values()}
    if vname.lower() not in taken:
        return vname
    candidate, suffix = f"{vname}_view", 2
    while candidate.lower() in taken:
        candidate, suffix = f"{vname}_view_{suffix}", suffix + 1
    return candidate



# --- source ---------------------------------------------------------------------

_LEADING_NOISE_RE = re.compile(r"^(?:\s+|--[^\n]*|/\*.*?\*/|\()*", re.S)

# Match identifiers rather than splitting on dots: quoted warehouse names can
# contain dots and escaped quote delimiters. A SQL fragment, alias or dynamic
# Cube reference must never be treated as a table name to prefix.
# Snowflake permits dollars after a letter or underscore. Databricks permits
# digit-leading identifiers containing a letter or underscore, with no dollars.
_SOURCE_UNQUOTED = r"(?:[A-Za-z_][A-Za-z0-9_$]*|[0-9]+[A-Za-z_][A-Za-z0-9_]*)"
_SOURCE_ANSI_QUOTED = r'"(?:[^"{}\r\n]|"")+"'
_SOURCE_BACKTICK_QUOTED = r"`(?:[^`{}\r\n]|``)+`"
_SOURCE_IDENTIFIER = rf"(?:{_SOURCE_UNQUOTED}|{_SOURCE_ANSI_QUOTED}|{_SOURCE_BACKTICK_QUOTED})"
_BIGQUERY_IDENTIFIER = rf"(?:{_SOURCE_UNQUOTED}|{_SOURCE_BACKTICK_QUOTED})"
_BIGQUERY_FIRST_IDENTIFIER = (
    rf"(?:[A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)+|{_BIGQUERY_IDENTIFIER})")
_SOURCE_IDENTIFIER_RE = re.compile(_SOURCE_IDENTIFIER)
_BIGQUERY_IDENTIFIER_RE = re.compile(_BIGQUERY_IDENTIFIER)
_BIGQUERY_FIRST_IDENTIFIER_RE = re.compile(_BIGQUERY_FIRST_IDENTIFIER)


def _table_path_pattern(first, rest):
    return re.compile(rf"({first})(?:\s*\.\s*({rest}))?(?:\s*\.\s*({rest}))?")


_SOURCE_TABLE_RE = _table_path_pattern(_SOURCE_IDENTIFIER, _SOURCE_IDENTIFIER)
_BIGQUERY_SOURCE_TABLE_RE = _table_path_pattern(_BIGQUERY_FIRST_IDENTIFIER, _BIGQUERY_IDENTIFIER)


def _static_source_path(source, source_dialect):
    """Return the original identifier tokens and number of logical path parts."""
    bigquery = source_dialect == "BIGQUERY"
    match = (_BIGQUERY_SOURCE_TABLE_RE if bigquery else _SOURCE_TABLE_RE).fullmatch(source)
    if match is None:
        return None
    tokens = [part for part in match.groups() if part is not None]
    # GoogleSQL permits one pair of backticks around a whole table path.
    count = len(tokens)
    if bigquery:
        for part in tokens:
            if part.startswith("`"):
                names = part[1:-1].split(".")
                if not all(names):
                    return None
                count += len(names) - 1
    return tokens, count


def validate_source_defaults(catalog, schema, source_dialect=None):
    """Validate and trim explicit defaults, each exactly one identifier."""
    def identifier(value, option, pattern):
        if value is None:
            return None
        if (not isinstance(value, str) or not pattern.fullmatch(value.strip())
                or (source_dialect == "BIGQUERY" and "." in value)):
            raise ConversionError(f"{option} must be a single quoted or unquoted identifier")
        return value.strip()

    bigquery = source_dialect == "BIGQUERY"
    catalog = identifier(catalog, "default catalog",
                         _BIGQUERY_FIRST_IDENTIFIER_RE if bigquery else _SOURCE_IDENTIFIER_RE)
    schema = identifier(schema, "default schema",
                        _BIGQUERY_IDENTIFIER_RE if bigquery else _SOURCE_IDENTIFIER_RE)
    if schema is not None and catalog is None:
        raise ConversionError("default schema requires a default catalog")
    return catalog, schema


def parse_source(source, dataset_name):
    """Classify an Ossie dataset `source` for placement on a Cube cube.

    Returns ("sql", sql_text) for a SELECT/WITH subquery source, or
    ("sql_table", table_ref) for a table reference. Cube's `sql_table` takes the
    reference verbatim (it is interpolated straight into FROM), so no splitting
    into catalog/schema/table is needed -- unlike Omni, Cube has no separate
    `schema` key, which also means a bare one-part table name is fine.
    """
    if source is None or (isinstance(source, str) and not source.strip()):
        raise ConversionError(f"Dataset '{dataset_name}': missing/empty 'source'")
    if not isinstance(source, str):
        raise ConversionError(
            f"Dataset '{dataset_name}': Cube export requires 'source' to be a string "
            "(table name or SQL query)"
        )
    s = source.strip()
    # Leading comments and parentheses are not part of the query's first keyword:
    # `/* note */ SELECT ...` and `(SELECT ...)` are subqueries too, and would break
    # Cube's compile if emitted as a table reference. The query itself is only trimmed.
    if _SOURCE_QUERY_HEAD_RE.match(_LEADING_NOISE_RE.sub("", s)):
        return ("sql", trim_sql_source(s))
    return ("sql_table", s)


def trim_sql_source(sql):
    """A `sql` source without surrounding whitespace, except a final comment's newline.

    Cube embeds a `sql` source as `(<sql>)`, so a last line ending in a `--` or `#`
    comment needs its line break, or the comment swallows the closing parenthesis.
    The check is textual: a `--` or `#` in a literal on the last line also keeps a
    newline, which is harmless.
    """
    text = str(sql).strip()
    if re.search(r"--|#", text.rsplit("\n", 1)[-1]):
        text += "\n"
    return text


def skipped_files_hint(cube_name, skipped_files):
    """Explain a missing cube that may be defined in a file the import does not parse."""
    if not skipped_files:
        return ""
    return (f"; note that no cube was converted from "
            f"{', '.join(repr(f) for f in skipped_files)} -- if "
            f"'{cube_name}' is defined there, that is why")


def join_source(cube, cube_name, *, default_catalog=None, default_schema=None,
                source_dialect=None):
    """Rebuild an Ossie dataset `source` string from a Cube cube dict.

    Cube's schema requires exactly one of `sql` / `sql_table` (an `xor` in
    CubeValidator), so anything else is rejected rather than guessed at.
    Defaults fill missing parts only when they can complete a static table path.
    """
    sql = cube.get("sql")
    table = cube.get("sql_table")
    if sql is not None and table is not None:
        raise ConversionError(
            f"Cube '{cube_name}': has both 'sql' and 'sql_table'; Cube allows "
            f"exactly one")
    if table is not None:
        source = str(table).strip()
        if default_catalog is not None:
            parsed = _static_source_path(source, source_dialect)
            if parsed is not None:
                tokens, count = parsed
                if count == 2:
                    return ".".join([default_catalog, *tokens])
                if count == 1 and default_schema is not None:
                    # A bare GoogleSQL table may have a dash; once it is the
                    # last component of a qualified path it needs backticks.
                    if source_dialect == "BIGQUERY" and "-" in source and not source.startswith("`"):
                        source = f"`{source}`"
                    return f"{default_catalog}.{default_schema}.{source}"
        return source
    if sql is not None:
        return trim_sql_source(sql)
    raise ConversionError(
        f"Cube '{cube_name}': has neither 'sql' nor 'sql_table' (an `extends`-only "
        f"cube?); Ossie datasets require a source")


# --- type mapping ---------------------------------------------------------------

# Cube dimension `type` -> Ossie `datatype`. `number` is deliberately absent:
# Cube collapses Integer/Decimal/Float into one type, and Ossie says to omit
# `datatype` when it is unknown rather than assert a precision the model does not
# have. (Cube's SQL API reports `number` as Double, but that is a wire-protocol
# floor, not a claim about the column.) `geo` is absent because such a dimension
# is split into two numeric fields.
DIM_TYPE_TO_DATATYPE = {
    "string": "String",
    "boolean": "Boolean",
    "time": "DateTime",
    "switch": "String",
    # Cube collapses Integer/Decimal/Float into one type, so no mapping back is
    # exact. `Decimal` is chosen over omitting a datatype because a downstream
    # converter can use it: exact base-10 is the safe reading for the money and
    # quantity columns `number` overwhelmingly holds, and asserting it beats
    # emitting nothing plus a Cube-only extension no other spoke reads. When the
    # model came from Ossie in the first place, the precise datatype is recovered
    # from `meta.ossie.datatype` instead of guessed.
    "number": "Decimal",
}

# The datatype each Cube type maps back to by default. Export parks the original in
# `meta.ossie.datatype` only when it is *not* the default -- Cube cannot hold the
# distinction, and `meta.ossie` is Cube-side, so this keeps Ossie -> Cube -> Ossie
# exact without putting anything in `nonportable_extensions`.
DEFAULT_DATATYPE_FOR_CUBE_TYPE = dict(DIM_TYPE_TO_DATATYPE)

# Ossie `datatype` -> Cube dimension `type`, which is required on every
# dimension. Lossy in the numeric and temporal directions by construction.
DATATYPE_TO_DIM_TYPE = {
    "String": "string",
    "Integer": "number",
    "Decimal": "number",
    "Float": "number",
    "Boolean": "boolean",
    "Date": "time",
    "Time": "time",
    "DateTime": "time",
    "DateTimeTz": "time",
    "Opaque": "string",
}

# Cube measure `type` -> the Ossie aggregate function that reproduces it.
# `count` is absent: it maps through the cube's primary key, see
# primary_key_count_expression().
AGG_TO_OSSIE_FUNC = {
    "sum": "SUM",
    "avg": "AVG",
    "min": "MIN",
    "max": "MAX",
    "count_distinct": "COUNT_DISTINCT",
    "count_distinct_approx": "APPROX_COUNT_DISTINCT",
}

OSSIE_FUNC_TO_AGG = {
    "SUM": "sum",
    "AVG": "avg",
    "MIN": "min",
    "MAX": "max",
    "COUNT_DISTINCT": "count_distinct",
    "APPROX_COUNT_DISTINCT": "count_distinct_approx",
}

# Cube measure types whose aggregation is written out in the `sql` itself
# (CubeSymbols.isCalculatedMeasureType). Their sql is emitted verbatim.
CALCULATED_MEASURE_TYPES = frozenset({"number", "string", "boolean", "time"})

# The Ossie result datatype Cube itself declares for each aggregate. Only the
# count family is listed: those are exactly the aggregates whose result type does
# not depend on the operand.
AGG_TO_RESULT_DATATYPE = {
    "count": "Integer",
    "count_distinct": "Integer",
    "count_distinct_approx": "Integer",
}


def primary_key_operand(cube_name, primary_keys, render=None, source_dialect=None):
    """The single scalar expression standing for a cube's primary key.

    A composite key is concatenated the same way Cube does it (CAST + CONCAT, in
    `primaryKeyCount`); both are REQUIRED functions in the Ossie expression
    language, so the result stays portable.

    `render` turns one key into the SQL that reads it, `cube.key` by default. View
    projection passes physical key SQL for dependency and fan-out analysis, and
    uses declared field aliases for the published expression.
    """
    if not primary_keys:
        raise ConversionError(
            f"Cube '{cube_name}': a bare `type: count` measure needs the cube's "
            f"primary key to convert safely, but no dimension declares "
            f"`primary_key: true`")
    if render is None:
        def render(pk):
            return f"{cube_name}.{pk}"
    if len(primary_keys) == 1:
        return render(primary_keys[0])
    cast_type = "STRING" if source_dialect in BACKTICK_DIALECTS else "VARCHAR"
    parts = ", ".join(f"CAST({render(pk)} AS {cast_type})" for pk in primary_keys)
    return f"CONCAT({parts})"


def primary_key_count_expression(cube_name, primary_keys, filter_exprs=(),
                                 source_dialect=None):
    """The Ossie expression for Cube's bare `type: count` measure.

    Cube renders such a measure as `count(<pk>)` normally and
    `count(distinct <pk>)` when the cube sits on the multiplied side of a join
    (BaseQuery `primaryKeyCount`). `COUNT(DISTINCT <pk>)` equals both -- a primary
    key is unique, so the DISTINCT is free when there is no fan-out and
    load-bearing when there is -- making it the one static form that is correct in
    every join context.
    """
    operand = filtered_operand(primary_key_operand(
        cube_name, primary_keys, source_dialect=source_dialect),
                               filter_exprs)
    return f"COUNT(DISTINCT {operand})"


def filtered_operand(operand, filter_sqls):
    """Fold Cube measure `filters` into the operand, the way Cube itself does.

    Cube's `applyMeasureFilters` wraps the operand as
    `CASE WHEN <filters ANDed> THEN <operand or 1> END` inside the aggregate,
    which is the filtered-aggregation idiom the Ossie expression language
    endorses. The `ELSE` is omitted, matching Cube.
    """
    if not filter_sqls:
        return operand
    where = " AND ".join(f"({f})" for f in filter_sqls)
    return f"CASE WHEN {where} THEN {operand} END"


def unfold_filtered_operand(text):
    """Invert `filtered_operand`: (operand, [filter exprs]) or None.

    The fold is deterministic, so `filters` are recoverable from the expression
    itself -- which is what lets a filtered measure travel with no stash at all.
    Only the exact canonical shape unfolds, and every candidate split is verified
    by refolding: a hand-written CASE that merely looks similar (an ELSE branch,
    unparenthesized conditions, a THEN inside a literal picked by mistake) fails
    the refold and stays a single opaque expression rather than coming back
    subtly restructured.
    """
    s = str(text)
    if not (s.startswith("CASE WHEN ") and s.endswith(" END")):
        return None
    body = s[len("CASE WHEN "):-len(" END")]
    for m in re.finditer(" THEN ", body):
        conditions = _split_top_level_and(body[:m.start()])
        if conditions is None:
            continue
        operand = body[m.end():]
        # Refolding alone cannot reject an ELSE: `CASE WHEN (f) THEN x ELSE 0 END`
        # refolds exactly with `x ELSE 0` as the "operand", which is not a value at
        # all. Any CASE keyword at the operand's top level means this THEN was not
        # the fold's.
        if _CASE_KEYWORD_RE.search(sub_outside_quotes(
                operand, lambda run: _mask_parenthesized(run))):
            continue
        if filtered_operand(operand, conditions) == s:
            return operand, conditions
    return None


_CASE_KEYWORD_RE = re.compile(r"\b(WHEN|THEN|ELSE|END|CASE)\b", re.IGNORECASE)


def _mask_parenthesized(run):
    """Blank out everything inside parentheses, leaving only depth-0 text."""
    out, depth = [], 0
    for ch in run:
        if ch == "(":
            depth += 1
            out.append(" ")
        elif ch == ")":
            depth -= 1
            out.append(" ")
        else:
            out.append(ch if depth == 0 else " ")
    return "".join(out)


_AND_TOKEN_RE = re.compile(r"\s+AND\s+", re.IGNORECASE)


def split_sql_conjunctions(sql):
    """Split top-level SQL `AND` tokens, ignoring quotes and parentheses."""
    text = str(sql)
    mask = quoted_char_mask(text)
    pieces, start, depth = [], 0, 0
    i = 0
    while i < len(text):
        ch = text[i]
        if mask[i]:
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            match = _AND_TOKEN_RE.match(text, i)
            if match is not None and not any(mask[i:match.end()]):
                pieces.append(text[start:i])
                i = match.end()
                start = i
                continue
        i += 1
    pieces.append(text[start:])
    return pieces


def _split_top_level_and(where):
    """Split `(f1) AND (f2)` into [f1, f2], or None when not that exact shape."""
    out = []
    for piece in split_sql_conjunctions(where):
        if not (piece.startswith("(") and piece.endswith(")")):
            return None
        out.append(piece[1:-1])
    return out


# An aggregate call that maps back onto a structured Cube measure.
AGG_CALL_RE = re.compile(
    r"^\s*(SUM|AVG|MIN|MAX|COUNT|APPROX_COUNT_DISTINCT)\s*\((.*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
DISTINCT_RE = re.compile(r"^DISTINCT\s+(.+)$", re.IGNORECASE | re.DOTALL)


def balanced_parens(s):
    depth = 0
    text = str(s)
    mask = quoted_char_mask(text)
    for i, ch in enumerate(text):
        if mask[i]:
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def classify_metric_expression(expr, pk_operand=None):
    """How an Ossie metric expression maps onto a structured Cube measure.

    Returns (cube type, operand, filters), all Ossie-side expression texts. An
    operand of None means the type carries no `sql` (a bare `count`, recognized
    when the counted operand is `pk_operand`); type "number" with the whole
    expression as operand means a calculated measure.

    Shared by both directions on purpose: export *builds* the measure from this,
    and import uses it to *predict* what export will build -- which is what
    decides whether the original `type` has to be recorded or regenerates on its
    own. Two copies of the logic would let the two directions disagree.
    """
    text = str(expr).strip()
    m = AGG_CALL_RE.match(text)
    if m and balanced_parens(m.group(2)):
        func, inner = m.group(1).upper(), m.group(2).strip()
        distinct = DISTINCT_RE.match(inner)
        if func == "COUNT" and distinct:
            operand, filters = _operand_and_filters(distinct.group(1).strip())
            if pk_operand is not None and (normalized_expression(operand)
                                           == normalized_expression(pk_operand)):
                return "count", None, filters
            return "count_distinct", operand, filters
        # `COUNT(*)` deliberately falls through to the calculated measure below.
        # A bare Cube `type: count` is this converter's representation of
        # `COUNT(DISTINCT <primary key>)` -- handled above -- so emitting one here
        # would round-trip back as a different expression, and on a dataset with no
        # primary key it would produce a measure the importer refuses. Cube renders
        # `type: number` with `count(*)` natively (BaseQuery special-cases exactly
        # that pair), so the expression survives intact either way.
        if not (func == "COUNT" and inner == "*"):
            agg = OSSIE_FUNC_TO_AGG.get(func) or ("count" if func == "COUNT" else None)
            if agg is not None:
                operand, filters = _operand_and_filters(inner)
                return agg, operand, filters
    # A ratio, a window expression, or a multi-dataset aggregate: a calculated
    # measure whose sql carries the aggregation. A top-level filter fold still
    # unfolds -- a filtered calculated measure wraps the whole expression.
    operand, filters = _operand_and_filters(text)
    if filters:
        return "number", operand, filters
    return "number", text, []


def _operand_and_filters(inner):
    unfolded = unfold_filtered_operand(inner)
    return unfolded if unfolded else (inner, [])
