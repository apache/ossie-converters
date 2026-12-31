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

"""CSN to Apache Ossie ontology emitter.

The mapping rules implemented here follow the CSN/Ossie semantics document
(``docs/csn-mapping.md``), construct by construct:

===========================================  ==========================================
CSN construct                                Apache Ossie construct
===========================================  ==========================================
``kind: type`` with ``enum``                 ``ValueType`` + closed-world ``requires``
Scalar element with a domain                 ``ValueType`` ``extends`` a built-in
``length``                                   ``requires: LENGTH(x) <= n``, also in ``description``
``key`` element                              Identifying relationship + ``identify_by``
Compound ``key``                             Several identifying relationships
``cds.Boolean`` element                      Unary relationship (no ``roles``)
Association to one, joined on target key     Relationship to the target ``EntityType``
Association to one, managed (no ``on``)      Relationship to the target ``EntityType``
Association to one, joined on source key     Relationship to the target's identifier
Association to many                          Relationship with no ``multiplicity``
Association to many, inverse of a FK         Reverse verbalization on that FK relationship
Role view of another entity                  ``extends`` + ``derived_by EXISTS(...)``
``@EndUserText.label``                       ``description`` and ``verbalizes``
===========================================  ==========================================
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .csn import CDS_WITHOUT_ONTOLOGY_BUILTIN, CsnModel, Definition, Element, JoinCondition
from .curation import Curation
from .naming import relationship_name, value_type_name

#: The ontology specification version this emitter targets.
ONTOLOGY_VERSION = "0.3.0.dev0"

#: Emission role of a CSN element, decided by :func:`_plan_entity`.
IDENTITY_SCALAR = "identity_scalar"
ATTRIBUTE_SCALAR = "attribute_scalar"
FLAG = "flag"
FOREIGN_KEY_ASSOCIATION = "foreign_key_association"
BACK_REFERENCE_ASSOCIATION = "back_reference_association"
COLLECTION_ASSOCIATION = "collection_association"


class ConversionError(ValueError):
    """Raised when a CSN document cannot be expressed in the ontology spec."""


@dataclass
class ValueTypeSpec:
    """A value-type concept with its final name, indexed by the original domain."""

    derived_name: str
    name: str
    extends: str
    description: str | None = None
    requires: list[str] = field(default_factory=list)


@dataclass
class RelationshipPlan:
    """One emitted relationship, with the CSN element it came from."""

    kind: str
    csn_element: str
    name: str
    role_concept: str | None = None
    role_is_entity: bool = False
    multiplicity: str | None = None
    identifying: bool = False
    description: str | None = None
    verbalizes: list[str] = field(default_factory=list)
    role_name: str | None = None

    def role_placeholder(self) -> str:
        suffix = f":{self.role_name}" if self.role_name else ""
        return f"{{{self.role_concept}{suffix}}}"


@dataclass
class ConceptPlan:
    """One emitted entity-type concept."""

    name: str
    definition: Definition
    description: str | None = None
    extends: list[str] = field(default_factory=list)
    derived_by: list[str] = field(default_factory=list)
    identify_by: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    relationships: list[RelationshipPlan] = field(default_factory=list)

    def relationship_for_element(self, csn_element: str) -> RelationshipPlan | None:
        for relationship in self.relationships:
            if relationship.csn_element == csn_element:
                return relationship
        return None


@dataclass
class RoleView:
    """A CSN entity that is a role view of another (SAP business-partner roles)."""

    parent: Definition
    association: Element
    #: Element on the role view that carries the parent's key.
    back_reference_element: str


@dataclass
class Conversion:
    """The full emission plan, kept as data so tests can assert on rules."""

    model: CsnModel
    curation: Curation
    value_types: dict[str, ValueTypeSpec] = field(default_factory=dict)
    concepts: list[ConceptPlan] = field(default_factory=list)
    role_views: dict[str, RoleView] = field(default_factory=dict)
    #: target entity -> [(source entity, to-many association, target FK element)]
    inverse_associations: dict[str, list[tuple[str, str, str]]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    #: ``definition[.element]: @annotation`` for every annotation not carried.
    dropped_annotations: list[str] = field(default_factory=list)

    def concept_by_name(self, name: str) -> ConceptPlan | None:
        for concept in self.concepts:
            if concept.name == name:
                return concept
        return None


# ---------------------------------------------------------------------------
# Constraint expressions
# ---------------------------------------------------------------------------


def _literal(value: Any) -> str:
    return str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else f"'{value}'"


def fixed_value_constraint(concept: str, enum: dict[str, Any]) -> str:
    """CSN fixed values become a closed-world constraint.

    The ontology expression language has comparison and boolean operators but
    no ``IN``, so the closed set is written as a disjunction of equalities, the
    form the spec's own corpus uses. Declaration order is preserved so the
    emitted expression is stable.
    """
    return " OR ".join(f"{concept} == {_literal((entry or {}).get('val', symbol))}" for symbol, entry in enum.items())


def length_note(length: int) -> str:
    """A CSN ``length``, as recorded in the value type's description."""
    return f"CSN length {length}."


