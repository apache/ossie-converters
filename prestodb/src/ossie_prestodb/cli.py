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

"""Generate a UTF-8 DDL file and report conversions and omissions to stderr."""

import argparse
import os
import stat
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from ossie.models import OssieSemanticModel

from .exporter import export_views
from .query import compile_query


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-i", "--input", required=True, type=Path)
    parser.add_argument("-o", "--output", required=True, type=Path)
    parser.add_argument("--catalog", required=True, help="Destination catalog name")
    parser.add_argument("--schema", required=True, help="Destination schema name")
    parser.add_argument("--source-catalog", help="Default catalog for unqualified source names")
    parser.add_argument("--source-schema", help="Default schema for one-part source names")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check-types",
        action="store_true",
        help="Write read-only Decimal type checks for the source catalog",
    )
    mode.add_argument("--query", type=Path, help="Compile a joined Ossie AGG query over the exported views")
    args = parser.parse_args(argv)
    try:
        if args.input.resolve() == args.output.resolve():
            raise ValueError("input and output paths must differ")
        model = OssieSemanticModel.from_ossie_yaml(args.input.read_text(encoding="utf-8-sig"))
        if args.query and args.query.resolve() == args.output.resolve():
            raise ValueError("query and output paths must differ")
        if args.query:
            sql = compile_query(model, args.query.read_text(encoding="utf-8-sig"), args.catalog, args.schema)
            notes = ()
        else:
            result = export_views(
                model,
                args.catalog,
                args.schema,
                source_catalog=args.source_catalog,
                source_schema=args.source_schema,
                check_types=args.check_types,
            )
            sql, notes = result.ddl, result.diagnostics
        # Publish only after all datasets passed validation and the full write succeeded.
        with TemporaryDirectory(dir=args.output.parent) as directory:
            staging = Path(directory) / "views.sql"
            staging.write_text(sql, encoding="utf-8")
            try:
                mode = args.output.lstat().st_mode
            except FileNotFoundError:
                pass  # New outputs keep the permissions set by the umask.
            else:
                if stat.S_ISREG(mode):
                    staging.chmod(mode & 0o777)
            os.replace(staging, args.output)
    except (OSError, ValueError, yaml.YAMLError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    for note in notes:
        print(note, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
