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

"""Portable ``sql`` expressions and ``dimension`` blocks (semantido -> Ossie),
checked against semantido's own Ossie exporter."""

import subprocess
import sys

import pytest
import yaml
from ossie import OssieSemanticModel
from semantido import SemanticBase, semantic_table
from semantido.exporters import to_ossie_dict
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Interval,
    Numeric,
    String,
    Time,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase

from ossie_semantido.converter_issues import ConverterIssueType
from ossie_semantido.ossie_to_semantido import ossie_to_semantido_source
from ossie_semantido.semantido_to_ossie import semantic_layer_to_ossie
from tests.helpers import FIXTURES


class _Base(SemanticBase, DeclarativeBase):
    """Isolated base so this module does not pollute the shared registry."""


@semantic_table(description="Legal entities.")
class Party(_Base):
    __tablename__ = "party"

    id = Column("PARTY_ID", BigInteger, primary_key=True)
    name = Column("nm", String(200))


@semantic_table(description="One row per trade.", time_dimension="executed_at")
class Trade(_Base):
    __tablename__ = "trade"

    trade_id = Column(Integer, primary_key=True)
    party = Column("party_ref", BigInteger, ForeignKey("party.PARTY_ID"))
    executed_at = Column("Executed At", DateTime)
    value_date = Column(Date)
    cutoff = Column(Time)
    hold = Column(Interval)
    created_at = Column(DateTime)
    loaded_at = Column(DateTime)
    loaded_at_is_time_dimension = True
    fiscal_year = Column(Integer)
    fiscal_year_is_time_dimension = True
    notional = Column("Notional Amt", Numeric(18, 2))
    rate = Column(Float)
    order = Column(Integer)
    qualify = Column(Integer)
    margin = Column("margin.initial", Numeric(18, 2))
    quoted = Column('a"b', Integer)
    is_cancelled = Column(Boolean)
    email = Column(String(200))


def _export(module, path, output):
    """Load a models module through the CLI and return the document it writes.

    A separate process keeps the models out of the shared registry.
    """
    subprocess.run(
        [sys.executable, "-m", "ossie_semantido.cli", "semantido-to-ossie"]
        + ["-m", module, "-p", str(path), "-n", module, "-o", str(output)],
        check=True,
    )
    return output.read_text(encoding="utf-8")


@pytest.fixture(name="layer")
def layer_fixture():
    return _Base.sync_semantic_layer()


@pytest.fixture(name="document")
def document_fixture(layer):
    return semantic_layer_to_ossie(layer, model_name="trading").output


def _fields(document, dataset):
    model = next(d for d in document.datasets if d.name == dataset)
    return {f.name: f for f in model.fields}


def test_expressions_are_portable_sql_only(document):
    for dataset in document.datasets:
        for field in dataset.fields:
            assert field.expression.sql
            assert not field.expression.nonportable_dialects


@pytest.mark.parametrize(
    "dataset, column, sql",
    [
        ("party", "PARTY_ID", '"PARTY_ID"'),  # case-sensitive
        ("party", "nm", "nm"),  # renamed: the database name, not the attribute
        ("trade", "Executed At", '"Executed At"'),
        ("trade", "Notional Amt", '"Notional Amt"'),
        ("trade", "order", '"order"'),  # reserved in SQLAlchemy
        ("trade", "qualify", '"qualify"'),  # reserved in Ossie only
        ("trade", "margin.initial", '"margin.initial"'),
        ("trade", 'a"b', '"a""b"'),
    ],
)
def test_expression_is_the_quoted_database_column(document, dataset, column, sql):
    assert _fields(document, dataset)[column].expression.sql == sql


