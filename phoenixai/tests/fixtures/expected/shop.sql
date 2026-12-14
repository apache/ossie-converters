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

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`shop__customers` (
  description: 'ossie.model: "shop", ossie.dataset: "customers"'
  reaggregate: true
  entities:
    `customer_id` PRIMARY
  dimensions:
    `customer_id`,
    `region`
  metrics:
    `customer_count`
) AS
grain: `customer_id`
SELECT
  dimensions:
    `customers`.`customer_id` AS `customer_id`,
    `customers`.`region` AS `region`
  metrics:
    COUNT(*) AS `customer_count`
FROM `default_catalog`.`sales`.`customers` AS `customers`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`shop__orders` (
  description: 'ossie.model: "shop", ossie.dataset: "orders"'
  reaggregate: true
  entities:
    `order_id` PRIMARY,
    `customer_id` FOREIGN REFERENCES `default_catalog`.`osi_base`.`shop__customers`.[`customer_id`]
  dimensions:
    `customer_id`,
    `order_id`
  metrics:
    `revenue`
) AS
grain: `order_id`
SELECT
  dimensions:
    `orders`.`customer_id` AS `customer_id`,
    `orders`.`order_id` AS `order_id`
  metrics:
    SUM(`orders`.`amount`) AS `revenue`
FROM `default_catalog`.`sales`.`orders` AS `orders`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`shop` (
  description: 'Unlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "shop", ossie.component: ["customers","orders"]\n\n[relationship orders_customer] orders -> customers'
  reaggregate: true
  entities:
    [`customers__customer_id`, `region`, `orders__customer_id`, `order_id`] UNIQUE
  dimensions:
    `customers__customer_id` description: 'ossie.name: "customers.customer_id"',
    `region`,
    `orders__customer_id` description: 'ossie.name: "orders.customer_id"',
    `order_id`
  metrics:
    `customer_count`,
    `revenue`,
    `revenue_per_customer`
) AS
grain: [`customers__customer_id`, `region`, `orders__customer_id`, `order_id`]
SELECT
  dimensions:
    `customers`.`customer_id` AS `customers__customer_id`,
    `customers`.`region` AS `region`,
    `orders`.`customer_id` AS `orders__customer_id`,
    `orders`.`order_id` AS `order_id`
  metrics:
    `customers`.`customer_count` AS `customer_count`,
    `orders`.`revenue` AS `revenue`,
    `revenue` / `customer_count` AS `revenue_per_customer`
FROM `default_catalog`.`osi_base`.`shop__customers` AS `customers`
FULL OUTER JOIN `default_catalog`.`osi_base`.`shop__orders` AS `orders` WITH SEMANTIC ON `orders`.`customer_id` = `customers`.`customer_id`;
