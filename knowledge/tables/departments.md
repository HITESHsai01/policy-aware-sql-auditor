---
id: table.departments
version: 1
type: table
title: Departments Table
description: Master record of company organizational departments.
tags:
  - department
  - org
  - division
  - engineering
  - marketing
  - human resources
  - legal
  - compliance
  - product design
tables:
  - departments
related_concepts:
  - table.budgets
  - table.expenses
columns:
  - name: id
    type: INTEGER
    primary_key: true
    description: Primary key for department.
  - name: name
    type: TEXT
    description: Exact department title; valid values are 'Engineering', 'Marketing', 'Human Resources', 'Legal & Compliance', and 'Product Design'.
---

# Table: departments

Contains internal corporate organizational units.

### Domain Values & Naming Notes
- The primary key column is `departments.id` (there is no `department_id` column on `departments`).
- Exact valid values for `departments.name` are: `'Engineering'`, `'Marketing'`, `'Human Resources'`, `'Legal & Compliance'`, and `'Product Design'`.
- When a question mentions shorthand like `"Legal"`, match `departments.name = 'Legal & Compliance'`. Only filter on `departments.name` when a specific department is requested—never add a department filter for queries asking across all departments.
- When simply listing departments on their own, query ONLY `departments`—do **not** join `expenses` or `budgets` unless the question asks about spend, expenses, or budgets.
- When asked to show or list departments in a query about `budgets` or `expenses`, join with `departments` and select `departments.name` (not just `department_id`).

