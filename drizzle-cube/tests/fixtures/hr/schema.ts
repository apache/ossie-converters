/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */

// Drizzle tables for the hand-written drizzle-cube fixture in index.ts.

import { boolean, integer, numeric, pgTable, real, serial, text, timestamp } from 'drizzle-orm/pg-core'

export const employees = pgTable('employees', {
  id: serial('id').primaryKey(),
  organisationId: integer('organisation_id').notNull(),
  name: text('name').notNull(),
  email: text('email'),
  departmentId: integer('department_id'),
  salary: numeric('salary'),
  active: boolean('active'),
  createdAt: timestamp('created_at', { withTimezone: true })
})

export const departments = pgTable('departments', {
  id: serial('id').primaryKey(),
  organisationId: integer('organisation_id').notNull(),
  name: text('name').notNull(),
  budget: real('budget')
})

export const badges = pgTable('badges', {
  id: serial('id').primaryKey(),
  organisationId: integer('organisation_id').notNull(),
  employeeId: integer('employee_id').notNull(),
  label: text('label')
})

