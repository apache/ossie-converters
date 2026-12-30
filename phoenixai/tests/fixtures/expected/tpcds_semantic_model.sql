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

-- [NONPORTABLE_EXTENSION_IGNORED] at nonportable_extensions: ignored (DBT, SALESFORCE); this converter does not read extensions
-- [METRIC_UNDEFINED_BY_SPEC] at metrics[6]: metric 'brand_rank_in_store' is left out: it has a window function, which Layer 3 rejects (E_DEFERRED_WINDOWED_METRIC, wide_table_semantics.md Section 5.2)
-- [METRIC_UNDEFINED_BY_SPEC] at metrics[5]: metric 'cumulative_sales' is left out: it has a window function, which Layer 3 rejects (E_DEFERRED_WINDOWED_METRIC, wide_table_semantics.md Section 5.2)
-- [METRIC_UNDEFINED_BY_SPEC] at metrics[7]: metric 'monthly_sales_change' is left out: it has a window function, which Layer 3 rejects (E_DEFERRED_WINDOWED_METRIC, wide_table_semantics.md Section 5.2)

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_retail_model__customer` (
  description: 'Customer dimension with demographic information\nossie.ai_context.synonyms: ["customers","shoppers","buyers"]\nossie.model: "tpcds_retail_model", ossie.dataset: "customer"'
  reaggregate: true
  entities:
    `c_customer_sk` PRIMARY,
    `c_customer_id` UNIQUE
  dimensions:
    `c_customer_id` description: 'Business key for customer\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["customer ID","customer number"]',
    `c_customer_sk` description: 'Surrogate key for customer\nossie.dimension.is_time: false\nossie.datatype: "Integer"',
    `c_email_address` description: 'Customer email address\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["email","contact"]',
    `c_first_name` description: 'Customer first name\nossie.dimension.is_time: false\nossie.datatype: "String"',
    `c_last_name` description: 'Customer last name\nossie.dimension.is_time: false\nossie.datatype: "String"',
    `customer_full_name` description: 'Customer full name (computed field)\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["full name","customer name"]'
  metrics:
    `customer_lifetime_value__part2` description: 'Ossie helper: aggregate 2 of metric \'customer_lifetime_value\', COUNT(DISTINCT customer.c_customer_sk)'
) AS
grain: `c_customer_sk`
SELECT
  dimensions:
    `customer`.`c_customer_id` AS `c_customer_id`,
    `customer`.`c_customer_sk` AS `c_customer_sk`,
    `customer`.`c_email_address` AS `c_email_address`,
    `customer`.`c_first_name` AS `c_first_name`,
    `customer`.`c_last_name` AS `c_last_name`,
    CONCAT(CONCAT(`customer`.`c_first_name`, ' '), `customer`.`c_last_name`) AS `customer_full_name`
  metrics:
    COUNT(DISTINCT `customer`.`c_customer_sk`) AS `customer_lifetime_value__part2`
FROM `default_catalog`.`tpcds`.`customer` AS `customer`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_retail_model__date_dim` (
  description: 'Date dimension with calendar attributes\nossie.ai_context.synonyms: ["calendar","dates","time periods"]\nossie.model: "tpcds_retail_model", ossie.dataset: "date_dim"'
  reaggregate: true
  entities:
    `d_date_sk` PRIMARY
  dimensions:
    `d_date` description: 'Actual date value\nossie.datatype: "Date"\nossie.ai_context.synonyms: ["date","calendar date","sale date","transaction date"]',
    `d_date_sk` description: 'Surrogate key for date\nossie.dimension.is_time: false\nossie.datatype: "Integer"',
    `d_moy` description: 'Month of year (1-12)\nossie.dimension.is_time: true\nossie.ai_context.synonyms: ["month"]',
    `d_quarter_name` description: 'Quarter name (e.g., 2024Q1)\nossie.dimension.is_time: true\nossie.ai_context.synonyms: ["quarter","fiscal quarter"]',
    `d_year` description: 'Year\nossie.dimension.is_time: true\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["year"]'
  metrics:
) AS
grain: `d_date_sk`
SELECT
  dimensions:
    `date_dim`.`d_date` AS `d_date`,
    `date_dim`.`d_date_sk` AS `d_date_sk`,
    `date_dim`.`d_moy` AS `d_moy`,
    `date_dim`.`d_quarter_name` AS `d_quarter_name`,
    `date_dim`.`d_year` AS `d_year`
