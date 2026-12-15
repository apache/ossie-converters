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

"""The join type a foreign document does not carry.

An Ossie `Relationship` is a name, two endpoints and two column lists. It has
no join type, so a document this converter did not write has none to recover:
the stash a ThoughtSpot export leaves behind is the only place one is ever
found. ThoughtSpot, meanwhile, *requires* `type` on an inline join -- there is
no "omit it and let the platform decide" (live-verified 2026-07-31: dropping
the sibling `cardinality` fails with "both type and cardinality should be
defined"). So a type has to be chosen here, and the choice is a wrong answer
rather than an error: every value in the vocabulary imports.

`INNER` was the wrong one. With the default `ManyToOne` cardinality, `from` is
the many side and `to` is the one side, so an inner join drops every `from` row
whose key matches nothing on the `to` side -- and a dropped fact row lowers
every measure computed over it, with nothing on screen to say so.
`LEFT_OUTER` keeps those rows. It is the same
choice this project's own Databricks reference settled on, for the same
reason: Databricks fixes every metric-view join as `LEFT OUTER` and offers no
`type:` field precisely because the semantics are not the author's to pick,
and "anything narrower silently drops rows and lowers every measure"
(`databricks-metric-view.md`, 2026-07-31).

A relationship that *does* carry a stashed type keeps it, unchanged and
unreported -- it is recovered fact, not an assumption.
"""
import json

from ossie_thoughtspot.issues import IssueLog, Severity
from ossie_thoughtspot.ossie_to_thoughtspot import build_model
from ossie_thoughtspot.tml import TmlDocument


def _stash_ext(**payload):
    return [{"vendor_name": "THOUGHTSPOT", "data": json.dumps({"_v": 1, **payload})}]


def _table(name, columns):
    return TmlDocument(
        kind="table",
        body={
            "name": name, "db": "SALES", "schema": "PUBLIC", "db_table": name,
            "connection": {"name": "My Snowflake"},
            "columns": [{"name": c, "db_column_name": c,
                         "db_column_properties": {"data_type": "INT64"}} for c in columns],
        },
        guid=None,
    )


def _dataset(name, columns):
    return {
        "name": name,
        "source": {"database": "SALES", "schema": "PUBLIC", "table": name},
        "fields": [
            {"name": c, "expression": {"nonportable_dialects": [
                {"dialect": "THOUGHTSPOT", "expression": f"[{name}::{c}]"},
                {"dialect": "ANSI_SQL", "expression": c},
            ]}}
            for c in columns
        ],
    }


def _model(rel_stash=None):
    relationship: dict = {
        "name": "orders_to_customers",
        "from": "ORDERS", "to": "CUSTOMERS",
        "from_columns": ["CUSTOMER_ID"], "to_columns": ["CUSTOMER_ID"],
    }
    if rel_stash is not None:
        relationship["custom_extensions"] = _stash_ext(**rel_stash)
    return {
        "name": "sales",
        "datasets": [_dataset("ORDERS", ["CUSTOMER_ID", "AMOUNT"]),
                     _dataset("CUSTOMERS", ["CUSTOMER_ID", "NAME"])],
        "relationships": [relationship],
    }


def _build(rel_stash=None):
    log = IssueLog()
    doc = build_model(
        _model(rel_stash),
        [_table("ORDERS", ["CUSTOMER_ID", "AMOUNT"]),
         _table("CUSTOMERS", ["CUSTOMER_ID", "NAME"])],
        log,
    )
    orders = next(t for t in doc.body["model_tables"] if t["name"] == "ORDERS")
    [join] = orders["joins"]
    return join, log


def _issues(log, code):
    return [i for i in log.as_dicts() if i.get("code") == code]


class TestAForeignRelationshipKeepsEveryFromRow:
    """No stash means no declared type, so the safe one is chosen and said."""

    def test_the_join_is_left_outer(self):
        join, _log = _build()
        assert join["type"] == "LEFT_OUTER"

    def test_an_issue_names_the_assumption(self):
        _join, log = _build()
        [issue] = _issues(log, "TS-JOIN-TYPE-ASSUMED")
        assert issue["severity"] == Severity.WARNING.value
        assert "orders_to_customers" in issue["message"]
        assert "LEFT_OUTER" in issue["message"]

    def test_the_issue_names_the_relationship_it_is_about(self):
        _join, log = _build()
        [issue] = _issues(log, "TS-JOIN-TYPE-ASSUMED")
        assert issue["object_ref"] == "relationship:orders_to_customers"


