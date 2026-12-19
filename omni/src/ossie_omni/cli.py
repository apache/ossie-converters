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

"""Command-line interface for the Ossie <-> Omni converter.

    ossie-omni export -i model.yaml -o omni_model/ [--base-view orders] [--dialect SNOWFLAKE]
    ossie-omni import -i omni_model/ [-o model.yaml] [--name my_model] [--topic orders]

    ossie-omni pull --url https://<org>.omni.co --model-id <id> [-o model.yaml]
                    [--scope topics|all|topic] [--topic orders] [--extensions full|none]
    ossie-omni push --url https://<org>.omni.co --model-id <id> -i model.yaml
                    [--save --branch-id <id>] [--on-conflict fail|replace|skip]

`export` converts an Ossie semantic model into an Omni model directory
(model.yaml / relationships.yaml / views/*.view.yaml / topics/*.topic.yaml);
`import` does the reverse. Import with no `-o` writes the Ossie YAML to stdout;
export always needs `-o` (a directory). Conversions that drop information emit
warnings to stderr.

`pull` and `push` ask a running Omni to do the translation, through its own
Ossie endpoints: `pull` fetches a model as an Ossie model, `push` sends one for
Omni to import (a dry run unless `--save`). Both read the API key from the
environment variable OMNI_API_KEY.

`pull` and `push` are the recommended way. `export` and `import` translate the
files offline, in Python; that translation is frozen and gets no new
features.
"""

import argparse
import json
import os
import sys

from ._common import ConversionError, contained_output_path
from .api import fetch_ossie_model, send_ossie_model
from .omni_to_ossie import convert_omni_to_ossie
from .ossie_to_omni import convert_ossie_to_omni


def _build_parser():
    parser = argparse.ArgumentParser(prog="ossie-omni", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    sub.required = True

    exp = sub.add_parser("export", help="Ossie semantic model -> Omni model directory, offline "
                              "(frozen: prefer push)")
    exp.add_argument("-i", "--input", required=True, help="Ossie YAML file")
    exp.add_argument("-o", "--output", required=True,
                     help="output directory for the Omni model files")
    exp.add_argument("-b", "--base-view",
                     help="dataset the generated topic is rooted at "
                          "(default: the FK-sink dataset)")
    exp.add_argument("-d", "--dialect",
                     help="preferred Ossie expression dialect (e.g. SNOWFLAKE); "
                          "defaults to ANSI_SQL with translation from supported SQL dialects")

    imp = sub.add_parser("import", help="Omni model directory -> Ossie semantic model YAML, offline "
                              "(frozen: prefer pull)")
    imp.add_argument("-i", "--input", required=True, help="Omni model directory")
    imp.add_argument("-o", "--output", help="output Ossie YAML file (default: stdout)")
    imp.add_argument("--name", help="Ossie model name (default: the mapped topic's name)")
    imp.add_argument("--topic",
                     help="topic whose description/AI context map onto the Ossie model "
                          "(default: the sole topic, if there is exactly one)")

    def omni(name, help_text, report_help):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--url", required=True,
                         help="the Omni instance, e.g. https://<org>.omni.co")
        cmd.add_argument("--model-id", required=True, help="the Omni model's id")
        cmd.add_argument("--api-key-env", default="OMNI_API_KEY", metavar="NAME",
                         help="environment variable holding the Omni API key "
                              "(default: OMNI_API_KEY)")
        cmd.add_argument("--branch-id", help="work on this branch of the model")
        cmd.add_argument("--report", metavar="FILE", help=report_help)
        return cmd

    pull = omni("pull", "Omni's own export: a model in Omni -> Ossie semantic model",
                "write Omni's export report here as JSON")
    pull.add_argument("-o", "--output", help="output Ossie file (default: stdout)")
    pull.add_argument("--scope", choices=("topics", "all", "topic"),
                      help="which views to export (Omni's default: topics)")
    pull.add_argument("--topic", help="the topic to export, with --scope topic")
    pull.add_argument("--extensions", choices=("full", "none"),
                      help="`none` leaves Omni's own YAML out, for sharing outside "
                           "Omni (Omni's default: full)")
    pull.add_argument("--format", choices=("yaml", "json"),
                      help="format of the Ossie model (Omni's default: yaml)")
    pull.add_argument("--spec-version",
                      help="the Ossie spec version to write (Omni's default: its latest)")

    push = omni("push", "Omni's own import: Ossie semantic model -> a branch in Omni",
                "write Omni's whole answer here as JSON: the files, the report "
                "and the validation issues")
    push.add_argument("-i", "--input", required=True, help="Ossie YAML or JSON file")
    push.add_argument("--save", action="store_true",
                      help="write to the branch (default: a dry run that writes nothing)")
    push.add_argument("--on-conflict", choices=("fail", "replace", "skip"),
                      help="what to do with an object the model already has and "
                           "says something else of (Omni's default: fail)")
    push.add_argument("--topic-name", help="the topic to write when the Ossie model "
                                           "carries none of Omni's own")
    push.add_argument("--base-view", help="that topic's base view")
    push.add_argument("--files", metavar="DIR",
                      help="write the model files Omni composed into this directory")
    return parser


_CONFLICT_CODES = ("import.conflict", "import.view_conflict")