def length_constraint(concept: str, length: int) -> str:
    """A CSN ``length`` as a ``requires`` constraint, in the merged example's form.

    ``LENGTH`` is an ``OSSIE_SQL_2026`` function and the SAP Business Partner
    example in apache/ossie uses exactly this form, so the converter emits it.
    The reference ontology parser does not accept it yet; that is reported as a
    warning, and the length is kept in the description as well.
    """
    return f"LENGTH({concept}) <= {length}"


def length_warning(concept: str) -> str:
    return (
        f"value type {concept}: `LENGTH` is an `OSSIE_SQL_2026` function, but the reference ontology "
        "parser does not accept it in `requires`; the length is also recorded in the description"
    )


def mandatory_constraint(concept: str, relationship: str) -> str:
    """Each part of a compound identifier is required to exist."""
    return f"{concept}.{relationship}"


def role_derivation(parent_concept: str, relationship: str) -> str:
    """The closed-world reading of an SAP role: the parent carries the role key."""
    return f"EXISTS ( {parent_concept}.{relationship} )"


# ---------------------------------------------------------------------------
# Descriptions and verbalizations
# ---------------------------------------------------------------------------


def _joined(*parts: str | None) -> str | None:
    kept = [p.strip() for p in parts if p and p.strip()]
    return " ".join(kept) or None


def _default_concept_description(definition: Definition) -> str | None:
    label = f"{definition.label}." if definition.label else None
    return _joined(label, f"CSN source: entity {definition.simple_name}.", definition.comment)


def _default_element_description(element: Element) -> str | None:
    label = f"{element.label}." if element.label else None
    return _joined(label, f"CSN element {element.name}.", element.comment)


def _default_verbalizations(plan: RelationshipPlan, concept_name: str, element: Element) -> list[str]:
    """Template verbalizations, used when the overlay supplies none.

    ``verbalizes`` is required by the ontology schema, so the emitter always
    produces at least one sentence. These templates are structural placeholders:
    a curated model replaces them with the language its agents should read.
    """
    subject = f"{{{concept_name}}}"
    if plan.kind == FLAG:
        return [f"{subject} is flagged {element.label or element.name}"]
    role = plan.role_placeholder()
    if plan.identifying and plan.multiplicity == "OneToOne":
        return [f"{subject} is identified by {role}", f"{role} identifies {subject}"]
    if plan.kind == COLLECTION_ASSOCIATION:
        return [f"{subject} has many {role}", f"{role} belongs to {subject}"]
    if plan.role_is_entity:
        return [f"{subject} references {role}", f"{role} is referenced by {subject}"]
    return [f"{subject} has {role}"]


# ---------------------------------------------------------------------------
# Structural analysis
# ---------------------------------------------------------------------------


