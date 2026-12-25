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

"""The `ossie-phoenixai` command: an Ossie model file to a PhoenixAI Semantic View DDL script.

`-i <input> -o <output>` is the argument shape of the interop harness of this repository.
Warnings go to stderr, one per line, as `[CODE] at <path>: <message>`. An error exits with 1:
an invalid or unconvertible document, a file that cannot be read or written, and any other
exception, which is a bug in the converter and is reported as an internal error, with its
traceback only under `--debug`.
"""

import argparse
import sys
from pathlib import Path

from ossie_phoenixai.convert import DEFAULT_DATABASE, convert_ossie_to_phoenixai
from ossie_phoenixai.result import ConversionError
from ossie_phoenixai.sql import DEFAULT_CATALOG


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ossie-phoenixai", description=__doc__.split("\n")[0])
    parser.add_argument("-i", "--input", type=Path, required=True, help="Ossie model file")
    parser.add_argument("-o", "--output", type=Path, required=True, help="DDL script to write")
    parser.add_argument(
        "--catalog",
        default=DEFAULT_CATALOG,
        help=f"catalog of the Semantic Views (default: {DEFAULT_CATALOG})",
    )
    parser.add_argument(
        "--database",
        default=DEFAULT_DATABASE,
        help=f"database of the Semantic Views (default: {DEFAULT_DATABASE})",
    )
    parser.add_argument(
        "--view-database",
        default=None,
        help="database, in the same catalog, of the helper views of query sources; without "
        "it a dataset whose source is a query is left out",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="on an internal error, show the Python traceback",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        text = args.input.read_text(encoding="utf-8-sig")
        result = convert_ossie_to_phoenixai(
            text, catalog=args.catalog, database=args.database, view_database=args.view_database
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(result.sql, encoding="utf-8")
    except (ConversionError, OSError, RecursionError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # noqa: BLE001 - any other exception is a converter bug
        if args.debug:
            raise
        print(
            f"error: internal error in the converter ({type(error).__name__}: {error}); "
            "run with --debug for the traceback",
            file=sys.stderr,
        )
        return 1
    for warning in result.warnings:
        print(warning, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
