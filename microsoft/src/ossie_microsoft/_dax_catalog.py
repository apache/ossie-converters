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

"""Every DAX function, classified, so the translator refuses each one for a stated reason.

``_dax_to_sql`` translates a deliberately small set of DAX constructs. For everything
else it must say *why* it refused, and a generic "not supported" is not good enough: the
reason tells a reader whether a measure is waiting on a later tier of this converter, on
a feature the Apache Ossie specification does not define yet, or will never have a
portable form. This module is that classification, one entry per DAX function.

Each entry is ``NAME: (tier, verdict)``.

Tiers (what kind of construct the function is):

* ``T0`` scalar, row level
* ``T1`` aggregate, including the X iterators
* ``T2`` filtered aggregate (``CALCULATE`` / ``KEEPFILTERS`` with predicates)
* ``T3`` composition (measure references, ``VAR``)
* ``T4`` time intelligence, windows, semi-additive
* ``T5`` filter context, changed or inspected (``ALL``, ``REMOVEFILTERS``, ``ISFILTERED``, ...)
* ``T6`` table expressions (a calculated table, or a table argument)
* ``T7`` not part of a portable semantic model (visual calculations, calculation groups,
  user/session functions, metadata)

Verdicts (what the target can express):

* ``PORTABLE`` exact 1:1 in ``OSSIE_SQL_2026``
* ``PORTABLE+RULE`` exact in ``OSSIE_SQL_2026`` through a deterministic rewrite
* ``EXTENDED-SQL`` exact only in a SQL dialect richer than ``OSSIE_SQL_2026``
* ``QUERY`` exact only as a SQL query (a calculated-table source), not as an expression
* ``SPEC-GAP(x)`` exact only once the specification defines feature *x*
* ``REFUSE`` no faithful portable form
* ``N/A`` not a semantic-model construct

A ``PORTABLE`` verdict means a faithful translation exists, not that this converter
emits it yet; the functions emitted today are listed in ``_dax_to_sql``. Verdicts are a
design classification checked against ``core-spec/expression_language.md``; a function
is only translated once it has golden tests, and where a function's DAX semantics
differ from SQL, or the reference does not settle them, the translator refuses it
whatever its verdict here, with a reason of its own (``AVERAGEA``, ``COUNTROWS``,
``STDEV.P``, ``ODD``, ``REPLACE`` and ``TODAY`` are examples). The keys of the refusal
tables in ``_dax_to_sql`` are the full list: ``_SEMANTIC_MISMATCH``, ``_MATH_REFUSED``,
``_LONG_TAIL_REFUSED``, ``_TEXT_REFUSED``, ``_DATE_REFUSED`` and ``_CONTEXT_REFUSED``.
"""

from __future__ import annotations