def _target(model: CsnModel, element: Element) -> Definition | None:
    return model.resolve(element.target)


def _detect_role_views(model: CsnModel) -> dict[str, RoleView]:
    """Find entities that are role views of another entity.

    An SAP role view (``I_Customer`` over ``BusinessPartner``) shows up in CSN as
    a to-one association from the parent to the role entity whose ``ON``
    condition equates the *parent's own key* with a *non-key* element of the role
    entity. That direction is the tell: a plain foreign key points at the
    target's key, a role view points back at the source's.
    """
    role_views: dict[str, RoleView] = {}
    for parent in model.entities():
        parent_keys = {e.name for e in parent.key_elements}
        for element in parent.elements.values():
            if not element.is_association or element.is_to_many:
                continue
            target = _target(model, element)
            if target is None or target.kind != "entity":
                continue
            target_keys = {e.name for e in target.key_elements}
            for condition in element.on:
                remote, local = condition.remote_element, condition.local_element
                if local in parent_keys and remote in target.elements and remote not in target_keys:
                    role_views.setdefault(
                        target.name,
                        RoleView(parent=parent, association=element, back_reference_element=remote),
                    )
    return role_views


def _inverse_fold(model: CsnModel, source: Definition, association: Element, target: Definition) -> str | None:
    """The target's foreign-key element that a to-many association is the inverse of.

    ``Customer._SalesArea`` (to many, ``ON _SalesArea.Customer = Customer``) and
    ``CustomerSalesArea._Customer`` (to one, ``ON _Customer.Customer = Customer``)
    describe one link. Returns the target's local element (``Customer``) when the
    target carries a to-one association back to ``source`` joined on the same
    element pair; ``None`` otherwise.
    """
    if not association.on:
        return None
    source_keys = {e.name for e in source.key_elements}
    for condition in association.on:
        remote, local = condition.remote_element, condition.local_element
        if local not in source_keys or remote not in target.elements:
            continue
        for back in target.elements.values():
            if not back.is_association or back.is_to_many or back.target != source.name:
                continue
            for back_condition in back.on:
                if back_condition.local_element == remote and back_condition.remote_element == local:
                    return remote
    return None


def _scalar_domain(model: CsnModel, element: Element) -> str:
    """The derived value-type name a scalar element was registered under.

    An element typed by a CSN named scalar type (``P : s.Payload``) uses that
    type's value type; any other scalar element is its own domain.
    """
    named_type = model.resolve(element.type)
    if named_type is not None and named_type.kind == "type" and named_type.builtin:
        return value_type_name(named_type.label, named_type.simple_name)
    return value_type_name(element.label, element.name)


def _local_field(condition: JoinCondition, definition: Definition) -> str | None:
    """The source element a join condition's local side refers to, if it is one.

    Only a bare element path or one rooted at ``$self``/``$projection`` names a
    local field; ``$user.locale`` and other paths do not, even when the source
    happens to declare an element of the same name.
    """
    local = condition.local
    if len(local) == 2 and local[0] in ("$self", "$projection"):
        local = local[1:]
    if len(local) == 1 and local[0] in definition.elements:
        return local[0]
    return None


def _identifying_value_type(conversion: Conversion, definition: Definition) -> str | None:
    """The value type a single-key entity is referenced by, if it has one."""
    keys = definition.key_elements
    if len(keys) != 1 or keys[0].is_association:
        return None
    derived = _scalar_domain(conversion.model, keys[0])
    spec = conversion.value_types.get(derived)
    return spec.name if spec else None


