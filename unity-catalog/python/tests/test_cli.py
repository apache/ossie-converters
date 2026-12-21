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

"""CLI writes a bundle and reverses it."""

from pathlib import Path

import yaml

from ossie_unity_catalog.cli import main


def test_cli_round_trip(retail_model, tmp_path: Path):
    bundle_dir = tmp_path / "bundle"
    restored = tmp_path / "restored.yaml"
    assert (
        main(
            [
                "to-unity-catalog",
                "-i",
                str(retail_model),
                "-o",
                str(bundle_dir),
                "--storage-location",
                "file:///tmp/ossie",
            ]
        )
        == 0
    )
    assert (bundle_dir / "bundle.json").is_file()
    assert (bundle_dir / "catalog.json").is_file()
    assert main(["from-unity-catalog", "-i", str(bundle_dir), "-o", str(restored)]) == 0
    document = yaml.safe_load(restored.read_text(encoding="utf-8"))
    assert document["name"] == "retail_model"
    assert document["datasets"]
    orders = next(dataset for dataset in document["datasets"] if dataset["name"] == "orders")
    assert orders["source"] == "ossie.retail_model.orders_metrics"
