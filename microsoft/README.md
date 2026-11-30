Apache Ossie Microsoft Converter
Converts between a Microsoft Power BI / Fabric semantic model and an Apache Ossie (OSI) semantic model. Power BI output is available as either a TMSL model.bim mapping or a TMDL document. Experimental PBIT packaging can also place the exported model into a caller-supplied blank Power BI Desktop template. The conversion is offline and requires no Power BI or Fabric connection.

The converter targets Ossie 0.3.0.dev0. Vendor-specific state is stored in nonportable_extensions entries whose data values are structured objects, not JSON-encoded strings. To migrate an older document, update version, rename custom_extensions to nonportable_extensions at every level, and parse each JSON-encoded data value into an object. Flat inputs with legacy custom_extensions or string-valued Power BI extension data are rejected on export.

Microsoft tests use a snapshot of the 0.3 schema from apache/ossie at aa500d3. Microsoft CI checks the snapshot and validates output with that revision's validator. The shared Ossie submodule remains on 0.2 for converters that have not migrated; cross-converter interoperability with those converters requires a spec migration.

Power BI imports write one flat Ossie model with name, datasets, relationships, and metrics at the root alongside version. Power BI exports also accept an Ossie 0.1.1 document with one model in a semantic_model array, as returned by Snowflake Semantic Views. This version-specific compatibility path normalizes legacy extensions before export. It accepts the 0.1.1 schema's vendor_name/data properties and vendor/content aliases retained for older caller inputs. The test fixture is synthetic and uses the schema's names. Root dialects and vendors declarations are discarded with warnings, and malformed extension entries raise a conversion error. Split documents containing multiple models into separate files. Because the Ossie schema requires at least one dataset, importing a Power BI model fails explicitly when every table is malformed or excluded from the vendor-neutral model.

Installation
cd microsoft
uv sync
Optional TOM validation and TMDL serialization
Microsoft's Tabular Object Model (TOM) can load and structurally validate exported model.bim files, serialize them to canonical TMDL, and read a split TMDL Power BI project back into TMSL, entirely offline. It is deliberately optional because TOM is proprietary Microsoft-licensed software. TMSL conversion remains independent of .NET.

uv sync --extra tom
uv run python scripts/restore_tom.py
The restore script pins Microsoft.AnalysisServices from NuGet and writes its assemblies under the ignored .tom/ directory; no DLLs are committed. Then validate from Python:

from ossie_microsoft import validate_bim

result = validate_bim("model.bim")
result.raise_for_errors()
Set OSSIE_MICROSOFT_TOM_ASSEMBLIES when the assemblies live somewhere other than .tom/assemblies. The assemblies target net8.0 and are platform-neutral for offline validation, so this works on Linux, macOS and Windows; the only native payload in the package is the MSAL authentication broker, which offline validation never loads. This validation checks TMSL structure and object references. Offline TOM does not parse or validate DAX, including syntax, function names, arity, or column references, so use a separate DAX parser when that guarantee is required.

Optional live engine validation
The gap above is only fully closed by the engine itself: nothing offline compiles DAX the way Analysis Services does. validate_with_engine deploys a model to a Fabric workspace, refreshes it -- which is what actually compiles the DAX -- evaluates every table and measure, and then deletes it again.

from ossie_microsoft import validate_with_engine

result = validate_with_engine(
    bim,
    workspace="<workspace id>",
    fabric_token=...,   # scope https://api.fabric.microsoft.com
    powerbi_token=...,  # scope https://analysis.windows.net/powerbi/api
)
result.raise_for_errors()
Every partition is rewritten as an inline M literal of generated sample rows, so the refresh needs no gateway, lakehouse or stored credential; tables, columns, relationships and measures are otherwise untouched, so what the engine compiles is the DAX the converter produced.

This is the only validation in this package that leaves the local machine. It creates real items in a real workspace and consumes capacity, so it is opt-in, it is not part of the default test run, and it is deliberately not wired into CI.

One behaviour is worth knowing: a measure whose DAX fails to compile is dropped from the deployed model, so referencing it by name returns no rows rather than an error. The validator re-evaluates the expression inline to recover the real diagnostic, because a silent empty result is exactly the failure mode this package exists to prevent.

