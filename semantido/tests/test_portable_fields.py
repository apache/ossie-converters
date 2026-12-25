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
    Numeric,
    String,
    Time,
)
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
    executed_at = Column("exec_ts", DateTime)
    value_date = Column(Date)
    cutoff = Column(Time)
    created_at = Column(DateTime)
    loaded_at = Column(DateTime)
    loaded_at_is_time_dimension = True
    notional = Column("Notional Amt", Numeric(18, 2))
    rate = Column(Float)
    order = Column(Integer)
    qualify = Column(Integer)
    margin = Column("margin.initial", Numeric(18, 2))
    quoted = Column('a"b', Integer)
    is_cancelled = Column(Boolean)
    email = Column(String(200))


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
        ("exec_ts", True),  # the declared axis
        ("value_date", True),
        ("created_at", False),  # audit timestamp
        ("loaded_at", True),  # audit name, but declared as a time dimension
        ("cutoff", False),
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
            (d["name"], f["name"]): (f["expression"], f.get("dimension"), f["datatype"])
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


def test_quoted_names_are_read_back_as_plain_columns(document):
    result = ossie_to_semantido_source(document)
    compile(result.output, "<generated>", "exec")
    assert not [
        i
        for i in result.issues
        if i.issue_type is ConverterIssueType.NON_ANSI_EXPRESSION_DROPPED
    ]


def test_interop_fixture_is_current(tmp_path):
    # interop/manifest.yaml registers this file as a canonical document, so it
    # must stay what the converter writes. A separate process keeps its models
    # out of the shared registry.
    fixture = FIXTURES / "trading_star"
    output = tmp_path / "out.yaml"
    subprocess.run(
        [sys.executable, "-m", "ossie_semantido.cli", "semantido-to-ossie"]
        + ["-m", "trading_star", "-p", str(fixture)]
        + ["-n", "trading_star", "-o", str(output)],
        check=True,
    )
    expected = (fixture / "trading_star.ossie.yaml").read_text(encoding="utf-8")
    assert yaml.safe_load(output.read_text(encoding="utf-8")) == yaml.safe_load(expected)
    OssieSemanticModel.from_ossie_yaml(expected)