class TestAStashedTypeIsRecoveredFactNotAnAssumption:
    """A ThoughtSpot-sourced document carries the author's own choice."""

    def test_a_stashed_inner_stays_inner(self):
        join, log = _build({"type": "INNER"})
        assert join["type"] == "INNER"
        assert _issues(log, "TS-JOIN-TYPE-ASSUMED") == []

    def test_a_stashed_left_outer_stays_left_outer(self):
        join, log = _build({"type": "LEFT_OUTER"})
        assert join["type"] == "LEFT_OUTER"
        assert _issues(log, "TS-JOIN-TYPE-ASSUMED") == []

    def test_a_stashed_full_outer_is_still_renamed_to_outer(self):
        # `_normalise_join_type` runs on the stashed value either way; the
        # assumption must not have displaced it.
        join, log = _build({"type": "FULL_OUTER"})
        assert join["type"] == "OUTER"
        assert _issues(log, "TS-JOIN-TYPE-ASSUMED") == []


class TestTheAssumptionFollowsTheCardinality:
    """"Keep the many side" is the rule; `from` is not always the many side.

    An Ossie relationship can declare `OneToMany`, and a document that came
    from ThoughtSpot carries the original cardinality in its stash, written
    independently of the type. A relationship can therefore arrive with a
    cardinality and no type, and `ONE_TO_MANY` inverts the sides: `from` is
    then the ONE side, so LEFT_OUTER keeps unmatched DIMENSION rows and
    NULL-extends every measure grouped by them. That is the same
    wrong-number failure this assumption exists to prevent, pointing the
    other way.

    The rule is not "LEFT_OUTER", it is "keep whichever side the measures
    are on", so the spelling follows the cardinality.
    """

    def _assume(self, cardinality):
        join, log = _build({"cardinality": cardinality})
        return join["type"], _issues(log, "TS-JOIN-TYPE-ASSUMED")

    def test_many_to_one_keeps_the_from_side(self):
        join_type, [issue] = self._assume("MANY_TO_ONE")
        assert join_type == "LEFT_OUTER"
        assert "many side" in issue["message"]

    def test_one_to_one_keeps_the_from_side_too(self):
        # Nothing is duplicated either way; LEFT_OUTER is still the choice
        # that cannot drop a row.
        assert self._assume("ONE_TO_ONE")[0] == "LEFT_OUTER"

    def test_one_to_one_names_no_many_side(self):
        # A one-to-one join has no many side, so the message must not name one.
        _type, [issue] = self._assume("ONE_TO_ONE")
        assert "the many side is" not in issue["message"]
        assert "neither side is the many side" in issue["message"]

    def test_one_to_many_keeps_the_to_side(self):
        join_type, [issue] = self._assume("ONE_TO_MANY")
        assert join_type == "RIGHT_OUTER"
        assert "many side" in issue["message"]

    def test_the_message_never_claims_the_wrong_side(self):
        _type, [one_to_many] = self._assume("ONE_TO_MANY")
        _type, [many_to_one] = self._assume("MANY_TO_ONE")
        assert one_to_many["message"] != many_to_one["message"]



class TestAnUnrepresentableJoinAssumesTheSameType:
    """The second call site, which had no test of its own.

    A join whose condition has no equality pair at all is stashed verbatim
    under `unrepresentable_joins[]` and rebuilt from that entry, by a
    different function. It takes the same fallback, so it had the same
    silent INNER -- and reverting that one call site left the whole suite
    green, which is to say the defect was still live there and nothing
    noticed.

    The entry reuses the RELATIONSHIP_STASH_* vocabulary, so a stashed type
    is honoured here exactly as it is for a real relationship.
    """

    def _rebuild(self, **entry):
        model = _model()
        model["relationships"] = []
        model["custom_extensions"] = _stash_ext(unrepresentable_joins=[{
            "from": "ORDERS", "to": "CUSTOMERS",
            "on_expression": "[ORDERS::AMOUNT] > [CUSTOMERS::CUSTOMER_ID]",
            "join_shape": "inline", **entry,
        }])
        log = IssueLog()
        doc = build_model(model, [_table("ORDERS", ["CUSTOMER_ID", "AMOUNT"]),
                                  _table("CUSTOMERS", ["CUSTOMER_ID", "NAME"])], log)
        orders = next(t for t in doc.body["model_tables"] if t["name"] == "ORDERS")
        [join] = orders["joins"]
        return join, log

    def test_an_undeclared_type_is_assumed_not_silently_inner(self):
        join, log = self._rebuild()
        assert join["type"] == "LEFT_OUTER"
        assert len(_issues(log, "TS-JOIN-TYPE-ASSUMED")) == 1

    def test_the_assumption_follows_the_cardinality_here_too(self):
        join, _log = self._rebuild(cardinality="ONE_TO_MANY")
        assert join["type"] == "RIGHT_OUTER"

    def test_a_stashed_type_is_still_honoured(self):
        join, log = self._rebuild(type="INNER")
        assert join["type"] == "INNER"
        assert _issues(log, "TS-JOIN-TYPE-ASSUMED") == []

    def test_its_issue_does_not_collide_with_a_real_relationships(self):
        # Both are named `<from>_to_<to>`; without a distinct prefix an
        # unrepresentable join and a real relationship for the same pair
        # report under one object_ref and read as one object.
        _join, log = self._rebuild()
        [issue] = _issues(log, "TS-JOIN-TYPE-ASSUMED")
        assert issue["object_ref"] == "unrepresentable_join:ORDERS_to_CUSTOMERS"


