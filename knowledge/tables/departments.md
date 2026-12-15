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
- Exact valid values for `departments.name` are: `'Engineering'`, `'Marketing'`, `'Human Resources'`, `'Legal & Compliance'`, and `'Product Design'`.
- `"Legal"` is shorthand for `'Legal & Compliance'`.

