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

import json
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from ossie_celonis import (
    ConversionError,
    build_ontology_documents,
    celonis_to_ossie_bundle,
    ossie_to_celonis,
    validate_ontology_documents,
)
from ossie_celonis.cli import main
from test_converter import entity, identifier, pig  # noqa: F401 (shared fixture)


@pytest.fixture
def context_pig(pig):
    system = entity("ERP", "INFORMATION_SYSTEM")
    system.pop("fields")
    system.pop("primaryKeys")
    pig["informationSystems"] = [system]
    edge = pig["relationships"][0]
    edge.update(
        target=deepcopy(system["entityIdentifier"]),
        cardinality="ONE_TO_ONE",
        description="Orders originate in ERP",
    )
    return pig


def bundle(pig):
    with pytest.warns(UserWarning, match="Preserved"):
        return celonis_to_ossie_bundle(pig)


def export(b, **kwargs):
    return ossie_to_celonis(
        b["semantic_model"], ontology=b["ontology"], mapping=b["mapping"], **kwargs
    )


def concepts(b):
    return {c["name"]: c for c in b["ontology"]["concepts"]}


def mapping_metadata(b):
    return b["mapping"]["nonportable_extensions"][0]["data"]


def type_relation(b):
    record = mapping_metadata(b)["type_relationships"][0]
    return next(
        r
        for r in concepts(b)[record["concept"]]["relationships"]
        if r["name"] == record["name"]
    )


def test_complete_context_projection_and_native_fidelity(context_pig):
    original = deepcopy(context_pig)
    b = bundle(context_pig)
    before = deepcopy(b)
    assert set(concepts(b)) == {
        "demo_Order",
        "demo_Customer",
        "demo_Created",
        "demo_ERP",
    }
    assert all(c["type"] == "EntityType" for c in concepts(b).values())
    order = concepts(b)["demo_Order"]
    assert order["identify_by"] == ["field_ID"]
    assert (
        next(r for r in order["relationships"] if r["name"] == "field_ID")[
            "multiplicity"
        ]
        == "OneToOne"
    )
    assert "multiplicity" not in type_relation(
        b
    )  # Type-edge cardinality is preserved only in the native extension.
    assert type_relation(b)["roles"] == [{"concept": "demo_ERP", "name": "target"}]
    assert len(b["mapping"]["concept_mappings"]) == 3  # No invented ERP rows.
    cm = b["mapping"]["concept_mappings"][0]
    assert cm["object_mappings"][0]["referent_mappings"] == [
        {"relationship": "field_ID", "expression": '"demo/Order"."ID"'}
    ]
    customer_link = next(
        n
        for n in cm["link_mappings"][0]["children"]
        if n["object_mapping"]["concept"] == "demo_Customer"
    )
    assert (
        customer_link["object_mapping"]["referent_mappings"][0]["expression"]
        == '"demo/Order"."CUSTOMERID"'
    )
    assert export(b) == original
    assert context_pig == original and b == before


@pytest.mark.parametrize("structural_edit", [False, True])
def test_one_to_one_join_multiplicity_after_edits(context_pig, structural_edit):
    context_pig["relationships"][1]["cardinality"] = "ONE_TO_ONE"
    b = bundle(context_pig)
    model = b["semantic_model"]
    join = model["relationships"][0]
    join["ai_context"] = "Updated business context"
    if structural_edit:
        join["from_columns"] = ["ID"]
    ontology, mapping = build_ontology_documents(model)
    regenerated = {"semantic_model": model, "ontology": ontology, "mapping": mapping}
    record = next(
        r for r in mapping_metadata(regenerated)["joins"] if r["join"] == join["name"]
    )
    relation = next(
        r
        for r in concepts(regenerated)[record["concept"]]["relationships"]
        if r["name"] == record["name"]
    )
    assert relation["multiplicity"] == ("ManyToOne" if structural_edit else "OneToOne")
    restored = export(regenerated)
    assert restored["relationships"][1]["cardinality"] == (
        "MANY_TO_ONE" if structural_edit else "ONE_TO_ONE"
    )