class TestManyToManyIsNotWritableAtAll:
    """ThoughtSpot has no many-to-many join, so there is no type to assume.

    Live-probed 2026-11-17 (`--policy VALIDATE_ONLY`). Submitting a Model
    whose inline join declares it is refused outright:

        Invalid value MANY_TO_MANY of field
        worksheet->model_tables(1st)->joins(1st)->cardinality.
        Allowed values are MANY_TO_ONE, ONE_TO_MANY, ONE_TO_ONE.

    So the question `_join_type_for` was answering -- which join type keeps
    the safe side -- does not arise. There is no join to give a type to.
    Choosing one (LEFT_OUTER by fallback, or the OUTER suggested in review)
    writes a Model the platform will not import, which is the failure
    `TS-JOIN-SELF-UNWRITABLE` already exists to prevent for self-joins.

    Only reachable from a hand-edited stash: the cardinality stash is
    written from a real TML export, and an export cannot carry a value
    import refuses. Raised by @christianeu-db reviewing
    apache/ossie-converters#208.
    """

    def _build(self):
        log = IssueLog()
        doc = build_model(
            _model({"cardinality": "MANY_TO_MANY"}),
            [_table("ORDERS", ["CUSTOMER_ID", "AMOUNT"]),
             _table("CUSTOMERS", ["CUSTOMER_ID", "NAME"])],
            log,
        )
        orders = next(t for t in doc.body["model_tables"] if t["name"] == "ORDERS")
        return orders.get("joins"), log

    def test_no_join_is_written(self):
        joins, _log = self._build()
        assert not joins

    def test_the_loss_is_reported_as_an_error(self):
        _joins, log = self._build()
        [issue] = _issues(log, "TS-JOIN-CARDINALITY-UNWRITABLE")
        assert issue["severity"] == Severity.ERROR.value
        assert "orders_to_customers" in issue["message"]
        assert "MANY_TO_MANY" in issue["message"]

    def test_no_join_type_is_assumed_for_it(self):
        # The assumption would name a "one side" that does not exist.
        _joins, log = self._build()
        assert _issues(log, "TS-JOIN-TYPE-ASSUMED") == []

    def test_the_three_writable_cardinalities_are_unaffected(self):
        for cardinality in ("MANY_TO_ONE", "ONE_TO_ONE", "ONE_TO_MANY"):
            join, log = _build({"cardinality": cardinality})
            assert join["cardinality"] == cardinality
            assert _issues(log, "TS-JOIN-CARDINALITY-UNWRITABLE") == [], cardinality


