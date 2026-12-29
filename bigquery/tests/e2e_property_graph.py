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

"""Live sandbox E2E, run explicitly; ordinary pytest never needs credentials.

Run from bigquery/:
    uv run --with jsonschema python tests/e2e_property_graph.py \
        --project PROJECT --report-dir /tmp/ossie-graph-report
"""

import argparse
from copy import deepcopy
import json
import math
from pathlib import Path
import subprocess
import sys
import uuid

import yaml

ROOT = Path(__file__).resolve().parents[1]
STRUCTURED_TABLE_NAMES = {
    "Customers": "顧客",
    "Sales": "Sales 2026",
    "LineItems": "GROUP",
}


def _run(command, text=None):
    result = subprocess.run(command, input=text, text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError(
            f"Command failed: {command}\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout


def _check_key_round_trips(prefix, report, query, cli):
    def dataset(name, key, columns, metrics=()):
        return {
            "name": name,
            "source": prefix + "." + name,
            "primary_key": key,
            "fields": [
                {"name": column, "expression": {"sql": "source." + column}}
                for column in columns
            ],
            "metrics": [
                {"name": name, "expression": {"sql": sql}} for name, sql in metrics
            ],
        }

    employee = {
        "version": "0.3.0.dev0",
        "name": "EmployeeGraph",
        "datasets": [dataset("Employees", ["emp_id"], ["emp_id", "manager_id"])],
        "relationships": [
            {
                "name": "ReportsTo",
                "from": "Employees",
                "to": "Employees",
                "from_columns": ["manager_id"],
                "to_columns": ["emp_id"],
                "cardinality": "ManyToOne",
            }
        ],
    }
    employee["datasets"][0]["metrics"] = [
        {"name": "employee_count", "expression": {"sql": "COUNT(*)"}}
    ]
    reverse = deepcopy(employee)
    reverse["relationships"][0].update(
        from_columns=["emp_id"], to_columns=["manager_id"], cardinality="OneToMany"
    )
    composite = {
        "version": "0.3.0.dev0",
        "name": "TenantGraph",
        "datasets": [
            dataset(
                "TenantSales",
                ["tenant_id", "sale_id"],
                ["tenant_id", "sale_id", "customer_id", "amount"],
                [("revenue", "SUM(amount)"), ("row_count", "COUNT(*)")],
            ),
            dataset(
                "TenantCustomers",
                ["tenant_id", "customer_id"],
                ["tenant_id", "customer_id"],
            ),
        ],
        "relationships": [
            {
                "name": "TenantPurchase",
                "from": "TenantSales",
                "to": "TenantCustomers",
                "from_columns": ["tenant_id", "customer_id"],
                "to_columns": ["tenant_id", "customer_id"],
                "cardinality": "ManyToOne",
            }
        ],
    }
    cases = [
        ("EmployeeGraph", employee, ["manager_id"], ["emp_id"]),
        ("ReverseEmployeeGraph", reverse, ["manager_id"], ["emp_id"]),
        (
            "TenantGraph",
            composite,
            ["tenant_id", "customer_id"],
            ["tenant_id", "customer_id"],
        ),
    ]
    for name, model, from_columns, to_columns in cases:
        source = report / (name + ".yaml")
        graph = report / (name + ".sql")
        source.write_text(yaml.safe_dump(model, sort_keys=False), encoding="utf-8")
        cli(
            "ossie-to-bigquery",
            "-i",
            source,
            "-o",
            graph,
            "--graph-name",
            prefix + "." + name,
        )
        query(graph.read_text(encoding="utf-8"))
        canonical = json.loads(
            query(
                f"SELECT ddl FROM `{prefix}.INFORMATION_SCHEMA.PROPERTY_GRAPHS` WHERE property_graph_name = '{name}'"
            )
        )[0]["ddl"]
        canonical_file = report / (name + "_canonical.sql")
        canonical_file.write_text(canonical, encoding="utf-8")
        imported = report / (name + "_roundtrip.yaml")
        cli("bigquery-to-ossie", "-i", canonical_file, "-o", imported)
        validation = _run(
            [
                sys.executable,
                str(ROOT.parent / "ossie/validation/validate.py"),
                str(imported),
            ]
        )
        assert (
            "Validation PASSED" in validation and "skipping" not in validation.lower()
        ), validation
        (report / (name + "_validation.txt")).write_text(validation, encoding="utf-8")
        result = yaml.safe_load(imported.read_text(encoding="utf-8"))
        relationship = result["relationships"][0]
        assert relationship["from_columns"] == from_columns, relationship
        assert relationship["to_columns"] == to_columns, relationship
        assert relationship["cardinality"] == "ManyToOne", relationship
        if "Employee" in name:
            actual = json.loads(
                query(
                    f"SELECT AGG(Employees_employee_count) AS employee_count FROM GRAPH_EXPAND('{prefix}.{name}')"
                )
            )[0]
            assert int(actual["employee_count"]) == 3, actual
    actual = json.loads(
        query(
            f"SELECT AGG(TenantSales_revenue) AS revenue, AGG(TenantSales_row_count) AS row_count FROM GRAPH_EXPAND('{prefix}.TenantGraph')"
        )
    )[0]
    assert float(actual["revenue"]) == 30, actual
    assert int(actual["row_count"]) == 2, actual
    (report / "key_roundtrips.json").write_text(
        json.dumps(
            {"graphs": [name for name, *_ in cases], "composite_aggregates": actual},
            indent=2,
        ),
        encoding="utf-8",
    )


def _check_review_cases(prefix, dataset_id, report, query, cli, bq):
    """Execute the review reproducers, including directed graph queries."""
    query(f"""CREATE TABLE `{prefix}.ReviewSales` (
        sale_id INT64 NOT NULL, customer_id INT64, amount FLOAT64,
        amount_usd FLOAT64, address STRUCT<city STRING>, revenue_input STRUCT<amount FLOAT64>,
        PRIMARY KEY(sale_id) NOT ENFORCED
    );
    CREATE TABLE `{prefix}.ReviewCustomers` (
        customer_id INT64 NOT NULL, PRIMARY KEY(customer_id) NOT ENFORCED
    )""")
    rows = [
        {
            "sale_id": 1,
            "customer_id": 1,
            "amount": 100,
            "amount_usd": 5,
            "address": {"city": "Paris"},
            "revenue_input": {"amount": 5},
        },
        {
            "sale_id": 2,
            "customer_id": 2,
            "amount": 200,
            "amount_usd": 7,
            "address": {"city": "Tokyo"},
            "revenue_input": {"amount": 7},
        },
        {
            "sale_id": 3,
            "customer_id": None,
            "amount": 500,
            "amount_usd": 11,
            "address": None,
            "revenue_input": {"amount": 11},
        },
    ]
    for table, records in [
        ("ReviewSales", rows),
        ("ReviewCustomers", [{"customer_id": 1}, {"customer_id": 2}]),
    ]:
        path = report / (table + ".jsonl")
        path.write_text("\n".join(json.dumps(row) for row in records) + "\n")
        _run(
            bq
            + [
                "load",
                "--source_format=NEWLINE_DELIMITED_JSON",
                dataset_id + "." + table,
                str(path),
            ]
        )

    metadata = {
        "description": "Sales in USD",
        "ai_context": {
            "synonyms": ["transactions"],
            "instructions": "Use settled sales.",
            "examples": ["What is the revenue?"],
        },
    }
    model = {
        "version": "0.3.0.dev0",
        "name": "ReviewGraph",
        "datasets": [
            {
                "name": "Orders",
                "source": prefix + ".ReviewSales",
                "primary_key": ["sale_id"],
                "fields": [
                    {"name": name, "expression": {"sql": expression}}
                    for name, expression in [
                        ("sale_id", "source.sale_id"),
                        ("customer_id", "source.customer_id"),
                        ("amount", "source.amount_usd"),
                        ("city", "source.address.city"),
                    ]
                ],
                "metrics": [
                    {"name": "cities", "expression": {"sql": "COUNT(city)"}},
                    {"name": "revenue", "expression": {"sql": "SUM(amount)"}},
                    {
                        "name": "nested_revenue",
                        "expression": {"sql": "SUM(source.revenue_input.amount)"},
                    },
                ],
                **deepcopy(metadata),
            },
            {
                "name": "Buyers",
                "source": "bigquery.googleapis.com/projects/"
                + prefix.split(".")[0]
                + "/datasets/"
                + prefix.split(".")[1]
                + "/tables/ReviewCustomers",
                "primary_key": ["customer_id"],
                "fields": [
                    {"name": "customer_id", "expression": {"sql": "source.customer_id"}}
                ],
            },
        ],
        "metrics": [
            {
                "name": "root_revenue",
                "expression": {"sql": "SUM(Orders.amount)"},
                **deepcopy(metadata),
            }
        ],
        "relationships": [
            {
                "name": "OrderedBy",
                "from": "Orders",
                "to": "Buyers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
                "cardinality": "ManyToOne",
                "ai_context": deepcopy(metadata["ai_context"]),
                "nonportable_extensions": [
                    {
                        "vendor_name": "BIGQUERY",
                        "data": {"description": "Order customer"},
                    }
                ],
            }
        ],
    }
    model["datasets"][0]["fields"][2].update(deepcopy(metadata))
    results = []
    for cardinality in ["ManyToOne", "OneToMany", "OneToOne"]:
        current = deepcopy(model)
        relationship = current["relationships"][0]
        relationship["cardinality"] = cardinality
        if cardinality == "OneToMany":
            relationship["from"], relationship["to"] = "Buyers", "Orders"
        name = "Review" + cardinality
        source = report / (name + ".yaml")
        graph = report / (name + ".sql")
        source.write_text(yaml.safe_dump(current, allow_unicode=True, sort_keys=False))
        cli(
            "ossie-to-bigquery",
            "-i",
            source,
            "-o",
            graph,
            "--graph-name",
            prefix + "." + name,
        )
        query(graph.read_text())
        # Exercise the explicit replacement path on an already existing graph.
        cli(
            "ossie-to-bigquery",
            "-i",
            source,
            "-o",
            graph,
            "--graph-name",
            prefix + "." + name,
            "--or-replace",
        )
        query(graph.read_text())
        edge_label = relationship["name"]
        for cycle in range(2):
            actual = json.loads(
                query(f"""SELECT
                    AGG(Orders_root_revenue) AS revenue,
                    AGG(Orders_cities) AS cities,
                    AGG(Orders_revenue) AS renamed_revenue,
                    AGG(Orders_nested_revenue) AS nested_revenue
                FROM GRAPH_EXPAND('{prefix}.{name}')""")
            )[0]
            assert float(actual["revenue"]) == 23, actual
            assert int(actual["cities"]) == 2, actual
            assert float(actual["renamed_revenue"]) == 23, actual
            assert float(actual["nested_revenue"]) == 23, actual
            source_label, target_label = (
                ("Buyers", "Orders")
                if cardinality == "OneToMany"
                else ("Orders", "Buyers")
            )
            source_key, target_key = (
                ("customer_id", "sale_id")
                if cardinality == "OneToMany"
                else ("sale_id", "customer_id")
            )
            pairs = json.loads(
                query(f"""SELECT * FROM GRAPH_TABLE(
                `{prefix}.{name}`
                MATCH (a:{source_label})-[e:{edge_label}]->(b:{target_label})
                RETURN a.{source_key} AS source_id, b.{target_key} AS target_id
            ) ORDER BY source_id, target_id""")
            )
            assert [
                (int(row["source_id"]), int(row["target_id"])) for row in pairs
            ] == [(1, 1), (2, 2)], pairs
            canonical = json.loads(
                query(
                    f"SELECT ddl FROM `{prefix}.INFORMATION_SCHEMA.PROPERTY_GRAPHS` WHERE property_graph_name = '{name}'"
                )
            )[0]["ddl"]
            canonical_file = report / f"{name}_canonical_{cycle}.sql"
            canonical_file.write_text(canonical)
            imported = report / f"{name}_imported_{cycle}.yaml"
            cli("bigquery-to-ossie", "-i", canonical_file, "-o", imported)
            validation = _run(
                [
                    sys.executable,
                    str(ROOT.parent / "ossie/validation/validate.py"),
                    str(imported),
                ]
            )
            assert (
                "Validation PASSED" in validation
                and "skipping" not in validation.lower()
            ), validation
            (report / f"{name}_validation_{cycle}.txt").write_text(validation)
            result = yaml.safe_load(imported.read_text())
            orders = next(
                item for item in result["datasets"] if item["name"] == "Orders"
            )
            for entity in [
                orders,
                next(item for item in orders["fields"] if item["name"] == "amount"),
                next(
                    item for item in orders["metrics"] if item["name"] == "root_revenue"
                ),
            ]:
                for key, value in metadata.items():
                    assert entity[key] == value, (key, entity)
            imported_relationship = result["relationships"][0]
            assert imported_relationship["ai_context"] == metadata["ai_context"]
            assert (
                imported_relationship["nonportable_extensions"]
                == relationship["nonportable_extensions"]
            )
            assert (imported_relationship["from"], imported_relationship["to"]) == (
                relationship["from"],
                relationship["to"],
            )
            results.append(
                {
                    "cardinality": cardinality,
                    "cycle": cycle,
                    "aggregates": actual,
                    "directed_pairs": pairs,
                }
            )
            if cycle == 0:
                edge_label = imported_relationship["name"]
                cli(
                    "ossie-to-bigquery",
                    "-i",
                    imported,
                    "-o",
                    graph,
                    "--graph-name",
                    prefix + "." + name,
                    "--or-replace",
                )
                query(graph.read_text())
    (report / "review_cases.json").write_text(json.dumps(results, indent=2))


def _check_structured_table_sources(
    prefix, model, selections, expected, report, query, cli
):
    results = []
    for width in (1, 2, 3):
        structured = deepcopy(model)
        for dataset in structured["datasets"]:
            dataset["source"] = {
                "kind": "table",
                "identifier": (
                    prefix.split(".") + [STRUCTURED_TABLE_NAMES[dataset["name"]]]
                )[-width:],
            }
        name = f"StructuredGraph{width}"
        source = report / (name + ".yaml")
        source.write_text(yaml.safe_dump(structured, sort_keys=False))
        graph = report / (name + ".sql")
        cli(
            "ossie-to-bigquery",
            "-i",
            source,
            "-o",
            graph,
            "--graph-name",
            prefix + "." + name,
        )
        query(graph.read_text())
        actual = json.loads(
            query(f"SELECT {selections} FROM GRAPH_EXPAND('{prefix}.{name}')")
        )[0]
        for metric, value in expected.items():
            assert math.isclose(float(actual[metric]), value, rel_tol=1e-12), actual
        pairs = json.loads(
            query(f"""SELECT * FROM GRAPH_TABLE(
            `{prefix}.{name}`
            MATCH (s:Sales)-[:SalesCustomer]->(c:Customers)
            RETURN s.sale_key AS sale_id, c.customer_id AS customer_id
        ) ORDER BY sale_id""")
        )
        assert [(int(row["sale_id"]), int(row["customer_id"])) for row in pairs] == [
            (1, 1),
            (2, 1),
            (3, 2),
        ], pairs
        canonical = json.loads(
            query(
                f"SELECT ddl FROM `{prefix}.INFORMATION_SCHEMA.PROPERTY_GRAPHS` "
                f"WHERE property_graph_name = '{name}'"
            )
        )[0]["ddl"]
        canonical_file = report / (name + "_canonical.sql")
        canonical_file.write_text(canonical)
        imported = report / (name + "_imported.yaml")
        cli("bigquery-to-ossie", "-i", canonical_file, "-o", imported)
        result = yaml.safe_load(imported.read_text())
        for dataset in result["datasets"]:
            assert dataset["source"].replace("`", "") == (
                prefix + "." + STRUCTURED_TABLE_NAMES[dataset["name"]]
            )
        validation = _run(
            [
                sys.executable,
                str(ROOT.parent / "ossie/validation/validate.py"),
                str(imported),
            ]
        )
        assert (
            "Validation PASSED" in validation and "skipping" not in validation.lower()
        ), validation
        (report / (name + "_validation.txt")).write_text(validation)
        results.append({"parts": width, "aggregates": actual, "directed_pairs": pairs})
    (report / "structured_sources.json").write_text(json.dumps(results, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--location", default="US")
    parser.add_argument("--report-dir", type=Path, required=True)
    args = parser.parse_args()
    report = args.report_dir
    report.mkdir(parents=True, exist_ok=True)
    dataset = "ossie_export_e2e_" + uuid.uuid4().hex[:12]
    prefix = args.project + "." + dataset
    dataset_id = args.project + ":" + dataset
    bq = ["bq", "--project_id=" + args.project, "--location=" + args.location]

    def query(sql):
        return _run(
            bq
            + [
                "--dataset_id=" + dataset_id,
                "query",
                "--use_legacy_sql=false",
                "--use_cache=false",
                "--maximum_bytes_billed=100000000",
                "--format=prettyjson",
            ],
            sql,
        )

    def cli(*argv):
        _run([sys.executable, "-m", "ossie_bigquery.cli", *map(str, argv)])

    _run(bq + ["mk", "--dataset", "--default_table_expiration=3600", dataset_id])
    try:
        schemas = {
            "Customers": (
                "customer_id INT64 NOT NULL, name STRING, score FLOAT64, PRIMARY KEY(customer_id) NOT ENFORCED",
                "1,Alice,7\n2,Bob,\n",
            ),
            "Sales": (
                "sale_id INT64 NOT NULL, customer_id INT64, amount FLOAT64, PRIMARY KEY(sale_id) NOT ENFORCED",
                "1,1,10\n2,1,\n3,2,30\n",
            ),
            "LineItems": (
                "line_id INT64 NOT NULL, sale_id INT64, PRIMARY KEY(line_id) NOT ENFORCED",
                "11,1\n12,1\n13,2\n14,3\n15,\n",
            ),
            "Employees": (
                "emp_id INT64 NOT NULL, manager_id INT64, PRIMARY KEY(emp_id) NOT ENFORCED",
                "1,\n2,1\n3,1\n",
            ),
            "TenantCustomers": (
                "tenant_id INT64 NOT NULL, customer_id INT64 NOT NULL, PRIMARY KEY(tenant_id,customer_id) NOT ENFORCED",
                "1,1\n2,1\n",
            ),
            "TenantSales": (
                "tenant_id INT64 NOT NULL, sale_id INT64 NOT NULL, customer_id INT64, amount FLOAT64, PRIMARY KEY(tenant_id,sale_id) NOT ENFORCED",
                "1,1,1,10\n2,1,1,20\n",
            ),
        }
        for logical, physical in STRUCTURED_TABLE_NAMES.items():
            schemas[physical] = schemas[logical]
        query(
            ";\n".join(
                f"CREATE TABLE `{prefix}.{name}` ({schema})"
                for name, (schema, _) in schemas.items()
            )
        )
        for name, (_, rows) in schemas.items():
            path = report / (name + ".csv")
            path.write_text(rows)
            _run(
                bq + ["load", "--source_format=CSV", dataset_id + "." + name, str(path)]
            )

        model = yaml.safe_load((ROOT / "tests/fixtures/retail_graph.yaml").read_text())
        for node in model["datasets"]:
            node["source"] = prefix + "." + node["name"]
        # Exercise logical key aliases and the distinction between a declared
        # field and a physical source column with the same name.
        sales = model["datasets"][1]
        sales["fields"][0]["name"] = "sale_key"
        sales["primary_key"] = ["sale_key"]
        sales["fields"][1]["name"] = "cust_ref"
        sales["fields"][2]["expression"]["sql"] = "source.amount * 2"
        model["relationships"][0]["from_columns"] = ["cust_ref"]
        for metric in sales["metrics"]:
            if metric["name"] == "paying_customers":
                metric["expression"]["sql"] = (
                    "COUNT(DISTINCT cust_ref) FILTER (WHERE amount > 0)"
                )
        model["datasets"][2]["fields"][1]["name"] = "sale_ref"
        model["relationships"][1]["from_columns"] = ["sale_ref"]
        model["relationships"][1]["to_columns"] = ["sale_key"]
        source = report / "retail.yaml"
        source.write_text(
            yaml.safe_dump(model, sort_keys=False, allow_unicode=True), encoding="utf-8"
        )
        graph = report / "graph.sql"
        cli(
            "ossie-to-bigquery",
            "-i",
            source,
            "-o",
            graph,
            "--graph-name",
            prefix + ".SalesGraph",
        )
        query(graph.read_text())

        expressions = {
            "revenue": "Sales_total_revenue",
            "sales": "Sales_sale_count",
            "average_amount": "Sales_average_amount",
            "positive_revenue": "Sales_positive_revenue",
            "revenue_per_sale": "Sales_revenue_per_sale",
            "paying_customers": "Sales_paying_customers",
            "customers": "Customers_customer_count",
            "average_score": "Customers_average_score",
            "lines": "LineItems_line_count",
            "minimum": "Sales_minimum_amount",
            "maximum": "Sales_maximum_amount",
            "average_nonnull": "Sales_average_nonnull",
            "nonnull_count": "Sales_nonnull_count",
            "distinct_revenue": "Sales_distinct_revenue",
            "positive_count": "Sales_positive_count",
            "raw_revenue": "Sales_raw_revenue",
        }
        expected = {
            "revenue": 80,
            "sales": 3,
            "average_amount": 80 / 3,
            "positive_revenue": 80,
            "revenue_per_sale": 80 / 3,
            "paying_customers": 2,
            "customers": 2,
            "average_score": 3.5,
            "lines": 5,
            "minimum": 20,
            "maximum": 60,
            "average_nonnull": 40,
            "nonnull_count": 2,
            "distinct_revenue": 80,
            "positive_count": 2,
            "raw_revenue": 40,
        }
        selections = ", ".join(
            f"AGG({measure}) AS {name}" for name, measure in expressions.items()
        )
        results = []
        graph_names = ["SalesGraph", "RoundTripGraph", "StableGraph"]
        for cycle, graph_name in enumerate(graph_names):
            actual = json.loads(
                query(f"SELECT {selections} FROM GRAPH_EXPAND('{prefix}.{graph_name}')")
            )[0]
            for name, value in expected.items():
                assert math.isclose(float(actual[name]), value, rel_tol=1e-12), (
                    name,
                    actual[name],
                    value,
                )
            results.append(actual)
            if graph_name != "StableGraph":
                canonical = json.loads(
                    query(
                        f"SELECT ddl FROM `{prefix}.INFORMATION_SCHEMA.PROPERTY_GRAPHS` WHERE property_graph_name = '{graph_name}'"
                    )
                )[0]["ddl"]
                suffix = "" if cycle == 0 else "_2"
                ddl_file = report / ("canonical" + suffix + ".sql")
                ddl_file.write_text(canonical, encoding="utf-8")
                imported = report / ("roundtrip" + suffix + ".yaml")
                cli("bigquery-to-ossie", "-i", ddl_file, "-o", imported)
                validation = _run(
                    [
                        sys.executable,
                        str(ROOT.parent / "ossie/validation/validate.py"),
                        str(imported),
                    ]
                )
                (report / ("validation" + suffix + ".txt")).write_text(validation)
                assert (
                    "Validation PASSED" in validation
                    and "skipping" not in validation.lower()
                ), validation
                roundtrip = yaml.safe_load(imported.read_text())
                revenue = next(
                    metric
                    for node in roundtrip["datasets"]
                    if node["name"] == "Sales"
                    for metric in node["metrics"]
                    if metric["name"] == "total_revenue"
                )
                original = model["datasets"][1]["metrics"][0]
                for key in ["description", "ai_context", "nonportable_extensions"]:
                    assert revenue[key] == original[key], key
                amount = next(
                    item
                    for node in roundtrip["datasets"]
                    if node["name"] == "Sales"
                    for item in node["fields"]
                    if item["name"] == "amount"
                )
                for key in ["description", "nonportable_extensions"]:
                    assert amount[key] == sales["fields"][2][key], key
                next_graph = report / ("roundtrip.sql" if cycle == 0 else "stable.sql")
                cli(
                    "ossie-to-bigquery",
                    "-i",
                    imported,
                    "-o",
                    next_graph,
                    "--graph-name",
                    prefix + "." + graph_names[cycle + 1],
                )
                if cycle == 1:
                    first = (report / "roundtrip.sql").read_text().splitlines()[1:]
                    second = next_graph.read_text().splitlines()[1:]
                    assert first == second, "DDL changed after initial normalization"
                query(next_graph.read_text())
        _check_structured_table_sources(
            prefix, model, selections, expected, report, query, cli
        )
        _check_key_round_trips(prefix, report, query, cli)
        _check_review_cases(prefix, dataset_id, report, query, cli, bq)
        summary = {
            "project": args.project,
            "dataset": dataset,
            "aggregate_assertions": 124,
            "directed_query_assertions": 9,
            "ddl_fixed_point": "passed",
            "results": results,
            "metadata": "passed",
            "validator": "passed",
            "python": sys.version,
            "bq": _run(["bq", "version"]).strip(),
        }
        (report / "results.json").write_text(json.dumps(summary, indent=2))
        print(
            "PASS: 124 live aggregate assertions, 9 directed graph queries, structured table sources, stable repeated DDL, self/composite-key round-trips, metadata and pinned validation"
        )
    finally:
        _run(bq + ["rm", "-r", "-f", "-d", dataset_id])
        check = subprocess.run(
            bq + ["show", "--format=prettyjson", dataset_id],
            capture_output=True,
            text=True,
        )
        if check.returncode == 0 or "Not found" not in check.stdout + check.stderr:
            raise RuntimeError(
                "Could not verify temporary dataset removal: "
                + check.stdout
                + check.stderr
            )
        (report / "cleanup.txt").write_text(
            "Temporary dataset removed and verified absent: " + dataset_id + "\n"
        )
        print("Temporary dataset removed and verified absent: " + dataset_id)


if __name__ == "__main__":
    main()
