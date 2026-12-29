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

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from ossie_hex.ossie import OssieDialectName

from ...hex import HexDialect, HexDialectName, HexEntityId, HexModel
from ...ossie.namespace import OssieNamespace
from ...util.context import Context
from ..problem_code import ExportProblemCode
from .analysis import ExportAnalysis
from .assignment import ExportAssignment
from .hex_ids import ExportHexIds

logger = logging.getLogger(__name__)


class ExportContext(Context[ExportProblemCode]):
    """Context for exporting from Ossie specification to Hex specification."""

    # global scope
    ossie_dialect: OssieDialectName | None
    hex_dialect: HexDialect

    # conversion state
    _ossie_namespace: OssieNamespace
    _hex_ids: ExportHexIds
    _analysis: ExportAnalysis
    _assignment: ExportAssignment
    _hex_models: dict[HexEntityId, HexModel]

    # fields scope
    _unique_dimension_ids: set[HexEntityId] | None
    _dataset_name: str | None

    def __init__(self) -> None:
        super().__init__(logger=logger)
        self._ossie_namespace = OssieNamespace()
        self._hex_ids = ExportHexIds(ossie_namespace=self._ossie_namespace)
        self._analysis = ExportAnalysis()
        self._assignment = ExportAssignment()
        self._hex_models = {}

        # do not init ossie_dialect to a default value (even None). always get
        # an explicit value from the caller.

    def set_ossie_dialect(self, ossie_dialect: OssieDialectName | None) -> None:
        self.ossie_dialect = ossie_dialect

    def set_hex_dialect(self, hex_dialect: HexDialect) -> None:
        self.hex_dialect = hex_dialect

    def _set_dialects(
        self, ossie_dialect: OssieDialectName | None, hex_dialect: HexDialectName
    ) -> None:
        """Convenience method for tests to set the dialects."""
        self.ossie_dialect = ossie_dialect
        self.hex_dialect = HexDialect(hex_dialect)

    @property
    def ossie_namespace(self) -> OssieNamespace:
        return self._ossie_namespace

    @property
    def hex_ids(self) -> ExportHexIds:
        return self._hex_ids

    @property
    def analysis(self) -> ExportAnalysis:
        return self._analysis

    @property
    def assignment(self) -> ExportAssignment:
        return self._assignment

    def add_hex_model(self, value: HexModel | None) -> None:
        if value is None:
            return
        self._hex_models[value.id] = value

    def hex_models(self) -> list[HexModel]:
        return list(self._hex_models.values())

    def hex_model_by_id(self, id: HexEntityId) -> HexModel | None:
        return self._hex_models.get(id)

    @contextmanager
    def fields_scope(
        self,
        *,
        unique_dimension_ids: set[HexEntityId],
        dataset_name: str,
    ) -> Iterator[None]:
        self._unique_dimension_ids = unique_dimension_ids
        self._dataset_name = dataset_name
        try:
            with self.problem_scope("fields"):
                yield
        finally:
            self._unique_dimension_ids = None
            self._dataset_name = None

    def is_unique_dimension(self, dimension_id: HexEntityId) -> bool:
        if self._unique_dimension_ids is None:
            raise _ExportFieldsScopeNotSetError
        return dimension_id in self._unique_dimension_ids

    @property
    def dataset_name(self) -> str:
        if self._dataset_name is None:
            raise _ExportFieldsScopeNotSetError
        return self._dataset_name


class _ExportFieldsScopeNotSetError(ValueError):
    """Internal logic error. Fields scope not set."""
