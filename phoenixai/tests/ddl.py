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

"""Reads the DDL script the converter writes, and checks the structure PhoenixAI requires of it.

`contract` reads the contract of one `CREATE SEMANTIC VIEW` statement. `problems` reads a whole
script and lists each place where it breaks a structural constraint that the server checks when
it creates the views; each problem names the platform constraint or rule of RULES.md it breaks.
"""

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot.tokens import TokenType

IDENT = r"`(?:[^`]|``)+`"
QUALIFIED = rf"{IDENT}(?:\.{IDENT})*"
GROUP = rf"\[{IDENT}(?:, {IDENT})*\]|{IDENT}"


def contract(ddl):
    """The parts of a CREATE SEMANTIC VIEW statement a rule speaks about: its contract items
    (`reaggregate`, the entities, the dimension and metric lines) and its grain."""
    head, body = ddl.split("\n) AS\n", 1)
    sections: dict[str, list[str]] = {"entities": [], "dimensions": [], "metrics": []}
    items, current = {}, None
    for line in head.splitlines()[1:]:
        if line.startswith("    "):
            sections[current].append(line.strip().rstrip(","))
        else:
            name, _, value = line.strip().partition(":")
            current = name
            items[name] = value.strip()
    grain = re.match(r"grain: (.*)", body).group(1)
    return items, sections, grain


def names(group):
    """The names of a field group: `a` or [`a`, `b`]."""
    return re.findall(r"`((?:[^`]|``)+)`", group)


def _folded(text):
    return tuple(name.casefold() for name in names(text))


_ENTITY = re.compile(
    rf"(?P<group>{GROUP}) (?:(?P<role>PRIMARY|UNIQUE)"
    rf"|FOREIGN REFERENCES (?P<target>{QUALIFIED})\.\[(?P<keys>{IDENT}(?:, {IDENT})*)\])"
)
_DEFINITION = re.compile(
    rf"grain: (?P<grain>{GROUP})\nSELECT\n  dimensions:\n    (?P<dimensions>.*?)\n"
    rf"(?:  metrics:\n    (?P<metrics>.*?)\n)?FROM (?P<source>{QUALIFIED}) AS (?P<alias>{IDENT})"
    r"(?P<joins>(?:\nFULL OUTER JOIN .*)*)",
    re.S,
)
_ITEM = re.compile(rf"(?P<expression>.*?) AS (?P<name>{IDENT})(?:,\n    |$)", re.S)
_JOIN = re.compile(
    rf"FULL OUTER JOIN (?P<relation>{QUALIFIED}) AS (?P<alias>{IDENT}) WITH SEMANTIC ON (?P<on>.*)"
)
_EQUALS = re.compile(rf"(?P<a>{IDENT})\.(?P<x>{IDENT}) = (?P<b>{IDENT})\.(?P<y>{IDENT})")


def _items(text):
    """The `<expression> AS <name>` items of a SELECT list, as (name, expression)."""
    found, end = [], 0
    for match in _ITEM.finditer(text or ""):
        assert match.start() == end, f"cannot read the SELECT list at: {text[end:][:80]}"
        found.append((names(match["name"])[0], match["expression"]))
        end = match.end()
    assert end == len(text or ""), f"cannot read the SELECT list at: {text[end:][:80]}"
    return found


def _identifiers(expression):
    """The qualified (`x`.`name`, as (x, name)) and the bare identifiers of an expression."""
    tokens = list(re.finditer(IDENT, expression))
    qualified, bare, index = [], [], 0
    while index < len(tokens):
        token = tokens[index]
        after = tokens[index + 1] if index + 1 < len(tokens) else None
        if after is not None and expression[token.end() : after.start()] == ".":
            qualified.append((names(token[0])[0], names(after[0])[0]))
            index += 2
        else:
            bare.append(names(token[0])[0])
            index += 1
    return qualified, bare


