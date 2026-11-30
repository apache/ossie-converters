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

"""Command-line interface for the Microsoft Power BI <-> Apache Ossie converter.

    ossie-microsoft import -i model.bim   [-o model.yaml]
    ossie-microsoft import -i Report.pbip [-o model.yaml]
    ossie-microsoft export -i model.yaml  [-o model.bim]
    ossie-microsoft export -i model.yaml --pbit --template blank.pbit -o model.pbit

With no ``-o``, text output is written to stdout. PBIT/PBIP require ``-o``.

Every construct the converter cannot carry across faithfully is reported on stderr, so
the log is a complete account of what a conversion changed, skipped or could not
represent. ``--strict`` turns any such report into a non-zero exit, which is the useful
mode in a pipeline that must not silently degrade a model.
"""

import argparse
import json
import logging
import sys
import warnings
from pathlib import Path

import yaml

from ._common import LOGGER, ConversionError
from .ossie_to_semantic_model import convert_ossie_to_semantic_model
from .pbip import import_powerbi_project, reraise_tom_load_failure
from .pbip_export import write_pbip_from_bim, write_pbip_project
from .pbit import _check_paths, write_pbit_from_bim
from .semantic_model_to_ossie import convert_semantic_model_to_ossie
from .tom import TomUnavailableError


class _CountingHandler(logging.Handler):
    """Counts reported conversion issues so the CLI can summarize and exit on them.

    Conversion issues are reported at WARNING and above. Lower records (such as the
    DEBUG list of TMDL documents a project import loads) reach this handler when the
    package logger is set to DEBUG; they are not issues, so the handler's level skips
    them and a clean conversion still passes --strict."""

    def __init__(self, quiet):
        super().__init__(level=logging.WARNING)
        self.count = 0
        self.quiet = quiet

    def emit(self, record):
        self.count += 1
        if not self.quiet:
            print(record.getMessage(), file=sys.stderr)


def _add_common_flags(parser, suppress):
    """Add the flags shared by the root parser and every subcommand.

    `suppress` is used for the subcommand copies: without it argparse would write the
    subparser's own default over a value the root parser already parsed, so
    `--strict` before the subcommand would be silently ignored.
    """
    default = argparse.SUPPRESS if suppress else False
    parser.add_argument(
        "--strict",
        action="store_true",
        default=default,
        help="exit non-zero if anything could not be converted faithfully",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=default,
        help="suppress the report of constructs that could not be converted",
    )


