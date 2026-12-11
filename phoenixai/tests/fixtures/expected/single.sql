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

CREATE SEMANTIC VIEW `default_catalog`.`osi_base`.`web__page_views` (
  description: 'ossie.model: "web", ossie.dataset: "page_views"\n\n[model web]\nPage views'
  reaggregate: true
  entities:
    `view_id` PRIMARY
  dimensions:
    `page`,
    `view_day` description: 'ossie.dimension.is_time: true',
    `view_id`
  metrics:
    `running_views`,
    `views`,
    `visitors`,
    `views_per_visitor`
) AS
grain: `view_id`
SELECT
  dimensions:
    `page_views`.`page` AS `page`,
    CAST(`page_views`.`viewed_at` AS DATE) AS `view_day`,
    `page_views`.`view_id` AS `view_id`
  metrics:
    SUM(COUNT(*)) OVER (ORDER BY `view_day` NULLS LAST ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS `running_views`,
    COUNT(*) AS `views`,
    COUNT(DISTINCT `page_views`.`visitor_id`) AS `visitors`,
    `views` / `visitors` AS `views_per_visitor`
FROM `default_catalog`.`osi_raw`.`page_views` AS `page_views`;
