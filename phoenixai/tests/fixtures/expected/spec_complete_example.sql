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

-- [NONPORTABLE_EXTENSION_IGNORED] at nonportable_extensions: ignored (SNOWFLAKE); this converter does not read extensions

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`ecommerce_analytics__customers` (
  description: 'Customer information\nossie.model: "ecommerce_analytics", ossie.dataset: "customers"'
  reaggregate: true
  entities:
    `id` PRIMARY
  dimensions:
    `email` description: 'Customer email',
    `id` description: 'Customer identifier'
  metrics:
    `customer_count` description: 'Total number of customers\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["total customers","customer base"]',
    `revenue_per_customer__part2` description: 'Ossie helper: aggregate 2 of metric \'revenue_per_customer\', COUNT(DISTINCT customers.id)'
) AS
grain: `id`
SELECT
  dimensions:
    `customers`.`email` AS `email`,
    `customers`.`id` AS `id`
  metrics:
    COUNT(DISTINCT `customers`.`id`) AS `customer_count`,
    COUNT(DISTINCT `customers`.`id`) AS `revenue_per_customer__part2`
FROM `default_catalog`.`sales`.`customers` AS `customers`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`ecommerce_analytics__orders` (
  description: 'Customer orders\nossie.model: "ecommerce_analytics", ossie.dataset: "orders"'
  reaggregate: true
  entities:
    `order_id` PRIMARY,
    `customer_id` FOREIGN REFERENCES `default_catalog`.`osi_base`.`ecommerce_analytics__customers`.[`id`]
  dimensions:
    `amount` description: 'Order amount',
    `customer_id` description: 'Customer identifier',
    `order_date` description: 'Order date\nossie.dimension.is_time: true\nossie.datatype: "Date"',
    `order_id` description: 'Order identifier'
  metrics:
    `total_amount` description: 'Total order amount\nossie.datatype: "Decimal"',
    `revenue_per_customer__part1` description: 'Ossie helper: aggregate 1 of metric \'revenue_per_customer\', SUM(orders.amount)'
) AS
grain: `order_id`
SELECT
  dimensions:
    `orders`.`amount` AS `amount`,
    `orders`.`customer_id` AS `customer_id`,
    `orders`.`order_date` AS `order_date`,
    `orders`.`order_id` AS `order_id`
  metrics:
    SUM(`orders`.`amount`) AS `total_amount`,
    SUM(`orders`.`amount`) AS `revenue_per_customer__part1`
FROM `default_catalog`.`sales`.`orders` AS `orders`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`ecommerce_analytics` (
  description: 'E-commerce sales and customer analytics\nossie.ai_context.instructions: "Use this model for analyzing sales trends, customer behavior, and product performance"\nUnlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "ecommerce_analytics", ossie.component: ["customers","orders"]\n\n[dataset customers]\nCustomer information\n\n[dataset orders]\nCustomer orders\n\n[relationship orders_to_customers] orders -> customers'
  reaggregate: true
  entities:
    [`email`, `id`, `amount`, `customer_id`, `order_date`, `order_id`] UNIQUE
  dimensions:
    `email` description: 'Customer email',
    `id` description: 'Customer identifier',
    `amount` description: 'Order amount',
    `customer_id` description: 'Customer identifier',
    `order_date` description: 'Order date\nossie.dimension.is_time: true\nossie.datatype: "Date"',
    `order_id` description: 'Order identifier'
  metrics:
    `customer_count` description: 'Total number of customers\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["total customers","customer base"]',
    `revenue_per_customer` description: 'Average revenue per customer\nossie.datatype: "Decimal"',
    `total_amount` description: 'Total order amount\nossie.datatype: "Decimal"'
) AS
grain: [`email`, `id`, `amount`, `customer_id`, `order_date`, `order_id`]
SELECT
  dimensions:
    `customers`.`email` AS `email`,
    `customers`.`id` AS `id`,
    `orders`.`amount` AS `amount`,
    `orders`.`customer_id` AS `customer_id`,
    `orders`.`order_date` AS `order_date`,
    `orders`.`order_id` AS `order_id`
  metrics:
    `customers`.`customer_count` AS `customer_count`,
    `orders`.`revenue_per_customer__part1` / `customers`.`revenue_per_customer__part2` AS `revenue_per_customer`,
    `orders`.`total_amount` AS `total_amount`
FROM `default_catalog`.`osi_base`.`ecommerce_analytics__customers` AS `customers`
FULL OUTER JOIN `default_catalog`.`osi_base`.`ecommerce_analytics__orders` AS `orders` WITH SEMANTIC ON `orders`.`customer_id` = `customers`.`id`;