class TestPortableCardinality:
    def test_declared_cardinalities_override_legacy_metadata(self):
        from ossie_thoughtspot.ossie_to_thoughtspot import _join_entry_for_relationship

        for portable, native in [("ManyToOne", "MANY_TO_ONE"),
                                 ("OneToMany", "ONE_TO_MANY"),
                                 ("OneToOne", "ONE_TO_ONE")]:
            rel = _model()["relationships"][0]
            rel["cardinality"] = portable
            rel["nonportable_extensions"] = _stash_ext(cardinality="MANY_TO_ONE")
            owner, join, _ = _join_entry_for_relationship(rel, IssueLog())
            assert owner == "ORDERS"
            assert join["with"] == "CUSTOMERS"
            assert join["cardinality"] == native
            assert "[ORDERS::CUSTOMER_ID]" in join["on"]

    def test_portable_cardinality_is_relative_to_live_endpoints_after_legacy_unswap(self):
        from ossie_thoughtspot.constants import (
            RELATIONSHIP_STASH_ENDPOINTS_SWAPPED,
            RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS,
        )
        from ossie_thoughtspot.ossie_to_thoughtspot import _join_entry_for_relationship

        for portable, native in [("ManyToOne", "ONE_TO_MANY"),
                                 ("OneToMany", "MANY_TO_ONE"),
                                 ("OneToOne", "ONE_TO_ONE")]:
            rel = _model()["relationships"][0]
            rel["cardinality"] = portable
            rel["nonportable_extensions"] = _stash_ext(**{
                "cardinality": "ONE_TO_MANY",
                RELATIONSHIP_STASH_ENDPOINTS_SWAPPED: True,
                RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS: [
                    rel["from"], rel["to"], rel["from_columns"], rel["to_columns"],
                ],
            })
            owner, join, _ = _join_entry_for_relationship(rel, IssueLog())
            assert owner == "CUSTOMERS"
            assert join["with"] == "ORDERS"
            assert join["cardinality"] == native

    def test_invalid_portable_cardinality_does_not_write_a_join(self):
        from ossie_thoughtspot.ossie_to_thoughtspot import _join_entry_for_relationship

        for invalid in ["ManyToMany", "ONE_TO_MANY", None, [], {}]:
            rel = _model()["relationships"][0]
            rel["cardinality"] = invalid
            log = IssueLog()
            _, join, table_join = _join_entry_for_relationship(rel, log)
            assert join is None and table_join is None
            assert _issues(log, "TS-JOIN-CARDINALITY-INVALID")

    def test_public_export_and_import_preserve_cardinality_semantics(self):
        from ossie_thoughtspot.tml import DocumentSet
        from ossie_thoughtspot.tml_to_ossie import convert

        for portable, native in [("ManyToOne", "MANY_TO_ONE"),
                                 ("OneToMany", "ONE_TO_MANY"),
                                 ("OneToOne", "ONE_TO_ONE")]:
            model = _model()
            model["relationships"][0]["cardinality"] = portable
            tables = [_table("ORDERS", ["CUSTOMER_ID", "AMOUNT"]),
                      _table("CUSTOMERS", ["CUSTOMER_ID", "NAME"])]
            doc = build_model(model, tables, IssueLog())
            orders = next(t for t in doc.body["model_tables"] if t["name"] == "ORDERS")
            assert orders["joins"][0]["cardinality"] == native
            restored = convert(DocumentSet(model=doc, tables=tuple(tables))).model["relationships"][0]
            if portable == "OneToMany":
                assert (restored["from"], restored["to"]) == ("CUSTOMERS", "ORDERS")
                assert restored.get("cardinality", "ManyToOne") == "ManyToOne"
            else:
                assert (restored["from"], restored["to"]) == ("ORDERS", "CUSTOMERS")
                assert restored.get("cardinality", "ManyToOne") == portable