def test_cli_round_trip_without_relationship_bucket(tmp_path):
    original = {"objects": [entity("Order")]}
    source, core, output = (
        tmp_path / name for name in ("celonis.json", "model.yaml", "out.json")
    )
    source.write_text(json.dumps(original))
    with pytest.warns(UserWarning, match="no binding"):
        main(["celonis-to-ossie", "-i", str(source), "-o", str(core)])
    main(["ossie-to-celonis", "-i", str(core), "-o", str(output)])
    assert json.loads(output.read_text()) == original


def test_add_type_edge_when_relationship_bucket_was_absent():
    original = {"objects": [entity("Order"), entity("Customer")]}
    with pytest.warns(UserWarning, match="no binding"):
        b = celonis_to_ossie_bundle(original)
    concepts(b)["demo_Order"]["relationships"].append(
        {
            "name": "relatedTo",
            "roles": [{"concept": "demo_Customer"}],
            "verbalizes": ["{demo_Order} relates to {demo_Customer}"],
        }
    )
    restored = export(b)
    assert len(restored["relationships"]) == 1
    assert restored["relationships"][0]["relationshipType"] == "TYPE_TO_TYPE"


def test_composite_identity_and_foreign_key_mapping(context_pig):
    order, customer = context_pig["objects"]
    order["fields"].append({"id": "Tenant", "dataType": "INTEGER"})
    customer["fields"].append({"id": "Tenant", "dataType": "INTEGER"})
    customer["primaryKeys"] = ["Tenant", "ID"]
    join = context_pig["relationships"][1]
    join["foreignKeyMappings"].append(
        {"sourceField": {"id": "Tenant"}, "targetField": {"id": "Tenant"}}
    )
    b = bundle(context_pig)
    assert concepts(b)["demo_Customer"]["identify_by"] == ["field_Tenant", "field_ID"]
    cm = b["mapping"]["concept_mappings"][0]
    link = next(
        n
        for n in cm["link_mappings"][0]["children"]
        if n["object_mapping"]["concept"] == "demo_Customer"
    )
    assert link["object_mapping"]["referent_mappings"] == [
        {"relationship": "field_Tenant", "expression": '"demo/Order"."TENANT"'},
        {"relationship": "field_ID", "expression": '"demo/Order"."CUSTOMERID"'},
    ]
    assert export(b) == context_pig


def test_concepts_without_keys_and_unsupported_values(context_pig):
    context_pig["objects"][0]["primaryKeys"] = []
    context_pig["objects"][0]["fields"].append(
        {"id": "NativeValue", "dataType": "UNKNOWN"}
    )
    with pytest.warns(UserWarning) as caught:
        b = celonis_to_ossie_bundle(context_pig)
    assert any("no representable key" in str(w.message) for w in caught)
    assert any("No ontology value type" in str(w.message) for w in caught)
    assert "identify_by" not in concepts(b)["demo_Order"]
    assert "demo_Order" not in {m["concept"] for m in b["mapping"]["concept_mappings"]}
    assert export(b) == context_pig


def test_names_are_safe_and_collision_free(context_pig):
    other = entity("Order")
    other["entityIdentifier"]["namespace"] = "demo!"
    context_pig["objects"].append(other)
    # Distinct names that sanitize to the same identifier.
    context_pig["informationSystems"].extend(
        [entity("a-b", "INFORMATION_SYSTEM"), entity("a_b", "INFORMATION_SYSTEM")]
    )
    with pytest.warns(UserWarning):
        b = celonis_to_ossie_bundle(context_pig)
    names = list(concepts(b))
    assert len(names) == len(set(n.casefold() for n in names)) == 7
    assert export(b) == context_pig


def test_type_endpoint_resolution_and_case_insensitivity(context_pig):
    context_pig["relationships"][0]["target"]["name"] = "erp"
    b = bundle(context_pig)
    assert type_relation(b)["roles"][0]["concept"] == "demo_ERP"
    assert export(b) == context_pig
    context_pig["relationships"][0]["target"]["name"] = "missing"
    with pytest.warns(UserWarning), pytest.raises(
        ConversionError, match="Unresolved ontology"
    ):
        celonis_to_ossie_bundle(context_pig)


