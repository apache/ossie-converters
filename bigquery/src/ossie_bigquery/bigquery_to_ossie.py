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

"""Import BigQuery Property Graph DDL into an Ossie semantic model.

The importer is deliberately offline. It reads one ``CREATE PROPERTY GRAPH``
statement and maps its table definitions into Ossie datasets, relationships,
fields, and dataset-scoped metrics. BigQuery-only expressions stay tagged with
the ``BIGQUERY`` dialect so they are not mistaken for portable SQL.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import dataclass, field

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.dialects import BigQuery
from sqlglot.errors import ParseError, TokenError


OSSIE_VERSION = "0.3.0.dev0"
_NULL_SENSITIVE_FUNCTIONS = {"COALESCE", "IFNULL", "NVL", "IF"}
_MEASURE_AGGREGATES = {"SUM", "AVG", "COUNT", "MIN", "MAX", "AGG"}


class BigQueryConversionError(Exception):
    """Raised when a BigQuery Property Graph DDL cannot be imported."""


@dataclass(frozen=True)
class _Property:
    name: str
    expression: str
    is_measure: bool = False
    description: str | None = None
    synonyms: tuple[str, ...] = ()
    extensions: tuple[tuple[str, str], ...] = ()
    has_unknown_options: bool = False


@dataclass
class _PropertyGroup:
    label: str
    properties: list[_Property] = field(default_factory=list)
    all_columns: bool = False
    excluded_columns: tuple[str, ...] = ()
    no_properties: bool = False


@dataclass
class _Element:
    table: str
    table_raw: str
    name: str
    key: list[str] | None = None
    groups: list[_PropertyGroup] = field(default_factory=list)
    is_edge: bool = False
    source_columns: list[str] | None = None
    source_node: str | None = None
    source_node_columns: list[str] | None = None
    destination_columns: list[str] | None = None
    destination_node: str | None = None
    destination_node_columns: list[str] | None = None
    label_options: dict = field(default_factory=dict)

    @property
    def properties(self):
        """Return declared properties, keeping the first identical definition."""
        result = {}
        for group in self.groups:
            for prop in group.properties:
                key = prop.name.casefold()
                previous = result.get(key)
                if previous and previous.is_measure != prop.is_measure:
                    raise BigQueryConversionError(
                        f"Element '{self.name}' defines both a field and a measure "
                        f"named '{prop.name}'"
                    )
                if previous and previous != prop:
                    raise BigQueryConversionError(
                        f"Element '{self.name}' defines property '{prop.name}' "
                        "differently in more than one label"
                    )
                result[key] = prop
        return result

    @property
    def has_unknown_properties(self):
        return any(group.all_columns for group in self.groups)

    @property
    def has_own_properties(self):
        return any(group.properties or group.all_columns for group in self.groups)


class _DdlParser:
    """Read the structural subset of BigQuery CREATE PROPERTY GRAPH DDL."""

    def __init__(self, source):
        self.source = source
        try:
            self.tokens = BigQuery().tokenize(source)
        except TokenError as error:
            raise BigQueryConversionError(f"Invalid BigQuery DDL: {error}") from error
        self.index = 0

    def peek(self, offset=0):
        position = self.index + offset
        return self.tokens[position] if position < len(self.tokens) else None

    @staticmethod
    def _is(token, word):
        return token is not None and token.text.upper() == word

    def take(self):
        token = self.peek()
        if token is None:
            raise BigQueryConversionError("Unexpected end of BigQuery DDL")
        self.index += 1
        return token

    def accept(self, word):
        if self._is(self.peek(), word):
            self.index += 1
            return True
        return False

    def expect(self, word):
        if not self.accept(word):
            found = self.peek().text if self.peek() else "end of input"
            raise BigQueryConversionError(
                f"Expected '{word}' in BigQuery DDL, found '{found}'"
            )

    def identifier(self, context):
        first = self.take()
        if first.token_type.name not in {"IDENTIFIER", "VAR"}:
            raise BigQueryConversionError(
                f"Expected {context} identifier, found '{first.text}'"
            )
        parts = [first.text]
        last = first
        while self.peek():
            token = self.peek()
            if token.token_type.name == "DASH":
                parts.append(self.take().text)
                last = self.take()
            elif token.token_type.name == "DOT":
                parts.append(self.take().text)
                last = self.take()
            elif last.token_type.name == "NUMBER" and last.text.endswith("."):
                last = self.take()
            else:
                break
            if last.token_type.name not in {"IDENTIFIER", "VAR", "NUMBER"}:
                raise BigQueryConversionError(
                    f"Expected {context} identifier after '.', found '{last.text}'"
                )
            parts.append(last.text)
        return "".join(parts), self._raw([first, last])

    def element_alias(self):
        """Read an alias from DDL, including BigQuery's unquoted table paths."""
        start = self.index
        clause_words = {
            "KEY",
            "SOURCE",
            "DESTINATION",
            "LABEL",
            "DEFAULT",
            "NO",
            "PROPERTIES",
        }
        while self.peek():
            token = self.peek()
            is_clause = (
                token.token_type.name in {"VAR", "IDENTIFIER", "ALIAS"}
                and token.text.upper() in clause_words
            )
            if is_clause or token.token_type.name in {
                "COMMA",
                "R_PAREN",
                "SEMICOLON",
            }:
                break
            self.take()
        if self.index == start:
            raise BigQueryConversionError("Expected an element alias after AS")
        return _last_path_part(self._raw(self.tokens[start:self.index]))

    def _raw(self, tokens):
        if not tokens:
            return ""
        return self.source[tokens[0].start:tokens[-1].end + 1]

    def parenthesized(self):
        """Consume balanced parentheses and return their tokens and source text."""
        opening = self.take()
        if opening.token_type.name != "L_PAREN":
            raise BigQueryConversionError("Expected '(' in BigQuery DDL")
        depth = 1
        inner = []
        while self.peek():
            token = self.take()
            if token.token_type.name == "L_PAREN":
                depth += 1
            elif token.token_type.name == "R_PAREN":
                depth -= 1
                if depth == 0:
                    return inner, self.source[opening.end + 1:token.start]
            inner.append(token)
        raise BigQueryConversionError("Unclosed '(' in BigQuery DDL")

    def column_list(self):
        tokens, _ = self.parenthesized()
        parts = _split_tokens(tokens)
        names = []
        for part in parts:
            if len(part) != 1 or part[0].token_type.name not in {"IDENTIFIER", "VAR"}:
                raise BigQueryConversionError(
                    "Key and reference lists must contain column names only"
                )
            names.append(part[0].text)
        if not names:
            raise BigQueryConversionError("Key and reference lists cannot be empty")
        return names

    def parse(self):
        self.expect("CREATE")
        has_replace = self.accept("OR")
        if has_replace:
            self.expect("REPLACE")
        self.expect("PROPERTY")
        self.expect("GRAPH")
        has_if_not_exists = self.accept("IF")
        if has_if_not_exists:
            self.expect("NOT")
            self.expect("EXISTS")
        if has_replace and has_if_not_exists:
            raise BigQueryConversionError(
                "CREATE PROPERTY GRAPH cannot combine OR REPLACE with IF NOT EXISTS"
            )
        graph_name, _ = self.identifier("property graph")
        self.expect("NODE")
        self.expect("TABLES")
        nodes = self.element_list(is_edge=False)
        edges = []
        if self.accept("EDGE"):
            self.expect("TABLES")
            edges = self.element_list(is_edge=True)
        self.accept(";")
        if self.peek():
            raise BigQueryConversionError(
                "Expected one CREATE PROPERTY GRAPH statement; found additional DDL"
            )
        if not nodes:
            raise BigQueryConversionError("A property graph must define at least one node table")
        return graph_name, nodes, edges

    def element_list(self, is_edge):
        self.expect("(")
        elements = []
        while self.peek() and self.peek().token_type.name != "R_PAREN":
            elements.append(self.element(is_edge))
            if not self.accept(","):
                break
        self.expect(")")
        return elements

    def element(self, is_edge):
        table, table_raw = self.identifier("table")
        alias = None
        if self.accept("AS"):
            alias = self.element_alias()
        name = alias or _last_path_part(table)
        element = _Element(table, table_raw, name, is_edge=is_edge)

        if self.accept("KEY"):
            element.key = self.column_list()

        if is_edge:
            self.expect("SOURCE")
            self.expect("KEY")
            element.source_columns = self.column_list()
            self.expect("REFERENCES")
            element.source_node, _ = self.identifier("source node")
            if self.peek() and self.peek().token_type.name == "L_PAREN":
                element.source_node_columns = self.column_list()

            self.expect("DESTINATION")
            self.expect("KEY")
            element.destination_columns = self.column_list()
            self.expect("REFERENCES")
            element.destination_node, _ = self.identifier("destination node")
            if self.peek() and self.peek().token_type.name == "L_PAREN":
                element.destination_node_columns = self.column_list()

        self.property_groups(element)
        return element

    def property_groups(self, element):
        while self.peek():
            if self.accept("LABEL"):
                label, _ = self.identifier("label")
                self._label_options(element, label)
                group = self.optional_property_spec(label)
                element.groups.append(group)
                continue
            if self.accept("DEFAULT"):
                self.expect("LABEL")
                label = element.name
                self._label_options(element, label)
                group = self.optional_property_spec(label)
                element.groups.append(group)
                continue
            if self.accept("NO"):
                self.expect("PROPERTIES")
                element.groups.append(_PropertyGroup(element.name, no_properties=True))
                continue
            if self._is(self.peek(), "PROPERTIES"):
                element.groups.append(self.property_spec(element.name))
                continue
            break

        if not element.groups:
            # BigQuery includes every source column by default. DDL alone does
            # not reveal those columns, so the importer reports the limitation.
            element.groups.append(_PropertyGroup(element.name, all_columns=True))

    def optional_property_spec(self, label):
        if self._is(self.peek(), "PROPERTIES") or self._is(self.peek(), "NO"):
            return self.property_spec(label)
        return _PropertyGroup(label, all_columns=True)

    def _label_options(self, element, label):
        if not self.accept("OPTIONS"):
            return
        tokens, _ = self.parenthesized()
        options = _parse_options(tokens)
        if label.casefold() == element.name.casefold():
            element.label_options = {
                key: value for key, value in options.items() if key != "unknown"
            }
        else:
            warnings.warn(
                f"Label metadata on '{label}' is not represented in Ossie v1",
                UserWarning,
                stacklevel=3,
            )
        if options.get("unknown"):
            warnings.warn(
                f"Some label OPTIONS on '{element.name}' are not represented in Ossie v1",
                UserWarning,
                stacklevel=3,
            )

    def property_spec(self, label):
        if self.accept("NO"):
            self.expect("PROPERTIES")
            return _PropertyGroup(label, no_properties=True)
        self.expect("PROPERTIES")
        self.accept("ARE")
        if self.accept("ALL"):
            self.expect("COLUMNS")
            excluded = ()
            if self.accept("EXCEPT"):
                excluded = tuple(self.column_list())
            return _PropertyGroup(label, all_columns=True, excluded_columns=excluded)
        if self.peek() and self.peek().token_type.name == "L_PAREN":
            tokens, raw = self.parenthesized()
            properties = [_parse_property(part, self.source) for part in _split_tokens(tokens)]
            return _PropertyGroup(label, properties=properties)
        raise BigQueryConversionError(
            "Expected a property list or ALL COLUMNS after PROPERTIES"
        )