@pytest.mark.parametrize(
    "column, is_time",
    [
        ("Executed At", True),  # the declared axis
        ("value_date", True),
        ("created_at", False),  # audit timestamp
        ("loaded_at", True),  # audit name, but declared as a time dimension
        ("fiscal_year", True),  # not a date, but declared as a time dimension
        ("cutoff", False),
        ("hold", False),  # a duration, not a point in time
        ("trade_id", False),  # primary key
        ("party_ref", False),  # foreign key
        ("is_cancelled", False),
        ("email", False),
        ("Notional Amt", None),  # plain numbers stay available to aggregate
        ("rate", None),
    ],
)
def test_dimension_block(document, column, is_time):
    dimension = _fields(document, "trade")[column].dimension
    assert (dimension.is_time if dimension else None) is is_time


def test_fields_match_the_semantido_exporter(layer, document):
    def shape(datasets):
        return {
            (d["name"], f["name"]): (
                f["expression"],
                f.get("dimension"),
                f.get("datatype"),
            )
            for d in datasets
            for f in d["fields"]
        }

    ours = yaml.safe_load(document.to_ossie_yaml())
    theirs = to_ossie_dict(layer, model_name="trading")
    assert shape(ours["datasets"]) == shape(theirs["datasets"])


def test_keys_and_joins_name_declared_fields(document):
    names = {d.name: {f.name for f in d.fields} for d in document.datasets}
    for dataset in document.datasets:
        assert set(dataset.primary_key) <= names[dataset.name]
    (relationship,) = document.relationships
    assert relationship.from_columns == ["party_ref"]
    assert relationship.to_columns == ["PARTY_ID"]
    assert set(relationship.from_columns) <= names["trade"]
    assert set(relationship.to_columns) <= names["party"]


def test_quoted_names_are_read_back_as_plain_columns(document, tmp_path):
    result = ossie_to_semantido_source(document)
    assert not [
        i
        for i in result.issues
        if i.issue_type is ConverterIssueType.NON_ANSI_EXPRESSION_DROPPED
    ]

    # The generated module must load and sync, not just compile, and export the
    # same fields again: database names, types, and time roles, including a time
    # dimension that is not an identifier and declared secondary time axes.
    (tmp_path / "generated.py").write_text(result.output, encoding="utf-8")
    again = OssieSemanticModel.from_ossie_yaml(
        _export("generated", tmp_path, tmp_path / "again.yaml")
    )
    assert again.datasets == document.datasets
    assert again.relationships == document.relationships


def test_interval_is_read_back_as_a_duration(document):
    assert _fields(document, "trade")["hold"].datatype is None
    source = ossie_to_semantido_source(document).output
    assert "hold = Column(Interval)" in source
    assert "Executed_At = Column('Executed At', DateTime)" in source


def test_dialect_interval_is_read_back_as_a_duration():
    # Dialect types such as postgresql.INTERVAL are reported as INTERVAL.
    class Base(SemanticBase, DeclarativeBase):
        pass

    @semantic_table(description="Tasks.")
    class _Task(Base):
        __tablename__ = "task"
        id = Column(Integer, primary_key=True)
        took = Column(postgresql.INTERVAL)

    layer = Base.sync_semantic_layer()
    document = semantic_layer_to_ossie(layer, model_name="tasks").output
    result = ossie_to_semantido_source(document)
    assert "took = Column(Interval)" in result.output
    assert not result.issues


def test_time_flag_is_generated_only_where_it_is_needed(document):
    source = ossie_to_semantido_source(document).output
    flags = [line.strip() for line in source.splitlines() if "_is_time_dim" in line]
    assert flags == [
        "loaded_at_is_time_dimension = True",
        "fiscal_year_is_time_dimension = True",
    ]


def test_interop_fixture_is_current(tmp_path):
    # interop/manifest.yaml registers this file as a canonical document, so it
    # must stay what the converter writes.
    fixture = FIXTURES / "trading_star"
    output = _export("trading_star", fixture, tmp_path / "out.yaml")
    expected = (fixture / "trading_star.ossie.yaml").read_text(encoding="utf-8")
    assert yaml.safe_load(output) == yaml.safe_load(expected)
    OssieSemanticModel.from_ossie_yaml(expected)
