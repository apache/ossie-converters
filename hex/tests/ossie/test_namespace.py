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


def test_local_field_uses_the_declaring_dataset() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "Amount")
    namespace.add_field("customers", "amount")
    namespace.add_field("customers", "id")
    dialect = PORTABLE_OSSIE_DIALECT

    result1 = namespace.resolve_local_field(
        "orders", _column("amount"), dialect=dialect
    )
    result2 = namespace.resolve_local_field("orders", _column("id"), dialect=dialect)
    result3 = namespace.resolve_local_field(
        "orders", _column("orders.Amount"), dialect=dialect
    )
    result4 = namespace.resolve_local_field(
        "orders", _column("source.amount"), dialect=dialect
    )

    assert result1 == "Amount"
    assert result2 is None
    assert result3 is None
    assert result4 is None


def test_local_field_respects_sql_quoting() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "amount")
    upper = _column('"AMOUNT"')
    lower = _column('"amount"')

    result1 = namespace.resolve_local_field(
        "orders", upper, dialect=PORTABLE_OSSIE_DIALECT
    )
    result2 = namespace.resolve_local_field(
        "orders", lower, dialect=PORTABLE_OSSIE_DIALECT
    )
    result3 = namespace.resolve_local_field("orders", lower, dialect="SNOWFLAKE")

    assert result1 == "amount"
    assert result2 is None
    assert result3 == "amount"


def test_ambiguous_local_field() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "amount")
    namespace.add_field("orders", "Amount")

    with pytest.raises(AmbiguousReference, match="Ambiguous field reference: AMOUNT"):
        namespace.resolve_local_field(
            "orders", _column("AMOUNT"), dialect=PORTABLE_OSSIE_DIALECT
        )


def test_dataset_metric_cannot_satisfy_a_field_reference() -> None:
    namespace = OssieNamespace()
    namespace.add_dataset_metric("orders", "total")
    dialect = PORTABLE_OSSIE_DIALECT

    result1 = namespace.resolve_field_ref("orders", "total")
    result2 = namespace.resolve_local_field("orders", _column("total"), dialect=dialect)
    result3 = namespace.resolve_column(_column("orders.total"), dialect=dialect)

    assert result1 is None
    assert result2 is None
    assert result3 is None


def test_dataset_metric_ref_uses_declared_names() -> None:
    namespace = OssieNamespace()
    namespace.add_dataset_metric("orders", "Total")
    namespace.add_dataset_metric("customers", "total")
    namespace.add_dataset_metric("orders", "Order Count")
    dialect = PORTABLE_OSSIE_DIALECT

    result1 = namespace.resolve_dataset_metric_ref(
        _column("ORDERS.total"), dialect=dialect
    )
    result2 = namespace.resolve_dataset_metric_ref(
        _column('customers."TOTAL"'), dialect=dialect
    )
    result3 = namespace.resolve_dataset_metric_ref(
        _column('orders."total"'), dialect=dialect
    )
    result4 = namespace.resolve_dataset_metric_ref(
        _column('"ORDERS"."Order Count"'), dialect=dialect
    )

    assert result1 == ("orders", "Total")
    assert result2 == ("customers", "total")
    assert result3 is None
    assert result4 == ("orders", "Order Count")


def test_dataset_metric_ref_requires_a_metric_in_the_named_dataset() -> None:
    namespace = OssieNamespace()
    namespace.add_field("orders", "total")
    namespace.add_dataset_metric("customers", "total")
    dialect = PORTABLE_OSSIE_DIALECT

    result1 = namespace.resolve_dataset_metric_ref(
        _column("orders.total"), dialect=dialect
    )
    result2 = namespace.resolve_dataset_metric_ref(_column("total"), dialect=dialect)
    result3 = namespace.resolve_dataset_metric_ref(
        _column("db.customers.total"), dialect=dialect
    )
    result4 = namespace.resolve_dataset_metric_ref(
        _column("missing.total"), dialect=dialect
    )

    assert result1 is None
    assert result2 is None
    assert result3 is None
    assert result4 is None


def test_ambiguous_dataset_metric_ref() -> None:
    namespace = OssieNamespace()
    namespace.add_dataset_metric("orders", "total")
    namespace.add_dataset_metric("orders", "Total")

    with pytest.raises(
        AmbiguousReference, match="Ambiguous dataset metric reference: orders.TOTAL"
    ):
        namespace.resolve_dataset_metric_ref(
            _column("orders.TOTAL"), dialect=PORTABLE_OSSIE_DIALECT
        )
