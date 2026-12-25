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

"""A small two-table star, exported as the canonical ``semantido-star`` document
of the shared interop matrix.

It has a three-part source, one foreign key, a column whose database name
differs from its Python attribute, an audit timestamp, a flag and an email.
Regenerate ``trading_star.ossie.yaml`` after an intended output change (run in
``semantido/``, then restore the license header):

    uv run ossie-semantido semantido-to-ossie -m trading_star \\
        -p tests/fixtures/trading_star -n trading_star \\
        -o tests/fixtures/trading_star/trading_star.ossie.yaml
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Numeric,
    String,
)
from sqlalchemy.orm import relationship

from semantido import SemanticDeclarativeBase, semantic_table
from semantido.generators.semantic_layer import PrivacyLevel


@semantic_table(description="Legal entities.", synonyms=["counterparties"])
class Party(SemanticDeclarativeBase):
    __tablename__ = "party"
    __table_args__ = {"schema": "main.ref"}

    party_id = Column(BigInteger, primary_key=True)
    party_name = Column("nm", String(200))
    party_name_synonyms = ["counterparty name"]


@semantic_table(
    description="One row per trade.",
    time_dimension="executed_at",
    sql_filters=["is_cancelled = FALSE"],
    business_context="Notional is unsigned.",
)
class Trade(SemanticDeclarativeBase):
    __tablename__ = "trade"
    __table_args__ = {"schema": "main.ref"}

    trade_id = Column(BigInteger, primary_key=True)
    party_id = Column(BigInteger, ForeignKey("main.ref.party.party_id"))
    executed_at = Column(DateTime)
    created_at = Column(DateTime)
    notional = Column(Numeric(18, 2))
    notional_description = "Unsigned notional."
    is_cancelled = Column(Boolean)
    trader_email = Column(String(200))
    trader_email_privacy_level = PrivacyLevel.CONFIDENTIAL

    party = relationship("Party")
    party_relationship_description = "The party that traded."