def _split_tokens(tokens):
    """Split tokens on commas outside parentheses and array brackets."""
    result = []
    current = []
    parens = 0
    brackets = 0
    for token in tokens:
        kind = token.token_type.name
        if kind == "COMMA" and parens == 0 and brackets == 0:
            if not current:
                raise BigQueryConversionError("Unexpected empty item in BigQuery DDL")
            result.append(current)
            current = []
            continue
        if kind == "L_PAREN":
            parens += 1
        elif kind == "R_PAREN":
            parens -= 1
        elif kind in {"L_BRACKET", "ARRAY_START"}:
            brackets += 1
        elif kind in {"R_BRACKET", "ARRAY_END"}:
            brackets -= 1
        current.append(token)
    if current:
        result.append(current)
    elif result:
        raise BigQueryConversionError("Unexpected trailing comma in BigQuery DDL")
    return result


def _top_level_word(tokens, word):
    parens = 0
    brackets = 0
    for index, token in enumerate(tokens):
        kind = token.token_type.name
        if (
            parens == 0
            and brackets == 0
            and kind in {"VAR", "IDENTIFIER", "ALIAS"}
            and token.text.upper() == word
        ):
            return index
        if kind == "L_PAREN":
            parens += 1
        elif kind == "R_PAREN":
            parens -= 1
        elif kind in {"L_BRACKET", "ARRAY_START"}:
            brackets += 1
        elif kind in {"R_BRACKET", "ARRAY_END"}:
            brackets -= 1
    return None


