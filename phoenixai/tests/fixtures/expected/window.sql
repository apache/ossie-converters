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

-- [WINDOW_NOT_IN_MAIN_VIEW] at datasets[1].metrics[0]: metric 'customers.customer_rank' has a window function, so it is computed only in the base Semantic View of dataset 'customers' and the main Semantic View does not publish it: there the FULL OUTER JOIN adds groups that would change the window's values. It can be grouped only by the fields of 'customers'
-- [WINDOW_NOT_IN_MAIN_VIEW] at datasets[0].metrics[1]: metric 'orders.running_amount' has a window function, so it is computed only in the base Semantic View of dataset 'orders' and the main Semantic View does not publish it: there the FULL OUTER JOIN adds groups that would change the window's values. It can be grouped only by the fields of 'orders'
-- [WINDOW_NOT_IN_MAIN_VIEW] at metrics[0]: metric 'running_share' reads a window metric, so it is computed only in the base Semantic View of dataset 'orders' and the main Semantic View does not publish it: there the FULL OUTER JOIN adds groups that would change the window's values. It can be grouped only by the fields of 'orders'

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`trend__customers` (
  description: 'ossie.model: "trend", ossie.dataset: "customers"'
  reaggregate: true
  entities:
    `customer_id` PRIMARY
  dimensions:
    `customer_id`,
    `rate`,
    `region`
  metrics:
    `customer_rank`
) AS
grain: `customer_id`
SELECT
  dimensions:
    `customers`.`customer_id` AS `customer_id`,
    `customers`.`rate` AS `rate`,
    `customers`.`region` AS `region`
  metrics:
    RANK() OVER (ORDER BY COUNT(DISTINCT `customers`.`customer_id`) DESC NULLS FIRST) AS `customer_rank`
FROM `default_catalog`.`osi_raw`.`customers` AS `customers`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`trend__orders` (
  description: 'ossie.model: "trend", ossie.dataset: "orders"'
  reaggregate: true
  entities:
    `order_id` PRIMARY,
    `customer_id` FOREIGN REFERENCES `default_catalog`.`osi_base`.`trend__customers`.[`customer_id`]
  dimensions:
    `amount`,
    `customer_id`,
    `order_day` description: 'ossie.dimension.is_time: true',
    `order_id`
  metrics:
    `revenue`,
    `running_amount`,
    `running_share`
) AS
grain: `order_id`
SELECT
  dimensions:
    `orders`.`amount` AS `amount`,
    `orders`.`customer_id` AS `customer_id`,
    `orders`.`order_day` AS `order_day`,
    `orders`.`order_id` AS `order_id`
  metrics:
    SUM(`orders`.`amount`) AS `revenue`,
    SUM(SUM(`orders`.`amount`)) OVER (PARTITION BY `customer_id` ORDER BY `order_day` NULLS LAST ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS `running_amount`,
    `running_amount` / `revenue` AS `running_share`
FROM `default_catalog`.`osi_raw`.`orders` AS `orders`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`trend` (
  description: 'Windows over aggregates of a component of two datasets\nUnlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "trend", ossie.component: ["customers","orders"]\n\n[relationship orders_customer] orders -> customers'
  reaggregate: true
  entities:
    [`customers__customer_id`, `rate`, `region`, `amount`, `orders__customer_id`, `order_day`, `order_id`] UNIQUE
  dimensions:
    `customers__customer_id` description: 'ossie.name: "customers.customer_id"',
    `rate`,
    `region`,
    `amount`,
    `orders__customer_id` description: 'ossie.name: "orders.customer_id"',
    `order_day` description: 'ossie.dimension.is_time: true',
    `order_id`
  metrics:
    `revenue`
) AS
grain: [`customers__customer_id`, `rate`, `region`, `amount`, `orders__customer_id`, `order_day`, `order_id`]
SELECT
  dimensions:
    `customers`.`customer_id` AS `customers__customer_id`,
    `customers`.`rate` AS `rate`,
    `customers`.`region` AS `region`,
    `orders`.`amount` AS `amount`,
    `orders`.`customer_id` AS `orders__customer_id`,
    `orders`.`order_day` AS `order_day`,
    `orders`.`order_id` AS `order_id`
  metrics:
    `orders`.`revenue` AS `revenue`
FROM `default_catalog`.`osi_base`.`trend__customers` AS `customers`
FULL OUTER JOIN `default_catalog`.`osi_base`.`trend__orders` AS `orders` WITH SEMANTIC ON `orders`.`customer_id` = `customers`.`customer_id`;
