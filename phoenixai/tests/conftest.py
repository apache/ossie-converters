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

"""Records which rules of RULES.md each collected test covers, for tests/test_rules.py."""

from dataclasses import dataclass

import pytest


@dataclass(frozen=True)
class Coverage:
    path: str
    rules: tuple[str, ...]  # @pytest.mark.rule: a behavior or invariant test
    shapes: tuple[str, ...]  # @pytest.mark.shape: a test that pins text
    meta: bool  # @pytest.mark.meta: a test of the test suite itself


COVERAGE = pytest.StashKey[dict[str, Coverage]]()
# Rows of RULES.md that this suite does not test (external).
NOTES = pytest.StashKey[list[str]]()


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    # tryfirst: before -k, -m and --deselect remove items, so the check sees every test.
    config.stash[COVERAGE] = {
        item.nodeid: Coverage(
            path=str(item.path),
            rules=tuple(a for mark in item.iter_markers("rule") for a in mark.args),
            shapes=tuple(a for mark in item.iter_markers("shape") for a in mark.args),
            meta=item.get_closest_marker("meta") is not None,
        )
        for item in items
    }


def pytest_terminal_summary(terminalreporter, config):
    notes = config.stash.get(NOTES, [])
    if notes:
        terminalreporter.section("RULES.md rows not tested by this suite")
        for line in notes:
            terminalreporter.write_line(line)