Usage
Command line
ossie-microsoft import -i model.bim  -o model.yaml   # Power BI -> Apache Ossie
ossie-microsoft export -i model.yaml -o model.bim    # Apache Ossie -> Power BI
Power BI projects saved as split TMDL can be imported too. Pass a .pbip file, a semantic model folder that contains definition/, or that definition folder. The project root is not an input. A .pbip is followed through datasetReference.byPath. byConnection is not supported. It needs the optional TOM setup. Importing model.bim does not, and a project stored as TMSL (a semantic model folder with model.bim instead of definition/, or a .pbip that points at one) is read through that model.bim. A folder with both is refused as ambiguous, even if definition/ is empty or missing database.tmdl. Passing model.bim or a valid definition/ folder directly selects that format without checking for the other in its parent.

Every .tmdl file under definition/ (outside hidden folders such as .pbi/) is passed to TOM, which merges partial declarations of one object across files and reports real conflicts; the loaded files are logged at debug level on the ossie_microsoft logger. The report path in the .pbip and its byPath must stay inside the project folder.

ossie-microsoft import -i "Report.pbip" -o model.yaml
ossie-microsoft import -i "Report.SemanticModel" -o model.yaml
ossie-microsoft import -i "Report.SemanticModel/definition" -o model.yaml
The existing --translate-dax option also applies to these project inputs. It is off by default, preserving DAX expressions unless translation is requested.

TOM ignores a ref table whose file is missing, and it does so without a warning.

With no -o, text results are written to stdout. PBIT and PBIP exports require an output path.

Everything the converter could not carry across faithfully is reported on stderr:

$ ossie-microsoft import -i model.bim -o model.yaml
[model] row-level security roles ('roles') has no Apache Ossie counterpart; preserved
in the Power BI stash for round trip, but not represented in the Apache Ossie document
[table 'Sales' measure 'Total Sales'] a KPI ('kpi') has no Apache Ossie counterpart; ...
3 construct(s) could not be converted faithfully; see the messages above.
Flag	Effect
--strict	exit non-zero if anything could not be converted faithfully
-q, --quiet	suppress the report
--translate-dax	import only: also translate DAX measures to OSSIE_SQL_2026 where the translation is exact (off by default)
--strict exits non-zero when the converter reports a construct it could not represent. It does not check that every TMDL ref has a definition, or validate DAX expressions. Missing input files and invalid TMDL still fail the command. When a text/PBIP conversion produces warnings, output is still written so the result can be inspected. PBIT with --strict instead refuses publication on conversion warnings, leaving any existing output unchanged. Both flags are accepted before or after the subcommand.

Template-backed PBIT export (experimental)
This feature replaces only DataModelSchema in a user-supplied, Desktop-exported blank-report .pbit. It does not construct an archive shell from scratch, generate visuals, upgrade compatibility levels, repair a BIM, or create a PBIX. All other parts retain their uncompressed bytes; part order, compression methods, timestamps, attributes and comments are preserved. ZIP offsets, sizes and checksums are rebuilt, so the archive itself is not byte-identical.

# Apache Ossie YAML -> model -> PBIT; refuse lossy conversion before publication
ossie-microsoft export -i model.yaml --pbit \
  --template blank-desktop.pbit -o model.pbit --strict

# Package an existing, separately validated TMSL model without reconverting it
ossie-microsoft export -i model.bim --pbit \
  --template blank-desktop.pbit -o model.pbit
--pbit and --pbip are mutually exclusive. --template is valid only with --pbit. Binary output never goes to stdout. Successful packaging prints the path and a Desktop-acceptance reminder; that reminder is not counted as semantic loss. --quiet suppresses conversion-loss reporting, not errors or this status message. Packaging errors always fail, even without --strict.

Preparing the shell: start with a clean Power BI Desktop report, remove queries, visuals, filters, bookmarks and model diagram nodes, then use File > Export > Power BI template. Retain the Desktop version and export settings alongside your own acceptance evidence. The tool checks the supported structure; it cannot establish that a file really originated in Desktop. Do not rename a PBIX or strip unsupported parts to bypass validation.

The initial supported profile is deliberately narrow:

The eight required parts are Version, [Content_Types].xml, DataModelSchema, DiagramLayout, Report/Layout, Settings, Metadata and Connections. Static assets under Report/StaticResources/ and their directory records may also be retained. Other parts, including DataModel, DataMashup, SecurityBindings, linguistic schemas and PBIR report definitions, are refused.
The legacy Report/Layout is either empty or UTF-16LE JSON with blank pages. Visuals, filters, bookmarks, model references and unsupported layout properties are refused rather than silently removed. Embedded JSON configurations are inspected too. Diagrams must have no table nodes. Connection lists, query-name mappings and auto-created relationship mappings must be empty.
DataModelSchema, layout, settings, diagram and metadata JSON use UTF-16LE; connections and the content-type manifest use UTF-8. The model's original UTF-16LE BOM convention is retained. The shell's format version is copied, not fabricated. The replacement compatibility level cannot exceed the shell's.
Duplicate JSON properties, nonfinite JSON values, unsafe/duplicate ZIP names, encrypted entries, unsupported compression, malformed manifests and corrupt parts are rejected. Only stored/deflated ZIP entries are supported. The shell has a 256 MiB total uncompressed-size limit; the replacement model has a separate 256 MiB UTF-16LE size limit.
Unsupported shell variants need a reviewed format-specific implementation and acceptance evidence; there is no force/bypass option. The output must be a distinct .pbit path. Input/template aliases, including symlinks and hard links, cannot be overwritten. A completed archive replaces the output atomically; validation, copy or replacement failure leaves existing output intact and removes temporary files.

The library has no TOM/.NET or backend-application dependency:

from ossie_microsoft import write_pbit_from_bim, write_pbit_template

write_pbit_from_bim("model.bim", "model.pbit", template="blank-desktop.pbit")
# A parsed TMSL database mapping is accepted instead of the BIM path.

# Use the existing exporter, including its normal source options and loss reporting.
write_pbit_template(
    ossie_yaml,
    "model.pbit",
    template="blank-desktop.pbit",
    source={"workspaceId": "<workspace-id>", "itemId": "<item-id>"},
)
Library callers can promote UserWarning to an exception to prevent publication when Ossie conversion reports loss. Packaging an existing BIM checks its JSON envelope and table names, not all TMSL properties, DAX/M correctness, credentials or source availability. Neither API adds credentials or executes source queries. It preserves model definitions exactly, including partitions, expressions, relationships, roles, annotations and culture metadata. Templates and model definitions can still contain sensitive literals/metadata; this is not a sanitizer. Use only a trusted, non-sensitive shell and model suitable for the recipient.

Acceptance gate: these checks and the synthetic archive tests do not certify Desktop compatibility or refreshability. Microsoft's template documentation documents Desktop export, not a supported public archive-authoring API. Before shipping generated files, open them in the intended Windows Desktop version, confirm there is no repair prompt, supply parameters/credentials, refresh and check tables, types, calculated columns, measures, relationships and representative numerical results. Record the Desktop version, shell/model/output hashes and results, then save/reopen the report. Source-provider support and numerical parity remain separate from packaging. No Desktop acceptance run or maintainer approval is implied by this contribution.

Library
import json

import yaml

from ossie_microsoft import (
    convert_ossie_to_semantic_model,
    convert_semantic_model_to_ossie,
    import_powerbi_project,
)

with open("model.bim", encoding="utf-8-sig") as fh:
    ossie_yaml = convert_semantic_model_to_ossie(json.load(fh))

bim = convert_ossie_to_semantic_model(
  ossie_yaml,
  source={"workspaceId": "<workspace-id>", "itemId": "<item-id>"},
)

# TMDL is returned as a single document, with every object nested inline.
tmdl = convert_ossie_to_semantic_model(ossie_yaml, output_format="TMDL")
print(tmdl)

# The import direction also accepts model.bim JSON text or a TMDL document.
ossie_yaml = convert_semantic_model_to_ossie(tmdl)

ossie_yaml = import_powerbi_project("Report.pbip")
# Optionally translate supported DAX measures to SQL, keeping DAX as a fallback.
ossie_yaml = import_powerbi_project("Report.pbip", translate_dax=True)
output_format accepts "TMSL" (the default) or "TMDL", case-insensitively. convert_semantic_model_to_ossie accepts a parsed model.bim mapping, model.bim JSON text, or a single TMDL document as text. TMDL input and output require the optional TOM setup described above.

