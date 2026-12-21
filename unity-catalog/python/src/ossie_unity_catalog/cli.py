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
    to_uc.add_argument("-i", "--input", required=True, type=Path)
    to_uc.add_argument("-o", "--output", required=True, type=Path)
    _add_convert_options(to_uc)

    from_uc = sub.add_parser("from-unity-catalog", help="Convert a Unity Catalog bundle to Ossie")
    from_uc.add_argument("-i", "--input", required=True, type=Path)
    from_uc.add_argument("-o", "--output", required=True, type=Path)
    from_uc.add_argument(
        "--source-mode",
        choices=("governed", "unpacked"),
        default="governed",
        help=(
            "governed (default) reads the metric view itself; unpacked restores "
            "the underlying tables and expressions for migration"
        ),
    )

    deploy = sub.add_parser("deploy", help="Push a bundle to a Unity Catalog server")
    deploy.add_argument("-i", "--input", required=True, type=Path)
    deploy.add_argument("--uri", default="http://localhost:8080")
    deploy.add_argument("--token", default=None)

    args = parser.parse_args(argv)
    try:
        return _run(args)
    except (ConversionError, UnityCatalogApiError) as error:
        print(str(error), file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    if args.command == "to-unity-catalog":
        result = convert_ossie_to_unity_catalog(args.input, options=_options(args))
        validate_bundle(result.value)
        write_bundle(result.value, args.output)
        _print_warnings(result)
        return 0
    if args.command == "from-unity-catalog":
        result = convert_unity_catalog_to_ossie(args.input, source_mode=args.source_mode)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(dump_yaml(result.value), encoding="utf-8")
        _print_warnings(result)
        return 0
    if args.command == "deploy":
        bundle = read_bundle(args.input)
        client = UnityCatalogClient(args.uri, token=args.token or os.environ.get("UC_TOKEN"))
        deploy_bundle(client, bundle)
        return 0
    raise ConversionError(f"unknown command {args.command}")


def _add_convert_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--catalog", default="ossie")
    parser.add_argument("--schema", default=None)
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
        storage_location=args.storage_location,
        include_dataset_tables=args.include_dataset_tables,
    )


def _print_warnings(result: object) -> None:
    for warning in getattr(result, "warnings", []):
        print(str(warning), file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
