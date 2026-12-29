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

from typing import Any

from ossie import OssieCardinality, OssieRelationship

from ..hex import HexEntityId, HexRelation, HexRelationType, HexSql, hex_dimension_ref
from ..ossie.namespace import AmbiguousReference
from .context import (
    RELATIONSHIP_DIRECTIONS,
    ExportContext,
    RelationshipAnalysis,
    RelationshipAnalysisEdge,
    RelationshipAssignment,
)


def analyze_ossie_relationship(
    ossie_relationship: OssieRelationship,
    *,
    ctx: ExportContext,
) -> RelationshipAnalysis | None:
    """Return both possible directions of a valid Ossie relationship."""

    with ctx.problem_scope(ossie_relationship.name):
        if (
            ctx.hex_ids.for_relationship(ossie_relationship.name) is None
            or ctx.hex_ids.for_dataset(ossie_relationship.from_dataset) is None
            or ctx.hex_ids.for_dataset(ossie_relationship.to) is None
            or _resolve_join_fields(ossie_relationship, ctx=ctx) is None
        ):
            return None

        edges: list[RelationshipAnalysisEdge] = []
        for direction in RELATIONSHIP_DIRECTIONS:
            if direction == "from_to":
                source = ossie_relationship.from_dataset
                target = ossie_relationship.to
            else:
                source = ossie_relationship.to
                target = ossie_relationship.from_dataset
            edges.append(
                RelationshipAnalysisEdge(
                    direction=direction,
                    source=source,
                    target=target,
                )
            )
        analysis = RelationshipAnalysis(
            name=ossie_relationship.name,
            edges=edges,
        )
        return analysis


def convert_ossie_relationship(
    ossie_relationship: OssieRelationship,
    *,
    ctx: ExportContext,
) -> list[tuple[HexRelation, HexEntityId]] | None:
    """Convert and assign every planned direction of a relationship."""

    with ctx.problem_scope(ossie_relationship.name):
        hex_relation_id = ctx.hex_ids.for_relationship(ossie_relationship.name)
        results: list[tuple[HexRelation, HexEntityId]] = []

        with ctx.problem_scope("ai_context"):
            if ossie_relationship.ai_context is not None:
                ctx.warn("Not supported", code="ai-context")

        with ctx.problem_scope("nonportable_extensions"):
            if ossie_relationship.nonportable_extensions is not None:
                ctx.warn("Not supported", code="custom-extensions")

        if not hex_relation_id:
            return None

        assignments = ctx.assignment.for_relationship(ossie_relationship.name)
        if not assignments:
            if ctx.analysis.for_relationship(ossie_relationship.name) is not None:
                ctx.error("No assignments found")
            return None

        # Field IDs can change during namespace finalization after assignment.
        join_fields = _resolve_join_fields(ossie_relationship, ctx=ctx)
        if join_fields is None:
            return None
        for assignment in assignments:
            source_model_id = ctx.hex_ids.for_dataset(assignment.source)
            if not source_model_id:
                ctx.error(f"Source model not available: {assignment.source}")
                continue
            target_model_id = ctx.hex_ids.for_dataset(assignment.target)
            if not target_model_id:
                ctx.error(f"Target model not available: {assignment.target}")
                continue
            relation_type = _hex_relation_type(ossie_relationship, assignment)
            local_ids, remote_ids = _ordered_dimension_ids(join_fields, assignment)
            join_sql = _hex_join_sql(hex_relation_id, local_ids, remote_ids)

            spec: dict[str, Any] = {
                "id": hex_relation_id,
                "type": relation_type,
                "join_sql": join_sql,
            }
            if target_model_id != hex_relation_id:
                spec["target"] = target_model_id
            hex_relation = HexRelation(**spec)
            results.append((hex_relation, source_model_id))

        # Attributes not set:
        # - HexRelation.visibility: Ossie does not support this concept

        return results


def assign_ossie_relationship(
    ossie_relationship: OssieRelationship,
    conversion: list[tuple[HexRelation, str]] | None,
    *,
    ctx: ExportContext,
) -> None:
    if conversion is None:
        return
    with ctx.problem_scope(ossie_relationship.name):
        for hex_relation, hex_model_id in conversion:
            hex_model = ctx.hex_model_by_id(hex_model_id)
            if hex_model is None:
                ctx.error(
                    f"Unable to find model to attach relation. Model: {hex_model_id}"
                )
                return
            hex_model.relations.append(hex_relation)


def _resolve_join_fields(
    relationship: OssieRelationship, *, ctx: ExportContext
) -> tuple[list[HexEntityId], list[HexEntityId]] | None:
    from_ids: list[HexEntityId] = []
    to_ids: list[HexEntityId] = []
    for dataset, fields, ids in (
        (relationship.from_dataset, relationship.from_columns, from_ids),
        (relationship.to, relationship.to_columns, to_ids),
    ):
        for field in fields:
            try:
                dimension_id = ctx.hex_ids.resolve_field_ref(dataset, field)
            except AmbiguousReference as e:
                ctx.error(str(e))
                return None
            if dimension_id is None:
                ctx.error(f"Unable to resolve field {dataset}.{field} to a Hex ID")
                return None
            ids.append(dimension_id)
    return from_ids, to_ids


def _hex_relation_type(
    ossie_relationship: OssieRelationship, assignment: RelationshipAssignment
) -> HexRelationType:
    # Hex RelationType is from the model the relation is attached to.
    cardinality = ossie_relationship.cardinality or OssieCardinality.MANY_TO_ONE
    if cardinality is OssieCardinality.ONE_TO_ONE:
        return HexRelationType.ONE_TO_ONE
    if assignment.direction == "from_to":
        if cardinality is OssieCardinality.ONE_TO_MANY:
            return HexRelationType.ONE_TO_MANY
        return HexRelationType.MANY_TO_ONE
    if cardinality is OssieCardinality.ONE_TO_MANY:
        return HexRelationType.MANY_TO_ONE
    return HexRelationType.ONE_TO_MANY


def _ordered_dimension_ids(
    join_fields: tuple[list[HexEntityId], list[HexEntityId]],
    assignment: RelationshipAssignment,
) -> tuple[list[HexEntityId], list[HexEntityId]]:
    from_ids, to_ids = join_fields
    if assignment.direction == "from_to":
        local_ids, remote_ids = from_ids, to_ids
    else:
        local_ids, remote_ids = to_ids, from_ids
    return local_ids, remote_ids


def _hex_join_sql(
    hex_relation_id: HexEntityId,
    local_ids: list[HexEntityId],
    remote_ids: list[HexEntityId],
) -> HexSql:
    conditions: list[HexSql] = []
    for local, remote in zip(local_ids, remote_ids, strict=True):
        local_ref = hex_dimension_ref(local)
        remote_ref = hex_dimension_ref(remote, relation_id=hex_relation_id)
        conditions.append(f"{local_ref} = {remote_ref}")
    return " AND ".join(conditions)
