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

"""P3 of RULES.md: nothing in the input is lost silently.

The property table of `ossie_phoenixai.properties` must name exactly the properties the pinned
Ossie schema allows; each ignored property must be warned about; and every dataset, field,
metric and relationship of the test models and upstream documents must reach the output or be
named by a warning.
"""

import json
import re
from pathlib import Path

import pytest
import yaml
from test_examples import EXPECTED, OSSIE
from test_rules import RULES

from ossie_phoenixai import WarningCode, convert_ossie_to_phoenixai
from ossie_phoenixai.properties import PROPERTIES, WARNED
from ossie_phoenixai.sql import ident

SCHEMA = OSSIE / "core-spec" / "ossie-schema.json"
FIXTURES = Path(__file__).parent / "fixtures"


def schema_properties(schema):
    """`<object>.<property>` for every property of every object reachable from the root."""
    found: set[str] = set()
    seen: set[str] = set()

    def resolve(ref):
        node = schema
        for part in ref.removeprefix("#/").split("/"):
            node = node[part]
        return node

    def objects(name, node):
        """The object schemas a property's schema allows, with their names."""
        stack = [(name, node)]
        while stack:
            name, node = stack.pop()
            if "$ref" in node:
                match = re.fullmatch(r"#/\$defs/(\w+)", node["$ref"])
                stack.append((match.group(1) if match else name, resolve(node["$ref"])))
                continue
            if "properties" in node:
                yield name, node
            if "items" in node:
                stack.append((name, node["items"]))
            for key in ("oneOf", "anyOf"):
                stack.extend((name, branch) for branch in node.get(key, []))

    def visit(name, node):
        if name in seen:
            return
        seen.add(name)
        for prop, sub in node["properties"].items():
            found.add(f"{name}.{prop}")
            for child, child_node in objects(f"{name}.{prop}", sub):
                visit(child, child_node)
        if node.get("additionalProperties") is True:
            found.add(f"{name}.*")

    visit("model", schema)
    return found


@pytest.mark.rule("desc.inventory")
def test_the_property_table_names_every_property_of_the_schema():
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    properties = schema_properties(schema)
    assert sorted(properties - PROPERTIES.keys()) == [], "properties without an entry"
    assert sorted(PROPERTIES.keys() - properties) == [], "entries the schema no longer has"
    for name, handling in PROPERTIES.items():
        assert RULES[handling.rule].kind not in ("principle", "platform"), name


def _model_with_extension(owner):
    """A model of two related datasets, with an extension on one element of kind `owner`."""
    extension = [{"vendor_name": "DBT", "data": {"k": 1}}]
    orders = {
        "name": "orders",
        "source": "db.orders",
        "primary_key": ["id"],
        "fields": [
            {"name": "id", "expression": {"sql": "id"}},
            {"name": "customer_id", "expression": {"sql": "customer_id"}},
        ],
        "metrics": [{"name": "n", "expression": {"sql": "COUNT(*)"}}],
    }
    customers = {
        "name": "customers",
        "source": "db.customers",
        "primary_key": ["id"],
        "fields": [{"name": "id", "expression": {"sql": "id"}}],
    }
    relationship = {
        "name": "r",
        "from": "orders",
        "to": "customers",
        "from_columns": ["customer_id"],
        "to_columns": ["id"],
    }
    document = {
        "version": "0.3.0.dev0",
        "name": "m",
        "datasets": [orders, customers],
        "relationships": [relationship],
    }
    element, path = {
        "model": (document, ""),
        "Dataset": (orders, "datasets[0]."),
        "Field": (orders["fields"][0], "datasets[0].fields[0]."),
        "Metric": (orders["metrics"][0], "datasets[0].metrics[0]."),
        "Relationship": (relationship, "relationships[0]."),
    }[owner]
    element["nonportable_extensions"] = extension
    return document, f"{path}nonportable_extensions"


@pytest.mark.rule("desc.extensions-warned", "desc.inventory")
@pytest.mark.parametrize(
    "name", sorted(name for name, handling in PROPERTIES.items() if handling.kind == WARNED)
)
def test_each_ignored_property_is_warned_about(name):
    document, path = _model_with_extension(name.split(".")[0])
    result = convert_ossie_to_phoenixai(yaml.safe_dump(document))
    assert [(w.code, w.path) for w in result.warnings] == [
        (WarningCode.NONPORTABLE_EXTENSION_IGNORED, path)
    ]
    assert "(DBT)" in result.warnings[0].message


@pytest.mark.rule("desc.properties")
def test_the_model_dataset_and_relationship_properties_reach_the_main_view():
    document, _ = _model_with_extension("model")
    del document["nonportable_extensions"]
    document["description"] = "Shop"
    document["ai_context"] = "A store"
    document["datasets"][0]["description"] = "One row per order"
    document["datasets"][0]["ai_context"] = {"synonyms": ["sales"]}
    document["relationships"][0]["cardinality"] = "ManyToOne"
    document["relationships"][0]["ai_context"] = {"instructions": "Join on the customer"}
    result = convert_ossie_to_phoenixai(yaml.safe_dump(document))
    assert result.warnings == []
    main = result.sql.split("CREATE SEMANTIC VIEW `default_catalog`.`ossie`.`m` (\n")[1]
    description = main.split("\n")[0]
    for line in (
        "Shop",
        'ossie.ai_context: "A store"',
        "[dataset orders]\\nOne row per order",
        'ossie.ai_context.synonyms: ["sales"]',
        "[relationship r] orders -> customers",
        'ossie.cardinality: "ManyToOne"',
        'ossie.ai_context.instructions: "Join on the customer"',
    ):
        assert line in description, line


DOCUMENTS = {
    **{f"fixtures/{path.name}": path for path in sorted(FIXTURES.glob("*.yaml"))},
    **{name: OSSIE / name for name, expected in EXPECTED.items() if isinstance(expected, list)},
}


@pytest.mark.rule("desc.no-silent-omission")
@pytest.mark.parametrize("name", sorted(DOCUMENTS))
def test_every_element_reaches_the_output_or_a_warning(name):
    document = yaml.safe_load(DOCUMENTS[name].read_text(encoding="utf-8"))
    result = convert_ossie_to_phoenixai(
        yaml.safe_dump(document), database="osi_base", view_database="osi_views"
    )
    warned = [w.path for w in result.warnings]

    def present(element_name, owner=None):
        names = [element_name] + ([f"{owner}__{element_name}"] if owner else [])
        return any(ident(n) in result.sql for n in names)

    def warned_about(path):
        return any(w == path or w.startswith(path + ".") for w in warned)

    missing = []
    for i, dataset in enumerate(document["datasets"]):
        path = f"datasets[{i}]"
        if not present(f"{document['name']}__{dataset['name']}"):
            if not warned_about(path):
                missing.append(path)
            continue
        for kind in ("fields", "metrics"):
            for j, element in enumerate(dataset.get(kind) or []):
                if not (
                    present(element["name"], dataset["name"]) or warned_about(f"{path}.{kind}[{j}]")
                ):
                    missing.append(f"{path}.{kind}[{j}]")
    for i, metric in enumerate(document.get("metrics") or []):
        if not (present(metric["name"]) or warned_about(f"metrics[{i}]")):
            missing.append(f"metrics[{i}]")
    for i, relationship in enumerate(document.get("relationships") or []):
        if not (
            f"[relationship {relationship['name']}]" in result.sql
            or warned_about(f"relationships[{i}]")
        ):
            missing.append(f"relationships[{i}]")
    assert missing == []