def test_only_delimited_case_distinct_datasets_keep_separate_join_mappings():
    model = {
        "version": "0.3.0.dev0",
        "name": "example",
        "datasets": [
            {
                "name": name,
                "source": name,
                "primary_key": ["ID"],
                "fields": [
                    {
                        "name": "ID",
                        "datatype": "Integer",
                        "expression": {"sql": "ID"},
                    },
                    {
                        "name": field,
                        "datatype": "String",
                        "expression": {"sql": field},
                    },
                ],
            }
            for name, field in [("Orders", "UpperValue"), ("orders", "LowerValue")]
        ],
        "relationships": [
            {
                "name": "case_distinct_join",
                "from": "Orders",
                "to": "orders",
                "from_columns": ["ID"],
                "to_columns": ["ID"],
            }
        ],
    }
    with pytest.raises(ConversionError, match="Dataset identity collision: orders"):
        build_ontology_documents(model)

    # Delimited dataset names retain their spelling even when case differs.
    for dataset in model["datasets"]:
        dataset["name"] = "demo/" + dataset["name"]
    model["relationships"][0].update({"from": "demo/Orders", "to": "demo/orders"})
    ontology, mapping = build_ontology_documents(model)
    components = {c["name"]: c for c in ontology["concepts"]}
    records = mapping["nonportable_extensions"][0]["data"]["concepts"]
    by_dataset = {r["dataset"]: r["concept"] for r in records}
    assert set(by_dataset) == {"demo/Orders", "demo/orders"}
    assert len(components) == len(set(by_dataset.values())) == 2
    mappings = {m["concept"]: m for m in mapping["concept_mappings"]}
    assert set(mappings) == set(components)
    for dataset, field in [("demo/Orders", "UpperValue"), ("demo/orders", "LowerValue")]:
        concept = by_dataset[dataset]
        assert components[concept]["identify_by"] == ["field_ID"]
        assert mappings[concept]["object_mappings"][0]["referent_mappings"] == [
            {"relationship": "field_ID", "expression": f'"{dataset}"."ID"'}
        ]
        child = mappings[concept]["link_mappings"][0]["children"][0]
        assert child["object_mapping"]["expression"] == f'"{dataset}"."{field.upper()}"'
    target = mappings[by_dataset["demo/Orders"]]["link_mappings"][0]["children"][-1]
    assert target["object_mapping"]["concept"] == by_dataset["demo/orders"]
    assert target["object_mapping"]["referent_mappings"][0]["expression"] == '"demo/Orders"."ID"'
    join = components[by_dataset["demo/Orders"]]["relationships"][-1]
    assert join["roles"][0]["concept"] == by_dataset["demo/orders"]
    validate_ontology_documents(model, ontology, mapping)


def shared_key_model(names):
    return {
        "version": "0.3.0.dev0",
        "name": "example",
        "datasets": [
            {
                "name": name,
                "source": name,
                "primary_key": ["id"],
                "fields": [
                    {"name": field, "datatype": "String", "expression": {"sql": field}}
                    for field in ("id", "label")
                ],
            }
            for name in (*names, "items")
        ],
    }


@pytest.mark.parametrize("names", [
    ("orders", "Orders"),
    ("Orders", "orders"),
    ("orders", "ORDERS", "Orders"),
    ("straße", "STRASSE"),
    ("i", "ı"),
])
def test_mapping_rejects_ambiguous_dataset_qualifiers(names):
    with pytest.raises(ConversionError, match=f"Dataset identity collision: {names[1]}"):
        build_ontology_documents(shared_key_model(names))


@pytest.mark.filterwarnings("error:.*no representable key")
def test_dataset_collision_precedes_keyless_mapping_warnings():
    model = shared_key_model(("orders", "Orders"))
    del model["datasets"][0]["primary_key"]
    with pytest.raises(ConversionError, match="Dataset identity collision: Orders"):
        build_ontology_documents(model)