#: One entry per DAX function in the Microsoft DAX reference: (tier, verdict).
CATALOG = {
    "ABS": ("T0", "PORTABLE"),
    "ACCRINT": ("T1", "REFUSE"),
    "ACCRINTM": ("T0", "REFUSE"),
    "ACOS": ("T0", "PORTABLE"),
    "ACOSH": ("T0", "SPEC-GAP(hyperbolic-functions)"),
    "ACOT": ("T0", "REFUSE"),
    "ACOTH": ("T0", "REFUSE"),
    "ADDCOLUMNS": ("T6", "QUERY"),
    "ADDMISSINGITEMS": ("T6", "EXTENDED-SQL"),
    "ALL": ("T5", "REFUSE"),
    "ALLCROSSFILTERED": ("T5", "REFUSE"),
    "ALLEXCEPT": ("T5", "REFUSE"),
    "ALLNOBLANKROW": ("T5", "REFUSE"),
    "ALLSELECTED": ("T5", "N/A"),
    "AMORDEGRC": ("T0", "REFUSE"),
    "AMORLINC": ("T0", "REFUSE"),
    "AND": ("T0", "PORTABLE"),
    "APPROXIMATEDISTINCTCOUNT": ("T1", "REFUSE"),
    "ASIN": ("T0", "PORTABLE"),
    "ASINH": ("T0", "SPEC-GAP(hyperbolic-functions)"),
    "ATAN": ("T0", "PORTABLE"),
    "ATAN2": ("T0", "REFUSE"),
    "ATANH": ("T0", "SPEC-GAP(hyperbolic-functions)"),
    "AVERAGE": ("T1", "PORTABLE"),
    "AVERAGEA": ("T1", "PORTABLE+RULE"),
    "AVERAGEX": ("T1", "PORTABLE"),
    "BETA.DIST": ("T1", "REFUSE"),
    "BETA.INV": ("T1", "REFUSE"),
    "BITAND": ("T0", "EXTENDED-SQL"),
    "BITLSHIFT": ("T0", "EXTENDED-SQL"),
    "BITOR": ("T0", "EXTENDED-SQL"),
    "BITRSHIFT": ("T0", "EXTENDED-SQL"),
    "BITXOR": ("T0", "EXTENDED-SQL"),
    "BLANK": ("T0", "PORTABLE"),
    "CALCULATE": ("T2", "SPEC-GAP(filter-context)"),
    "CALCULATETABLE": ("T6", "SPEC-GAP(table-expression)"),
    "CALENDAR": ("T6", "QUERY"),
    "CALENDARAUTO": ("T6", "QUERY"),
    "CEILING": ("T0", "SPEC-GAP(rounding-to-significance)"),
    "CHISQ.DIST": ("T1", "REFUSE"),
    "CHISQ.DIST.RT": ("T1", "REFUSE"),
    "CHISQ.INV": ("T1", "REFUSE"),
    "CHISQ.INV.RT": ("T1", "REFUSE"),
    "CLOSINGBALANCEMONTH": ("T4", "SPEC-GAP(window-measure)"),
    "CLOSINGBALANCEQUARTER": ("T4", "SPEC-GAP(window-measure)"),
    "CLOSINGBALANCEWEEK": ("T4", "SPEC-GAP(window-measure)"),
    "CLOSINGBALANCEYEAR": ("T4", "SPEC-GAP(window-measure)"),
    "COALESCE": ("T0", "PORTABLE"),
    "COLUMNSTATISTICS": ("T7", "N/A"),
    "COMBIN": ("T0", "REFUSE"),
    "COMBINA": ("T0", "REFUSE"),
    "COMBINEVALUES": ("T0", "EXTENDED-SQL"),
    "CONCATENATE": ("T0", "PORTABLE"),
    "CONCATENATEX": ("T1", "EXTENDED-SQL"),
    "CONFIDENCE.NORM": ("T1", "REFUSE"),
    "CONFIDENCE.T": ("T1", "REFUSE"),
    "CONTAINS": ("T6", "REFUSE"),
    "CONTAINSROW": ("T6", "REFUSE"),
    "CONTAINSSTRING": ("T0", "REFUSE"),
    "CONTAINSSTRINGEXACT": ("T0", "REFUSE"),
    "CONVERT": ("T0", "REFUSE"),
    "COS": ("T0", "PORTABLE"),
    "COSH": ("T0", "SPEC-GAP(hyperbolic-functions)"),
    "COT": ("T0", "REFUSE"),
    "COTH": ("T0", "REFUSE"),
    "COUNT": ("T1", "PORTABLE"),
    "COUNTA": ("T1", "PORTABLE+RULE"),
    "COUNTAX": ("T1", "PORTABLE"),
    "COUNTBLANK": ("T1", "SPEC-GAP(row-count-grain)"),
    "COUNTROWS": ("T1", "SPEC-GAP(row-count-grain)"),
    "COUNTX": ("T1", "PORTABLE"),
    "COUPDAYBS": ("T0", "REFUSE"),
    "COUPDAYS": ("T0", "REFUSE"),
    "COUPDAYSNC": ("T0", "REFUSE"),
    "COUPNCD": ("T0", "REFUSE"),
    "COUPNUM": ("T0", "REFUSE"),
    "COUPPCD": ("T0", "REFUSE"),
    "CROSSFILTER": ("T5", "REFUSE"),
    "CROSSJOIN": ("T6", "QUERY"),
    "CUMIPMT": ("T1", "REFUSE"),
    "CUMPRINC": ("T1", "REFUSE"),
    "CURRENCY": ("T0", "REFUSE"),
    "CURRENTGROUP": ("T7", "N/A"),
    "CUSTOMDATA": ("T7", "N/A"),
    "DATATABLE": ("T6", "QUERY"),
    "DATE": ("T0", "PORTABLE"),
    "DATEADD": ("T4", "SPEC-GAP(window-measure)"),
    "DATEDIFF": ("T0", "PORTABLE"),
    "DATESBETWEEN": ("T4", "SPEC-GAP(window-measure)"),
    "DATESINPERIOD": ("T4", "SPEC-GAP(window-measure)"),
    "DATESMTD": ("T4", "SPEC-GAP(window-measure)"),
    "DATESQTD": ("T4", "SPEC-GAP(window-measure)"),
    "DATESWTD": ("T4", "SPEC-GAP(window-measure)"),
    "DATESYTD": ("T4", "SPEC-GAP(window-measure)"),
    "DATEVALUE": ("T0", "REFUSE"),
    "DAY": ("T0", "PORTABLE"),
    "DB": ("T0", "REFUSE"),
    "DDB": ("T0", "REFUSE"),
    "DEGREES": ("T0", "PORTABLE"),
    "DETAILROWS": ("T7", "N/A"),
    "DISC": ("T0", "REFUSE"),
    "DISTINCT": ("T6", "QUERY"),
    "DISTINCTCOUNT": ("T1", "PORTABLE+RULE"),
    "DISTINCTCOUNTNOBLANK": ("T1", "PORTABLE"),
    "DIVIDE": ("T0", "PORTABLE+RULE"),
    "DOLLARDE": ("T0", "REFUSE"),
    "DOLLARFR": ("T0", "REFUSE"),
    "DURATION": ("T1", "REFUSE"),
    "EARLIER": ("T6", "REFUSE"),
    "EARLIEST": ("T5", "REFUSE"),
    "EDATE": ("T0", "PORTABLE"),
    "EFFECT": ("T0", "REFUSE"),
    "ENDOFMONTH": ("T4", "SPEC-GAP(window-measure)"),
    "ENDOFQUARTER": ("T4", "SPEC-GAP(window-measure)"),
    "ENDOFWEEK": ("T4", "SPEC-GAP(window-measure)"),
    "ENDOFYEAR": ("T4", "SPEC-GAP(window-measure)"),
    "EOMONTH": ("T0", "PORTABLE+RULE"),
    "ERROR": ("T0", "REFUSE"),
    "EVALUATEANDLOG": ("T7", "N/A"),
    "EVEN": ("T0", "PORTABLE+RULE"),
    "EXACT": ("T0", "REFUSE"),
    "EXCEPT": ("T6", "QUERY"),
    "EXP": ("T0", "PORTABLE"),
    "EXPON.DIST": ("T1", "REFUSE"),
    "EXTERNALMEASURE": ("T3", "SPEC-GAP(federated-measure)"),
    "FACT": ("T0", "REFUSE"),
    "FALSE": ("T0", "PORTABLE"),
    "FILTER": ("T2", "PORTABLE+RULE"),
    "FILTERS": ("T5", "SPEC-GAP(filter-context)"),
    "FIND": ("T0", "REFUSE"),
    "FIRST": ("T7", "N/A"),
    "FIRSTDATE": ("T4", "SPEC-GAP(window-measure)"),
    "FIRSTNONBLANK": ("T0", "REFUSE"),
    "FIRSTNONBLANKVALUE": ("T0", "REFUSE"),
    "FIXED": ("T0", "REFUSE"),
    "FLOOR": ("T0", "SPEC-GAP(rounding-to-significance)"),
    "FORMAT": ("T0", "REFUSE"),
    "FV": ("T0", "REFUSE"),
    "GCD": ("T0", "REFUSE"),
    "GENERATE": ("T6", "SPEC-GAP(lateral-join)"),
    "GENERATEALL": ("T6", "SPEC-GAP(lateral-join)"),
    "GENERATESERIES": ("T6", "EXTENDED-SQL"),
    "GEOMEAN": ("T1", "REFUSE"),
    "GEOMEANX": ("T1", "REFUSE"),
    "GROUPBY": ("T6", "QUERY"),
    "HASONEFILTER": ("T5", "REFUSE"),
    "HASONEVALUE": ("T5", "REFUSE"),
    "HOUR": ("T0", "PORTABLE"),
    "IF": ("T0", "PORTABLE+RULE"),
    "IF.EAGER": ("T0", "PORTABLE+RULE"),
    "IFERROR": ("T0", "REFUSE"),
    "IGNORE": ("T5", "SPEC-GAP(filter-modifier)"),
    "INDEX": ("T7", "N/A"),
    "INT": ("T0", "PORTABLE"),
    "INTERSECT": ("T6", "QUERY"),
    "INTRATE": ("T0", "REFUSE"),
    "IPMT": ("T0", "REFUSE"),
    "ISAFTER": ("T2", "SPEC-GAP(order-semantics)"),
    "ISBLANK": ("T0", "PORTABLE"),
    "ISBOOLEAN": ("T0", "PORTABLE+RULE"),
    "ISCROSSFILTERED": ("T5", "REFUSE"),
    "ISCURRENCY": ("T0", "PORTABLE+RULE"),
    "ISDATETIME": ("T0", "PORTABLE+RULE"),
    "ISDECIMAL": ("T0", "PORTABLE+RULE"),
    "ISDOUBLE": ("T0", "PORTABLE+RULE"),
    "ISEMPTY": ("T6", "SPEC-GAP(table-expression)"),
    "ISERROR": ("T0", "PORTABLE+RULE"),
    "ISEVEN": ("T0", "PORTABLE"),
    "ISFILTERED": ("T5", "REFUSE"),
    "ISINSCOPE": ("T5", "REFUSE"),
    "ISINT64": ("T0", "PORTABLE+RULE"),
    "ISINTEGER": ("T0", "PORTABLE+RULE"),
    "ISLOGICAL": ("T0", "PORTABLE+RULE"),
    "ISNONTEXT": ("T0", "PORTABLE+RULE"),
    "ISNUMBER": ("T0", "PORTABLE+RULE"),
    "ISNUMERIC": ("T0", "PORTABLE+RULE"),
    "ISO.CEILING": ("T0", "PORTABLE+RULE"),
    "ISODD": ("T0", "PORTABLE"),
    "ISONORAFTER": ("T2", "SPEC-GAP(order-semantics)"),
    "ISPMT": ("T0", "REFUSE"),
    "ISSELECTEDMEASURE": ("T7", "N/A"),
    "ISSTRING": ("T0", "PORTABLE+RULE"),
    "ISSUBTOTAL": ("T5", "REFUSE"),
    "ISTEXT": ("T0", "PORTABLE+RULE"),
    "KEEPFILTERS": ("T2", "PORTABLE+RULE"),
    "LAST": ("T7", "N/A"),
    "LASTDATE": ("T4", "SPEC-GAP(window-measure)"),
    "LASTNONBLANK": ("T0", "REFUSE"),
    "LASTNONBLANKVALUE": ("T0", "REFUSE"),
    "LCM": ("T0", "REFUSE"),
    "LEFT": ("T0", "PORTABLE"),
    "LEN": ("T0", "PORTABLE"),
    "LINEST": ("T7", "REFUSE"),
    "LINESTX": ("T7", "REFUSE"),
    "LN": ("T0", "PORTABLE"),
    "LOG": ("T0", "PORTABLE+RULE"),
    "LOG10": ("T0", "PORTABLE"),
    "LOOKUP": ("T7", "N/A"),
    "LOOKUPVALUE": ("T0", "REFUSE"),
    "LOOKUPWITHTOTALS": ("T7", "N/A"),
    "LOWER": ("T0", "PORTABLE"),
    "LTRIM": ("T0", "REFUSE"),
    "MATCHBY": ("T7", "N/A"),
    "MAX": ("T1", "PORTABLE"),
    "MAXA": ("T1", "PORTABLE+RULE"),
    "MAXX": ("T1", "PORTABLE"),
    "MDURATION": ("T1", "REFUSE"),
    "MEDIAN": ("T1", "PORTABLE"),
    "MEDIANX": ("T1", "PORTABLE"),
    "MID": ("T0", "PORTABLE"),
    "MIN": ("T1", "PORTABLE"),
    "MINA": ("T1", "PORTABLE+RULE"),
    "MINUTE": ("T0", "PORTABLE"),
    "MINX": ("T1", "PORTABLE"),
    "MOD": ("T0", "PORTABLE+RULE"),
    "MONTH": ("T0", "PORTABLE"),
    "MOVINGAVERAGE": ("T7", "N/A"),
    "MROUND": ("T0", "SPEC-GAP(rounding-to-significance)"),
    "NAMEOF": ("T7", "N/A"),
    "NATURALINNERJOIN": ("T6", "QUERY"),
    "NATURALLEFTOUTERJOIN": ("T6", "QUERY"),
    "NETWORKDAYS": ("T0", "REFUSE"),
    "NEXT": ("T7", "N/A"),
    "NEXTDAY": ("T4", "SPEC-GAP(window-measure)"),
    "NEXTMONTH": ("T4", "SPEC-GAP(window-measure)"),
    "NEXTQUARTER": ("T4", "SPEC-GAP(window-measure)"),
    "NEXTWEEK": ("T4", "SPEC-GAP(window-measure)"),
    "NEXTYEAR": ("T4", "SPEC-GAP(window-measure)"),
    "NOMINAL": ("T0", "REFUSE"),
    "NONVISUAL": ("T5", "REFUSE"),
    "NORM.DIST": ("T1", "REFUSE"),
    "NORM.INV": ("T1", "REFUSE"),
    "NORM.S.DIST": ("T1", "REFUSE"),
    "NORM.S.INV": ("T1", "REFUSE"),
    "NOT": ("T0", "PORTABLE"),
    "NOW": ("T0", "REFUSE"),
    "NPER": ("T0", "REFUSE"),
    "ODD": ("T0", "REFUSE"),
    "ODDFPRICE": ("T0", "REFUSE"),
    "ODDFYIELD": ("T0", "REFUSE"),
    "ODDLPRICE": ("T0", "REFUSE"),
    "ODDLYIELD": ("T0", "REFUSE"),
    "OFFSET": ("T7", "N/A"),
    "OPENINGBALANCEMONTH": ("T4", "SPEC-GAP(window-measure)"),
    "OPENINGBALANCEQUARTER": ("T4", "SPEC-GAP(window-measure)"),
    "OPENINGBALANCEWEEK": ("T4", "SPEC-GAP(window-measure)"),
    "OPENINGBALANCEYEAR": ("T4", "SPEC-GAP(window-measure)"),
    "OR": ("T0", "PORTABLE"),
    "ORDERBY": ("T7", "N/A"),
    "PARALLELPERIOD": ("T4", "SPEC-GAP(window-measure)"),
    "PARTITIONBY": ("T7", "N/A"),
    "PATH": ("T6", "SPEC-GAP(hierarchy)"),
    "PATHCONTAINS": ("T0", "SPEC-GAP(hierarchy)"),
    "PATHITEM": ("T0", "SPEC-GAP(hierarchy)"),
    "PATHITEMREVERSE": ("T0", "SPEC-GAP(hierarchy)"),
    "PATHLENGTH": ("T0", "SPEC-GAP(hierarchy)"),
    "PDURATION": ("T0", "REFUSE"),
    "PERCENTILE.EXC": ("T1", "REFUSE"),
    "PERCENTILE.INC": ("T1", "PORTABLE"),
    "PERCENTILEX.EXC": ("T1", "REFUSE"),
    "PERCENTILEX.INC": ("T1", "PORTABLE"),
    "PERMUT": ("T0", "REFUSE"),
    "PI": ("T0", "PORTABLE"),
    "PMT": ("T0", "REFUSE"),
    "POISSON.DIST": ("T1", "REFUSE"),
    "POWER": ("T0", "PORTABLE"),
    "PPMT": ("T0", "REFUSE"),
    "PREVIOUS": ("T7", "N/A"),
    "PREVIOUSDAY": ("T4", "SPEC-GAP(window-measure)"),
    "PREVIOUSMONTH": ("T4", "SPEC-GAP(window-measure)"),
    "PREVIOUSQUARTER": ("T4", "SPEC-GAP(window-measure)"),
    "PREVIOUSWEEK": ("T4", "SPEC-GAP(window-measure)"),
    "PREVIOUSYEAR": ("T4", "SPEC-GAP(window-measure)"),
    "PRICE": ("T1", "REFUSE"),
    "PRICEDISC": ("T0", "REFUSE"),
    "PRICEMAT": ("T0", "REFUSE"),
    "PRODUCT": ("T1", "REFUSE"),
    "PRODUCTX": ("T1", "REFUSE"),
    "PV": ("T0", "REFUSE"),
    "QUARTER": ("T0", "PORTABLE"),
    "QUOTIENT": ("T0", "PORTABLE+RULE"),
    "RADIANS": ("T0", "PORTABLE"),
    "RAND": ("T0", "EXTENDED-SQL"),
    "RANDBETWEEN": ("T0", "EXTENDED-SQL"),
    "RANGE": ("T7", "N/A"),
    "RANK": ("T5", "REFUSE"),
    "RANK.EQ": ("T1", "REFUSE"),
    "RANKX": ("T5", "SPEC-GAP(rank-measure)"),
    "RATE": ("T0", "REFUSE"),
    "RECEIVED": ("T0", "REFUSE"),
    "RELATED": ("T0", "SPEC-GAP(relationship-traversal)"),
    "RELATEDTABLE": ("T1", "REFUSE"),
    "REMOVEFILTERS": ("T5", "REFUSE"),
    "REPLACE": ("T0", "REFUSE"),
    "REPT": ("T0", "EXTENDED-SQL"),
    "RIGHT": ("T0", "PORTABLE"),
    "ROLLUP": ("T6", "QUERY"),
    "ROLLUPADDISSUBTOTAL": ("T6", "EXTENDED-SQL"),
    "ROLLUPGROUP": ("T6", "EXTENDED-SQL"),
    "ROLLUPISSUBTOTAL": ("T7", "N/A"),
    "ROUND": ("T0", "PORTABLE"),
    "ROUNDDOWN": ("T0", "PORTABLE+RULE"),
    "ROUNDUP": ("T0", "PORTABLE+RULE"),
    "ROW": ("T6", "QUERY"),
    "ROWNUMBER": ("T5", "REFUSE"),
    "RRI": ("T0", "REFUSE"),
    "RTRIM": ("T0", "REFUSE"),
    "RUNNINGSUM": ("T7", "N/A"),
    "SAMEPERIODLASTYEAR": ("T4", "SPEC-GAP(window-measure)"),
    "SAMPLE": ("T6", "REFUSE"),
    "SEARCH": ("T0", "REFUSE"),
    "SECOND": ("T0", "PORTABLE"),
    "SELECTCOLUMNS": ("T6", "QUERY"),
    "SELECTEDMEASURE": ("T7", "N/A"),
    "SELECTEDMEASUREFORMATSTRING": ("T7", "N/A"),
    "SELECTEDMEASURENAME": ("T7", "N/A"),
    "SELECTEDVALUE": ("T5", "REFUSE"),
    "SIGN": ("T0", "PORTABLE"),
    "SIN": ("T0", "PORTABLE"),
    "SINH": ("T0", "SPEC-GAP(hyperbolic-functions)"),
    "SLN": ("T0", "REFUSE"),
    "SQRT": ("T0", "PORTABLE"),
    "SQRTPI": ("T0", "PORTABLE+RULE"),
    "STARTOFMONTH": ("T4", "SPEC-GAP(window-measure)"),
    "STARTOFQUARTER": ("T4", "SPEC-GAP(window-measure)"),
    "STARTOFWEEK": ("T4", "SPEC-GAP(window-measure)"),
    "STARTOFYEAR": ("T4", "SPEC-GAP(window-measure)"),
    "STDEV.P": ("T1", "REFUSE"),
    "STDEV.S": ("T1", "PORTABLE+RULE"),
    "STDEVX.P": ("T1", "REFUSE"),
    "STDEVX.S": ("T1", "PORTABLE+RULE"),
    "SUBSTITUTE": ("T0", "REFUSE"),
    "SUBSTITUTEWITHINDEX": ("T6", "SPEC-GAP(subquery)"),
    "SUM": ("T1", "PORTABLE"),
    "SUMMARIZE": ("T6", "QUERY"),
    "SUMMARIZECOLUMNS": ("T7", "N/A"),
    "SUMX": ("T1", "PORTABLE"),
    "SWITCH": ("T0", "PORTABLE+RULE"),
    "SYD": ("T0", "REFUSE"),
    "T.DIST": ("T1", "REFUSE"),
    "T.DIST.2T": ("T1", "REFUSE"),
    "T.DIST.RT": ("T1", "REFUSE"),
    "T.INV": ("T1", "REFUSE"),
    "T.INV.2T": ("T1", "REFUSE"),
    "TABLEOF": ("T6", "SPEC-GAP(table-expression)"),
    "TAN": ("T0", "PORTABLE"),
    "TANH": ("T0", "SPEC-GAP(hyperbolic-functions)"),
    "TBILLEQ": ("T0", "REFUSE"),
    "TBILLPRICE": ("T0", "REFUSE"),
    "TBILLYIELD": ("T0", "REFUSE"),
    "TIME": ("T0", "REFUSE"),
    "TIMEVALUE": ("T0", "REFUSE"),
    "TOCSV": ("T0", "REFUSE"),
    "TODAY": ("T0", "REFUSE"),
    "TOJSON": ("T0", "REFUSE"),
    "TOPN": ("T6", "EXTENDED-SQL"),
    "TOTALMTD": ("T4", "SPEC-GAP(window-measure)"),
    "TOTALQTD": ("T4", "SPEC-GAP(window-measure)"),
    "TOTALWTD": ("T4", "SPEC-GAP(window-measure)"),
    "TOTALYTD": ("T4", "SPEC-GAP(window-measure)"),
    "TREATAS": ("T5", "SPEC-GAP(virtual-relationship)"),
    "TRIM": ("T0", "REFUSE"),
    "TRUE": ("T0", "PORTABLE"),
    "TRUNC": ("T0", "PORTABLE"),
    "UNICHAR": ("T0", "EXTENDED-SQL"),
    "UNICODE": ("T0", "EXTENDED-SQL"),
    "UNION": ("T6", "QUERY"),
    "UPPER": ("T0", "PORTABLE"),
    "USERCULTURE": ("T7", "N/A"),
    "USERELATIONSHIP": ("T5", "REFUSE"),
    "USERNAME": ("T7", "N/A"),
    "USEROBJECTID": ("T7", "N/A"),
    "USERPRINCIPALNAME": ("T7", "N/A"),
    "UTCNOW": ("T0", "REFUSE"),
    "UTCTODAY": ("T0", "REFUSE"),
    "VALUE": ("T0", "REFUSE"),
    "VALUES": ("T6", "QUERY"),
    "VAR.P": ("T1", "REFUSE"),
    "VAR.S": ("T1", "PORTABLE+RULE"),
    "VARX.P": ("T1", "REFUSE"),
    "VARX.S": ("T1", "PORTABLE+RULE"),
    "VDB": ("T0", "REFUSE"),
    "WEEKDAY": ("T0", "PORTABLE+RULE"),
    "WEEKNUM": ("T0", "EXTENDED-SQL"),
    "WINDOW": ("T7", "N/A"),
    "XIRR": ("T1", "REFUSE"),
    "XNPV": ("T6", "QUERY"),
    "YEAR": ("T0", "PORTABLE"),
    "YEARFRAC": ("T0", "REFUSE"),
    "YIELD": ("T1", "REFUSE"),
    "YIELDDISC": ("T0", "REFUSE"),
    "YIELDMAT": ("T1", "REFUSE"),
}

