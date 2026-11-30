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

"""Command line entry point for the BigQuery / LookML converter.

Usage:
    ossie-bigquery -i input.yaml -o output.lkml
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from .ossie_to_lookml import OssieConversionError, convert_ossie_to_lookml


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "import":
        return _import_main(argv[1:])
    if argv and argv[0] in ("validate", "parity-plan", "compare"):
        return _acceptance_main(argv[0], argv[1:])
    if argv and argv[0] == "export":
        argv = argv[1:]
    parser = argparse.ArgumentParser(
        description="Convert Ossie YAML semantic model to LookML (Looker / BigQuery)"
    )
    parser.add_argument(
        "-i", "--input", required=True, help="Path to the Ossie YAML input file"
    )
    parser.add_argument(
        "-o", "--output", required=True, help="Path to write the LookML output"
    )
    args = parser.parse_args(argv)

    try:
        with open(args.input, "r") as f:
            ossie_yaml_str = f.read()
        lookml_str = convert_ossie_to_lookml(ossie_yaml_str)
        with open(args.output, "w") as f:
            f.write(lookml_str)
    except (OssieConversionError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Converted {args.input} -> {args.output}")
    return 0


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _import_main(argv):
    from .lookml_to_ossie import analyze_lookml, load_lookml_config, LookMLConversionError

    parser = argparse.ArgumentParser(description="Import a LookML BigQuery project into Ossie, strictly by default.")
    parser.add_argument("-i", "--input", required=True, type=Path, help="Project directory or LookML file")
    parser.add_argument("-o", "--output", required=True, type=Path, help="Output Ossie YAML")
    parser.add_argument("--model", help="Looker model filename without .model.lkml")
    parser.add_argument("--explore", help="Explore to convert; required when several are available")
    parser.add_argument("--name", help="Output semantic model name")
    parser.add_argument("--query-timezone", help="IANA timezone used by the source Looker queries")
    parser.add_argument("--database-timezone", help="IANA timezone for civil source timestamps/convert_tz: no")
    parser.add_argument("--config", type=Path, help="TOML configuration; explicit timezone flags take precedence")
    parser.add_argument("--allow-partial", action="store_true", help="Write partial output with blocking diagnostics; exits 2")
    parser.add_argument("--report", type=Path, help="JSON report path; defaults to <output>.report.json")
    args = parser.parse_args(argv)
    report = args.report or args.output.with_name(args.output.name + ".report.json")
    try:
        config = None
        if args.config is not None:
            config_path = args.config.resolve(strict=True)
            if config_path in (args.output.resolve(), report.resolve()):
                raise OssieConversionError("Output/report paths must not overwrite the configuration file.")
            config = load_lookml_config(config_path)
        root = args.input.resolve(strict=True)
        candidates = (sorted([*root.rglob("*.lkml"), *root.rglob("*.dashboard.lookml")])
                      if root.is_dir() else [root])
        base = root if root.is_dir() else root.parent
        files = {}
        for path in candidates:
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(base):
                raise OssieConversionError(f"Input file escapes the project root: {path}")
            if resolved in (args.output.resolve(), report.resolve()):
                raise OssieConversionError("Output/report paths must not overwrite LookML input.")
            files[path.relative_to(base).as_posix()] = path.read_text(encoding="utf-8-sig")
        if args.output.resolve() == report.resolve():
            raise OssieConversionError("Output and report paths must differ.")
        result = analyze_lookml(files, model=args.model, explore=args.explore, model_name=args.name,
                               query_timezone=args.query_timezone, database_timezone=args.database_timezone,
                               config=config)
        payload = {**result.report(), "output_path": str(args.output), "output_written": False}
        _atomic_write(report, json.dumps(payload, indent=2) + "\n")
        output = result.to_yaml(allow_partial=args.allow_partial)
        _atomic_write(args.output, output)
        payload["output_written"] = True
        _atomic_write(report, json.dumps(payload, indent=2) + "\n")
    except (OSError, UnicodeError, OssieConversionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if isinstance(exc, LookMLConversionError):
            print(f"Full conversion report: {report}. No output was written.", file=sys.stderr)
        return 1
    if not result.complete:
        print(f"Partial conversion: {args.output}. Blocking gaps remain; see {report}.", file=sys.stderr)
        return 2
    print(f"Converted {args.input} -> {args.output}; report: {report}")
    return 0


def _acceptance_main(action, argv):
    import sqlglot
    import yaml

    from .lookml_parity import compare_results, load_json, plan_parity
    from .lookml_validation import ValidationInputError, assess_model

    parser = argparse.ArgumentParser(description=f"Offline {action}; no Looker or warehouse connections.")
    parser.add_argument("-i", "--input", type=Path, required=True, help="Converted Ossie YAML")
    parser.add_argument("-o", "--output", type=Path, required=True, help="JSON report or query-plan output")
    if action == "validate":
        parser.add_argument("--schema", type=Path, help="Exact-source schema snapshot JSON")
        parser.add_argument("--evidence", type=Path, help="Full-scan key/relationship evidence JSON")
    else:
        parser.add_argument("--suite", type=Path, required=True, help="Parity suite JSON")
        if action == "compare":
            parser.add_argument("--source-results", type=Path, required=True, help="Raw Looker result snapshots")
            parser.add_argument("--target-results", type=Path, required=True, help="Raw target result snapshots")
    args = parser.parse_args(argv)
    try:
        inputs = [value for key, value in vars(args).items() if key != "output" and isinstance(value, Path)]
        if args.output.resolve() in {path.resolve() for path in inputs}:
            raise ValidationInputError("Report/plan must not overwrite an input file.")
        document = yaml.safe_load(args.input.read_text(encoding="utf-8-sig"))
        if not isinstance(document, dict) or not isinstance(document.get("datasets"), list):
            raise ValidationInputError("Expected converted Ossie YAML with datasets.")
        if action == "validate":
            result = assess_model(document, load_json(args.schema) if args.schema else None,
                                  load_json(args.evidence) if args.evidence else None)
        else:
            suite = load_json(args.suite)
            result = (plan_parity(document, suite) if action == "parity-plan" else
                      compare_results(document, suite, load_json(args.source_results), load_json(args.target_results)))
        _atomic_write(args.output, json.dumps(result, indent=2, allow_nan=False) + "\n")
    except (OssieConversionError, OSError, UnicodeError, yaml.YAMLError,
            json.JSONDecodeError, sqlglot.errors.SqlglotError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if action != "parity-plan" and not result["passed"]:
        print(f"Acceptance gaps remain; see {args.output}. No live checks were executed.", file=sys.stderr)
        return 1
    print(f"{'Plan written' if action == 'parity-plan' else 'Supplied evidence checks passed'}: "
          f"{args.output}. No live checks were executed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
