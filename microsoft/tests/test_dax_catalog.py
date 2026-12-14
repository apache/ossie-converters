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

"""Tests for the DAX function registry: every DAX function has a defined outcome."""

import re

import pytest

from ossie_microsoft import _dax_to_sql
from ossie_microsoft._dax_catalog import _SPEC_GAP_FEATURES, CATALOG, classify, refusal_reason
from ossie_microsoft._dax_to_sql import TRANSLATED_FUNCTIONS, translate_measure

TIERS = {f"T{n}" for n in range(8)}
VERDICT = re.compile(
    r"PORTABLE|PORTABLE\+RULE|EXTENDED-SQL|QUERY|REFUSE|N/A|SPEC-GAP\([a-z-]+\)"
)


def test_every_dax_function_is_classified():
    assert len(CATALOG) == 392
    for name, (tier, verdict) in CATALOG.items():
        assert name == name.upper(), name
        assert tier in TIERS, name
        assert VERDICT.fullmatch(verdict), (name, verdict)


def test_lookup_is_case_insensitive():
    assert classify("calculate") == classify("CALCULATE")
    assert classify("NOT_A_FUNCTION") is None


def test_translated_functions_are_classified_as_portable():
    for name in TRANSLATED_FUNCTIONS:
        assert CATALOG[name][1] in ("PORTABLE", "PORTABLE+RULE"), name


@pytest.mark.parametrize("name", sorted(CATALOG))
def test_every_function_translates_or_is_refused_by_name(name):
    """The whole registry, through the real translator: each function either has a
    translation or is refused with a reason that names it. Nothing is silently dropped
    and nothing falls through to a generic error."""

    def resolve(table, column):
        return (table, column, "Decimal") if (table, column) == ("Sales", "Amount") else None

    sql, reason = translate_measure(f"{name}('Sales'[Amount])", resolve)
    if name in TRANSLATED_FUNCTIONS and sql is not None:
        assert reason is None
        return
    assert sql is None
    assert reason
    if name not in TRANSLATED_FUNCTIONS:
        assert name in reason.upper(), (name, reason)


def test_unknown_function_reason():
    assert "not a DAX function known" in refusal_reason("FOO")


@pytest.mark.parametrize(
    "name",
    ["ALL", "REMOVEFILTERS", "HASONEVALUE", "ISFILTERED", "ISINSCOPE", "SELECTEDVALUE"],
)
def test_filter_context_reason_fits_functions_that_only_inspect_it(name):
    # HASONEVALUE, ISFILTERED, ISINSCOPE and SELECTEDVALUE read the filter context without
    # changing it.
    reason = refusal_reason(name)
    assert "depends on the filter context" in reason
    assert "changes" not in reason


@pytest.mark.parametrize(
    ("name", "fragment"),
    [
        ("SELECTEDVALUE", "depends on the filter context"),
        ("FIRSTDATE", "window measures"),
        ("LASTDATE", "window measures"),
        ("PATHITEM", "parent-child hierarchies"),
        ("PATHCONTAINS", "parent-child hierarchies"),
        ("PATHLENGTH", "parent-child hierarchies"),
        ("RELATED", "a field reached through a relationship"),
        ("LTRIM", "no page in the DAX function reference"),
        ("RTRIM", "no page in the DAX function reference"),
        ("ATAN2", "no page in the DAX function reference"),
    ],
)
def test_functions_without_an_exact_form_are_not_classified_as_portable(name, fragment):
    # Each reads the filter context, a relationship or a hierarchy path, or has no DAX
    # reference page, so no OSSIE_SQL_2026 expression is exact for it.
    _tier, verdict = CATALOG[name]
    assert verdict not in ("PORTABLE", "PORTABLE+RULE"), (name, verdict)
    assert name not in TRANSLATED_FUNCTIONS
    assert fragment in refusal_reason(name)


@pytest.mark.parametrize(
    ("name", "context"),
    [("EARLIER", "an outer row context"), ("EARLIEST", "the outermost row context")],
)
def test_row_context_functions_say_they_need_an_outer_row_context(name, context):
    # EARLIER and EARLIEST read a row context outside the current one; a measure has none.
    reason = refusal_reason(name)
    assert context in reason
    assert "measure does not have" in reason
    assert "filter context" not in reason
    assert "operates on tables" not in reason