def _api_key(args):
    key = os.environ.get(args.api_key_env, "").strip()
    if not key:
        raise ConversionError(
            f"no Omni API key: the environment variable {args.api_key_env} is not set")
    return key


def _write_json(path, value):
    with open(path, "w") as fh:
        json.dump(value, fh, indent=2)
        fh.write("\n")


def _pull(args):
    answer = fetch_ossie_model(
        args.url, args.model_id, _api_key(args), scope=args.scope, topic=args.topic,
        extensions=args.extensions, fmt=args.format, spec_version=args.spec_version,
        branch_id=args.branch_id)
    report = answer.get("report") or {}
    if args.report:
        _write_json(args.report, report)
    text = answer["ossie_model"]
    if args.output:
        with open(args.output, "w") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    summary = report.get("summary") or {}
    counts = ", ".join(f"{summary[k]} {k}" for k in
                       ("datasets", "fields", "metrics", "relationships") if k in summary)
    print(f"Omni exported {counts or 'the model'}; "
          f"{len(report.get('items') or [])} report item(s), "
          f"{len(report.get('security') or [])} access rule(s) the Ossie model "
          f"does not carry", file=sys.stderr)
    return 0


def _push(args):
    if args.save and not args.branch_id:
        # Omni also accepts a model id that is itself a branch; it says so if not.
        print("Note: --save without --branch-id only works when --model-id is a "
              "branch", file=sys.stderr)
    with open(args.input) as fh:
        ossie_model = fh.read()
    answer = send_ossie_model(
        args.url, args.model_id, _api_key(args), ossie_model, save=args.save,
        branch_id=args.branch_id, on_conflict=args.on_conflict,
        topic_name=args.topic_name, base_view=args.base_view)
    if args.report:
        _write_json(args.report, answer)
    files = answer.get("files") or []
    if args.files:
        named = {f["file_name"]: f["yaml"] for f in files
                 if isinstance(f, dict) and isinstance(f.get("file_name"), str)
                 and isinstance(f.get("yaml"), str)}
        # Resolve every destination first: a name that escapes the directory
        # fails the command before anything is written.
        dests = {name: contained_output_path(args.files, name) for name in named}
        for name, dest in dests.items():
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            with open(dest, "w") as fh:
                fh.write(named[name])
    items = (answer.get("report") or {}).get("items") or []
    left_out = sum(1 for i in items if isinstance(i, dict) and i.get("imported") is False)
    issues = answer.get("validation_issues") or []
    if answer.get("refused"):
        outcome = "Omni refused the import: the model already differs"
    elif answer.get("saved"):
        outcome = f"Omni saved {len(files)} file(s) to the branch"
    elif args.save:
        outcome = "Omni saved nothing: the import changes nothing"
    else:
        outcome = f"Dry run: Omni would write {len(files)} file(s)"
    print(f"{outcome}; {len(items)} report item(s), {left_out} object(s) left out, "
          f"{len(issues)} validation issue(s)", file=sys.stderr)
    if answer.get("refused"):
        # Say which objects differ: without it the refusal cannot be acted on.
        for item in items:
            if isinstance(item, dict) and str(item.get("code", "")) in _CONFLICT_CODES:
                print(f"  {item.get('object', '?')}: {item.get('detail', item['code'])}",
                      file=sys.stderr)
    return 1 if (args.save and answer.get("refused")) else 0


def _read_model_dir(path):
    """Collect every YAML file under an Omni model directory as {relative path:
    text}. Hidden files and non-YAML extensions (except the canonical
    extensionless `model`/`relationships`/`*.view`/`*.topic` names) are skipped."""
    if not os.path.isdir(path):
        raise ConversionError(f"'{path}' is not a directory")
    files = {}
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in sorted(dirnames) if not d.startswith(".")]
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            rel = os.path.relpath(os.path.join(dirpath, fname), path)
            rel = rel.replace(os.sep, "/")
            base = fname.lower()
            if not (base.endswith((".yaml", ".yml", ".view", ".topic"))
                    or base in ("model", "relationships")):
                continue
            with open(os.path.join(dirpath, fname), encoding="utf-8-sig") as fh:
                files[rel] = fh.read()
    return files


def main(argv=None):
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "pull":
            return _pull(args)
        if args.command == "push":
            return _push(args)
        if args.command == "export":
            with open(args.input, encoding="utf-8-sig") as fh:
                ossie_yaml = fh.read()
            files = convert_ossie_to_omni(ossie_yaml, base_view=args.base_view,
                                        dialect=args.dialect)
            # Resolve every destination before writing, so a path that escapes
            # the output directory fails the export without a partial write.
            dests = {rel: contained_output_path(args.output, rel) for rel in files}
            for rel, text in files.items():
                dest = dests[rel]
                os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
                with open(dest, "w", encoding="utf-8") as fh:
                    fh.write(text)
            print(f"Wrote {len(files)} file(s) to {args.output}", file=sys.stderr)
        else:
            files = _read_model_dir(args.input)
            out = convert_omni_to_ossie(files, model_name=args.name, topic=args.topic)
            if args.output:
                with open(args.output, "w", encoding="utf-8") as fh:
                    fh.write(out)
            else:
                sys.stdout.write(out)
    except (ConversionError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