def test_mapping_distinguishes_shared_keys_and_properties_across_datasets():
    names = ("orders", "returns", "select", "NoT", "from")
    model = shared_key_model(names)
    ontology, mapping = build_ontology_documents(model)
    records = mapping["nonportable_extensions"][0]["data"]["concepts"]
    by_concept = {r["concept"]: r["dataset"] for r in records}
    assert len(mapping["concept_mappings"]) == len(names) + 1
    for cm in mapping["concept_mappings"]:
        dataset = by_concept[cm["concept"]]
        qualifier = dataset if dataset in ("select", "NoT") else dataset.upper()
        key = cm["object_mappings"][0]["referent_mappings"][0]
        value = cm["link_mappings"][0]["children"][0]["object_mapping"]
        assert key["expression"] == f'"{qualifier}"."ID"'
        assert value["expression"] == f'"{qualifier}"."LABEL"'
    validate_ontology_documents(model, ontology, mapping)
    model["datasets"][1]["name"] = "Orders"
    with pytest.raises(ConversionError, match="Dataset identity collision: Orders"):
        validate_ontology_documents(model, ontology, mapping)
    model["datasets"][1]["name"] = "returns"
    key["expression"] = '"orders"."ID"'
    with pytest.raises(ConversionError, match="unknown dataset/field"):
        validate_ontology_documents(model, ontology, mapping)


def test_duplicate_native_dataset_identity_is_rejected(context_pig):
    model = bundle(context_pig)["semantic_model"]
    duplicate = deepcopy(model["datasets"][0])
    duplicate["name"] += "_copy"
    model["datasets"].append(duplicate)
    with pytest.raises(ConversionError, match="Duplicate native ontology entity"):
        build_ontology_documents(model)


def test_concept_and_property_description_edits(context_pig):
    b = bundle(context_pig)
    concepts(b)["demo_Order"]["description"] = "Updated order meaning"
    concepts(b)["demo_ERP"]["description"] = "System of record"
    field = next(
        r
        for r in concepts(b)["demo_Order"]["relationships"]
        if r["name"] == "field_CustomerID"
    )
    field["description"] = "Customer identifier"
    restored = export(b)
    assert restored["objects"][0]["description"] == "Updated order meaning"
    assert restored["objects"][0]["fields"][1]["description"] == "Customer identifier"
    assert restored["informationSystems"][0]["description"] == "System of record"
    regenerated = bundle(restored)
    assert concepts(regenerated)["demo_Order"]["description"] == "Updated order meaning"


def test_conflicting_descriptions_fail(context_pig):
    b = bundle(context_pig)
    concepts(b)["demo_Order"]["description"] = "Ontology edit"
    b["semantic_model"]["datasets"][0]["description"] = "Different core edit"
    with pytest.raises(ConversionError, match="Conflicting core"):
        export(b)


def test_type_edge_edit_delete_and_add(context_pig):
    b = bundle(context_pig)
    type_relation(b)["description"] = "Updated origin"
    type_relation(b)["roles"][0]["concept"] = "demo_Customer"
    restored = export(b)
    edge = restored["relationships"][0]
    assert edge["description"] == "Updated origin"
    assert edge["target"]["name"] == "Customer"
    assert edge["cardinality"] == "ONE_TO_ONE"
    b = bundle(context_pig)
    old_name = type_relation(b)["name"]
    order = concepts(b)["demo_Order"]
    order["relationships"] = [
        r for r in order["relationships"] if r["name"] != old_name
    ]
    order["relationships"].append(
        {
            "name": "handledBy",
            "roles": [{"concept": "demo_ERP"}],
            "description": "ERP handles orders",
            "verbalizes": ["{demo_Order} is handled by {demo_ERP}"],
        }
    )
    restored = export(b, namespace="new")
    assert not any(
        r["entityIdentifier"]["name"] == "RelatedTo" for r in restored["relationships"]
    )
    edge = next(
        r
        for r in restored["relationships"]
        if r["entityIdentifier"]["name"] == "handledBy"
    )
    assert edge["relationshipType"] == "TYPE_TO_TYPE"
    assert edge["entityIdentifier"]["namespace"] == "new"
    assert edge["target"]["entityType"] == "INFORMATION_SYSTEM"
    assert edge["description"] == "ERP handles orders"
    assert "foreignKeyMappings" not in edge
    again = bundle(restored)
    assert export(again) == restored


