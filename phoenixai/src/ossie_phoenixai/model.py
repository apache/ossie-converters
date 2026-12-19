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

"""The state of one conversion: the model's elements as the phases of `convert` find them.

Each element keeps its path in the document (`datasets[1].fields[0]`) for warnings. An element
that cannot be converted is marked omitted, with the reason given once in a warning, and the
elements that depend on it are omitted in turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from sqlglot import exp

from ossie_phoenixai.expressions import Expression
from ossie_phoenixai.sql import key, order


@dataclass
class Source:
    """A dataset's `source`: a table or view (`parts`, catalog first), or a query."""

    parts: list[str] | None = None
    query: str | None = None


@dataclass(eq=False)
class Field:
    dataset: Dataset
    spec: dict[str, Any]
    path: str
    expression: Expression | None = None
    # The source column when the expression is that column alone.
    bare_column: str | None = None
    omitted: bool = False
    rendered: str | None = None  # the expression over the dataset's source, once rendered
    base_name: str = ""
    public_name: str = ""

    @property
    def name(self) -> str:
        return self.spec["name"]


@dataclass(eq=False)
class Key:
    role: str  # PRIMARY or UNIQUE
    fields: list[Field]

    def field_set(self) -> frozenset[Field]:
        return frozenset(self.fields)


@dataclass(eq=False)
class Dataset:
    spec: dict[str, Any]
    path: str
    source: Source | None = None
    # By name as written: the validator rejects only names repeated exactly, and `convert`
    # resolves a reference to one of them by Ossie's rules.
    fields: dict[str, Field] = field(default_factory=dict)
    metrics: dict[str, Metric] = field(default_factory=dict)
    keys: list[Key] = field(default_factory=list)
    grain: Key | None = None
    grain_dims: list[str] = field(default_factory=list)
    # The helper metrics of its base view: (metric, k, leaf) for the k-th aggregate (from 1) of
    # a main-view metric that reads this dataset, in the order the view lists them.
    helpers: list[tuple[Metric, int, Leaf]] = field(default_factory=list)
    component: int = -1
    object_name: str = ""
    # The name of the helper view of a query source.
    source_view_name: str = ""
    omitted: bool = False

    @property
    def name(self) -> str:
        return self.spec["name"]

    @property
    def keyless(self) -> bool:
        """A dataset without a key: its grain is all its fields."""
        return not self.keys

    def live_fields(self) -> list[Field]:
        return [f for f in self.fields.values() if not f.omitted]


@dataclass(eq=False)
class Relationship:
    """A relationship, read as a foreign key: `many_fields` of `many` reference the key
    `one_fields` of `one`. `from_fields` and `to_fields` keep the document's direction."""

    spec: dict[str, Any]
    path: str
    many: Dataset
    many_fields: list[Field]
    one: Dataset
    one_fields: list[Field]
    from_dataset: Dataset
    from_fields: list[Field]
    to_dataset: Dataset
    to_fields: list[Field]

    @property
    def name(self) -> str:
        return self.spec["name"]


@dataclass(frozen=True, eq=False)
class Step:
    """One relationship walked to `end`; `forward` is from its many side."""

    relationship: Relationship
    end: Dataset
    forward: bool


@dataclass(frozen=True)
class Binding:
    """What a reference is bound to: a source column, a field, or a metric (through AGG)."""

    dataset: Dataset | None = None
    column: str | None = None
    field: Field | None = None
    metric: Metric | None = None


@dataclass(eq=False)
class Leaf:
    """One aggregate call of a metric, evaluated over the rows of its owner dataset; or an
    `AGG(source.measure)`, a measure of the owner's source (`measure`)."""

    node: exp.Expression
    refs: list[exp.Column] = field(default_factory=list)
    measure: str | None = None
    # The index in `refs` where the references of a FILTER (WHERE ...) clause start.
    filter_from: int | None = None
    owner: Dataset | None = None
    helper_name: str | None = None


class Placement(Enum):
    BASE = "base"  # whole in one base view
    MAIN = "main"  # in the main view, its aggregates as helper metrics of base views


@dataclass(eq=False)
class Metric:
    spec: dict[str, Any]
    path: str
    dataset: Dataset | None  # None for a model-scoped metric
    expression: Expression | None = None
    bindings: dict[int, Binding] = field(default_factory=dict)
    leaves: list[Leaf] = field(default_factory=list)
    leaf_refs: set[int] = field(default_factory=set)
    has_window: bool = False
    references: list[Metric] = field(default_factory=list)
    omitted: bool = False
    component: int = -1
    placement: Placement | None = None
    base_owner: Dataset | None = None
    # A window metric of a component of several datasets, or a metric that reads one: it is
    # computed in its base view only, and the main view does not publish it.
    base_only: bool = False
    # Its name in its base view (when it is computed there), and in the view a query reads.
    base_name: str = ""
    public_name: str = ""

    @property
    def name(self) -> str:
        return self.spec["name"]

    @property
    def label(self) -> str:
        return (
            f"metric '{self.dataset.name}.{self.name}'" if self.dataset else f"metric '{self.name}'"
        )

    def order_key(self) -> tuple[str, bool, tuple[str, str], str]:
        """Metrics are processed in name order (`order`), a model-scoped one before the
        dataset-scoped ones whose names fold alike, and those by dataset name."""
        scoped = self.dataset is not None
        return key(self.name), scoped, order(self.dataset.name if scoped else ""), self.name
