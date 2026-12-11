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

from __future__ import annotations

from pathlib import Path

import yaml

from ossie_metabase.cli import main


def test_cli_import_to_file(shop_rf, tmp_path: Path, assert_valid_ossie):
    out = tmp_path / "shop.yaml"
    assert main(["import", "-i", str(shop_rf), "-o", str(out), "--name", "shop"]) == 0
    text = out.read_text(encoding="utf-8")
    assert_valid_ossie(text)
    assert yaml.safe_load(text)["name"] == "shop"


def test_cli_export_bundle(shop_rf, tmp_path: Path, assert_valid_ossie):
    ossie = tmp_path / "shop.yaml"
    assert main(["import", "-i", str(shop_rf), "-o", str(ossie), "--name", "shop"]) == 0
    assert_valid_ossie(ossie.read_text(encoding="utf-8"))
    bundle_out = tmp_path / "out_bundle.yaml"
    assert (
        main(
            [
                "export",
                "-i",
                str(ossie),
                "-o",
                str(bundle_out),
                "--bundle",
                "--database",
                "Shop DB",
            ]
        )
        == 0
    )
    doc = yaml.safe_load(bundle_out.read_text(encoding="utf-8"))
    assert doc["ossie_metabase_bundle"] == 1


def test_cli_missing_input_fails():
    assert main(["import", "-i", "/no/such/path"]) == 2