def _raw_tokens(tokens, source):
    if not tokens:
        return ""
    return source[tokens[0].start:tokens[-1].end + 1]


def _parse_property(tokens, source):
    if not tokens:
        raise BigQueryConversionError("Empty property definition")

    is_measure = tokens[0].text.upper() == "MEASURE"
    if is_measure:
        inner_start = next(
            (index for index, token in enumerate(tokens) if token.token_type.name == "L_PAREN"),
            None,
        )
        if inner_start is None:
            raise BigQueryConversionError("MEASURE must be followed by an expression in parentheses")
        depth = 0
        inner_end = None
        for index in range(inner_start, len(tokens)):
            kind = tokens[index].token_type.name
            if kind == "L_PAREN":
                depth += 1
            elif kind == "R_PAREN":
                depth -= 1
                if depth == 0:
                    inner_end = index
                    break
        if inner_end is None:
            raise BigQueryConversionError("Unclosed MEASURE expression")
        expression = _raw_tokens(tokens[inner_start + 1:inner_end], source)
        remainder = tokens[inner_end + 1:]
        if not remainder or remainder[0].text.upper() != "AS":
            raise BigQueryConversionError("A measure property requires an AS name")
        remainder = remainder[1:]
        expression_tokens = []
    else:
        expression_tokens = tokens
        remainder = []
        expression = ""

    alias_index = _top_level_word(expression_tokens, "AS") if not is_measure else None
    options_index = _top_level_word(expression_tokens, "OPTIONS") if not is_measure else None
    if is_measure:
        options_index = _top_level_word(remainder, "OPTIONS")
        name_tokens = remainder if options_index is None else remainder[:options_index]
        option_tokens = [] if options_index is None else remainder[options_index:]
    else:
        stops = [index for index in (alias_index, options_index) if index is not None]
        expression_end = min(stops) if stops else len(expression_tokens)
        expression = _raw_tokens(expression_tokens[:expression_end], source)
        if alias_index is None:
            if options_index is not None:
                name_tokens = []
            else:
                name_tokens = []
        else:
            next_end = options_index if options_index is not None else len(expression_tokens)
            name_tokens = expression_tokens[alias_index + 1:next_end]
        if options_index is not None:
            remainder = expression_tokens[options_index:]
        option_tokens = remainder if options_index is not None else []

    options = _property_options(option_tokens)
    if not expression.strip():
        raise BigQueryConversionError("Property expression cannot be empty")

    if name_tokens:
        if len(name_tokens) != 1 or name_tokens[0].token_type.name not in {"IDENTIFIER", "VAR"}:
            raise BigQueryConversionError("Property alias must be one identifier")
        name = name_tokens[0].text
    else:
        parsed = _parse_sql(expression, "property")
        if not isinstance(parsed, exp.Column) or parsed.table or parsed.db or parsed.catalog:
            raise BigQueryConversionError(
                "A computed property requires an explicit AS name"
            )
        name = parsed.name

    parsed = _parse_sql(expression, f"property '{name}'")
    if not is_measure and any(
        isinstance(node, (exp.Agg, exp.AggFunc, exp.Select, exp.Subquery, exp.Window))
        for node in parsed.walk()
    ):
        raise BigQueryConversionError(
            f"Property '{name}' must use a row-level expression; "
            "aggregate expressions belong inside MEASURE()"
        )
    if is_measure:
        _validate_measure_expression(name, parsed)

    normalized = parsed.sql(dialect="bigquery")
    return _Property(
        name=name,
        expression=normalized,
        is_measure=is_measure,
        description=options.get("description"),
        synonyms=tuple(options.get("synonyms", ())),
        extensions=tuple(options.get("extensions", ())),
        has_unknown_options=options.get("unknown", False),
    )


