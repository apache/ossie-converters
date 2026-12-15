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

from ossie import OssieSemanticModel

from ossie_semantido.semantido_to_ossie import VENDOR_NAME, semantic_layer_to_ossie
from tests.helpers import load_emir_layer


def _vendor_data(entity):
    for ext in entity.nonportable_extensions or []:
        if ext.vendor_name == VENDOR_NAME and isinstance(ext.data, dict):
            return ext.data
    return {}


def test_converts_all_tables_to_datasets():
    layer = load_emir_layer()
    result = semantic_layer_to_ossie(layer, model_name="emir_reporting")
    model = result.output
    assert {d.name for d in model.datasets} == set(layer.tables)


def test_relationships_built_from_foreign_keys_once_and_oriented():
    layer = load_emir_layer()
    result = semantic_layer_to_ossie(layer, model_name="emir_reporting")
    model = result.output
    assert not result.issues, f"unexpected conversion issues: {result.issues}"

    # One relationship per foreign-key column, each oriented from the key
    # holder (the many side) to the referenced table — no reversed duplicate
    # from the back_populates reciprocal, and FK columns with no relationship()
    # attribute (collateral_report, submission_log) are still present.
    # Scope to the EMIR tables: semantido syncs a process-global registry, so
    # models declared by other test modules may also be present.
    emir_tables = {
        "counterparty",
        "trade",
        "trade_state",
        "counterparty_trade_role",
        "collateral_report",
        "submission_log",
    }
    edges = {
        (r.from_dataset, tuple(r.from_columns), r.to, tuple(r.to_columns))
        for r in model.relationships
        if r.from_dataset in emir_tables
    }
    assert edges == {
        ("trade_state", ("uti",), "trade", ("uti",)),
        ("counterparty_trade_role", ("uti",), "trade", ("uti",)),
        ("counterparty_trade_role", ("lei",), "counterparty", ("lei",)),
        ("collateral_report", ("uti",), "trade", ("uti",)),
        ("submission_log", ("uti",), "trade", ("uti",)),
    }
    # The parent side (trade, counterparty) never holds a foreign key.
    assert {r.from_dataset for r in model.relationships}.isdisjoint(
        {"trade", "counterparty"}
    )


def test_round_trip_does_not_put_a_foreign_key_on_a_primary_key():
    # Regression: the reversed one-to-many copy used to regenerate as a
    # ForeignKey on trade.uti, the primary key. The generated trade class must
    # declare uti as a plain primary key with no ForeignKey.
    from ossie_semantido.ossie_to_semantido import ossie_to_semantido_source

    layer = load_emir_layer()
    document = semantic_layer_to_ossie(layer, model_name="emir_reporting").output
    source = ossie_to_semantido_source(document).output
    compile(source, "<generated>", "exec")
    assert "uti = Column(String, primary_key=True)" in source
    assert "ForeignKey('trade_state" not in source
    assert "ForeignKey('counterparty_trade_role" not in source


def test_governance_metadata_preserved_in_extensions():
    layer = load_emir_layer()
    model = semantic_layer_to_ossie(
        layer, model_name="emir_reporting"
    ).output

    trade_state = next(d for d in model.datasets if d.name == "trade_state")
    assert _vendor_data(trade_state).get("sql_filters"), "sql_filters must survive"
    assert _vendor_data(trade_state).get("time_dimension") == "reporting_date"

    counterparty = next(d for d in model.datasets if d.name == "counterparty")
    legal_name = next(f for f in counterparty.fields if f.name == "legal_name")
    assert _vendor_data(legal_name).get("privacy_level") == "confidential"


def test_time_dimension_marked_on_field():
    layer = load_emir_layer()
    model = semantic_layer_to_ossie(
        layer, model_name="emir_reporting"
    ).output
    trade = next(d for d in model.datasets if d.name == "trade")
    ts_field = next(f for f in trade.fields if f.name == "execution_timestamp")
    assert ts_field.dimension is not None and ts_field.dimension.is_time is True


def test_yaml_output_is_valid_document():
    layer = load_emir_layer()
    yaml_text = semantic_layer_to_ossie(
        layer, model_name="emir_reporting"
    ).output.to_ossie_yaml()

    # from_ossie_yaml applies the document-level rules model_validate skips
    # (required version, JSON-only extension data), so this checks the emitted
    # YAML is spec-conformant, not merely model-shaped.
    document = OssieSemanticModel.from_ossie_yaml(yaml_text)
    assert document.version == "0.3.0.dev0"