def _plan_entity(conversion: Conversion, definition: Definition) -> ConceptPlan:
    """Decide what each element of an entity becomes."""
    model, curation = conversion.model, conversion.curation
    simple_name = definition.simple_name
    role_view = conversion.role_views.get(definition.name)

    concept = ConceptPlan(
        name=simple_name,
        definition=definition,
        description=curation.concept_description(
            simple_name, _default_concept_description(definition)
        ),
    )

    # Elements consumed by another construct rather than emitted on their own:
    # a folded foreign key, and the two elements a role view inherits.
    consumed: dict[str, Element] = {}
    folds: dict[str, Element] = {}  # local FK element name -> association element
    for element in definition.elements.values():
        if not element.is_association or element.is_to_many:
            continue
        target = _target(model, element)
        if target is None:
            conversion.warnings.append(
                f"{definition.name}.{element.name}: association target {element.target!r} is not "
                "in this CSN document; relationship omitted"
            )
            continue
        target_keys = {e.name for e in target.key_elements}
        # Conditions joining a direct target key path to a real local field.
        eligible = [
            (c.remote[1], local)
            for c in element.on
            if len(c.remote) == 2
            and c.remote[1] in target_keys
            and (local := _local_field(c, definition)) is not None
        ]
        if not eligible or {remote for remote, _ in eligible} != target_keys:
            continue  # not a foreign key: part of the target's key is bound elsewhere (`localized`: $user.locale)
        folds[eligible[0][1]] = element
        consumed[element.name] = element

    if role_view is not None:
        # A role view inherits identity from its parent, so neither its own key
        # nor its foreign key back to the parent becomes a relationship.
        for key_element in definition.key_elements:
            consumed[key_element.name] = key_element
        back_reference = definition.elements.get(role_view.back_reference_element)
        if back_reference is not None:
            consumed[back_reference.name] = back_reference
        parent_concept = role_view.parent.simple_name
        parent_relationship = relationship_name(role_view.association.name, parent_concept)
        parent_relationship = curation.relationship(
            parent_concept, role_view.association.name
        ).get("rename", parent_relationship)
        concept.extends = [parent_concept]
        concept.derived_by = [role_derivation(parent_concept, parent_relationship)]
        # The spec does not say whether `identify_by` is inherited through
        # `extends`, so a role view restates its parent's identifier explicitly.
        parent_plan = conversion.concept_by_name(parent_concept)
        if parent_plan is not None:
            concept.identify_by = list(parent_plan.identify_by)

    for element in definition.elements.values():
        if element.name in consumed:
            continue

        if element.name in folds:
            association = folds[element.name]
            target = _target(model, association)
            plan = RelationshipPlan(
                kind=FOREIGN_KEY_ASSOCIATION,
                csn_element=element.name,
                name=relationship_name(element.name, simple_name),
                role_concept=target.simple_name,
                role_is_entity=True,
                multiplicity="ManyToOne",
                identifying=element.is_key,
            )
            source_element = element
        elif element.is_association:
            target = _target(model, element)
            if target is None:
                continue
            if element.is_to_many and _inverse_fold(model, definition, element, target) is not None:
                # The target already holds this fact as a foreign-key relationship
                # back to us. One relationship, verbalized in both directions,
                # rather than two declarations of the same link.
                conversion.inverse_associations.setdefault(target.name, []).append(
                    (definition.name, element.name, _inverse_fold(model, definition, element, target))
                )
                continue
            if element.is_to_many:
                plan = RelationshipPlan(
                    kind=COLLECTION_ASSOCIATION,
                    csn_element=element.name,
                    name=relationship_name(element.name, simple_name, to_many=True),
                    role_concept=target.simple_name,
                    role_is_entity=True,
                )
            elif not element.on:
                # A managed association declares no ON condition: CAP generates
                # the foreign key from the target's own key, so this is a plain
                # reference to the target entity.
                plan = RelationshipPlan(
                    kind=FOREIGN_KEY_ASSOCIATION,
                    csn_element=element.name,
                    name=relationship_name(element.name, simple_name),
                    role_concept=target.simple_name,
                    role_is_entity=True,
                    multiplicity="ManyToOne",
                    identifying=element.is_key,
                )
            else:
                # A to-one association joined on this entity's own key: it
                # carries the target's identifier, not the target's population.
                role_concept = _identifying_value_type(conversion, target)
                if role_concept is None:
                    role_concept, role_is_entity = target.simple_name, True
                    conversion.warnings.append(
                        f"{definition.name}.{element.name}: target {target.simple_name} has no "
                        "single-element identifier; relationship points at the entity instead of "
                        "its identifier"
                    )
                else:
                    role_is_entity = False
                plan = RelationshipPlan(
                    kind=BACK_REFERENCE_ASSOCIATION,
                    csn_element=element.name,
                    name=relationship_name(element.name, simple_name),
                    role_concept=role_concept,
                    role_is_entity=role_is_entity,
                    multiplicity="ManyToOne",
                )
            source_element = element
        elif element.builtin == "Boolean":
            # A flag is a proposition about the entity, not a value it has, so
            # it becomes a unary relationship with no roles.
            plan = RelationshipPlan(
                kind=FLAG,
                csn_element=element.name,
                name=relationship_name(element.name, simple_name),
            )
            source_element = element
        else:
            derived = _scalar_domain(model, element)
            spec = conversion.value_types.get(derived)
            plan = RelationshipPlan(
                kind=IDENTITY_SCALAR if element.is_key else ATTRIBUTE_SCALAR,
                csn_element=element.name,
                name=relationship_name(element.name, simple_name),
                role_concept=spec.name if spec else curation.value_type_name(derived),
                multiplicity="ManyToOne",
                identifying=element.is_key,
            )
            source_element = element

        overlay = curation.relationship(simple_name, plan.csn_element)
        plan.name = overlay.get("rename", plan.name)
        plan.description = curation.relationship_description(
            simple_name, plan.csn_element, _default_element_description(source_element)
        )
        concept.relationships.append(plan)

    identifying = [r for r in concept.relationships if r.identifying]
    if len(identifying) == 1:
        # A single-element identifier is one-to-one in both directions.
        identifying[0].multiplicity = "OneToOne"
    if identifying or not concept.identify_by:
        concept.identify_by = [r.name for r in identifying]
    if len(identifying) > 1:
        # Compound identity: every part must exist for the entity to be identified.
        concept.requires = [mandatory_constraint(concept.name, r.name) for r in identifying]

    for plan in concept.relationships:
        # The declaring concept already names the implicit first role.
        if plan.role_concept == concept.name:
            plan.role_name = "target" if concept.name != "target" else "target_role"
        overlay = curation.relationship(simple_name, plan.csn_element)
        plan.verbalizes = list(overlay.get("verbalizes") or []) or _default_verbalizations(
            plan, concept.name, definition.elements[plan.csn_element]
        )

    # Reverse readings contributed by inverse to-many associations on other entities.
    for source_name, source_element, local_fk in conversion.inverse_associations.get(definition.name, []):
        plan = concept.relationship_for_element(local_fk)
        source = model.definitions[source_name]
        if plan is None:
            continue
        overlay = curation.relationship(source.simple_name, source_element)
        subject = plan.role_placeholder() if plan.role_name else f"{{{source.simple_name}}}"
        reverse = list(overlay.get("verbalizes") or []) or [
            f"{subject} has many {{{concept.name}}}",
        ]
        plan.verbalizes.extend(v for v in reverse if v not in plan.verbalizes)

    return concept