def _property_options(tokens):
    if not tokens:
        return {}
    if tokens[0].text.upper() != "OPTIONS":
        raise BigQueryConversionError("Expected OPTIONS after property alias")
    inner = _parenthesized_option_tokens(tokens[1:])
    return _parse_options(inner)


def _parenthesized_option_tokens(tokens):
    if not tokens or tokens[0].token_type.name != "L_PAREN":
        raise BigQueryConversionError("Expected '(' after OPTIONS")

    depth = 0
    for index, token in enumerate(tokens):
        if token.token_type.name == "L_PAREN":
            depth += 1
        elif token.token_type.name == "R_PAREN":
            depth -= 1
            if depth == 0:
                if index != len(tokens) - 1:
                    raise BigQueryConversionError(
                        "Unexpected tokens after property OPTIONS"
                    )
                return tokens[1:index]
    raise BigQueryConversionError("Unclosed '(' after OPTIONS")


def _parse_options(tokens):
    result = {}
    for part in _split_tokens(tokens):
        if len(part) < 3 or part[1].token_type.name != "EQ":
            raise BigQueryConversionError("OPTIONS entries must use key = value")
        key = part[0].text.lower()
        value = part[2:]
        if key == "description" and len(value) == 1 and value[0].token_type.name == "STRING":
            result["description"] = value[0].text
        elif key == "synonyms":
            result["synonyms"] = tuple(
                token.text for token in value if token.token_type.name == "STRING"
            )
        elif key == "extensions":
            result["extensions"] = _parse_extensions(value)
        else:
            result["unknown"] = True
    return result


