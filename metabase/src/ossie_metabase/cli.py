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

"""Command-line interface for the Apache Ossie ↔ Metabase converter.

    ossie-metabase import -i <dir|file> [-o model.yaml] [--name NAME]
    ossie-metabase export -i model.yaml -o <dir> [--bundle] [--database NAME]

`import` reads a Metabase Representation Format tree or a compact bundle and
writes an Apache Ossie document. `export` writes Representation Format–shaped
YAML (or one compact bundle file with ``--bundle``).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ._common import ConversionError
from .metabase_to_ossie import metabase_to_ossie
from .ossie_to_metabase import ossie_to_metabase, write_metabase_tree


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ossie-metabase",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")
    sub.required = True

    imp = sub.add_parser(
        "import",
        help="Metabase Representation Format / bundle → Apache Ossie",
    )
    imp.add_argument(
        "-i",
        "--input",
        required=True,
        help="Metabase export directory or compact bundle YAML/JSON file",
    )
    imp.add_argument(
        "-o",
        "--output",
        help="output Apache Ossie YAML (default: stdout)",
    )
    imp.add_argument(
        "--name",
        help="Apache Ossie model name (default: inferred from input)",
    )

    exp = sub.add_parser(
        "export",
        help="Apache Ossie → Metabase Representation Format tree or bundle",
    )
    exp.add_argument("-i", "--input", required=True, help="Apache Ossie YAML file")
    exp.add_argument(
        "-o",
        "--output",
        required=True,
        help="output directory (Representation Format tree) or file with --bundle",
    )
    exp.add_argument(
        "--bundle",
        action="store_true",
        help="write one compact bundle YAML instead of a directory tree",
    )
    exp.add_argument(
        "--database",
        help="Metabase database name to stamp on exported entities",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "import":
            text, issues = metabase_to_ossie(args.input, model_name=args.name)
            for issue in issues:
                print(str(issue), file=sys.stderr)
            if args.output:
                Path(args.output).write_text(text, encoding="utf-8")
            else:
                sys.stdout.write(text)
            return 0

        if args.command == "export":
            ossie_text = Path(args.input).read_text(encoding="utf-8")
            files, issues = ossie_to_metabase(
                ossie_text,
                database=args.database,
                as_bundle=args.bundle,
            )
            for issue in issues:
                print(str(issue), file=sys.stderr)
            out = Path(args.output)
            if args.bundle:
                if len(files) != 1:
                    raise ConversionError("bundle export did not produce one file")
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(next(iter(files.values())), encoding="utf-8")
            else:
                write_metabase_tree(files, out)
            return 0
    except ConversionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
