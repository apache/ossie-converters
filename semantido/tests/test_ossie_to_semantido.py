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

import pytest
import yaml

from ossie_semantido.cli import main
from ossie_semantido.ossie_to_semantido import ossie_to_semantido_source
from ossie_semantido.semantido_to_ossie import semantic_layer_to_ossie
from tests.helpers import load_emir_layer


def test_generated_source_compiles():
    layer = load_emir_layer()
    document = semantic_layer_to_ossie(layer, model_name="emir_reporting").output
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")


def test_roundtrip_preserves_governance_annotations():
    layer = load_emir_layer()
    document = semantic_layer_to_ossie(layer, model_name="emir_reporting").output
    source = ossie_to_semantido_source(document).output
    assert "sql_filters=" in source
    assert "PrivacyLevel.CONFIDENTIAL" in source
    assert (
        'time_dimension="reporting_date"' in source
        or "time_dimension='reporting_date'" in source
    )
    assert "TimeGrain.DAY" in source


@pytest.mark.parametrize("parts", [["public.orders"], ["db", "public", "orders"]])
def test_structured_source_does_not_overwrite_module(
    tmp_path, monkeypatch, capsys, parts
):
    model = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {"name": "users", "source": "public.users"},
            {"name": "orders", "source": {"kind": "table", "identifier": parts}},
        ],
    }
    path = tmp_path / "shop.yaml"
    path.write_text(yaml.safe_dump(model))
    output = tmp_path / "models.py"
    output.write_text("original")
    monkeypatch.setattr(
        "sys.argv",
        ["ossie-semantido", "ossie-to-semantido", "-i", str(path), "-o", str(output)],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert (
        "Dataset 'orders' requires a source string for semantido export"
        in capsys.readouterr().err
    )
    assert output.read_text() == "original"
