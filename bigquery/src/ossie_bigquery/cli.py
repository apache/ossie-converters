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

"""Command line entry point for the BigQuery converter.

Usage::

    ossie-bigquery bigquery-to-ossie -i graph.sql -o model.yaml
    ossie-bigquery ossie-to-bigquery -i model.yaml -o graph.sql
    ossie-bigquery ossie-to-lookml -i model.yaml -o model.lkml

The original bare ``-i``/``-o`` form remains an Ossie-to-LookML alias.
"""

import argparse
import sys

from .bigquery_to_ossie import BigQueryConversionError, convert_bigquery_to_ossie
from .ossie_to_bigquery import convert_ossie_to_bigquery
from .ossie_to_lookml import OssieConversionError, convert_ossie_to_lookml

BIGQUERY_TO_OSSIE = "bigquery-to-ossie"
OSSIE_TO_BIGQUERY = "ossie-to-bigquery"
OSSIE_TO_LOOKML = "ossie-to-lookml"


def _run(convert, error_type, input_path, output_path):
    try:
        with open(input_path, "r", encoding="utf-8-sig") as source_file:
            source = source_file.read()
        output = convert(source)
        with open(output_path, "w", encoding="utf-8") as output_file:
            output_file.write(output)
    except (error_type, OSError, UnicodeDecodeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
    print(f"Converted {input_path} -> {output_path}")


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="ossie-bigquery",
        description="Convert between BigQuery Property Graph DDL and Ossie/LookML.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    bigquery_to_ossie = subparsers.add_parser(
        BIGQUERY_TO_OSSIE,
        help="Import BigQuery Property Graph DDL into Ossie YAML",
    )
    bigquery_to_ossie.add_argument(
        "-i", "--input", required=True, metavar="FILE",
        help="Path to a BigQuery CREATE PROPERTY GRAPH DDL file",
    )
    bigquery_to_ossie.add_argument(
        "-o", "--output", required=True, metavar="FILE",
        help="Path to write the Ossie YAML output",
    )

    ossie_to_bigquery = subparsers.add_parser(
        OSSIE_TO_BIGQUERY,
        help="Export Ossie YAML to BigQuery Property Graph DDL",
    )
    ossie_to_bigquery.add_argument(
        "-i", "--input", required=True, metavar="FILE",
        help="Path to the Ossie YAML input file",
    )
    ossie_to_bigquery.add_argument(
        "-o", "--output", required=True, metavar="FILE",
        help="Path to write the BigQuery DDL output",
    )
    ossie_to_bigquery.add_argument(
        "--graph-name", metavar="PROJECT.DATASET.GRAPH",
        help="Override the graph name (defaults to the Ossie model name)",
    )
    ossie_to_bigquery.add_argument(
        "--or-replace", action="store_true",
        help="Replace an existing graph (the default is CREATE without replacement)",
    )

    ossie_to_lookml = subparsers.add_parser(
        OSSIE_TO_LOOKML,
        help="Export Ossie YAML to LookML",
    )
    ossie_to_lookml.add_argument(
        "-i", "--input", required=True, metavar="FILE",
        help="Path to the Ossie YAML input file",
    )
    ossie_to_lookml.add_argument(
        "-o", "--output", required=True, metavar="FILE",
        help="Path to write the LookML output",
    )
    return parser


def _normalize(argv):
    """Keep the existing bare invocation working as the export alias."""
    if argv and argv[0].startswith("-") and argv[0] not in ("-h", "--help"):
        return [OSSIE_TO_LOOKML, *argv]
    return argv


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    args = _build_parser().parse_args(_normalize(argv))
    if args.command == BIGQUERY_TO_OSSIE:
        _run(
            convert_bigquery_to_ossie,
            BigQueryConversionError,
            args.input,
            args.output,
        )
    elif args.command == OSSIE_TO_BIGQUERY:
        _run(
            lambda source: convert_ossie_to_bigquery(
                source, graph_name=args.graph_name, or_replace=args.or_replace
            ),
            OssieConversionError,
            args.input,
            args.output,
        )
    else:
        _run(
            convert_ossie_to_lookml,
            OssieConversionError,
            args.input,
            args.output,
        )


if __name__ == "__main__":
    main()
