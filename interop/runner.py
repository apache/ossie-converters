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

"""Execute an ordered matrix without hiding failed setup or empty conversions."""

import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .bindings import check_bindings
from .checks import (
    ContentError,
    Validator,
    compare_inventory,
    inventory,
    meaningful_ossie,
    native_content,
)
from .contracts import (
    check_document,
    check_export_refusal,
    check_lookml_portable_sql,
    check_metric_view_chain,
    check_native_sources,
)
from .execution import diagnostics, has_degradation, run_command, succeeded
from .manifest import Manifest, UniqueLoader, expand
from . import portability_execution
from .portability import GRADER, as_dict, diagnostics_text, load_grader


def _result(grade="OK", reason=""):
    return {"grade": grade, "reason": reason, "commands": [], "diagnostics": []}


def _skip(result, reason, *, declared=False, because=None):
    result.update(
        grade="SKIP",
        reason=reason,
        expected_skip=declared
        or bool(
            because
            and because["grade"] == "SKIP"
            and because.get("expected_skip", False)
        ),
    )
    return result


def _import_unavailable(converter):
    if converter.import_skip:
        return converter.import_skip
    missing = [
        str(path) for path in converter.import_requires_files if not path.is_file()
    ]
    return (
        "missing import prerequisite file(s): " + ", ".join(missing)
        if missing
        else None
    )


def _revision(path):
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _dirty(path):
    result = subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    return bool(result.stdout) if result.returncode == 0 else None


def _uv_version(executable):
    """Return (version, error) for a uv executable, without trusting its name."""
    result = subprocess.run(
        [executable, "--version"], capture_output=True, text=True, check=False
    )
    match = re.search(r"(\d+\.\d+(?:\.\d+)?)", result.stdout or result.stderr)
    if result.returncode != 0 or match is None:
        return None, (result.stderr or result.stdout or "").strip()
    return match.group(1), None


def _required_uv_version(converter):
    """Read tool.uv.required-version from the converter's pyproject, if declared."""
    pyproject = converter.cwd / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return data.get("tool", {}).get("uv", {}).get("required-version")


def _satisfies(version, requirement):
    """Evaluate a uv `required-version` clause (e.g. `>=0.9.0`) against a version."""
    match = re.fullmatch(r"\s*(>=|>|<=|<|==)?\s*(\d+(?:\.\d+)*)\s*", requirement or "")
    if match is None:
        return None
    operator, required = match.group(1) or ">=", tuple(
        int(part) for part in match.group(2).split(".")
    )
    actual = tuple(int(part) for part in version.split("."))
    width = max(len(actual), len(required))
    actual += (0,) * (width - len(actual))
    required += (0,) * (width - len(required))
    return {
        ">=": actual >= required,
        ">": actual > required,
        "<=": actual <= required,
        "<": actual < required,
        "==": actual == required,
    }[operator]