def _parse_extensions(tokens):
    if (
        len(tokens) < 2
        or tokens[0].token_type.name not in {"L_BRACKET", "ARRAY_START"}
        or tokens[-1].token_type.name not in {"R_BRACKET", "ARRAY_END"}
    ):
        raise BigQueryConversionError(
            "OPTIONS extensions must be an array of string pairs"
        )

    pairs = []
    for entry in _split_tokens(tokens[1:-1]):
        if (
            len(entry) != 5
            or entry[0].token_type.name != "L_PAREN"
            or entry[1].token_type.name != "STRING"
            or entry[2].token_type.name != "COMMA"
            or entry[3].token_type.name != "STRING"
            or entry[4].token_type.name != "R_PAREN"
        ):
            raise BigQueryConversionError(
                "OPTIONS extensions must contain pairs of string values"
            )
        pairs.append((entry[1].text, entry[3].text))
    return tuple(pairs)


def _parse_sql(sql, context):
    try:
        parsed = sqlglot.parse_one(sql, read="bigquery")
    except (ParseError, TokenError) as error:
        raise BigQueryConversionError(f"Cannot parse {context} SQL '{sql}': {error}") from error
    if parsed is None:
        raise BigQueryConversionError(f"Cannot parse empty {context} SQL")
    return parsed


def _last_path_part(identifier):
    return identifier.strip("`").split(".")[-1].strip("`")


def _canonical_table(identifier):
    return identifier.strip("`").casefold()


def _same_columns(left, right):
    return bool(left) and bool(right) and [column.casefold() for column in left] == [
        column.casefold() for column in right
    ]


def _property_fields(properties):
    fields = {}
    metrics = {}
    for key, prop in properties.items():
        target = metrics if prop.is_measure else fields
        if key in target:
            raise BigQueryConversionError(
                f"Element defines '{prop.name}' more than once"
            )
        target[key] = prop
    return fields, metrics


def _ensure_field(fields, name):
    key = name.casefold()
    if key not in fields:
        fields[key] = _Property(name, name)


def _validate_field_metric_names(dataset):
    field_names = {field["name"].casefold() for field in dataset["fields"]}
    for metric in dataset.get("metrics", ()):
        if metric["name"].casefold() in field_names:
            raise BigQueryConversionError(
                f"Dataset '{dataset['name']}' defines both a field and a metric "
                f"named '{metric['name']}'"
            )


def _expand_metric_expression(prop, properties, metric_asts, stack):
    parsed = _parse_sql(prop.expression, f"measure '{prop.name}'")
    _validate_measure_expression(prop.name, parsed)
    expanded = _inline_measure_references(parsed, metric_asts, stack)

    # BigQuery measures can only reference properties exposed by the graph.
    def resolve_columns(node):
        if not isinstance(node, exp.Column):
            return node
        if node.db or node.catalog or (node.table and node.table.casefold() != "source"):
            raise BigQueryConversionError(
                f"Measure '{prop.name}' uses unsupported qualified column '{node.sql()}'"
            )
        key = node.name.casefold()
        if key not in properties:
            raise BigQueryConversionError(
                f"Measure '{prop.name}' references '{node.name}', which is not "
                "declared as a graph property"
            )
        if not node.table:
            node.set("this", exp.to_identifier(properties[key].name))
        return node

    resolved = expanded.transform(resolve_columns, copy=True)
    return resolved


def _validate_measure_expression(name, expression):
    if any(isinstance(node, (exp.Select, exp.Subquery, exp.Window)) for node in expression.walk()):
        raise BigQueryConversionError(
            f"Measure '{name}' uses a subquery or window expression, which BigQuery does not support"
        )
    if any(isinstance(node, exp.Filter) for node in expression.walk()):
        raise BigQueryConversionError(
            f"Measure '{name}' uses aggregate FILTER, which BigQuery does not support"
        )

    aggregates = [
        node for node in expression.walk() if isinstance(node, exp.AggFunc)
    ]
    derived_aggregates = [
        node for node in expression.walk() if isinstance(node, exp.Agg)
    ]
    if not aggregates and not derived_aggregates:
        raise BigQueryConversionError(
            f"Measure '{name}' must contain a supported aggregate or AGG()"
        )

    for aggregate in aggregates:
        aggregate_name = aggregate.sql_name().upper()
        if aggregate_name not in _MEASURE_AGGREGATES:
            raise BigQueryConversionError(
                f"Measure '{name}' uses unsupported aggregate '{aggregate_name}'"
            )
        if aggregate_name == "COUNT" and isinstance(
            aggregate.this, (exp.Star, exp.Literal)
        ):
            raise BigQueryConversionError(
                f"Measure '{name}' uses COUNT(*) or COUNT(1); "
                "BigQuery measures require a column or expression"
            )

    def check_columns(node, inside_aggregate=False):
        is_aggregate = isinstance(node, (exp.Agg, exp.AggFunc))
        if isinstance(node, exp.Column) and not inside_aggregate:
            raise BigQueryConversionError(
                f"Measure '{name}' references property '{node.name}' outside an aggregate"
            )
        for child in node.iter_expressions():
            check_columns(child, inside_aggregate or is_aggregate)

    check_columns(expression)