FROM `default_catalog`.`tpcds`.`date_dim` AS `date_dim`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_retail_model__item` (
  description: 'Item/Product dimension with product attributes\nossie.ai_context.synonyms: ["products","items","merchandise"]\nossie.model: "tpcds_retail_model", ossie.dataset: "item"'
  reaggregate: true
  entities:
    `i_item_sk` PRIMARY
  dimensions:
    `i_brand` description: 'Brand name\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["brand","manufacturer"]',
    `i_category` description: 'Item category\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["product category","department"]',
    `i_current_price` description: 'Current price of the item\nossie.dimension.is_time: false\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["current price","list price"]',
    `i_item_desc` description: 'Item description\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["product description","item name"]',
    `i_item_id` description: 'Business key for item\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["item ID","product ID","SKU"]',
    `i_item_sk` description: 'Surrogate key for item\nossie.dimension.is_time: false\nossie.datatype: "Integer"'
  metrics:
) AS
grain: `i_item_sk`
SELECT
  dimensions:
    `item`.`i_brand` AS `i_brand`,
    `item`.`i_category` AS `i_category`,
    `item`.`i_current_price` AS `i_current_price`,
    `item`.`i_item_desc` AS `i_item_desc`,
    `item`.`i_item_id` AS `i_item_id`,
    `item`.`i_item_sk` AS `i_item_sk`
FROM `default_catalog`.`tpcds`.`item` AS `item`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_retail_model__store` (
  description: 'Store dimension with location and store attributes\nossie.ai_context.synonyms: ["stores","retail locations","branches"]\nossie.model: "tpcds_retail_model", ossie.dataset: "store"'
  reaggregate: true
  entities:
    `s_store_sk` PRIMARY
  dimensions:
    `s_city` description: 'City where store is located\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["city","store location"]',
    `s_number_employees` description: 'Number of employees at the store\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["employee count","staff size"]',
    `s_state` description: 'State where store is located\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["state","region"]',
    `s_store_id` description: 'Business key for store\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["store ID","store number"]',
    `s_store_name` description: 'Store name\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["store name","location name"]',
    `s_store_sk` description: 'Surrogate key for store\nossie.dimension.is_time: false\nossie.datatype: "Integer"'
  metrics:
    `store_productivity__part2` description: 'Ossie helper: aggregate 2 of metric \'store_productivity\', SUM(store.s_number_employees)'
) AS
grain: `s_store_sk`
SELECT
  dimensions:
    `store`.`s_city` AS `s_city`,
    `store`.`s_number_employees` AS `s_number_employees`,
    `store`.`s_state` AS `s_state`,
    `store`.`s_store_id` AS `s_store_id`,
    `store`.`s_store_name` AS `s_store_name`,
    `store`.`s_store_sk` AS `s_store_sk`
  metrics:
    SUM(`store`.`s_number_employees`) AS `store_productivity__part2`