class Runner:
    def __init__(
        self,
        root: Path,
        manifest: Manifest,
        output: Path,
        *,
        timeout=600,
        prepare=True,
        native=False,
    ):
        self.root, self.manifest, self.output = root, manifest, output
        self.timeout, self.prepare_enabled, self.native = timeout, prepare, native
        self.validator = Validator(root)
        self._uv_probe = None
        self.report = {
            "schema_version": 1,
            "metadata": {
                "started_at": datetime.now(timezone.utc).isoformat(),
                "repo_commit": _revision(root),
                "ossie_commit": _revision(root / "ossie"),
                "repo_dirty": _dirty(root),
                "ossie_dirty": _dirty(root / "ossie"),
                "converters": list(manifest.converters),
                "timeout_seconds": timeout,
                "preparation_enabled": prepare,
                "native_gates_enabled": native,
            },
            "capabilities": {
                name: {
                    "import": converter.skip
                    or _import_unavailable(converter)
                    or "supported",
                    "export": converter.skip or "supported",
                    "roundtrip": converter.skip
                    or converter.roundtrip_skip
                    or _import_unavailable(converter)
                    or "supported",
                }
                for name, converter in manifest.converters.items()
            },
            "preparations": {},
            "sources": [],
            "cases": [],
            "regressions": [],
            "document_regressions": [],
            "chains": [],
            "portability": [],
            "harness_errors": [],
        }

    def command(self, result, command, cwd, evidence, converter):
        print(f"  {evidence.relative_to(self.output)}", flush=True)
        stage = run_command(command, cwd, evidence, self.timeout)
        result["commands"].append(stage)
        for diagnostic in diagnostics(stage, converter):
            result["diagnostics"].append(
                {**diagnostic, "stage": str(evidence.relative_to(self.output))}
            )
        return stage

    def prepare(self, converter):
        result = _result()
        if converter.skip:
            return _skip(result, converter.skip, declared=True)
        needed = ["uv"] if converter.toolchain == "uv" else ["mvn", "java"]
        if not self.prepare_enabled and converter.toolchain == "maven":
            needed = ["java"]
        missing = [name for name in needed if not shutil.which(name)]
        if missing:
            result.update(
                grade="SKIP",
                reason=f"missing toolchain executable(s): {', '.join(missing)}",
            )
            return result
        if converter.toolchain == "uv":
            # A stale uv earlier on PATH makes every converter fail with uv's own
            # required-version refusal, which reads like a broken matrix rather
            # than an environment problem. Probe the resolved executable once and
            # report the path, the version and the requirement that rejected it.
            if self._uv_probe is None:
                executable = shutil.which("uv")
                version, error = _uv_version(executable)
                self._uv_probe = (executable, version, error)
            executable, version, error = self._uv_probe
            required = _required_uv_version(converter)
            satisfied = (
                _satisfies(version, required)
                if version is not None and required is not None
                else True
            )
            if version is None or satisfied is False:
                reason = (
                    f"uv at {executable} is {version or 'unusable'}"
                    + (f" ({error})" if error else "")
                    + (
                        f"; {converter.name}/pyproject.toml requires {required}"
                        if required
                        else ""
                    )
                )
                result.update(grade="SKIP", reason=reason)
                return result
        if converter.toolchain == "maven":
            stage = self.command(
                result,
                ["java", "-version"],
                converter.cwd,
                self.output / "preparations" / converter.name / "java",
                converter.name,
            )
            text = "".join(Path(stage[key]).read_text() for key in ("stdout", "stderr"))
            version = re.search(r'version\s+"(\d+)', text)
            if not succeeded(stage) or not version or int(version.group(1)) < 21:
                result.update(
                    grade="SKIP", reason="requires a working Java 21+ runtime on PATH"
                )
                return result
        if self.prepare_enabled:
            stage = self.command(
                result,
                expand(converter.prepare, self.root),
                converter.cwd,
                self.output / "preparations" / converter.name / "prepare",
                converter.name,
            )
            if not succeeded(stage):
                result.update(
                    grade="FAIL",
                    reason=stage["error"] or "dependency preparation failed; see logs",
                )
        return result

    def validate(self, result, path):
        data, validation = self.validator.validate(path)
        result["validation"] = validation
        if validation["errors"]:
            result.update(grade="FAIL", reason="Ossie validation failed")
            return None
        result["inventory"] = inventory(data)
        if not meaningful_ossie(data):
            result.update(
                grade="EMPTY", reason="Ossie document contains no fields or metrics"
            )
            return None
        return data

    def source(self, owner, fixture, path):
        source_id = f"{owner}--{fixture}"
        result = {
            **_result(),
            "id": source_id,
            "owner": owner,
            "fixture": fixture,
            "input": str(path),
            "ossie": str(self.output / "sources" / source_id / "model.yaml"),
        }
        target = Path(result["ossie"])
        target.parent.mkdir(parents=True)
        if owner == "canonical":
            shutil.copyfile(path, target)
        else:
            preparation = self.report["preparations"][owner]
            if preparation["grade"] != "OK":
                _skip(
                    result,
                    f"source preparation {preparation['grade']}: {preparation['reason']}",
                    because=preparation,
                )
                return result, None
            converter = self.manifest.converters[owner]
            unavailable = _import_unavailable(converter)
            if unavailable:
                _skip(result, unavailable, declared=bool(converter.import_skip))
                return result, None
            stage = self.command(
                result,
                expand(converter.import_command, self.root, path, target),
                converter.cwd,
                target.parent / "import",
                owner,
            )
            if not succeeded(stage):
                result.update(
                    grade="FAIL",
                    reason=stage["error"] or "source import failed; see logs",
                )
                return result, None
            if not target.is_file() or not target.stat().st_size:
                result.update(
                    grade="EMPTY", reason="source import produced no Ossie document"
                )
                return result, None
        data = self.validate(result, target)
        if data is not None and (
            has_degradation(result["diagnostics"]) or result["validation"]["warnings"]
        ):
            result.update(
                grade="LOSSY",
                reason="source import or validation reported degradation; see diagnostics",
            )
        return result, data

    def native_gate(self, converter, path, content, evidence):
        result = _result("SKIP", "native gates not requested (use --native)")
        if not self.native:
            return result
        gate = converter.native_gate
        if not gate:
            result["reason"] = "no native gate registered"
            return result
        if not os.environ.get(gate["requires_env"]):
            result["reason"] = (
                f"missing native-gate environment variable: {gate['requires_env']}"
            )
            return result
        command = expand(gate["command"], self.root, path, files=content["files"])
        if not shutil.which(command[0]):
            result["reason"] = f"missing native-gate executable: {command[0]}"
            return result
        stage = self.command(result, command, converter.cwd, evidence, converter.name)
        if stage["returncode"] == 2 and stage["error"] is None:
            result["reason"] = "native gate unavailable; see logs"
        else:
            result.update(
                grade="OK" if succeeded(stage) else "FAIL",
                reason=""
                if succeeded(stage)
                else stage["error"] or "native gate rejected output",
            )
        return result

    def acceptance(self, source, data, converter, *, directory=None):
        case_id = f"{source['id']}--to--{converter.name}"
        directory = directory or self.output / "cases" / case_id
        suffix = (
            ".json"
            if converter.native_format
            in ("atlan", "dbt", "gooddata", "microsoft", "sigma", "wisdom", "salesforce")
            else ".lkml"
            if converter.native_format == "lookml"
            else ".yaml"
        )
        dest = directory / (
            "native" if converter.output == "directory" else f"native{suffix}"
        )
        result = {
            **_result(),
            "id": case_id,
            "tier": "A",
            "source": source["id"],
            "target": converter.name,
            "output": str(dest),
            "native_gate": _result("SKIP", "export has not succeeded"),
        }
        if data is None:
            _skip(
                result,
                f"source {source['grade']}: {source['reason']}",
                because=source,
            )
            return result
        preparation = self.report["preparations"][converter.name]
        if preparation["grade"] != "OK":
            _skip(
                result,
                f"target preparation {preparation['grade']}: {preparation['reason']}",
                because=preparation,
            )
            return result
        directory.mkdir(parents=True)
        result["inventory_before"] = inventory(data)
        stage = self.command(
            result,
            expand(converter.export_command, self.root, Path(source["ossie"]), dest),
            converter.cwd,
            directory / "export",
            converter.name,
        )
        if not succeeded(stage):
            result.update(
                grade="FAIL", reason=stage["error"] or "export failed; see logs"
            )
            return result
        try:
            content = native_content(dest, converter.native_format, converter.output)
        except ContentError as error:
            result.update(grade="FAIL", reason=str(error))
            return result
        result["content"] = content
        if not content["files"] or not content["members"]:
            result.update(
                grade="EMPTY", reason="export produced no meaningful native members"
            )
            return result
        if has_degradation(result["diagnostics"]):
            result.update(
                grade="LOSSY", reason="export reported degradation; see diagnostics"
            )
        result["native_gate"] = self.native_gate(
            converter, dest, content, directory / "native-gate"
        )
        return result

    def pair(self, source, before, converter, acceptance, *, directory=None):
        directory = directory or Path(acceptance["output"]).parent
        dest = directory / "returned.yaml"
        result = {
            **_result(),
            "id": acceptance["id"] + "--return",
            "tier": "B",
            "source": source["id"],
            "target": converter.name,
            "acceptance": acceptance["id"],
            "output": str(dest),
            "native_gate": acceptance["native_gate"],
        }
        if acceptance["grade"] not in ("OK", "LOSSY"):
            _skip(
                result,
                f"depends on Tier A {acceptance['grade']}: {acceptance['reason']}",
                because=acceptance,
            )
            return result
        unsupported = converter.roundtrip_skip or _import_unavailable(converter)
        if unsupported:
            _skip(
                result,
                unsupported,
                declared=bool(converter.roundtrip_skip or converter.import_skip),
            )
            return result
        result["diagnostics"] = list(acceptance["diagnostics"])
        result["inventory_before"] = inventory(before)
        stage = self.command(
            result,
            expand(
                converter.import_command, self.root, Path(acceptance["output"]), dest
            ),
            converter.cwd,
            directory / "reimport",
            converter.name,
        )
        if not succeeded(stage):
            result.update(
                grade="FAIL",
                reason=stage["error"] or "target re-import failed; see logs",
            )
            return result
        if not dest.is_file() or not dest.stat().st_size:
            result.update(
                grade="EMPTY", reason="target re-import produced no Ossie document"
            )
            return result
        after = self.validate(result, dest)
        if after is None:
            return result
        result["inventory_changes"] = compare_inventory(before, after)
        result["inventory_after"] = result.pop("inventory")
        changes = result["inventory_changes"]
        if (
            changes["removed"]
            or changes["added"]
            or has_degradation(result["diagnostics"])
            or result["validation"]["warnings"]
        ):
            result.update(
                grade="LOSSY",
                reason="structural changes or degradation detected; see evidence",
            )
        return result

    def run(self):
        for name, converter in self.manifest.converters.items():
            self.report["preparations"][name] = self.prepare(converter)
        fixtures = [
            ("canonical", key, value) for key, value in self.manifest.canonical.items()
        ]
        fixtures += [
            (name, key, value)
            for name, converter in self.manifest.converters.items()
            for key, value in converter.fixtures.items()
        ]
        for owner, fixture, path in fixtures:
            source, data = self.source(owner, fixture, path)
            self.report["sources"].append(source)
            for name, converter in self.manifest.converters.items():
                accepted = self.acceptance(source, data, converter)
                self.report["cases"].append(accepted)
                if owner != "canonical" and owner != name:
                    self.report["cases"].append(
                        self.pair(source, data, converter, accepted)
                    )
        for name, regression in self.manifest.regressions.items():
            self.report["regressions"].append(self.binding_regression(name, regression))
        for name, regression in self.manifest.document_regressions.items():
            for target in regression.targets:
                self.report["document_regressions"].append(
                    self.document_regression(name, regression, target)
                )
        for name, chain in self.manifest.chains.items():
            self.report["chains"].append(self.chain(name, chain))
        if self.manifest.portability:
            # Converters come before their modes, so a mode finds its export here.
            exports = {}
            for target, mode in self.portability_targets():
                for variant, path in self.manifest.portability.variants.items():
                    self.report["portability"].append(
                        self.portability_case(
                            variant, path, target, mode, exports=exports
                        )
                    )
        return self.report

    def portability_targets(self):
        """(converter, mode) pairs to grade: every registration that can round-trip
        from the command line, then each opt-in import mode. The others stay visible
        in the capabilities table instead of adding a skip per fixture."""
        targets = [
            (converter, None)
            for converter in self.manifest.converters.values()
            if not converter.skip
            and not converter.roundtrip_skip
            and not _import_unavailable(converter)
        ]
        for name, mode in self.manifest.portability.modes.items():
            base = self.manifest.converters.get(mode.converter)
            if base and any(base is target for target, _ in targets):
                targets.append(
                    (replace(base, import_command=mode.import_command), name)
                )
        return targets

    def portability_case(self, variant, path, converter, mode=None, *, exports=None):
        """One portability fixture through one converter and back, then graded.

        The grade is the same as a Tier B return; `grading` holds the core grader's
        findings and `execution` the execution check of the metrics it marks
        REWRITTEN, read from the same report. A converter that refuses the document
        (export or re-import fails, or nothing comes back) is graded against an
        empty document, which the grader reports as REJECTED. A skip is not graded.
        A mode re-imports the export its converter's case recorded in `exports`. A
        case the grader cannot grade keeps its round-trip grade and says why in
        `grading_error`; an execution check that cannot finish says why in
        `execution_error` and leaves the grading in place."""
        label = mode or converter.name
        case_id = f"{variant}--to--{label}"
        directory = self.output / "portability" / case_id
        directory.mkdir(parents=True)
        result = {
            **_result(),
            "id": case_id,
            "variant": variant,
            "target": converter.name,
            "mode": mode,
            "input": str(directory / "input.yaml"),
            "output": str(directory / "conversion" / "returned.yaml"),
            "native_gate": _result("SKIP", "export has not succeeded"),
            "grading": None,
            "execution": None,
        }
        shutil.copyfile(path, result["input"])
        data = self.validate(result, Path(result["input"]))
        result["input_validation"] = result.pop("validation")
        result.pop("inventory", None)
        if data is None:
            result["reason"] = "portability fixture: " + result["reason"]
            return result
        source = {
            "id": "portability--" + variant,
            "ossie": result["input"],
            "grade": "OK",
            "reason": "",
        }
        accepted = exports.get((converter.name, variant)) if mode and exports else None
        if accepted is None:
            accepted = self.acceptance(
                source, data, converter, directory=directory / "conversion"
            )
        if exports is not None and not mode:
            exports[(converter.name, variant)] = accepted
        result.update(
            commands=list(accepted["commands"]),
            diagnostics=list(accepted["diagnostics"]),
            native_gate=accepted["native_gate"],
        )
        returned = None
        if accepted["grade"] == "SKIP":
            return _skip(result, accepted["reason"], because=accepted)
        if accepted["grade"] in ("OK", "LOSSY"):
            returned = self.pair(
                source, data, converter, accepted, directory=directory / "conversion"
            )
            result.update(
                commands=accepted["commands"] + returned["commands"],
                diagnostics=returned["diagnostics"],
            )
            for key in ("validation", "inventory_changes"):
                if key in returned:
                    result[key] = returned[key]
            if returned["grade"] == "SKIP":
                return _skip(result, returned["reason"], because=returned)
            result.update(grade=returned["grade"], reason=returned["reason"])
        else:
            result.update(grade=accepted["grade"], reason=accepted["reason"])
        # A converter can write its output and still exit non-zero (thoughtspot does
        # when any element fails): only a successful re-import is graded as returned.
        reimported = (
            returned is not None
            and bool(returned["commands"])
            and succeeded(returned["commands"][-1])
        )
        try:
            result["grading"] = self._grade(result, label, reimported)
        except Exception as error:
            # Report-only: a grading failure stays on this case, never a harness error.
            result["grading_error"] = f"{type(error).__name__}: {error}"
        return result

    def _grade(self, result, label, reimported):
        grader = load_grader(self.root / GRADER)
        output = Path(result["output"])
        document = {}
        if reimported and output.is_file() and output.stat().st_size:
            try:
                document = grader._load(str(output))
            except (UnicodeDecodeError, ValueError, yaml.YAMLError) as error:
                # Nothing readable came back: graded as a refusal, and said so.
                result["grading_note"] = f"returned document unreadable: {error}"
        input_document = grader._load(result["input"])
        report = grader.grade(
            input_document,
            document,
            diagnostics_text=diagnostics_text(result["diagnostics"]),
            converter=label,
        )
        try:
            result["execution"] = portability_execution.as_dict(
                portability_execution.check(
                    input_document, document, converter=label, graded=report
                )
            )
        except Exception as error:
            # Report-only, like the grading: a failure stays on this case.
            result["execution_error"] = f"{type(error).__name__}: {error}"
        return as_dict(report)

    def document_regression(self, name, regression, target):
        case_id = f"{name}--to--{target}"
        directory = self.output / "document-regressions" / case_id
        directory.mkdir(parents=True)
        result = {
            **_result(),
            "id": case_id,
            "category": regression.category,
            "target": target,
            "input": str(directory / "input.yaml"),
            "expectations": str(directory / "expectations.yaml"),
            "output": str(directory / "conversion" / "returned.yaml"),
            "native_gate": _result("SKIP", "export has not succeeded"),
        }
        shutil.copyfile(regression.input, result["input"])
        shutil.copyfile(regression.expectations, result["expectations"])
        data = self.validate(result, Path(result["input"]))
        result["input_validation"] = result.pop("validation")
        if "inventory" in result:
            result["inventory_before"] = result.pop("inventory")
        if data is None:
            result["reason"] = "regression input: " + result["reason"]
            return result
        result["input_assertions"] = check_document(
            data, regression.category, regression.assertions, input_stage=True
        )
        if result["input_assertions"]["grade"] != "OK":
            result.update(
                grade="FAIL",
                reason="regression input fails its independent assertion oracle",
            )
            return result
        source = {
            "id": "document--" + name,
            "ossie": result["input"],
            "grade": "OK",
            "reason": "",
        }
        converter = self.manifest.converters[target]
        accepted = self.acceptance(
            source, data, converter, directory=directory / "conversion"
        )
        result.update(
            commands=accepted["commands"],
            diagnostics=accepted["diagnostics"],
            native_gate=accepted["native_gate"],
            native_output=accepted["output"],
        )
        if accepted["grade"] not in ("OK", "LOSSY"):
            result.update(grade=accepted["grade"], reason=accepted["reason"])
            if accepted["grade"] == "SKIP":
                _skip(result, accepted["reason"], because=accepted)
            return result
        result["content"] = accepted["content"]
        if regression.category == "portable-sql" and converter.native_format == "lookml":
            result["native_assertions"] = check_lookml_portable_sql(
                Path(accepted["output"]), regression.assertions
            )
            result["output"] = accepted["output"]
            if result["native_assertions"]["grade"] != "OK":
                result.update(grade="FAIL", reason="portable SQL assertions failed in native LookML")
            else:
                result.update(grade=accepted["grade"], reason=accepted["reason"])
            return result
        if regression.category == "sources":
            result["native_assertions"] = check_native_sources(
                Path(accepted["output"]), converter.native_format, regression.assertions
            )
        returned = self.pair(source, data, converter, accepted)
        result["commands"] = accepted["commands"] + returned["commands"]
        result["diagnostics"] = returned["diagnostics"]
        for key in ("validation", "inventory_after", "inventory_changes"):
            if key in returned:
                result[key] = returned[key]
        if returned["grade"] not in ("OK", "LOSSY"):
            result.update(grade=returned["grade"], reason=returned["reason"])
            if returned["grade"] == "SKIP":
                _skip(result, returned["reason"], because=returned)
            return result
        after = self.validator.module.load_yaml_named(
            Path(result["output"]).read_text(encoding="utf-8"), result["output"]
        )
        result["assertions"] = check_document(
            after,
            regression.category,
            regression.assertions,
            native_dialect="SIGMA" if converter.native_format == "sigma" else None,
        )
        if (
            result["assertions"]["grade"] != "OK"
            or result.get("native_assertions", {}).get("grade") == "FAIL"
        ):
            result.update(
                grade="FAIL",
                reason=f"{regression.category} preservation assertions failed; see expected/actual evidence",
            )
        elif "LOSSY" in (accepted["grade"], returned["grade"]):
            # The property survived, but the conversion reported other degradation.
            reason = accepted["reason"] if accepted["grade"] == "LOSSY" else returned["reason"]
            result.update(grade="LOSSY", reason=reason)
        return result

    def chain(self, name, chain):
        """A source import (with its flag), then the target's metric view export, per measure."""
        directory = self.output / "chains" / name
        directory.mkdir(parents=True)
        source = self.manifest.converters[chain.source]
        target = self.manifest.converters[chain.target]
        ossie = directory / "ossie.yaml"
        views = directory / "metric-views"
        result = {
            **_result(),
            "id": name,
            "source": chain.source,
            "fixture": chain.fixture,
            "target": chain.target,
            "expectations": str(directory / "expectations.yaml"),
            "ossie": str(ossie),
            "views": str(views),
            "assertions": None,
            "known_losses": [],
        }
        shutil.copyfile(chain.expectations, result["expectations"])
        for converter in (source, target):
            preparation = self.report["preparations"][converter.name]
            if preparation["grade"] != "OK":
                return _skip(
                    result,
                    f"{converter.name} preparation {preparation['grade']}: {preparation['reason']}",
                    because=preparation,
                )
        imported = self.command(
            result,
            expand(chain.import_command, self.root, source.fixtures[chain.fixture], ossie),
            source.cwd,
            directory / "import",
            source.name,
        )
        if not succeeded(imported):
            result.update(grade="FAIL", reason="import failed; see logs")
            return result
        data = self.validate(result, ossie)
        if data is None:
            result["reason"] = "imported Ossie document: " + result["reason"]
            return result
        exported = self.command(
            result,
            expand(chain.export_command, self.root, ossie, views),
            target.cwd,
            directory / "deploy",
            target.name,
        )
        if chain.refusal is None and not succeeded(exported):
            result.update(grade="FAIL", reason="metric view export failed; see logs")
            return result
        # A declared refusal is the export's documented outcome: the export must fail for that
        # dataset and name its fields, and the measures are still asserted on the Ossie document.
        documents = {
            path.stem: yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)
            for path in sorted((views / "metric_views").glob("*.yaml"))
        }
        stderr = Path(imported["stderr"]).read_text(encoding="utf-8", errors="replace")
        export_stderr = Path(exported["stderr"]).read_text(encoding="utf-8", errors="replace")
        result["export"] = check_export_refusal(
            succeeded(exported), export_stderr, chain.refusal
        )
        result["assertions"] = check_metric_view_chain(
            data, documents, stderr, {"measures": chain.measures}
        )
        result["known_losses"] = result["assertions"]["known_losses"]
        if result["export"]["grade"] != "OK":
            result.update(
                grade="FAIL",
                reason="export did not match its declared refusal; see the export checks",
            )
        elif result["assertions"]["grade"] != "OK":
            result.update(
                grade="FAIL",
                reason="measure assertions failed; see expected/actual evidence",
            )
        elif result["known_losses"]:
            result.update(
                grade="LOSSY",
                reason="known losses: "
                + "; ".join(
                    f"{item['measure']} ({item['reason']})" for item in result["known_losses"]
                ),
            )
        return result

    def binding_regression(self, name, regression):
        directory = self.output / "regressions" / name
        directory.mkdir(parents=True)
        converter = self.manifest.converters[regression.source]
        result = {
            **_result(),
            "id": name,
            "source": regression.source,
            "fixture": regression.fixture,
            "via": regression.via,
            "output": str(directory / "source-native"),
            "expectations": str(directory / "expectations.yaml"),
            "native_gate": _result("SKIP", "source-native export has not succeeded"),
        }
        shutil.copyfile(regression.expectations, result["expectations"])
        result["source_bindings"] = check_bindings(
            converter.fixtures[regression.fixture], regression.metrics
        )
        if result["source_bindings"]["grade"] != "OK":
            result.update(
                grade="FAIL",
                reason="source fixture fails its independent binding oracle",
            )
            return result
        source_id = f"{regression.source}--{regression.fixture}"
        pair = next(
            (
                case
                for case in self.report["cases"]
                if case["tier"] == "B"
                and case["source"] == source_id
                and case["target"] == regression.via
            ),
            None,
        )
        if pair is None or pair["grade"] not in ("OK", "LOSSY"):
            _skip(
                result,
                "pairwise return unavailable: "
                + (
                    f"{pair['grade']}: {pair['reason']}"
                    if pair
                    else "pair not selected"
                ),
                because=pair,
            )
            return result
        result["pair"] = pair["id"]
        dest = Path(result["output"])
        stage = self.command(
            result,
            expand(converter.export_command, self.root, Path(pair["output"]), dest),
            converter.cwd,
            directory / "source-export",
            regression.source,
        )
        if not succeeded(stage):
            result.update(
                grade="FAIL",
                reason=stage["error"]
                or "return to source-native format failed; see logs",
            )
            return result
        try:
            result["content"] = native_content(
                dest, converter.native_format, converter.output
            )
        except ContentError as error:
            result.update(grade="FAIL", reason=str(error))
            return result
        if not result["content"]["members"]:
            result.update(
                grade="EMPTY",
                reason="return to source-native format produced no model members",
            )
            return result
        result["returned_bindings"] = check_bindings(dest, regression.metrics)
        if result["returned_bindings"]["grade"] != "OK":
            result.update(
                grade="FAIL",
                reason="returned native aggregate bindings differ or cannot be verified",
            )
        result["native_gate"] = self.native_gate(
            converter, dest, result["content"], directory / "native-gate"
        )
        return result


def exit_code(report, strict=False):
    if report["harness_errors"]:
        return 2
    if strict:
        results = (
            list(report["preparations"].values())
            + report["sources"]
            + report["cases"]
            + report.get("regressions", [])
            + report.get("document_regressions", [])
            + report.get("chains", [])
        )
        if any(
            result["grade"] in ("FAIL", "EMPTY")
            or (result["grade"] == "SKIP" and not result.get("expected_skip", False))
            for result in results
        ):
            return 1
        if any(
            case.get("native_gate", {}).get("grade") == "FAIL"
            for case in report["cases"]
            + report.get("regressions", [])
            + report.get("document_regressions", [])
            + report.get("chains", [])
        ):
            return 1
    return 0
