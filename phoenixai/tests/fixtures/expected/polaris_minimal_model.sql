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

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`test_model__customer` (
  description: 'ossie.model: "test_model", ossie.dataset: "customer"'
  reaggregate: true
  entities:
    `customer_id` PRIMARY
  dimensions:
    `customer_id`,
    `full_name`
  metrics:
) AS
grain: `customer_id`
SELECT
  dimensions:
    `customer`.`customer_id` AS `customer_id`,
    CONCAT(CONCAT(`customer`.`first_name`, ' '), `customer`.`last_name`) AS `full_name`
FROM `default_catalog`.`polaris_ns`.`customer` AS `customer`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`test_model__orders` (
  description: 'Order fact table\nossie.model: "test_model", ossie.dataset: "orders"'
  reaggregate: true
  entities:
    `order_id` PRIMARY,
    `customer_id` FOREIGN REFERENCES `default_catalog`.`osi_base`.`test_model__customer`.[`customer_id`]
  dimensions:
    `customer_id`,
    `order_date` description: 'ossie.dimension.is_time: true',
    `order_id`,
    `total_amount` description: 'Computed total'
  metrics:
    `total_revenue` description: 'Total revenue across all orders'
) AS
grain: `order_id`
SELECT
  dimensions:
    `orders`.`customer_id` AS `customer_id`,
    `orders`.`order_date` AS `order_date`,
    `orders`.`order_id` AS `order_id`,
    `orders`.`quantity` * `orders`.`unit_price` AS `total_amount`
  metrics:
    SUM((`orders`.`quantity` * `orders`.`unit_price`)) AS `total_revenue`
FROM `default_catalog`.`polaris_ns`.`orders` AS `orders`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`test_model` (
  description: 'A test model\nUnlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "test_model", ossie.component: ["customer","orders"]\n\n[dataset orders]\nOrder fact table\n\n[relationship orders_to_customer] orders -> customer'
  reaggregate: true
  entities:
    [`customer__customer_id`, `full_name`, `orders__customer_id`, `order_date`, `order_id`, `total_amount`] UNIQUE
  dimensions:
    `customer__customer_id` description: 'ossie.name: "customer.customer_id"',
    `full_name`,
    `orders__customer_id` description: 'ossie.name: "orders.customer_id"',
    `order_date` description: 'ossie.dimension.is_time: true',
    `order_id`,
    `total_amount` description: 'Computed total'
  metrics:
    `total_revenue` description: 'Total revenue across all orders'
) AS
grain: [`customer__customer_id`, `full_name`, `orders__customer_id`, `order_date`, `order_id`, `total_amount`]
SELECT
  dimensions:
    `customer`.`customer_id` AS `customer__customer_id`,
    `customer`.`full_name` AS `full_name`,
    `orders`.`customer_id` AS `orders__customer_id`,
    `orders`.`order_date` AS `order_date`,
    `orders`.`order_id` AS `order_id`,
    `orders`.`total_amount` AS `total_amount`
  metrics:
    `orders`.`total_revenue` AS `total_revenue`
FROM `default_catalog`.`osi_base`.`test_model__customer` AS `customer`
FULL OUTER JOIN `default_catalog`.`osi_base`.`test_model__orders` AS `orders` WITH SEMANTIC ON `orders`.`customer_id` = `customer`.`customer_id`;
