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


"""Conditional SQL `CASE WHEN ... THEN ... [ELSE NULL] END` in `FormulaParser`.

`FormulaParser` desugars single-branch `CASE WHEN <cond> THEN <expr> END`
(and the explicit `ELSE NULL` form) to `WhereExpr(<expr>, <cond>)`, `=` and
`<>` to `BinOp.EQ` / `BinOp.NE`, and `IS [NOT] NULL` to `Negation`, so every
existing visitor and downstream converter handles them without new AST nodes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ossie_ontology.expr.factory import MappingFormulaParserFactory
from ossie_ontology.expr.formula.model import (
    Conjunction,
    DatasetFieldHandle,
    DatasetRefHandle,
    DotJoinHandle,
    LiteralHandle,
    Negation,
    WhereExpr,
)
from ossie_ontology.expr.formula.parser import FormulaParser
from ossie_ontology.expr.model import Expression
from ossie_ontology.model import Dataset, DatasetField, OntologyComponent, SemanticModel
from ossie_ontology.parser import OssieParser


def _semantic_model() -> SemanticModel:
    sm = SemanticModel(name="test_model")
    for ds_name, fields in (
        ("FLIGHT", ("id", "diverted", "cancelled")),
        ("EMPLOYEE", ("EMPLOYEE_ID", "MANAGER_ID")),
        ("CUSTOMER_SALES_AREA", ("BUSINESS_PARTNER", "DELIVERY_BLOCK")),
    ):
        sm.add_dataset(
            Dataset(
                name=ds_name,
                source=ds_name,
                fields=[DatasetField(name=f, expression=f) for f in fields],
            )
        )
    return sm


def _tree(node):
    """Render an AST as nested tuples for structural equality checks."""
    if isinstance(node, WhereExpr):
        return ("WHERE", _tree(node.expr()), _tree(node.formula()))
    if isinstance(node, Conjunction):
        return ("AND", _tree(node.left()), _tree(node.right()))
    if isinstance(node, Negation):
        return ("NOT", _tree(node.arg()))
    if isinstance(node, Expression):
        return (node.op().value, *(_tree(arg) for arg in node.args()))
    if isinstance(node, DotJoinHandle):
        return (".", _tree(node._handle1), _tree(node._handle2))
    if isinstance(node, DatasetRefHandle):
        return node.name()
    if isinstance(node, DatasetFieldHandle):
        return node._field.name
    if isinstance(node, LiteralHandle):
        return repr(node._key())
    raise AssertionError(f"Unexpected node: {node!r}")


@pytest.mark.parametrize(
    "case_expr, where_expr",
    [
        (
            "CASE WHEN FLIGHT.diverted = TRUE THEN FLIGHT.id END",
            "FLIGHT.id WHERE ( FLIGHT.diverted == TRUE )",
        ),
        (
            "CASE WHEN FLIGHT.cancelled = TRUE THEN FLIGHT.id ELSE NULL END",
            "FLIGHT.id WHERE ( FLIGHT.cancelled == TRUE )",
        ),
        (
            "CASE WHEN CUSTOMER_SALES_AREA.DELIVERY_BLOCK <> '' THEN CUSTOMER_SALES_AREA.BUSINESS_PARTNER END",
            "CUSTOMER_SALES_AREA.BUSINESS_PARTNER WHERE ( CUSTOMER_SALES_AREA.DELIVERY_BLOCK != '' )",
        ),
        (
            "CASE WHEN FLIGHT.diverted = TRUE AND FLIGHT.cancelled <> TRUE THEN FLIGHT.id END",
            "FLIGHT.id WHERE ( FLIGHT.diverted == TRUE AND FLIGHT.cancelled != TRUE )",
        ),
    ],
)
def test_case_when_desugars_to_same_ast_as_where(case_expr: str, where_expr: str):
    parser = FormulaParser(OntologyComponent(), _semantic_model())
    assert _tree(parser.parse_formula(case_expr)) == _tree(parser.parse_formula(where_expr))


@pytest.mark.parametrize(
    "raw_expr, expected",
    [
        (
            "CASE WHEN EMPLOYEE.MANAGER_ID IS NOT NULL THEN EMPLOYEE.EMPLOYEE_ID END",
            ("WHERE", (".", "EMPLOYEE", "EMPLOYEE_ID"), ("NOT", ("NOT", (".", "EMPLOYEE", "MANAGER_ID")))),
        ),
        (
            "CASE WHEN EMPLOYEE.MANAGER_ID IS NULL THEN EMPLOYEE.EMPLOYEE_ID END",
            ("WHERE", (".", "EMPLOYEE", "EMPLOYEE_ID"), ("NOT", (".", "EMPLOYEE", "MANAGER_ID"))),
        ),
    ],
)
def test_case_when_with_is_null_checks(raw_expr: str, expected):
    parser = FormulaParser(OntologyComponent(), _semantic_model())
    assert _tree(parser.parse_formula(raw_expr)) == expected


@pytest.mark.parametrize(
    "raw_expr",
    [
        "CASE WHEN FLIGHT.diverted = TRUE THEN FLIGHT.id END",
        "CASE WHEN EMPLOYEE.MANAGER_ID IS NOT NULL THEN EMPLOYEE.EMPLOYEE_ID END",
        "CASE WHEN CUSTOMER_SALES_AREA.DELIVERY_BLOCK <> '' THEN CUSTOMER_SALES_AREA.BUSINESS_PARTNER END",
        "CASE WHEN CUSTOMER_SALES_AREA.DELIVERY_BLOCK <> '' THEN CUSTOMER_SALES_AREA.BUSINESS_PARTNER ELSE NULL END",
    ],
)
def test_mapping_factory_validates_case_when(raw_expr: str):
    factory = MappingFormulaParserFactory()
    formula = factory(raw_expr, ontology=OntologyComponent(), semantic_model=_semantic_model())
    assert formula.raw_expr == raw_expr


@pytest.mark.parametrize(
    "bad_expr, match",
    [
        (
            "CASE WHEN FLIGHT.typo = TRUE THEN FLIGHT.id END",
            "Undefined column 'typo' for dataset 'FLIGHT'",
        ),
        (
            "CASE WHEN FLIGHT.diverted = TRUE THEN FLIGHT.typo END",
            "Undefined column 'typo' for dataset 'FLIGHT'",
        ),
    ],
)
def test_mapping_factory_catches_unknown_columns_in_case_when(bad_expr: str, match: str):
    factory = MappingFormulaParserFactory()
    with pytest.raises(ValueError, match=match):
        factory(bad_expr, ontology=OntologyComponent(), semantic_model=_semantic_model())


@pytest.mark.parametrize(
    "unsupported_expr",
    [
        "CASE WHEN FLIGHT.diverted = TRUE THEN FLIGHT.id ELSE 0 END",
        "CASE WHEN FLIGHT.diverted = TRUE THEN FLIGHT.id WHEN FLIGHT.cancelled = TRUE THEN FLIGHT.id END",
    ],
)
def test_unsupported_case_forms_are_rejected(unsupported_expr: str):
    parser = FormulaParser(OntologyComponent(), _semantic_model())
    with pytest.raises(ValueError, match="Unable to parse"):
        parser.parse_formula(unsupported_expr)


def test_ossie_parser_roundtrips_case_when_mapping(tmp_path: Path):
    spec_path = tmp_path / "case_when.yaml"
    spec_path.write_text(
        """version: 0.3.0.dev0
