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

"""Check dimension ownership against MetricFlow's transformed manifest."""

import json

import pytest
from metricflow_semantic_interfaces.transformations.semantic_manifest_transformer import (
    PydanticSemanticManifestTransformer,
)
from metricflow_semantic_interfaces.validations.semantic_manifest_validator import SemanticManifestValidator

from ossie import OssieCardinality, OssieNonportableExtension
from ossie_dbt import cli
from ossie_dbt.ossie_to_msi import OssieToMSIConverter
from tests.helpers import _ossie_dataset, _ossie_doc, _ossie_field, _ossie_metric, _ossie_relationship


def _account():
    return _ossie_dataset(
        "account",
        primary_key=["customer_id"],
        fields=[
            _ossie_field("customer_id"),
            _ossie_field("region", expression="account_region"),
            _ossie_field("balance"),
            _ossie_field("ordered_on", is_time=True),
        ],
    )


def _export(datasets, relationships=None):
    doc = _ossie_doc(
        datasets=datasets, relationships=relationships, metrics=[_ossie_metric("total", "SUM(account.balance)")]
    )
    result = OssieToMSIConverter().convert(doc)
    manifest = PydanticSemanticManifestTransformer.transform(result.output)
    errors = SemanticManifestValidator().validate_semantic_manifest(manifest).errors
    assert all("Duplicate dimension + primary entity pairing" in e.message for e in errors), errors
    return doc, result, errors


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("declared", [True, False])
def test_join_warning_is_independent_of_dimension_pairing(reverse, declared, tmp_path, monkeypatch, capsys):
    profile = _ossie_dataset(
        "profile",
        primary_key=["Customer_ID"],
        nonportable_extensions=[],
        fields=[_ossie_field("Customer_ID"), _ossie_field("Region", expression="home_region")],
    )
    datasets = [_account(), profile]
    if reverse:
        datasets.reverse()
    link = _ossie_relationship("owner", "profile", "account", ["Customer_ID"], ["customer_id"])
    link = link.model_copy(update={"cardinality": OssieCardinality.ONE_TO_ONE})
    doc, result, errors = _export(datasets, [link] if declared else None)
    assert len(errors) == 1
    models = {model.name: model for model in result.output.semantic_models}
    assert models["profile"].dimensions[0].name == "Region"
    assert models["profile"].dimensions[0].expr == "home_region"
    assert [issue.issue_type.value for issue in result.issues] == (
        ([] if declared else ["IMPLICIT_ENTITY_RELATIONSHIP"]) + ["DUPLICATE_PRIMARY_ENTITY_DIMENSION"]
    )
    assert result.issues[-1].element_name == "customer_id.region (account, profile)"

    source, target = tmp_path / "model.yaml", tmp_path / "manifest.json"
    source.write_text(doc.to_ossie_yaml(), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["ossie-dbt", "ossie-to-msi", "--strict-primary-entity", "-i", str(source), "-o", str(target)]
    )
    cli.main()
    stderr = capsys.readouterr().err
    assert stderr.count("[WARNING] DUPLICATE_PRIMARY_ENTITY_DIMENSION:") == 1
    assert "MetricFlow requires each primary entity and dimension pair" in stderr
    assert json.loads(target.read_text(encoding="utf-8")) == json.loads(
        result.output.json(by_alias=True, exclude_none=True)
    )


@pytest.mark.parametrize("primary", ["customer_id", "profile_id", "Customer_ID"])
@pytest.mark.parametrize("dimension", ["region", "home_region"])
def test_stored_primary_entity_and_logical_dimension_name(primary, dimension):
    profile = _ossie_dataset(
        "profile",
        fields=[_ossie_field(dimension, expression="account_region")],
        nonportable_extensions=[OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": primary})],
    )
    _, result, errors = _export([_account(), profile])
    duplicate = primary == "customer_id" and dimension == "region"
    assert len(errors) == int(duplicate)
    assert [i.issue_type.value for i in result.issues] == (["DUPLICATE_PRIMARY_ENTITY_DIMENSION"] if duplicate else [])


def test_one_warning_per_pair_across_three_models():
    profiles = [
        _ossie_dataset(
            name,
            fields=[_ossie_field("region"), _ossie_field("balance")],
            nonportable_extensions=[
                OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": "customer_id"})
            ],
        )
        for name in ("profile", "archive")
    ]
    _, result, errors = _export([*profiles, _account()])
    assert len(errors) == 4
    assert sorted(issue.element_name for issue in result.issues) == [
        "customer_id.balance (account, archive, profile)",
        "customer_id.region (account, archive, profile)",
    ]


@pytest.mark.parametrize("stored", [False, True])
def test_unique_join_key_does_not_own_dimensions(stored):
    # A shared UNIQUE key can support a join without qualifying the dimension.
    profile = _ossie_dataset(
        "profile",
        fields=[_ossie_field("customer_id"), _ossie_field("profile_id"), _ossie_field("region")],
        primary_key=None if stored else ["profile_id"],
        unique_keys=[["customer_id"]],
        nonportable_extensions=(
            [OssieNonportableExtension(vendor_name="DBT", data={"primary_entity": "profile_id"})] if stored else []
        ),
    )
    _, result, errors = _export([profile, _account()])
    assert not errors
    assert [issue.issue_type.value for issue in result.issues] == ["IMPLICIT_ENTITY_RELATIONSHIP"]


def test_unowned_dimensions_do_not_share_a_primary_entity():
    datasets = [
        _ossie_dataset(name, fields=[_ossie_field("region")], nonportable_extensions=[])
        for name in ("account", "profile")
    ]
    result = OssieToMSIConverter().convert(_ossie_doc(datasets=datasets))
    assert result.issues == []
