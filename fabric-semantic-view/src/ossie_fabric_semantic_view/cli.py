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

"""Command line: `ossie-fabric-semantic-view import|export -i INPUT [-o OUTPUT]`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from .from_fabric import fabric_to_ossie
from .issues import ConversionError
from .model import dump_yaml, load_yaml
from .to_fabric import ossie_to_fabric


def _read(path: Path):
    try:
        return load_yaml(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError as error:
        raise ConversionError(f"{path}: not valid YAML ({error})") from error


def _view_files(path: Path) -> list[Path]:
    """A view folder holds `.yaml` files, also in subfolders; Fabric ignores `.yml`."""
    if path.is_dir():
        files = sorted(p for p in path.rglob("*.yaml") if p.is_file())
        if not files:
            raise ConversionError(f"{path}: no .yaml file in the view folder")
        return files
    if not path.is_file():
        raise ConversionError(f"{path}: no such file or folder")
    return [path]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ossie-fabric-semantic-view", description=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--strict", action="store_true", help="exit 1 if anything could not be converted faithfully")
    common.add_argument("-q", "--quiet", action="store_true", help="do not print conversion issues on stderr")
    common.add_argument("--report", type=Path, help="write the conversion issues to this JSON file")
    common.add_argument("--name", help="model name to write (default: the input's name)")
    common.add_argument("-o", "--output", type=Path, help="output file (default: stdout)")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", parents=[common], help="Fabric semantic view -> Apache Ossie")
    imp.add_argument("-i", "--input", type=Path, required=True, action="append",
                     help="a view YAML file or a view folder; repeat for a view split across files")
    exp = sub.add_parser("export", parents=[common], help="Apache Ossie -> Fabric semantic view")
    exp.add_argument("-i", "--input", type=Path, required=True, help="one Ossie YAML or JSON document")
    args = parser.parse_args(argv)

    try:
        if args.command == "import":
            files = [f for path in args.input for f in _view_files(path)]
            result = fabric_to_ossie([_read(f) for f in files], name=args.name)
        else:
            result = ossie_to_fabric(_read(args.input), name=args.name)
    except ConversionError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    text = dump_yaml(result.document)
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    if args.report:
        args.report.write_text(json.dumps([i.as_dict() for i in result.issues], indent=2) + "\n", encoding="utf-8")
    if result.issues and not args.quiet:
        for issue in result.issues:
            print(f"[WARNING] {issue.code.upper()}: {issue}", file=sys.stderr)
        print(f"{len(result.issues)} construct(s) could not be converted faithfully; see the messages above.", file=sys.stderr)
    return 1 if args.strict and result.issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
