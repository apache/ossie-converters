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

import sys

import pytest
import yaml

from ossie_sigma.cli import main


def test_ossie_to_sigma_reports_an_invalid_document_without_a_traceback(tmp_path, monkeypatch, capsys):
    source = tmp_path / "model.yaml"
    output = tmp_path / "model.json"
    source.write_text(
        yaml.safe_dump(
            {
                "version": "0.3.0.dev0",
                "name": "m",
                "datasets": [{"name": "orders", "source": "db.public.orders"}],
                "relationships": [
                    {
                        "name": "bad",
                        "from": "orders",
                        "to": "orders",
                        "from_columns": [],
                        "to_columns": ["id"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["ossie-sigma", "ossie-to-sigma", "-i", str(source), "-o", str(output)])

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert f"[ERROR] {source} is not a valid Ossie document:" in err
    assert "relationships.0.from_columns: " in err
    assert not output.exists()