def _inline_measure_references(expression, metric_asts, stack):
    def inline(node):
        if not isinstance(node, exp.Agg):
            return node
        reference = node.this
        if not isinstance(reference, exp.Column) or reference.table or reference.db or reference.catalog:
            raise BigQueryConversionError("AGG() must contain one measure name")
        dependency = reference.name.casefold()
        if dependency not in metric_asts:
            raise BigQueryConversionError(f"Unknown measure '{reference.name}' in AGG()")
        if dependency in stack:
            cycle = " -> ".join([*stack, dependency])
            raise BigQueryConversionError(f"Circular BigQuery measure reference: {cycle}")
        return _inline_measure_references(
            metric_asts[dependency].copy(), metric_asts, [*stack, dependency]
        )

    return expression.transform(inline, copy=True)


def _has_null_row_difference(expression):
    return any(
        (
            isinstance(node, exp.Func)
            and node.sql_name().upper() in _NULL_SENSITIVE_FUNCTIONS
        )
        or isinstance(node, exp.Case)
        for node in expression.walk()
    )


def _metadata_document(description=None, synonyms=(), extensions=()):
    """Read AI metadata conventions without discarding opaque extensions."""
    result = {}
    if description is not None:
        result["description"] = description
    ai_context = {"synonyms": list(synonyms)} if synonyms else {}
    remaining = []
    for key, value in extensions:
        unique = sum(name == key for name, _ in extensions) == 1
        if key == "instructions" and unique:
            ai_context[key] = value
        elif key == "examples" and unique:
            try:
                examples = json.loads(value)
            except (ValueError, TypeError):
                examples = None
            if isinstance(examples, list) and all(
                isinstance(item, str) for item in examples
            ):
                ai_context[key] = examples
            else:
                remaining.append({"key": key, "value": value})
        else:
            remaining.append({"key": key, "value": value})
    if ai_context:
        result["ai_context"] = ai_context
    if remaining:
        result["nonportable_extensions"] = [
            {"vendor_name": "BIGQUERY", "data": {"extensions": remaining}}
        ]
    return result


def _field_document(prop):
    result = {
        "name": prop.name,
        "expression": {
            "nonportable_dialects": [
                {"dialect": "BIGQUERY", "expression": prop.expression}
            ]
        },
    }
    result.update(_metadata_document(prop.description, prop.synonyms, prop.extensions))
    if prop.has_unknown_options:
        warnings.warn(
            f"Unknown BigQuery OPTIONS on property '{prop.name}' are not represented",
            UserWarning,
            stacklevel=3,
        )
    return result


def _dataset_document(element, name=None, required_columns=()):
    properties = element.properties
    fields, measures = _property_fields(properties)
    declared_fields = {
        key: prop for key, prop in properties.items() if not prop.is_measure
    }
    for column in [*(element.key or ()), *required_columns]:
        _ensure_field(fields, column)

    for group in element.groups:
        if group.all_columns:
            detail = ""
            if group.excluded_columns:
                detail = f" except {', '.join(group.excluded_columns)}"
            warnings.warn(
                f"Element '{element.name}' includes all source columns{detail}; "
                "DDL does not list those columns, so only named properties and "
                "required key columns are imported",
                UserWarning,
                stacklevel=3,
            )
        if group.label.casefold() != element.name.casefold():
            warnings.warn(
                f"Graph label '{group.label}' on '{element.name}' is not preserved; "
                "its properties are combined on one Ossie dataset",
                UserWarning,
                stacklevel=3,
            )

    result = {"name": name or element.name, "source": element.table_raw}
    result.update(_metadata_document(**element.label_options))
    if element.key:
        result["primary_key"] = element.key
    else:
        warnings.warn(
            f"Element '{element.name}' has no explicit KEY; its table primary key "
            "is not present in graph DDL, so Ossie primary_key is omitted",
            UserWarning,
            stacklevel=3,
        )

    result["fields"] = [_field_document(prop) for prop in fields.values()]
    if measures:
        asts = {key: _parse_sql(prop.expression, f"measure '{prop.name}'") for key, prop in measures.items()}
        result["metrics"] = []
        for key, prop in measures.items():
            parsed = _parse_sql(prop.expression, f"measure '{prop.name}'")
            expanded = _expand_metric_expression(prop, declared_fields, asts, [key])
            output = {
                "name": prop.name,
                "expression": {
                    "nonportable_dialects": [
                        {
                            "dialect": "BIGQUERY",
                            "expression": expanded.sql(dialect="bigquery"),
                        }
                    ]
                },
            }
            output.update(_metadata_document(prop.description, prop.synonyms, prop.extensions))
            if any(isinstance(node, exp.Agg) for node in parsed.walk()):
                warnings.warn(
                    f"Derived measure '{prop.name}' was inlined into its Ossie metric; "
                    "the named measure references are not preserved",
                    UserWarning,
                    stacklevel=3,
                )
            if _has_null_row_difference(expanded):
                warnings.warn(
                    f"Measure '{prop.name}' may count BigQuery GRAPH_EXPAND unmatched rows "
                    "differently from Ossie; check COALESCE, IFNULL, IF, or CASE expressions",
                    UserWarning,
                    stacklevel=3,
                )
            if prop.has_unknown_options:
                warnings.warn(
                    f"Unknown BigQuery OPTIONS on measure '{prop.name}' are not represented",
                    UserWarning,
                    stacklevel=3,
                )
            result["metrics"].append(output)
    _validate_field_metric_names(result)
    return result


