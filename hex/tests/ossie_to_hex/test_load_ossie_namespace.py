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

from ossie_hex.ossie_to_hex.context import ExportContext
from ossie_hex.ossie_to_hex.load_ossie_namespace import load_ossie_namespace
from tests.ossie_to_hex.utils import Quick


def test_membership_uses_exact_declared_names() -> None:
    ctx = ExportContext()
    orders = Quick.dataset("orders", "public.orders", [("amount", "Integer", "amount")])
    customers = Quick.dataset("customers", "public.customers", [])
    sales = Quick.semantic_model("sales", [orders, customers], [], [])

    load_ossie_namespace(sales, ctx=ctx)

    assert ctx.ossie_namespace.has_dataset("customers")
    assert not ctx.ossie_namespace.has_dataset("CUSTOMERS")
    assert ctx.ossie_namespace.has_field("orders", "amount")
    assert not ctx.ossie_namespace.has_field("orders", "AMOUNT")