_SPEC_GAP_FEATURES = {
    "window-measure": "window measures (time intelligence)",
    "filter-context": "filter-context semantics",
    "filter-modifier": "filter-context semantics",
    "table-expression": "table expressions",
    "order-semantics": "ordering semantics",
    "lateral-join": "lateral joins",
    "rank-measure": "ranking over measures",
    "federated-measure": "measures over external models",
    "subquery": "subqueries in expressions",
    "virtual-relationship": "virtual relationships",
    "hierarchy": "parent-child hierarchies",
    "relationship-traversal": "a field reached through a relationship (joins are left to the tool)",
    "hyperbolic-functions": "hyperbolic functions",
    "rounding-to-significance": "rounding to a multiple of a significance",
    "row-count-grain": "a row count with a defined grain",
}

# Refusals whose reason is not the one of their tier. EARLIER and EARLIEST read a
# row context outside the current one (the outer one, or the outermost), which only
# nested row iteration such as a calculated column inside an iterator has; a measure
# has none, so they have nothing to translate to.
_REFUSE_BY_FUNCTION = {
    "EARLIER": "refers to an outer row context, which a measure does not have",
    "EARLIEST": "refers to the outermost row context, which a measure does not have",
    "LTRIM": "has no page in the DAX function reference (its URL returns 404), so there is "
    "no DAX behaviour to translate",
    "RTRIM": "has no page in the DAX function reference (its URL returns 404), so there is "
    "no DAX behaviour to translate",
    "ATAN2": "has no page in the DAX function reference (its URL returns 404), so there is "
    "no DAX behaviour to translate",
}

