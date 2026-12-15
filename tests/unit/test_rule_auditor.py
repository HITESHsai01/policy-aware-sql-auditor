"""
Unit tests for Deterministic Rule-Compliance Auditor (rule_auditor.py).
"""

import pytest
from sql_auditor.config import KNOWLEDGE_DIR
from sql_auditor.schema_inspector import inspect_schema
from sql_auditor.knowledge_loader import load_knowledge_bundle
from sql_auditor.rule_auditor import RuleAuditor, AuditStatus


@pytest.fixture(scope="module")
def schema():
    return inspect_schema()


@pytest.fixture(scope="module")
def bundle(schema):
    return load_knowledge_bundle(knowledge_dir=KNOWLEDGE_DIR, schema=schema)


@pytest.fixture(scope="module")
def auditor(schema):
    return RuleAuditor(schema=schema)


def test_audit_passes_valid_departmental_spend(auditor, bundle):
    rules = [
        bundle.get("metric.departmental_spend"),
        bundle.get("policy.fiscal_year"),
        bundle.get("policy.expense_reimbursement"),
    ]
    sql = """
        SELECT d.name, SUM(e.amount) AS total_spend
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE e.status = 'approved'
          AND e.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.PASS
    assert res.is_compliant is True
    assert len(res.violations) == 0
    assert "metric.departmental_spend@v1" in res.passed_rules


def test_audit_fails_missing_approved_status_filter(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    # Query has date filter but omits status='approved'
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE e.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.FAIL
    assert res.is_compliant is False
    v_messages = [v.message for v in res.violations]
    assert any("expenses.status = 'approved'" in m for m in v_messages)


def test_audit_fails_missing_fiscal_year_date_bounds(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    # Query has status='approved' but no date bounds
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE e.status = 'approved'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.FAIL
    v_messages = [v.message for v in res.violations]
    assert any("fiscal year date boundary" in m.lower() for m in v_messages)


def test_audit_predicate_normalization_in_clause(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    # Uses e.status IN ('approved') instead of e.status = 'approved'
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE e.status IN ('approved')
          AND e.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.PASS


def test_audit_predicate_normalization_strftime_date(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    # Uses strftime('%Y', e.expense_date) = '2024'
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE e.status = 'approved'
          AND strftime('%Y', e.expense_date) = '2024'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.PASS


def test_audit_fails_forbidden_substitute_is_active(auditor, bundle):
    rules = [bundle.get("metric.active_customer")]
    # AI incorrectly uses customers.is_active = 1
    sql = "SELECT count(*) FROM customers c WHERE c.is_active = 1;"
    res = auditor.audit(sql, rules=rules)
    assert res.status == AuditStatus.FAIL
    types = [v.violation_type for v in res.violations]
    assert "FORBIDDEN_SUBSTITUTE" in types
    messages = [v.message for v in res.violations]
    assert any("customers.is_active" in m for m in messages)


def test_audit_passes_valid_active_customer(auditor, bundle):
    rules = [bundle.get("metric.active_customer")]
    sql = """
        SELECT count(DISTINCT c.id)
        FROM customers c
        JOIN orders o ON c.id = o.customer_id
        WHERE o.status = 'completed'
          AND o.order_date >= '2025-01-01';
    """
    res = auditor.audit(sql, rules=rules, context={"reference_date": "2025-03-15"})
    assert res.status == AuditStatus.PASS
    assert res.is_compliant is True


def test_audit_alias_resolution(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    # Uses unadorned alias 'exp'
    sql = """
        SELECT d.name, SUM(exp.amount)
        FROM departments d
        JOIN expenses exp ON d.id = exp.department_id
        WHERE exp.status = 'approved'
          AND exp.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.PASS


