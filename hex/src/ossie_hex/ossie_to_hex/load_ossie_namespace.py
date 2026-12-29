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

from ossie import OssieSemanticModel

from .context import ExportContext


def load_ossie_namespace(
    semantic_model: OssieSemanticModel, *, ctx: ExportContext
) -> None:
    """Register datasets, fields and dataset-scoped metrics before loading them."""
    for dataset in semantic_model.datasets:
        with ctx.problem_scope("datasets", dataset.name):
            ctx.ossie_namespace.add_dataset(dataset.name)
            for field in dataset.fields or []:
                with ctx.problem_scope("fields", field.name):
                    ctx.ossie_namespace.add_field(dataset.name, field.name)
            for metric in dataset.metrics or []:
                with ctx.problem_scope("metrics", metric.name):
                    ctx.ossie_namespace.add_dataset_metric(dataset.name, metric.name)
                    if ctx.ossie_namespace.conflicts_with_field(
                        dataset.name, metric.name
                    ):
                        ctx.error(
                            f"Dataset metric '{metric.name}' shares its name with "
                            f"a field in dataset '{dataset.name}'.",
                            code="duplicate-name",
                        )
