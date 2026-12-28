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

"""Export Ossie datasets and their metrics to BigQuery Property Graph DDL."""

import json
import re
import warnings
from copy import deepcopy
from dataclasses import dataclass, field

import sqlglot
import yaml
from sqlglot import exp

from .ossie_to_lookml import (
    SUPPORTED_VERSION,
    OssieConversionError,
    _READ_AS,
    _SQLGLOT_DIALECTS,
    _extract_expression,
    _parse,
    _require_list,
    _require_mapping,
    _require_name_list,
    _rewrite_ossie_date_functions,
    _warn_unknown_functions,
)


def _name(value, context):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise OssieConversionError(f"{context}: expected a simple SQL identifier")
    return value


def _identifier(name):
    return exp.to_identifier(name, quoted=True).sql(dialect="bigquery")


def _table(value, context):
    if not isinstance(value, str) or not value.strip():
        raise OssieConversionError(f"{context}: expected a physical table name")
    resource = re.fullmatch(
        r"(?:https://|//)?bigquery\.googleapis\.com/projects/([^/]+)/datasets/([^/]+)/tables/([^/]+)",
        value,
    )
    if resource:
        value = ".".join(_identifier(part) for part in resource.groups())
    try:
        table = sqlglot.parse_one(value, read="bigquery", into=exp.Table)
    except sqlglot.errors.SqlglotError as error:
        raise OssieConversionError(
            f"{context}: expected a physical table name"
        ) from error
    if not isinstance(table.this, exp.Identifier) or any(
        table.args.get(key)
        for key in table.args
        if key not in {"this", "db", "catalog"}
    ):
        raise OssieConversionError(f"{context}: expected a physical table name")
    return table.sql(dialect="bigquery", identify=True)


def _table_source(value, context):
    if isinstance(value, dict):
        if value.get("kind") != "table":
            raise OssieConversionError(f"{context}: unsupported source kind")
        if value.keys() - {"kind", "identifier"}:
            raise OssieConversionError(
                f"{context}: unsupported table source properties"
            )
        parts = _require_name_list(value, "identifier", context)
        if not 1 <= len(parts) <= 3:
            raise OssieConversionError(
                f"{context}: BigQuery requires one to three table name parts"
            )
        # Do not reinterpret a literal dot as a BigQuery path separator.
        if any("." in part for part in parts):
            raise OssieConversionError(
                f"{context}: literal dots in table name parts are unsupported"
            )
        value = ".".join(map(_identifier, parts))
    return _table(value, context)


def _warn_unrepresented(entity, supported, context):
    dropped = [
        key
        for key, value in entity.items()
        if key not in supported and value is not None
    ]
    if dropped:
        warnings.warn(
            f"{context}: not represented in BigQuery Property Graph DDL: {', '.join(dropped)}",
            UserWarning,
            stacklevel=3,
        )


def _literal(value):
    return exp.Literal.string(value).sql(dialect="bigquery")


def _options(entity, context):
    options = []
    extensions = []
    description = entity.get("description")
    if description is not None:
        if not isinstance(description, str):
            raise OssieConversionError(f"{context}: description must be a string")
        options.append(f"description = {_literal(description)}")
    ai_context = entity.get("ai_context")
    if isinstance(ai_context, dict):
        synonyms = _require_name_list(ai_context, "synonyms", context)
        if synonyms:
            options.append("synonyms = [" + ", ".join(map(_literal, synonyms)) + "]")
        instructions = ai_context.get("instructions")
        if instructions is not None:
            if not isinstance(instructions, str):
                raise OssieConversionError(f"{context}: instructions must be a string")
            extensions.append(("instructions", instructions))
        examples = ai_context.get("examples")
        if examples is not None:
            if not isinstance(examples, list) or not all(
                isinstance(item, str) for item in examples
            ):
                raise OssieConversionError(
                    f"{context}: examples must be a list of strings"
                )
            extensions.append(("examples", json.dumps(examples, ensure_ascii=False)))
        _warn_unrepresented(
            ai_context,
            {"synonyms", "instructions", "examples"},
            context + " ai_context",
        )
    elif ai_context:
        warnings.warn(
            f"{context}: string ai_context has no BigQuery property option",
            stacklevel=3,
        )
    ai_extensions = dict(extensions)
    for extension in _require_list(entity, "nonportable_extensions", context):
        _require_mapping(extension, context + " extension")
        if str(extension.get("vendor_name", "")).upper() != "BIGQUERY":
            warnings.warn(f"{context}: skipping non-BIGQUERY extension", stacklevel=3)
            continue
        data = _require_mapping(extension.get("data"), context + " extension data")
        if "description" in data:
            if not isinstance(data["description"], str):
                raise OssieConversionError(
                    f"{context}: extension description must be a string"
                )
            if description is not None and description != data["description"]:
                raise OssieConversionError(
                    f"{context}: conflicting description options"
                )
            if description is None:
                description = data["description"]
                options.append(f"description = {_literal(description)}")
        for entry in _require_list(data, "extensions", context):
            _require_mapping(entry, context + " extension entry")
            if not all(isinstance(entry.get(key), str) for key in ("key", "value")):
                raise OssieConversionError(
                    f"{context}: extension entries require string key/value"
                )
            pair = (entry["key"], entry["value"])
            if pair[0] in ai_extensions and ai_extensions[pair[0]] != pair[1]:
                raise OssieConversionError(
                    f"{context}: conflicting extension '{pair[0]}'"
                )
            if pair[0] not in ai_extensions:
                extensions.append(pair)
        _warn_unrepresented(
            data, {"extensions", "description"}, context + " extension data"
        )
    if extensions:
        options.append(
            "extensions = ["
            + ", ".join(
                f"({_literal(key)}, {_literal(value)})" for key, value in extensions
            )
            + "]"
        )
    return " OPTIONS(" + ", ".join(options) + ")" if options else ""


def _expression(entity, context, dataset, metric=False):
    text, dialect = _extract_expression(entity.get("expression"), context)
    if text is None:
        raise OssieConversionError(f"{context}: no BigQuery-compatible expression")
    try:
        statements = sqlglot.parse(text, read=_SQLGLOT_DIALECTS[dialect])
    except sqlglot.errors.SqlglotError:
        try:
            statements = sqlglot.parse(text, read="bigquery")
        except sqlglot.errors.SqlglotError as error:
            raise OssieConversionError(f"{context}: cannot parse expression") from error
    if len(statements) != 1 or statements[0] is None:
        raise OssieConversionError(f"{context}: expected exactly one expression")
    tree = _parse(text, dialect, context)
    if tree is None:
        raise OssieConversionError(f"{context}: cannot parse expression")
    types = {}
    for item in _require_list(dataset, "fields", context):
        _require_mapping(item, context + " field")
        field_name = _name(item.get("name"), context + " field name")
        datatype = item.get("datatype")
        if datatype is not None and not isinstance(datatype, str):
            raise OssieConversionError(f"{context}: field datatype must be a string")
        if datatype not in {"Date", "DateTime", "DateTimeTz", "Time"}:
            continue
        if metric:
            types[(dataset["name"].upper(), field_name.upper())] = datatype
        field_text, field_dialect = _extract_expression(item.get("expression"), context)
        physical = _parse(field_text, field_dialect, context) if field_text else None
        if isinstance(physical, exp.Column) and physical.table.casefold() in {
            "",
            "source",
        }:
            types[("SOURCE", physical.name.upper())] = datatype
            if not metric:
                types[(None, physical.name.upper())] = datatype
    read = tree.meta.get(_READ_AS) or dialect
    tree = _rewrite_ossie_date_functions(
        tree,
        read,
        context,
        dataset["name"] if metric else None,
        types,
    )
    if read != "BIGQUERY":
        _warn_unknown_functions(tree, context)
    if any(
        isinstance(node, (exp.Query, exp.Window, exp.Command, exp.DDL, exp.DML))
        for node in tree.walk()
    ):
        raise OssieConversionError(
            f"{context}: subqueries, statements and window functions are unsupported"
        )
    if any(
        isinstance(node, (exp.Alias, exp.Order, exp.Group, exp.Having, exp.Limit))
        for node in tree.walk()
    ):
        raise OssieConversionError(
            f"{context}: expected a scalar or aggregate expression without SQL clauses"
        )
    return tree


def _sql(tree, context):
    try:
        return tree.sql(dialect="bigquery", unsupported_level=sqlglot.ErrorLevel.RAISE)
    except sqlglot.errors.SqlglotError as error:
        raise OssieConversionError(
            f"{context}: cannot translate expression to BigQuery"
        ) from error


def _expression_key(tree):
    """Compare physical expressions independently of identifier spelling."""
    normalized = tree.copy()
    for node in reversed(list(normalized.walk())):
        if isinstance(node, exp.Identifier):
            node.set("this", node.name.casefold())
            node.set("quoted", False)
        elif isinstance(node, exp.Case) and node.args.get("default") is None:
            node.set("default", exp.Null())
        elif isinstance(node, exp.Paren):
            if node is normalized:
                normalized = node.this
            else:
                node.replace(node.this)
    return normalized


def _source_column(column, *, quoted=None):
    """Remove Ossie's source namespace while retaining STRUCT field paths."""
    if (
        isinstance(column, exp.Column)
        and len(column.parts) > 1
        and column.parts[0].name.casefold() == "source"
    ):
        path = ".".join(part.sql(dialect="bigquery") for part in column.parts[1:])
        return exp.to_column(path, dialect="bigquery", quoted=quoted)
    return column


@dataclass
class _Node:
    name: str
    source: str
    key: list[str]
    fields: dict
    properties: list[str]
    used_names: set[str]
    label_options: str = ""
    source_columns: set[str] = field(default_factory=set)
    helpers: dict[str, exp.Expression] = field(default_factory=dict)
    metric_names: set[str] = field(default_factory=set)

    def physical_columns(self, names, context):
        columns = []
        for name in names:
            tree = self.fields.get(name.casefold())
            if not isinstance(tree, exp.Column) or len(tree.parts) != 1:
                raise OssieConversionError(
                    f"{context}: key field '{name}' must select a physical source column"
                )
            columns.append(tree.name)
            if tree.name.casefold() in self.metric_names:
                raise OssieConversionError(
                    f"{context}: metric '{tree.name}' collides with a physical relationship column"
                )
            declared = self.fields.get(tree.name.casefold())
            if declared is not None and not (
                isinstance(declared, exp.Column)
                and len(declared.parts) == 1
                and declared.name.casefold() == tree.name.casefold()
            ):
                raise OssieConversionError(
                    f"{context}: field '{tree.name}' shadows required physical column '{tree.name}'"
                )
        if len({name.casefold() for name in columns}) != len(columns):
            raise OssieConversionError(f"{context}: key columns must be distinct")
        return columns

    def property_expression(self, tree, context):
        def replace(node):
            if not isinstance(node, exp.Column):
                return node
            if len(node.parts) > 1 and node.parts[0].name.casefold() == "source":
                return _source_column(node, quoted=True)
            if node.args.get("db") or node.args.get("catalog"):
                raise OssieConversionError(
                    f"{context}: qualified source paths are unsupported"
                )
            if node.table:
                raise OssieConversionError(
                    f"{context}: references another dataset: {node.sql()}"
                )
            physical = self.fields.get(node.name.casefold())
            if physical is None:
                raise OssieConversionError(f"{context}: unknown field '{node.name}'")
            return physical.copy()

        return tree.transform(replace)

    def aggregate_input(self, tree, metric_name, context):
        physical = self.property_expression(tree, context)
        key = _expression_key(physical)
        self.source_columns.update(
            column.parts[0].name.casefold() for column in physical.find_all(exp.Column)
        )
        self.used_names.update(self.source_columns)
        candidates = {**self.fields, **self.helpers}
        if isinstance(tree, exp.Column) and not tree.table:
            name = tree.name.casefold()
            if name in self.fields:
                # Preserve the referenced property even if canonical DDL has
                # reordered other fields with an equivalent expression.
                candidates = {name: self.fields[name], **candidates}
        for name, expression in candidates.items():
            passthrough = (
                isinstance(expression, exp.Column)
                and len(expression.parts) == 1
                and expression.name.casefold() == name.casefold()
            )
            # Only our generated input properties can safely be reused under
            # an alias: DDL does not list undeclared source columns that might
            # otherwise shadow an arbitrary property name inside MEASURE.
            if not passthrough and not re.fullmatch(r".+_input(?:_[0-9]+)?", name):
                continue
            # A computed property that shadows an input column is ambiguous
            # inside MEASURE; reuse only an unambiguous matching property.
            if name.casefold() in self.source_columns and not passthrough:
                continue
            if _expression_key(expression) == key:
                return exp.column(name, quoted=True)
        name = f"{metric_name}_input"
        index = 2
        while name.casefold() in self.used_names:
            name = f"{metric_name}_input_{index}"
            index += 1
        self.used_names.add(name.casefold())
        _sql(physical, context)  # Validate within the metric's rollback boundary.
        self.helpers[name] = physical
        return exp.column(name, quoted=True)


def _node(dataset, reserved_names):
    _require_mapping(dataset, "Dataset")
    name = _name(dataset.get("name"), "Dataset name")
    context = f"Dataset '{name}'"
    source = _table_source(dataset.get("source"), context + " source")
    fields = {}
    properties = []
    for item in _require_list(dataset, "fields", context):
        _require_mapping(item, context + " field")
        field_name = _name(item.get("name"), context + " field name")
        if field_name.casefold() in fields:
            raise OssieConversionError(f"{context}: duplicate field '{field_name}'")
        field_context = f"Field '{name}.{field_name}'"
        tree = _expression(item, field_context, dataset)
        if any(isinstance(node, exp.AggFunc) for node in tree.walk()):
            raise OssieConversionError(f"{field_context}: a field cannot aggregate")
        if any(isinstance(node, exp.Star) for node in tree.walk()):
            raise OssieConversionError(
                f"{field_context}: a field cannot select a wildcard"
            )
        tree = tree.transform(_source_column)
        fields[field_name.casefold()] = tree
        properties.append(
            f"{_sql(tree, field_context)} AS {_identifier(field_name)}"
            + _options(item, field_context)
        )
        _warn_unrepresented(
            item,
            {
                "name",
                "expression",
                "description",
                "ai_context",
                "nonportable_extensions",
            },
            field_context,
        )
    key = _require_name_list(dataset, "primary_key", context)
    if not key or len({item.casefold() for item in key}) != len(key):
        raise OssieConversionError(
            f"{context}: a non-empty, distinct primary_key is required to preserve measure grain"
        )
    # Reimport adds physical key/FK columns as fields. Generated properties must
    # not occupy those names, even when the Ossie fields use different aliases.
    # A STRUCT path reserves its root column rather than its leaf field name.
    source_columns = {
        column.parts[0].name.casefold()
        for tree in fields.values()
        for column in tree.find_all(exp.Column)
    }
    node = _Node(
        name,
        source,
        [],
        fields,
        properties,
        reserved_names | source_columns,
        label_options=_options(dataset, context),
        source_columns=source_columns,
    )
    node.key = node.physical_columns(key, context)
    metric_names = set()
    metrics = _require_list(dataset, "metrics", context)
    for metric in metrics:
        _require_mapping(metric, context + " metric")
        metric_name = _name(metric.get("name"), context + " metric name")
        normalized = metric_name.casefold()
        if normalized in fields or normalized in metric_names:
            raise OssieConversionError(
                f"{context}: duplicate field or metric '{metric_name}'"
            )
        metric_names.add(normalized)
        if normalized in {column.casefold() for column in node.key}:
            raise OssieConversionError(
                f"{context}: metric '{metric_name}' collides with a physical key column"
            )
    node.used_names.update(metric_names)
    parsed_metrics = []
    for metric in metrics:
        metric_context = f"Metric '{name}.{metric['name']}'"
        try:
            tree = _expression(metric, metric_context, dataset, metric=True)
        except OssieConversionError as error:
            warnings.warn(
                f"Skipping {metric_context}: {error}", UserWarning, stacklevel=3
            )
            continue
        # Reserve explicit source inputs from every metric before generating
        # any properties, so metric order cannot introduce a physical collision.
        for column in tree.find_all(exp.Column):
            if len(column.parts) > 1 and column.parts[0].name.casefold() == "source":
                node.source_columns.add(column.parts[1].name.casefold())
        parsed_metrics.append((metric, metric_context, tree))
    node.used_names.update(node.source_columns)
    for metric, metric_context, tree in parsed_metrics:
        metric_name = metric["name"]
        helpers = node.helpers.copy()
        used_names = node.used_names.copy()
        try:
            converted = _measure(tree, node, metric_name, metric_context)
            options = _options(metric, metric_context)
        except OssieConversionError as error:
            node.helpers = helpers
            node.used_names = used_names
            warnings.warn(
                f"Skipping {metric_context}: {error}", UserWarning, stacklevel=3
            )
            continue
        node.properties.append(
            f"MEASURE({_sql(converted, metric_context)}) AS {_identifier(metric_name)}"
            + options
        )
        node.metric_names.add(metric_name.casefold())
        _warn_unrepresented(
            metric,
            {
                "name",
                "expression",
                "description",
                "ai_context",
                "nonportable_extensions",
            },
            metric_context,
        )
    _warn_unrepresented(
        dataset,
        {
            "name",
            "source",
            "primary_key",
            "fields",
            "metrics",
            "description",
            "ai_context",
            "nonportable_extensions",
        },
        context,
    )
    return node


def _measure(tree, node, metric_name, context):
    if "source" in node.fields and any(
        column.table.casefold() == "source" for column in tree.find_all(exp.Column)
    ):
        raise OssieConversionError(
            f"{context}: field 'source' shadows the source-column namespace"
        )
    for filter_node in tree.find_all(exp.Filter):
        if any(isinstance(part, exp.AggFunc) for part in filter_node.expression.walk()):
            raise OssieConversionError(f"{context}: FILTER predicate cannot aggregate")
    aggregates = list(tree.find_all(exp.AggFunc))
    if not aggregates:
        raise OssieConversionError(f"{context}: a measure must contain an aggregate")
    for aggregate in aggregates:
        if type(aggregate) not in {exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Count}:
            raise OssieConversionError(
                f"{context}: unsupported measure aggregate {aggregate.key}"
            )
        if any(
            isinstance(descendant, exp.AggFunc)
            for child in aggregate.iter_expressions()
            for descendant in child.walk()
        ):
            raise OssieConversionError(f"{context}: nested aggregates are unsupported")
        if any(
            value
            for key, value in aggregate.args.items()
            if key not in {"this", "expressions", "big_int"}
        ):
            raise OssieConversionError(f"{context}: unsupported aggregate modifiers")
        if aggregate.expressions:
            raise OssieConversionError(f"{context}: aggregate requires one input")
        argument = aggregate.this
        distinct = isinstance(argument, exp.Distinct)
        if distinct:
            if len(argument.expressions) != 1:
                raise OssieConversionError(f"{context}: DISTINCT requires one input")
            argument = argument.expressions[0]
        if isinstance(aggregate, exp.Count) and isinstance(
            argument, (exp.Star, exp.Literal)
        ):
            if distinct or not isinstance(argument, exp.Star):
                raise OssieConversionError(
                    f"{context}: literal COUNT inputs are unsupported; use COUNT(*)"
                )
            # A primary-key column is non-null on real rows. Unlike COUNT(*),
            # it is a legal graph measure input and excludes unmatched rows.
            argument = exp.column(node.key[0], table="source", quoted=True)
        if argument is None:
            raise OssieConversionError(f"{context}: aggregate requires an input")
        if any(isinstance(part, exp.Star) for part in argument.walk()):
            raise OssieConversionError(
                f"{context}: unsupported wildcard aggregate input"
            )
        filter_node = (
            aggregate.parent if isinstance(aggregate.parent, exp.Filter) else None
        )
        if filter_node is not None:
            predicate = filter_node.expression.this
            argument = exp.Case(
                ifs=[exp.If(this=predicate.copy(), true=argument.copy())]
            )
        property_column = node.aggregate_input(argument, metric_name, context)
        aggregate.set(
            "this",
            exp.Distinct(expressions=[property_column])
            if distinct
            else property_column,
        )
        if filter_node is not None:
            if filter_node is tree:
                tree = aggregate.copy()
            else:
                filter_node.replace(aggregate.copy())
    for column in tree.find_all(exp.Column):
        if not column.find_ancestor(exp.AggFunc):
            raise OssieConversionError(
                f"{context}: properties must be inside aggregates"
            )
    return tree


def _columns(columns):
    return "(" + ", ".join(map(_identifier, columns)) + ")"


def _edge(relationship, nodes, used_names):
    _require_mapping(relationship, "Relationship")
    name = _name(relationship.get("name"), "Relationship name")
    if name.casefold() in used_names:
        raise OssieConversionError(f"Duplicate graph element name '{name}'")
    used_names.add(name.casefold())
    context = f"Relationship '{name}'"
    source = nodes.get(str(relationship.get("from", "")).casefold())
    target = nodes.get(str(relationship.get("to", "")).casefold())
    if source is None or target is None:
        raise OssieConversionError(f"{context}: unknown endpoint dataset")
    from_names = _require_name_list(relationship, "from_columns", context)
    to_names = _require_name_list(relationship, "to_columns", context)
    if not from_names or len(from_names) != len(to_names):
        raise OssieConversionError(
            f"{context}: endpoint keys must have the same non-zero length"
        )
    from_columns = source.physical_columns(from_names, context)
    to_columns = target.physical_columns(to_names, context)
    cardinality = relationship.get("cardinality", "ManyToOne")
    if cardinality == "OneToMany":
        source, target = target, source
        from_columns, to_columns = to_columns, from_columns
    elif cardinality == "OneToOne":
        warnings.warn(
            f"{context}: BigQuery DDL does not retain OneToOne cardinality",
            stacklevel=3,
        )
    elif cardinality != "ManyToOne":
        raise OssieConversionError(
            f"{context}: unsupported cardinality '{cardinality}'"
        )
    if [value.casefold() for value in to_columns] != [
        value.casefold() for value in target.key
    ]:
        raise OssieConversionError(
            f"{context}: referenced columns must match the target primary_key"
        )
    _warn_unrepresented(
        relationship,
        {
            "name",
            "from",
            "to",
            "from_columns",
            "to_columns",
            "cardinality",
            "description",
            "ai_context",
            "nonportable_extensions",
        },
        context,
    )
    source_endpoint = f"KEY {_columns(source.key)} REFERENCES {_identifier(source.name)} {_columns(source.key)}"
    destination_endpoint = f"KEY {_columns(from_columns)} REFERENCES {_identifier(target.name)} {_columns(to_columns)}"
    # GRAPH_EXPAND needs the FK first for self references. OneToMany also
    # retains its original logical direction after normalizing the row table.
    if cardinality == "OneToMany" or source is target:
        source_endpoint, destination_endpoint = destination_endpoint, source_endpoint
    options = _options(relationship, context)
    return (
        f"{source.source} AS {_identifier(name)}\n"
        f"  KEY {_columns(source.key)}\n"
        f"  SOURCE {source_endpoint}\n"
        f"  DESTINATION {destination_endpoint}\n"
        + (f"  DEFAULT LABEL{options}\n" if options else "")
        + "  NO PROPERTIES"
    )


def _indent(text, spaces):
    return "\n".join(" " * spaces + line for line in text.splitlines())


def _place_root_metrics(model):
    """Place root aggregates only when one explicit dataset owns every input."""
    datasets = deepcopy(_require_list(model, "datasets", "Model"))
    owners = {
        str(dataset.get("name", "")).casefold(): dataset
        for dataset in datasets
        if isinstance(dataset, dict)
    }
    for metric in _require_list(model, "metrics", "Model"):
        _require_mapping(metric, "Model metric")
        context = f"model-root metric '{metric.get('name', '')}'"
        try:
            text, dialect = _extract_expression(metric.get("expression"), context)
            tree = _parse(text, dialect, context) if text else None
            columns = list(tree.find_all(exp.Column)) if tree is not None else []
            names = {column.table.casefold() for column in columns}
            if (
                len(names) != 1
                or not names <= owners.keys()
                or any(column.db or column.catalog for column in columns)
            ):
                raise OssieConversionError(
                    "exporter requires inputs qualified by one dataset"
                )
            if any(isinstance(node, exp.Agg) for node in tree.walk()):
                raise OssieConversionError(
                    "exporter does not yet inline model-root AGG references"
                )
            owner = owners[next(iter(names))]
            for column in columns:
                column.set("table", None)
            placed = deepcopy(metric)
            read = tree.meta.get(_READ_AS) or dialect
            expression = tree.sql(dialect=_SQLGLOT_DIALECTS[read])
            placed["expression"] = (
                {"sql": expression}
                if read == "OSSIE_SQL_2026"
                else {
                    "nonportable_dialects": [
                        {"dialect": read, "expression": expression}
                    ]
                }
            )
            metrics = _require_list(owner, "metrics", f"Dataset '{owner['name']}'")
            owner["metrics"] = [*metrics, placed]
        except OssieConversionError as error:
            warnings.warn(f"Skipping {context}: {error}", UserWarning, stacklevel=3)
    return datasets


def convert_ossie_to_bigquery(ossie_yaml_str, graph_name=None, *, or_replace=False):
    """Return CREATE PROPERTY GRAPH DDL; physical source tables must already exist."""
    try:
        model = yaml.safe_load(ossie_yaml_str)
    except yaml.YAMLError as error:
        raise OssieConversionError(
            f"Invalid Ossie YAML: {str(error).splitlines()[0]}"
        ) from error
    _require_mapping(model, "Ossie document")
    if str(model.get("version", "")) != SUPPORTED_VERSION:
        raise OssieConversionError(
            f"Unsupported Ossie specification version '{model.get('version', '')}'"
        )
    name = _table(
        graph_name if graph_name is not None else model.get("name"), "Graph name"
    )
    datasets = _place_root_metrics(model)
    if not datasets:
        raise OssieConversionError("At least one dataset is required")
    reserved_names = set()
    for dataset in datasets:
        _require_mapping(dataset, "Dataset")
        for kind in ("fields", "metrics"):
            for item in _require_list(dataset, kind, "Dataset"):
                _require_mapping(item, f"Dataset {kind} entry")
                reserved_names.add(
                    _name(item.get("name"), f"Dataset {kind} name").casefold()
                )
    nodes = {}
    for dataset in datasets:
        node = _node(dataset, reserved_names.copy())
        if node.name.casefold() in nodes:
            raise OssieConversionError(f"Duplicate dataset '{node.name}'")
        nodes[node.name.casefold()] = node
    field_names = {name for node in nodes.values() for name in node.fields}
    metric_names = {name for node in nodes.values() for name in node.metric_names}
    if sum(len(node.metric_names) for node in nodes.values()) != len(metric_names):
        raise OssieConversionError(
            "BigQuery measure names must be unique across the graph (case-insensitive)"
        )
    conflicts = field_names & metric_names
    if conflicts:
        raise OssieConversionError(
            "BigQuery graph properties cannot be both fields and measures: "
            + ", ".join(sorted(conflicts))
        )
    used_names = set(nodes)
    edges = [
        _edge(item, nodes, used_names)
        for item in _require_list(model, "relationships", "Model")
    ]
    _warn_unrepresented(
        model, {"version", "name", "datasets", "relationships", "metrics"}, "Model"
    )
    definitions = []
    for node in nodes.values():
        properties = node.properties + [
            f"{_sql(expression, node.name)} AS {_identifier(name)}"
            for name, expression in node.helpers.items()
        ]
        definitions.append(
            f"{node.source} AS {_identifier(node.name)}\n"
            f"  KEY {_columns(node.key)}\n"
            + (f"  DEFAULT LABEL{node.label_options}\n" if node.label_options else "")
            + "  PROPERTIES (\n"
            + ",\n".join(_indent(prop, 4) for prop in properties)
            + "\n  )"
        )
    ddl = f"CREATE{' OR REPLACE' if or_replace else ''} PROPERTY GRAPH {name}\nNODE TABLES (\n"
    ddl += ",\n".join(_indent(item, 2) for item in definitions) + "\n)"
    if edges:
        ddl += (
            "\nEDGE TABLES (\n" + ",\n".join(_indent(item, 2) for item in edges) + "\n)"
        )
    return ddl + ";\n"