Each report is emitted twice, because the two channels answer different questions:

a UserWarning, so warnings.simplefilter("error") gives a hard, programmatic guarantee that a conversion was lossless;
a record on the ossie_microsoft logger, for applications that consume a log rather than installing warning filters.
import logging

logging.getLogger("ossie_microsoft").addHandler(logging.StreamHandler())
Mapping
Power BI (TMSL)	Apache Ossie
name / model.description	name / description
model.tables[]	datasets[]
table partition source (entity, m, query, calculated)	dataset.source
table.columns[]	dataset.fields[]
column.sourceColumn	field expression (ANSI_SQL dialect)
calculated column.expression	field expression (DAX dialect)
column.dataType	field datatype
column.isKey / column.isUnique	primary_key / unique_keys
temporal dataType or dataCategory: Time	field.dimension.is_time
table.measures[]	metrics[] (DAX dialect)
model.relationships[]	relationships[]
everything else	nonportable_extensions (vendor POWER_BI, object-valued data)
Design rule: expressions are never rewritten
Power BI evaluates DAX. Apache Ossie field expressions are usually SQL. The two languages do not share an evaluation model — DAX aggregates resolve against a filter context that has no SQL equivalent — so this converter only translates a narrow set of unambiguous expressions and retains their original dialect and text in annotations.

Concretely:

A Power BI measure becomes a metric with a DAX dialect expression, not a SQL one. With the opt-in --translate-dax, a measure whose translation is exact also gets an OSSIE_SQL_2026 expression, with the DAX kept beside it (see below).
On export, a metric becomes a measure from DAX or a supported SQL-to-DAX translation. Untranslatable SQL gets a warning and an annotated BLANK() measure.
A field expression becomes a TMSL sourceColumn only when it is a plain column reference, which is exactly what sourceColumn means. SQL concatenation can become a calculated column; other computed SQL is reported and emitted as an annotated BLANK() column. (A sourceColumn the source query spells with spaces, a hyphen or a leading digit is preserved and replayed verbatim.)
The reason is that a partial rewrite fails silently. An unrecognized function passed through unchanged, a CAST quietly dropped, or an aggregate distributed across a join all produce a model that loads and returns a number — just the wrong number. Unsupported translations therefore produce warnings and BLANK() placeholders, not guessed formulas.

For expressions outside the supported subset, author the intended result into the DAX dialect before exporting.

Losslessness
Nothing is discarded silently. The converter follows the two rules in the repository README.md:

Preserve. Every TMSL property the Apache Ossie mapping does not consume — annotations, partitions, hierarchies, roles, perspectives, cultures, query groups, format strings, display folders, KPIs, cross-filter behaviour, relationship cardinalities, rowNumber columns — is stored in a versioned object in a POWER_BI nonportable_extensions entry, alongside excluded tables, measures without expressions, and skipped relationships. This is a deny-list, not an allow-list: a TMSL property this converter has never heard of is preserved too, rather than silently dropped. The export direction replays it all, so a model.bim converted to Apache Ossie and back is the same model, including explicitly serialized default values such as active relationships and false column key flags, and the original whitespace in DAX expressions. An authored Apache Ossie metric takes precedence over a preserved measure with the same final table and name.

Report. Anything that genuinely cannot be represented raises a UserWarning naming the object and the reason. Callers who need a hard guarantee can escalate:

import warnings

with warnings.catch_warnings():
    warnings.simplefilter("error")
    ossie_yaml = convert_semantic_model_to_ossie(bim)  # raises if anything is lost
A model that uses no Power BI-specific features converts to clean, vendor-neutral Apache Ossie with no nonportable_extensions at all.

Data type notes
TMSL's dataType vocabulary is the Tabular Object Model DataType enum. It has no date-only, time-only or timezone-aware member: every temporal value is stored as dateTime.

TMSL	Apache Ossie	Note
string	String	
int64	Integer	64-bit in the model, but report visuals are only exact to 2^53 − 1
decimal	Decimal	"Fixed Decimal Number": exact, 19 digits, 4 after the point
double	Float	"Decimal Number": 64-bit floating point, approximate
boolean	Boolean	
dateTime	DateTime, or Date when the format string has no time part	
binary, variant	Opaque	no portable equivalent; reported
automatic, unknown	(omitted)	the engine has not resolved a type
Consequences worth knowing:

