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

import pytest

from ossie_hex.ossie import PORTABLE_OSSIE_DIALECT
from ossie_hex.ossie.namespace import AmbiguousReference, OssieNamespace
from ossie_hex.util.parse_sql import exp, parse_one


def _column(reference: str) -> exp.Column:
    column = parse_one(reference)
    assert isinstance(column, exp.Column)
    return column


def test_field_ref_uses_declared_dataset_name() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "amount")
    namespace.add_field("customers", "Amount")

    assert not namespace.has_field("orders", "AMOUNT")
    assert namespace.resolve_field_ref("orders", "AMOUNT") == "amount"
    assert namespace.resolve_field_ref("customers", "amount") == "Amount"
    assert namespace.resolve_field_ref("ORDERS", "amount") is None
    assert namespace.resolve_field_ref("orders", "missing") is None


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("orders.amount", ("orders", "amount")),
        ("ORDERS.amount", ("orders", "amount")),
        ("orders.AMOUNT", ("orders", "amount")),
        ('"ORDERS"."AMOUNT"', ("orders", "amount")),
        ('"orders".AMOUNT', None),
        ('ORDERS."amount"', None),
        ("orders.missing", None),
        ("missing.amount", None),
        ("amount", None),
    ],
)
def test_portable_sql_reference(
    reference: str, expected: tuple[str, str] | None
) -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "amount")
    column = _column(reference)

    assert namespace.resolve_column(column, dialect=PORTABLE_OSSIE_DIALECT) == expected
    assert column.sql() == reference


def test_name_requiring_quotes_retains_its_spelling() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "Order ID")

    assert namespace.resolve_column(
        _column('orders."Order ID"'), dialect=PORTABLE_OSSIE_DIALECT
    ) == ("orders", "Order ID")
    assert (
        namespace.resolve_column(
            _column('orders."ORDER ID"'), dialect=PORTABLE_OSSIE_DIALECT
        )
        is None
    )


def test_vendor_sql_matches_quoted_names_like_the_ossie_validator() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "amount")
    column = _column('"Orders"."Amount"')

    assert namespace.resolve_column(column, dialect="SNOWFLAKE") == ("orders", "amount")


def test_ambiguous_field_reference() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "amount")
    namespace.add_field("orders", "Amount")

    with pytest.raises(AmbiguousReference):
        namespace.resolve_field_ref("orders", "amount")
    with pytest.raises(AmbiguousReference):
        namespace.resolve_column(
            _column("orders.amount"), dialect=PORTABLE_OSSIE_DIALECT
        )


def test_ambiguous_dataset_qualifier() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "amount")
    namespace.add_dataset("Orders")

    with pytest.raises(AmbiguousReference):
        namespace.resolve_column(
            _column("orders.amount"), dialect=PORTABLE_OSSIE_DIALECT
        )
