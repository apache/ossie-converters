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
        _check_key_round_trips(prefix, report, query, cli)
        summary = {
            "project": args.project,
            "dataset": dataset,
            "aggregate_assertions": 50,
            "ddl_fixed_point": "passed",
            "results": results,
            "metadata": "passed",
            "validator": "passed",
            "python": sys.version,
            "bq": _run(["bq", "version"]).strip(),
        }
        (report / "results.json").write_text(json.dumps(summary, indent=2))
        print(
            "PASS: 50 live aggregate assertions, stable repeated DDL, self/composite-key round-trips, metadata and pinned validation"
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
