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

"""Command line interface for offline Hologres conversion."""

import argparse
import sys
import warnings
from pathlib import Path

import yaml
from ossie import OssieSemanticModel
from ossie._loading import UniqueKeyLoader
from sqlglot.errors import SqlglotError

from . import hologres_to_ossie, ossie_to_hologres, render_ddl


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ossie-hologres", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    read = commands.add_parser("hologres-to-ossie", help="Import model_yaml into Ossie")
    write = commands.add_parser("ossie-to-hologres", help="Export Ossie to DDL or model YAML")
    for command in (read, write):
        command.add_argument("-i", "--input", type=Path, required=True)
        command.add_argument("-o", "--output", type=Path, required=True)
    write.add_argument("--format", choices=["ddl", "yaml"], default="ddl", help="Default: ddl")
    write.add_argument("--schema", help="Schema for the new view (DDL only)")
    args = parser.parse_args(argv)
    try:
        source = args.input.read_text(encoding="utf-8-sig")
        with warnings.catch_warnings(record=True) as notices:
            if args.command == "hologres-to-ossie":
                doc = hologres_to_ossie(yaml.load(source, Loader=UniqueKeyLoader))
                output = OssieSemanticModel.model_validate(doc).to_ossie_yaml()
            else:
                if args.schema is not None and args.format != "ddl":
                    parser.error("--schema requires --format ddl")
                doc = OssieSemanticModel.from_ossie_yaml(source)
                native = ossie_to_hologres(
                    doc.model_dump(mode="json", by_alias=True, exclude_none=True)
                )
                if args.format == "ddl":
                    output = render_ddl(native, schema=args.schema)
                else:
                    output = yaml.safe_dump(native, sort_keys=False, allow_unicode=True)
        for notice in notices:
            print(f"warning: {notice.message}", file=sys.stderr)
        args.output.write_text(output, encoding="utf-8")
    except (OSError, ValueError, yaml.YAMLError, SqlglotError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
