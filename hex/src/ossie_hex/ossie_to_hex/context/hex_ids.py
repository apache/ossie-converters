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

from collections.abc import MutableMapping
from dataclasses import dataclass, field

from ...hex import HexEntityId
from ...ossie import OssieDialectName
from ...ossie.namespace import OssieNamespace
from ...util.parse_sql import exp


@dataclass
class ExportHexIds:
    """Hex identifiers indexed by the Ossie names that produced them."""

    ossie_namespace: OssieNamespace
    datasets: MutableMapping[str, HexEntityId] = field(default_factory=dict)
    fields: MutableMapping[tuple[str, str], HexEntityId] = field(default_factory=dict)
    dataset_metrics: MutableMapping[tuple[str, str], HexEntityId] = field(
        default_factory=dict
    )
    model_metrics: MutableMapping[str, HexEntityId] = field(default_factory=dict)
    relationships: MutableMapping[str, HexEntityId] = field(default_factory=dict)

    def set_for_dataset(self, name: str, hex_id: HexEntityId) -> None:
        self.datasets[name] = hex_id

    def for_dataset(self, name: str) -> HexEntityId | None:
        return self.datasets.get(name)

    def set_for_field(
        self, dataset_name: str, field_name: str, hex_id: HexEntityId
    ) -> None:
        self.fields[(dataset_name, field_name)] = hex_id

    def for_field(
        self,
        dataset_name: str,
        field_name: str,
    ) -> HexEntityId | None:
        return self.fields.get((dataset_name, field_name))

    def resolve_field_ref(
        self, dataset_name: str, field_name: str
    ) -> HexEntityId | None:
        """Look up the current Hex ID for an Ossie field reference."""
        declared_field_name = self.ossie_namespace.resolve_field_ref(
            dataset_name, field_name
        )
        if declared_field_name is None:
            return None
        return self.for_field(dataset_name, declared_field_name)

    def resolve_column(
        self, column: exp.Column, *, dialect: OssieDialectName
    ) -> tuple[str, str] | None:
        """Resolve a SQL reference for metric assignment.

        Metric assignment uses the declared names because the dimension ID
        can change when the namespace is finalized.

        Returns:
            ``(dataset_name, field_name)`` as declared in the Ossie model,
            or ``None`` if the reference is unresolved or either name lacks a Hex ID.
        """
        pair = self.ossie_namespace.resolve_column(column, dialect=dialect)
        if pair is None:
            return None
        dataset, field = pair
        if self.for_dataset(dataset) is None or self.for_field(dataset, field) is None:
            return None
        return pair

    def set_for_model_metric(self, name: str, hex_id: HexEntityId) -> None:
        self.model_metrics[name] = hex_id

    def for_model_metric(self, name: str) -> HexEntityId | None:
        return self.model_metrics.get(name)

    def set_for_relationship(self, name: str, hex_id: HexEntityId) -> None:
        self.relationships[name] = hex_id

    def for_relationship(self, name: str) -> HexEntityId | None:
        return self.relationships.get(name)

    def set_for_dataset_metric(
        self, dataset_name: str, metric_name: str, hex_id: HexEntityId
    ) -> None:
        self.dataset_metrics[(dataset_name, metric_name)] = hex_id

    def for_dataset_metric(
        self, dataset_name: str, metric_name: str
    ) -> HexEntityId | None:
        return self.dataset_metrics.get((dataset_name, metric_name))

    def resolve_dataset_metric_ref(
        self, column: exp.Column, *, dialect: OssieDialectName
    ) -> tuple[str, str] | None:
        """Resolve a dataset metric reference for model metric assignment.

        Returns:
            ``(dataset_name, metric_name)`` as declared in the Ossie model,
            or ``None`` if the reference is unresolved or either name lacks a Hex ID.
        """
        pair = self.ossie_namespace.resolve_dataset_metric_ref(column, dialect=dialect)
        if pair is None:
            return None
        dataset_name, metric_name = pair
        if (
            self.for_dataset(dataset_name) is None
            or self.for_dataset_metric(dataset_name, metric_name) is None
        ):
            return None
        return pair

    def discard_dataset_metric(self, dataset_name: str, metric_name: str) -> None:
        """Forget the Hex ID of a dataset metric that could not be exported."""
        self.dataset_metrics.pop((dataset_name, metric_name), None)
