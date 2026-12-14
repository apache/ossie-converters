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

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`erp__tenants` (
  description: 'ossie.model: "erp", ossie.dataset: "tenants"'
  reaggregate: true
  entities:
    `tenant_id` PRIMARY
  dimensions:
    `tenant_id`,
    `tenant_name`
  metrics:
    `tenant_count`
) AS
grain: `tenant_id`
SELECT
  dimensions:
    `tenants`.`tenant_id` AS `tenant_id`,
    `tenants`.`name` AS `tenant_name`
  metrics:
    COUNT(`tenants`.`tenant_id`) AS `tenant_count`
FROM `default_catalog`.`erp`.`tenants` AS `tenants`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`erp__orders` (
  description: 'ossie.model: "erp", ossie.dataset: "orders"'
  reaggregate: true
  entities:
    [`tenant_id`, `order_id`] UNIQUE,
    `order_no` UNIQUE,
    `tenant_id` FOREIGN REFERENCES `default_catalog`.`osi_base`.`erp__tenants`.[`tenant_id`]
  dimensions:
    `order_id`,
    `order_no`,
    `tenant_id`
  metrics:
) AS
grain: `order_no`
SELECT
  dimensions:
    `orders`.`order_id` AS `order_id`,
    `orders`.`order_no` AS `order_no`,
    `orders`.`tenant_id` AS `tenant_id`
FROM `default_catalog`.`erp`.`orders` AS `orders`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`erp__order_items` (
  description: 'ossie.model: "erp", ossie.dataset: "order_items"'
  reaggregate: true
  entities:
    [`order_id`, `line_number`] UNIQUE,
    [`tenant_id`, `order_id`] FOREIGN REFERENCES `default_catalog`.`osi_base`.`erp__orders`.[`tenant_id`, `order_id`]
  dimensions:
    `line_number`,
    `order_id`,
    `sku`,
    `tenant_id`
  metrics:
    `quantity`
) AS
grain: [`order_id`, `line_number`]
SELECT
  dimensions:
    `order_items`.`line_number` AS `line_number`,
    `order_items`.`order_id` AS `order_id`,
    `order_items`.`sku` AS `sku`,
    `order_items`.`tenant_id` AS `tenant_id`
  metrics:
    SUM(`order_items`.`qty`) AS `quantity`
FROM `default_catalog`.`erp`.`order_items` AS `order_items`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`erp` (
  description: 'Unlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "erp", ossie.component: ["order_items","orders","tenants"]\n\n[relationship item_order] order_items -> orders\n\n[relationship order_tenant] orders -> tenants'
  reaggregate: true
  entities:
    [`line_number`, `order_items__order_id`, `sku`, `order_items__tenant_id`, `orders__order_id`, `order_no`, `orders__tenant_id`, `tenants__tenant_id`, `tenant_name`] UNIQUE
  dimensions:
    `line_number`,
    `order_items__order_id` description: 'ossie.name: "order_items.order_id"',
    `sku`,
    `order_items__tenant_id` description: 'ossie.name: "order_items.tenant_id"',
    `orders__order_id` description: 'ossie.name: "orders.order_id"',
    `order_no`,
    `orders__tenant_id` description: 'ossie.name: "orders.tenant_id"',
    `tenants__tenant_id` description: 'ossie.name: "tenants.tenant_id"',
    `tenant_name`
  metrics:
    `quantity`,
    `tenant_count`,
    `quantity_per_tenant`
) AS
grain: [`line_number`, `order_items__order_id`, `sku`, `order_items__tenant_id`, `orders__order_id`, `order_no`, `orders__tenant_id`, `tenants__tenant_id`, `tenant_name`]
SELECT
  dimensions:
    `order_items`.`line_number` AS `line_number`,
    `order_items`.`order_id` AS `order_items__order_id`,
    `order_items`.`sku` AS `sku`,
    `order_items`.`tenant_id` AS `order_items__tenant_id`,
    `orders`.`order_id` AS `orders__order_id`,
    `orders`.`order_no` AS `order_no`,
    `orders`.`tenant_id` AS `orders__tenant_id`,
    `tenants`.`tenant_id` AS `tenants__tenant_id`,
    `tenants`.`tenant_name` AS `tenant_name`
  metrics:
    `order_items`.`quantity` AS `quantity`,
    `tenants`.`tenant_count` AS `tenant_count`,
    `quantity` / `tenant_count` AS `quantity_per_tenant`
FROM `default_catalog`.`osi_base`.`erp__order_items` AS `order_items`
FULL OUTER JOIN `default_catalog`.`osi_base`.`erp__orders` AS `orders` WITH SEMANTIC ON `order_items`.`tenant_id` = `orders`.`tenant_id` AND `order_items`.`order_id` = `orders`.`order_id`
FULL OUTER JOIN `default_catalog`.`osi_base`.`erp__tenants` AS `tenants` WITH SEMANTIC ON `orders`.`tenant_id` = `tenants`.`tenant_id`;
