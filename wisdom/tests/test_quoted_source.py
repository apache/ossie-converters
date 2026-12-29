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

"""Quoted identifiers in a dataset source survive both directions."""

from ossie import OssieSemanticModel
from ossie_wisdom import OssieToWisdomConverter, WisdomToOssieConverter


def _document(*sources):
    return OssieSemanticModel.model_validate(
        {
            "version": "0.3.0.dev0",
            "name": "shop",
            "datasets": [
                {
                    "name": f"t{i}",
                    "source": source,
                    "primary_key": ["id"],
                    "fields": [
                        {"name": "id", "datatype": "Integer", "expression": {"sql": "id"}}
                    ],
                }
                for i, source in enumerate(sources)
            ],
        }
    )


def _locations(export):
    return {
        table["zsheet_json"]["ref"]["name"]: table["zsheet_json"]["location"]
        for table in export["tables"]
    }


def test_export_unquotes_source_parts_and_keeps_a_dot_inside_them():
    export = OssieToWisdomConverter().convert(
        _document('commerce.sales."cube"', 'sales."order.items"')
    ).output
    locations = _locations(export)
    assert (locations["t0"].get("database"), locations["t0"]["schema"], locations["t0"]["dbTable"]) == (
        "commerce",
        "sales",
        "cube",
    )
    assert (locations["t1"].get("database", ""), locations["t1"]["schema"], locations["t1"]["dbTable"]) == (
        "",
        "sales",
        "order.items",
    )


def test_import_quotes_a_source_part_that_needs_it():
    export = OssieToWisdomConverter().convert(_document('sales."order.items"')).output
    document = WisdomToOssieConverter().convert(export).output
    assert document.datasets[0].source == 'sales."order.items"'


def test_plain_source_stays_unquoted():
    export = OssieToWisdomConverter().convert(_document("commerce.sales.orders")).output
    document = WisdomToOssieConverter().convert(export).output
    assert document.datasets[0].source == "commerce.sales.orders"