def _node_lookup(reference, nodes):
    normalized = reference.casefold()
    exact = [node for node in nodes if node.name.casefold() == normalized]
    if len(exact) == 1:
        return exact[0]
    by_table = [node for node in nodes if _canonical_table(node.table) == _canonical_table(reference)]
    if len(by_table) == 1:
        return by_table[0]
    by_base = [node for node in nodes if _last_path_part(node.table).casefold() == normalized]
    if len(by_base) == 1:
        return by_base[0]
    if len(exact) > 1 or len(by_table) > 1 or len(by_base) > 1:
        raise BigQueryConversionError(f"Node reference '{reference}' is ambiguous")
    raise BigQueryConversionError(f"Edge references unknown node '{reference}'")


def _relationship_name(edge_name, target, suffix, used):
    ending = f"_to_{target.name}_{suffix}"
    prefix, _, number = edge_name.rpartition("_")
    normalized = edge_name.casefold().endswith(ending.casefold()) or (
        number.isdecimal() and prefix.casefold().endswith(ending.casefold())
    )
    base = edge_name if normalized else edge_name + ending
    name = "".join(char if char.isalnum() or char == "_" else "_" for char in base)
    if not name or name[0].isdigit():
        name = f"rel_{name}"
    candidate = name
    index = 2
    while candidate.casefold() in used:
        candidate = f"{name}_{index}"
        index += 1
    used.add(candidate.casefold())
    return candidate


def _relationship(
    edge_name, source, target, source_columns, target_columns, suffix, used,
    cardinality="ManyToOne",
):
    return {
        "name": _relationship_name(edge_name, target, suffix, used),
        "from": source.name,
        "to": target.name,
        "from_columns": source_columns,
        "to_columns": target_columns,
        "cardinality": cardinality,
    }


def _add_relationship_fields(dataset, columns):
    known = {field["name"].casefold() for field in dataset["fields"]}
    for column in columns:
        if column.casefold() not in known:
            dataset["fields"].append(_field_document(_Property(column, column)))
            known.add(column.casefold())
    _validate_field_metric_names(dataset)