_REFUSE_BY_TIER = {
    "T5": "depends on the filter context, which has no declaration-scoped OSSIE_SQL_2026 form",
    "T6": "operates on tables, which a metric expression cannot express",
    "T7": "is not part of a portable semantic model",
}


def classify(name):
    """Return ``(tier, verdict)`` for a DAX function name, or None if it is unknown."""
    return CATALOG.get(name.upper())


def refusal_reason(name):
    """Explain, for a DAX function the translator does not emit, why it is refused."""
    entry = classify(name)
    if entry is None:
        return f"'{name}' is not a DAX function known to the translator"
    tier, verdict = entry
    function = name.upper()
    if verdict in ("PORTABLE", "PORTABLE+RULE"):
        return f"{function} has an exact OSSIE_SQL_2026 form that is not translated yet"
    if verdict == "EXTENDED-SQL":
        return f"{function} has no exact equivalent among the OSSIE_SQL_2026 functions"
    if verdict == "QUERY":
        return f"{function} returns a table; calculated tables are not metric expressions"
    if verdict.startswith("SPEC-GAP("):
        feature = verdict[len("SPEC-GAP(") : -1]
        described = _SPEC_GAP_FEATURES.get(feature, feature)
        return (
            f"{function} needs {described}, which the Apache Ossie specification "
            "does not define yet"
        )
    if verdict == "N/A":
        return f"{function} is not part of a portable semantic model"
    detail = _REFUSE_BY_FUNCTION.get(function) or _REFUSE_BY_TIER.get(
        tier, "has no faithful OSSIE_SQL_2026 equivalent"
    )
    return f"{function} {detail}"
