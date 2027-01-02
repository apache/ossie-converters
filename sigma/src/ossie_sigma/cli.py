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

"""CLI entry point for the ossie-sigma converter.

Usage:
    ossie-sigma sigma-to-ossie -i data_model.json -o semantic_model.yaml
    ossie-sigma ossie-to-sigma -i semantic_model.yaml -o data_model.json
    ossie-sigma ossie-to-sigma -i semantic_model.yaml -o data_model.json --format-defaults formats.json
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

import yaml
from pydantic import ValidationError

from ossie import OssieSemanticModel
from ossie._loading import UniqueKeyLoader
from ossie_sigma.converter_issues import ConverterError
from ossie_sigma.ossie_to_sigma import OssieToSigmaConverter
from ossie_sigma.sigma_to_ossie import SigmaToOssieConverter


def _load_format_defaults(path_str: Optional[str]) -> Optional[dict]:
    if not path_str:
        return None
    raw = Path(path_str).read_text(encoding="utf-8")
    return json.loads(raw)


def _cmd_sigma_to_ossie(args: argparse.Namespace) -> None:
    input_path = Path(args.input)
    output_path = Path(args.output)

    spec = json.loads(input_path.read_text(encoding="utf-8-sig"))
    result = SigmaToOssieConverter().convert(spec)

    for issue in result.issues:
        print(f"[WARNING] {issue.issue_type.value}: {issue.element_name} — {issue.detail}", file=sys.stderr)

    output_path.write_text(result.output.to_ossie_yaml(), encoding="utf-8")
    print(f"Written to {output_path}", file=sys.stderr)


def _cmd_ossie_to_sigma(args: argparse.Namespace) -> None:
    input_path = Path(args.input)
    output_path = Path(args.output)

    try:
        format_defaults = _load_format_defaults(args.format_defaults)
        converter = OssieToSigmaConverter(format_defaults=format_defaults)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error: invalid --format-defaults: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    try:
        raw = yaml.load(input_path.read_text(encoding="utf-8-sig"), Loader=UniqueKeyLoader)
    except (OSError, UnicodeError) as exc:
        print(f"Error: cannot read {input_path}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except (KeyError, AttributeError, IndexError) as exc:
        # PyYAML can raise these for malformed boolean, timestamp, or numeric tags.
        print(f"Error: {input_path}: not valid Ossie YAML: invalid tagged scalar", file=sys.stderr)
        raise SystemExit(1) from exc
    except (yaml.YAMLError, ValueError) as exc:
        print(f"Error: {input_path}: not valid Ossie YAML: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    document = OssieSemanticModel.model_validate(raw, by_alias=True, by_name=False)
    try:
        result = converter.convert(document)
    except ConverterError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    for issue in result.issues:
        print(f"[WARNING] {issue.issue_type.value}: {issue.element_name} — {issue.detail}", file=sys.stderr)

    output_path.write_text(json.dumps(result.output, indent=2), encoding="utf-8")
    print(f"Written to {output_path}", file=sys.stderr)


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="ossie-sigma",
        description="Convert between Sigma data model specs and Ossie YAML.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    sigma_to_ossie = subparsers.add_parser("sigma-to-ossie", help="Convert Sigma data model spec JSON → Ossie YAML")
    sigma_to_ossie.add_argument("-i", "--input", required=True, metavar="FILE", help="Path to Sigma data model spec JSON")
    sigma_to_ossie.add_argument("-o", "--output", required=True, metavar="FILE", help="Path for output Ossie YAML")

    ossie_to_sigma = subparsers.add_parser("ossie-to-sigma", help="Convert Ossie YAML → Sigma data model spec JSON")
    ossie_to_sigma.add_argument("-i", "--input", required=True, metavar="FILE", help="Path to Ossie YAML")
    ossie_to_sigma.add_argument("-o", "--output", required=True, metavar="FILE", help="Path for output Sigma data model spec JSON")
    ossie_to_sigma.add_argument(
        "--format-defaults",
        metavar="FILE",
        help="Path to JSON file mapping Sigma format kinds (number, datetime) to default format options",
    )

    args = parser.parse_args(argv)
    if args.command == "sigma-to-ossie":
        _cmd_sigma_to_ossie(args)
    elif args.command == "ossie-to-sigma":
        try:
            _cmd_ossie_to_sigma(args)
        except ValidationError as exc:
            if exc.title != OssieSemanticModel.__name__:
                raise
            errors = exc.errors(include_input=False, include_url=False)
            loc, message = errors[0]["loc"], errors[0]["msg"]
            # A source union error includes a Pydantic branch name, not a document key.
            if len(loc) > 3 and loc[0] == "datasets" and loc[2] == "source":
                for error in errors:
                    detail = error["loc"]
                    if detail[:3] == loc[:3] and len(detail) > 4:
                        loc, message = loc[:3] + detail[4:], error["msg"]
                        break
                else:
                    loc, message = loc[:3], "expected a non-empty string or a table source"
            path = ".".join(map(str, loc)) or "document"
            print(f"Error: {args.input}: {path}: {message}", file=sys.stderr)
            raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
