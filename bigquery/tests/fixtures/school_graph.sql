--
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
--
-- Based on Google's documented BigQuery SchoolGraph example.
CREATE OR REPLACE PROPERTY GRAPH university.SchoolGraph
  NODE TABLES (
    university.College
      KEY (college_id)
      PROPERTIES (
        college_id,
        college_name OPTIONS(
          description = "College name",
          synonyms = ["school"]
        )
      ),
    university.Department
      KEY (dept_id)
      PROPERTIES (
        dept_id,
        dept_name,
        college_id,
        budget OPTIONS(description = "Department budget in USD"),
        COALESCE(budget, 0) AS budget_or_zero,
        MEASURE(SUM(budget)) AS total_budget,
        MEASURE(AVG(COALESCE(budget, 0))) AS avg_budget_inline,
        MEASURE(AVG(budget_or_zero)) AS avg_budget_property
      ),
    university.Course
      KEY (course_id)
      PROPERTIES (
        course_id,
        course_name,
        credits,
        dept_id,
        MEASURE(AVG(credits)) AS avg_credits,
        MEASURE(SUM(credits)) AS total_credits,
        MEASURE(COUNT(course_id)) AS course_count,
        MEASURE(
          SAFE_DIVIDE(AGG(total_credits), NULLIF(AGG(course_count), 0))
        ) AS computed_avg_credits
      )
  )
  EDGE TABLES (
    university.Department AS CollegeDept
      KEY (dept_id)
      SOURCE KEY (college_id) REFERENCES College (college_id)
      DESTINATION KEY (dept_id) REFERENCES Department (dept_id)
      NO PROPERTIES,
    university.Course AS DeptCourse
      KEY (course_id)
      SOURCE KEY (dept_id) REFERENCES Department (dept_id)
      DESTINATION KEY (course_id) REFERENCES Course (course_id)
      NO PROPERTIES
  );
