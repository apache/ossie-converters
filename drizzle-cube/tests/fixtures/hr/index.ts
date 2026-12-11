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

// A hand-written drizzle-cube model: the native fixture for the interop matrix.
// It covers a tenant filter on every cube, a computed dimension, filtered,
// statistical and calculated measures, a hierarchy, and belongsTo / hasMany
// joins. The cubes form one connected model with single-column keys, so other
// converters (Cube views, dbt entities) can take its export. It sets no
// dimension or measure title and no `shown: false`: those export as
// display_name and extended_metadata, which the pinned ossie submodule's
// schema does not have yet.

import { eq, sql } from 'drizzle-orm'
import { defineCube, type Cube, type QueryContext } from 'drizzle-cube/server'
import { badges, departments, employees } from './schema.js'

function orgId(ctx: QueryContext): number {
  const value = ctx.securityContext.organisationId
  if (typeof value !== 'number') throw new Error('Missing number security context value organisationId.')
  return value
}

const Employees: Cube = defineCube('Employees', {
  title: 'Employees',
  description: 'People on the payroll',
  exampleQuestions: ['How many active employees are there?'],
  sql: (ctx) => ({ from: employees, where: eq(employees.organisationId, orgId(ctx)) }),
  dimensions: {
    id: { name: 'id', type: 'number', sql: employees.id, primaryKey: true },
    name: { name: 'name', type: 'string', sql: employees.name, synonyms: ['staff name'] },
    emailDomain: { name: 'emailDomain', type: 'string', sql: sql`split_part(${employees.email}, '@', 2)` },
    departmentId: { name: 'departmentId', type: 'number', sql: employees.departmentId },
    salary: { name: 'salary', type: 'number', sql: employees.salary, format: 'currency' },
    active: { name: 'active', type: 'boolean', sql: employees.active },
    createdAt: { name: 'createdAt', type: 'time', sql: employees.createdAt, granularities: ['day', 'month'] }
  },
  measures: {
    count: { name: 'count', type: 'countDistinct', sql: employees.id },
    activeCount: { name: 'activeCount', type: 'count', sql: employees.id, filters: [() => sql`${employees.active} = true`] },
    totalSalary: { name: 'totalSalary', type: 'sum', sql: employees.salary, synonyms: ['payroll'] },
    avgSalary: { name: 'avgSalary', type: 'avg', sql: employees.salary },
    medianSalary: { name: 'medianSalary', type: 'median', sql: employees.salary },
    p95Salary: { name: 'p95Salary', type: 'p95', sql: employees.salary },
    salaryPerHead: { name: 'salaryPerHead', type: 'calculated', calculatedSql: '{totalSalary} / NULLIF({count}, 0)' }
  },
  hierarchies: {
    org: { name: 'org', title: 'Organisation', levels: ['departmentId', 'name'] }
  },
  joins: {
    Departments: {
      targetCube: () => Departments,
      relationship: 'belongsTo',
      on: [{ source: employees.departmentId, target: departments.id }]
    },
    Badges: {
      targetCube: () => Badges,
      relationship: 'hasMany',
      on: [{ source: employees.id, target: badges.employeeId }]
    }
  }
})

const Departments: Cube = defineCube('Departments', {
  title: 'Departments',
  sql: (ctx) => ({ from: departments, where: eq(departments.organisationId, orgId(ctx)) }),
  dimensions: {
    id: { name: 'id', type: 'number', sql: departments.id, primaryKey: true },
    name: { name: 'name', type: 'string', sql: departments.name }
  },
  measures: {
    count: { name: 'count', type: 'count', sql: departments.id },
    totalBudget: { name: 'totalBudget', type: 'sum', sql: departments.budget }
  },
  joins: {
    Employees: {
      targetCube: () => Employees,
      relationship: 'hasMany',
      on: [{ source: departments.id, target: employees.departmentId }]
    }
  }
})

const Badges: Cube = defineCube('Badges', {
  sql: (ctx) => ({ from: badges, where: eq(badges.organisationId, orgId(ctx)) }),
  dimensions: {
    id: { name: 'id', type: 'number', sql: badges.id, primaryKey: true },
    employeeId: { name: 'employeeId', type: 'number', sql: badges.employeeId },
    label: { name: 'label', type: 'string', sql: badges.label }
  },
  measures: {
    count: { name: 'count', type: 'count', sql: badges.id }
  },
  joins: {
    Employees: {
      targetCube: () => Employees,
      relationship: 'belongsTo',
      on: [{ source: badges.employeeId, target: employees.id }]
    }
  }
})

export const allCubes: Cube[] = [Employees, Departments, Badges]