# Functions whose verdict moved from PORTABLE or PORTABLE+RULE, grouped by their new verdict.
# The translator refuses each one by name, whatever its arguments, and the specification has
# no exact form for it: a missing function (SPEC-GAP), or a result that depends on a
# convention, an error value, floating point, a locale, a time zone or a collation (REFUSE).
RECLASSIFIED = {
    "SPEC-GAP(hyperbolic-functions)": ["SINH", "COSH", "TANH", "ASINH", "ACOSH", "ATANH"],
    "SPEC-GAP(rounding-to-significance)": ["CEILING", "FLOOR", "MROUND"],
    "SPEC-GAP(row-count-grain)": ["COUNTROWS", "COUNTBLANK"],
    "REFUSE": [
        "COT", "COTH", "ACOT", "ACOTH", "ODD",
        "FV", "PV", "PMT", "PPMT", "IPMT", "ISPMT", "NPER", "RRI", "SLN", "SYD", "PDURATION",
        "EFFECT", "NOMINAL", "CUMIPMT", "CUMPRINC", "DOLLARDE", "DOLLARFR", "TBILLEQ",
        "TBILLPRICE", "TBILLYIELD",
        "GCD", "LCM", "FACT", "GEOMEAN", "GEOMEANX", "APPROXIMATEDISTINCTCOUNT",
        "CONVERT", "CURRENCY", "YEARFRAC",
        "TRIM", "EXACT", "SUBSTITUTE", "REPLACE", "VALUE", "CONTAINSSTRING",
        "CONTAINSSTRINGEXACT",
        "DATEVALUE", "TIMEVALUE", "TIME", "NOW", "TODAY", "UTCNOW", "UTCTODAY",
        "STDEV.P", "VAR.P", "STDEVX.P", "VARX.P",
    ],
}

# PORTABLE or PORTABLE+RULE functions the translator refuses by name that keep their verdict:
# each has an exact OSSIE_SQL_2026 form that is not emitted yet. ROUNDUP is the spec's CEIL
# applied to the scaled value, exact where the arithmetic stays DECIMAL, as ROUND's rewrite
# is. AVERAGEA, MINA and MAXA are AVERAGE, MIN and MAX over a numeric column (MINA and MAXA
# return 0 where there are no values, so they are COALESCE(MIN(x), 0) and COALESCE(MAX(x), 0)).
FUTURE_TRANSLATIONS = {"ROUNDUP", "AVERAGEA", "MINA", "MAXA"}

_NAMED_REFUSALS = (
    _dax_to_sql._MATH_REFUSED,
    _dax_to_sql._TEXT_REFUSED,
    _dax_to_sql._DATE_REFUSED,
    _dax_to_sql._LONG_TAIL_REFUSED,
    _dax_to_sql._SEMANTIC_MISMATCH,
    _dax_to_sql._CONTEXT_REFUSED,
)


def _resolve_sales_amount(table, column):
    return (table, column, "Decimal") if (table, column) == ("Sales", "Amount") else None


@pytest.mark.parametrize(
    ("verdict", "name"),
    [(verdict, name) for verdict, names in RECLASSIFIED.items() for name in names],
)
def test_functions_without_an_exact_form_are_reclassified(verdict, name):
    # The new verdict replaces PORTABLE or PORTABLE+RULE, and the reason a caller sees no
    # longer claims an exact form that is not translated yet, from either path.
    assert CATALOG[name][1] == verdict
    assert name not in TRANSLATED_FUNCTIONS
    assert "not translated yet" not in refusal_reason(name)
    sql, reason = translate_measure(f"{name}('Sales'[Amount])", _resolve_sales_amount)
    assert sql is None
    assert reason and "not translated yet" not in reason


def test_refused_portable_functions_are_only_future_translations():
    # Every PORTABLE or PORTABLE+RULE function the translator refuses by name is listed in
    # FUTURE_TRANSLATIONS, so a new named refusal cannot leave a PORTABLE verdict unexamined.
    named = {
        name
        for name, (_tier, verdict) in CATALOG.items()
        if verdict in ("PORTABLE", "PORTABLE+RULE") and any(name in r for r in _NAMED_REFUSALS)
    }
    assert named == FUTURE_TRANSLATIONS


def test_every_spec_gap_feature_is_described():
    for name, (_tier, verdict) in CATALOG.items():
        if verdict.startswith("SPEC-GAP("):
            assert verdict[len("SPEC-GAP(") : -1] in _SPEC_GAP_FEATURES, name


_NOT_YET_PHRASES = ("later tier", "not translated yet")
_GAP_OR_REFUSED = sorted(
    name for name, (_tier, verdict) in CATALOG.items()
    if verdict == "REFUSE" or verdict.startswith("SPEC-GAP(")
)


@pytest.mark.parametrize("arguments", ["()", "('Sales'[Amount])", "('Sales'[Amount], 1)"])
@pytest.mark.parametrize("name", _GAP_OR_REFUSED)
def test_spec_gap_and_refused_reasons_do_not_say_later_tier_or_not_yet(name, arguments):
    # A SPEC-GAP or REFUSE function has no exact form, so neither the catalogue reason nor the
    # translator's reason may say it waits on a later tier or on a translation not yet written.
    sql, translator_reason = translate_measure(f"{name}{arguments}", _resolve_sales_amount)
    assert sql is None, name
    assert translator_reason, name
    for text in (refusal_reason(name), translator_reason):
        for phrase in _NOT_YET_PHRASES:
            assert phrase not in text, (name, phrase, text)


def test_related_refusal_is_the_catalogue_reason():
    # RELATED is a SPEC-GAP, and the reason a user sees is the catalogue's, word for word.
    sql, reason = translate_measure("RELATED('Sales'[Amount])", _resolve_sales_amount)
    assert sql is None
    assert reason == refusal_reason("RELATED")
    assert "which the Apache Ossie specification does not define yet" in reason