def test_audit_unqualified_column_resolution(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    # Uses unqualified 'status' and 'expense_date'
    sql = """
        SELECT d.name, SUM(expenses.amount)
        FROM departments d
        JOIN expenses ON d.id = expenses.department_id
        WHERE status = 'approved'
          AND expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.PASS


def test_audit_fails_cross_table_column_confusion(auditor, bundle):
    """Ensure orders.status='approved' does NOT satisfy required expenses.status='approved'."""
    rules = [bundle.get("metric.departmental_spend")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        JOIN orders o ON d.id = o.customer_id
        WHERE o.status = 'approved'
          AND e.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.FAIL
    assert res.is_compliant is False
    assert any("expenses.status" in v.message for v in res.violations)


def test_audit_where_join_equality_passes(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d, expenses e
        WHERE d.id = e.department_id
          AND e.status = 'approved'
          AND e.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.PASS


def test_audit_where_cartesian_product_fails(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d, expenses e
        WHERE d.name = 'Engineering'
          AND e.status = 'approved'
          AND e.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_JOIN" for v in res.violations)


def test_audit_where_join_guarded_by_or_fails(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d, expenses e
        WHERE (d.id = e.department_id OR 1 = 1)
          AND e.status = 'approved'
          AND e.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_JOIN" for v in res.violations)


def test_audit_where_join_guarded_by_not_fails(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d, expenses e
        WHERE NOT (d.id = e.department_id)
          AND e.status = 'approved'
          AND e.expense_date BETWEEN '2024-01-01' AND '2024-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2024})
    assert res.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_JOIN" for v in res.violations)


# --- Scope-Aware Policy Bypass & Fiscal Year Boundary Tests ---


def test_audit_fails_exists_subquery_filter_bypass(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE EXISTS (SELECT 1 FROM expenses e2 WHERE e2.status = 'approved')
          AND e.expense_date BETWEEN '2025-01-01' AND '2025-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2025})
    assert res.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_FILTER" for v in res.violations)


def test_audit_fails_or_tautology_filter_bypass(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE (e.status = 'approved' OR 1 = 1)
          AND e.expense_date BETWEEN '2025-01-01' AND '2025-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2025})
    assert res.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_FILTER" for v in res.violations)


def test_audit_fails_left_join_on_filter_bypass(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        LEFT JOIN expenses e
          ON d.id = e.department_id
         AND e.status = 'approved'
         AND e.expense_date BETWEEN '2025-01-01' AND '2025-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2025})
    assert res.status == AuditStatus.FAIL
    types = {v.violation_type for v in res.violations}
    assert "MISSING_FILTER" in types
    assert "MISSING_DATE_BOUNDS" in types


def test_audit_fails_union_all_missing_filter_in_one_branch(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    sql = """
        SELECT d.name, e.amount
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE e.status = 'approved'
          AND e.expense_date BETWEEN '2025-01-01' AND '2025-12-31'
        UNION ALL
        SELECT d.name, e2.amount
        FROM departments d
        JOIN expenses e2 ON d.id = e2.department_id
        WHERE e2.expense_date BETWEEN '2025-01-01' AND '2025-12-31';
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2025})
    assert res.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_FILTER" for v in res.violations)


@pytest.mark.parametrize(
    "bad_date_clause",
    [
        "e.expense_date >= '2000-01-01'",
        "e.expense_date BETWEEN '2025-06-01' AND '2025-06-02'",
        "e.expense_date BETWEEN '2025-06-01' AND '2025-12-31'",
    ],
)
def test_audit_fails_loose_or_narrow_fiscal_year_dates(auditor, bundle, bad_date_clause):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    sql = f"""
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE e.status = 'approved'
          AND {bad_date_clause}
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2025})
    assert res.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_DATE_BOUNDS" for v in res.violations)


def test_audit_passes_direct_where_status_approved(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    sql = """
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE status = 'approved'
          AND e.expense_date BETWEEN '2025-01-01' AND '2025-12-31'
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2025})
    assert res.status == AuditStatus.PASS
    assert res.is_compliant is True