Date-only intent lives in the format string. A dateTime column formatted with only date tokens is imported as Date; an exported Date field gets a date-only format string back. Quoted literals and backslash escapes are stripped before tokens are detected, so the h in "month" mmm yyyy is display text, not an hour token. Note also that in these VBA-style format strings m means month unless it directly follows an hour token, which is why minutes are written n.
Time and DateTimeTz do not survive export. They collapse onto dateTime, gaining a date part or losing a UTC offset respectively. Both cases are reported.
double is not Decimal. Mapping Power BI's approximate "Decimal Number" onto an exact decimal type would overstate its precision.
Values outside years 1900–9999 are outside the Power BI dateTime range, and time is stored at 1/300 second (about 3.33 ms) granularity.
Constructs with no equivalent
These are reported rather than approximated, in either direction:

Construct	Why
Inactive relationships	Apache Ossie has no inactive-join concept; keeping one would misrepresent the join graph
Many-to-many relationships	Apache Ossie relationships are many-to-one or one-to-one
Composite relationships	A TMSL relationship joins exactly one column pair
Composite primary/unique keys	TMSL marks a single key column per table
Opaque fields	Power BI has no untyped data type
Other vendors' nonportable_extensions	not interpretable by Power BI
On import, private tables, calculation groups, auto-generated date tables (LocalDateTable_*, DateTableTemplate_*) and rowNumber columns are left out of the vendor-neutral model — they are Power BI implementation details — but preserved in the stash so export restores them. One-to-many relationships are flipped so the many side is from, and the original orientation and cardinalities are recorded.

A data type with no portable equivalent (binary, variant, automatic, unknown) is also kept in the stash, so the export restores the original TMSL type rather than guessing one from the portable model.

On export, a dataset whose Power BI partition was not preserved gets a Direct Lake partition for a table source, or an import partition for a query source. Direct Lake connection details come from the optional source argument.

Preserved, but not modelled
These Power BI constructs survive a round trip in the stash, so nothing is lost when the destination is Power BI again. But Apache Ossie has no way to express them, so they are invisible to any other consumer of the document — and each one is reported on import.

Level	Construct
Model	row-level security roles, perspectives, translations/cultures, shared Power Query expressions and parameters, data sources, query groups
Table	hierarchies, calculation groups, incremental refresh policies, detail rows definitions
Column	date table variations, sort-by-column
Measure	KPIs, detail rows definitions
Purely presentational properties (isHidden, displayFolder, formatString) are preserved just as faithfully but are not reported: a warning on every cosmetic property would bury the ones that matter.

In the other direction, Apache Ossie's ai_context is stored in an OssieAIContext annotation. On import, a JSON object in this annotation becomes structured ai_context only when its known properties have the types required by the Ossie schema; other text, including JSON arrays, remains a string. A label has no TMSL equivalent and is reported as dropped.

SQL metric expressions
Power BI evaluates a measure only as DAX, so an Apache Ossie metric written in SQL has to be translated. The converter translates a deliberately narrow, unambiguous set: a single aggregate over one unqualified column, plus COUNT(*).

Apache Ossie (SQL)	Power BI (DAX)
SUM(x) / MIN(x) / MAX(x)	SUM('T'[X]) and so on
COUNT(x)	COUNTA('T'[X])
AVG(x)	AVERAGE('T'[X])
COUNT(DISTINCT x)	DISTINCTCOUNTNOBLANK('T'[X])
COUNT(*)	COUNTROWS('T')
STDDEV(x) / STDDEV_SAMP(x)	STDEV.S('T'[X])
STDDEV_POP(x)	STDEV.P('T'[X])
VARIANCE(x) / VAR_SAMP(x)	VAR.S('T'[X])
VAR_POP(x)	VAR.P('T'[X])
MEDIAN(x)	MEDIAN('T'[X])
Two of these are not the same-named DAX function, because DAX treats BLANK differently from SQL's NULL. SQL COUNT(x) counts non-NULL values of any type, but DAX COUNT documents TRUE/FALSE columns as unsupported, so COUNTA is the faithful equivalent. SQL COUNT(DISTINCT x) excludes NULL, but DAX DISTINCTCOUNT counts BLANK as a distinct value and so is off by one on any nullable column; DISTINCTCOUNTNOBLANK is the equivalent. Both match the mapping table in core-spec/expression_language.md.

