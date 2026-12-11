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

"""Access to the pinned Ossie checkout: its validator and its YAML loader.

The package reuses `validation/validate.py` instead of re-implementing Ossie's checks. The
validator comes from `$OSSIE_REPO`, the bundle packaged into the wheel, or the source
checkout this package sits in.
"""

import importlib.util
import os
import sys
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

from ossie_phoenixai.result import ConversionError


@cache
def _validator() -> ModuleType:
    here = Path(__file__).resolve()
    candidates = [
        os.environ.get("OSSIE_REPO"),
        here.parent / "_vendor" / "ossie",
        here.parents[3] / "ossie",
    ]
    for root in filter(None, candidates):
        script = Path(root) / "validation" / "validate.py"
        if script.is_file():
            spec = importlib.util.spec_from_file_location("ossie_validate", script)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return module
    raise ConversionError(
        "cannot find an apache/ossie checkout: set OSSIE_REPO to its root directory"
    )


def read_expressions(member: dict[str, Any]) -> list[Any]:
    """The expressions of a field or metric, as the validator's reference checks read them."""
    return _validator().read_expressions(member, "field")


def declared_name(name: str) -> str:
    """A name the document declares, as OSSIE_SQL_2026 identifiers compare it
    (expression_language.md): a regular identifier upper-cased, any other as written."""
    return _validator().declared_name(name)


def normalized_identifier(identifier: Any) -> str:
    """An identifier of an OSSIE_SQL_2026 expression in the form names compare in: quoted as
    written, regular upper-cased."""
    return _validator().normalized_identifier(identifier)


def load(text: str) -> dict[str, Any]:
    """Read a YAML document, rejecting duplicate keys as the Ossie validator does."""
    try:
        data = yaml.load(text, Loader=_validator().UniqueKeyLoader)
    except yaml.YAMLError as error:
        raise ConversionError(f"invalid YAML: {error}") from error
    if not isinstance(data, dict):
        raise ConversionError("the document is not a YAML mapping")
    return data


@cache
def _schema() -> dict[str, Any]:
    module = _validator()
    schema = module.load_schema_or_report(module.default_schema_path())
    if schema is None:
        raise ConversionError("the Ossie checkout has no readable core-spec/ossie-schema.json")
    return schema


def check(model: dict[str, Any]) -> None:
    """Raise when the pinned Ossie validator reports an error; its warnings are left out."""
    module = _validator()
    errors = [
        str(error)
        for error in module.validate_document(model, _schema())
        if not isinstance(error, module.ValidationWarning)
    ]
    if errors:
        raise ConversionError("the input is not a valid Ossie model:\n  " + "\n  ".join(errors))
