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

"""dbt presentation properties mapped to Ossie display_name / extended_metadata (ossie#287)."""

from metricflow_semantic_interfaces.implementations.element_config import (
    PydanticSemanticLayerElementConfig,
)
from metricflow_semantic_interfaces.test_utils import semantic_model_with_guaranteed_meta
from metricflow_semantic_interfaces.type_enums import AggregationType, EntityType

from ossie import (
    OssieDesiredDirection,
    OssieFieldExtendedMetadata,
    OssieMetricExtendedMetadata,
)
from ossie_dbt.msi_to_ossie import MSIToOssieConverter
from ossie_dbt.ossie_to_msi import OssieToMSIConverter
from tests.helpers import (
    _dimension,
    _entity,
    _manifest,
    _measure,
    _ossie_dataset,
    _ossie_doc,
    _ossie_field,
    _simple_metric,
)


def _fields(result):
    fields = result.datasets[0].fields
    assert fields is not None
    return fields


def _ossie_metrics(result):
    metrics = result.metrics
    assert metrics is not None
    return metrics


class TestDisplayNameExport:
    def test_metric_label_becomes_display_name(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        metric = _simple_metric("revenue", "revenue", label="Total Revenue")
        result = MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output

        assert _ossie_metrics(result)[0].display_name == "Total Revenue"


class TestExtendedMetadataExport:
    def test_group_label_appended_when_group_labels_also_set(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[
                _dimension(
                    "status",
                    config=PydanticSemanticLayerElementConfig(
                        meta={"group_label": "X", "group_labels": ["A", "B"]}
                    ),
                )
            ],
        )
        field = _fields(MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output)[0]

        assert field.extended_metadata is not None
        assert field.extended_metadata.group_labels == ["A", "B", "X"]
        assert field.nonportable_extensions is None

    def test_hidden_and_group_label_lifted_from_dimension_meta(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[
                _dimension(
                    "status",
                    config=PydanticSemanticLayerElementConfig(
                        meta={"hidden": True, "group_label": "Order Info", "owner": "analytics"}
                    ),
                )
            ],
        )
        field = _fields(MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output)[0]

        assert field.extended_metadata == OssieFieldExtendedMetadata(
            hidden=True, group_labels=["Order Info"]
        )
        assert field.nonportable_extensions is not None
        assert field.nonportable_extensions[0].data == {"meta": {"owner": "analytics"}}

    def test_group_labels_list_is_preserved(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            entities=[
                _entity(
                    "order_id",
                    entity_type=EntityType.PRIMARY,
                    config=PydanticSemanticLayerElementConfig(
                        meta={"group_labels": ["IDs", "Keys"]}
                    ),
                )
            ],
        )
        field = _fields(MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output)[0]

        assert field.extended_metadata is not None
        assert field.extended_metadata.group_labels == ["IDs", "Keys"]
        assert field.nonportable_extensions is None

    def test_desired_direction_lifted_from_metric_meta(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
        )
        metric = _simple_metric(
            "revenue",
            "revenue",
            config=PydanticSemanticLayerElementConfig(
                meta={"desired_direction": "higher_is_better"}
            ),
        )
        out = _ossie_metrics(
            MSIToOssieConverter().convert(_manifest(semantic_models=[sm], metrics=[metric])).output
        )[0]

        assert out.extended_metadata == OssieMetricExtendedMetadata(
            desired_direction=OssieDesiredDirection.HIGHER_IS_BETTER
        )
        assert out.nonportable_extensions is None


class TestExtendedMetadataRoundTrip:
    def test_display_name_and_categorization_label_both_preserved(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("status", display_name="Order Status", label="status_cat")],
                )
            ]
        )
        result = OssieToMSIConverter().convert(doc)
        dim = result.output.semantic_models[0].dimensions[0]

        assert dim.label == "Order Status"
        assert dim.config is not None
        assert dim.config.meta == {"ossie": {"label": "status_cat"}}
        assert result.issues == []

        back = MSIToOssieConverter().convert(
            _manifest(semantic_models=[result.output.semantic_models[0]])
        ).output
        field = _fields(back)[0]
        assert field.display_name == "Order Status"
        assert field.label == "status_cat"

    def test_equal_display_name_and_label_both_preserved(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[_ossie_field("status", display_name="finance", label="finance")],
                )
            ]
        )
        result = OssieToMSIConverter().convert(doc)
        dim = result.output.semantic_models[0].dimensions[0]

        assert dim.label == "finance"
        assert dim.config is not None
        assert dim.config.meta == {"ossie": {"label": "finance"}}

        back = MSIToOssieConverter().convert(
            _manifest(semantic_models=[result.output.semantic_models[0]])
        ).output
        field = _fields(back)[0]
        assert field.display_name == "finance"
        assert field.label == "finance"

    def test_dataset_and_metric_ossie_label_are_not_stripped(self) -> None:
        from metricflow_semantic_interfaces.implementations.semantic_model import (
            PydanticNodeRelation,
            PydanticSemanticModel,
        )
        from metricflow_semantic_interfaces.test_utils import default_meta

        meta = {"ossie": {"label": "finance", "note": "keep"}, "owner": "team"}
        sm = PydanticSemanticModel(
            name="orders",
            defaults=None,
            description=None,
            node_relation=PydanticNodeRelation(schema_name="analytics", alias="orders_table"),
            primary_entity=None,
            metadata=default_meta(),
            measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
            config=PydanticSemanticLayerElementConfig(meta=meta),
        )
        metric = _simple_metric(
            "revenue",
            "revenue",
            config=PydanticSemanticLayerElementConfig(meta=dict(meta)),
        )
        result = MSIToOssieConverter().convert(
            _manifest(semantic_models=[sm], metrics=[metric])
        ).output

        assert result.datasets[0].nonportable_extensions is not None
        assert result.datasets[0].nonportable_extensions[0].data == {"meta": meta}
        assert result.metrics is not None
        assert result.metrics[0].nonportable_extensions is not None
        assert result.metrics[0].nonportable_extensions[0].data == {"meta": meta}

    def test_non_string_group_label_stays_in_stash(self) -> None:
        sm = semantic_model_with_guaranteed_meta(
            name="orders",
            dimensions=[
                _dimension(
                    "status",
                    config=PydanticSemanticLayerElementConfig(
                        meta={"group_labels": ["A", "B"], "group_label": 123}
                    ),
                )
            ],
        )
        field = _fields(MSIToOssieConverter().convert(_manifest(semantic_models=[sm])).output)[0]

        assert field.extended_metadata is not None
        assert field.extended_metadata.group_labels == ["A", "B"]
        assert field.nonportable_extensions is not None
        assert field.nonportable_extensions[0].data == {"meta": {"group_label": 123}}

    def test_extended_metadata_restores_config_meta(self) -> None:
        doc = _ossie_doc(
            datasets=[
                _ossie_dataset(
                    "orders",
                    fields=[
                        _ossie_field(
                            "status",
                            display_name="Status",
                            extended_metadata=OssieFieldExtendedMetadata(
                                hidden=True, group_labels=["Order Info"]
                            ),
                        )
                    ],
                )
            ]
        )
        dim = OssieToMSIConverter().convert(doc).output.semantic_models[0].dimensions[0]

        assert dim.label == "Status"
        assert dim.config is not None
        assert dim.config.meta == {"hidden": True, "group_label": "Order Info"}

    def test_metric_display_name_and_extended_metadata_round_trip(self) -> None:
        forward = MSIToOssieConverter().convert(
            _manifest(
                semantic_models=[
                    semantic_model_with_guaranteed_meta(
                        name="orders",
                        measures=[_measure("revenue", agg=AggregationType.SUM, expr="amount")],
                    )
                ],
                metrics=[
                    _simple_metric(
                        "revenue",
                        "revenue",
                        config=PydanticSemanticLayerElementConfig(
                            meta={"group_label": "Revenue", "desired_direction": "higher_is_better"}
                        ),
                    )
                ],
            )
        ).output
        forward.metrics[0] = forward.metrics[0].model_copy(update={"display_name": "Total Revenue"})

        back = OssieToMSIConverter().convert(forward).output
        metric = back.metrics[0]
        assert metric.label == "Total Revenue"
        assert metric.config is not None
        assert metric.config.meta["group_label"] == "Revenue"
        assert metric.config.meta["desired_direction"] == "higher_is_better"
