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

"""Refusal reasons for the long-tail text, date and context functions.

None of these is translated. Each one is refused with the reason it has no exact
OSSIE_SQL_2026 form, so a conversion report says what is missing instead of the generic
"has an exact OSSIE_SQL_2026 form that is not translated yet", which none of them has.
"""

import pytest

from ossie_microsoft._dax_to_sql import translate_measure

GENERIC = "has an exact OSSIE_SQL_2026 form that is not translated yet"


def resolve(table, column):
    model = {("Sales", "Customer"): ("Sales", "Customer", "String")}
    return model.get((table, column))


@pytest.mark.parametrize(
    ("dax", "fragment"),
    [
        ("LTRIM('Sales'[Customer])", "no page in the DAX function reference"),
        ("RTRIM('Sales'[Customer])", "no page in the DAX function reference"),
        ('REPLACE(\'Sales\'[Customer], 1, 1, "x")', "start position for a count"),
        ('CONTAINSSTRINGEXACT(\'Sales\'[Customer], "a")', "depends on the engine's collation"),
        ('DATEVALUE("2020-01-01")', "parses text under the model's locale"),
        ('TIMEVALUE("10:00")', "parses text under the model's locale"),
        ("TIME(27, 0, 0)", "rolls an hour, minute or second over"),
        ("TODAY()", "time zone the spec does not define"),
        ("NOW()", "time zone the spec does not define"),
        ("UTCTODAY()", "current date in UTC"),
        ("UTCNOW()", "current datetime in UTC"),
        ("SELECTEDVALUE('Sales'[Customer])", "depends on the filter context"),
        ("RELATED('Sales'[Customer])", "follows a relationship"),
        ("RELATED('Sales'[Customer])", "a later tier"),
        ("FIRSTDATE('Sales'[Customer])", "time-intelligence function"),
        ("LASTDATE('Sales'[Customer])", "time-intelligence function"),
        ("PATHITEM('Sales'[Customer], 1)", "defines no path encoding"),
        ("PATHITEMREVERSE('Sales'[Customer], 1)", "defines no path encoding"),
        ("PATHCONTAINS('Sales'[Customer], \"x\")", "defines no path encoding"),
        ("PATHLENGTH('Sales'[Customer])", "defines no path encoding"),
    ],
)
def test_refuses_with_the_reason_the_function_has_no_exact_form(dax, fragment):
    sql, reason = translate_measure(dax, resolve)
    assert sql is None
    assert fragment in reason


@pytest.mark.parametrize(
    "dax",
    [
        "LTRIM('Sales'[Customer])",
        "RTRIM('Sales'[Customer])",
        'REPLACE(\'Sales\'[Customer], 1, 1, "x")',
        'CONTAINSSTRINGEXACT(\'Sales\'[Customer], "a")',
        'DATEVALUE("2020-01-01")',
        'TIMEVALUE("10:00")',
        "TIME(27, 0, 0)",
        "TODAY()",
        "NOW()",
        "UTCTODAY()",
        "UTCNOW()",
        "SELECTEDVALUE('Sales'[Customer])",
        "RELATED('Sales'[Customer])",
        "FIRSTDATE('Sales'[Customer])",
        "LASTDATE('Sales'[Customer])",
        "PATHITEM('Sales'[Customer], 1)",
        "PATHITEMREVERSE('Sales'[Customer], 1)",
        "PATHCONTAINS('Sales'[Customer], \"x\")",
        "PATHLENGTH('Sales'[Customer])",
    ],
)
def test_no_long_tail_refusal_falls_back_to_the_generic_reason(dax):
    # The generic reason says a form exists; for these the reason must say why it does not.
    _, reason = translate_measure(dax, resolve)
    assert GENERIC not in reason
    assert dax.split("(")[0].upper() in reason


def test_related_and_a_column_of_another_table_give_the_same_reason():
    # A column of another table in an iterator is refused because it needs RELATED, a
    # later tier; RELATED itself must not say it can never be expressed.
    _, column = translate_measure("SUMX('Sales', 'Product'[Price])", resolve)
    _, related = translate_measure("SUMX('Sales', RELATED('Product'[Price]))", resolve)
    assert "needs RELATED, a later tier" in column
    assert "a later tier" in related
    assert "cannot express" not in related
