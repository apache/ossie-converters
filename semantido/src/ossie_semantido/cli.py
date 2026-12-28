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

"""Command-line interface for the semantido <> Apache Ossie converter."""

import argparse
import sys
from pathlib import Path

import yaml
from ossie import OssieSemanticModel
from pydantic import ValidationError

from ossie_semantido.loaders import load_from_module
from ossie_semantido.ossie_to_semantido import (
    UnsupportedSourceError,
    ossie_to_semantido_source,
)
from ossie_semantido.semantido_to_ossie import semantic_layer_to_ossie


def _report_issues(issues) -> None:
    for issue in issues:
        print(
            f"warning: {issue.issue_type.value}: {issue.element_name}", file=sys.stderr
        )


def _cmd_semantido_to_ossie(args: argparse.Namespace) -> None:
    layer = load_from_module(args.module, sys_path=args.path)
    result = semantic_layer_to_ossie(layer, model_name=args.name)
    _report_issues(result.issues)
    with open(args.output, "w", encoding="utf-8") as handle:
        handle.write(result.output.to_ossie_yaml())


def _read_model(path: Path) -> OssieSemanticModel:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (KeyError, AttributeError, IndexError) as exc:
        # PyYAML can raise these for malformed boolean, timestamp, or numeric tags.
        print(f"Error: cannot read {path}: invalid tagged scalar", file=sys.stderr)
        raise SystemExit(2) from exc
    except (OSError, yaml.YAMLError, ValueError) as exc:
        print(f"Error: cannot read {path}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    try:
        return OssieSemanticModel.model_validate(raw, by_alias=True, by_name=False)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        loc, message = errors[0]["loc"], errors[0]["msg"]
        if len(loc) > 3 and loc[0] == "datasets" and loc[2] == "source":
            for error in errors:
                detail = error["loc"]
                if detail[:3] == loc[:3] and len(detail) > 4:
                    loc, message = loc[:3] + detail[4:], error["msg"]
                    break
            else:
                loc, message = loc[:3], "expected a non-empty string or a table source"
        location = ".".join(map(str, loc)) or "document"
        print(f"Error: {path}: {location}: {message}", file=sys.stderr)
        raise SystemExit(2) from exc


def _cmd_ossie_to_semantido(args: argparse.Namespace) -> None:
    document = _read_model(Path(args.input))
    result = ossie_to_semantido_source(document)
    _report_issues(result.issues)
    with open(args.output, "w", encoding="utf-8") as handle:
        handle.write(result.output)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ossie-semantido",
        description="Convert between semantido semantic layers and Apache Ossie documents",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    to_ossie = subparsers.add_parser(
        "semantido-to-ossie", help="Convert decorated SQLAlchemy models → Ossie YAML"
    )
    to_ossie.add_argument(
        "-m",
        "--module",
        required=True,
        metavar="MODULE",
        help="Dotted module path of the semantido models, e.g. models.emir_reporting",
    )
    to_ossie.add_argument(
        "-p",
        "--path",
        default=None,
        metavar="DIR",
        help="Directory prepended to sys.path before import",
    )
    to_ossie.add_argument(
        "-n",
        "--name",
        required=True,
        metavar="NAME",
        help="Name for the Ossie semantic_model",
    )
    to_ossie.add_argument(
        "-o",
        "--output",
        required=True,
        metavar="FILE",
        help="Path for output Ossie YAML",
    )
    to_ossie.set_defaults(func=_cmd_semantido_to_ossie)

    from_ossie = subparsers.add_parser(
        "ossie-to-semantido", help="Convert Ossie YAML → generated semantido model code"
    )
    from_ossie.add_argument(
        "-i", "--input", required=True, metavar="FILE", help="Path to Ossie YAML"
    )
    from_ossie.add_argument(
        "-o",
        "--output",
        required=True,
        metavar="FILE",
        help="Path for generated Python module",
    )
    from_ossie.set_defaults(func=_cmd_ossie_to_semantido)

    args = parser.parse_args()
    try:
        args.func(args)
    except UnsupportedSourceError as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(2) from error


if __name__ == "__main__":
    main()
