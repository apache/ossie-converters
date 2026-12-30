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

"""The README's code layout lists every module of the package, and nothing else."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.meta
def test_the_code_layout_lists_every_module():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    section = text.split("### Code layout", 1)[1].split("\n\n", 2)[1]
    listed = set(re.findall(r"^\| `([^`]+\.py)` \|", section, flags=re.M))
    modules = {p.name for p in (ROOT / "src" / "ossie_phoenixai").glob("*.py")}
    assert listed == modules, (
        f"missing from the README: {sorted(modules - listed)}; "
        f"not a module: {sorted(listed - modules)}"
    )