@pytest.mark.parametrize(
    "mutation,match",
    [
        (lambda b: b["mapping"]["ontology_ref"].update(name="wrong"), "ontology_ref"),
        (
            lambda b: b["mapping"]["semantic_model_ref"].update(name="wrong"),
            "semantic_model_ref",
        ),
        (
            lambda b: b["ontology"]["concepts"].append(
                deepcopy(b["ontology"]["concepts"][0])
            ),
            "Duplicate",
        ),
        (
            lambda b: type_relation(b)["roles"][0].update(concept="unknown"),
            "Unknown ontology role",
        ),
        (
            lambda b: concepts(b)["demo_Order"].update(identify_by=["missing"]),
            "Unknown identifying",
        ),
        (
            lambda b: concepts(b)["demo_Order"].update(extends=["demo_Order"]),
            "inheritance cycle",
        ),
        (
            lambda b: b["mapping"]["concept_mappings"][0]["object_mappings"][0][
                "referent_mappings"
            ][0].update(expression='"demo/Order"."missing"'),
            "unknown dataset/field",
        ),
        (
            lambda b: b["mapping"]["concept_mappings"][0]["object_mappings"][0][
                "referent_mappings"
            ][0].update(expression="COUNT(*)"),
            "only quoted",
        ),
        (
            lambda b: concepts(b)["demo_Order"].update(requires=["something"]),
            "Unsupported identity",
        ),
        (
            lambda b: b["semantic_model"]["datasets"][0].update(
                primary_key=["CustomerID"]
            ),
            "Core fields, keys or joins changed",
        ),
        (
            lambda b: b["mapping"]["concept_mappings"][0]["object_mappings"][0][
                "referent_mappings"
            ][0].update(expression='"demo/Order"."CUSTOMERID"'),
            "Editing mapping",
        ),
    ],
)
def test_invalid_or_untranslatable_companions_fail(context_pig, mutation, match):
    b = bundle(context_pig)
    mutation(b)
    with pytest.raises(ConversionError, match=match):
        export(b)


def test_new_core_model_can_be_enriched():
    model = {
        "version": "0.3.0.dev0",
        "name": "example",
        "datasets": [
            {
                "name": "orders",
                "source": "orders",
                "unique_keys": [["ID"]],
                "fields": [
                    {
                        "name": "ID",
                        "datatype": "Integer",
                        "expression": {
                            "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "ID"}],
                        },
                    }
                ],
            }
        ],
    }
    ontology, mapping = build_ontology_documents(model)
    assert ontology["concepts"][0]["identify_by"] == ["field_ID"]
    ontology["concepts"][0]["description"] = "New order concept"
    native = ossie_to_celonis(
        model, ontology=ontology, mapping=mapping, namespace="custom"
    )
    assert native["objects"][0]["description"] == "New order concept"
    assert native["objects"][0]["entityIdentifier"]["namespace"] == "custom"


def test_cli_companions_custom_paths_and_core_only(context_pig, tmp_path):
    source, core = tmp_path / "pig.json", tmp_path / "model.yaml"
    subdir = tmp_path / "ontology dir"
    subdir.mkdir()
    ontology, mapping = subdir / "concepts.json", subdir / "mapping.yaml"
    source.write_text(json.dumps(context_pig))
    with pytest.warns(UserWarning):
        main(
            [
                "celonis-to-ossie",
                "-i",
                str(source),
                "-o",
                str(core),
                "--ontology",
                str(ontology),
                "--mapping",
                str(mapping),
            ]
        )
    assert (
        yaml.safe_load(mapping.read_text())["semantic_model_ref"]["iri"]
        == "../model.yaml"
    )
    result = tmp_path / "result.json"
    main(
        [
            "ossie-to-celonis",
            "-i",
            str(core),
            "-o",
            str(result),
            "--ontology",
            str(ontology),
            "--mapping",
            str(mapping),
        ]
    )
    assert json.loads(result.read_text()) == context_pig
    main(["ossie-to-celonis", "-i", str(core), "-o", str(result), "--core-only"])
    assert json.loads(result.read_text()) == context_pig
    only_core = tmp_path / "only.json"
    with pytest.warns(UserWarning):
        main(
            ["celonis-to-ossie", "-i", str(source), "-o", str(only_core), "--core-only"]
        )
    assert not (tmp_path / "only.ontology.json").exists()


