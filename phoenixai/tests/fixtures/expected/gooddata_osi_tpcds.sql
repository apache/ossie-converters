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

-- [NONPORTABLE_EXTENSION_IGNORED] at datasets[4].nonportable_extensions: ignored (GOODDATA); this converter does not read extensions

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_model__customer` (
  description: 'Customer dimension with demographic information\nossie.model: "tpcds_model", ossie.dataset: "customer"'
  reaggregate: true
  entities:
    `c_customer_sk` PRIMARY
  dimensions:
    `c_customer_sk` description: 'ossie.dimension.is_time: false',
    `c_first_name` description: 'Customer first name\nossie.dimension.is_time: false',
    `c_last_name` description: 'Customer last name\nossie.dimension.is_time: false'
  metrics:
) AS
grain: `c_customer_sk`
SELECT
  dimensions:
    `customer`.`c_customer_sk` AS `c_customer_sk`,
    `customer`.`c_first_name` AS `c_first_name`,
    `customer`.`c_last_name` AS `c_last_name`
FROM `default_catalog`.`tpcds`.`customer` AS `customer`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_model__date_dim` (
  description: 'Date dimension with calendar attributes\nossie.model: "tpcds_model", ossie.dataset: "date_dim"'
  reaggregate: true
  entities:
    `d_date_sk` PRIMARY
  dimensions:
    `d_date_sk`
  metrics:
) AS
grain: `d_date_sk`
SELECT
  dimensions:
    `date_dim`.`d_date_sk` AS `d_date_sk`
FROM `default_catalog`.`tpcds`.`date_dim` AS `date_dim`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_model__item` (
  description: 'Item/Product dimension\nossie.model: "tpcds_model", ossie.dataset: "item"'
  reaggregate: true
  entities:
    `i_item_sk` PRIMARY
  dimensions:
    `i_brand` description: 'ossie.dimension.is_time: false',
    `i_category` description: 'ossie.dimension.is_time: false',
    `i_current_price` description: 'Current price of the item',
    `i_item_sk` description: 'ossie.dimension.is_time: false'
  metrics:
) AS
grain: `i_item_sk`
SELECT
  dimensions:
    `item`.`i_brand` AS `i_brand`,
    `item`.`i_category` AS `i_category`,
    `item`.`i_current_price` AS `i_current_price`,
    `item`.`i_item_sk` AS `i_item_sk`
FROM `default_catalog`.`tpcds`.`item` AS `item`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_model__store` (
  description: 'Store dimension with location attributes\nossie.model: "tpcds_model", ossie.dataset: "store"'
  reaggregate: true
  entities:
    `s_store_sk` PRIMARY
  dimensions:
    `s_city` description: 'ossie.dimension.is_time: false',
    `s_number_employees` description: 'Number of employees at the store',
    `s_state` description: 'ossie.dimension.is_time: false',
    `s_store_name` description: 'ossie.dimension.is_time: false',
    `s_store_sk` description: 'ossie.dimension.is_time: false'
  metrics:
) AS
grain: `s_store_sk`
SELECT
  dimensions:
    `store`.`s_city` AS `s_city`,
    `store`.`s_number_employees` AS `s_number_employees`,
    `store`.`s_state` AS `s_state`,
    `store`.`s_store_name` AS `s_store_name`,
    `store`.`s_store_sk` AS `s_store_sk`