class TestStashedCardinalityWitness:
    """The stashed TML cardinality is only a fallback for a relationship that
    declares none. The import writes `OneToOne` beside a stashed `ONE_TO_ONE`
    and records it as the witness, so deleting the field -- which reads as
    `ManyToOne` -- is honored instead of being overridden by the stash.
    """

    def test_an_imported_one_to_one_keeps_its_cardinality(self):
        from ossie_thoughtspot.constants import RELATIONSHIP_STASH_CARDINALITY_WITNESS
        from ossie_thoughtspot.ossie_to_thoughtspot import _join_entry_for_relationship

        rel = _model()["relationships"][0]
        rel["cardinality"] = "OneToOne"
        rel["nonportable_extensions"] = _stash_ext(**{
            "cardinality": "ONE_TO_ONE",
            RELATIONSHIP_STASH_CARDINALITY_WITNESS: "OneToOne",
        })
        log = IssueLog()
        _, join, _ = _join_entry_for_relationship(rel, log)
        assert join["cardinality"] == "ONE_TO_ONE"
        assert _issues(log, "TS-JOIN-CARDINALITY-STALE") == []

    def test_deleting_the_imported_cardinality_writes_many_to_one(self):
        from ossie_thoughtspot.constants import RELATIONSHIP_STASH_CARDINALITY_WITNESS

        join, log = _build({
            "cardinality": "ONE_TO_ONE",
            RELATIONSHIP_STASH_CARDINALITY_WITNESS: "OneToOne",
        })
        assert join["cardinality"] == "MANY_TO_ONE"
        [issue] = _issues(log, "TS-JOIN-CARDINALITY-STALE")
        assert issue["severity"] == Severity.INFO.value
        assert "ONE_TO_ONE" in issue["message"] and "OneToOne" in issue["message"]

    def test_a_stash_without_a_witness_is_still_restored(self):
        # Documents imported before the witness existed carry none. Their
        # missing `cardinality` matches the missing witness, so the stashed
        # value is restored exactly as before.
        join, log = _build({"cardinality": "ONE_TO_ONE"})
        assert join["cardinality"] == "ONE_TO_ONE"
        assert _issues(log, "TS-JOIN-CARDINALITY-STALE") == []

    def test_deleting_cardinality_after_a_public_round_trip(self):
        from ossie_thoughtspot.tml import DocumentSet
        from ossie_thoughtspot.tml_to_ossie import convert

        tables = [_table("ORDERS", ["CUSTOMER_ID", "AMOUNT"]),
                  _table("CUSTOMERS", ["CUSTOMER_ID", "NAME"])]
        model = _model()
        model["relationships"][0]["cardinality"] = "OneToOne"
        doc = build_model(model, tables, IssueLog())
        imported = convert(DocumentSet(model=doc, tables=tuple(tables))).model
        assert imported["relationships"][0]["cardinality"] == "OneToOne"

        def exported_cardinality(ossie_model):
            exported = build_model(ossie_model, tables, IssueLog())
            orders = next(t for t in exported.body["model_tables"] if t["name"] == "ORDERS")
            return orders["joins"][0]["cardinality"]

        assert exported_cardinality(imported) == "ONE_TO_ONE"
        del imported["relationships"][0]["cardinality"]
        assert exported_cardinality(imported) == "MANY_TO_ONE"


class TestCardinalityKeyEvidence:
    def test_only_one_side_keys_are_preserved(self):
        for cardinality, unused in [("ManyToOne", {"ORDERS"}),
                                    ("OneToMany", {"CUSTOMERS"}),
                                    ("OneToOne", set())]:
            model = _model()
            model["datasets"][1] = _dataset("CUSTOMERS", ["ID", "NAME"])
            model["relationships"][0]["to_columns"] = ["ID"]
            model["relationships"][0]["cardinality"] = cardinality
            for dataset in model["datasets"]:
                key = ["ID"] if dataset["name"] == "CUSTOMERS" else ["CUSTOMER_ID"]
                dataset["primary_key"] = key
                dataset["unique_keys"] = [list(key)]
            log = IssueLog()
            build_model(model, [_table("ORDERS", ["CUSTOMER_ID", "AMOUNT"]),
                                _table("CUSTOMERS", ["ID", "NAME"])], log)
            issues = _issues(log, "TS-MODEL-DATASET-KEY-UNUSED")
            assert {i["object_ref"].split(":", 1)[1] for i in issues} == unused
            assert len(issues) == 2 * len(unused)  # Both primary and unique keys.

    def test_legacy_endpoint_restoration_keeps_live_one_side_key_evidence(self):
        from ossie_thoughtspot.constants import (
            RELATIONSHIP_STASH_ENDPOINTS_SWAPPED,
            RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS,
        )

        for cardinality, unused in [("ManyToOne", {"ORDERS"}),
                                    ("OneToMany", {"CUSTOMERS"}),
                                    ("OneToOne", set())]:
            model = _model()
            model["datasets"][1] = _dataset("CUSTOMERS", ["ID", "NAME"])
            model["relationships"][0]["to_columns"] = ["ID"]
            rel = model["relationships"][0]
            rel["cardinality"] = cardinality
            rel["nonportable_extensions"] = _stash_ext(**{
                "cardinality": "ONE_TO_MANY",
                RELATIONSHIP_STASH_ENDPOINTS_SWAPPED: True,
                RELATIONSHIP_STASH_ENDPOINTS_SWAPPED_WITNESS: [
                    rel["from"], rel["to"], rel["from_columns"], rel["to_columns"],
                ],
            })
            for dataset in model["datasets"]:
                dataset["primary_key"] = ["ID"] if dataset["name"] == "CUSTOMERS" else ["CUSTOMER_ID"]
            log = IssueLog()
            build_model(model, [_table("ORDERS", ["CUSTOMER_ID", "AMOUNT"]),
                                _table("CUSTOMERS", ["ID", "NAME"])], log)
            issues = _issues(log, "TS-MODEL-DATASET-KEY-UNUSED")
            assert {i["object_ref"].split(":", 1)[1] for i in issues} == unused
