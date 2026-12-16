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


class OssieNamespace:
    """A representation of the unique identifiers declared in an Ossie semantic model."""

    def __init__(self) -> None:
        # Each key is a dataset name exactly as declared.
        self._fields_by_dataset_name: dict[str, set[str]] = {}

    def add_dataset(self, dataset_name: str) -> None:
        """Register a dataset name."""
        self._fields_by_dataset_name.setdefault(dataset_name, set())

    def add_field(self, dataset_name: str, field_name: str) -> None:
        """Register an Ossie field name under its parent dataset's name."""
        self.add_dataset(dataset_name)
        self._fields_by_dataset_name[dataset_name].add(field_name)

    def has_dataset(self, dataset_name: str) -> bool:
        """Check for a dataset with this exact name."""
        return dataset_name in self._fields_by_dataset_name

    def has_field(self, dataset_name: str, field_name: str) -> bool:
        """Check for an exact match against the declared dataset and field names."""
        fields = self._fields_by_dataset_name.get(dataset_name)
        return fields is not None and field_name in fields
