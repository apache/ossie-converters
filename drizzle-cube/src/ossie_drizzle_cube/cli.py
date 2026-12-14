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

"""Runs the ``drizzle-cube ossie`` commands from the pinned npm package.

drizzle-cube models are TypeScript modules, and the converter is the
``drizzle-cube`` npm package (see ``package.json``). This wrapper gives it the
repository's command shape:

* ``import`` reads drizzle-cube cubes and writes an Ossie document
  (``drizzle-cube ossie export``).
* ``export`` reads an Ossie document and writes drizzle-cube cubes
  (``drizzle-cube ossie import``).

drizzle-cube names its commands from its own side, so they read the other way
round. Warnings from drizzle-cube go to stderr unchanged.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

# The converter project: package.json, package-lock.json and node_modules.
PROJECT = Path(__file__).resolve().parents[2]
NODE_MODULES = PROJECT / "node_modules"
CLI = NODE_MODULES / "drizzle-cube" / "dist" / "cli" / "index.cjs"


class SetupError(Exception):
    """The Node.js toolchain or the npm packages are missing."""


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        raise SetupError("node is not on PATH; install Node.js 20 or later.")
    if not CLI.is_file() or not (NODE_MODULES / "tsx").is_dir():
        raise SetupError(
            f"the drizzle-cube npm packages are not installed in {PROJECT}; "
            "run `ossie-drizzle-cube setup` (or `npm ci` there) first."
        )
    return node


def _run(arguments: List[str]) -> int:
    # tsx is resolved from the working directory, so run from the converter project.
    # Every path argument is absolute.
    return subprocess.run([_node(), "--import", "tsx", str(CLI), *arguments], cwd=PROJECT).returncode


def _setup(_: argparse.Namespace) -> int:
    npm = shutil.which("npm")
    if npm is None:
        raise SetupError("npm is not on PATH; install Node.js 20 or later.")
    return subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=PROJECT).returncode


def _model_name(path: Path) -> str:
    stem = path.name if path.is_dir() else path.stem
    name = "".join(c if c.isalnum() else "_" for c in stem.lower()).strip("_")
    return name or "drizzle_cube_model"


def _import(args: argparse.Namespace) -> int:
    """drizzle-cube cubes -> Ossie document."""
    source = Path(args.input).resolve()
    if source.is_dir():
        directory, module = source, Path("index.ts")
    elif source.is_file():
        directory, module = source.parent, Path(source.name)
    else:
        raise SetupError(f"{source} does not exist")
    if not (directory / module).is_file():
        raise SetupError(f"{directory / module} does not exist; pass the module that exports the cubes")
    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # The cubes import drizzle-orm and drizzle-cube. Load a copy of the model
    # next to this project's node_modules so that they resolve wherever the
    # model lives, and so the input directory is never written to.
    with tempfile.TemporaryDirectory(prefix="ossie-drizzle-cube-") as temp:
        copy = Path(temp) / "model"
        shutil.copytree(directory, copy, ignore=shutil.ignore_patterns("node_modules"))
        os.symlink(NODE_MODULES, Path(temp) / "node_modules", target_is_directory=True)
        command = [
            "ossie", "export",
            "--cubes", str(copy / module),
            "--engine", args.engine,
            "--name", args.name or _model_name(source),
            "--format", args.format,
            "-o", str(output),
        ]
        if args.export:
            command += ["--export", args.export]
        if args.description:
            command += ["--description", args.description]
        if args.security_context:
            command += ["--security-context", args.security_context]
        return _run(command)


def _export(args: argparse.Namespace) -> int:
    """Ossie document -> drizzle-cube cubes."""
    command = [
        "ossie", "import",
        "-i", str(Path(args.input).resolve()),
        "--dialect", "postgres",
        "--out", str(Path(args.output).resolve()),
    ]
    if args.security_column or args.security_context:
        if not (args.security_column and args.security_context):
            raise SetupError("--security-column and --security-context go together")
        command += ["--security-column", args.security_column, "--security-context", args.security_context]
    if args.force:
        command.append("--force")
    return _run(command)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ossie-drizzle-cube",
        description="Convert between Apache Ossie and drizzle-cube with the pinned drizzle-cube CLI.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    setup = commands.add_parser("setup", help="install the pinned npm packages (npm ci)")
    setup.set_defaults(run=_setup)

    to_ossie = commands.add_parser("import", help="drizzle-cube cubes -> Ossie")
    to_ossie.add_argument("-i", "--input", required=True,
                          help="directory with an index.ts that exports allCubes, or the module itself")
    to_ossie.add_argument("-o", "--output", required=True, help="Ossie document to write")
    to_ossie.add_argument("--name", help="Ossie model name (default: the input's name)")
    to_ossie.add_argument("--description", help="Ossie model description")
    to_ossie.add_argument("--engine", default="postgres",
                          choices=["postgres", "mysql", "sqlite", "singlestore", "duckdb", "databend", "snowflake"],
                          help="Drizzle dialect used to render SQL (default: postgres)")
    to_ossie.add_argument("--export", help="named export holding the cubes (default: allCubes, then default)")
    to_ossie.add_argument("--security-context", help="JSON security context for the cubes' sql(), e.g. '{\"organisationId\":1}'")
    to_ossie.add_argument("--format", choices=["yaml", "json"], default="yaml")
    to_ossie.set_defaults(run=_import)

    to_cubes = commands.add_parser("export", help="Ossie -> drizzle-cube cubes (Postgres)")
    to_cubes.add_argument("-i", "--input", required=True, help="Ossie YAML or JSON document")
    to_cubes.add_argument("-o", "--output", required=True, help="directory for schema.ts, cubes/ and index.ts")
    to_cubes.add_argument("--security-column", help="column holding the tenant id")
    to_cubes.add_argument("--security-context", help="security context property matched against it")
    to_cubes.add_argument("--force", action="store_true", help="overwrite files drizzle-cube did not generate")
    to_cubes.set_defaults(run=_export)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except SetupError as error:
        print(f"ossie-drizzle-cube: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