def _build_parser():
    # The flags are accepted both before and after the subcommand, because that is where
    # people actually type them.
    sub_flags = argparse.ArgumentParser(add_help=False)
    _add_common_flags(sub_flags, suppress=True)

    parser = argparse.ArgumentParser(
        prog="ossie-microsoft",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_flags(parser, suppress=False)
    sub = parser.add_subparsers(dest="command")
    sub.required = True

    imp = sub.add_parser(
        "import",
        parents=[sub_flags],
        help="Power BI semantic model -> Apache Ossie semantic model",
    )
    imp.add_argument(
        "-i",
        "--input",
        required=True,
        help="model.bim, a .pbip file, a .SemanticModel folder, or its definition folder",
    )
    imp.add_argument("-o", "--output", help="output Apache Ossie YAML (default: stdout)")
    imp.add_argument(
        "--translate-dax",
        action="store_true",
        default=False,
        help="translate DAX measures to OSSIE_SQL_2026 where the translation is exact "
        "(see _dax_to_sql), keeping the original DAX as a fallback (default: off, keep DAX only)",
    )

    exp = sub.add_parser(
        "export",
        parents=[sub_flags],
        help="Apache Ossie semantic model -> Power BI semantic model (TMSL model.bim)",
    )
    exp.add_argument(
        "-i", "--input", required=True,
        help="Apache Ossie YAML file (or model.bim with --pbip/--pbit)",
    )
    exp.add_argument("-o", "--output", help="output path (text output defaults to stdout)")
    formats = exp.add_mutually_exclusive_group()
    formats.add_argument(
        "--pbip",
        action="store_true",
        help="write a Power BI Project folder (.pbip, .SemanticModel, .Report) into the "
        "directory given by -o instead of a model.bim file; -i may also be a model.bim",
    )
    formats.add_argument(
        "--pbit", action="store_true",
        help="experimentally package the model in a blank Desktop PBIT shell; "
        "requires --template and -o <output.pbit>; does not certify Desktop compatibility",
    )
    exp.add_argument("--template", help="Desktop-exported blank-report .pbit shell for --pbit")
    return parser


def _run_import(args):
    path = Path(args.input)
    if path.is_dir() or path.suffix.lower() == ".pbip":
        return import_powerbi_project(path, translate_dax=args.translate_dax)
    text = path.read_text(encoding="utf-8-sig")
    stripped = text.lstrip("\ufeff").lstrip()
    if path.suffix.lower() == ".bim" or stripped.startswith("{"):
        return convert_semantic_model_to_ossie(
            json.loads(stripped), translate_dax=args.translate_dax
        )
    try:
        return convert_semantic_model_to_ossie(text, translate_dax=args.translate_dax)
    except Exception as exc:
        reraise_tom_load_failure(exc)


def _run_export(args):
    with open(args.input, encoding="utf-8-sig") as fh:
        ossie_yaml = fh.read()
    # Power BI writes model.bim as UTF-8 JSON with non-ASCII characters left as-is.
    return json.dumps(
        convert_ossie_to_semantic_model(ossie_yaml), indent=2, ensure_ascii=False
    ) + "\n"


def _run_export_pbip(args):
    if not args.output:
        raise ConversionError("--pbip needs -o <output directory>")
    with open(args.input, encoding="utf-8-sig") as fh:
        text = fh.read()
    if Path(args.input).suffix.lower() == ".bim":
        pbip = write_pbip_from_bim(json.loads(text), args.output)
    else:
        pbip = write_pbip_project(text, args.output)
    print(f"Power BI project: {pbip}")
    return 0


def _run_export_pbit(args, counter):
    if not args.output or not args.template:
        raise ConversionError("--pbit needs --template <blank.pbit> and -o <output.pbit>")
    _check_paths(Path(args.output), Path(args.input), Path(args.template))
    if Path(args.input).suffix.lower() == ".bim":
        bim = Path(args.input)
    else:
        bim = convert_ossie_to_semantic_model(Path(args.input).read_text(encoding="utf-8-sig"))
        if args.strict and counter.count:
            return
    result = write_pbit_from_bim(bim, args.output, template=args.template)
    print(f"Power BI template (Desktop acceptance required): {result}")


def main(argv=None):
    args = _build_parser().parse_args(argv)
    handler = _run_import if args.command == "import" else _run_export

    # Each lossy step is reported through both `warnings` and the logger. For a command
    # line the log is the better channel -- it is ordered with respect to the rest of the
    # output and carries no file/line noise -- so the warning channel is silenced here to
    # stop every message being printed twice.
    counter = _CountingHandler(args.quiet)
    LOGGER.addHandler(counter)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            if args.command == "export" and args.template and not args.pbit:
                raise ConversionError("--template requires --pbit")
            if args.command == "export" and args.pbit:
                _run_export_pbit(args, counter)
            elif args.command == "export" and args.pbip:
                _run_export_pbip(args)
            else:
                out = handler(args)
                if args.output:
                    with open(args.output, "w", encoding="utf-8") as fh:
                        fh.write(out)
                else:
                    sys.stdout.write(out)
    except (
        ConversionError, TypeError, ValueError, OSError, yaml.YAMLError, TomUnavailableError,
    ) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        LOGGER.removeHandler(counter)

    if counter.count and not args.quiet:
        print(
            f"{counter.count} construct(s) could not be converted faithfully; "
            "see the messages above.",
            file=sys.stderr,
        )
    return 1 if args.strict and counter.count else 0


if __name__ == "__main__":
    sys.exit(main())
