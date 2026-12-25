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

from functools import lru_cache
from typing import Literal

from ..util.parse_sql import exp, parse_one
from .ossie_dialect_name import PORTABLE_OSSIE_DIALECT, OssieDialectName


class AmbiguousReference(ValueError):
    """Multiple declarations in an invalid Ossie model match the same reference.

    Fields and dataset-scoped metrics must have unique names within a dataset.
    Regular identifiers are case-insensitive, so declaring both ``amount`` and
    ``Amount`` violates this rule. Both resolve to ``AMOUNT``.
    """


class OssieNamespace:
    """A representation of the unique identifiers declared in an Ossie semantic model."""

    def __init__(self) -> None:
        self._dataset_names = _NameIndex()
        # Fields and metrics share a namespace, but only fields can satisfy
        # field references. Both indexes use the dataset name exactly as declared.
        self._fields_by_dataset_name: dict[str, _NameIndex] = {}
        self._metrics_by_dataset_name: dict[str, _NameIndex] = {}

    def add_dataset(self, dataset_name: str) -> None:
        """Register a dataset name."""
        if not self.has_dataset(dataset_name):
            self._dataset_names.add(dataset_name)
            self._fields_by_dataset_name[dataset_name] = _NameIndex()
            self._metrics_by_dataset_name[dataset_name] = _NameIndex()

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

    def resolve_field_ref(self, dataset_name: str, field_name: str) -> str | None:
        """Resolve a field reference within a dataset whose declared name is known."""
        fields = self._fields_by_dataset_name.get(dataset_name)
        if fields is None:
            return None
        return fields.resolve(field_name, reference=f"{dataset_name}.{field_name}")

    def resolve_column(
        self, column: exp.Column, *, dialect: OssieDialectName
    ) -> tuple[str, str] | None:
        """Resolve a field reference in SQL to the declared dataset and field names.

        Both names need resolution because the dataset qualifier is itself a
        reference. The author can quote either identifier independently.

        Returns:
            ``(dataset_name, field_name)`` as declared in the Ossie model,
            or ``None`` if either identifier is unknown or the field is unqualified.
        """
        return self._resolve_qualified_name(column, dialect=dialect, kind="field")

    def resolve_local_field(
        self, dataset_name: str, column: exp.Column, *, dialect: OssieDialectName
    ) -> str | None:
        """Resolve an unqualified SQL field within its declaring dataset."""
        fields = self._fields_by_dataset_name.get(dataset_name)
        if (
            fields is None
            or column.table
            or not isinstance(column.this, exp.Identifier)
        ):
            return None
        return fields.resolve(column.this, dialect=dialect, reference=column)

    def add_dataset_metric(self, dataset_name: str, metric_name: str) -> None:
        """Register a metric name under its parent dataset's name."""
        self.add_dataset(dataset_name)
        self._metrics_by_dataset_name[dataset_name].add(metric_name)

    def has_dataset_metric(self, dataset_name: str, metric_name: str) -> bool:
        """Check for an exact match against the declared dataset and metric names."""
        metrics = self._metrics_by_dataset_name.get(dataset_name)
        return metrics is not None and metric_name in metrics

    def conflicts_with_field(self, dataset_name: str, metric_name: str) -> bool:
        """Check whether a metric and a field declare the same Ossie identifier."""
        fields = self._fields_by_dataset_name.get(dataset_name)
        return fields is not None and fields.conflicts_with(metric_name)

    def resolve_dataset_metric_ref(
        self, column: exp.Column, *, dialect: OssieDialectName
    ) -> tuple[str, str] | None:
        """Resolve a SQL reference to a metric declared on a dataset.

        Returns:
            ``(dataset_name, metric_name)`` as declared in the Ossie model,
            or ``None`` if the reference does not name a dataset-scoped metric.
        """
        if column.db or column.catalog:
            return None
        return self._resolve_qualified_name(
            column, dialect=dialect, kind="dataset metric"
        )

    def _resolve_qualified_name(
        self,
        column: exp.Column,
        *,
        dialect: OssieDialectName,
        kind: Literal["field", "dataset metric"],
    ) -> tuple[str, str] | None:
        table = column.args.get("table")
        member = column.this
        if not isinstance(table, exp.Identifier) or not isinstance(
            member, exp.Identifier
        ):
            return None
        dataset_name = self._dataset_names.resolve(
            table, dialect=dialect, reference=column, kind=kind
        )
        if dataset_name is None:
            return None
        if kind == "field":
            names = self._fields_by_dataset_name[dataset_name]
        else:
            names = self._metrics_by_dataset_name[dataset_name]
        member_name = names.resolve(
            member, dialect=dialect, reference=column, kind=kind
        )
        if member_name is None:
            return None
        return dataset_name, member_name


class _NameIndex:
    """Index declared names within one namespace."""

    def __init__(self) -> None:
        self._declared: set[str] = set()
        # Each key maps to the declared spelling or None if it is ambiguous.
        # Match the Ossie validator for metadata and vendor SQL. It ignores
        # case even for quoted vendor references, though the database may not.
        self._folded: dict[str, str | None] = {}
        # Ossie SQL preserves quoted spelling and uppercases regular names.
        self._portable: dict[str, str | None] = {}

    def __contains__(self, name: str) -> bool:
        return name in self._declared

    def add(self, name: str) -> None:
        """Mark a normalized name ambiguous if a different spelling shares it."""
        self._declared.add(name)
        for index, key in (
            (self._folded, name.casefold()),
            (self._portable, _declared_name(name)),
        ):
            if index.setdefault(key, name) != name:
                index[key] = None

    def resolve(
        self,
        name: str | exp.Identifier,
        *,
        reference: str | exp.Column,
        dialect: OssieDialectName | None = None,
        kind: str = "field",
    ) -> str | None:
        """Return the declared spelling or None if the name is unknown.

        Raise AmbiguousReference if multiple spellings match.
        """
        if isinstance(name, exp.Identifier) and dialect == PORTABLE_OSSIE_DIALECT:
            index = self._portable
            key = name.name if name.quoted else name.name.upper()
        else:
            index = self._folded
            text = name if isinstance(name, str) else name.name
            key = text.casefold()
        if key in index and index[key] is None:
            raise AmbiguousReference(f"Ambiguous {kind} reference: {reference}")
        return index.get(key)

    def conflicts_with(self, name: str) -> bool:
        """Compare declarations using Ossie SQL identifier rules."""
        return _declared_name(name) in self._portable


@lru_cache
def _declared_name(name: str) -> str:
    """Names that require quotes, such as Order ID, retain their spelling."""
    if name.isidentifier():
        return name.upper()
    try:
        column = parse_one(f"x.{name}", into=exp.Condition)
    except Exception:  # noqa: BLE001
        return name
    if (
        isinstance(column, exp.Column)
        and isinstance(column.this, exp.Identifier)
        and not column.this.quoted
        and column.name == name
    ):
        return name.upper()
    return name