name: CaseWhenTest
concepts:
  - name: FlightId
    type: ValueType
    extends: [String]
  - name: Flight
    type: EntityType
    identify_by: [id]
    relationships:
      - name: id
        roles:
          - concept: FlightId
        multiplicity: OneToOne
        verbalizes:
          - "{Flight} has id {FlightId}"
      - name: diverted
        verbalizes:
          - "{Flight} was diverted"
ontology_mappings:
  - name: FlightsMapping
    semantic_model:
      version: 0.3.0.dev0
      name: FlightsModel
      datasets:
        - name: FLIGHT
          source: FLIGHT
          fields:
            - name: id
              expression: { sql: id }
            - name: diverted
              expression: { sql: diverted }
    concept_mappings:
      - concept: Flight
        object_mappings:
          - referent_mappings:
              - relationship: id
                expression: FLIGHT.id
        link_mappings:
          - object_mapping:
              referent_mappings:
                - relationship: id
                  expression: CASE WHEN FLIGHT.diverted = TRUE THEN FLIGHT.id END
            relationship: diverted
""",
        encoding="utf-8",
    )
    parsed = OssieParser().parse(spec_path)
    mapping = parsed.ontology_mappings[0]
    flight_cm = mapping.concept_mappings[0]
    link_formula = flight_cm.link_mappings[0].object_mapping.referent_mappings[0].expression
    assert isinstance(link_formula.expr()[0], WhereExpr)
