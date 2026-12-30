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

"""Check conflicting primary declarations against MetricFlow's transformed manifest."""

import json

import pytest
from metricflow_semantic_interfaces.transformations.semantic_manifest_transformer import (
    PydanticSemanticManifestTransformer,
)
from metricflow_semantic_interfaces.validations.semantic_manifest_validator import SemanticManifestValidator

from ossie import OssieNonportableExtension
from ossie_dbt import cli
from ossie_dbt.converter_issues import ConverterIssueType
from ossie_dbt.msi_to_ossie import MSIToOssieConverter
from ossie_dbt.ossie_to_msi import OssieToMSIConverter
from tests.helpers import _ossie_dataset, _ossie_doc, _ossie_field


def _account(name, stored, key, dimension):
    fields = [_ossie_field(key, expression="raw_id")] if key else []
    if dimension:
        fields.append(_ossie_field("region"))
    elif not key:
        fields.append(_ossie_field("code"))
    extensions = []
    if stored:
        extensions.append(OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": stored}))
    return _ossie_dataset(
        name, fields=fields, primary_key=[key.upper()] if key else None, nonportable_extensions=extensions,
        unique_keys=[["code"]] if not dimension and not key else None,
    )


def _conflicts(result):
    return [i.element_name for i in result.issues if i.issue_type == ConverterIssueType.CONFLICTING_PRIMARY_ENTITY]


@pytest.mark.parametrize("stored", ["customer_id", "Customer_ID", "profile", None])
@pytest.mark.parametrize("key", ["customer_id", "Customer_ID", None])
@pytest.mark.parametrize("dimension", [False, True])
def test_explicit_primary_conflict_matches_metricflow(stored, key, dimension):
    dataset = _account("account", stored, key, dimension)
    result = OssieToMSIConverter().convert(_ossie_doc(datasets=[dataset]))
    model = result.output.semantic_models[0]
    assert model.primary_entity == stored
    assert [(e.name, e.expr) for e in model.entities if e.type.value == "primary"] == (
        [(key, "raw_id")] if key else []
    )
    assert _conflicts(result) == (["account"] if stored and key else [])

    manifest = PydanticSemanticManifestTransformer.transform(result.output)
    errors = SemanticManifestValidator().validate_semantic_manifest(manifest).errors
    conflicts = [e for e in errors if "Both should not be present" in e.message]
    assert len(conflicts) == int(bool(stored and key))


@pytest.mark.parametrize("values", [[""], [None], [42], ["first", "second"]])
def test_unusable_extensions_do_not_conflict_with_a_primary_key(values):
    dataset = _ossie_dataset(
        "account", fields=[_ossie_field("id")], primary_key=["id"],
        nonportable_extensions=[
            OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": v}) for v in values
        ],
    )
    result = OssieToMSIConverter().convert(_ossie_doc(datasets=[dataset]))
    assert result.output.semantic_models[0].primary_entity is None
    assert not _conflicts(result)


def test_warn_only_for_emitted_primary_entities_on_each_export():
    unique = _ossie_dataset(
        "products", fields=[_ossie_field("code")], unique_keys=[["code"]],
        nonportable_extensions=[OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": "product"})],
    )
    doc = _ossie_doc(datasets=[
        _account("buyers", "buyer", "buyer_id", False),
        unique,
        _account("recipients", "recipient", "recipient_id", True),
    ])
    for _ in range(3):
        result = OssieToMSIConverter().convert(doc)
        assert _conflicts(result) == ["buyers", "recipients"]
        assert [m.primary_entity for m in result.output.semantic_models] == ["buyer", "product", "recipient"]
        doc = MSIToOssieConverter().convert(result.output).output


@pytest.mark.parametrize("options", [[], ["--strict-primary-entity"]])
def test_cli_warns_and_keeps_both_declarations(tmp_path, monkeypatch, capsys, options):
    doc = _ossie_doc(datasets=[_account("account", "customer_id", "customer_id", False)])
    source = tmp_path / "model.yaml"
    target = tmp_path / "semantic_manifest.json"
    source.write_text(doc.to_ossie_yaml(), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["ossie-dbt", "ossie-to-msi", *options, "-i", str(source), "-o", str(target)])
    cli.main()
    stderr = capsys.readouterr().err
    assert stderr.count("CONFLICTING_PRIMARY_ENTITY: account") == 1
    assert "retains both declarations. MetricFlow rejects" in stderr
    assert "MISSING_PRIMARY_ENTITY" not in stderr
    model = json.loads(target.read_text(encoding="utf-8"))["semantic_models"][0]
    assert model["primary_entity"] == "customer_id"
    assert [(e["type"], e["name"]) for e in model["entities"]] == [("primary", "customer_id")]
