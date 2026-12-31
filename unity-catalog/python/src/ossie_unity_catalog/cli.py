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

"""The `ossie-unity-catalog` command."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ossie_unity_catalog.bundle import read_bundle, write_bundle
from ossie_unity_catalog.client import UnityCatalogClient, deploy_bundle
from ossie_unity_catalog.convert import (
    convert_ossie_to_turtle,
    convert_ossie_to_unity_catalog,
    convert_unity_catalog_to_ossie,
)
from ossie_unity_catalog.document import dump_yaml
from ossie_unity_catalog.errors import ConversionError, UnityCatalogApiError
from ossie_unity_catalog.options import ConvertOptions
from ossie_unity_catalog.validate import validate_bundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ossie-unity-catalog")
    sub = parser.add_subparsers(dest="command", required=True)

    to_uc = sub.add_parser("to-unity-catalog", help="Convert Ossie to a Unity Catalog bundle")
    _add_input(to_uc)
    to_uc.add_argument("-o", "--output", required=True, type=Path)
    _add_convert_options(to_uc)

    from_uc = sub.add_parser(
        "from-unity-catalog", help="Convert a bundle or Turtle export to Ossie"
    )
    from_uc.add_argument("-i", "--input", required=True, type=Path)
    from_uc.add_argument("-o", "--output", required=True, type=Path)

    turtle = sub.add_parser("export-turtle", help="Export Ossie as Unity Ontology Turtle")
    _add_input(turtle)
    turtle.add_argument("-o", "--output", required=True, type=Path)
    _add_convert_options(turtle)

    deploy = sub.add_parser("deploy", help="Push a bundle to a Unity Catalog server")
    deploy.add_argument("-i", "--input", required=True, type=Path)
    deploy.add_argument("--uri", default="http://localhost:8080")
    deploy.add_argument("--token", default=None)
    deploy.add_argument("--publish", action="store_true")

    pull = sub.add_parser("pull", help="Pull a Turtle export from a Unity Catalog server")
    pull.add_argument("-o", "--output", required=True, type=Path)
    pull.add_argument("--uri", default="http://localhost:8080")
    pull.add_argument("--token", default=None)
    pull.add_argument("--domain", default=None)

    args = parser.parse_args(argv)
    try:
        return _run(args)
    except (ConversionError, UnityCatalogApiError) as error:
        print(str(error), file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    if args.command == "to-unity-catalog":
        result = convert_ossie_to_unity_catalog(
            args.input,
            options=_options(args),
            semantic_model=args.model,
            ontology=args.ontology,
            mapping=args.mapping,
        )
        validate_bundle(result.value)
        write_bundle(result.value, args.output)
        _print_warnings(result)
        return 0
    if args.command == "from-unity-catalog":
        result = convert_unity_catalog_to_ossie(args.input)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(dump_yaml(result.value), encoding="utf-8")
        _print_warnings(result)
        return 0
    if args.command == "export-turtle":
        result = convert_ossie_to_turtle(
            args.input,
            options=_options(args),
            semantic_model=args.model,
            ontology=args.ontology,
            mapping=args.mapping,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(result.value, encoding="utf-8")
        _print_warnings(result)
        return 0
    if args.command == "deploy":
        bundle = read_bundle(args.input)
        client = UnityCatalogClient(args.uri, token=args.token or os.environ.get("UC_TOKEN"))
        deploy_bundle(client, bundle, publish=args.publish)
        return 0
    if args.command == "pull":
        client = UnityCatalogClient(args.uri, token=args.token or os.environ.get("UC_TOKEN"))
        filter_expr = f'domain = "domains/{args.domain}"' if args.domain else None
        turtle = client.export_turtle(filter_expr)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(turtle, encoding="utf-8")
        return 0
    raise ConversionError(f"unknown command {args.command}")


def _add_input(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-i", "--input", required=True, type=Path)
    parser.add_argument("--model", type=Path, default=None)
    parser.add_argument("--ontology", type=Path, default=None)
    parser.add_argument("--mapping", type=Path, default=None)


def _add_convert_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--catalog", default="ossie")
    parser.add_argument("--schema", default=None)
    parser.add_argument("--domain-id", default=None)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--storage-location", default=None)
    parser.add_argument(
        "--include-dataset-tables",
        action="store_true",
        help=(
            "Stub EXTERNAL Parquet tables for dataset sources. Off by default: "
            "metric views read the dataset source tables already in Unity Catalog."
        ),
    )


def _options(args: argparse.Namespace) -> ConvertOptions:
    return ConvertOptions(
        catalog=args.catalog,
        schema=args.schema,
        domain_id=args.domain_id,
        publish=args.publish,
        storage_location=args.storage_location,
        include_dataset_tables=args.include_dataset_tables,
    )


def _print_warnings(result: object) -> None:
    for warning in getattr(result, "warnings", []):
        print(str(warning), file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
