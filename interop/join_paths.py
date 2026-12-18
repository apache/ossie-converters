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

"""Report potential Layer 3 path ambiguity without changing matrix verdicts."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

import sqlglot
import yaml
from sqlglot import exp

from .checks import Validator
from .manifest import load_manifest

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 10000


def _name(obj, key="name"):
    value = obj.get(key) if isinstance(obj, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Expected a nonempty {key}")
    return value


def _graph(model, normalize):
    names = {}
    for dataset in model["datasets"]:
        name = _name(dataset)
        key = normalize(name)
        if key in names:
            raise ValueError(f"Duplicate dataset {name}")
        names[key] = name
    if not names:
        raise ValueError("Expected datasets")
    adjacent = defaultdict(list)
    edges = {}
    for rel in model.get("relationships", []):
        name = _name(rel)
        if normalize(name) in edges:
            raise ValueError(f"Duplicate relationship {name}")
        edges[normalize(name)] = name
        start, end = (names[normalize(_name(rel, k))] for k in ("from", "to"))
        kind = rel.get("cardinality", "ManyToOne")
        if kind not in ("ManyToOne", "OneToMany", "OneToOne"):
            raise ValueError(f"Invalid cardinality for {name}")
        if kind != "OneToMany":
            adjacent[start].append((name, end))
        if kind != "ManyToOne":
            adjacent[end].append((name, start))
    return names, edges, adjacent


def _paths(names, adjacent, limit):
    # Each nonempty simple prefix is itself a path to a reachable dataset.
    paths = defaultdict(list)
    for start in sorted(names):
        stack = [(start, {start}, [])]
        while stack:
            node, visited, path = stack.pop()
            for edge, end in adjacent[node]:
                if end in visited:
                    continue
                limit -= 1
                if limit < 0:
                    raise ValueError("Path limit exceeded, no partial report")
                steps = [*path, edge]
                paths[start, end].append(steps)
                stack.append((end, visited | {end}, steps))
    return paths


def _qualifiers(metric, names, spec):
    """Conservative seeds for possible impact. No resolution of derived metrics."""
    expr = metric.get("expression") or {}
    tagged = {
        item["dialect"]: item.get("expression")
        for item in expr.get("nonportable_dialects", [])
    }
    sql = expr.get("sql") or tagged.get("OSSIE_SQL_2026") or tagged.get("ANSI_SQL")
    if not isinstance(sql, str):
        return set()
    try:
        (tree,) = sqlglot.parse(sql)
    except (sqlglot.errors.SqlglotError, ValueError):
        return set()
    if tree is None or tree.find(exp.Query, exp.DML, exp.DDL, exp.Command, exp.Block):
        return set()
    homes = set()
    for column in tree.find_all(exp.Column):
        if len(column.parts) != 2 or not isinstance(column.parts[0], exp.Identifier):
            return set()
        key = spec.normalized_identifier(column.parts[0])
        if key not in names:
            return set()
        homes.add(names[key])
    return homes


def analyze(model, spec, bindings=(), limit=LIMIT):
    names, edges, adjacent = _graph(model, spec.declared_name)
    paths = _paths(names.values(), adjacent, limit)
    homes = {}
    for dataset in model["datasets"]:
        for metric in dataset.get("metrics", []):
            name = f"{dataset['name']}.{_name(metric)}"
            if name in homes:
                raise ValueError(f"Duplicate metric {name}")
            homes[name] = {dataset["name"]}
    for metric in model.get("metrics", []):
        name = _name(metric)
        if name in homes:
            raise ValueError(f"Duplicate metric {name}")
        homes[name] = _qualifiers(metric, names, spec)

    possible = defaultdict(set)
    bound = defaultdict(set)
    unique = []
    ambiguous = []
    for (start, end), choices in sorted(paths.items()):
        if len(choices) > 1:
            ambiguous.append(
                {
                    "from": start,
                    "to": end,
                    "code": "E_AMBIGUOUS_PATH",
                    "paths": sorted(choices),
                }
            )
        else:
            unique.append({"from": start, "to": end, "join_path": choices[0]})
        for edge in {edge for choice in choices for edge in choice}:
            possible[edge].update(name for name, ds in homes.items() if start in ds)
    seen = set()
    for item in bindings:
        metric, start, end = (_name(item, k) for k in ("metric", "from", "to"))
        key = metric, start, end
        if (
            key in seen
            or start not in homes.get(metric, ())
            or item.get("join_path") not in paths.get((start, end), ())
        ):
            raise ValueError(f"Invalid or duplicate binding for {key}")
        seen.add(key)
        for edge in item["join_path"]:
            bound[edge].add(metric)
    return {
        "reachable_pairs": len(paths),
        "ambiguous": ambiguous,
        "unique": unique,
        "impact": {
            edge: {"possible": sorted(possible[edge]), "bound": sorted(bound[edge])}
            for edge in sorted(edges.values())
        },
        "unresolved_metrics": sorted(name for name, ds in homes.items() if not ds),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--matrix", action="store_true", help="inspect canonical matrix inputs"
    )
    source.add_argument("--input", type=Path, help="one Ossie model or ontology")
    parser.add_argument("--bindings", type=Path, help="reviewed choices for one model")
    parser.add_argument(
        "--limit", type=int, default=LIMIT, help="maximum paths per model"
    )
    args = parser.parse_args(argv)
    spec = Validator(ROOT).module

    def read(path):
        return spec.load_yaml_named(path.read_text(encoding="utf-8"), str(path))

    try:
        if args.matrix:
            manifest = load_manifest(ROOT / "interop/manifest.yaml", ROOT)
            models = {name: read(path) for name, path in manifest.canonical.items()}
        else:
            doc = read(args.input)
            models = {}
            for entry in doc.get("ontology_mappings", [{"semantic_model": doc}]):
                model = entry["semantic_model"]
                name = _name(model)
                if name in models:
                    raise ValueError(f"Duplicate model {name}")
                models[name] = model
        if not models or args.limit < 1:
            raise ValueError("Expected models and a positive path limit")
        bindings = read(args.bindings) if args.bindings else []
        if (
            not isinstance(bindings, list)
            or args.bindings
            and (args.matrix or len(models) != 1)
        ):
            raise ValueError("Bindings require a list and one input model")
        reports = {
            key: analyze(model, spec, bindings, args.limit)
            for key, model in models.items()
        }
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        yaml.YAMLError,
    ) as exc:
        parser.error(f"Cannot inspect inputs: {exc}")
    print(json.dumps(reports, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