def _has_string_domain(source: Definition | Element) -> bool:
    """A binary byte limit cannot constrain the length of its String fallback."""
    return source.builtin == "String" and source.type not in CDS_WITHOUT_ONTOLOGY_BUILTIN


def _value_type_names(conversion: Conversion, domains: set[str]) -> dict[str, str]:
    """Reserve entity and requested names before assigning any generated suffix."""
    entities: dict[str, str] = {}
    for entity in conversion.model.entities():
        name = entity.simple_name
        if name in entities:
            raise ConversionError(f"entities {entities[name]} and {entity.name} share the concept name {name!r}")
        entities[name] = entity.name

    names: dict[str, str] = {}
    reserved = dict(entities)
    for derived in sorted(domains):
        overlay = conversion.curation.value_type(derived)
        if derived in entities and "rename" not in overlay:
            continue
        name = overlay.get("rename", derived)
        if not isinstance(name, str) or not name:
            raise ConversionError(f"value_types.{derived}.rename must be a nonempty string")
        if name in reserved:
            raise ConversionError(
                f"duplicate concept {name!r} for {reserved[name]} and value_types.{derived}. "
                "Choose a distinct value type name in the curation overlay."
            )
        names[derived] = name
        reserved[name] = f"value_types.{derived}"

    for derived in sorted(domains - names.keys()):
        name = f"{derived}Value"
        suffix = 2
        while name in reserved:
            name = f"{derived}Value{suffix}"
            suffix += 1
        names[derived] = name
        reserved[name] = f"value_types.{derived}"
    return names


