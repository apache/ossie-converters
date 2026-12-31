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

"""The installed package exposes the converter API and no console script."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import ossie_unity_catalog as package

PYTHON_ROOT = Path(__file__).resolve().parents[1]


def test_public_api():
    assert callable(package.convert_ossie_to_unity_catalog)
    assert callable(package.convert_unity_catalog_to_ossie)
    assert callable(package.deploy_bundle)
    assert package.SOURCE_MODES == ("governed", "bypass-metric-view-governance")
    assert package.DEFAULT_SOURCE_MODE == "governed"


def test_installed_wheel_api_without_console_script(tmp_path: Path, retail_model):
    _smoke_install(tmp_path, retail_model, artifact="wheel")


def test_installed_sdist_api_without_console_script(tmp_path: Path, retail_model):
    _smoke_install(tmp_path, retail_model, artifact="sdist")


def _smoke_install(tmp_path: Path, retail_model: Path, artifact: str) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    dist = tmp_path / "dist"
    command = [uv, "build", "--out-dir", str(dist)]
    if artifact == "wheel":
        command.append("--wheel")
    else:
        command.append("--sdist")
    subprocess.run(command, cwd=PYTHON_ROOT, check=True, capture_output=True)
    built = next(dist.glob("*.whl" if artifact == "wheel" else "*.tar.gz"))
    venv = tmp_path / "venv"
    subprocess.run([uv, "venv", str(venv)], check=True, capture_output=True)
    python = venv / "bin" / "python"
    subprocess.run(
        [uv, "pip", "install", "--python", str(python), str(built)], check=True, capture_output=True
    )
    assert not (venv / "bin" / "ossie-unity-catalog").exists()
    completed = subprocess.run(
        [
            str(python),
            "-c",
            (
                "from ossie_unity_catalog import convert_ossie_to_unity_catalog, "
                "convert_unity_catalog_to_ossie\n"
                f"bundle = convert_ossie_to_unity_catalog({str(retail_model)!r}).value\n"
                "assert bundle['tables']\n"
                "restored = convert_unity_catalog_to_ossie(bundle).value\n"
                "assert restored['name'] == 'retail_model'\n"
            ),
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
