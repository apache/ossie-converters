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

from ossie import OssieDataset, OssieMetric, OssieRelationship, OssieSemanticModel

from .context import ExportContext
from .load_ossie_dataset import load_ossie_dataset
from .load_ossie_model_metric import load_ossie_model_metric
from .load_ossie_namespace import load_ossie_namespace
from .load_ossie_relationship import validate_ossie_relationship


def load_ossie_semantic_model(
    semantic_model: OssieSemanticModel,
    *,
    ctx: ExportContext,
) -> OssieSemanticModel:
    """Load an Ossie semantic model

    Validates dataset fields and model-scoped metrics while preserving their expressions.
    Loads dataset-scoped metrics with their parent datasets.
    Removes invalid relationships.
    """
    # Keep declarations even when loading drops a field or metric with unusable SQL.
    load_ossie_namespace(semantic_model, ctx=ctx)
    datasets = _load_ossie_datasets(semantic_model.datasets, ctx=ctx)

    relationships: list[OssieRelationship] | None = None
    if semantic_model.relationships:
        relationships = _load_ossie_relationships(semantic_model.relationships, ctx=ctx)

    model_metrics: list[OssieMetric] | None = None
    if semantic_model.metrics:
        model_metrics = _load_ossie_model_metrics(semantic_model.metrics, ctx=ctx)

    semantic_model = semantic_model.model_copy(
        update={
            "datasets": datasets,
            "relationships": relationships,
            "metrics": model_metrics,
        }
    )
    return semantic_model


def _load_ossie_datasets(
    datasets: list[OssieDataset],
    *,
    ctx: ExportContext,
) -> list[OssieDataset]:
    result = list[OssieDataset]()
    with ctx.problem_scope("datasets"):
        for dataset in datasets:
            if dataset := load_ossie_dataset(dataset, ctx=ctx):
                result.append(dataset)
    return result


def _load_ossie_relationships(
    relationships: list[OssieRelationship],
    *,
    ctx: ExportContext,
) -> list[OssieRelationship]:
    result = list[OssieRelationship]()
    with ctx.problem_scope("relationships"):
        for relationship in relationships:
            if validate_ossie_relationship(relationship, ctx=ctx):
                result.append(relationship)
    return result


def _load_ossie_model_metrics(
    model_metrics: list[OssieMetric],
    *,
    ctx: ExportContext,
) -> list[OssieMetric]:
    result = list[OssieMetric]()
    with ctx.problem_scope("metrics"):
        for model_metric in model_metrics:
            if model_metric := load_ossie_model_metric(model_metric, ctx=ctx):
                result.append(model_metric)
    return result
