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
-- [METRIC_UNDEFINED_BY_SPEC] at metrics[3]: metric 'running_revenue' is left out: it has a window function, which Layer 3 rejects (E_DEFERRED_WINDOWED_METRIC, wide_table_semantics.md Section 5.2)
-- [METRIC_UNDEFINED_BY_SPEC] at metrics[2]: metric 'weighted_qty' is left out: the arguments of 'SUM(items.qty * customers.rate)' read datasets ['customers', 'items'], which Layer 3 rejects (E_AMBIGUOUS_MEASURE_GRAIN, wide_table_semantics.md Section 5.2)

CREATE VIEW `default_catalog`.`osi_views`.`sales__events__src` AS
WITH visible AS (SELECT event_id, event_day, kind FROM `default_catalog`.`osi_raw`.`events` WHERE kind <> 'test') SELECT v.event_id, v.event_day, v.kind FROM visible v;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`sales__customers` (
  description: 'ossie.model: "sales", ossie.dataset: "customers"'
  reaggregate: true
  entities:
    `customer_id` PRIMARY,
    `email` UNIQUE
  dimensions:
    `customer_id`,
    `email`,
    `name`,
    `rate`,
    `region` description: 'ossie.ai_context: "Sales region of the customer"'
  metrics:
    `customer_count`
) AS
grain: `customer_id`
SELECT
  dimensions:
    `customers`.`customer_id` AS `customer_id`,
    `customers`.`email` AS `email`,
    `customers`.`name` AS `name`,
    `customers`.`rate` AS `rate`,
    `customers`.`region` AS `region`
  metrics:
    COUNT(DISTINCT `customers`.`customer_id`) AS `customer_count`
FROM `default_catalog`.`osi_raw`.`customers` AS `customers`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`sales__events` (
  description: 'ossie.model: "sales", ossie.dataset: "events"\n\n[model sales]\nOrders, customers and their items\nossie.ai_context.instructions: "Use for sales questions"\nossie.ai_context.synonyms: ["revenue model"]'
  reaggregate: true
  entities:
    `event_id` PRIMARY
  dimensions:
    `event_day`,
    `event_id`,
    `kind`
  metrics:
    `event_count`,
    `event_rank`
) AS
grain: `event_id`
SELECT
  dimensions:
    `events`.`event_day` AS `event_day`,
    `events`.`event_id` AS `event_id`,
    `events`.`kind` AS `kind`
  metrics:
    COUNT(`events`.`event_id`) AS `event_count`,
    RANK() OVER (ORDER BY COUNT(`events`.`event_id`) DESC NULLS FIRST) AS `event_rank`
FROM `default_catalog`.`osi_views`.`sales__events__src` AS `events`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`sales__orders` (
  description: 'One row per order\nossie.model: "sales", ossie.dataset: "orders"'
  reaggregate: true
  entities:
    `order_id` PRIMARY,
    `customer_id` FOREIGN REFERENCES `default_catalog`.`osi_base`.`sales__customers`.[`customer_id`]
  dimensions:
    `customer_id`,
    `order_day` description: 'ossie.label: "Order day"\nossie.dimension.is_time: true',
    `order_id`,
    `status`
  metrics:
    `paid_revenue`,
    `revenue` description: 'Total order amount',
    `customer_count_per_order__part1` description: 'Ossie helper: aggregate 1 of metric \'customer_count_per_order\', COUNT(DISTINCT orders.order_id)'
) AS
grain: `order_id`
SELECT
  dimensions:
    `orders`.`customer_id` AS `customer_id`,
    `orders`.`order_day` AS `order_day`,
    `orders`.`order_id` AS `order_id`,
    `orders`.`status` AS `status`
  metrics:
    SUM(CASE WHEN `orders`.`status` = 'paid' THEN `orders`.`amount` END) AS `paid_revenue`,
    SUM(`orders`.`amount`) AS `revenue`,
    COUNT(DISTINCT `orders`.`order_id`) AS `customer_count_per_order__part1`
