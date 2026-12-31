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

"""A deliberately narrow DAX-to-OSSIE_SQL translator for Power BI measures.

Power BI measures are DAX. On import, the Microsoft converter keeps them as DAX,
so a measure that leaves Power BI arrives at every other engine as an opaque
vendor string it cannot evaluate. This module is the opt-in reverse of
``_sql_to_dax``: it translates the measures whose ``OSSIE_SQL_2026`` equivalent is
exact, and refuses everything else.

The governing rule is the one ``_sql_to_dax`` states and ``#437`` argues for:
never emit a plausible-looking expression that was not authored for the target.
A measure this module declines is kept verbatim as DAX with a diagnostic; a
measure it mistranslated would deploy cleanly on another engine and quietly
return a wrong number. Refusal is the safe default; translation is the exception
that must be proven exact.

The measure is parsed in full (``_dax_parser``), so anything outside the translated
set is refused by name, with the reason recorded for that function in
``_dax_catalog``, or a more specific one from the refusal tables below.

What is translated
------------------
Single-column aggregates, the exact reverses of what ``_sql_to_dax`` emits::

    SUM('Sales'[Amount])                 ->  SUM(Sales.Amount)
    AVERAGE('Sales'[Amount])             ->  AVG(Sales.Amount)
    MIN('Sales'[Amount])                 ->  MIN(Sales.Amount)
    MAX('Sales'[Amount])                 ->  MAX(Sales.Amount)
    COUNTA('Sales'[Customer])            ->  COUNT(Sales.Customer)
    DISTINCTCOUNTNOBLANK('Sales'[Cust])  ->  COUNT(DISTINCT Sales.Cust)

and, each by a rule that makes it exact:

* ``COUNT(col)`` -> ``COUNT(col)`` for a typed column that is not boolean: DAX ``COUNT``
  documents ``TRUE``/``FALSE`` values as unsupported, and counts the non-blank values of
  any other type, as SQL ``COUNT`` counts the non-NULL ones.
* ``DISTINCTCOUNT(col)`` -> ``COUNT(DISTINCT col) + MAX(CASE WHEN col IS NULL THEN 1 ELSE
  0 END)``: DAX counts BLANK as one more distinct value, SQL ``COUNT(DISTINCT)`` skips NULL,
  so 1 is added when the column holds a NULL. Over no rows the ``MAX`` is NULL, so the
  result is NULL, as DAX's BLANK.
* ``MEDIAN``, ``STDEV.S`` (-> ``STDDEV_SAMP``) and ``VAR.S`` (-> ``VAR_SAMP``) over a
  numeric column, and ``PERCENTILE.INC(col, k)`` -> ``PERCENTILE_CONT(k) WITHIN GROUP
  (ORDER BY col)`` for a literal ``k`` above 0 and at most 1 (both interpolate at position
  ``k * (n - 1) + 1``). Where DAX raises an error for too few values (one value for
  ``STDEV.S`` and ``VAR.S``), SQL's sample forms return NULL: neither side produces a
  number. ``STDEV.P`` and ``VAR.P`` are refused, because SQL's population forms return 0
  for one value where DAX fails (see ``_SEMANTIC_MISMATCH``).
* ``AVERAGEA``, ``MINA`` and ``MAXA`` over a numeric or TRUE/FALSE column, which DAX counts as
  1 and 0. Power BI ignores a blank in all of them (checked in the Power BI service, DAX query
  view, 2026-12-18: AVERAGEA gave 2 for a number column [1, blank, 3], and 1/3 for a Logical
  column [TRUE, blank, FALSE, FALSE]). So ``AVERAGEA(col)`` is ``AVG(col)`` for a number and
  ``AVG(CASE WHEN col THEN 1 WHEN NOT col THEN 0 END)`` for a boolean, whose form yields NULL
  for a blank and so is skipped. ``MINA`` and ``MAXA`` are ``MIN(col)`` and ``MAX(col)``:
  they skip blanks, and with no usable value (an empty table, an all-blank group, or a filter
  that matches no row) they return BLANK, checked in Power BI on 2026-12-18 with ISBLANK.

and the X-iterators over a table named directly: ``SUMX(T, e)`` -> ``SUM(e)``, likewise
``AVERAGEX`` (``AVG``), ``MINX`` / ``MAXX``, ``COUNTX`` (``COUNT``, not over TRUE/FALSE),
``COUNTAX`` (``COUNT``, TRUE/FALSE included, as ``COUNTA`` counts them), ``MEDIANX``,
``PERCENTILEX.INC`` (``PERCENTILE_CONT ... WITHIN GROUP``, with the same rule for ``k``),
``STDEVX.S`` and ``VARX.S``.
``STDEVX.P`` and ``VARX.P`` are refused for the same reason as ``STDEV.P``.
The row expression ``e`` is translated in the row context of ``T``:
``T[col]`` is the column's value on the row, and the BLANK rules above apply per row. DAX
skips BLANK results as SQL skips NULL. ``e`` may read only columns of ``T`` (another table
needs ``RELATED``) and no measure (context transition) or aggregate (nested aggregation),
and must read at least one column, so the aggregate reads exactly one dataset.

and composition over them:

* ``DIVIDE(a, b)`` -> ``a / NULLIF(b, 0)``. DAX returns BLANK when ``b`` is zero or
  BLANK; ``NULLIF`` gives NULL in both cases. This is also the form ``_sql_to_dax``
  turns back into ``DIVIDE``, so the pair round-trips.
* ``a * b``, exact: BLANK times anything is BLANK, as NULL is in SQL.
* ``a + b`` and ``a - b``. DAX treats BLANK as 0 here unless both sides are BLANK
  (``BLANK + 5`` is 5, ``BLANK + BLANK`` is BLANK), whereas SQL ``NULL + 5`` is NULL.
  So each nullable operand is wrapped in ``COALESCE(x, 0)``, and when both operands
  can be NULL the result is guarded so that two BLANKs still give NULL::

      [Sales] - [Cost]  ->  CASE WHEN s IS NULL AND c IS NULL THEN NULL
                                 ELSE COALESCE(s, 0) - COALESCE(c, 0) END

* ``a / n`` for a non-zero numeric literal ``n``.
* Numeric literals, parentheses, unary ``+``, and ``-`` on a numeric literal. DAX also
  accepts ``.5`` and ``2.``; they are written as ``0.5`` and ``2.0``, the forms every SQL
  engine reads. An exponent (``1e3``) is kept: it is the SQL approximate numeric literal.
* Measure references ``[Other Measure]``, expanded inline. At the top level of a
  measure there is no row context, so a referenced measure evaluates in the same
  filter context as the measure that references it, and inlining is exact.
* ``VAR`` / ``RETURN``, by substituting each variable where it is used (a variable is
  evaluated once, in the context where it is defined, which is the same context).

and logic and conditionals, again matching DAX's documented BLANK rules:

* Comparisons ``= <> < > <= >=`` between numbers. DAX compares a BLANK number as 0
  (``BLANK = 0`` is TRUE), so each nullable operand is wrapped in ``COALESCE(x, 0)``;
  a comparison is therefore never NULL, as in DAX.
* ``=`` and ``<>`` of text against a text literal, as ``COALESCE(x, '') ILIKE 'literal'``:
  DAX compares text without regard to case and a BLANK as the empty string. Outside a
  filter as well as inside one.
* Strict ``==``, which does not coerce (``BLANK == 0`` is FALSE, ``BLANK == BLANK`` is
  TRUE): ``a IS NOT DISTINCT FROM b``.
* ``=`` and ``<>`` of a boolean against ``TRUE``, ``FALSE``, ``BLANK()`` or another boolean.
  A BLANK boolean reads as FALSE here (checked in Power BI, 18 December 2026), so a nullable
  operand becomes ``COALESCE(x, FALSE)`` and the comparison is plain SQL:
  ``B[Flag] = TRUE()`` -> ``COALESCE(b.flag, FALSE) = TRUE``. Ordering booleans and comparing
  one with a number are refused.
* ``IF(test, a[, b])`` and ``IF.EAGER`` -> ``CASE WHEN test THEN a [ELSE b] END``; without
  a value if false both return BLANK / NULL. A numeric test is TRUE when non-zero, and
  BLANK counts as 0, so it becomes ``COALESCE(x, 0) <> 0``. A boolean test reads a BLANK
  boolean as FALSE (``COALESCE(x, FALSE)``).
* ``SWITCH(TRUE, test, result, ..., [else])`` -> ``CASE WHEN ... END`` (BLANK when nothing
  matches and there is no else).
* ``COALESCE``, ``BLANK()``, ``ISBLANK(x)`` (``x IS NULL``), ``TRUE`` / ``FALSE``,
  ``AND`` / ``OR`` / ``NOT`` and ``&&`` / ``||`` (a BLANK operand reads as FALSE), and text
  literals as results.

An aggregate is a number for arithmetic, comparisons and conditions only when it is known
to be one: ``COUNTA`` and ``DISTINCTCOUNTNOBLANK`` always are, while ``SUM``, ``AVERAGE``,
``MIN`` and ``MAX`` take the type of their column, which the ``resolve`` callback reports
from the model. ``MAX`` over a date or text column is a date or text value, so it is never
wrapped in ``COALESCE(x, 0)``.

and math functions, but only for arguments that can never be BLANK (a literal,
``COALESCE(x, 0)``, a variable holding one), because Microsoft does not document what
they return for BLANK: ``ABS``, ``SIGN``, ``SQRT``, ``POWER``, ``EXP``, ``LN``, ``LOG10``,
``PI``, trigonometry, ``DEGREES`` / ``RADIANS``; ``LOG(number, base)`` -> ``LOG(base,
number)`` (base 10 when omitted, ``LOG10``); ``INT`` -> ``FLOOR``; ``TRUNC`` and ``ROUNDDOWN``
-> ``TRUNC(x, d)``; ``QUOTIENT`` -> ``TRUNC(CAST(n AS DOUBLE) / d, 0)``; and ``MOD``, whose
result takes the sign of the divisor, -> ``n - d * FLOOR(CAST(n AS DOUBLE) / d)`` (the
documented identity; SQL ``MOD`` takes the sign of the dividend); ``ODD``, which rounds
away from zero to an odd integer, -> the odd integer above ``CEIL(ABS(x))`` times a sign
factor ``CASE WHEN x < 0 THEN -1 ELSE 1 END``; a BLANK argument reads as 0
(``COALESCE(x, 0)``; Power BI gives ``ODD(BLANK())`` = 1), so a nullable argument is
translated too; ``EVEN``, which rounds away from zero to an even integer, ->
``2 * SIGN(x) * CEIL(CAST(ABS(x) AS DOUBLE) / 2)``, is translated for a nullable argument as
well, because Power BI gives ``EVEN(BLANK())`` = BLANK: the formula maps NULL to NULL and the
result is nullable;
``ISO.CEILING(x)``, and ``ISO.CEILING(x, 1)``, -> ``CEIL(x)``; and ``SQRTPI(x)`` ->
``SQRT(x * PI())``. ``MOD``, ``QUOTIENT`` and ``EVEN`` force true division so an engine
that truncates integer division gives the same result. ``MOD`` and ``QUOTIENT`` are
translated only for a nonzero literal divisor, signed or not, because DAX raises an error for
a zero divisor where SQL engines return NULL. The domains of the other functions
are checked too, because DAX and SQL disagree outside them: ``SQRT`` and ``SQRTPI`` need a
number known not to be negative, ``LN``, ``LOG10`` and ``LOG`` a number known to be positive
(and a base that is a positive literal other than 1), and ``POWER`` a positive base or a
positive whole-number literal exponent. "Known" means the sign follows from the expression:
a literal, ``ABS(...)``, or a variable bound to one. Anything else is refused.

``ROUNDUP(x, d)`` rounds away from zero to ``d`` decimal places. It is translated only for a
fixed decimal ``x`` (a ``decimal`` column, or an expression typed as one) and an integer
literal ``d`` from 0 to 4, since a fixed decimal has four places. The result is ``CEIL`` of the
scaled value, mirrored for a negative ``x``; a ``CASE`` picks the branch, since the spec does
not fix the type ``SIGN`` returns. ``ROUNDUP(x, 2)`` is ``(CASE WHEN x < 0 THEN -CEIL((0 - CAST(x
AS DECIMAL(38, 4))) * 100) ELSE CEIL(CAST(x AS DECIMAL(38, 4)) * 100) END) * CAST(0.01 AS
DECIMAL(38, 2))``: the cast keeps the scaling from overflowing a narrow decimal, and the scaled
value is brought back by multiplying with the exact factor ``10 ** -d`` rather than dividing by
``10 ** d``, which DuckDB evaluates in DOUBLE. A double or whole-number operand is refused:
the reference does not settle how DAX rounds a double (``x * 100`` in binary floating point
gives 110.00000000000001 for 1.1), and a whole number is kept to one type. A negative ``d``
(rounding left of the decimal point) is refused, as ``ROUND`` refuses it.

and text functions, again only for arguments that can never be BLANK (a text literal,
``COALESCE(x, "")``, a column that is not nullable), for the same reason: ``LEFT`` /
``RIGHT`` (count omitted is 1), ``MID`` -> ``SUBSTRING``, ``LEN`` -> ``LENGTH``, ``UPPER``,
``LOWER``. Counts and positions must be non-negative integer literals (positions from 1),
because DAX raises an error on a negative one where SQL engines differ.

and ``&`` and CONCATENATE -> ``CONCAT``, over text that may be BLANK, because DAX reads a
BLANK operand as "" (``BLANK() & "x"`` is "x", verified in Power BI). The result is BLANK
only when every operand is (``BLANK() & BLANK()`` is BLANK, not ""): an operand that may
be BLANK is wrapped in ``COALESCE(x, '')``, and when every operand may be BLANK the result
is guarded by ``CASE WHEN a IS NULL AND b IS NULL THEN NULL ... END``. A number or a date
operand is refused, because DAX converts it to text by locale and format.

and date functions, only for a date that can never be BLANK (DAX reads a BLANK date as 30
December 1899, so ``YEAR(BLANK())`` is 1899, where SQL gives NULL): ``YEAR``, ``QUARTER``,
``MONTH`` and ``DAY`` of a date or datetime, and ``HOUR``, ``MINUTE`` and ``SECOND`` of a
datetime (DAX gives 0 for a date-only value, while the spec's ``HOUR`` takes a timestamp);
``WEEKDAY(date, t)`` for a date that can never be BLANK and a literal ``t`` of 1, 2 or 3
(default 1), by the spec's ``EXTRACT(DAYOFWEEK FROM date)``, the ISO day number (Monday 1 ..
Sunday 7): ``t`` = 2 is that day, ``t`` = 3 is that day minus 1, and ``t`` = 1 is
``MOD(day, 7) + 1`` (Sunday 1 .. Saturday 7); the other return types are refused;
``DATE(y, m, d)`` with integer literals for a valid date from 1900 on -> ``DATE 'YYYY-MM-DD'``
(DAX shifts earlier years and rolls out-of-range months and days over);
``EDATE(date, n)`` -> ``DATEADD(month, n, date)`` for a date-only value and an integer
literal ``n``; and ``EOMONTH(date, n)`` -> ``CAST(DATEADD(day, -1, DATEADD(month, n + 1,
DATE_TRUNC('month', date))) AS DATE)``. EOMONTH truncates first, so no day overflows a
shorter month and the result does not depend on how an engine clamps month-ends; EDATE
relies on ``DATEADD`` clamping a month-end the way DAX does (31 January plus one month is
the last day of February), which engines agree on and the spec does not spell out.
A date and a datetime combine as a datetime (``COALESCE(datetime, DATE(...))``).

Calculated columns
------------------
``translate_column`` translates a calculated column, which DAX evaluates once per row
of its own table (row context). The same rules apply, plus:

* ``[Column]`` and ``'Table'[Column]`` of the column's own table become the referenced
  column's *source column*: the spec's field expressions refer to source columns, not to
  other fields. A referenced calculated column is expanded inline (it is evaluated on
  the same row, so inlining is exact), like a measure reference.
* A column's TMSL ``isNullable: false`` is the never-BLANK precondition the text functions
  (other than ``&`` and CONCATENATE, which handle BLANK) and math functions need; a column
  without it may be BLANK.
* A calculated column stores its expression's value converted to the column's declared
  ``dataType``. The conversion is not translated, so a column whose expression is of
  another kind than its declared type (a number in a column declared as text) is
  refused, and so is a reference to such a column. ``automatic`` and ``unknown``
  declare nothing.
* A column declared ``int64`` holds a whole number and one declared ``decimal`` a fixed
  decimal (four decimal places). Such a column is translated only when its expression
  is one already, by DAX's own typing, so that no conversion is needed: an integer
  literal, an ``int64`` column, ``LEN``, the date parts, ``DATEDIFF`` and ``WEEKDAY`` are
  whole numbers, a
  ``decimal`` column is a fixed decimal, ``+``, ``-`` and ``*`` of whole numbers give a
  whole number, and ``+`` and ``-`` of fixed decimals and whole numbers, and ``*`` of a
  fixed decimal and a whole number, give a fixed decimal. A whole number also fits a
  ``decimal`` column. Every other number (``/``, ``DIVIDE``, the math functions, a
  literal with a decimal point, a ``double`` column) is refused in these columns: DAX
  would round or truncate it. Overflow of the 64-bit range is not modelled.
* Refused: an aggregate (in a calculated column it ranges over the whole table, which a
  field expression cannot express), a measure reference (evaluated with context
  transition), a column of another table (needs ``RELATED``, which the specification does
  not define yet), and a column that is not text, number, boolean, date or datetime (a later
  tier). A ``dateTime``
  column with a date-only format string is a date, as on import.

Fixed-decimal rounding (not reproduced)
---------------------------------------
A Power BI ``decimal`` ("Fixed Decimal Number", Currency) has four decimal places, and
DAX rounds some arithmetic on it to four places: a fixed decimal times a non-whole number
(``[Price] * 1.2``), and a fixed decimal divided by a number (``[Price] / 3``). The
translated SQL does not round, so a measure translated here can differ from DAX from the
fifth decimal place on. The difference is at most 0.00005 per rounded operation, and a
chain of such operations can add up. For example, a price of 10.0001 times 1.2 is
12.00012 in SQL and 12.0001 in DAX.

A measure declares no type, and the typing above does not reach measures: an aggregate
over a ``decimal`` column is only a number here. So the converter neither rounds these
results nor warns about them, and the translation stays exact to the precision of the
SQL engine. A calculated column does not have this gap: it declares its type, and a
``decimal`` column whose expression would need the rounding is refused (see above).
``ROUND(x, 4)`` is not emitted to reproduce DAX: the spec's ``ROUND`` does not say how
ties are broken, so it would not match DAX's rounding for certain.
Multiplying a fixed decimal by a whole number, and multiplying two fixed decimals (which
DAX types as a floating-point number), are not rounded to four places, so they agree.
``DIVIDE`` is translated to the same SQL as ``/`` by a literal; whether DAX rounds its
result the way it rounds ``/`` is not verified.

What is refused (and why, so the refusal is defensible)
-------------------------------------------------------
* ``COUNT`` over a boolean column or a column the model gives no type for, and the
  statistics over a column that is not numeric. As ``_sql_to_dax`` notes, a DAX count
  over an empty set is BLANK where SQL gives 0; that convention is accepted in both
  directions (``COUNTA``, ``COUNT``).
* ``COUNTROWS`` and ``COUNTBLANK``: both need ``COUNT(*)``, which reads no dataset, and a
  model-scoped metric whose aggregate reads no dataset has no defined grain in the spec.
  ``PERCENTILE.EXC`` (it interpolates at ``k * (n + 1)``; the spec has no exclusive
  form), and ``AVERAGEA`` / ``MINA`` / ``MAXA`` over a text or date column: DAX counts other
  text as 0, a rule that depends on how the text parses, and a date as a number.
* The ``/`` operator over anything but a non-zero literal: DAX returns Infinity or
  NaN when dividing by zero or BLANK, which has no portable form (``DIVIDE`` does).
* ``MOD`` and ``QUOTIENT`` over a divisor that is not a nonzero literal: DAX raises an
  error for a zero divisor, and SQL engines return NULL for it.
* ``DIVIDE`` with an alternate result, ``^``, and ``-`` applied to an expression: later
  tiers.
* ``SWITCH`` matching a value (``SWITCH(x, 1, "a", ...)``): how BLANK matches a value is
  not documented, so only the ``SWITCH(TRUE, ...)`` form is translated.
* ``PERCENTILE.INC`` and ``PERCENTILEX.INC`` with a literal ``k`` of 0: the DAX reference
  gives both the smallest value and an error for ``k = 0``, and the result is not verified,
  so ``PERCENTILE_CONT(0)`` is not known to match. A ``k`` that is not a literal (``-0``,
  ``1 - 1``, a measure) is refused too: only a literal ``k`` is translated.
* Comparisons of text other than ``=`` and ``<>`` against a text literal (``<``, ``>``, or
  two text values), and results that mix types (text in one branch, a number in
  another): later tiers. This includes ``SUM``, ``AVERAGE``, ``MIN`` and ``MAX`` over a
  column that is not numeric (``MAX('Sales'[ShipDate]) > MAX('Sales'[OrderDate])``,
  ``MIN('Customer'[Country]) = MAX('Customer'[Country])``) or whose type the model does not
  give: comparing a BLANK date or text needs other rules than ``COALESCE(x, 0)``.
* ``TRIM``: DAX also collapses inner runs of spaces; the spec's ``TRIM`` removes only
  leading and trailing whitespace, and it does not fix whether ``REGEXP_REPLACE`` replaces
  every match. ``EXACT`` and ``SUBSTITUTE`` (both are case-sensitive in DAX; whether a
  SQL text comparison or ``REPLACE`` is depends on the engine's collation), ``VALUE``
  (DAX raises an error on text that is not a number and parses by locale), ``FIND`` /
  ``SEARCH`` (an error when not found), ``CONTAINSSTRING`` (case-insensitive, with
  wildcards), and a text function over a number (DAX formats the number as text). A text
  function other than ``&`` and CONCATENATE over a value that may be BLANK.
* ``DATEDIFF`` with ``WEEK``: the spec's weeks start on Monday (``DATE_TRUNC('week')``),
  and DAX does not document the week start of ``DATEDIFF``. ``DATEDIFF`` of a date and a
  datetime, and ``HOUR`` / ``MINUTE`` / ``SECOND`` between date-only values.
  Date arithmetic and comparisons (``[Date] + 1``), ``EDATE`` of a datetime, a time of day
  or a timestamp with a time zone, and a date that may be BLANK.
* ``CEILING`` / ``FLOOR`` (rounding to a multiple of a significance), and ``ROUNDUP`` over a
  value that is not a fixed decimal, or with a ``d`` that is not an integer literal from 0 to
  4: later tiers. A math function over a value that may be BLANK, except ``EVEN`` and
  ``ODD``, which are translated for one (see above).
* Every other function, with the reason ``_dax_catalog`` records for it (a later
  tier of this converter, a feature the specification does not define yet, or no
  portable form at all), unless a refusal table here gives it a more specific one:
  ``_SEMANTIC_MISMATCH``, ``_MATH_REFUSED``, ``_LONG_TAIL_REFUSED``, ``_TEXT_REFUSED``,
  ``_DATE_REFUSED`` and ``_CONTEXT_REFUSED``. These win over a ``PORTABLE`` verdict.
* A column that is not fully qualified as ``Table[Column]``, a column that does not
  resolve to exactly one dataset field, and a calculated column reading a source
  column whose name SQL text cannot carry (empty, or with a NUL character). A name
  that needs quotes, with spaces or a reserved word, is quoted, as a model-level
  measure's field is.

One reading is shared with ``_sql_to_dax`` rather than settled by the specification:
``OSSIE_SQL_2026`` division is taken to be true division, as DAX division is.

This module performs no I/O and holds no model state. The caller supplies a
``resolve`` callback mapping a DAX (table, column) to the Ossie (dataset, field,
datatype), and optionally the model's measures for measure references.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, replace

from ._common import sql_identifier
from ._dax_catalog import refusal_reason
from ._dax_parser import (
    Binary,
    Bracket,
    Call,
    Column,
    DaxParseError,
    Name,
    Number,
    Row,
    String,
    Table,
    TableConstructor,
    Unary,
    Var,
    parse_dax,
)

#: DAX aggregate -> OSSIE_SQL aggregate, for the exact reverses of _sql_to_dax.
#: COUNTA and DISTINCTCOUNTNOBLANK are what _sql_to_dax emits for SQL COUNT and
#: COUNT(DISTINCT); reversing those same functions keeps the round-trip exact.
_AGGREGATES = {
    "SUM": "SUM({})",
    "AVERAGE": "AVG({})",
    "MIN": "MIN({})",
    "MAX": "MAX({})",
    "COUNTA": "COUNT({})",
    "DISTINCTCOUNTNOBLANK": "COUNT(DISTINCT {})",
}

#: Aggregates that return a count, a number whatever the column's type.
_COUNTS = frozenset({"COUNTA", "DISTINCTCOUNTNOBLANK"})

#: Column aggregates beyond the six reverses of _sql_to_dax, each with the rule that makes
#: it exact: name -> (SQL template, kinds of column it accepts, result kind or None for
#: the column's own kind).
_NUMERIC_KINDS = frozenset({"number"})
_COLUMN_AGGREGATES = {
    # DAX COUNT counts the non-blank values of a column of any type except boolean
    # (TRUE/FALSE are documented as unsupported), so a typed, non-boolean column is SQL COUNT.
    "COUNT": ("COUNT({c})", frozenset({"number", "text", "date", "datetime", "time"}), "number"),
    # DAX DISTINCTCOUNT counts BLANK as one more distinct value; SQL COUNT(DISTINCT) skips
    # NULL. Adding 1 when the column holds a NULL is exact, and over no rows the MAX is NULL,
    # so the whole is NULL, as DAX's BLANK. The sum is parenthesised because the fragment is
    # an atom: `DISTINCTCOUNT(x) * 10` must multiply the whole count, not only the MAX term.
    "DISTINCTCOUNT": (
        "(COUNT(DISTINCT {c}) + MAX(CASE WHEN {c} IS NULL THEN 1 ELSE 0 END))",
        frozenset({"number", "text", "date", "datetime", "time", "boolean"}),
        "number",
    ),
    # Statistics over the non-blank numbers, as in SQL over the non-NULL ones.
    "MEDIAN": ("MEDIAN({c})", _NUMERIC_KINDS, "number"),
    "STDEV.S": ("STDDEV_SAMP({c})", _NUMERIC_KINDS, "number"),
    "VAR.S": ("VAR_SAMP({c})", _NUMERIC_KINDS, "number"),
}

#: Functions whose DAX semantics differ from the SQL function of the same name, so a
#: generic catalog reason would understate why they are refused.
_SEMANTIC_MISMATCH = {
    "COUNTROWS": "COUNTROWS becomes COUNT(*), which reads no dataset: a model-scoped metric "
    "whose aggregate reads no dataset has no defined grain in the spec (COUNTA over a key "
    "column is the portable form)",
    "COUNTBLANK": "COUNTBLANK needs COUNT(*) minus COUNT(x), and COUNT(*) reads no dataset, "
    "so the metric has no defined grain in the spec",
    "PERCENTILE.EXC": "DAX PERCENTILE.EXC interpolates at position k * (n + 1); the spec's "
    "PERCENTILE_CONT interpolates at k * (n - 1) + 1, and has no exclusive form",
    # DAX STDEV.P and VAR.P return an error when the column has fewer than two non-blank
    # rows (https://learn.microsoft.com/en-us/dax/stdev-p-function-dax and
    # https://learn.microsoft.com/en-us/dax/var-p-function-dax), while SQL's population
    # forms return 0 for one value. A one-row population would be a number where DAX fails.
    "STDEV.P": "DAX STDEV.P raises an error below two non-blank rows, where SQL STDDEV_POP "
    "returns 0 for one row, so the population form is refused (STDEV.S is translated)",
    "VAR.P": "DAX VAR.P raises an error below two non-blank rows, where SQL VAR_POP returns "
    "0 for one row, so the population form is refused (VAR.S is translated)",
    # DAX STDEVX.P and VARX.P return the same error below two non-blank values
    # (https://learn.microsoft.com/en-us/dax/stdevx-p-function-dax and
    # https://learn.microsoft.com/en-us/dax/varx-p-function-dax).
    "STDEVX.P": "DAX STDEVX.P raises an error below two non-blank rows, where SQL STDDEV_POP "
    "returns 0 for one row, so the population form is refused (STDEVX.S is translated)",
    "VARX.P": "DAX VARX.P raises an error below two non-blank rows, where SQL VAR_POP returns "
    "0 for one row, so the population form is refused (VARX.S is translated)",
}

#: Every DAX function this module emits a translation for.
TRANSLATED_FUNCTIONS = frozenset(_AGGREGATES) | frozenset(
    ("ABS", "SIGN", "SQRT", "POWER", "EXP", "LN", "LOG", "LOG10", "INT", "TRUNC",
     "ROUND", "ROUNDDOWN", "ROUNDUP", "QUOTIENT", "MOD", "PI", "SIN", "COS", "TAN", "ASIN", "ACOS",
     "ATAN",
     "DEGREES", "RADIANS")
) | {
    "DIVIDE", "IF", "IF.EAGER", "SWITCH", "COALESCE", "BLANK", "ISBLANK",
    "TRUE", "FALSE", "AND", "OR", "NOT", "FILTER", "KEEPFILTERS",
    "LEFT", "RIGHT", "MID", "LEN", "UPPER", "LOWER", "CONCATENATE",
    "YEAR", "QUARTER", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND", "DATE", "EDATE",
    "EOMONTH", "DATEDIFF", "WEEKDAY",
} | frozenset(("COUNT", "DISTINCTCOUNT", "MEDIAN", "PERCENTILE.INC", "STDEV.S", "VAR.S",
                                   "AVERAGEA", "MINA", "MAXA")) | (
    frozenset(("SUMX", "AVERAGEX", "MINX", "MAXX", "COUNTX", "MEDIANX", "PERCENTILEX.INC",
               "STDEVX.S", "VARX.S"))) | frozenset(
        ("EVEN", "ODD", "ISO.CEILING", "SQRTPI", "COUNTAX")) | (
    frozenset(("ISEVEN", "ISODD", "ISNUMBER", "ISNUMERIC", "ISTEXT", "ISSTRING", "ISNONTEXT",
               "ISLOGICAL", "ISBOOLEAN")))


def _refuse_percentile_k_zero(name, k):
    """Refuse PERCENTILE.INC / PERCENTILEX.INC with a literal ``k`` of 0 (``0``, ``0.0``,
    ``0e0``). The DAX reference gives both the smallest value and an error for ``k = 0``, and
    the result is not verified, so ``PERCENTILE_CONT(0)`` is not known to match."""
    if float(k.text) == 0:
        raise _RefusedError(
            f"{name} with k = 0 is not translated: the DAX reference gives both the smallest "
            "value and an error for k = 0, and the result is not verified (k above 0 and at "
            "most 1 is translated)"
        )


_EXPONENT = re.compile(r"([^eE]*)(.*)")
_INTEGER = re.compile(r"\d+")

# Precedence of an emitted SQL fragment, for parenthesising only where needed.
_OR, _AND, _NOT, _CMP, _ADD, _MUL, _ATOM = 0, 1, 2, 3, 4, 5, 6

#: Fragment kinds. BLANK() is its own kind so it can stand in for a missing value of any type.
#: An aggregate over a column the model gives no type for is "untyped": not known to be a
#: number, so it is never used where a number is required.
_NUM, _BOOL, _TEXT, _DATE, _UNTYPED, _BLANK = (
    "number", "boolean", "text", "date", "untyped", "blank"
)
#: A date with a time of day (Ossie DateTime, a wall-clock timestamp), a time of day only,
#: and a timestamp with a time zone. Only date and datetime values are read by the date
#: functions; the other two are distinct so they never pass for one.
_DATETIME, _TIME, _DATETIME_TZ = "datetime", "time", "datetime with time zone"
#: What a number fragment is known to be, by DAX's typing: a whole number (Integer) or a
#: fixed decimal (Currency, four decimal places). None is any other number, and every
#: fragment that is not a number.
_WHOLE, _FIXED = "whole number", "fixed decimal"
_DATE_KINDS = frozenset({_DATE, _DATETIME})

#: Ossie datatypes and the fragment kind of an aggregate over a column of that type.
_KIND_OF_DATATYPE = {
    "Integer": _NUM,
    "Decimal": _NUM,
    "Float": _NUM,
    "String": _TEXT,
    "Boolean": _BOOL,
    "Date": _DATE,
    "Time": _TIME,
    "DateTime": _DATETIME,
    "DateTimeTz": _DATETIME_TZ,
}

#: DAX AVERAGEA, MINA and MAXA by the kind of column they accept: the SQL template per kind.
#: DAX counts TRUE as 1 and FALSE as 0, and Power BI ignores a blank in all three (checked
#: 2026-12-18). The boolean AVERAGEA form has no ELSE branch, so a blank yields NULL, which AVG
#: skips. MINA and MAXA are plain MIN and MAX: they give NULL, which is BLANK, with no usable value.
_COERCED_AGGREGATES = {
    "AVERAGEA": {
        _NUM: "AVG({c})",
        _BOOL: "AVG(CASE WHEN {c} THEN 1 WHEN NOT {c} THEN 0 END)",
    },
    "MINA": {
        _NUM: "MIN({c})",
        _BOOL: "MIN(CASE WHEN {c} IS NULL THEN NULL WHEN {c} THEN 1 ELSE 0 END)",
    },
    "MAXA": {
        _NUM: "MAX({c})",
        _BOOL: "MAX(CASE WHEN {c} IS NULL THEN NULL WHEN {c} THEN 1 ELSE 0 END)",
    },
}

_COMPARISONS = {"=": "=", "<>": "<>", "<": "<", ">": ">", "<=": "<=", ">=": ">="}


# Longest SQL fragment the translator emits. The BLANK guard on `+` and `-` repeats its
# operands and measure references are expanded inline, so a chain of derived measures
# can double the SQL at every level; past this size the measure is refused (kept as
# DAX) rather than emitted as megabytes of SQL.
_MAX_SQL_LENGTH = 4000


class _RefusedError(Exception):
    """Raised inside the translator; its message is the refusal reason."""


@dataclass(frozen=True)
class _Sql:
    text: str
    precedence: int
    nullable: bool
    kind: str = _NUM
    number: str | None = None

    def __post_init__(self):
        # Checked on every fragment, so a growing expression stops at the first
        # fragment over the limit instead of after it has been built.
        if len(self.text) > _MAX_SQL_LENGTH:
            raise _RefusedError(
                f"the expression is too large to translate exactly (over "
                f"{_MAX_SQL_LENGTH} characters of SQL)"
            )


def translate_measure(expression, resolve, measures=None, dataset=None):
    """Translate a DAX measure to an OSSIE_SQL expression.

    ``resolve`` maps a DAX ``(table, column)`` to the Ossie ``(dataset, field,
    datatype)``, or returns None when the column does not resolve to exactly one field.
    ``datatype`` is the field's Ossie datatype, or None when the model gives none.
    ``measures`` maps measure names to their DAX, for expanding measure references;
    without it a measure reference is refused. With ``dataset``, the measure is
    translated as a metric of that dataset: its fields are written by single-part name,
    as a dataset-scoped metric writes them. A column of any other dataset, or a field
    whose name needs quotes (a reserved word, or spaces), is refused: such a measure stays
    model-level. A measure that aggregates no field of the dataset is refused too: a
    constant is not an aggregate over it, with or without a filter. The columns of a filter
    condition do not count, since a filter only restricts an aggregate.

    Returns ``(sql, None)`` on success or ``(None, reason)`` on refusal. The
    caller keeps the original DAX and attaches ``reason`` as a diagnostic when a
    measure is refused.
    """
    # The parser and the translator are recursive, so a deeply nested expression or a
    # long chain of measure references could exhaust the stack; that one measure is
    # then kept as DAX instead of ending the whole import.
    too_deep = "the expression is too deeply nested to translate"
    try:
        tree = parse_dax(expression)
    except DaxParseError as error:
        return None, f"the DAX could not be parsed ({error})"
    except RecursionError:
        return None, too_deep
    translator = _Translator(resolve, measures, home_dataset=dataset)
    try:
        text = translator.translate(tree, {}).text
    except _RefusedError as refusal:
        return None, str(refusal)
    except RecursionError:
        return None, too_deep
    if dataset is not None and not translator.home_fields:
        # Every field a translation reads sits inside an aggregate (a bare column is refused),
        # so a measure that reads one field of the dataset is an aggregate expression over it
        # (relational_semantics.md 5.1 and 5.2). One that reads none is a constant or a
        # row-level expression, and stays a model-level metric. ``home_fields`` leaves out the
        # columns of filter conditions, so a constant under a filter reads none either.
        return None, (
            "the measure aggregates no field of its table, so it is not an aggregate over the "
            "dataset (a constant or a row-level expression stays a model-level metric)"
        )
    return text, None


@dataclass(frozen=True)
class RowColumn:
    """A column of the calculated column's own table, as ``translate_column`` sees it.

    ``source`` is the source column a data column reads (None for a calculated column),
    ``dax`` the expression of a calculated column (None for a data column), ``kind`` one
    of ``"number"``, ``"text"``, ``"boolean"``, ``"date"``, ``"datetime"``, ``"time"`` or
    None for any other type, and
    ``nullable`` False only when the column is declared ``isNullable: false``.
    ``number`` says more about a number column: ``"whole number"`` for ``int64``,
    ``"fixed decimal"`` for ``decimal``, None for any other.

    For a calculated column ``kind`` and ``number`` are those of its declared data type:
    ``kind`` is None when it declares none (its type is then its expression's), and the
    name of the declared type itself when no expression is translated under that type.
    """

    source: str | None
    dax: str | None
    kind: str | None
    nullable: bool = True
    number: str | None = None


def translate_column(expression, table, columns, kind=None, number=None):
    """Translate a DAX calculated column of ``table`` to an OSSIE_SQL field expression.

    ``columns`` maps each column name of ``table`` to a ``RowColumn``, and ``kind`` and
    ``number`` are those of the column's own declared data type, as in ``RowColumn``
    (``kind`` is None when it declares none). Returns ``(sql, None)`` on success or
    ``(None, reason)`` on refusal, like ``translate_measure``.
    """
    too_deep = "the expression is too deeply nested to translate"
    try:
        tree = parse_dax(expression)
    except DaxParseError as error:
        return None, f"the DAX could not be parsed ({error})"
    except RecursionError:
        return None, too_deep
    translator = _Translator(None, None, row_table=table, row_columns=columns)
    try:
        fragment = translator.translate(tree, {})
        _check_declared_kind("the column", kind, fragment, number)
        return fragment.text, None
    except _RefusedError as refusal:
        return None, str(refusal)
    except RecursionError:
        return None, too_deep


class _Translator:
    def __init__(
        self, resolve, measures, row_table=None, row_columns=None, iter_table=None,
        home_dataset=None,
    ):
        self.resolve = resolve
        # The dataset a dataset-scoped metric belongs to: its fields are single-part.
        self.home_dataset = home_dataset
        # The fields of ``home_dataset`` the translation reads, as written in the metric, not
        # counting the columns of filter conditions (see ``filter_condition``).
        self.home_fields = set()
        # Iterator row context: set while translating the row expression of SUMX and the
        # other X-iterators over ``iter_table``; ``reads`` counts the columns it reads.
        self.iter_table = iter_table
        self.reads = 0
        # Filters of the enclosing CALCULATE(..., KEEPFILTERS(...) / FILTER(...)): a list of
        # (table, condition) that every aggregate in the expression is restricted by.
        self.filters = []
        self.measures = {name.upper(): dax for name, dax in (measures or {}).items()}
        self.expanding = []
        # Row context: set when translating a calculated column of ``row_table``.
        self.row_table = row_table
        self.row_columns = {name.upper(): (name, c) for name, c in (row_columns or {}).items()}

    def field_ref(self, dataset, field):
        """A field as the metric's SQL names it: ``dataset.field``, or ``field`` alone in a
        metric of ``home_dataset``, which may not read another dataset. A name that needs
        quotes (spaces, reserved words) is quoted in the qualified form; in a metric of
        ``home_dataset`` it is refused, so that measure stays model-level. Every field the
        translation reads goes through here, so the DAX column references decide, not a
        re-parse of the SQL."""
        if self.home_dataset is None:
            return f"{sql_identifier(dataset)}.{sql_identifier(field)}"
        if dataset != self.home_dataset:
            raise _RefusedError(
                f"the measure reads '{dataset}', not only its own table "
                f"'{self.home_dataset}'"
            )
        # A dataset-scoped metric writes its fields bare. A quoted single-part name does not
        # validate (the spec's scope check reads it as undeclared), so the measure stays at
        # model level, where the qualified, quoted reference does.
        if sql_identifier(field) != field:
            raise _RefusedError(
                f"the measure reads '{field}', a field whose name needs quotes (a reserved "
                "word or spaces), and a dataset-scoped metric cannot write it bare"
            )
        self.home_fields.add(field)
        return field

    def translate(self, node, variables):
        if isinstance(node, Number):
            return _Sql(_sql_number(node.text), _ATOM, nullable=False, number=_literal_type(node))
        if isinstance(node, String):
            return _Sql("'" + node.value.replace("'", "''") + "'", _ATOM, False, _TEXT)
        if isinstance(node, Call):
            return self.call(node, variables)
        if isinstance(node, Binary):
            return self.binary(node, variables)
        if isinstance(node, Unary):
            return self.unary(node, variables)
        if isinstance(node, Bracket):
            if self.iter_table is not None:
                raise _RefusedError(
                    f"[{node.name}] inside an iterator's row expression: a measure there is "
                    "evaluated with context transition, and a column must name its table"
                )
            if self.row_table is not None:
                return self.row_column(node.name)
            return self.measure_reference(node.name)
        if isinstance(node, Name):
            if node.name.upper() in ("TRUE", "FALSE") and node.name.upper() not in variables:
                return _Sql(node.name.upper(), _ATOM, False, _BOOL)
            return self.variable(node.name, variables)
        if isinstance(node, Var):
            return self.var_block(node, variables)
        if isinstance(node, Column) and self.iter_table is not None:
            return self.iter_column(node)
        if isinstance(node, Column) and self.row_table is not None:
            if node.table.upper() != self.row_table.upper():
                raise _RefusedError(
                    f"'{node.table}'[{node.column}] is a column of another table; reading "
                    "it from a calculated column needs RELATED, which the Apache Ossie "
                    "specification does not define yet"
                )
            return self.row_column(node.column)
        if isinstance(node, Column):
            raise _RefusedError(
                f"a bare column reference ('{node.table}'[{node.column}]) is not a measure; "
                "only aggregates over columns are translated"
            )
        if isinstance(node, (TableConstructor, Row)):
            raise _RefusedError(
                "a table constructor ({...}) is a table, which a metric expression cannot express"
            )
        raise _RefusedError(f"{type(node).__name__.lower()} expressions are a later tier")

    # --- functions --------------------------------------------------------------

    def call(self, node, variables):
        if self.iter_table is not None and (
            node.name in _AGGREGATES or node.name in _COLUMN_AGGREGATES
            or node.name in _COERCED_AGGREGATES
            or node.name in _ITERATORS or node.name == "PERCENTILE.INC"
        ):
            raise _RefusedError(
                f"{node.name} inside an iterator's row expression is a nested aggregation, "
                "a later tier"
            )
        if node.name in _ITERATORS:
            if self.row_table is not None:
                raise _RefusedError(
                    f"{node.name} in a calculated column ranges over a whole table, "
                    "which a field expression cannot express"
                )
            return self.iterator(node, variables)
        if node.name in _AGGREGATES:
            if self.row_table is not None:
                raise _RefusedError(
                    f"{node.name} in a calculated column ranges over the whole table, "
                    "which a field expression cannot express"
                )
            return self.aggregate(node)
        if (node.name in _COLUMN_AGGREGATES or node.name in _COERCED_AGGREGATES
                or node.name == "PERCENTILE.INC"):
            if self.row_table is not None:
                raise _RefusedError(
                    f"{node.name} in a calculated column ranges over the whole table, "
                    "which a field expression cannot express"
                )
            if node.name == "PERCENTILE.INC":
                return self.percentile(node, variables)
            if node.name in _COERCED_AGGREGATES:
                return self.coerced_aggregate(node)
            return self.column_aggregate(node)
        if node.name == "CALCULATE":
            return self.calculate(node, variables)
        if node.name == "DIVIDE":
            return self.divide(node, variables)
        if node.name in _LOGIC_FUNCTIONS:
            return getattr(self, _LOGIC_FUNCTIONS[node.name])(node, variables)
        if node.name in _MATH_FUNCTIONS:
            return self.math(node, variables)
        if node.name in _MATH_REFUSED:
            raise _RefusedError(_MATH_REFUSED[node.name])
        if node.name in _TEXT_FUNCTIONS:
            return getattr(self, _TEXT_FUNCTIONS[node.name])(node, variables)
        if node.name in _TEXT_REFUSED:
            raise _RefusedError(_TEXT_REFUSED[node.name])
        if node.name in _DATE_FUNCTIONS:
            return getattr(self, _DATE_FUNCTIONS[node.name])(node, variables)
        if node.name in _INFO_FUNCTIONS:
            return getattr(self, _INFO_FUNCTIONS[node.name])(node, variables)
        if node.name in _INFO_REFUSED:
            raise _RefusedError(_INFO_REFUSED[node.name])
        if node.name in _LONG_TAIL_REFUSED:
            raise _RefusedError(_LONG_TAIL_REFUSED[node.name])
        if node.name in _DATE_REFUSED:
            raise _RefusedError(_DATE_REFUSED[node.name])
        if node.name in _CONTEXT_REFUSED:
            raise _RefusedError(_CONTEXT_REFUSED[node.name])
        if node.name in _SEMANTIC_MISMATCH:
            raise _RefusedError(_SEMANTIC_MISMATCH[node.name])
        raise _RefusedError(refusal_reason(node.name))

    def aggregate(self, node):
        if len(node.args) != 1 or not isinstance(node.args[0], Column):
            raise _RefusedError(
                "only an aggregate over one fully qualified column (Table[Column]) is translated"
            )
        column = node.args[0]
        field, kind = self.resolve_column(column)
        # A count is a number; the other aggregates take the type of their column.
        kind = _NUM if node.name in _COUNTS else kind
        text = self.filtered(_AGGREGATES[node.name].format(field), column.table,
                             node.name)
        return _Sql(text, _ATOM, nullable=True, kind=kind)

    def column_field(self, node, function):
        """Resolve the one ``Table[Column]`` argument of an aggregate to (sql, kind)."""
        column = node.args[0] if node.args else None
        if not isinstance(column, Column):
            raise _RefusedError(
                f"{function} is translated only over one fully qualified column (Table[Column])"
            )
        return self.resolve_column(column)

    def resolve_column(self, column):
        """Resolve a DAX column to a qualified SQL field reference and its kind."""
        resolved = self.resolve(column.table, column.column)
        if resolved is None:
            raise _RefusedError(
                f"column '{column.table}'[{column.column}] does not resolve to exactly one "
                "dataset field"
            )
        dataset, field, datatype = resolved
        return self.field_ref(dataset, field), _column_kind(datatype)

    def column_aggregate(self, node):
        template, accepted, result = _COLUMN_AGGREGATES[node.name]
        if len(node.args) != 1:
            raise _RefusedError(
                f"{node.name} is translated only over one fully qualified column (Table[Column])"
            )
        field, kind = self.column_field(node, node.name)
        if kind not in accepted:
            raise _RefusedError(_aggregate_kind_reason(node.name, kind))
        text = self.filtered(template.format(c=field), node.args[0].table, node.name)
        return _Sql(text, _ATOM, nullable=True, kind=result)

    def coerced_aggregate(self, node):
        """AVERAGEA, MINA or MAXA over one column of numbers or of TRUE / FALSE.

        See ``_COERCED_AGGREGATES``. MINA and MAXA are the plain aggregate, so with no usable
        value they are BLANK (NULL), and the result is nullable, as for ``MIN`` and ``MAX``.
        A FILTER clause stays inside the aggregate (``MIN(x) FILTER (WHERE ...)``).
        """
        if len(node.args) != 1:
            raise _RefusedError(
                f"{node.name} is translated only over one fully qualified column (Table[Column])"
            )
        templates = _COERCED_AGGREGATES[node.name]
        field, kind = self.column_field(node, node.name)
        if kind not in templates:
            raise _RefusedError(_coerced_refusal(node.name, kind))
        text = self.filtered(templates[kind].format(c=field), node.args[0].table, node.name)
        return _Sql(text, _ATOM, nullable=True, kind=_NUM)

    def percentile(self, node, variables):
        """PERCENTILE.INC(column, k) -> PERCENTILE_CONT(k) WITHIN GROUP (ORDER BY column).

        Both interpolate linearly between the values at position k * (n - 1) + 1 (the
        inclusive definition). ``k`` must be a literal between 0 and 1: DAX raises an error
        outside that range. ``k = 0`` is refused (see ``_refuse_percentile_k_zero``).
        """
        if len(node.args) != 2:
            raise _RefusedError("PERCENTILE.INC takes 2 arguments")
        field, kind = self.column_field(node, "PERCENTILE.INC")
        if kind != _NUM:
            raise _RefusedError(_aggregate_kind_reason("PERCENTILE.INC", kind))
        k = node.args[1]
        if not isinstance(k, Number) or not 0 <= float(k.text) <= 1:
            raise _RefusedError(
                "PERCENTILE.INC is translated only with a literal k between 0 and 1 (DAX "
                "raises an error outside that range)"
            )
        _refuse_percentile_k_zero("PERCENTILE.INC", k)
        text = f"PERCENTILE_CONT({k.text}) WITHIN GROUP (ORDER BY {field})"
        return _Sql(self.filtered(text, node.args[0].table, "PERCENTILE.INC"), _ATOM, True)

    def iterator(self, node, variables):
        """SUMX(Table, expression) and the other X-iterators -> the aggregate of the row
        expression, translated in the row context of ``Table``.

        DAX evaluates the expression once per row of the table (in the current filter
        context) and aggregates the results, skipping BLANK; SQL evaluates it per row of the
        dataset and skips NULL. Within the row, the same BLANK rules as everywhere else
        apply (``BLANK * x`` is BLANK, ``BLANK + x`` is ``x``). The expression may read
        only columns of the iterated table, so the aggregate reads exactly one dataset.
        """
        template, accepted = _ITERATORS[node.name]
        expected = 3 if node.name == "PERCENTILEX.INC" else 2
        if len(node.args) != expected:
            raise _RefusedError(f"{node.name} takes {expected} arguments")
        table = node.args[0]
        row_filter = []
        if isinstance(table, Call) and table.name == "FILTER":
            # FILTER(T, condition) keeps the rows of T, in the current filter context, on
            # which the condition holds: the aggregate over exactly those rows.
            row_filter = [self.filter_table(table)]
            table_name = row_filter[0][0]
        elif isinstance(table, (Table, Name)) and not (
            isinstance(table, Name) and table.name.upper() in variables
        ):
            table_name = table.name
        else:
            raise _RefusedError(
                f"{node.name} is translated only over a table named directly or "
                "FILTER(table, condition); another table expression (VALUES, ALL, ...) is "
                "a later tier"
            )
        inner = _Translator(
            self.resolve, None, iter_table=table_name, home_dataset=self.home_dataset
        )
        value = inner.translate(node.args[1], {})
        self.home_fields |= inner.home_fields
        if inner.reads == 0:
            raise _RefusedError(
                f"the row expression of {node.name} reads no column of '{table_name}', so "
                "the aggregate reads no dataset and has no defined grain"
            )
        if value.kind not in accepted:
            raise _RefusedError(
                f"{node.name} of a {value.kind} row expression is not translated"
            )
        if node.name == "PERCENTILEX.INC":
            k = node.args[2]
            if not isinstance(k, Number) or not 0 <= float(k.text) <= 1:
                raise _RefusedError(
                    "PERCENTILEX.INC is translated only with a literal k between 0 and 1 "
                    "(DAX raises an error outside that range)"
                )
            _refuse_percentile_k_zero("PERCENTILEX.INC", k)
            text = f"PERCENTILE_CONT({k.text}) WITHIN GROUP (ORDER BY {value.text})"
        else:
            text = template.format(value.text)
        text = self.filtered(text, table_name, node.name, row_filter)
        result = value.kind if node.name in ("MINX", "MAXX") else _NUM
        return _Sql(text, _ATOM, nullable=True, kind=result)

    def iter_column(self, node):
        """A column read in an iterator's row expression: the value on the current row."""
        if node.table.upper() != self.iter_table.upper():
            raise _RefusedError(
                f"'{node.table}'[{node.column}] is a column of another table than the "
                f"iterated '{self.iter_table}'; reading it needs RELATED, which the Apache "
                "Ossie specification does not define yet"
            )
        field, kind = self.resolve_column(node)
        self.reads += 1
        return _Sql(field, _ATOM, nullable=True, kind=kind)

    def divide(self, node, variables):
        if len(node.args) == 3:
            raise _RefusedError("DIVIDE with an alternate result is a later tier")
        if len(node.args) != 2:
            raise _RefusedError("DIVIDE takes a numerator and a denominator")
        numerator = self.number(node.args[0], variables)
        denominator = self.number(node.args[1], variables)
        text = f"{_wrap(numerator, _MUL)} / NULLIF({denominator.text}, 0)"
        return _Sql(text, _MUL, nullable=True)

    # --- operators --------------------------------------------------------------

    def binary(self, node, variables):
        if node.op == "*":
            left = self.number(node.left, variables)
            right = self.number(node.right, variables)
            text = f"{_wrap(left, _MUL)} * {_wrap(right, _MUL, strict=True)}"
            return _Sql(
                text, _MUL, nullable=left.nullable or right.nullable,
                number=_product_type(left, right),
            )
        if node.op == "/":
            if not _is_nonzero_number(node.right):
                raise _RefusedError(
                    "the / operator returns Infinity or NaN on a zero or BLANK divisor, "
                    "which has no portable form; DIVIDE is translated"
                )
            left = self.number(node.left, variables)
            text = f"{_wrap(left, _MUL)} / {_sql_number(node.right.text)}"
            return _Sql(text, _MUL, nullable=left.nullable)
        if node.op in ("+", "-"):
            return self.additive(node, variables)
        if node.op in _COMPARISONS:
            return self.comparison(node, variables)
        if node.op == "==":
            return self.strict_equality(node, variables)
        if node.op in ("&&", "||"):
            return self.logical(node.op, node.left, node.right, variables)
        if node.op == "&":
            return self.concat("&", (node.left, node.right), variables)
        raise _RefusedError(f"the {node.op} operator is a later tier")

    def additive(self, node, variables):
        left = self.number(node.left, variables)
        right = self.number(node.right, variables)
        # DAX treats a BLANK operand of + or - as 0, unless both are BLANK.
        left_text = _blank_as_zero(left)
        right_text = _blank_as_zero(right, strict=True)
        text = f"{left_text} {node.op} {right_text}"
        if left.nullable and right.nullable:
            guarded = (
                f"CASE WHEN {left.text} IS NULL AND {right.text} IS NULL THEN NULL "
                f"ELSE {text} END"
            )
            return _Sql(guarded, _ATOM, nullable=True, number=_sum_type(left, right))
        return _Sql(text, _ADD, nullable=False, number=_sum_type(left, right))

    def unary(self, node, variables):
        if node.op == "+":
            return self.translate(node.operand, variables)
        if node.op == "-" and isinstance(node.operand, Number):
            return _Sql(
                f"-{_sql_number(node.operand.text)}", _ATOM, nullable=False,
                number=_literal_type(node.operand),
            )
        if node.op == "NOT":
            operand = self.boolean(node.operand, variables)
            return _Sql(f"NOT {_wrap(operand, _NOT)}", _NOT, False, _BOOL)
        raise _RefusedError(f"the unary {node.op} operator on an expression is a later tier")

    # --- logic and conditionals ----------------------------------------------

    def number(self, node, variables):
        """Translate an operand of arithmetic or a comparison, which must be numeric."""
        return _numeric(self.translate(node, variables))

    def boolean(self, node, variables):
        """Translate an operand of AND / OR / NOT, as a boolean that is never BLANK.

        A BLANK boolean reads as FALSE in these operators (see ``_never_blank``), so they
        are translated as plain SQL logic over the non-NULL values.
        """
        fragment = self.translate(node, variables)
        if fragment.kind not in (_BOOL, _BLANK):
            raise _RefusedError("a logical operand must be a comparison or TRUE / FALSE")
        return _never_blank(fragment)

    def condition(self, node, variables):
        """Translate the test of IF, SWITCH(TRUE, ...) or a filter to a SQL condition.

        A boolean test is taken as FALSE when it is BLANK. A numeric test is TRUE when it is
        non-zero; BLANK counts as 0, so it is FALSE.
        """
        fragment = self.translate(node, variables)
        if fragment.kind == _BOOL:
            return _never_blank(fragment)
        if fragment.kind in (_NUM, _BLANK):
            return _Sql(f"{_blank_as_zero(fragment)} <> 0", _CMP, False, _BOOL)
        raise _RefusedError(f"a {fragment.kind} value is not a condition")

    def comparison(self, node, variables):
        if node.op in ("=", "<>") and (isinstance(node.left, String)
                                        or isinstance(node.right, String)):
            return self.text_equality(node, variables)
        left = self.translate(node.left, variables)
        right = self.translate(node.right, variables)
        if left.kind == _BOOL or right.kind == _BOOL:
            return self.boolean_comparison(node.op, left, right)
        # DAX compares a BLANK number as 0 (BLANK = 0 is TRUE); SQL would give NULL.
        left, right = _numeric(left), _numeric(right)
        text = f"{_blank_as_zero(left)} {_COMPARISONS[node.op]} {_blank_as_zero(right)}"
        return _Sql(text, _CMP, False, _BOOL)

    def boolean_comparison(self, op, left, right):
        """``=`` and ``<>`` between a boolean and TRUE, FALSE, BLANK() or another boolean.

        Checked in Power BI (18 December 2026): a BLANK boolean compares as FALSE, so each
        operand is taken through ``_never_blank`` and the comparison is plain SQL. Ordering
        booleans and comparing one with a number are not in the verified set, so they stay
        refused.
        """
        if op not in ("=", "<>"):
            raise _RefusedError(
                f"the {op} comparison of a boolean is not translated (only = and <> are "
                "verified in Power BI)"
            )
        for fragment in (left, right):
            if fragment.kind not in (_BOOL, _BLANK):
                raise _RefusedError(
                    f"comparing a boolean with a {fragment.kind} value is not translated "
                    "(only TRUE, FALSE, BLANK() and booleans are verified)"
                )
        operands = [
            _wrap(_never_blank(fragment), _CMP, strict=True) for fragment in (left, right)
        ]
        return _Sql(f"{operands[0]} {_COMPARISONS[op]} {operands[1]}", _CMP, False, _BOOL)

    def text_equality(self, node, variables):
        """``text = "literal"`` and ``<>``: DAX compares text without regard to case, and a
        BLANK as the empty string ("" = BLANK() is TRUE). The spec's ILIKE is the
        case-insensitive match, so ``COALESCE(text, '') ILIKE 'literal'`` is the same test.
        A literal holding an ILIKE wildcard (``%``, ``_``) or a backslash is refused rather
        than escaped, since the spec defines no escape character.
        """
        literal, other = (node.left, node.right) if isinstance(node.left, String) else (
            node.right, node.left)
        if isinstance(other, String):
            raise _RefusedError("a comparison of two text literals is a later tier")
        if any(c in literal.value for c in "%_\\"):
            raise _RefusedError(
                "a text comparison with %, _ or a backslash in the literal is not translated: "
                "ILIKE treats them as wildcards and the spec defines no escape character"
            )
        value = self.translate(other, variables)
        if value.kind not in (_TEXT, _BLANK):
            raise _RefusedError(f"comparing a {value.kind} value with text is not translated")
        pattern = "'" + literal.value.replace("'", "''") + "'"
        test = f"COALESCE({value.text}, '') ILIKE {pattern}"
        if node.op == "<>":
            return _Sql(f"NOT ({test})", _NOT, False, _BOOL)
        return _Sql(test, _CMP, False, _BOOL)

    def strict_equality(self, node, variables):
        # == does not coerce BLANK: BLANK == 0 is FALSE, BLANK == BLANK is TRUE.
        left = self.number(node.left, variables)
        right = self.number(node.right, variables)
        text = f"{_wrap(left, _ADD)} IS NOT DISTINCT FROM {_wrap(right, _ADD)}"
        return _Sql(text, _CMP, False, _BOOL)

    def logical(self, op, left_node, right_node, variables):
        left = self.boolean(left_node, variables)
        right = self.boolean(right_node, variables)
        sql_op, precedence = ("AND", _AND) if op in ("&&", "AND") else ("OR", _OR)
        text = f"{_wrap(left, precedence)} {sql_op} {_wrap(right, precedence, strict=True)}"
        return _Sql(text, precedence, False, _BOOL)

    def and_or(self, node, variables):
        if len(node.args) != 2:
            raise _RefusedError(f"{node.name} takes exactly two arguments")
        return self.logical(node.name, node.args[0], node.args[1], variables)

    def not_(self, node, variables):
        if len(node.args) != 1:
            raise _RefusedError("NOT takes exactly one argument")
        operand = self.boolean(node.args[0], variables)
        return _Sql(f"NOT {_wrap(operand, _NOT)}", _NOT, False, _BOOL)

    def true_false(self, node, variables):
        if node.args:
            raise _RefusedError(f"{node.name}() takes no arguments")
        return _Sql(node.name, _ATOM, False, _BOOL)

    def blank(self, node, variables):
        if node.args:
            raise _RefusedError("BLANK() takes no arguments")
        return _Sql("NULL", _ATOM, True, _BLANK)

    def isblank(self, node, variables):
        if len(node.args) != 1:
            raise _RefusedError("ISBLANK takes exactly one argument")
        value = self.translate(node.args[0], variables)
        if value.kind == _BOOL:
            raise _RefusedError("ISBLANK of a boolean is a later tier")
        return _Sql(f"{_wrap(value, _ADD)} IS NULL", _CMP, False, _BOOL)

    # --- information functions ----------------------------------------------------

    def _info_argument(self, node, variables):
        if len(node.args) != 1:
            raise _RefusedError(f"{node.name} takes exactly one argument")
        return self.translate(node.args[0], variables)

    def _info_refusal(self, node, kind):
        if kind == _UNTYPED:
            return _RefusedError(
                f"{node.name} over a column whose type the model does not give is not "
                "translated (its answer for that value cannot be checked)"
            )
        return _RefusedError(
            f"{node.name} of a {kind} value is not translated (DAX's answer for it is not "
            "documented)"
        )

    def parity(self, node, variables):
        """ISEVEN and ISODD: the parity of TRUNC(x, 0), as DAX truncates a non-integer first.

        The result is TRUE or FALSE for every number, so no BLANK is produced; the argument
        is refused if it may be BLANK, because DAX's answer for BLANK is not documented.
        Whether MOD is negative for a negative dividend does not matter: only zero is tested.
        """
        if len(node.args) != 1:
            raise _RefusedError(f"{node.name} takes exactly one argument")
        value = self.number(node.args[0], variables)
        if value.nullable:
            raise _RefusedError(
                f"{node.name} of a value that may be BLANK: its BLANK behaviour is not "
                "documented (wrap the argument in COALESCE(x, 0) to translate it)"
            )
        test = "= 0" if node.name == "ISEVEN" else "<> 0"
        return _Sql(f"MOD(TRUNC({value.text}, 0), 2) {test}", _CMP, False, _BOOL)

    def _folded(self, before, text):
        """The constant a type test folds to. Its argument's column drops out of the SQL,
        so the reads the argument made are undone: an iterator whose row expression then
        reads no column is refused, as SUMX('Sales', 1) is."""
        self.reads = before
        return _Sql(text, _ATOM, False, _BOOL)

    def is_number(self, node, variables):
        """ISNUMBER / ISNUMERIC: TRUE for a number, FALSE otherwise (the DAX reference's
        wording, which covers BLANK), so a nullable number is TRUE when it is not BLANK."""
        before = self.reads
        value = self._info_argument(node, variables)
        if value.kind == _NUM:
            if value.nullable:
                return _Sql(f"{_wrap(value, _ADD)} IS NOT NULL", _CMP, False, _BOOL)
            return self._folded(before, "TRUE")
        if value.kind in (_TEXT, _BOOL, _BLANK):
            return self._folded(before, "FALSE")
        raise self._info_refusal(node, value.kind)

    def is_text(self, node, variables):
        """ISTEXT / ISSTRING: TRUE for text, including the empty string, and FALSE for BLANK
        (the DAX reference's example says so explicitly)."""
        before = self.reads
        value = self._info_argument(node, variables)
        if value.kind == _TEXT:
            if value.nullable:
                return _Sql(f"{_wrap(value, _ADD)} IS NOT NULL", _CMP, False, _BOOL)
            return self._folded(before, "TRUE")
        if value.kind in (_NUM, _BOOL, _DATE, _DATETIME, _TIME, _DATETIME_TZ, _BLANK):
            return self._folded(before, "FALSE")
        raise self._info_refusal(node, value.kind)

    def is_nontext(self, node, variables):
        """ISNONTEXT: TRUE for anything that is not text, BLANK included, and FALSE for text
        (the DAX reference: "blank cells are not text"; an empty string is text)."""
        before = self.reads
        value = self._info_argument(node, variables)
        if value.kind == _TEXT:
            if value.nullable:
                return _Sql(f"{_wrap(value, _ADD)} IS NULL", _CMP, False, _BOOL)
            return self._folded(before, "FALSE")
        if value.kind in (_NUM, _BOOL, _DATE, _DATETIME, _TIME, _DATETIME_TZ, _BLANK):
            return self._folded(before, "TRUE")
        raise self._info_refusal(node, value.kind)

    def is_logical(self, node, variables):
        """ISLOGICAL / ISBOOLEAN: TRUE for TRUE or FALSE, and FALSE for any other value,
        BLANK included (the DAX reference's wording)."""
        before = self.reads
        value = self._info_argument(node, variables)
        if value.kind == _BOOL:
            if value.nullable:
                return _Sql(f"{_wrap(value, _ADD)} IS NOT NULL", _CMP, False, _BOOL)
            return self._folded(before, "TRUE")
        if value.kind in (_NUM, _TEXT, _DATE, _DATETIME, _TIME, _DATETIME_TZ, _BLANK):
            return self._folded(before, "FALSE")
        raise self._info_refusal(node, value.kind)

    def coalesce(self, node, variables):
        if len(node.args) < 2:
            raise _RefusedError("COALESCE takes at least two arguments")
        values = [self.translate(arg, variables) for arg in node.args]
        kind = _common_kind(values)
        text = "COALESCE(" + ", ".join(v.text for v in values) + ")"
        return _Sql(text, _ATOM, all(v.nullable for v in values), kind, _common_number(values))

    def if_(self, node, variables):
        if len(node.args) not in (2, 3):
            raise _RefusedError("IF takes a test, a value if true and an optional value if false")
        test = self.condition(node.args[0], variables)
        branches = [self.translate(arg, variables) for arg in node.args[1:]]
        kind = _common_kind(branches)
        # Without a value if false, DAX returns BLANK; CASE without ELSE returns NULL.
        otherwise = f" ELSE {branches[1].text}" if len(branches) == 2 else ""
        text = f"CASE WHEN {test.text} THEN {branches[0].text}{otherwise} END"
        nullable = len(branches) == 1 or any(b.nullable for b in branches)
        return _Sql(text, _ATOM, nullable, kind, _common_number(branches))

    def switch(self, node, variables):
        if not node.args or not _is_true(node.args[0]):
            raise _RefusedError(
                "SWITCH matching a value is a later tier (its BLANK matching is not "
                "documented); SWITCH(TRUE, ...) is translated"
            )
        rest = list(node.args[1:])
        if len(rest) < 2:
            raise _RefusedError("SWITCH(TRUE, ...) needs at least one condition and result")
        otherwise = rest.pop() if len(rest) % 2 == 1 else None
        whens, results = [], []
        for test_node, result_node in zip(rest[0::2], rest[1::2], strict=True):
            test = self.condition(test_node, variables)
            result = self.translate(result_node, variables)
            whens.append(f"WHEN {test.text} THEN {result.text}")
            results.append(result)
        if otherwise is not None:
            results.append(self.translate(otherwise, variables))
        kind = _common_kind(results)
        tail = f" ELSE {results[-1].text}" if otherwise is not None else ""
        text = "CASE " + " ".join(whens) + tail + " END"
        nullable = otherwise is None or any(r.nullable for r in results)
        return _Sql(text, _ATOM, nullable, kind, _common_number(results))

    # --- math ------------------------------------------------------------------

    def math(self, node, variables):
        """Translate a math function whose arguments can never be BLANK, or whose BLANK case
        is known.

        Microsoft does not document what the math functions return for a BLANK argument,
        so a translation for a possibly-BLANK argument would be a guess. With a never-BLANK
        argument (a literal, COALESCE(..., 0), a variable holding one) the result is plain
        math and the translation is exact. Two functions are checked in Power BI for a BLANK
        argument: _BLANK_AS_ZERO reads BLANK as 0, so the argument is wrapped in
        COALESCE(x, 0); _BLANK_IN_BLANK_OUT gives BLANK, which the formula does by itself, so
        the argument is kept and the result is nullable.
        """
        arities, render = _MATH_FUNCTIONS[node.name]
        if len(node.args) not in arities:
            raise _RefusedError(f"{node.name} takes {_arity_text(arities)} argument(s)")
        if node.name == "ROUND":
            # The spec defines d as a number of decimal places. DAX also accepts a
            # negative d (rounding left of the decimal point), which the spec does not.
            digits = node.args[1]
            if not (isinstance(digits, Number) and _INTEGER.fullmatch(digits.text)):
                raise _RefusedError(
                    "ROUND is translated only with an integer literal number of decimal "
                    "places of at least 0: the spec defines ROUND(x, d) for d decimal places"
                )
        if node.name == "ISO.CEILING" and len(node.args) == 2:
            # A significance of 1 rounds up to a whole number, as the default does.
            significance = node.args[1]
            if not (isinstance(significance, Number) and float(significance.text) == 1):
                raise _RefusedError(
                    "ISO.CEILING with a significance other than 1 is not translated: "
                    "rounding to a multiple divides and multiplies, which is not exact in "
                    "floating point (with no significance, or 1, it rounds up to a whole "
                    "number, which is)"
                )
        if node.name == "ROUNDUP":
            # The places must be a literal from 0 to _ROUNDUP_MAX_DIGITS: a negative d rounds
            # left of the decimal point (refused, as for ROUND), and a fixed decimal has four
            # places, so no larger scale is needed (see _roundup).
            digits = node.args[1]
            if not (isinstance(digits, Number) and _INTEGER.fullmatch(digits.text)
                    and int(digits.text) <= _ROUNDUP_MAX_DIGITS):
                raise _RefusedError(
                    "ROUNDUP is translated only with an integer literal number of decimal "
                    f"places from 0 to {_ROUNDUP_MAX_DIGITS} (a fixed decimal has four)"
                )
        if node.name in ("MOD", "QUOTIENT") and not _is_nonzero_literal(node.args[1]):
            # DAX raises an error for a zero divisor; SQL engines return NULL (or raise), so
            # the divisor must be a nonzero literal, signed or not (_is_nonzero_literal).
            raise _RefusedError(
                f"{node.name} with a divisor that may be zero: DAX raises an error for a zero "
                "divisor, where SQL engines return NULL or raise an error (translated for a "
                "nonzero literal divisor, signed or not)"
            )
        args = [self.number(arg, variables) for arg in node.args]
        texts = [arg.text for arg in args]
        nullable = any(arg.nullable for arg in args)
        if nullable and node.name in _BLANK_AS_ZERO:
            texts = [f"COALESCE({arg.text}, 0)" if arg.nullable else arg.text for arg in args]
            nullable = False
        elif nullable and node.name not in _BLANK_IN_BLANK_OUT:
            raise _RefusedError(
                f"{node.name} of a value that may be BLANK: its BLANK behaviour is not "
                "documented (wrap the argument in COALESCE(x, 0) to translate it)"
            )
        if node.name == "ROUNDUP" and args[0].number != _FIXED:
            raise _RefusedError(
                "ROUNDUP is translated only for a fixed decimal (a decimal column, or an "
                "expression typed as one): the reference does not settle how a double is "
                "rounded (x * 100 in binary floating point gives 110.00000000000001 for 1.1)"
            )
        domain = _domain_refusal(node, variables)
        if domain is not None:
            raise _RefusedError(domain)
        text, precedence = render(texts, args)
        return _Sql(text, precedence, nullable)

    # --- text -------------------------------------------------------------------

    def text(self, node, variables, function):
        """Translate a text argument, which must be text and can never be BLANK."""
        fragment = self.translate(node, variables)
        if fragment.kind != _TEXT:
            raise _RefusedError(
                f"{function} of a {fragment.kind} value is a later tier (DAX converts it "
                "to text first)"
            )
        if fragment.nullable:
            raise _RefusedError(
                f"{function} of a value that may be BLANK: its BLANK behaviour is not "
                'documented (wrap the argument in COALESCE(x, "") to translate it)'
            )
        return fragment

    def left_right(self, node, variables):
        if len(node.args) not in (1, 2):
            raise _RefusedError(f"{node.name} takes 1 or 2 arguments")
        value = self.text(node.args[0], variables, node.name)
        count = _count(node.args[1], node.name, 0) if len(node.args) == 2 else "1"
        return _Sql(f"{node.name}({value.text}, {count})", _ATOM, False, _TEXT)

    def mid(self, node, variables):
        if len(node.args) != 3:
            raise _RefusedError("MID takes 3 arguments")
        value = self.text(node.args[0], variables, "MID")
        start = _count(node.args[1], "MID", 1)
        count = _count(node.args[2], "MID", 0)
        return _Sql(f"SUBSTRING({value.text}, {start}, {count})", _ATOM, False, _TEXT)

    def length(self, node, variables):
        if len(node.args) != 1:
            raise _RefusedError("LEN takes 1 argument")
        value = self.text(node.args[0], variables, "LEN")
        return _Sql(f"LENGTH({value.text})", _ATOM, False, _NUM, _WHOLE)

    def letter_case(self, node, variables):
        if len(node.args) != 1:
            raise _RefusedError(f"{node.name} takes 1 argument")
        value = self.text(node.args[0], variables, node.name)
        return _Sql(f"{node.name}({value.text})", _ATOM, False, _TEXT)

    def concatenate(self, node, variables):
        if len(node.args) != 2:
            raise _RefusedError("CONCATENATE takes 2 arguments")
        return self.concat("CONCATENATE", node.args, variables)

    def concat(self, function, nodes, variables):
        """``&`` and CONCATENATE take text operands, BLANK ones included; numbers and dates
        are refused (see _concatenation)."""
        operands = []
        for arg in nodes:
            fragment = self.translate(arg, variables)
            if fragment.kind not in (_TEXT, _BLANK):
                raise _RefusedError(
                    f"{function} of a {fragment.kind} value is a later tier (DAX converts it "
                    "to text first)"
                )
            operands.append(fragment)
        return _concatenation(operands)

    # --- dates ------------------------------------------------------------------

    def date_value(self, node, variables, function, kinds=_DATE_KINDS):
        """Translate a date argument, which must be of one of ``kinds`` and never BLANK.

        DAX reads a BLANK date as 30 December 1899 (``YEAR(BLANK())`` is 1899) where SQL
        functions give NULL, so a date that may be BLANK is refused; COALESCE with a DATE
        literal, or a column declared not nullable, makes it translatable.
        """
        fragment = self.translate(node, variables)
        if fragment.kind not in kinds:
            wanted = " or ".join(sorted(kinds))
            raise _RefusedError(f"{function} of a {fragment.kind} value is not translated "
                                f"(it needs a {wanted} value)")
        if fragment.nullable:
            raise _RefusedError(
                f"{function} of a date that may be BLANK: DAX reads BLANK as 30 December "
                "1899 where SQL gives NULL (wrap it in COALESCE(x, DATE(...)) to translate it)"
            )
        return fragment

    def date_part(self, node, variables):
        """YEAR, QUARTER, MONTH, DAY of a date; HOUR, MINUTE, SECOND of a datetime."""
        if len(node.args) != 1:
            raise _RefusedError(f"{node.name} takes 1 argument")
        if node.name in ("HOUR", "MINUTE", "SECOND"):
            # On a date-only value DAX gives 0; the spec's HOUR takes a timestamp, and
            # engines differ on a DATE argument.
            value = self.date_value(node.args[0], variables, node.name, frozenset({_DATETIME}))
        else:
            value = self.date_value(node.args[0], variables, node.name)
        return _Sql(f"{node.name}({value.text})", _ATOM, False, _NUM, _WHOLE)

    def date_literal(self, node, variables):
        """DATE(year, month, day) with integer literals -> a DATE typed literal."""
        if len(node.args) != 3:
            raise _RefusedError("DATE takes 3 arguments")
        if not all(isinstance(a, Number) and _INTEGER.fullmatch(a.text) for a in node.args):
            raise _RefusedError(
                "DATE is translated only with integer literals: the spec builds a date from "
                "a literal or an ISO string, not from parts"
            )
        year, month, day = (int(a.text) for a in node.args)
        try:
            value = datetime.date(year, month, day)
        except ValueError:
            value = None
        if value is None or year < 1900:
            # DAX adds 1900 to a year below 1900 and rolls an out-of-range month or day
            # over into the next one; written as a valid date it translates.
            raise _RefusedError(
                "DATE is translated only for a valid date from year 1900 on (DAX shifts "
                "earlier years and rolls out-of-range months and days over)"
            )
        return _Sql(f"DATE '{value.isoformat()}'", _ATOM, False, _DATE)

    def datediff(self, node, variables):
        """DATEDIFF(date1, date2, interval) -> DATEDIFF(part, date1, date2).

        DAX counts the interval boundaries crossed going from ``date1`` to ``date2``,
        negative when ``date1`` is the later one. The spec's ``DATEDIFF(part, start, end)``
        counts the boundaries of ``part`` crossed the same way (apache/ossie#816), so the
        arguments map one to one. Both values must be of the same kind: engines convert a
        date next to a datetime differently. Hours, minutes and seconds are counted only
        between datetimes, as ``HOUR`` is translated only for a datetime.
        """
        if len(node.args) != 3:
            raise _RefusedError("DATEDIFF takes 3 arguments")
        interval = node.args[2]
        if not isinstance(interval, Name) or interval.name.upper() in variables:
            raise _RefusedError(
                "DATEDIFF is translated only with an interval keyword (DAY, MONTH, ...)"
            )
        key = interval.name.upper()
        if key == "WEEK":
            raise _RefusedError(
                "DATEDIFF with WEEK is not translated: the spec's weeks start on Monday "
                "(DATE_TRUNC('week')), and DAX does not document the week start of DATEDIFF"
            )
        part = _DATEDIFF_PARTS.get(key)
        if part is None:
            raise _RefusedError(
                f"DATEDIFF interval {interval.name} is not one of SECOND, MINUTE, HOUR, DAY, "
                "MONTH, QUARTER, YEAR"
            )
        kinds = frozenset({_DATETIME}) if part in _TIME_OF_DAY_PARTS else _DATE_KINDS
        start = self.date_value(node.args[0], variables, "DATEDIFF", kinds)
        end = self.date_value(node.args[1], variables, "DATEDIFF", kinds)
        if start.kind != end.kind:
            raise _RefusedError(
                f"DATEDIFF of a {start.kind} and a {end.kind} value is not translated "
                "(engines convert a date next to a datetime differently)"
            )
        return _Sql(f"DATEDIFF({part}, {start.text}, {end.text})", _ATOM, False, _NUM, _WHOLE)

    def edate(self, node, variables):
        """EDATE(date, months) -> DATEADD(month, months, date) for a date-only value."""
        if len(node.args) != 2:
            raise _RefusedError("EDATE takes 2 arguments")
        # Whether DAX keeps the time of day of a datetime is not documented, so only a
        # date-only value is shifted.
        value = self.date_value(node.args[0], variables, "EDATE", frozenset({_DATE}))
        months = _integer_literal(node.args[1], "EDATE")
        return _Sql(f"DATEADD(month, {months}, {value.text})", _ATOM, False, _DATE)

    def eomonth(self, node, variables):
        """EOMONTH(date, months): the last day of the month ``months`` after ``date``.

        Emitted as the day before the first day of the month after that one. Truncating
        to the first of the month before adding months means no day ever overflows a
        shorter month, so the result does not depend on how an engine clamps month-ends.
        The CAST fixes the type: DATE_TRUNC returns a timestamp on some engines.
        """
        if len(node.args) != 2:
            raise _RefusedError("EOMONTH takes 2 arguments")
        value = self.date_value(node.args[0], variables, "EOMONTH")
        months = _integer_literal(node.args[1], "EOMONTH") + 1
        text = (f"CAST(DATEADD(day, -1, DATEADD(month, {months}, "
                f"DATE_TRUNC('month', {value.text}))) AS DATE)")
        return _Sql(text, _ATOM, False, _DATE)

    def weekday(self, node, variables):
        """WEEKDAY(date, return_type) from the spec's ISO day number, DAYOFWEEK.

        DAYOFWEEK is Monday 1 .. Sunday 7 (apache/ossie#848). DAX return type 2 is the same
        numbering; type 3 (Monday 0) is that minus 1; type 1 (Sunday 1 .. Saturday 7) is
        MOD(ISO, 7) + 1: Sunday's ISO 7 gives 0 + 1, Saturday's 6 gives 6 + 1. MOD is only
        taken over these positive values, so the sign convention of MOD does not matter.
        """
        if len(node.args) not in (1, 2):
            raise _RefusedError("WEEKDAY takes 1 or 2 arguments")
        return_type = 1
        if len(node.args) == 2:
            arg = node.args[1]
            if not (isinstance(arg, Number) and _INTEGER.fullmatch(arg.text)):
                raise _RefusedError(
                    "WEEKDAY is translated only with a literal return_type (1, 2 or 3)"
                )
            return_type = int(arg.text)
        if return_type not in (1, 2, 3):
            raise _RefusedError(
                f"WEEKDAY return_type {return_type} is not translated: only 1, 2 and 3 are, "
                "and the 11 to 17 numbering is a later tier"
            )
        value = self.date_value(node.args[0], variables, "WEEKDAY")
        iso_day = f"EXTRACT(DAYOFWEEK FROM {value.text})"
        # Every return type is a whole number: EXTRACT and MOD of integers are integers.
        if return_type == 2:
            return _Sql(iso_day, _ATOM, False, _NUM, _WHOLE)
        if return_type == 3:
            return _Sql(f"{iso_day} - 1", _ADD, False, _NUM, _WHOLE)
        return _Sql(f"MOD({iso_day}, 7) + 1", _ADD, False, _NUM, _WHOLE)

    # --- row context ------------------------------------------------------------

    def row_column(self, name):
        entry = self.row_columns.get(name.upper())
        if entry is None:
            raise _RefusedError(
                f"[{name}] is not a column of '{self.row_table}' (a measure in a calculated "
                "column is evaluated with context transition, which a field expression "
                "cannot express)"
            )
        column_name, column = entry
        if column.dax is not None:
            return self.calculated_column(column_name, column)
        if column.kind is None:
            raise _RefusedError(
                f"column [{column_name}] has a type that is a later tier for calculated "
                "columns"
            )
        if not column.source or "\x00" in column.source:
            raise _RefusedError(
                f"column [{column_name}] reads a source column whose name SQL text cannot "
                "carry (an empty name or a NUL character)"
            )
        # The name is quoted by sql_identifier where it needs quotes, as a measure's field
        # is. Reserved words are quoted too: `Null` is the NULL literal, `Current_Date` is
        # today's date, and `select` is a syntax error.
        return _Sql(
            sql_identifier(column.source), _ATOM, column.nullable, column.kind, column.number
        )

    def calculated_column(self, name, column):
        key = ("column", name.upper())
        if key in self.expanding:
            raise _RefusedError(f"calculated column [{name}] references itself")
        self.expanding.append(key)
        try:
            tree = parse_dax(column.dax)
        except DaxParseError as error:
            self.expanding.pop()
            raise _RefusedError(
                f"referenced column [{name}] could not be parsed ({error})"
            ) from None
        try:
            fragment = self.translate(tree, {})
            _check_declared_kind(f"column [{name}]", column.kind, fragment, column.number)
            if column.kind == _NUM and fragment.kind == _NUM:
                # The column holds its value as its declared type: a whole number in a
                # ``double`` column is no longer one, and one in a ``decimal`` column is
                # a fixed decimal.
                fragment = replace(fragment, number=column.number)
            return fragment
        except _RefusedError as refusal:
            if str(refusal).startswith("referenced column ["):
                raise
            raise _RefusedError(
                f"referenced column [{name}] is not translated: {refusal}"
            ) from None
        finally:
            self.expanding.pop()

    # --- composition ------------------------------------------------------------

    def measure_reference(self, name):
        key = name.upper()
        if key not in self.measures:
            raise _RefusedError(
                f"[{name}] is not a measure of this model (an unqualified column is not "
                "translated)"
            )
        if key in self.expanding:
            raise _RefusedError(f"measure [{name}] references itself")
        self.expanding.append(key)
        try:
            tree = parse_dax(self.measures[key])
        except DaxParseError as error:
            self.expanding.pop()
            raise _RefusedError(
                f"referenced measure [{name}] could not be parsed ({error})"
            ) from None
        try:
            return self.translate(tree, {})
        except _RefusedError as refusal:
            if str(refusal).startswith("referenced measure ["):
                # Already names the measure where it failed; wrapping it again at every
                # level would grow the diagnostic with the length of the chain.
                raise
            raise _RefusedError(
                f"referenced measure [{name}] is not translated: {refusal}"
            ) from None
        finally:
            self.expanding.pop()

    def var_block(self, node, variables):
        scope = dict(variables)
        for name, value in node.bindings:
            # A variable is evaluated where it is defined: inside a CALCULATE it sees that
            # CALCULATE's filters, and a CALCULATE that later reads it does not filter it.
            scope[name.upper()] = (value, dict(scope), list(self.filters))
        return self.translate(node.body, scope)

    def variable(self, name, variables):
        binding = variables.get(name.upper())
        if binding is None:
            raise _RefusedError(f"'{name}' is not a variable defined in this measure")
        value, scope, filters = binding
        saved, self.filters = self.filters, filters
        try:
            return self.translate(value, scope)
        finally:
            self.filters = saved

    # --- filtered aggregates: CALCULATE, FILTER, KEEPFILTERS ------------------

    def calculate(self, node, variables):
        """CALCULATE(expression, filter, ...) for filters that only narrow the context.

        KEEPFILTERS(condition) and FILTER(table, condition) intersect with the filter the
        metric is evaluated in, so every aggregate in the expression becomes the same
        aggregate over the rows that also satisfy the condition: ``aggregate(...) FILTER
        (WHERE condition)``. A plain filter argument (``'Sales'[Region] = "EU"``) instead
        replaces the outer filter on its columns, and ALL / REMOVEFILTERS remove filters;
        neither has a per-row form, so both are refused. In a row context CALCULATE also
        performs context transition, which a metric expression cannot express.
        """
        if self.iter_table is not None or self.row_table is not None:
            raise _RefusedError(
                "CALCULATE in a row context performs context transition, which a metric "
                "expression cannot express"
            )
        if not node.args:
            raise _RefusedError("CALCULATE takes an expression to evaluate")
        added = [self.filter_argument(arg) for arg in node.args[1:]]
        saved = self.filters
        self.filters = saved + added
        try:
            return self.translate(node.args[0], variables)
        except _RefusedError as refusal:
            if "CALCULATE" in str(refusal) or str(refusal).startswith("referenced measure ["):
                raise
            raise _RefusedError(
                f"the expression in CALCULATE is not translated: {refusal}"
            ) from None
        finally:
            self.filters = saved

    def filter_argument(self, arg):
        """One filter argument of CALCULATE, as a (table, condition) pair."""
        if isinstance(arg, Call) and arg.name == "KEEPFILTERS":
            if len(arg.args) != 1:
                raise _RefusedError("KEEPFILTERS takes one filter")
            inner = arg.args[0]
            if isinstance(inner, Call) and inner.name == "FILTER":
                return self.filter_table(inner)
            return self.filter_condition(_single_table(inner, "KEEPFILTERS"), inner, "KEEPFILTERS")
        if isinstance(arg, Call) and arg.name == "FILTER":
            return self.filter_table(arg)
        if isinstance(arg, Call) and arg.name in _FILTER_REMOVERS:
            raise _RefusedError(
                f"{arg.name} in CALCULATE removes filters from the context, which a metric "
                "expression cannot express"
            )
        if _columns(arg):
            raise _RefusedError(
                "a plain CALCULATE filter replaces the outer filter on its columns, which a "
                "per-row condition cannot express; KEEPFILTERS(...) keeps the outer filter "
                "and is translated"
            )
        raise _RefusedError(
            "this CALCULATE filter argument reads no column; only a condition on one table's "
            "columns, given as FILTER(table, condition) or KEEPFILTERS(condition), is translated"
        )

    def filter_table(self, call):
        """FILTER(table, condition) over a table named directly, as (table, condition)."""
        if len(call.args) != 2:
            raise _RefusedError("FILTER takes a table and a condition")
        table = call.args[0]
        if not isinstance(table, (Table, Name)):
            raise _RefusedError(
                "FILTER is translated only over a table named directly; a table expression "
                "(ALL, VALUES, ...) is a later tier"
            )
        return self.filter_condition(table.name, call.args[1], "FILTER")

    def filter_condition(self, table, node, function):
        """A row condition on ``table``'s own columns, translated in its row context."""
        # The condition is translated in the same dataset as the measure, so in a
        # dataset-scoped metric its columns are written by single-part name too. Its
        # columns are not fields the measure reads: a filter only restricts an aggregate,
        # which reads its own columns, so they stay out of ``home_fields``.
        inner = _Translator(
            self.resolve, None, iter_table=table, home_dataset=self.home_dataset
        )
        condition = inner.condition(node, {})
        if inner.reads == 0:
            raise _RefusedError(f"the {function} condition reads no column of '{table}'")
        return table, condition

    def filtered(self, text, table, function, extra=()):
        """``text`` (one aggregate over ``table``) restricted by the active filters."""
        filters = list(self.filters) + list(extra)
        if not filters:
            return text
        for filter_table, _ in filters:
            if filter_table.upper() != table.upper():
                raise _RefusedError(
                    f"the filter is on '{filter_table}' but {function} reads '{table}': "
                    "applying it would follow relationships between tables, a later tier"
                )
        if function in _FILTER_COUNTS:
            raise _RefusedError(
                f"{function} under a filter is not translated: where no row matches, SQL "
                "counts 0 while DAX returns BLANK"
            )
        where = " AND ".join(_wrap(condition, _AND) for _, condition in filters)
        # The result is marked as an atom by its callers, so it is parenthesised as a whole.
        return f"({text} FILTER (WHERE {where}))"


#: DAX logic functions and the translator method for each.
_LOGIC_FUNCTIONS = {
    "IF": "if_",
    "IF.EAGER": "if_",  # same result as IF; only the evaluation order differs
    "SWITCH": "switch",
    "COALESCE": "coalesce",
    "BLANK": "blank",
    "ISBLANK": "isblank",
    "TRUE": "true_false",
    "FALSE": "true_false",
    "AND": "and_or",
    "OR": "and_or",
    "NOT": "not_",
}


def _call(name):
    """Render a same-named SQL function call."""
    return lambda texts, args: (f"{name}({', '.join(texts)})", _ATOM)


def _mod(texts, args):
    # DAX MOD takes the sign of the divisor and is documented as n - d * INT(n / d);
    # SQL MOD / % takes the sign of the dividend, so the identity is emitted instead.
    # The division is forced to be true division (an engine may truncate n / d for
    # integers, which would change the result).
    n, d = texts
    divisor = _wrap(args[1], _MUL, strict=True)
    return f"{_wrap(args[0], _ADD)} - {divisor} * FLOOR(CAST({n} AS DOUBLE) / {divisor})", _ADD


def _trunc(texts, args):
    digits = texts[1] if len(texts) == 2 else "0"
    return f"TRUNC({texts[0]}, {digits})", _ATOM


def _round(texts, args):
    # DAX ROUND breaks ties half away from zero, and so does the spec's ROUND(x, d)
    # (expression_language.md, Numeric Semantics), so the call is the same.
    return f"ROUND({texts[0]}, {texts[1]})", _ATOM


#: The most decimal places ROUNDUP translates: a fixed decimal has four.
_ROUNDUP_MAX_DIGITS = 4


def _roundup(texts, args):
    # DAX ROUNDUP rounds away from zero. For a fixed decimal x the scaled value x * 10 ** d is
    # exact, so CEIL of it is exact: a positive x rounds up by CEIL, and a negative one by the
    # mirror image, -CEIL(0 - x * 10 ** d). The sign is a CASE, not SIGN, whose result type
    # the spec does not fix. The scaled value is brought back by multiplying with 10 ** -d as
    # a DECIMAL literal, not by dividing with 10 ** d: DuckDB divides a DECIMAL by an integer
    # in DOUBLE, which loses digits above 2^53. The factor is cast, so the product does not
    # depend on how an engine types a bare decimal literal. The operand is cast to
    # DECIMAL(38, 4) before it is scaled: DECIMAL(18, 4) times 10000 overflows in DuckDB for
    # 10000000000.0001. A fixed decimal has 19 digits, so 38 holds every scaled value. Inside
    # the cast the operand needs no parentheses; a d of 0 is not scaled.
    digits = int(texts[1])
    condition = _wrap(args[0], _CMP)
    if digits == 0:
        negated = _wrap(args[0], _ADD, strict=True)
        return (f"CASE WHEN {condition} < 0 THEN -CEIL(0 - {negated}) "
                f"ELSE CEIL({texts[0]}) END", _ATOM)
    scale = 10**digits
    wide = f"CAST({texts[0]} AS DECIMAL(38, 4))"
    factor = f"0.{'0' * (digits - 1)}1"
    return (
        f"(CASE WHEN {condition} < 0 THEN -CEIL((0 - {wide}) * {scale}) "
        f"ELSE CEIL({wide} * {scale}) END) * CAST({factor} AS DECIMAL(38, {digits}))",
        _ATOM,
    )


def _quotient(texts, args):
    # QUOTIENT returns the integer portion of the division, truncated toward zero; the
    # division is forced to be true division, as for MOD.
    divisor = _wrap(args[1], _MUL, strict=True)
    return f"TRUNC(CAST({texts[0]} AS DOUBLE) / {divisor}, 0)", _ATOM


def _log(texts, args):
    # DAX LOG(number, base) defaults to base 10; the spec writes LOG(base, x).
    if len(texts) == 1:
        return f"LOG10({texts[0]})", _ATOM
    return f"LOG({texts[1]}, {texts[0]})", _ATOM


def _even(texts, args):
    # DAX EVEN rounds away from zero to the nearest even integer, and returns 0 for 0. The
    # sign times the ceiling of half the absolute value does that: 2.5 -> 2 * CEIL(1.25) = 4,
    # -2.5 -> -4, 0 -> 0. Halving and doubling are exact in binary floating point. The
    # division is forced to be true division, as for MOD: an engine that truncates 3 / 2
    # for integers would give EVEN(3) = 2.
    n = texts[0]
    return f"2 * SIGN({n}) * CEIL(CAST(ABS({n}) AS DOUBLE) / 2)", _MUL


def _iso_ceiling(texts, args):
    # ISO.CEILING(x) and ISO.CEILING(x, 1) round up to the nearest integer, toward positive
    # infinity for negative x too, which is SQL CEIL. Another significance is refused in
    # math().
    return f"CEIL({texts[0]})", _ATOM


def _sqrtpi(texts, args):
    # DAX SQRTPI(number) is the square root of number * pi.
    return f"SQRT({_wrap(args[0], _MUL)} * PI())", _ATOM


def _odd(texts, args):
    # DAX ODD rounds a value away from zero to the nearest odd integer; a BLANK argument
    # reads as 0 and gives 1 (Power BI, see the caller). With c = CEIL(ABS(x)), the magnitude
    # is c when c is odd and c + 1 when it is even. MOD is applied to c >= 0 only, so MOD's
    # sign convention does not matter, and c + 1 sits in the ELSE branch, so an integer at
    # the top of its range is not incremented past it. The sign is a factor taken from x
    # itself, so ODD(0) = 1 and ODD(-0.4) = -1. Checked for doubles below 2^53; above that a
    # double cannot hold the odd integer, so the result is not claimed exact.
    x = texts[0]
    c = f"CEIL(ABS({x}))"
    odd = f"CASE WHEN MOD({c}, 2) = 1 THEN {c} ELSE {c} + 1 END"
    return f"({odd}) * CASE WHEN {x} < 0 THEN -1 ELSE 1 END", _MUL


#: Math functions translated for never-BLANK arguments: name -> (arities, renderer).
_MATH_FUNCTIONS = {
    "ABS": ({1}, _call("ABS")),
    "EVEN": ({1}, _even),
    "ODD": ({1}, _odd),
    "ISO.CEILING": ({1, 2}, _iso_ceiling),
    "SQRTPI": ({1}, _sqrtpi),
    "SIGN": ({1}, _call("SIGN")),
    "SQRT": ({1}, _call("SQRT")),
    "POWER": ({2}, _call("POWER")),
    "EXP": ({1}, _call("EXP")),
    "LN": ({1}, _call("LN")),
    "LOG": ({1, 2}, _log),
    "LOG10": ({1}, _call("LOG10")),
    "INT": ({1}, _call("FLOOR")),  # INT rounds down to the nearest integer
    "TRUNC": ({1, 2}, _trunc),
    "ROUND": ({2}, _round),
    "ROUNDUP": ({2}, _roundup),  # away from zero, for a fixed decimal (see math())
    "ROUNDDOWN": ({2}, _trunc),  # toward zero, like TRUNC
    "QUOTIENT": ({2}, _quotient),
    "MOD": ({2}, _mod),
    "PI": ({0}, _call("PI")),
    "SIN": ({1}, _call("SIN")),
    "COS": ({1}, _call("COS")),
    "TAN": ({1}, _call("TAN")),
    "ASIN": ({1}, _call("ASIN")),
    "ACOS": ({1}, _call("ACOS")),
    "ATAN": ({1}, _call("ATAN")),
    "DEGREES": ({1}, _call("DEGREES")),
    "RADIANS": ({1}, _call("RADIANS")),
}

#: Math functions that read a BLANK argument as 0, so a nullable argument is wrapped in
#: COALESCE(x, 0) rather than refused: Power BI gives ODD(BLANK()) = 1, checked in its DAX
#: query view.
_BLANK_AS_ZERO = frozenset(("ODD",))

#: Math functions whose BLANK argument gives BLANK, as Power BI gives EVEN(BLANK()) = BLANK
#: (ISBLANK True). The formula maps NULL to NULL, so a nullable argument is not wrapped, and
#: the result is nullable. Not in _BLANK_AS_ZERO: EVEN(BLANK()) is not 0.
_BLANK_IN_BLANK_OUT = frozenset(("EVEN",))

#: Math functions refused for a semantic reason more specific than "not yet".
_MATH_REFUSED = {
    "CEILING": "DAX CEILING rounds to a multiple of a significance, unlike SQL CEIL",
    "FLOOR": "DAX FLOOR rounds to a multiple of a significance, unlike SQL FLOOR",
}

#: Numeric functions refused for a reason of their own: the reason says what the spec lacks,
#: what the reference does not settle, or why the closed form is not exact.
_HYPERBOLIC_REASON = (
    "the spec has no hyperbolic function, and the exponential or logarithmic form overflows "
    "for large arguments and cancels for small ones, so it is not exact"
)
_FINANCIAL_REASON = (
    "is a financial function, which OSSIE_SQL_2026 does not have: DAX raises an error on "
    "arguments outside its domain (for example a period count or fraction below 1, or a "
    "rate or price of zero or less), and some financial functions also follow payment "
    "timing, cash-flow sign or 360-day conventions; the translator reproduces none of these"
)
_LONG_TAIL_REFUSED = {
    "ATAN2": "ATAN2 has no page in the DAX function reference, so its argument order and "
    "result cannot be checked against DAX",
    "SINH": f"SINH {_HYPERBOLIC_REASON}",
    "COSH": f"COSH {_HYPERBOLIC_REASON}",
    "TANH": f"TANH {_HYPERBOLIC_REASON}",
    "ASINH": f"ASINH {_HYPERBOLIC_REASON}",
    "ACOSH": f"ACOSH {_HYPERBOLIC_REASON}",
    "ATANH": f"ATANH {_HYPERBOLIC_REASON}",
    "COT": "COT is 1 / TAN(x), and TAN(x) is zero at multiples of pi, where the spec defines "
    "no result for a division by zero",
    "COTH": "COTH is 1 / TANH(x), which divides by zero at x = 0, and TANH is refused: "
    f"{_HYPERBOLIC_REASON}",
    "ACOT": "ACOT is ATAN(1 / x), which divides by zero at x = 0, or PI / 2 - ATAN(x), which "
    "cancels for large x, so no single form is exact",
    "ACOTH": "ACOTH is ATANH(1 / x), which is undefined at x = 1 and x = -1, and ATANH is "
    f"refused: {_HYPERBOLIC_REASON}",
    "GCD": "GCD needs a loop over its arguments (Euclid's algorithm), which OSSIE_SQL_2026 "
    "expressions cannot express",
    "LCM": "LCM needs a loop over its arguments, which OSSIE_SQL_2026 expressions cannot express",
    "FACT": "FACT multiplies the integers from 1 to n, which needs a product aggregate or a "
    "loop; OSSIE_SQL_2026 has neither",
    "MROUND": "MROUND rounds to a multiple of a significance; the spec's ROUND rounds to "
    "decimal places only, so there is no exact form",
    "CURRENCY": "CURRENCY rounds to the four decimal places of the Currency type, which the "
    "translator does not reproduce (see the fixed-decimal note in the README)",
    "CONVERT": "CONVERT changes the data type of its value, and the translator does not "
    "translate type conversions",
    "GEOMEAN": "GEOMEAN is the exponential of the average of logarithms, which is undefined "
    "for zero and negative values; the translator does not verify DAX's result for them",
    "GEOMEANX": "GEOMEANX is the exponential of the average of logarithms, which is undefined "
    "for zero and negative values; the translator does not verify DAX's result for them",
    "APPROXIMATEDISTINCTCOUNT": "APPROXIMATEDISTINCTCOUNT is an estimate from a sketch whose "
    "method the spec leaves to each engine (APPROX_COUNT_DISTINCT is one such), so the two do "
    "not return the same number",
    "YEARFRAC": "YEARFRAC is a day count under one of five basis conventions, which the "
    "translator does not reproduce",
}
_LONG_TAIL_REFUSED.update({
    name: f"{name} {_FINANCIAL_REASON}"
    for name in ("FV", "IPMT", "NPER", "PMT", "PPMT", "PV", "RRI", "ISPMT", "SLN", "SYD",
                 "DOLLARDE", "DOLLARFR", "EFFECT", "NOMINAL", "TBILLEQ", "TBILLPRICE",
                 "TBILLYIELD", "PDURATION", "CUMIPMT", "CUMPRINC")
})


#: DAX text functions and the translator method for each.
_TEXT_FUNCTIONS = {
    "LEFT": "left_right",
    "RIGHT": "left_right",
    "MID": "mid",
    "LEN": "length",
    "UPPER": "letter_case",
    "LOWER": "letter_case",
    "CONCATENATE": "concatenate",
}

#: Text functions refused for a semantic reason more specific than "not yet".
_TEXT_REFUSED = {
    "TRIM": "DAX TRIM also collapses inner runs of spaces; the spec's TRIM removes only "
    "leading and trailing whitespace, and the spec does not fix whether REGEXP_REPLACE "
    "replaces every match",
    "EXACT": "DAX EXACT is case-sensitive; whether a SQL text comparison is depends on "
    "the engine's collation, which the spec does not fix",
    "SUBSTITUTE": "DAX SUBSTITUTE is case-sensitive; whether REPLACE is depends on the "
    "engine's collation, which the spec does not fix",
    "VALUE": "DAX VALUE raises an error on text that is not a number and parses by "
    "locale; CAST and TRY_CAST each differ from that",
    "FIND": "DAX FIND raises an error when the text is not found (unless NotFoundValue "
    "is given); POSITION returns 0",
    "SEARCH": "DAX SEARCH is case-insensitive with wildcards and raises an error when the "
    "text is not found; POSITION is neither",
    "CONTAINSSTRING": "DAX CONTAINSSTRING is case-insensitive and supports wildcards",
    "CONTAINSSTRINGEXACT": "DAX CONTAINSSTRINGEXACT is case-sensitive, and the spec's CONTAINS "
    "does not say whether its match is: that depends on the engine's collation",
    "REPLACE": "DAX REPLACE replaces the characters from a start position for a count, where "
    "the spec's REPLACE replaces every occurrence of a string, so the two differ on the same "
    "input",
    # The DAX reference has no page for these two (the URLs return 404), so their behaviour
    # cannot be checked against DAX; the catalogue's PORTABLE entries are unverified.
    "LTRIM": "LTRIM has no page in the DAX function reference, so its DAX behaviour cannot be "
    "checked against the spec's LTRIM",
    "RTRIM": "RTRIM has no page in the DAX function reference, so its DAX behaviour cannot be "
    "checked against the spec's RTRIM",
}


#: DAX date functions and the translator method for each.
_DATE_FUNCTIONS = {
    "YEAR": "date_part",
    "QUARTER": "date_part",
    "MONTH": "date_part",
    "DAY": "date_part",
    "HOUR": "date_part",
    "MINUTE": "date_part",
    "SECOND": "date_part",
    "DATE": "date_literal",
    "EDATE": "edate",
    "EOMONTH": "eomonth",
    "DATEDIFF": "datediff",
    "WEEKDAY": "weekday",
}

#: DAX DATEDIFF intervals and the part of the spec's DATEDIFF for each. Both count the
#: boundaries of the part crossed (apache/ossie#816). WEEK is not here: the spec's weeks
#: start on Monday, and DAX does not document the week start of DATEDIFF.
_DATEDIFF_PARTS = {
    "YEAR": "year",
    "QUARTER": "quarter",
    "MONTH": "month",
    "DAY": "day",
    "HOUR": "hour",
    "MINUTE": "minute",
    "SECOND": "second",
}
_TIME_OF_DAY_PARTS = frozenset({"hour", "minute", "second"})

#: Date functions refused for a semantic reason more specific than "not yet".
_DATE_REFUSED = {
    "DATEVALUE": "DAX DATEVALUE parses text under the model's locale and raises an error on "
    "text it cannot read, where the spec's TO_DATE takes ISO strings; the text accepted differs",
    "TIMEVALUE": "DAX TIMEVALUE parses text under the model's locale and raises an error on "
    "text it cannot read, where the spec's TO_TIMESTAMP takes ISO strings; the text accepted "
    "differs",
    "TIME": "DAX TIME rolls an hour, minute or second over (TIME(27, 0, 0) is 3:00 AM) and "
    "returns a DAX datetime, which the spec's TIME type does not model",
    "TODAY": "DAX TODAY returns the current date in a time zone the spec does not define "
    "(CURRENT_DATE leaves the zone to the engine)",
    "NOW": "DAX NOW returns the current datetime in a time zone the spec does not define "
    "(CURRENT_TIMESTAMP leaves the zone to the engine)",
    "UTCTODAY": "UTCTODAY is the current date in UTC, and the spec's CURRENT_DATE does not say "
    "which zone it uses, so the UTC form has no exact equivalent",
    "UTCNOW": "UTCNOW is the current datetime in UTC, and the spec's CURRENT_TIMESTAMP does not "
    "say which zone it uses, so the UTC form has no exact equivalent",
}

#: Functions that read the filter or row context, or a hierarchy path, refused for the
#: reason each one needs. The translator has no filter context to read. RELATED is not here:
#: its refusal is the catalogue's SPEC-GAP reason, as the catalogue gives it.
_CONTEXT_REFUSED = {
    "SELECTEDVALUE": "SELECTEDVALUE returns the one value of a column in the filter context, "
    "or an alternate result, so it depends on the filter context, which a metric expression "
    "does not have",
    "FIRSTDATE": "FIRSTDATE returns the first date of a dates column in the filter context, "
    "which a metric expression does not have (it is a time-intelligence function)",
    "LASTDATE": "LASTDATE returns the last date of a dates column in the filter context, which "
    "a metric expression does not have (it is a time-intelligence function)",
    "PATHCONTAINS": "PATHCONTAINS reads the parent-child path that PATH builds, and the spec "
    "defines no path encoding (PATH is a SPEC-GAP(hierarchy)), so it has no exact form",
    "PATHITEM": "PATHITEM reads the parent-child path that PATH builds, and the spec defines no "
    "path encoding (PATH is a SPEC-GAP(hierarchy)), so it has no exact form",
    "PATHITEMREVERSE": "PATHITEMREVERSE reads the parent-child path that PATH builds, and the "
    "spec defines no path encoding (PATH is a SPEC-GAP(hierarchy)), so it has no exact form",
    "PATHLENGTH": "PATHLENGTH reads the parent-child path that PATH builds, and the spec defines "
    "no path encoding (PATH is a SPEC-GAP(hierarchy)), so it has no exact form",
}


#: CALCULATE filter arguments that remove filters rather than narrow them.
_FILTER_REMOVERS = frozenset({"ALL", "ALLEXCEPT", "ALLNOBLANKROW", "ALLSELECTED", "REMOVEFILTERS"})

#: Counts are not translated under a filter: over no matching rows SQL gives 0, DAX BLANK.
_FILTER_COUNTS = frozenset({
    "COUNTA", "DISTINCTCOUNTNOBLANK", "COUNT", "DISTINCTCOUNT", "COUNTX", "COUNTAX",
})


def _columns(node):
    """Every ``Table[Column]`` reference in a DAX expression tree."""
    if isinstance(node, Column):
        return [node]
    found = []
    for child in _children(node):
        found.extend(_columns(child))
    return found


def _children(node):
    if isinstance(node, Call):
        return node.args
    if isinstance(node, Binary):
        return (node.left, node.right)
    if isinstance(node, Unary):
        return (node.operand,)
    if isinstance(node, Var):
        return tuple(value for _, value in node.bindings) + (node.body,)
    return ()


def _single_table(node, function):
    """The one table whose columns a filter condition reads."""
    tables = {column.table.upper(): column.table for column in _columns(node)}
    if not tables:
        raise _RefusedError(f"the {function} condition reads no column")
    if len(tables) > 1:
        raise _RefusedError(
            f"a {function} condition over columns of several tables is a later tier"
        )
    return next(iter(tables.values()))


#: DAX information functions and the translator method for each. Each one answers from the
#: kind of its argument (and whether that argument can be BLANK), so an argument whose kind
#: is not known is refused.
_INFO_FUNCTIONS = {
    "ISEVEN": "parity",
    "ISODD": "parity",
    "ISNUMBER": "is_number",
    "ISNUMERIC": "is_number",
    "ISTEXT": "is_text",
    "ISSTRING": "is_text",
    "ISNONTEXT": "is_nontext",
    "ISLOGICAL": "is_logical",
    "ISBOOLEAN": "is_logical",
}

#: Information functions refused for a reason of their own: each tests a DAX type or error
#: that the translator does not model.
_INFO_REFUSED = {
    "ISERROR": "ISERROR tests for a DAX error value, and OSSIE_SQL_2026 has no error value "
    "to test: a failed expression is not a NULL, so the test has no portable form",
    "ISCURRENCY": "ISCURRENCY tests the Currency number subtype, which the translator does not "
    "distinguish from other numbers (it types only whole numbers and fixed decimals)",
    "ISDECIMAL": "ISDECIMAL tests the Decimal number subtype, which the translator does not "
    "distinguish from other numbers (it types only whole numbers and fixed decimals)",
    "ISDOUBLE": "ISDOUBLE tests the Double number subtype, which the translator does not "
    "distinguish from other numbers (it types only whole numbers and fixed decimals)",
    "ISINT64": "ISINT64 tests the 64-bit integer subtype; the translator types whole numbers "
    "but not which integer subtype they are",
    "ISINTEGER": "ISINTEGER tests the Integer number subtype; the translator types whole numbers "
    "but not which integer subtype they are",
    "ISDATETIME": "ISDATETIME tests the DAX DateTime type, which the translator's date and "
    "datetime kinds do not map onto, so it is refused rather than guessed",
}

#: X-iterators: name -> (SQL aggregate template, kinds of row expression it accepts).
_ITERATORS = {
    "SUMX": ("SUM({})", frozenset({_NUM})),
    "AVERAGEX": ("AVG({})", frozenset({_NUM})),
    "MINX": ("MIN({})", frozenset({_NUM, _DATE, _DATETIME, _TIME})),
    "MAXX": ("MAX({})", frozenset({_NUM, _DATE, _DATETIME, _TIME})),
    # DAX COUNTX counts the non-blank results that are not TRUE/FALSE, as COUNT does.
    "COUNTX": ("COUNT({})", frozenset({_NUM, _TEXT, _DATE, _DATETIME, _TIME})),
    # DAX COUNTAX counts every non-blank result, TRUE and FALSE included, as COUNTA does.
    "COUNTAX": ("COUNT({})", frozenset({_NUM, _TEXT, _BOOL, _DATE, _DATETIME, _TIME})),
    "MEDIANX": ("MEDIAN({})", frozenset({_NUM})),
    "PERCENTILEX.INC": (None, frozenset({_NUM})),
    "STDEVX.S": ("STDDEV_SAMP({})", frozenset({_NUM})),
    "VARX.S": ("VAR_SAMP({})", frozenset({_NUM})),
}


def _aggregate_kind_reason(function, kind):
    if kind == _UNTYPED:
        return (f"{function} over a column whose type the model does not give is not "
                "translated (whether DAX accepts its values cannot be checked)")
    if function == "COUNT" and kind == _BOOL:
        return ("DAX COUNT does not support TRUE/FALSE values, so it is not SQL COUNT over "
                "a boolean column (COUNTA is)")
    return f"{function} over a {kind} column is not translated"


def _coerced_refusal(function, kind):
    if kind == _UNTYPED:
        return _aggregate_kind_reason(function, kind)
    if kind == _TEXT:
        return (f"{function} over a text column is not translated: DAX counts a text "
                "representation of a number by its value and other text as 0, a rule that "
                "depends on how the text parses, and SQL's CAST parses it differently (to "
                "NULL, or an error)")
    return (f"{function} is translated only over a numeric or TRUE/FALSE column, not over a "
            f"{kind} column")


def _integer_literal(node, function):
    """An integer literal argument, optionally negated, as an int."""
    negate = isinstance(node, Unary) and node.op == "-"
    operand = node.operand if isinstance(node, Unary) and node.op in ("+", "-") else node
    if isinstance(operand, Number) and _INTEGER.fullmatch(operand.text):
        return -int(operand.text) if negate else int(operand.text)
    raise _RefusedError(f"{function} is translated only with an integer literal number of months")


def _count(node, function, minimum):
    """A count or position argument: an integer literal of at least ``minimum``."""
    if isinstance(node, Number) and _INTEGER.fullmatch(node.text) and int(node.text) >= minimum:
        return str(int(node.text))
    raise _RefusedError(
        f"{function} is translated only with integer literal counts and positions "
        f"(at least {minimum}); DAX raises an error on a negative one"
    )


def _arity_text(arities):
    return " or ".join(str(n) for n in sorted(arities))


def _is_true(node):
    """True for the literal TRUE / TRUE() that selects the SWITCH(TRUE, ...) form."""
    return (isinstance(node, Name) and node.name.upper() == "TRUE") or (
        isinstance(node, Call) and node.name == "TRUE" and not node.args
    )


def _check_declared_kind(subject, declared, fragment, number=None):
    """Refuse a calculated column whose expression is not of its declared kind.

    DAX converts the expression's value to the column's declared data type, and that
    conversion is not translated. BLANK() fits every type. ``number`` is the declared
    number type (``int64`` or ``decimal``): the expression must be a whole number for
    the first, and a whole number or a fixed decimal for the second, because the
    conversion of any other number rounds or truncates.
    """
    if declared is not None and fragment.kind not in (declared, _BLANK):
        raise _RefusedError(
            f"{subject} is declared as {declared} and its expression is a {fragment.kind} "
            "value: DAX converts the value to the declared type, which is not translated"
        )
    if number is None or fragment.kind != _NUM:
        return
    fits = (_WHOLE,) if number == _WHOLE else (_WHOLE, _FIXED)
    if fragment.number not in fits:
        raise _RefusedError(
            f"{subject} is declared as a {number} and its expression is not known to be "
            "one: DAX converts the value to the declared type, which is not translated"
        )


def _literal_type(node):
    """A literal without a decimal point or exponent is a whole number."""
    return _WHOLE if _INTEGER.fullmatch(node.text) else None


def _sum_type(left, right):
    """The number type of ``left + right`` and ``left - right``, as DAX types them.

    Whole numbers give a whole number, and fixed decimals and whole numbers give a fixed
    decimal. BLANK counts as 0, so it leaves the type to the other operand.
    """
    types = {f.number for f in (left, right) if f.kind != _BLANK}
    if types <= {_WHOLE}:
        return _WHOLE if types else None
    return _FIXED if types <= {_WHOLE, _FIXED} else None


def _product_type(left, right):
    """The number type of ``left * right``, as DAX types it.

    Whole numbers give a whole number, and a fixed decimal times a whole number gives a
    fixed decimal. Two fixed decimals give a floating-point number, and a fixed decimal
    times one is rounded to four decimal places by DAX, so neither has a type here.
    """
    types = sorted((left.number or "", right.number or ""))
    if types == [_WHOLE, _WHOLE]:
        return _WHOLE
    return _FIXED if types == [_FIXED, _WHOLE] else None


def _common_number(fragments):
    """The number type of a value that is one of ``fragments`` (IF, SWITCH, COALESCE).

    Whole numbers give a whole number. Whole numbers and fixed decimals give a fixed
    decimal: each of them is one without a change of value.
    """
    types = {f.number for f in fragments if f.kind != _BLANK}
    if types == {_WHOLE}:
        return _WHOLE
    return _FIXED if types and types <= {_WHOLE, _FIXED} else None


def _common_kind(fragments):
    """The single kind of the non-BLANK fragments, or refuse a mix (e.g. text and number)."""
    kinds = {f.kind for f in fragments if f.kind != _BLANK}
    if kinds == _DATE_KINDS:
        # A date and a datetime combine as a datetime (a date is its midnight).
        return _DATETIME
    if len(kinds) > 1:
        mixed = ", ".join(sorted(kinds))
        raise _RefusedError(f"results of different types ({mixed}) are a later tier")
    return kinds.pop() if kinds else _BLANK


def _column_kind(datatype):
    """The kind of SUM / AVERAGE / MIN / MAX over a column of the given Ossie datatype."""
    return _KIND_OF_DATATYPE.get(datatype, _UNTYPED)


def _sql_number(text):
    mantissa, exponent = _EXPONENT.match(text).groups()
    if mantissa.startswith("."):
        mantissa = "0" + mantissa
    if mantissa.endswith("."):
        mantissa += "0"
    return mantissa + exponent


def _is_nonzero_number(node):
    return isinstance(node, Number) and float(node.text) != 0


def _known_sign(node, variables):
    """What the sign of a number expression is known to be: "positive", "nonnegative",
    or None when it may be negative (or the translator cannot tell).

    Only expressions whose sign follows from their syntax are known: a number literal, a
    unary + or - of one, ABS(...) (never negative), and a variable bound to one of these.
    ``variables`` maps a variable name to ``(expression, scope, filters)``, as in
    ``variable``. A sign known from the syntax does not depend on the filters.
    """
    if isinstance(node, Number):
        value = float(node.text)
        return "positive" if value > 0 else "nonnegative" if value == 0 else None
    if isinstance(node, Unary) and node.op == "+":
        return _known_sign(node.operand, variables)
    if isinstance(node, Unary) and node.op == "-" and isinstance(node.operand, Number):
        return "nonnegative" if float(node.operand.text) == 0 else None
    if isinstance(node, Call) and node.name == "ABS" and len(node.args) == 1:
        return "nonnegative"
    if isinstance(node, Name) and node.name.upper() in variables:
        value, scope, _filters = variables[node.name.upper()]
        return _known_sign(value, scope)
    return None


def _domain_refusal(node, variables):
    """The reason a math call's arguments may fall outside its domain, or None if they cannot.

    DAX documents SQRT of a negative number as an error, and LN / LOG take a positive
    number. SQL engines return NaN, NULL or an error for these, so a call is translated
    only when the sign of its argument is known from the expression (see ``_known_sign``).
    POWER's base "can be any real number", but DAX documents no result for a negative
    base with a fractional exponent or for zero with a negative exponent, so a POWER is
    translated only for a positive base or a positive whole-number exponent (for which
    every base has a defined result).
    """
    name, args = node.name, node.args
    if name in ("SQRT", "SQRTPI"):
        # SQRTPI(x) is translated as SQRT(x * PI()), so it has the domain of SQRT.
        if _known_sign(args[0], variables) is None:
            return (
                f"{name} of a number that may be negative: DAX raises an error for a negative "
                "number, where SQL engines return NaN, NULL or an error (translated for a "
                "literal >= 0, ABS(...) or a variable holding one)"
            )
    elif name in ("LN", "LOG10", "LOG"):
        if _known_sign(args[0], variables) != "positive":
            return (
                f"{name} of a number that may be zero or negative: DAX documents a positive "
                "number, and SQL engines return NaN, NULL or an error for zero or a negative "
                "number (translated for a positive literal or a variable holding one)"
            )
        if name == "LOG" and len(args) == 2:
            base = args[1]
            if not (isinstance(base, Number) and float(base.text) > 0 and float(base.text) != 1):
                return (
                    "LOG with a base that is not a positive literal other than 1: the base "
                    "must be positive and not 1, which SQL engines reject as a divisor"
                )
    elif name == "POWER":
        exponent = args[1]
        whole = isinstance(exponent, Number) and _INTEGER.fullmatch(exponent.text)
        if whole and int(exponent.text) >= 1:
            return None
        if _known_sign(args[0], variables) != "positive":
            return (
                "POWER of a base that may be zero or negative with an exponent that is not a "
                "positive whole-number literal: DAX documents no result for a negative base "
                "with a fractional exponent or for zero with a negative exponent, where SQL "
                "engines return NaN, NULL, Infinity or an error (translated for a positive "
                "base, or a positive whole-number literal exponent)"
            )
    return None


def _is_nonzero_literal(node):
    """A nonzero numeric literal, optionally signed: the divisor MOD and QUOTIENT need."""
    if isinstance(node, Unary) and node.op in ("+", "-"):
        node = node.operand
    return _is_nonzero_number(node)


def _wrap(fragment, precedence, strict=False):
    """Parenthesise ``fragment`` if it binds more loosely than ``precedence``.

    ``strict`` is for the right operand of a left-associative operator, where equal
    precedence also needs parentheses (``a - (b - c)``).
    """
    if fragment.precedence < precedence or (strict and fragment.precedence == precedence):
        return f"({fragment.text})"
    return fragment.text


def _blank_as_zero(fragment, strict=False):
    if fragment.nullable:
        return f"COALESCE({fragment.text}, 0)"
    return _wrap(fragment, _ADD, strict=strict)


def _never_blank(fragment):
    """A boolean fragment as the SQL boolean that its operator reads: never NULL.

    Power BI reads a BLANK boolean as FALSE in comparisons, NOT, AND, OR and conditions
    (checked in the Power BI service, 18 December 2026), so a nullable boolean becomes
    ``COALESCE(x, FALSE)`` and ``BLANK()`` becomes ``FALSE``. A boolean that cannot be BLANK
    is returned unchanged, so the SQL for it does not change.
    """
    if fragment.kind == _BLANK:
        return _Sql("FALSE", _ATOM, False, _BOOL)
    if fragment.nullable:
        return _Sql(f"COALESCE({fragment.text}, FALSE)", _ATOM, False, _BOOL)
    return fragment


def _numeric(fragment):
    """A fragment that is a number, or BLANK (which DAX reads as 0 in arithmetic and
    comparisons); any other kind is refused."""
    if fragment.kind == _UNTYPED:
        raise _RefusedError(
            "arithmetic or comparison on an aggregate whose column has no numeric "
            "datatype in the model is not translated"
        )
    if fragment.kind not in (_NUM, _BLANK):
        raise _RefusedError(
            f"arithmetic or comparison on a {fragment.kind} value is a later tier"
        )
    return fragment


def _concatenation(operands):
    """CONCAT of text operands under DAX's BLANK rules for ``&`` and CONCATENATE.

    DAX reads a BLANK operand as the empty string, so ``BLANK() & "x"`` is "x", but the
    result is BLANK when every operand is (``BLANK() & BLANK()`` is BLANK, not ""). An
    operand that can never be BLANK makes the result never BLANK, and then no guard is
    needed. Otherwise each nullable operand is wrapped in COALESCE(x, ''), and the CONCAT
    is guarded so that it is NULL exactly when every operand is NULL.
    """
    if all(op.kind == _BLANK for op in operands):
        return _Sql("NULL", _ATOM, nullable=True, kind=_BLANK)
    parts = []
    for op in operands:
        if op.kind == _BLANK:
            parts.append("''")
        elif op.nullable:
            parts.append(f"COALESCE({op.text}, '')")
        else:
            parts.append(op.text)
    text = f"CONCAT({', '.join(parts)})"
    if not all(op.nullable for op in operands):
        return _Sql(text, _ATOM, nullable=False, kind=_TEXT)
    # A BLANK literal is always NULL, so it adds no test: only the other operands decide.
    tests = [f"{op.text} IS NULL" for op in operands if op.kind != _BLANK]
    guarded = f"CASE WHEN {' AND '.join(tests)} THEN NULL ELSE {text} END"
    return _Sql(guarded, _ATOM, nullable=True, kind=_TEXT)