def test_audit_passes_cte_filtering_expenses_before_outer_aggregation(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    sql = """
        WITH approved_2025 AS (
            SELECT department_id, amount
            FROM expenses
            WHERE status = 'approved'
              AND expense_date BETWEEN '2025-01-01' AND '2025-12-31'
        )
        SELECT d.name, SUM(a.amount) AS total_spend
        FROM departments d
        JOIN approved_2025 a ON d.id = a.department_id
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2025})
    assert res.status == AuditStatus.PASS
    assert res.is_compliant is True


@pytest.mark.parametrize(
    "valid_date_clause",
    [
        "e.expense_date BETWEEN '2025-01-01' AND '2025-12-31'",
        "e.expense_date >= '2025-01-01' AND e.expense_date <= '2025-12-31'",
        "e.expense_date >= '2025-01-01' AND e.expense_date < '2026-01-01'",
    ],
)
def test_audit_passes_valid_fy2025_date_formats(auditor, bundle, valid_date_clause):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]
    sql = f"""
        SELECT d.name, SUM(e.amount)
        FROM departments d
        JOIN expenses e ON d.id = e.department_id
        WHERE e.status = 'approved'
          AND {valid_date_clause}
        GROUP BY d.name;
    """
    res = auditor.audit(sql, rules=rules, context={"fiscal_year": 2025})
    assert res.status == AuditStatus.PASS
    assert res.is_compliant is True


# --- Relative Date Window Bypass Tests ---


@pytest.mark.parametrize(
    "bad_rel_date_clause",
    [
        "o.order_date >= '2000-01-01'",
        "'2000-01-01' <= o.order_date",
        "o.order_date >= date('now', '-365 days')",
        "strftime('%Y', o.order_date) = '2025'",
    ],
)
def test_audit_fails_relative_date_window_bypass(auditor, bundle, bad_rel_date_clause):
    active_rule = bundle.get("metric.active_customer")
    assert active_rule is not None
    sql = f"""
        SELECT count(DISTINCT c.id)
        FROM customers c
        JOIN orders o ON c.id = o.customer_id
        WHERE o.status = 'completed'
          AND {bad_rel_date_clause};
    """
    res = auditor.audit(sql, rules=[active_rule], context={"reference_date": "2025-03-15"})
    assert res.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_DATE_BOUNDS" for v in res.violations)


@pytest.mark.parametrize(
    "valid_rel_date_clause",
    [
        "o.order_date >= '2025-01-01'",
        "'2025-01-01' <= o.order_date",
        "o.order_date >= date('now', '-90 days')",
        "o.order_date >= datetime('now', '-90 days')",
    ],
)
def test_audit_passes_valid_relative_date_window(auditor, bundle, valid_rel_date_clause):
    active_rule = bundle.get("metric.active_customer")
    assert active_rule is not None
    sql = f"""
        SELECT count(DISTINCT c.id)
        FROM customers c
        JOIN orders o ON c.id = o.customer_id
        WHERE o.status = 'completed'
          AND {valid_rel_date_clause};
    """
    res = auditor.audit(sql, rules=[active_rule], context={"reference_date": "2025-03-15"})
    assert res.status == AuditStatus.PASS
    assert res.is_compliant is True


def test_audit_passes_snapshot_date_with_benchmark_reference_date(auditor, bundle):
    active_rule = bundle.get("metric.active_customer")
    assert active_rule is not None
    sql = """
        SELECT COUNT(DISTINCT customers.id)
        FROM customers
        JOIN orders ON customers.id = orders.customer_id
        WHERE orders.status = 'completed'
          AND orders.order_date >= '2025-01-01';
    """
    res = auditor.audit(sql, rules=[active_rule], context={"reference_date": "2025-03-31"})
    assert res.status == AuditStatus.PASS
    assert res.is_compliant is True


def test_audit_multi_year_dense_rank_cte_requires_approved_status(auditor, bundle):
    rules = [bundle.get("metric.departmental_spend"), bundle.get("policy.fiscal_year")]

    valid_cte = """
        WITH ranked AS (
            SELECT
                strftime('%Y', e.expense_date) AS fiscal_year,
                d.name AS department_name,
                SUM(e.amount) AS total_spend,
                DENSE_RANK() OVER (
                    PARTITION BY strftime('%Y', e.expense_date)
                    ORDER BY SUM(e.amount) DESC
                ) AS rnk
            FROM departments d
            JOIN expenses e ON d.id = e.department_id
            WHERE e.status = 'approved'
            GROUP BY fiscal_year, d.name
        )
        SELECT * FROM ranked WHERE rnk <= 2;
    """
    res = auditor.audit(valid_cte, rules=rules, context={"multi_year": True})
    assert res.status == AuditStatus.PASS, f"Unexpected violations: {res.violations}"
    assert res.is_compliant is True

    # Removing status = 'approved' inside CTE must still fail
    unapproved_cte = valid_cte.replace("WHERE e.status = 'approved'", "WHERE 1 = 1")
    res_bad = auditor.audit(unapproved_cte, rules=rules, context={"multi_year": True})
    assert res_bad.status == AuditStatus.FAIL
    assert any("expenses.status = 'approved'" in v.message for v in res_bad.violations)

    # Multi-year grouping must NOT bypass an explicit single-year constraint
    res_single_year = auditor.audit(valid_cte, rules=rules, context={"fiscal_year": 2024})
    assert res_single_year.status == AuditStatus.FAIL
    assert any(v.violation_type == "MISSING_DATE_BOUNDS" for v in res_single_year.violations)