FROM `default_catalog`.`osi_raw`.`orders` AS `orders`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`sales__items` (
  description: 'ossie.model: "sales", ossie.dataset: "items"'
  reaggregate: true
  entities:
    `item_id` UNIQUE,
    `order_id` FOREIGN REFERENCES `default_catalog`.`osi_base`.`sales__orders`.[`order_id`]
  dimensions:
    `item_id`,
    `order_id`,
    `qty`,
    `qty_bucket`
  metrics:
) AS
grain: `item_id`
SELECT
  dimensions:
    `items`.`item_id` AS `item_id`,
    `items`.`order_id` AS `order_id`,
    `items`.`qty` AS `qty`,
    CASE WHEN `items`.`qty` > 1 THEN 'multi' ELSE 'single' END AS `qty_bucket`
FROM `default_catalog`.`osi_raw`.`items` AS `items`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`sales` (
  description: 'Orders, customers and their items\nossie.ai_context.instructions: "Use for sales questions"\nossie.ai_context.synonyms: ["revenue model"]\nUnlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "sales", ossie.component: ["customers","items","orders"]\n\n[dataset orders]\nOne row per order\n\n[relationship items_order] items -> orders\n\n[relationship orders_customer] orders -> customers\nossie.ai_context: "Every order has one customer"'
  reaggregate: true
  entities:
    [`customers__customer_id`, `email`, `name`, `rate`, `region`, `item_id`, `items__order_id`, `qty`, `qty_bucket`, `orders__customer_id`, `order_day`, `orders__order_id`, `status`] UNIQUE
  dimensions:
    `customers__customer_id` description: 'ossie.name: "customers.customer_id"',
    `email`,
    `name`,
    `rate`,
    `region` description: 'ossie.ai_context: "Sales region of the customer"',
    `item_id`,
    `items__order_id` description: 'ossie.name: "items.order_id"',
    `qty`,
    `qty_bucket`,
    `orders__customer_id` description: 'ossie.name: "orders.customer_id"',
    `order_day` description: 'ossie.label: "Order day"\nossie.dimension.is_time: true',
    `orders__order_id` description: 'ossie.name: "orders.order_id"',
    `status`
  metrics:
    `customer_count`,
    `customer_count_per_order`,
    `paid_revenue`,
    `revenue` description: 'Total order amount',
    `revenue_per_customer`
) AS
grain: [`customers__customer_id`, `email`, `name`, `rate`, `region`, `item_id`, `items__order_id`, `qty`, `qty_bucket`, `orders__customer_id`, `order_day`, `orders__order_id`, `status`]
SELECT
  dimensions:
    `customers`.`customer_id` AS `customers__customer_id`,
    `customers`.`email` AS `email`,
    `customers`.`name` AS `name`,
    `customers`.`rate` AS `rate`,
    `customers`.`region` AS `region`,
    `items`.`item_id` AS `item_id`,
    `items`.`order_id` AS `items__order_id`,
    `items`.`qty` AS `qty`,
    `items`.`qty_bucket` AS `qty_bucket`,
    `orders`.`customer_id` AS `orders__customer_id`,
    `orders`.`order_day` AS `order_day`,
    `orders`.`order_id` AS `orders__order_id`,
    `orders`.`status` AS `status`
  metrics:
    `customers`.`customer_count` AS `customer_count`,
    `customer_count` / `orders`.`customer_count_per_order__part1` AS `customer_count_per_order`,
    `orders`.`paid_revenue` AS `paid_revenue`,
    `orders`.`revenue` AS `revenue`,
    `revenue` / `customer_count` AS `revenue_per_customer`
FROM `default_catalog`.`osi_base`.`sales__customers` AS `customers`
FULL OUTER JOIN `default_catalog`.`osi_base`.`sales__orders` AS `orders` WITH SEMANTIC ON `orders`.`customer_id` = `customers`.`customer_id`
FULL OUTER JOIN `default_catalog`.`osi_base`.`sales__items` AS `items` WITH SEMANTIC ON `items`.`order_id` = `orders`.`order_id`;