@dataclass
class Statement:
    text: str
    name: tuple[str, ...]  # the qualified name, case-folded
    semantic: bool  # a Semantic View; else a helper view, of which nothing else is read
    entities: list = field(default_factory=list)  # (fields, role, target, keys)
    grain: list = field(default_factory=list)
    dimensions: list = field(default_factory=list)  # the contract's names
    metrics: list = field(default_factory=list)
    select_dimensions: list = field(default_factory=list)  # the definition's (name, expression)
    select_metrics: list = field(default_factory=list)
    reads: list = field(default_factory=list)  # (alias, relation): the FROM, then each JOIN
    joins: list = field(default_factory=list)  # (alias, [(a, x, b, y) for `a`.`x` = `b`.`y`])

    @property
    def label(self):
        return ".".join(self.name)


def read(text):
    """One statement of a script."""
    first = text.split("\n", 1)[0]
    if first.startswith("CREATE VIEW "):
        return Statement(text, _folded(first.removeprefix("CREATE VIEW ")), False)
    assert first.startswith("CREATE SEMANTIC VIEW ") and first.endswith(" ("), first
    _, sections, _ = contract(text)
    entities = []
    for line in sections["entities"]:
        entity = _ENTITY.fullmatch(line)
        assert entity, f"cannot read the entity {line}"
        target = entity["target"] and _folded(entity["target"])
        keys = entity["keys"] and names(entity["keys"])
        entities.append((names(entity["group"]), entity["role"] or "FOREIGN", target, keys))
    definition = _DEFINITION.fullmatch(text.split("\n) AS\n", 1)[1])
    assert definition, f"cannot read the definition of {first}"
    reads, joins = [(names(definition["alias"])[0], _folded(definition["source"]))], []
    for line in definition["joins"].split("\n")[1:]:
        join = _JOIN.fullmatch(line)
        assert join, f"cannot read the join {line}"
        equals = list(_EQUALS.finditer(join["on"]))
        assert " AND ".join(m[0] for m in equals) == join["on"], f"cannot read the join {line}"
        reads.append((names(join["alias"])[0], _folded(join["relation"])))
        joins.append((names(join["alias"])[0], [tuple(names(m[0])) for m in equals]))
    return Statement(
        text,
        _folded(first.removeprefix("CREATE SEMANTIC VIEW ").removesuffix(" (")),
        True,
        entities,
        names(definition["grain"]),
        [names(line)[0] for line in sections["dimensions"]],
        [names(line)[0] for line in sections["metrics"]],
        _items(definition["dimensions"]),
        _items(definition["metrics"]),
        reads,
        joins,
    )


def problems(sql):
    """Where the script breaks a structural constraint, each naming the one it breaks."""
    statements = [read(text) for text in sql.rstrip("\n").removesuffix(";").split(";\n\n")]
    found, script = [], {}
    # The server splits the script where its tokenizer finds a `;`: one that a comment or a
    # string swallows, or one inside a statement, would join or split statements.
    tokens = sqlglot.tokenize(sql, read="starrocks")
    semicolons = sum(1 for token in tokens if token.token_type == TokenType.SEMICOLON)
    if semicolons != len(statements):
        found.append(
            f"the StarRocks tokenizer reads {semicolons} statement ends in a script of "
            f"{len(statements)} statements (ddl.well-formed)"
        )
    for statement in statements:
        if statement.name in script:
            found.append(f"{statement.label}: a view of this name exists (plat.distinct-names)")
        script.setdefault(statement.name, statement)
    before = {}
    for view in statements:
        if view.semantic:
            found += [f"{view.label}: {p}" for p in _view_problems(view, before, script)]
        else:
            readers = [s for s in statements if s.semantic and s.reads[0][1] == view.name]
            if len(readers) != 1:
                found.append(
                    f"{view.label}: a helper view that {len(readers)} views read (source.query)"
                )
        before[view.name] = view
    return found