def _collect_value_types(conversion: Conversion) -> None:
    """Build the value-type registry from CSN named types and element domains."""
    model, curation = conversion.model, conversion.curation
    sources: list[tuple[str, Definition | Element]] = []
    for definition in model.definitions.values():
        if definition.kind == "type" and definition.builtin:
            sources.append((value_type_name(definition.label, definition.simple_name), definition))
    for definition in model.entities():
        for element in definition.elements.values():
            if element.is_association or element.builtin in (None, "Boolean"):
                continue
            named_type = model.resolve(element.type)
            if named_type is not None and named_type.kind == "type":
                continue  # already registered from the named type itself
            sources.append((value_type_name(element.label, element.name), element))

    names = _value_type_names(conversion, {derived for derived, _ in sources})
    # Compare domains before curation. Keep fallback types distinct from
    # actual strings and from each other even though they all extend String.
    domains: dict[str, tuple[str | None, tuple[str, ...]]] = {}
    for derived, source in sources:
        final = names[derived]
        extends = source.builtin
        assert extends is not None  # Only scalar sources enter the registry.
        requires: list[str] = []
        description = _joined(source.label, source.comment)
        if source.enum:
            requires.append(fixed_value_constraint(final, source.enum))
        elif source.length is not None and _has_string_domain(source):
            description = _joined(description, length_note(source.length))
            requires.append(length_constraint(final, source.length))
            if derived not in domains and requires[-1] in curation.value_type_requires(derived, requires):
                conversion.warnings.append(length_warning(final))

        fallback = source.type in CDS_WITHOUT_ONTOLOGY_BUILTIN
        domain = (source.type if fallback else extends, tuple(requires))
        if derived in domains:
            if domains[derived] != domain:
                conversion.warnings.append(
                    f"value type {final}: CSN elements sharing this "
                    "domain name disagree on type or constraints; keeping the first definition"
                )
            continue
        domains[derived] = domain
        if fallback:
            conversion.warnings.append(
                f"value type {final}: Ossie has no built-in concept for "
                f"{source.type}. Using `extends: [{extends}]` loses the original type."
            )
        conversion.value_types[derived] = ValueTypeSpec(
            derived_name=derived,
            name=final,
            extends=extends,
            description=curation.value_type_description(derived, description),
            requires=curation.value_type_requires(derived, requires),
        )


#: The one CSN annotation this converter carries (as ``description``).
CARRIED_ANNOTATIONS = frozenset({"@EndUserText.label"})


def _report_dropped_annotations(conversion: Conversion) -> None:
    """Every annotation other than the label is dropped, and said so.

    The pinned ontology schema accepts an open ``annotations`` object on the
    document, concepts, relationships and roles (apache/ossie#146). This
    converter does not map CSN annotations such as ``@ODM.entityName``,
    ``@Semantics.*`` or ``@ObjectModel.*`` into it yet: a schema that accepts a
    key does not say what it means, so mapping them is a separate change with
    its own tests. Until then they are reported as dropped, never lost silently.
    """
    for definition in conversion.model.definitions.values():
        for key in sorted(set(definition.annotations) - CARRIED_ANNOTATIONS):
            conversion.dropped_annotations.append(f"{definition.name}: {key}")
        for element in definition.elements.values():
            for key in sorted(set(element.annotations) - CARRIED_ANNOTATIONS):
                conversion.dropped_annotations.append(f"{definition.name}.{element.name}: {key}")
    if conversion.dropped_annotations:
        conversion.warnings.append(
            f"{len(conversion.dropped_annotations)} CSN annotation(s) were dropped; the ontology schema "
            "accepts `annotations`, but this converter does not map them yet: "
            + "; ".join(conversion.dropped_annotations)
        )


