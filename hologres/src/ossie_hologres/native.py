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

"""The subset of hg_semantic_view_properties.model_yaml supported by Hologres."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Name = Annotated[str, Field(min_length=1, pattern=r"^[^\x00]+$")]


class NativeModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    def as_dict(self) -> dict:
        return self.model_dump(by_alias=True, exclude_none=True, exclude_unset=True)


class BaseTable(NativeModel):
    database: Name | None = None
    schema_name: Name | None = Field(default=None, alias="schema")
    table: Name

    @property
    def parts(self) -> list[str]:
        if self.database and not self.schema_name:
            raise ValueError(f"{self.table}: database requires schema")
        return [s for s in (self.database, self.schema_name, self.table) if s]


class PrimaryKey(NativeModel):
    columns: list[Name] = Field(min_length=1)


class Member(NativeModel):
    name: Name
    expr: Name
    description: str | None = None


class Table(NativeModel):
    name: Name
    base_table: BaseTable
    primary_key: PrimaryKey | None = None
    dimensions: list[Member] = Field(default_factory=list)
    metrics: list[Member] = Field(default_factory=list)

    @property
    def keys(self) -> list[str]:
        return self.primary_key.columns if self.primary_key else []


class ColumnPair(NativeModel):
    left_column: Name
    right_column: Name | None = None


class Relationship(NativeModel):
    name: Name | None = None
    left_table: Name
    right_table: Name
    relationship_columns: list[ColumnPair] = Field(min_length=1)
    relationship_type: Literal["many_to_one"] = "many_to_one"


def check_unique(names, where: str) -> None:
    seen = set()
    for name in names:
        if name.casefold() in seen:
            raise ValueError(f"{where}: duplicate name {name!r}")
        seen.add(name.casefold())


class View(NativeModel):
    name: Name
    description: str | None = None
    tables: list[Table] = Field(min_length=1)
    relationships: list[Relationship] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_bindings(self):
        check_unique((t.name for t in self.tables), "tables")
        check_unique((r.name for r in self.relationships if r.name), "relationships")
        check_unique(
            (m.name for t in self.tables for m in t.dimensions + t.metrics),
            "view dimensions and metrics",
        )
        tables = {t.name: t for t in self.tables}
        for table in self.tables:
            check_unique(table.keys, f"{table.name}.primary_key")
        for i, rel in enumerate(self.relationships):
            where = rel.name or f"relationships[{i}]"
            if rel.left_table not in tables or rel.right_table not in tables:
                raise ValueError(f"{where}: unknown table alias")
            keys = tables[rel.right_table].keys
            pairs = rel.relationship_columns
            # REFERENCES alias without a column list omits right_column in 5.1.
            if len(pairs) != len(keys) or any(
                pair.right_column is not None and pair.right_column != key
                for pair, key in zip(pairs, keys)
            ):
                raise ValueError(
                    f"{where}: REFERENCES must match {rel.right_table} primary key {keys}"
                )
        return self
