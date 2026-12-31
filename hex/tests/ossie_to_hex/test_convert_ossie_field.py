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

from collections.abc import Iterator

import pytest
from inline_snapshot import snapshot
from ossie import (
    OssieAIContextObject,
    OssieDefaultAggregation,
    OssieDimension,
    OssieFieldExtendedMetadata,
    OssieNonportableExtension,
    OssieTimeGranularity,
)

from ossie_hex.hex import HexDataType, HexVisibility
from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.convert_ossie_field import convert_ossie_field
from tests.ossie_to_hex.utils import Quick
from tests.utils import problems_snapshot


@pytest.fixture
def ctx() -> Iterator[ExportContext]:
    ctx = ExportContext()
    ctx._set_dialects(None, "duckdb")
    ctx.hex_ids.set_for_dataset("dataset", "dataset")
    ctx.hex_ids.set_for_field("dataset", "foo", "foo")
    unique_dimension_ids = set()
    dataset_name = "dataset"
    with ctx.fields_scope(
        unique_dimension_ids=unique_dimension_ids,
        dataset_name=dataset_name,
    ):
        yield ctx


def test_preserve_name(ctx: ExportContext) -> None:
    name = "foo"
    foo = Quick.field(name, "String", "foo")
    result = convert_ossie_field(foo, ctx=ctx)
    assert result is not None
    assert result.id == name
    assert not ctx.problems


def test_preserve_description(ctx: ExportContext) -> None:
    description = "Foo bar baz"
    foo = Quick.field("foo", "String", "foo", description=description)
    result = convert_ossie_field(foo, ctx=ctx)
    assert result is not None
    assert result.description == description
    assert not ctx.problems


def test_preserve_display_name(ctx: ExportContext) -> None:
    foo = Quick.field("foo", "String", "foo", display_name="Foobar")
    result = convert_ossie_field(foo, ctx=ctx)
    assert result is not None
    assert result.name == "Foobar"
    assert not ctx.problems


def test_warns_about_label(ctx: ExportContext) -> None:
    foo = Quick.field("foo", "String", "foo", label="Foobar")
    result = convert_ossie_field(foo, ctx=ctx)
    assert result is not None
    assert result.name == "Foo"
    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_hidden_field_is_internal(ctx: ExportContext) -> None:
    extended_metadata = OssieFieldExtendedMetadata(hidden=True)
    foo = Quick.field("foo", "String", "foo", extended_metadata=extended_metadata)
    result = convert_ossie_field(foo, ctx=ctx)
    assert result is not None
    assert result.visibility == HexVisibility.INTERNAL
    assert not ctx.problems


def test_not_hidden_field_is_public(ctx: ExportContext) -> None:
    extended_metadata = OssieFieldExtendedMetadata(hidden=False)
    foo = Quick.field("foo", "String", "foo", extended_metadata=extended_metadata)
    result = convert_ossie_field(foo, ctx=ctx)
    assert result is not None
    assert result.visibility == HexVisibility.PUBLIC
    assert not ctx.problems


def test_defaults_to_string_datatype(ctx: ExportContext) -> None:
    datatype = None
    foo = Quick.field("foo", datatype, "foo")
    result = convert_ossie_field(foo, ctx=ctx)
    assert result is not None
    assert result.type == HexDataType.STRING
    assert not ctx.problems


def test_does_not_warn_about_dimension_is_time_with_temporal(
    ctx: ExportContext,
) -> None:
    datatype = "Date"
    dimension = OssieDimension(is_time=True)
    foo = Quick.field("foo", datatype, "foo", dimension=dimension)
    convert_ossie_field(foo, ctx=ctx)
    assert not ctx.problems


def test_warns_about_dimension_is_time_when_not_temporal(ctx: ExportContext) -> None:
    datatype = "Integer"
    dimension = OssieDimension(is_time=True)
    foo = Quick.field("foo", datatype, "foo", dimension=dimension)
    convert_ossie_field(foo, ctx=ctx)
    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_warns_about_ai_context(ctx: ExportContext) -> None:
    ai_context = OssieAIContextObject(synonyms=("bar", "baz"))
    foo = Quick.field("foo", "String", "foo", ai_context=ai_context)
    convert_ossie_field(foo, ctx=ctx)
    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_warns_about_custom_extensions(ctx: ExportContext) -> None:
    custom_extension = OssieNonportableExtension(vendor_name="foo", data={"foo": "bar"})
    foo = Quick.field(
        "foo",
        "String",
        "foo",
        nonportable_extensions=[custom_extension],
    )
    convert_ossie_field(foo, ctx=ctx)
    assert problems_snapshot(ctx.problems) == snapshot("[WARNING] Not supported")


def test_converts_expression(ctx: ExportContext) -> None:
    foo = Quick.field("foo", "String", "foo")
    result = convert_ossie_field(foo, ctx=ctx)
    assert result is not None
    assert result.expr_sql == snapshot("foo")
    assert not ctx.problems


def test_warns_about_unsupported_field_metadata(ctx: ExportContext) -> None:
    metadata = OssieFieldExtendedMetadata(
        hidden=True,
        group_labels=["Sales", "Orders"],
        default_aggregation=OssieDefaultAggregation.MIN,
        default_time_granularity=OssieTimeGranularity.MONTH,
    )
    foo = Quick.field(
        "foo",
        "Date",
        "foo",
        dimension=OssieDimension(is_time=True),
        extended_metadata=metadata,
    )

    result = convert_ossie_field(foo, ctx=ctx)

    assert result is not None
    assert result.visibility == HexVisibility.INTERNAL
    assert problems_snapshot(ctx.problems, include_causes=True) == snapshot("""\
[WARNING] Not supported
Cause: ['fields', 'foo', 'extended_metadata', 'group_labels']

[WARNING] Not supported
Cause: ['fields', 'foo', 'extended_metadata', 'default_aggregation']

[WARNING] Not supported
Cause: ['fields', 'foo', 'extended_metadata', 'default_time_granularity']""")
