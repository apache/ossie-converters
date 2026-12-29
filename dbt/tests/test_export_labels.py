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

"""Compare exported labels with MetricFlow's separate label namespaces."""

import json

import pytest
from metricflow_semantic_interfaces.validations.semantic_manifest_validator import SemanticManifestValidator

from ossie_dbt import cli
from ossie_dbt.ossie_to_msi import OssieToMSIConverter
from tests.helpers import _ossie_dataset, _ossie_doc, _ossie_field, _ossie_metric


@pytest.mark.parametrize("kind", ["dimension", "entity"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_duplicate_field_labels_use_the_emitted_label(kind, reverse, fallback, tmp_path, monkeypatch, capsys):
    fields = [
        _ossie_field("left_id", display_name="金額", label="Group A"),
        _ossie_field("right_id", label="金額" if fallback else "Group B", display_name=None if fallback else "金額"),
    ]
    if reverse:
        fields.reverse()
    dataset = _ossie_dataset(
        "orders",
        fields=[_ossie_field("order_id"), _ossie_field("ordered_on", is_time=True), *fields],
        primary_key=["order_id"],
        unique_keys=[["left_id"], ["right_id"]] if kind == "entity" else None,
    )
    doc = _ossie_doc(datasets=[dataset], metrics=[_ossie_metric("total", "SUM(orders.left_id)")])
    result = OssieToMSIConverter().convert(doc)

    errors = SemanticManifestValidator().validate_semantic_manifest(result.output).errors
    assert len(errors) == 1 and f"{kind.title()} labels must be unique" in errors[0].message
    model = result.output.semantic_models[0]
    items = model.entities[1:] if kind == "entity" else model.dimensions[1:]
    assert [(item.name, item.label) for item in items] == [(field.name, "金額") for field in fields]
    assert len(result.issues) == 1
    assert result.issues[0].issue_type.value == "DUPLICATE_LABEL"
    assert result.issues[0].element_name == f"{kind} label '金額' in orders (left_id, right_id)"

    source, target = tmp_path / "model.yaml", tmp_path / "manifest.json"
    source.write_text(doc.to_ossie_yaml(), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["ossie-dbt", "ossie-to-msi", "-i", str(source), "-o", str(target)])
    cli.main()
    stderr = capsys.readouterr().err
    assert stderr.count("[WARNING] DUPLICATE_LABEL:") == 1
    assert "MetricFlow requires distinct labels" in stderr
    assert json.loads(target.read_text(encoding="utf-8")) == json.loads(
        result.output.json(by_alias=True, exclude_none=True)
    )


@pytest.mark.parametrize("duplicate", [True, False])
def test_metric_labels_are_global_and_case_sensitive(duplicate):
    datasets, metrics = [], []
    titles = ["Total"] * 3 if duplicate else ["Total", "total", None]
    for name, title in zip(("orders", "refunds", "credits"), titles, strict=True):
        datasets.append(
            _ossie_dataset(
                name,
                primary_key=[name + "_id"],
                fields=[_ossie_field(name + "_id"), _ossie_field("amount"), _ossie_field("ordered_on", is_time=True)],
            )
        )
        metric = _ossie_metric(name + "_total", f"SUM({name}.amount)")
        metrics.append(metric.model_copy(update={"display_name": title}))
    result = OssieToMSIConverter().convert(_ossie_doc(datasets=datasets, metrics=metrics))

    assert [m.label for m in result.output.metrics] == [m.display_name for m in metrics]
    errors = SemanticManifestValidator().validate_semantic_manifest(result.output).errors
    assert len(errors) == (2 if duplicate else 0)
    assert all("Can't use label" in error.message for error in errors)
    if duplicate:
        assert len(result.issues) == 1
        assert result.issues[0].issue_type.value == "DUPLICATE_LABEL"
        assert result.issues[0].element_name == "metric label 'Total' (credits_total, orders_total, refunds_total)"
    else:
        assert result.issues == []


def test_distinct_namespaces_and_missing_labels_do_not_collide():
    datasets = [
        _ossie_dataset(
            name,
            primary_key=[name + "_id"],
            fields=[
                _ossie_field(name + "_id", display_name="Amount"),
                _ossie_field("mass", label="Shared", display_name="Amount"),
                _ossie_field("cost", label="Shared", display_name="amount"),
                _ossie_field("height"),
                _ossie_field("width"),
                _ossie_field("ordered_on", is_time=True),
            ],
        )
        for name in ("parcels", "packages")
    ]
    result = OssieToMSIConverter().convert(
        _ossie_doc(datasets=datasets, metrics=[_ossie_metric("total", "SUM(parcels.mass)")])
    )
    assert not SemanticManifestValidator().validate_semantic_manifest(result.output).errors
    assert result.issues == []