def test_cli_missing_or_duplicate_companions_do_not_overwrite(context_pig, tmp_path):
    source, core, destination = [
        tmp_path / name for name in ("pig.json", "model.yaml", "out.json")
    ]
    source.write_text(json.dumps(context_pig))
    with pytest.warns(UserWarning):
        main(["celonis-to-ossie", "-i", str(source), "-o", str(core)])
    ontology = tmp_path / "model.ontology.yaml"
    mapping = tmp_path / "model.mapping.yaml"
    destination.write_text("keep")
    saved = ontology.read_text()
    ontology.write_text("name: one\nname: two\n")
    with pytest.raises(SystemExit):
        main(["ossie-to-celonis", "-i", str(core), "-o", str(destination)])
    assert destination.read_text() == "keep"
    ontology.write_text(saved)
    mapping.unlink()
    with pytest.raises(SystemExit):
        main(["ossie-to-celonis", "-i", str(core), "-o", str(destination)])
    assert destination.read_text() == "keep"


def test_staged_outputs_and_path_collisions(context_pig, tmp_path):
    source, core = tmp_path / "pig.json", tmp_path / "model.yaml"
    source.write_text(json.dumps(context_pig))
    core.write_text("keep")
    with pytest.warns(UserWarning), pytest.raises(SystemExit):
        main(
            [
                "celonis-to-ossie",
                "-i",
                str(source),
                "-o",
                str(core),
                "--mapping",
                str(tmp_path / "missing" / "map.yaml"),
            ]
        )
    assert core.read_text() == "keep"
    assert not (tmp_path / "model.ontology.yaml").exists()
    with pytest.warns(UserWarning), pytest.raises(SystemExit):
        main(
            [
                "celonis-to-ossie",
                "-i",
                str(source),
                "-o",
                str(core),
                "--ontology",
                str(core),
            ]
        )
    assert core.read_text() == "keep"


def test_packaged_schemas_match_pinned_spec():
    root = Path(__file__).parents[2]
    for name, upstream in (
        ("core", "core-spec/ossie-schema.json"),
        ("ontology", "ontology/ontology.json"),
        ("mapping", "ontology/mapping.json"),
    ):
        packaged = root / "celonis/src/ossie_celonis/schemas" / f"{name}.json"
        assert json.loads(packaged.read_text()) == json.loads(
            (root / "ossie" / upstream).read_text()
        )


def test_junction_relationship_has_concept_edge_without_invented_mapping(context_pig):
    join = context_pig["relationships"][1]
    join.update(cardinality="MANY_TO_MANY", junctionTable={"fields": [{"id": "left"}]})
    with pytest.warns(UserWarning) as caught:
        b = celonis_to_ossie_bundle(context_pig)
    assert any("junction mapping" in str(w.message) for w in caught)
    relation = next(
        r
        for r in concepts(b)["demo_Order"]["relationships"]
        if r["name"] == "link_demo_OrderCustomer"
    )
    assert relation["roles"][0]["concept"] == "demo_Customer"
    assert "multiplicity" not in relation
    cm = next(
        cm for cm in b["mapping"]["concept_mappings"] if cm["concept"] == "demo_Order"
    )
    assert not any(
        child.get("relationship") == relation["name"]
        for child in cm["link_mappings"][0]["children"]
    )
    assert export(b) == context_pig


@pytest.mark.parametrize(
    "identifier",
    [
        None,
        {},
        {"name": "binding"},
        {"namespace": None, "name": "binding", "entityType": "DATA_BINDING"},
        {"namespace": "d", "name": " ", "entityType": "DATA_BINDING"},
        {"namespace": "d", "name": 123, "entityType": "DATA_BINDING"},
    ],
)
def test_incomplete_preserved_identifiers_bundle_and_cli_round_trip(
    identifier, tmp_path
):
    pig = {
        "objects": [
            {
                "entityIdentifier": {
                    "namespace": "d",
                    "name": "O",
                    "entityType": "OBJECT",
                },
                "fields": [{"id": "ID", "dataType": "STRING"}],
            }
        ],
        "dataBindings": [
            {
                "entityIdentifier": deepcopy(identifier),
                "entityRef": {"namespace": "d", "name": "O", "entityType": "OBJECT"},
                "sql": "SELECT * FROM o",
            }
        ],
        "futureEntities": [{"entityIdentifier": deepcopy(identifier), "extra": True}],
    }
    with pytest.warns(UserWarning, match="no representable key"):
        b = celonis_to_ossie_bundle(pig)
    concepts(b)["d_O"]["description"] = "Updated description"
    restored = export(b)
    assert restored["objects"][0]["description"] == "Updated description"
    assert restored["futureEntities"] == pig["futureEntities"]
    assert restored["dataBindings"] == pig["dataBindings"]

    source, core, out = (
        tmp_path / name for name in ("pig.json", "model.yaml", "out.json")
    )
    source.write_text(json.dumps(pig))
    with pytest.warns(UserWarning, match="no representable key"):
        main(["celonis-to-ossie", "-i", str(source), "-o", str(core)])
    main(["ossie-to-celonis", "-i", str(core), "-o", str(out)])
    assert json.loads(out.read_text()) == pig