FROM `default_catalog`.`tpcds`.`store` AS `store`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_model__store_sales` (
  description: 'Fact table containing all store sales transactions\nossie.model: "tpcds_model", ossie.dataset: "store_sales"'
  reaggregate: true
  entities:
    [`ss_item_sk`, `ss_ticket_number`] PRIMARY,
    `ss_customer_sk` FOREIGN REFERENCES `default_catalog`.`osi_base`.`tpcds_model__customer`.[`c_customer_sk`],
    `ss_sold_date_sk` FOREIGN REFERENCES `default_catalog`.`osi_base`.`tpcds_model__date_dim`.[`d_date_sk`],
    `ss_item_sk` FOREIGN REFERENCES `default_catalog`.`osi_base`.`tpcds_model__item`.[`i_item_sk`],
    `ss_store_sk` FOREIGN REFERENCES `default_catalog`.`osi_base`.`tpcds_model__store`.[`s_store_sk`]
  dimensions:
    `ss_customer_sk` description: 'ossie.dimension.is_time: false',
    `ss_ext_sales_price` description: 'Extended sales price (quantity * price)',
    `ss_item_sk` description: 'ossie.dimension.is_time: false',
    `ss_net_profit` description: 'Net profit from the sale',
    `ss_quantity` description: 'Quantity of items sold',
    `ss_sales_price` description: 'Sales price per unit',
    `ss_sold_date_sk`,
    `ss_store_sk` description: 'ossie.dimension.is_time: false',
    `ss_ticket_number` description: 'ossie.dimension.is_time: false'
  metrics:
) AS
grain: [`ss_item_sk`, `ss_ticket_number`]
SELECT
  dimensions:
    `store_sales`.`ss_customer_sk` AS `ss_customer_sk`,
    `store_sales`.`ss_ext_sales_price` AS `ss_ext_sales_price`,
    `store_sales`.`ss_item_sk` AS `ss_item_sk`,
    `store_sales`.`ss_net_profit` AS `ss_net_profit`,
    `store_sales`.`ss_quantity` AS `ss_quantity`,
    `store_sales`.`ss_sales_price` AS `ss_sales_price`,
    `store_sales`.`ss_sold_date_sk` AS `ss_sold_date_sk`,
    `store_sales`.`ss_store_sk` AS `ss_store_sk`,
    `store_sales`.`ss_ticket_number` AS `ss_ticket_number`
FROM `default_catalog`.`tpcds`.`store_sales` AS `store_sales`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_model` (
  description: 'TPC-DS retail model\nUnlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "tpcds_model", ossie.component: ["customer","date_dim","item","store","store_sales"]\n\n[dataset customer]\nCustomer dimension with demographic information\n\n[dataset date_dim]\nDate dimension with calendar attributes\n\n[dataset item]\nItem/Product dimension\n\n[dataset store]\nStore dimension with location attributes\n\n[dataset store_sales]\nFact table containing all store sales transactions\n\n[relationship store_sales_to_customer] store_sales -> customer\n\n[relationship store_sales_to_date_dim] store_sales -> date_dim\n\n[relationship store_sales_to_item] store_sales -> item\n\n[relationship store_sales_to_store] store_sales -> store'
  reaggregate: true
  entities:
    [`c_customer_sk`, `c_first_name`, `c_last_name`, `d_date_sk`, `i_brand`, `i_category`, `i_current_price`, `i_item_sk`, `s_city`, `s_number_employees`, `s_state`, `s_store_name`, `s_store_sk`, `ss_customer_sk`, `ss_ext_sales_price`, `ss_item_sk`, `ss_net_profit`, `ss_quantity`, `ss_sales_price`, `ss_sold_date_sk`, `ss_store_sk`, `ss_ticket_number`] UNIQUE
  dimensions:
    `c_customer_sk` description: 'ossie.dimension.is_time: false',
    `c_first_name` description: 'Customer first name\nossie.dimension.is_time: false',
    `c_last_name` description: 'Customer last name\nossie.dimension.is_time: false',
    `d_date_sk`,
    `i_brand` description: 'ossie.dimension.is_time: false',
    `i_category` description: 'ossie.dimension.is_time: false',
    `i_current_price` description: 'Current price of the item',
    `i_item_sk` description: 'ossie.dimension.is_time: false',
    `s_city` description: 'ossie.dimension.is_time: false',
    `s_number_employees` description: 'Number of employees at the store',
    `s_state` description: 'ossie.dimension.is_time: false',
    `s_store_name` description: 'ossie.dimension.is_time: false',
    `s_store_sk` description: 'ossie.dimension.is_time: false',
    `ss_customer_sk` description: 'ossie.dimension.is_time: false',
    `ss_ext_sales_price` description: 'Extended sales price (quantity * price)',
    `ss_item_sk` description: 'ossie.dimension.is_time: false',
    `ss_net_profit` description: 'Net profit from the sale',
    `ss_quantity` description: 'Quantity of items sold',
    `ss_sales_price` description: 'Sales price per unit',
    `ss_sold_date_sk`,
    `ss_store_sk` description: 'ossie.dimension.is_time: false',
    `ss_ticket_number` description: 'ossie.dimension.is_time: false'
  metrics:
) AS
grain: [`c_customer_sk`, `c_first_name`, `c_last_name`, `d_date_sk`, `i_brand`, `i_category`, `i_current_price`, `i_item_sk`, `s_city`, `s_number_employees`, `s_state`, `s_store_name`, `s_store_sk`, `ss_customer_sk`, `ss_ext_sales_price`, `ss_item_sk`, `ss_net_profit`, `ss_quantity`, `ss_sales_price`, `ss_sold_date_sk`, `ss_store_sk`, `ss_ticket_number`]
SELECT
  dimensions:
    `customer`.`c_customer_sk` AS `c_customer_sk`,
    `customer`.`c_first_name` AS `c_first_name`,
    `customer`.`c_last_name` AS `c_last_name`,
    `date_dim`.`d_date_sk` AS `d_date_sk`,
    `item`.`i_brand` AS `i_brand`,
    `item`.`i_category` AS `i_category`,
    `item`.`i_current_price` AS `i_current_price`,
    `item`.`i_item_sk` AS `i_item_sk`,
    `store`.`s_city` AS `s_city`,
    `store`.`s_number_employees` AS `s_number_employees`,
    `store`.`s_state` AS `s_state`,
    `store`.`s_store_name` AS `s_store_name`,
    `store`.`s_store_sk` AS `s_store_sk`,
    `store_sales`.`ss_customer_sk` AS `ss_customer_sk`,
    `store_sales`.`ss_ext_sales_price` AS `ss_ext_sales_price`,
    `store_sales`.`ss_item_sk` AS `ss_item_sk`,
    `store_sales`.`ss_net_profit` AS `ss_net_profit`,
    `store_sales`.`ss_quantity` AS `ss_quantity`,
    `store_sales`.`ss_sales_price` AS `ss_sales_price`,
    `store_sales`.`ss_sold_date_sk` AS `ss_sold_date_sk`,
    `store_sales`.`ss_store_sk` AS `ss_store_sk`,
    `store_sales`.`ss_ticket_number` AS `ss_ticket_number`
FROM `default_catalog`.`osi_base`.`tpcds_model__customer` AS `customer`
FULL OUTER JOIN `default_catalog`.`osi_base`.`tpcds_model__store_sales` AS `store_sales` WITH SEMANTIC ON `store_sales`.`ss_customer_sk` = `customer`.`c_customer_sk`
FULL OUTER JOIN `default_catalog`.`osi_base`.`tpcds_model__date_dim` AS `date_dim` WITH SEMANTIC ON `store_sales`.`ss_sold_date_sk` = `date_dim`.`d_date_sk`
FULL OUTER JOIN `default_catalog`.`osi_base`.`tpcds_model__item` AS `item` WITH SEMANTIC ON `store_sales`.`ss_item_sk` = `item`.`i_item_sk`
FULL OUTER JOIN `default_catalog`.`osi_base`.`tpcds_model__store` AS `store` WITH SEMANTIC ON `store_sales`.`ss_store_sk` = `store`.`s_store_sk`;