def _edge_relationships(edge, nodes, datasets, relationships, used_relationship_names):
    source_node = _node_lookup(edge.source_node, nodes)
    destination_node = _node_lookup(edge.destination_node, nodes)
    source_node_columns = edge.source_node_columns or source_node.key
    destination_node_columns = edge.destination_node_columns or destination_node.key

    simple_edge = (
        not edge.has_own_properties
        and _canonical_table(edge.table) in {
            _canonical_table(source_node.table),
            _canonical_table(destination_node.table),
        }
    )
    if simple_edge:
        cardinality = "ManyToOne"
        # When the edge is declared on one endpoint's table, the other key is
        # the foreign key that defines the Ossie relationship.
        if source_node is destination_node:
            source = source_node
            target = destination_node
            source_matches_node_key = _same_columns(
                edge.source_columns, source_node_columns
            )
            destination_matches_node_key = _same_columns(
                edge.destination_columns, destination_node_columns
            )
            if source_matches_node_key and not destination_matches_node_key:
                from_columns = edge.destination_columns
                to_columns = destination_node_columns
                suffix = "destination"
            elif destination_matches_node_key and not source_matches_node_key:
                from_columns = edge.source_columns
                to_columns = source_node_columns
                suffix = "source"
            elif source_matches_node_key and destination_matches_node_key:
                from_columns = edge.source_columns
                to_columns = source_node_columns
                suffix = "source"
            else:
                raise BigQueryConversionError(
                    f"Self-referential edge '{edge.name}' must identify one endpoint "
                    "KEY as the node KEY to determine its foreign-key direction"
                )
        elif _canonical_table(edge.table) == _canonical_table(source_node.table):
            source = source_node
            target = destination_node
            from_columns = edge.destination_columns
            to_columns = destination_node_columns
            suffix = "destination"
        else:
            source = source_node
            target = destination_node
            from_columns = source_node_columns
            to_columns = edge.source_columns
            suffix = "destination"
            cardinality = "OneToMany"

        if not from_columns or not to_columns:
            missing_key_node = source if not from_columns else target
            warnings.warn(
                f"Edge '{edge.name}' references node '{missing_key_node.name}' without a KEY or "
                "explicit referenced columns; the relationship is omitted",
                UserWarning,
                stacklevel=3,
            )
            return
        source_dataset = next(item for item in datasets if item["name"] == source.name)
        target_dataset = next(item for item in datasets if item["name"] == target.name)
        _add_relationship_fields(source_dataset, from_columns)
        _add_relationship_fields(target_dataset, to_columns)
        relationships.append(
            _relationship(
                edge.name,
                source,
                target,
                from_columns,
                to_columns,
                suffix,
                used_relationship_names,
                cardinality=cardinality,
            )
        )
        metadata = _metadata_document(**edge.label_options)
        # Relationships have no portable description field in Ossie. Keep the
        # native label option under its BigQuery name instead of invalid YAML.
        if "description" in metadata:
            metadata.setdefault("nonportable_extensions", []).append(
                {
                    "vendor_name": "BIGQUERY",
                    "data": {"description": metadata.pop("description")},
                }
            )
        relationships[-1].update(metadata)
        return

    # An edge with its own properties, measures, or physical row source is a
    # dataset so its identity and metadata remain available to consumers.
    required_columns = [*(edge.source_columns or ()), *(edge.destination_columns or ())]
    edge_dataset = _dataset_document(edge, required_columns=required_columns)
    if any(item["name"].casefold() == edge_dataset["name"].casefold() for item in datasets):
        raise BigQueryConversionError(
            f"Edge dataset name '{edge_dataset['name']}' conflicts with another dataset"
        )
    datasets.append(edge_dataset)
    edge_source = _Element(
        edge.table, edge.table_raw, edge_dataset["name"], key=edge.key
    )
    if not source_node_columns:
        warnings.warn(
            f"Edge '{edge.name}' references node '{source_node.name}' without a KEY or "
            "explicit referenced columns; its source relationship is omitted",
            UserWarning,
            stacklevel=3,
        )
    else:
        target_dataset = next(item for item in datasets if item["name"] == source_node.name)
        _add_relationship_fields(target_dataset, source_node_columns)
        relationships.append(
            _relationship(
                edge.name,
                edge_source,
                source_node,
                edge.source_columns,
                source_node_columns,
                "source",
                used_relationship_names,
            )
        )
    if not destination_node_columns:
        warnings.warn(
            f"Edge '{edge.name}' references node '{destination_node.name}' without a KEY or "
            "explicit referenced columns; its destination relationship is omitted",
            UserWarning,
            stacklevel=3,
        )
    else:
        target_dataset = next(item for item in datasets if item["name"] == destination_node.name)
        _add_relationship_fields(target_dataset, destination_node_columns)
        relationships.append(
            _relationship(
                edge.name,
                edge_source,
                destination_node,
                edge.destination_columns,
                destination_node_columns,
                "destination",
                used_relationship_names,
            )
        )


def convert_bigquery_to_ossie(ddl_text):
    """Convert one BigQuery ``CREATE PROPERTY GRAPH`` statement to Ossie YAML."""
    if not isinstance(ddl_text, str) or not ddl_text.strip():
        raise BigQueryConversionError("BigQuery DDL input is empty")

    graph_name, nodes, edges = _DdlParser(ddl_text).parse()
    datasets = []
    names = set()
    for node in nodes:
        if node.name.casefold() in names:
            raise BigQueryConversionError(f"Duplicate graph element name '{node.name}'")
        names.add(node.name.casefold())
        datasets.append(_dataset_document(node))

    relationships = []
    used_relationship_names = set()
    for edge in edges:
        _edge_relationships(
            edge, nodes, datasets, relationships, used_relationship_names
        )

    model = {
        "version": OSSIE_VERSION,
        "name": _last_path_part(graph_name),
        "datasets": datasets,
    }
    if relationships:
        model["relationships"] = relationships
    return yaml.safe_dump(
        model,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )
