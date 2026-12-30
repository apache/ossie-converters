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

"""CLI entry point for the ossie-dbt converter.

Usage:
    ossie-dbt msi-to-ossie -i semantic_manifest.json -o output.yaml
    ossie-dbt ossie-to-msi -i input.yaml -o semantic_manifest.json
"""

import argparse
import sys
from pathlib import Path
from typing import Sequence

import yaml
from pydantic import ValidationError

from ossie import OssieDialect, OssieSemanticModel
from ossie._loading import UniqueKeyLoader
from ossie_dbt.converter_issues import ConverterIssue, ConverterIssueType
from ossie_dbt.msi_to_ossie import MSIToOssieConverter
from ossie_dbt.ossie_to_msi import OssieToMSIConverter

from metricflow_semantics.model.dbt_manifest_parser import parse_manifest_from_dbt_generated_manifest

_ISSUE_REASON: dict[ConverterIssueType, str] = {
    ConverterIssueType.CONVERSION_METRIC_DROPPED: "Ossie has no conversion-funnel metric type",
    ConverterIssueType.PRIVATE_METRIC_DROPPED: "Ossie has no visibility modifiers",
    ConverterIssueType.MISSING_RELATIONSHIP_ENTITY: (
        "at least one join field was not exported as a MetricFlow entity, "
        "so the relationship cannot be reconstructed on import"
    ),
    ConverterIssueType.NATURAL_ENTITY_DROPPED: "Ossie has no natural-key entity type",
    ConverterIssueType.RELATIONSHIP_CARDINALITY_CHANGED: (
        "the exported entity types imply a different join cardinality on reimport, which can change query paths"
    ),
    ConverterIssueType.RELATIONSHIP_ENTITY_MISMATCH: (
        "the two fields export under different entity names, so MetricFlow cannot join them by name"
    ),
    ConverterIssueType.CUMULATIVE_SEMANTICS_LOSS: "Ossie expressions cannot represent window or grain semantics; the base aggregation was preserved",
    ConverterIssueType.TIMESPINE_SEMANTICS_LOSS: (
        "Ossie expressions cannot represent time-spine null filling "
        "(join_to_timespine / fill_nulls_with); the aggregation was preserved"
    ),
    ConverterIssueType.FOREIGN_ENTITY_RELATIONSHIP_LOSS: (
        "both join fields export as FOREIGN entities. Even when their names differ only in case, "
        "reimport requires a PRIMARY or UNIQUE entity on one side to reconstruct the direct relationship"
    ),
    ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS: (
        "the metric uses window, grain, offset, time-spine, non-additive dimension, or conversion semantics "
        "that Ossie cannot represent in an expression string"
    ),
    ConverterIssueType.CONSTANT_METRIC_SEMANTIC_MODEL_LOSS: (
        "its expression is a constant such as SUM(1), which has no column to say which semantic model it "
        "counts; with more than one dataset, converting it back to dbt will refuse it"
    ),
    ConverterIssueType.COMPOSITE_RELATIONSHIP_LOSS: (
        "exporting columns as separate entities cannot preserve a multi-column join as one relationship"
    ),
    ConverterIssueType.ROW_COUNT_METRIC_DROPPED: (
        "a row count or constant aggregate (COUNT(*), SUM(1), ...) did not identify exactly one dataset "
        "(qualify a COUNT(*) as COUNT(<dataset>.*)), or has no sensible translation at all, such as "
        "COUNT(DISTINCT *)"
    ),
    ConverterIssueType.AMBIGUOUS_REFERENCE_METRIC_DROPPED: (
        "an input metric is listed more than once under one reference with differing filters, "
        "so the expression reference is ambiguous; give each occurrence a distinct alias"
    ),
    ConverterIssueType.MISSING_PRIMARY_ENTITY: (
        "the declared primary key was not exported and the remaining dimensions need a primary entity. "
        "MetricFlow may fail to load the manifest even for queries on other datasets"
    ),
    ConverterIssueType.CONFLICTING_PRIMARY_ENTITY: (
        "MetricFlow rejects a model with both an explicit primary_entity and a PRIMARY entity. "
        "Keep only one primary declaration"
    ),
    ConverterIssueType.UNSUPPORTED_FIELD_EXPRESSION: "the field has no usable expression",
    ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION: (
        "MetricFlow SIMPLE metrics require one supported aggregation over a safe scalar expression "
        "owned by exactly one semantic model"
    ),
    ConverterIssueType.INVALID_DBT_CUSTOM_EXTENSION: (
        "its DBT nonportable_extensions data is not a JSON object, or its meta is not an object, "
        "so config.meta could not be restored"
    ),
    ConverterIssueType.DUPLICATE_DBT_CUSTOM_EXTENSION: (
        "more than one DBT nonportable_extensions entry carried meta, so only the first "
        "was restored to config.meta"
    ),
    ConverterIssueType.IMPLICIT_ENTITY_RELATIONSHIP: (
        "reimport infers single-column joins that the Ossie model does not declare. "
        "Give unrelated keys distinct logical names to prevent extra joins"
    ),
    ConverterIssueType.TIME_SPINE_LOSS: (
        "the Ossie model carries no DBT time spine, so the manifest has none and MetricFlow cannot load it; "
        "add a time spine to the project configuration"
    ),
    ConverterIssueType.AGG_TIME_DIMENSION_LOSS: (
        "no single aggregation time dimension could be carried across, and the converter does not guess one, "
        "so MetricFlow cannot tell which time dimension the metric aggregates on"
    ),
    ConverterIssueType.FILTER_DIMENSION_NAME_CONFLICT: (
        "MetricFlow reads a dimension name in the filter as a time grain. "
        "Use a distinct dimension name such as fiscal_year instead of year"
    ),
    ConverterIssueType.FILTER_GROUP_SEMANTICS_LOSS: (
        "a CASE condition on a related dataset became a MetricFlow filter, which is applied before aggregation: "
        "a group with no matching rows is left out instead of returned with 0 (COUNT) or NULL; the other groups "
        "and the total are unchanged"
    ),
}

_DROPPED_ISSUE_TYPES = {
    ConverterIssueType.CONVERSION_METRIC_DROPPED,
    ConverterIssueType.PRIVATE_METRIC_DROPPED,
    ConverterIssueType.NATURAL_ENTITY_DROPPED,
    ConverterIssueType.ROW_COUNT_METRIC_DROPPED,
    ConverterIssueType.FILTER_DIMENSION_NAME_CONFLICT,
    ConverterIssueType.AMBIGUOUS_REFERENCE_METRIC_DROPPED,
    ConverterIssueType.UNSUPPORTED_FIELD_EXPRESSION,
    ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION,
    ConverterIssueType.NON_PORTABLE_METRIC_SEMANTICS,
}


def _print_issues(issues: Sequence[ConverterIssue]) -> None:
    for issue in issues:
        reason = _ISSUE_REASON[issue.issue_type]
        if issue.issue_type == ConverterIssueType.CONFLICTING_PRIMARY_ENTITY:
            detail = f"retains both declarations. {reason}"
        else:
            verb = "was dropped" if issue.issue_type in _DROPPED_ISSUE_TYPES else "was converted with loss"
            detail = f"{verb} during conversion because {reason}"
        print(f"[WARNING] {issue.issue_type.value}: {issue.element_name} {detail}", file=sys.stderr)


def _cmd_msi_to_ossie(args: argparse.Namespace) -> None:
    input_path = Path(args.input)
    output_path = Path(args.output)

    manifest = parse_manifest_from_dbt_generated_manifest(input_path.read_text(encoding="utf-8-sig"))
    result = MSIToOssieConverter().convert(manifest, ossie_model_name=args.model_name)

    _print_issues(result.issues)

    output_path.write_text(result.output.to_ossie_yaml(), encoding="utf-8")
    print(f"Written to {output_path}", file=sys.stderr)


def _cmd_ossie_to_msi(args: argparse.Namespace) -> None:
    input_path = Path(args.input)
    output_path = Path(args.output)

    try:
        raw = yaml.load(input_path.read_text(encoding="utf-8-sig"), Loader=UniqueKeyLoader)
    except (OSError, UnicodeError) as exc:
        print(f"Error: cannot read {input_path}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except (KeyError, AttributeError, IndexError) as exc:
        # PyYAML can raise these for malformed boolean, timestamp, or numeric tags.
        print(f"Error: {input_path}: not valid Ossie YAML: invalid tagged scalar", file=sys.stderr)
        raise SystemExit(1) from exc
    except (yaml.YAMLError, ValueError) as exc:
        print(f"Error: {input_path}: not valid Ossie YAML: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    document = OssieSemanticModel.model_validate(raw, by_alias=True, by_name=False)
    try:
        result = OssieToMSIConverter(dialect=OssieDialect(args.dialect)).convert(document)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    _print_issues(result.issues)

    if args.strict_primary_entity and any(
        issue.issue_type == ConverterIssueType.MISSING_PRIMARY_ENTITY for issue in result.issues
    ):
        print("Error: --strict-primary-entity prevented writing the manifest.", file=sys.stderr)
        raise SystemExit(1)

    # PydanticSemanticManifest subclasses pydantic.v1.BaseModel, whose JSON
    # serializer is .json(), not the pydantic v2 .model_dump_json().
    output_path.write_text(
        result.output.json(by_alias=True, exclude_none=True, indent=2), encoding="utf-8"
    )
    print(f"Written to {output_path}", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ossie-dbt",
        description="Convert between dbt semantic_manifest.json and Ossie YAML.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    msi_to_ossie = subparsers.add_parser("msi-to-ossie", help="Convert semantic_manifest.json → Ossie YAML")
    msi_to_ossie.add_argument("-i", "--input", required=True, metavar="FILE", help="Path to semantic_manifest.json")
    msi_to_ossie.add_argument("-o", "--output", required=True, metavar="FILE", help="Path for output Ossie YAML")
    msi_to_ossie.add_argument(
        "--model-name", default="semantic_model", metavar="NAME", help="Ossie semantic model name (default: semantic_model)"
    )

    ossie_to_msi = subparsers.add_parser("ossie-to-msi", help="Convert Ossie YAML → semantic_manifest.json")
    ossie_to_msi.add_argument("-i", "--input", required=True, metavar="FILE", help="Path to Ossie YAML")
    ossie_to_msi.add_argument("-o", "--output", required=True, metavar="FILE", help="Path for output semantic_manifest.json")

    ossie_to_msi.add_argument(
        "--dialect", choices=[d.value for d in OssieDialect], default=OssieDialect.ANSI_SQL.value,
        help="preferred expression dialect for the target warehouse (default: ANSI_SQL)",
    )

    ossie_to_msi.add_argument(
        "--strict-primary-entity", action="store_true",
        help="exit with status 1 before writing the manifest on MISSING_PRIMARY_ENTITY",
    )

    args = parser.parse_args()
    if args.command == "msi-to-ossie":
        _cmd_msi_to_ossie(args)
    elif args.command == "ossie-to-msi":
        try:
            _cmd_ossie_to_msi(args)
        except ValidationError as exc:
            if exc.title != OssieSemanticModel.__name__:
                raise
            errors = exc.errors(include_input=False, include_url=False)
            loc, message = errors[0]["loc"], errors[0]["msg"]
            # A source union error includes a Pydantic branch name, not a document key.
            if len(loc) > 3 and loc[0] == "datasets" and loc[2] == "source":
                for error in errors:
                    detail = error["loc"]
                    if detail[:3] == loc[:3] and len(detail) > 4:
                        loc, message = loc[:3] + detail[4:], error["msg"]
                        break
                else:
                    loc, message = loc[:3], "expected a non-empty string or a table source"
            path = ".".join(map(str, loc)) or "document"
            print(f"Error: {args.input}: {path}: {message}", file=sys.stderr)
            raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