def test_new_type_edge_rejects_blank_namespace(context_pig):
    b = bundle(context_pig)
    concepts(b)["demo_Order"]["relationships"].append(
        {
            "name": "handledBy",
            "roles": [{"concept": "demo_ERP"}],
            "verbalizes": ["{demo_Order} is handled by {demo_ERP}"],
        }
    )
    with pytest.raises(ConversionError, match="namespace"):
        export(b, namespace="   ")


@pytest.mark.parametrize("field,expected", [
    ("id", "ID"),
    ("Id", "ID"),
    ("ID", "ID"),
    ("été", "ÉTÉ"),
    ("a$b", "A$B"),
    ("select", "select"),
    ("NoT", "NoT"),
    ("from", "FROM"),
    ("selected", "SELECTED"),
    ("notice", "NOTICE"),
    ("x.id", "x.id"),
    ("a/b", "a/b"),
    ("two words", "two words"),
    ('x"y', 'x""y'),
])
def test_mapping_references_logical_names_without_changing_native_sql(field, expected):
    order = entity("Order", fields=[{"id": field, "dataType": "STRING", "required": True}])
    order["primaryKeys"] = [field]
    native = {"objects": [order]}
    with pytest.warns(UserWarning, match="no binding"):
        b = celonis_to_ossie_bundle(native)
    cm = b["mapping"]["concept_mappings"][0]
    for obj in (cm["object_mappings"][0], cm["link_mappings"][0]["object_mapping"]):
        assert obj["referent_mappings"][0]["expression"] == f'"demo/Order"."{expected}"'
    column = b["semantic_model"]["datasets"][0]["fields"][0]
    assert column["name"] == field
    sql = column["expression"]["nonportable_dialects"][0]["expression"]
    assert sql == '"' + field.replace('"', '""') + '"'
    assert export(b) == native


def test_legacy_mapping_keeps_its_native_round_trip():
    order = entity("Order", fields=[{"id": "id", "dataType": "STRING", "required": True}])
    order["primaryKeys"] = ["id"]
    native = {"objects": [order]}
    with pytest.warns(UserWarning, match="no binding"):
        b = celonis_to_ossie_bundle(native)
    cm = b["mapping"]["concept_mappings"][0]
    for obj in (cm["object_mappings"][0], cm["link_mappings"][0]["object_mapping"]):
        obj["referent_mappings"][0]["expression"] = '"demo/Order"."id"'
    with pytest.raises(ConversionError, match="unknown dataset/field"):
        validate_ontology_documents(b["semantic_model"], b["ontology"], b["mapping"])
    mapping_metadata(b)["concept_mappings"] = deepcopy([cm])
    assert export(b) == native


@pytest.mark.parametrize("names", [("id", "ID", "label"), ("id", "Label", "LABEL")])
def test_mapping_rejects_ambiguous_field_references(names):
    model = {
        "version": "0.3.0.dev0",
        "name": "example",
        "datasets": [
            {
                "name": "orders",
                "source": "orders",
                "primary_key": ["id"],
                "fields": [
                    {"name": name, "datatype": "String", "expression": {"sql": name}}
                    for name in names
                ],
            }
        ],
    }
    with pytest.raises(ConversionError, match="Ambiguous mapping column.*orders"):
        build_ontology_documents(model)