def convert(model: CsnModel, curation: Curation | None = None) -> Conversion:
    """Analyze a CSN model and produce the emission plan."""
    conversion = Conversion(model=model, curation=curation or Curation())
    conversion.role_views = _detect_role_views(model)
    _collect_value_types(conversion)
    for definition in model.entities():
        conversion.concepts.append(_plan_entity(conversion, definition))
    _report_dropped_annotations(conversion)
    return conversion


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _render_value_type(spec: ValueTypeSpec) -> dict[str, Any]:
    rendered: dict[str, Any] = {
        "name": spec.name,
        "type": "ValueType",
    }
    if spec.description:
        rendered["description"] = spec.description
    rendered["extends"] = [spec.extends]
    if spec.requires:
        rendered["requires"] = list(spec.requires)
    return rendered


def _render_relationship(plan: RelationshipPlan) -> dict[str, Any]:
    rendered: dict[str, Any] = {"name": plan.name}
    if plan.description:
        rendered["description"] = plan.description
    if plan.role_concept is not None:
        role = {"concept": plan.role_concept}
        if plan.role_name:
            role["name"] = plan.role_name
        rendered["roles"] = [role]
    if plan.multiplicity is not None:
        rendered["multiplicity"] = plan.multiplicity
    rendered["verbalizes"] = list(plan.verbalizes)
    return rendered


def _render_concept(plan: ConceptPlan) -> dict[str, Any]:
    rendered: dict[str, Any] = {"name": plan.name, "type": "EntityType"}
    if plan.description:
        rendered["description"] = plan.description
    if plan.extends:
        rendered["extends"] = list(plan.extends)
    if plan.derived_by:
        rendered["derived_by"] = list(plan.derived_by)
    if plan.identify_by:
        rendered["identify_by"] = list(plan.identify_by)
    if plan.requires:
        rendered["requires"] = list(plan.requires)
    if plan.relationships:
        rendered["relationships"] = [_render_relationship(r) for r in plan.relationships]
    return rendered


def render(conversion: Conversion, *, name: str | None = None, description: str | None = None) -> dict[str, Any]:
    """Render an emission plan as an ontology document.

    Value types are emitted before entity types, each in stable derivation
    order, so the output is byte-identical for identical inputs.
    """
    from .mappings import render_ontology_mappings  # local import: mappings depend on this module

    curation_model = conversion.curation.model
    model_name = name or curation_model.get("name")
    if not model_name:
        raise ConversionError(
            "no ontology name: pass name= or set `model.name` in the curation overlay"
        )

    document: dict[str, Any] = {"version": ONTOLOGY_VERSION, "name": model_name}
    model_description = description or curation_model.get("description")
    if model_description:
        document["description"] = model_description

    document["concepts"] = [
        _render_value_type(spec) for spec in conversion.value_types.values()
    ] + [_render_concept(plan) for plan in conversion.concepts]

    mappings = render_ontology_mappings(conversion)
    if mappings:
        document["ontology_mappings"] = mappings
    return document


def csn_to_ossie(
    csn_document: dict[str, Any],
    curation_document: dict[str, Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Convert a CSN document to an Apache Ossie ontology document."""
    from .csn import parse_csn
    from .curation import parse_curation

    conversion = convert(parse_csn(csn_document), parse_curation(curation_document))
    return render(conversion, name=name, description=description)