FROM `default_catalog`.`tpcds`.`store` AS `store`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_retail_model__store_sales` (
  description: 'Fact table containing all store sales transactions\nossie.ai_context.synonyms: ["sales transactions","store purchases","retail sales","POS data"]\nossie.model: "tpcds_retail_model", ossie.dataset: "store_sales"'
  reaggregate: true
  entities:
    [`ss_item_sk`, `ss_ticket_number`] PRIMARY,
    `ss_customer_sk` FOREIGN REFERENCES `default_catalog`.`osi_base`.`tpcds_retail_model__customer`.[`c_customer_sk`],
    `ss_sold_date_sk` FOREIGN REFERENCES `default_catalog`.`osi_base`.`tpcds_retail_model__date_dim`.[`d_date_sk`],
    `ss_item_sk` FOREIGN REFERENCES `default_catalog`.`osi_base`.`tpcds_retail_model__item`.[`i_item_sk`],
    `ss_store_sk` FOREIGN REFERENCES `default_catalog`.`osi_base`.`tpcds_retail_model__store`.[`s_store_sk`]
  dimensions:
    `ss_customer_sk` description: 'Foreign key to customer dimension\nossie.dimension.is_time: false\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["customer key"]',
    `ss_ext_sales_price` description: 'Extended sales price (quantity * price)\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["total price","line total"]',
    `ss_item_sk` description: 'Foreign key to item dimension\nossie.dimension.is_time: false\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["item key","product key"]',
    `ss_net_profit` description: 'Net profit from the sale\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["profit per sale","margin"]',
    `ss_quantity` description: 'Quantity of items sold\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["units sold","quantity"]',
    `ss_sales_price` description: 'Sales price per unit\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["unit price","sales price"]',
    `ss_sold_date_sk` description: 'Foreign key to date dimension\nossie.dimension.is_time: false\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["sale date key"]',
    `ss_store_sk` description: 'Foreign key to store dimension\nossie.dimension.is_time: false\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["store key"]',
    `ss_ticket_number` description: 'Ticket number identifying the sales transaction\nossie.dimension.is_time: false\nossie.datatype: "Integer"'
  metrics:
    `sales_by_brand` description: 'Total sales by brand (requires grouping by item.i_brand)\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["brand sales","brand performance","brand revenue"]',
    `total_profit` description: 'Total net profit from store sales\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["net profit","total earnings"]',
    `total_quantity` description: 'Total quantity sold across all store sales\nossie.datatype: "Integer"',
    `total_sales` description: 'Total sales revenue across all transactions\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["total revenue","gross sales","sales amount"]',
    `customer_lifetime_value__part1` description: 'Ossie helper: aggregate 1 of metric \'customer_lifetime_value\', SUM(store_sales.ss_ext_sales_price)',
    `store_productivity__part1` description: 'Ossie helper: aggregate 1 of metric \'store_productivity\', SUM(store_sales.ss_ext_sales_price)'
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
  metrics:
    SUM(`store_sales`.`ss_ext_sales_price`) AS `sales_by_brand`,
    SUM(`store_sales`.`ss_net_profit`) AS `total_profit`,
    SUM(`store_sales`.`ss_quantity`) AS `total_quantity`,
    SUM(`store_sales`.`ss_ext_sales_price`) AS `total_sales`,
    SUM(`store_sales`.`ss_ext_sales_price`) AS `customer_lifetime_value__part1`,
    SUM(`store_sales`.`ss_ext_sales_price`) AS `store_productivity__part1`
FROM `default_catalog`.`tpcds`.`store_sales` AS `store_sales`;

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`tpcds_retail_model` (
  description: 'TPC-DS retail semantic model for sales and customer analytics\nossie.ai_context.instructions: "Use this semantic model for retail analytics. It provides comprehensive sales, customer, product, and store data from the TPC-DS benchmark. The model supports time-based analysis, customer segmentation, product performance, and store operations metrics."\nUnlike Ossie Layer 3, this view also returns groups that no row of a metric\'s dataset reaches, with that metric NULL (0 for a count); the other groups have the same values.\nossie.model: "tpcds_retail_model", ossie.component: ["customer","date_dim","item","store","store_sales"]\n\n[dataset customer]\nCustomer dimension with demographic information\nossie.ai_context.synonyms: ["customers","shoppers","buyers"]\n\n[dataset date_dim]\nDate dimension with calendar attributes\nossie.ai_context.synonyms: ["calendar","dates","time periods"]\n\n[dataset item]\nItem/Product dimension with product attributes\nossie.ai_context.synonyms: ["products","items","merchandise"]\n\n[dataset store]\nStore dimension with location and store attributes\nossie.ai_context.synonyms: ["stores","retail locations","branches"]\n\n[dataset store_sales]\nFact table containing all store sales transactions\nossie.ai_context.synonyms: ["sales transactions","store purchases","retail sales","POS data"]\n\n[relationship store_sales_to_customer] store_sales -> customer\nossie.ai_context.synonyms: ["customer purchase relationship","who bought"]\n\n[relationship store_sales_to_date] store_sales -> date_dim\nossie.ai_context.synonyms: ["sales date relationship","when sale occurred"]\n\n[relationship store_sales_to_item] store_sales -> item\nossie.ai_context.synonyms: ["product sold relationship","what was sold"]\n\n[relationship store_sales_to_store] store_sales -> store\nossie.ai_context.synonyms: ["store location relationship","where sale occurred"]'
  reaggregate: true
  entities:
    [`c_customer_id`, `c_customer_sk`, `c_email_address`, `c_first_name`, `c_last_name`, `customer_full_name`, `d_date`, `d_date_sk`, `d_moy`, `d_quarter_name`, `d_year`, `i_brand`, `i_category`, `i_current_price`, `i_item_desc`, `i_item_id`, `i_item_sk`, `s_city`, `s_number_employees`, `s_state`, `s_store_id`, `s_store_name`, `s_store_sk`, `ss_customer_sk`, `ss_ext_sales_price`, `ss_item_sk`, `ss_net_profit`, `ss_quantity`, `ss_sales_price`, `ss_sold_date_sk`, `ss_store_sk`, `ss_ticket_number`] UNIQUE
  dimensions:
    `c_customer_id` description: 'Business key for customer\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["customer ID","customer number"]',
    `c_customer_sk` description: 'Surrogate key for customer\nossie.dimension.is_time: false\nossie.datatype: "Integer"',
    `c_email_address` description: 'Customer email address\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["email","contact"]',
    `c_first_name` description: 'Customer first name\nossie.dimension.is_time: false\nossie.datatype: "String"',
    `c_last_name` description: 'Customer last name\nossie.dimension.is_time: false\nossie.datatype: "String"',
    `customer_full_name` description: 'Customer full name (computed field)\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["full name","customer name"]',
    `d_date` description: 'Actual date value\nossie.datatype: "Date"\nossie.ai_context.synonyms: ["date","calendar date","sale date","transaction date"]',
    `d_date_sk` description: 'Surrogate key for date\nossie.dimension.is_time: false\nossie.datatype: "Integer"',
    `d_moy` description: 'Month of year (1-12)\nossie.dimension.is_time: true\nossie.ai_context.synonyms: ["month"]',
    `d_quarter_name` description: 'Quarter name (e.g., 2024Q1)\nossie.dimension.is_time: true\nossie.ai_context.synonyms: ["quarter","fiscal quarter"]',
    `d_year` description: 'Year\nossie.dimension.is_time: true\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["year"]',
    `i_brand` description: 'Brand name\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["brand","manufacturer"]',
    `i_category` description: 'Item category\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["product category","department"]',
    `i_current_price` description: 'Current price of the item\nossie.dimension.is_time: false\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["current price","list price"]',
    `i_item_desc` description: 'Item description\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["product description","item name"]',
    `i_item_id` description: 'Business key for item\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["item ID","product ID","SKU"]',
    `i_item_sk` description: 'Surrogate key for item\nossie.dimension.is_time: false\nossie.datatype: "Integer"',
    `s_city` description: 'City where store is located\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["city","store location"]',
    `s_number_employees` description: 'Number of employees at the store\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["employee count","staff size"]',
    `s_state` description: 'State where store is located\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["state","region"]',
    `s_store_id` description: 'Business key for store\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["store ID","store number"]',
    `s_store_name` description: 'Store name\nossie.dimension.is_time: false\nossie.datatype: "String"\nossie.ai_context.synonyms: ["store name","location name"]',
    `s_store_sk` description: 'Surrogate key for store\nossie.dimension.is_time: false\nossie.datatype: "Integer"',
    `ss_customer_sk` description: 'Foreign key to customer dimension\nossie.dimension.is_time: false\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["customer key"]',
    `ss_ext_sales_price` description: 'Extended sales price (quantity * price)\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["total price","line total"]',
    `ss_item_sk` description: 'Foreign key to item dimension\nossie.dimension.is_time: false\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["item key","product key"]',
    `ss_net_profit` description: 'Net profit from the sale\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["profit per sale","margin"]',
    `ss_quantity` description: 'Quantity of items sold\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["units sold","quantity"]',
    `ss_sales_price` description: 'Sales price per unit\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["unit price","sales price"]',
    `ss_sold_date_sk` description: 'Foreign key to date dimension\nossie.dimension.is_time: false\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["sale date key"]',
    `ss_store_sk` description: 'Foreign key to store dimension\nossie.dimension.is_time: false\nossie.datatype: "Integer"\nossie.ai_context.synonyms: ["store key"]',
    `ss_ticket_number` description: 'Ticket number identifying the sales transaction\nossie.dimension.is_time: false\nossie.datatype: "Integer"'
  metrics:
    `customer_lifetime_value` description: 'Average lifetime sales value per customer\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["CLV","LTV","customer value","lifetime revenue"]',
    `sales_by_brand` description: 'Total sales by brand (requires grouping by item.i_brand)\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["brand sales","brand performance","brand revenue"]',
    `store_productivity` description: 'Sales per employee across stores\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["sales per employee","employee productivity","revenue per employee"]',
    `total_profit` description: 'Total net profit from store sales\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["net profit","total earnings"]',
    `total_quantity` description: 'Total quantity sold across all store sales\nossie.datatype: "Integer"',
    `total_sales` description: 'Total sales revenue across all transactions\nossie.datatype: "Decimal"\nossie.ai_context.synonyms: ["total revenue","gross sales","sales amount"]'
) AS
grain: [`c_customer_id`, `c_customer_sk`, `c_email_address`, `c_first_name`, `c_last_name`, `customer_full_name`, `d_date`, `d_date_sk`, `d_moy`, `d_quarter_name`, `d_year`, `i_brand`, `i_category`, `i_current_price`, `i_item_desc`, `i_item_id`, `i_item_sk`, `s_city`, `s_number_employees`, `s_state`, `s_store_id`, `s_store_name`, `s_store_sk`, `ss_customer_sk`, `ss_ext_sales_price`, `ss_item_sk`, `ss_net_profit`, `ss_quantity`, `ss_sales_price`, `ss_sold_date_sk`, `ss_store_sk`, `ss_ticket_number`]
SELECT
  dimensions:
    `customer`.`c_customer_id` AS `c_customer_id`,
    `customer`.`c_customer_sk` AS `c_customer_sk`,
    `customer`.`c_email_address` AS `c_email_address`,
    `customer`.`c_first_name` AS `c_first_name`,
    `customer`.`c_last_name` AS `c_last_name`,
    `customer`.`customer_full_name` AS `customer_full_name`,
    `date_dim`.`d_date` AS `d_date`,
    `date_dim`.`d_date_sk` AS `d_date_sk`,
    `date_dim`.`d_moy` AS `d_moy`,
    `date_dim`.`d_quarter_name` AS `d_quarter_name`,
    `date_dim`.`d_year` AS `d_year`,
    `item`.`i_brand` AS `i_brand`,
    `item`.`i_category` AS `i_category`,
    `item`.`i_current_price` AS `i_current_price`,
    `item`.`i_item_desc` AS `i_item_desc`,
    `item`.`i_item_id` AS `i_item_id`,
    `item`.`i_item_sk` AS `i_item_sk`,
    `store`.`s_city` AS `s_city`,
    `store`.`s_number_employees` AS `s_number_employees`,
    `store`.`s_state` AS `s_state`,
    `store`.`s_store_id` AS `s_store_id`,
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
  metrics:
    `store_sales`.`customer_lifetime_value__part1` / `customer`.`customer_lifetime_value__part2` AS `customer_lifetime_value`,
    `store_sales`.`sales_by_brand` AS `sales_by_brand`,
    `store_sales`.`store_productivity__part1` / NULLIF(`store`.`store_productivity__part2`, 0) AS `store_productivity`,
    `store_sales`.`total_profit` AS `total_profit`,
    `store_sales`.`total_quantity` AS `total_quantity`,
    `store_sales`.`total_sales` AS `total_sales`
FROM `default_catalog`.`osi_base`.`tpcds_retail_model__customer` AS `customer`
FULL OUTER JOIN `default_catalog`.`osi_base`.`tpcds_retail_model__store_sales` AS `store_sales` WITH SEMANTIC ON `store_sales`.`ss_customer_sk` = `customer`.`c_customer_sk`
FULL OUTER JOIN `default_catalog`.`osi_base`.`tpcds_retail_model__date_dim` AS `date_dim` WITH SEMANTIC ON `store_sales`.`ss_sold_date_sk` = `date_dim`.`d_date_sk`
FULL OUTER JOIN `default_catalog`.`osi_base`.`tpcds_retail_model__item` AS `item` WITH SEMANTIC ON `store_sales`.`ss_item_sk` = `item`.`i_item_sk`
FULL OUTER JOIN `default_catalog`.`osi_base`.`tpcds_retail_model__store` AS `store` WITH SEMANTIC ON `store_sales`.`ss_store_sk` = `store`.`s_store_sk`;