def _view_problems(view, before, script):
    """What one Semantic View breaks, given the views created before it."""
    out = []

    def bad(message, constraint):
        out.append(f"{message} ({constraint})")

    if [name for name, _ in view.select_dimensions] != view.dimensions:
        bad(
            "the definition's dimensions are not the contract's", "plat.contract-matches-definition"
        )
    if [name for name, _ in view.select_metrics] != view.metrics:
        bad("the definition's metrics are not the contract's", "plat.contract-matches-definition")
    folded = [name.casefold() for name in view.dimensions + view.metrics]
    if len(set(folded)) != len(folded):
        bad("two of its dimensions and metrics share a name", "plat.distinct-names")
    for fields, role, target, keys in [*view.entities, (view.grain, "grain", None, None)]:
        if not set(fields) <= set(view.dimensions):
            bad(f"{role} {fields} is not all dimensions", "plat.entity-fields-are-dimensions")
        if role == "PRIMARY" and fields != view.grain:
            bad(f"PRIMARY {fields} is not the grain", "plat.primary-is-grain")
        if role != "FOREIGN":
            continue
        one = before.get(target)
        if one is None or not one.semantic:
            bad(
                f"references {'.'.join(target)}, created later or not at all", "plat.foreign-target"
            )
        elif not any(f == keys and r in ("PRIMARY", "UNIQUE") for f, r, _, _ in one.entities):
            bad(f"references {keys}, not a PRIMARY or UNIQUE group", "plat.foreign-target")
    for _, relation in view.reads:
        if relation in script and relation not in before:
            bad(f"reads {'.'.join(relation)}, created later", "plat.create-after-reads")
    sources = {alias: before.get(relation) for alias, relation in view.reads}
    main = len(sources) > 1
    if main and not all(source and source.semantic for source in sources.values()):
        bad("joins a view that is not a Semantic View created before it", "plat.create-after-reads")
        return out
    for alias, pairs in view.joins:
        sides = {(a, b) for a, _, b, _ in pairs}
        (a, b), xs, ys = min(sides), [p[1] for p in pairs], [p[3] for p in pairs]
        if len(sides) != 1 or not (
            _foreign(sources.get(a), xs, sources.get(b), ys)
            or _foreign(sources.get(b), ys, sources.get(a), xs)
        ):
            bad(f"the join of {alias} is not on a FOREIGN REFERENCES entity", "plat.foreign-target")
    # What each item reads: a base Semantic View reads its own source; a main one reads the
    # names its sources publish, a dimension their dimensions (plat.dimension-scalar) and a
    # metric their metrics (plat.join-no-new-aggregate). A metric may also read the view's
    # dimensions (a window) and the metrics listed before it.
    (own, _), *_ = view.reads
    earlier = list(view.dimensions)
    for kind, items in (("dimension", view.select_dimensions), ("metric", view.select_metrics)):
        for name, expression in items:
            qualified, bare = _identifiers(expression)
            for alias, member in qualified:
                if not main:
                    if alias != own:
                        bad(f"{name} reads {alias}, not its own source", "base.own-source")
                    continue
                source = sources.get(alias)
                published = source and (
                    source.dimensions if kind == "dimension" else source.metrics
                )
                if not published or member not in published:
                    bad(
                        f"{name} reads {alias}.{member}, not a {kind} of {alias}",
                        "plat.reads-published-names",
                    )
            for member in bare:
                if kind == "dimension" or member not in earlier:
                    bad(
                        f"{name} reads {member}, not a dimension or an earlier metric",
                        "plat.metric-order",
                    )
            if kind == "metric":
                earlier.append(name)
    return out


def _foreign(many, fields, one, keys):
    """Whether `many` has a FOREIGN REFERENCES entity from `fields` to `keys` of `one`."""
    return bool(many and one) and any(
        role == "FOREIGN" and group == fields and target == one.name and referenced == keys
        for group, role, target, referenced in many.entities
    )
