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

"""The imports of the package follow its layering and its boundaries (README, Code layout)."""

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "ossie_phoenixai"
# The layers, lowest first: a module may import the modules of the layers below its own.
LAYERS = [["result"], ["sql"], ["expressions"], ["model"], ["convert"], ["cli", "__init__"]]
ALLOWED = {
    m: {low for layer in LAYERS[:i] for low in layer} for i, ms in enumerate(LAYERS) for m in ms
}
# _ossie, the only access to the Ossie checkout, reads result and is read by convert alone.
# properties is a table that tests/test_properties.py reads: it imports, and is imported by, none.
ALLOWED |= {"_ossie": {"result"}, "properties": set()}
ALLOWED["convert"].add("_ossie")
# What only _ossie may import: the YAML loader and the validator, which it loads by file.
OSSIE_ONLY = {"yaml", "jsonschema", "importlib"}
# What no module may import: the network, then the clock and randomness.
FORBIDDEN = {"socket", "urllib", "http", "requests"}
FORBIDDEN |= {"time", "datetime", "random", "uuid", "secrets"}
# The environment: only _ossie reads it, for OSSIE_REPO, which picks the validator.
ENVIRONMENT = {"os"}


def _imports(module):
    """The internal modules, and the top-level external ones, that `module` imports."""
    internal, external = set(), set()
    for node in ast.walk(ast.parse((PACKAGE / f"{module}.py").read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            targets = [(alias.name, None) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = "ossie_phoenixai" if node.level else node.module
            base += f".{node.module}" if node.level and node.module else ""
            targets = [(base, alias.name) for alias in node.names]
        else:
            continue
        for name, member in targets:
            if name.split(".")[0] != "ossie_phoenixai":
                external.add(name.split(".")[0])
            elif name == "ossie_phoenixai":  # a submodule, or a name of __init__
                internal.add(member if (PACKAGE / f"{member}.py").is_file() else "__init__")
            else:
                internal.add(name.split(".")[1])
    return internal, external - {"__future__"}


@pytest.mark.rule("conv.layering")
def test_each_module_imports_only_the_modules_below_it():
    assert set(ALLOWED) == {path.stem for path in PACKAGE.glob("*.py")}
    for module, allowed in ALLOWED.items():
        internal, external = _imports(module)
        assert internal <= allowed, f"{module} imports {sorted(internal - allowed)}"
        if module != "_ossie":
            assert not external & OSSIE_ONLY, f"{module} imports {sorted(external & OSSIE_ONLY)}"


@pytest.mark.rule("det.no-clock-or-network")
def test_no_module_reaches_the_network_the_clock_or_randomness():
    for module in ALLOWED:
        _, external = _imports(module)
        forbidden = FORBIDDEN | (ENVIRONMENT if module != "_ossie" else set())
        assert not external & forbidden, f"{module} imports {sorted(external & forbidden)}"
