-- Licensed to the Apache Software Foundation (ASF) under one
-- or more contributor license agreements.  See the NOTICE file
-- distributed with this work for additional information
-- regarding copyright ownership.  The ASF licenses this file
-- to you under the Apache License, Version 2.0 (the
-- "License"); you may not use this file except in compliance
-- with the License.  You may obtain a copy of the License at
--
--   http://www.apache.org/licenses/LICENSE-2.0
--
-- Unless required by applicable law or agreed to in writing,
-- software distributed under the License is distributed on an
-- "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
-- KIND, either express or implied.  See the License for the
-- specific language governing permissions and limitations
-- under the License.

-- [METRIC_UNDEFINED_BY_SPEC] at metrics[0]: metric 'weighted_qty' is left out: the arguments of 'SUM(sales.qty * customers.rate)' read datasets ['customers', 'sales'], which Layer 3 rejects (E_AMBIGUOUS_MEASURE_GRAIN, wide_table_semantics.md Section 5.2)

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`shop__customers` (
  description: 'ossie.model: "shop", ossie.dataset: "customers"'
  reaggregate: true
  entities:
    `customer_id` PRIMARY
  dimensions:
    `customer_id`,
    `name`,
    `rate`,
    `region`
  metrics:
    `customer_count`
) AS
grain: `customer_id`
SELECT
  dimensions:
    `customers`.`customer_id` AS `customer_id`,
    `customers`.`name` AS `name`,
    `customers`.`rate` AS `rate`,
    `customers`.`region` AS `region`
  metrics:
    COUNT(`customers`.`customer_id`) AS `customer_count`
FROM `default_catalog`.`shop`.`customers` AS `customers`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`shop__sales` (
  description: 'Sale lines without a key; a line may repeat\nossie.model: "shop", ossie.dataset: "sales"'
  reaggregate: true
  entities:
    [`channel`, `customer_id`, `qty`, `sale_day`] UNIQUE,
    `customer_id` FOREIGN REFERENCES `default_catalog`.`osi_base`.`shop__customers`.[`customer_id`]
  dimensions:
    `channel`,
    `customer_id`,
    `qty`,
    `sale_day`
  metrics:
    `line_count`,
    `revenue`
) AS
grain: [`channel`, `customer_id`, `qty`, `sale_day`]
SELECT
  dimensions:
    `sales`.`channel` AS `channel`,
    `sales`.`customer_id` AS `customer_id`,
    `sales`.`qty` AS `qty`,
    `sales`.`sale_day` AS `sale_day`
  metrics:
    COUNT(`sales`.`sale_day`) AS `line_count`,
    SUM(`sales`.`amount`) AS `revenue`
FROM `default_catalog`.`shop`.`sales` AS `sales`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`shop` (
  description: 'Unlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "shop", ossie.component: ["customers","sales"]\n\n[dataset sales]\nSale lines without a key; a line may repeat\n\n[relationship sales_customer] sales -> customers'
  reaggregate: true
  entities:
    [`customers__customer_id`, `name`, `rate`, `region`, `channel`, `sales__customer_id`, `qty`, `sale_day`] UNIQUE
  dimensions:
    `customers__customer_id` description: 'ossie.name: "customers.customer_id"',
    `name`,
    `rate`,
    `region`,
    `channel`,
    `sales__customer_id` description: 'ossie.name: "sales.customer_id"',
    `qty`,
    `sale_day`
  metrics:
    `customer_count`,
    `line_count`,
    `revenue`,
    `revenue_per_customer`
) AS
grain: [`customers__customer_id`, `name`, `rate`, `region`, `channel`, `sales__customer_id`, `qty`, `sale_day`]
SELECT
  dimensions:
    `customers`.`customer_id` AS `customers__customer_id`,
    `customers`.`name` AS `name`,
    `customers`.`rate` AS `rate`,
    `customers`.`region` AS `region`,
    `sales`.`channel` AS `channel`,
    `sales`.`customer_id` AS `sales__customer_id`,
    `sales`.`qty` AS `qty`,
    `sales`.`sale_day` AS `sale_day`
  metrics:
    `customers`.`customer_count` AS `customer_count`,
    `sales`.`line_count` AS `line_count`,
    `sales`.`revenue` AS `revenue`,
    `revenue` / `customer_count` AS `revenue_per_customer`
FROM `default_catalog`.`osi_base`.`shop__customers` AS `customers`
FULL OUTER JOIN `default_catalog`.`osi_base`.`shop__sales` AS `sales` WITH SEMANTIC ON `sales`.`customer_id` = `customers`.`customer_id`;