Two further differences are deliberately left in place, because both fail visibly rather than returning a quietly wrong number. SQL COUNT returns 0 over an empty set where DAX returns BLANK -- coercing to 0 would defeat Power BI's convention of hiding empty rows in a visual. And the DAX deviation and variance functions raise an error when fewer than two non-blank rows remain, where SQL yields NULL or 0.

ANSI_SQL, OSSIE_SQL_2026, SNOWFLAKE, DATABRICKS and BIGQUERY expressions are parsed; MDX, TABLEAU and MAQL are not SQL and are not attempted. For multi-dialect expressions, export prefers DAX, then the portable sql form (read as OSSIE_SQL_2026), then an ANSI_SQL entry, then an OSSIE_SQL_2026 entry, then another readable SQL dialect. The sql form ranks above the dialects entries because the spec makes it the primary form, so a stale ANSI_SQL copy next to an edited sql is not exported. It does not try another dialect after a selected expression fails translation: the failure is reported and the original expression is retained in annotations rather than assuming independently authored alternatives are equivalent.

Note that DAX has no bare column reference, so a translation is only possible when the column resolves to exactly one field in exactly one dataset. A name that appears in two datasets is treated as untranslatable rather than guessed at.

What is not translated
Everything outside the supported translator shapes is reported and emitted as BLANK(), not approximated: for example, SUM(a + b), CASE, and window and filtered aggregates. Division of supported aggregates and qualified references to modelled fields can translate when their source columns resolve unambiguously.

A calculated field whose expression is not already DAX is only translated for unambiguous string concatenation. Other expressions become annotated BLANK() columns. These placeholders are not correct computed values: review converter warnings and supply a DAX expression before using the exported model for analysis.

DAX measures (opt-in --translate-dax)
By default an imported measure keeps only its DAX. With --translate-dax, the import also translates a measure to OSSIE_SQL_2026 when the translation is exact, and keeps the original DAX as a second dialect, so nothing is lost and Power BI export still uses the DAX. A measure that cannot be translated exactly stays DAX only, with a warning that names the reason.

Translated: SUM, AVERAGE, MIN, MAX, COUNTA and DISTINCTCOUNTNOBLANK over one Table[Column]; DIVIDE(a, b); +, - and * between them (with DAX's BLANK rules: BLANK + 5 is 5, BLANK + BLANK is BLANK); / by a non-zero literal; references to other measures; VAR / RETURN; and logic: IF, SWITCH(TRUE, ...), COALESCE, BLANK(), ISBLANK, TRUE / FALSE, AND / OR / NOT, and comparisons (DAX compares a BLANK number as 0, so BLANK = 0 is TRUE; strict == does not); and math functions (ABS, SQRT, POWER, LOG, INT, TRUNC, MOD, QUOTIENT, trigonometry, ...) when their argument can never be BLANK, for example ABS(COALESCE([Sales], 0)), since what they return for BLANK is not documented. Arithmetic, comparisons and conditions take only numbers: SUM, AVERAGE, MIN and MAX count as numbers when their column's datatype is numeric, so MAX('Sales'[ShipDate]) > MAX('Sales'[OrderDate]) (dates) or a column without a datatype stays DAX. ROUND is not translated: DAX rounds ties half away from zero, which the spec's ROUND does not guarantee. Every other DAX function is refused with a reason from a per-function registry, for example:

[table 'Sales' measure 'YTD'] DAX measure kept as-is; not translated to OSSIE_SQL_2026
(TOTALYTD needs window measures (time intelligence), which the Apache Ossie
specification does not define yet)
_dax_to_sql.py documents each rule and each refusal.

Testing
cd microsoft
uv run ruff check .
uv run pytest --cov
Coverage is enforced at 95%. The converter's contract is that every lossy branch reports itself, and an unexercised branch is an unproven report.

Roadmap
An end-to-end smoke test that deploys emitted TMSL to an Analysis Services instance, so the output is validated by the engine itself and not only by these tests.
