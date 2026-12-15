"""
Deterministic Rule-Compliance Auditor Module for Policy-Aware SQL Auditor.

Performs static semantic AST auditing over candidate SQL against versioned
business rules (Open Knowledge Format concepts). Verifies that required predicates,
date boundaries, and relational joins are satisfied, while strictly rejecting
forbidden substitute columns.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

from sql_auditor.knowledge_loader import (
    ConceptDefinition,
    ForbiddenSubstitute,
    RequiredFilter,
    RequiredJoin,

)
from sql_auditor.schema_inspector import DatabaseSchema


class AuditStatus(str, Enum):
    """Compliance audit evaluation outcome status."""

    PASS = "PASS"
    """Query strictly satisfied all evaluated business rules and constraints."""

    FAIL = "FAIL"
    """Query violated one or more business rules or compliance requirements."""


@dataclass
class RuleViolation:
    """Diagnostic detail recording a single compliance policy violation.

    Attributes:
        rule_id: Unique identifier of the violated OKF concept.
        rule_version: Version number of the violated concept.
        violation_type: Category code:
            - 'MISSING_FILTER': A required WHERE/ON predicate condition was omitted.
            - 'FORBIDDEN_SUBSTITUTE': An unauthorized proxy column was used.
            - 'MISSING_JOIN': A mandatory relational join condition was omitted.
            - 'MISSING_DATE_BOUNDS': Required fiscal year or activity date range missing.
            - 'PARSE_ERROR': SQL failed syntax parsing during rule auditing.
        message: Descriptive violation message detailing the required predicate or constraint.
    """

    rule_id: str
    rule_version: int
    violation_type: str
    message: str


@dataclass
class RuleAuditResult:
    """Consolidated outcome of semantic compliance evaluation across all relevant concepts.

    Attributes:
        status: AuditStatus.PASS if zero violations occurred; AuditStatus.FAIL otherwise.
        rule_ids: List of all evaluated rule tags ('<id>@v<version>').
        violations: List of specific RuleViolation instances detected.
        passed_rules: List of rule tags that were completely satisfied.
    """

    status: AuditStatus
    rule_ids: List[str] = field(default_factory=list)
    violations: List[RuleViolation] = field(default_factory=list)
    passed_rules: List[str] = field(default_factory=list)

    @property
    def is_compliant(self) -> bool:
        """Returns True if the audit passed with zero violations."""
        return self.status == AuditStatus.PASS and len(self.violations) == 0

    def summary_message(self) -> str:
        """Generates a formatted summary of audit findings suitable for revision feedback.

        Returns:
            Human-readable message listing passed count or bulleted list of violations.
        """
        if self.is_compliant:
            return f"Query compliant with {len(self.passed_rules)} evaluated business rule(s)."
        messages = [f"[{v.rule_id}] {v.message}" for v in self.violations]
        return "Rule audit failed:\n" + "\n".join(messages)


class RuleAuditor:
    """Deterministic semantic rule auditor for candidate SQL queries.

    Traverses parsed SQLGlot AST representations to evaluate predicate conditions,
    table joins, and column references against OKF business compliance definitions.
    """

    def __init__(self, schema: Optional[DatabaseSchema] = None):
        """Initializes the rule auditor with an optional schema catalog.

        Args:
            schema: Optional DatabaseSchema catalog for column disambiguation.
        """
        self.schema = schema

    def audit(
        self,
        sql: str,
        rules: List[ConceptDefinition],
        context: Optional[Dict[str, Any]] = None,
        dialect: str = "sqlite",
    ) -> RuleAuditResult:
        """Audits a candidate SQL query against retrieved OKF business concepts.

        Args:
            sql: The candidate SQL query to audit.
            rules: The list of OKF ConceptDefinition objects retrieved for this query.
            context: Optional context dictionary containing parameters like fiscal_year.
            dialect: SQLGlot dialect name (defaults to 'sqlite').

        Returns:
            RuleAuditResult with PASS/FAIL status and detailed violation diagnostics.
        """
        context = context or {}
        # Parse query with SQLGlot
        try:
            ast = sqlglot.parse_one(sql.strip(), read=dialect)
        except Exception as e:
            return RuleAuditResult(
                status=AuditStatus.FAIL,
                violations=[
                    RuleViolation(
                        rule_id="syntax_check",
                        rule_version=1,
                        violation_type="PARSE_ERROR",
                        message=f"Query failed AST parsing during rule audit: {str(e)}",
                    )
                ],
            )

        if not isinstance(ast, exp.Expression):
            return RuleAuditResult(
                status=AuditStatus.FAIL,
                violations=[
                    RuleViolation(
                        rule_id="syntax_check",
                        rule_version=1,
                        violation_type="PARSE_ERROR",
                        message="Query failed AST parsing during rule audit: expected SQL expression",
                    )
                ],
            )

        # 1. Build Table Alias Map & Scope Tree
        alias_map = self._build_alias_map(ast)
        try:
            root_scope = build_scope(ast)
        except Exception:
            root_scope = None

        # 2. Extract all referenced columns (table.column)
        referenced_columns = self._extract_referenced_columns(ast, alias_map)

        # 4. Check each rule
        violations: List[RuleViolation] = []
        passed_rules: List[str] = []
        evaluated_rule_ids: List[str] = []

        for concept in rules:
            if concept.type in ("index", "table"):
                continue

            # Policies only apply if at least one of their governed tables is present in the query
            tables_in_query = set(alias_map.values())
            if concept.type == "policy":
                if not any(t.lower() in tables_in_query for t in concept.tables):
                    continue

            rule_tag = f"{concept.id}@v{concept.version}"
            evaluated_rule_ids.append(rule_tag)
            concept_violations: List[RuleViolation] = []

            # Check forbidden substitutes
            for fs in concept.forbidden_substitutes:
                canonical_forbidden = self._canonical_col_name(fs.column)
                if canonical_forbidden in referenced_columns:
                    concept_violations.append(
                        RuleViolation(
                            rule_id=concept.id,
                            rule_version=concept.version,
                            violation_type="FORBIDDEN_SUBSTITUTE",
                            message=f"Forbidden substitute column used: {canonical_forbidden}. {fs.reason}",
                        )
                    )

            # Check required filters
            for rf in concept.required_filters:
                v = self._check_required_filter(
                    rf,
                    context,
                    concept,
                    root_scope=root_scope,
                    rules=rules,
                )
                if v:
                    concept_violations.append(v)

            # Check required joins
            for rj in concept.required_joins:
                v = self._check_required_join(rj, ast, alias_map, concept)
                if v:
                    concept_violations.append(v)

            if concept_violations:
                violations.extend(concept_violations)
            else:
                passed_rules.append(rule_tag)

        status = AuditStatus.PASS if not violations else AuditStatus.FAIL
        return RuleAuditResult(
            status=status,
            rule_ids=evaluated_rule_ids,
            violations=violations,
            passed_rules=passed_rules,
        )

    def _build_alias_map(
        self, ast: Union[exp.Expression, exp.Expr]
    ) -> Dict[str, str]:
        """Maps table aliases and table names to lowercased canonical table names.

        Args:
            ast: Parsed SQLGlot query AST.

        Returns:
            Dictionary mapping alias strings to canonical table names.
        """
        alias_map: Dict[str, str] = {}
        for tbl in ast.find_all(exp.Table):
            t_name = tbl.name.lower()
            alias = tbl.alias.lower() if tbl.alias else t_name
            alias_map[alias] = t_name
            alias_map[t_name] = t_name
        return alias_map

    def _canonical_col_name(self, col_str: str) -> str:
        """Normalizes a column or table.column string to lowercase stripped format.

        Args:
            col_str: Raw column identifier string.

        Returns:
            Cleaned lowercased string.
        """
        return col_str.strip().lower()

    def _extract_referenced_columns(
        self, ast: Union[exp.Expression, exp.Expr], alias_map: Dict[str, str]
    ) -> Set[str]:
        """Extracts all canonical table.column identifiers referenced in the query.

        Args:
            ast: Parsed SQLGlot query AST.
            alias_map: Mapping of aliases to canonical table names.

        Returns:
            Set of canonical 'table.column' strings.
        """
        cols: Set[str] = set()
        for c in ast.find_all(exp.Column):
            c_name = c.name.lower()
            if c_name == "*":
                continue
            t_alias = c.table.lower() if c.table else None
            if t_alias:
                resolved_table = alias_map.get(t_alias, t_alias)
                cols.add(f"{resolved_table}.{c_name}")
            elif self.schema:
                # Unqualified column: locate owning table from schema catalog
                for tbl_name in set(alias_map.values()):
                    if self.schema.has_column(tbl_name, c_name):
                        cols.add(f"{tbl_name}.{c_name}")
                        break
            else:
                cols.add(c_name)
        return cols

    def _is_guarded_by_or_or_not(self, node: exp.Expression) -> bool:
        """Determines whether an AST condition node is guarded by a disjunction (OR) or negation (NOT).

        A required policy filter cannot be satisfied if it is an operand of an OR expression
        (since alternative branches could satisfy the clause without the filter) or if it is
        negated by a NOT expression.

        Args:
            node: SQLGlot AST expression node.

        Returns:
            True if the node has an exp.Or or exp.Not in its ancestor chain; False otherwise.
        """
        curr = node.parent
        while curr is not None:
            if isinstance(curr, (exp.Or, exp.Not)):
                return True
            curr = curr.parent
        return False

    def _resolve_col_table(
        self, col_node: exp.Column, alias_map: Dict[str, str]
    ) -> Optional[str]:
        """Resolves an AST Column node to its canonical table name.

        Args:
            col_node: SQLGlot Column node.
            alias_map: Mapping of table aliases to canonical table names.

        Returns:
            Canonical table name string if resolvable, None otherwise.
        """
        t_alias = col_node.table.lower() if col_node.table else None
        if t_alias:
            return alias_map.get(t_alias, t_alias)
        if self.schema:
            c_name = col_node.name.lower()
            matching_tables = [
                tbl_name
                for tbl_name in set(alias_map.values())
                if self.schema.has_column(tbl_name, c_name)
            ]
            if len(matching_tables) == 1:
                return matching_tables[0]
        return None

    def _resolve_col_string(
        self, col_node: exp.Column, alias_map: Dict[str, str]
    ) -> str:
        """Resolves an AST Column node to a canonical 'table.column' string.

        Args:
            col_node: SQLGlot Column node.
            alias_map: Mapping of table aliases to canonical table names.

        Returns:
            Canonical 'table.column' string.
        """
        c_name = col_node.name.lower()
        resolved_table = self._resolve_col_table(col_node, alias_map)
        if resolved_table:
            return f"{resolved_table}.{c_name}"
        return c_name

    def _parse_eq(
        self, node: exp.EQ, alias_map: Dict[str, str]
    ) -> Optional[Dict[str, Any]]:
        """Parses an equality predicate node into a normalized condition dictionary.

        Args:
            node: SQLGlot exp.EQ expression node.
            alias_map: Mapping of table aliases to canonical table names.

        Returns:
            Dictionary with condition type, column, and value, or None if not an equality literal.
        """
        left = node.this
        right = node.expression

        # Standard: Column = Literal
        if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
            col_str = self._resolve_col_string(left, alias_map)
            val_str = str(right.this).strip("'\"").lower()
            return {"type": "EQ", "column": col_str, "value": val_str}

        # Symmetric: Literal = Column
        if isinstance(right, exp.Column) and isinstance(left, exp.Literal):
            col_str = self._resolve_col_string(right, alias_map)
            val_str = str(left.this).strip("'\"").lower()
            return {"type": "EQ", "column": col_str, "value": val_str}

        # Date function: strftime('%Y', col) = '2024' or YEAR(col) = 2024
        if self._is_year_extraction_expr(left) and isinstance(right, exp.Literal):
            col_found = None
            for inner in left.walk():
                if isinstance(inner, exp.Column):
                    col_found = self._resolve_col_string(inner, alias_map)
                    break
            if col_found:
                val_str = str(right.this).strip("'\"").lower()
                return {
                    "type": "DATE_FUNC_EQ",
                    "column": col_found,
                    "value": val_str,
                    "raw_func": str(left),
                }

        return None

    def _is_year_extraction_expr(self, node: Union[exp.Expression, exp.Expr]) -> bool:
        """Checks whether an AST node extracts a 4-digit calendar year from a column."""
        if isinstance(node, exp.Year):
            return True
        if isinstance(node, exp.TimeToStr):
            fmt = node.args.get("format")
            return isinstance(fmt, exp.Literal) and str(fmt.this).strip("'\"") == "%Y"
        if isinstance(node, exp.Anonymous) and node.name.lower() == "strftime":
            args = node.expressions
            if args and isinstance(args[0], exp.Literal):
                return str(args[0].this).strip("'\"") == "%Y"
        return False

    def _parse_in(
        self, node: exp.In, alias_map: Dict[str, str]
    ) -> Optional[Dict[str, Any]]:
        """Parses an IN membership predicate node into a normalized condition dictionary.

        Args:
            node: SQLGlot exp.In expression node.
            alias_map: Mapping of table aliases to canonical table names.

        Returns:
            Dictionary with condition type, column, and values list, or None.
        """
        # Reject negated NOT IN expressions
        if node.args.get("not") or node.args.get("is_") is False:
            return None
        if not isinstance(node.this, exp.Column):
            return None
        col_str = self._resolve_col_string(node.this, alias_map)
        values = []
        for expr in node.expressions:
            if isinstance(expr, exp.Literal):
                values.append(str(expr.this).strip("'\"").lower())
        return {"type": "IN", "column": col_str, "values": values}

    def _parse_between(
        self, node: exp.Between, alias_map: Dict[str, str]
    ) -> Optional[Dict[str, Any]]:
        """Parses a BETWEEN range predicate node into a normalized condition dictionary.

        Args:
            node: SQLGlot exp.Between expression node.
            alias_map: Mapping of table aliases to canonical table names.

        Returns:
            Dictionary with condition type, column, low boundary, and high boundary, or None.
        """
        # Reject negated NOT BETWEEN expressions
        if node.args.get("not") or node.args.get("is_") is False:
            return None
        if not isinstance(node.this, exp.Column):
            return None
        col_str = self._resolve_col_string(node.this, alias_map)
        low_node = node.args.get("low")
        high_node = node.args.get("high")
        low_val = str(low_node if low_node is not None else "").strip("'\"")
        high_val = str(high_node if high_node is not None else "").strip("'\"")
        result: Dict[str, Any] = {
            "type": "BETWEEN",
            "column": col_str,
            "low": low_val,
            "high": high_val,
        }
        low_rel_days = self._extract_relative_now_offset_days(low_node)
        if low_rel_days is not None:
            result["low_relative_days"] = low_rel_days
        return result

    def _extract_relative_now_offset_days(
        self, node: Optional[exp.Expression]
    ) -> Optional[int]:
        """Extracts positive offset days N from SQLite date('now', '-N days') or datetime('now', '-N days')."""
        if node is None:
            return None

        base: Optional[exp.Expression] = None
        modifier: Optional[exp.Expression] = None

        if isinstance(node, exp.Date):
            if node.expressions:
                return None
            base = node.this
            modifier = node.args.get("zone")
        elif isinstance(node, exp.Anonymous) and node.name.lower() in ("date", "datetime"):
            if len(node.expressions) != 2:
                return None
            base, modifier = node.expressions[0], node.expressions[1]
        else:
            return None

        if not isinstance(base, exp.Literal) or str(base.this).strip("'\"").lower() != "now":
            return None
        if not isinstance(modifier, exp.Literal):
            return None

        mod_str = str(modifier.this).strip("'\"").lower()
        match = re.fullmatch(r"-\s*(\d+)\s+days?", mod_str)
        if not match:
            return None
        return int(match.group(1))

    def _parse_comparison(
        self, node: exp.Expression, alias_map: Dict[str, str]
    ) -> Optional[Dict[str, Any]]:
        """Parses a binary comparison predicate node (GTE, GT, LTE, LT).

        Supports both static date literals and SQLite relative expressions
        (date('now', '-N days'), datetime('now', '-N days')), including reversed
        operands such as Literal <= Column.

        Args:
            node: SQLGlot comparison node.
            alias_map: Mapping of table aliases to canonical table names.

        Returns:
            Dictionary with operator name, column, and boundary value or relative_days, or None.
        """
        left = node.this
        right = getattr(node, "expression", None)
        if isinstance(left, exp.Column):
            op_name = type(node).__name__
            col_str = self._resolve_col_string(left, alias_map)
            if isinstance(right, exp.Literal):
                val_str = str(right.this).strip("'\"")
                return {"type": op_name, "column": col_str, "value": val_str}
            rel_days = self._extract_relative_now_offset_days(right)
            if rel_days is not None:
                return {"type": op_name, "column": col_str, "relative_days": rel_days}
        if isinstance(right, exp.Column):
            flip_map = {"GTE": "LTE", "LTE": "GTE", "GT": "LT", "LT": "GT"}
            op_name = flip_map.get(type(node).__name__)
            if op_name:
                col_str = self._resolve_col_string(right, alias_map)
                if isinstance(left, exp.Literal):
                    val_str = str(left.this).strip("'\"")
                    return {"type": op_name, "column": col_str, "value": val_str}
                rel_days = self._extract_relative_now_offset_days(left)
                if rel_days is not None:
                    return {"type": op_name, "column": col_str, "relative_days": rel_days}
        return None

    def _iter_top_level_and_conjuncts(
        self, expr: Optional[exp.Expression]
    ) -> Iterable[exp.Expression]:
        """Yields top-level AND conjuncts from a boolean expression without entering OR, NOT, or subqueries."""
        if expr is None:
            return
        if isinstance(expr, exp.And):
            yield from self._iter_top_level_and_conjuncts(expr.this)
            yield from self._iter_top_level_and_conjuncts(expr.expression)
        elif isinstance(expr, exp.Paren):
            yield from self._iter_top_level_and_conjuncts(expr.this)
        else:
            yield expr

    def _build_scope_alias_map(self, scope: Scope) -> Dict[str, str]:
        """Maps aliases and table names for base exp.Table sources directly read in a scope."""
        scope_alias_map: Dict[str, str] = {}
        for alias, source in scope.sources.items():
            if isinstance(source, exp.Table):
                t_name = source.name.lower()
                scope_alias_map[alias.lower()] = t_name
                scope_alias_map[t_name] = t_name
        return scope_alias_map

    def _find_scopes_reading_table(
        self, root_scope: Optional[Scope], target_table: Optional[str]
    ) -> List[Tuple[Scope, Dict[str, str]]]:
        """Finds all query scopes (root, CTEs, UNION branches, subqueries) directly reading target_table."""
        if root_scope is None or not target_table:
            return []
        target_lower = target_table.lower()
        matched: List[Tuple[Scope, Dict[str, str]]] = []
        for scope in root_scope.traverse():
            if any(
                isinstance(src, exp.Table) and src.name.lower() == target_lower
                for src in scope.sources.values()
            ):
                matched.append((scope, self._build_scope_alias_map(scope)))
        return matched

    def _extract_scope_where_conditions(
        self, scope: Scope, scope_alias_map: Dict[str, str]
    ) -> List[Dict[str, Any]]:
        """Extracts normalized top-level AND predicates from a scope's direct WHERE clause."""
        where_node = scope.expression.args.get("where")
        if where_node is None:
            return []

        conditions: List[Dict[str, Any]] = []
        for node in self._iter_top_level_and_conjuncts(where_node.this):
            if isinstance(node, exp.EQ):
                cond = self._parse_eq(node, scope_alias_map)
            elif isinstance(node, exp.In):
                cond = self._parse_in(node, scope_alias_map)
            elif isinstance(node, exp.Between):
                cond = self._parse_between(node, scope_alias_map)
            elif isinstance(node, (exp.GTE, exp.GT, exp.LTE, exp.LT)):
                cond = self._parse_comparison(node, scope_alias_map)
            else:
                cond = None
            if cond:
                conditions.append(cond)
        return conditions

    def _cond_matches_column(
        self, cond: Dict[str, Any], canonical_target_col: str
    ) -> bool:
        """Matches exact canonical table.column or unqualified column name."""
        cond_col = self._canonical_col_name(cond.get("column", ""))
        target_col_name = canonical_target_col.split(".")[-1]
        return cond_col == canonical_target_col or (
            "." not in cond_col and cond_col == target_col_name
        )

    def _resolve_fiscal_year_patterns(
        self,
        rf: RequiredFilter,
        rules: Optional[List[ConceptDefinition]],
    ) -> Tuple[str, str]:
        """Resolves start_pattern and end_pattern from the filter or a fiscal_year policy rule."""
        if rf.start_pattern and rf.end_pattern:
            return rf.start_pattern, rf.end_pattern
        if rules:
            for rule in rules:
                for rule_rf in rule.required_filters:
                    if (
                        rule_rf.type == "fiscal_year_range"
                        and rule_rf.start_pattern
                        and rule_rf.end_pattern
                        and self._canonical_col_name(rule_rf.column)
                        == self._canonical_col_name(rf.column)
                    ):
                        return rule_rf.start_pattern, rule_rf.end_pattern
        return "{year}-01-01", "{year}-12-31"

    def _compute_fiscal_year_bounds(
        self, year: int, start_pattern: str, end_pattern: str
    ) -> Tuple[str, str, str, bool]:
        """Computes (start_date, end_date, exclusive_next_day, is_calendar_year) for a fiscal year."""
        start_str = start_pattern.format(year=year, next_year=year + 1)
        end_str = end_pattern.format(year=year, next_year=year + 1)
        end_dt = date.fromisoformat(end_str)
        next_day_str = (end_dt + timedelta(days=1)).isoformat()
        is_calendar = start_str == f"{year:04d}-01-01" and end_str == f"{year:04d}-12-31"
        return start_str, end_str, next_day_str, is_calendar

    def _scope_satisfies_equality(
        self,
        scope_conditions: List[Dict[str, Any]],
        canonical_target_col: str,
        expected_val: str,
    ) -> bool:
        """Checks whether a scope's direct WHERE AND conditions enforce col = expected_val."""
        for cond in scope_conditions:
            if not self._cond_matches_column(cond, canonical_target_col):
                continue
            if cond["type"] == "EQ" and cond.get("value") == expected_val:
                return True
            if cond["type"] == "IN" and set(cond.get("values", [])) == {expected_val}:
                return True
        return False

    def _scope_satisfies_fiscal_year(
        self,
        scope_conditions: List[Dict[str, Any]],
        canonical_target_col: str,
        target_year: Optional[int],
        start_pattern: str,
        end_pattern: str,
    ) -> bool:
        """Checks whether a scope's direct WHERE AND conditions enforce exact fiscal year bounds."""
        matching = [
            c
            for c in scope_conditions
            if self._cond_matches_column(c, canonical_target_col)
        ]
        if not matching:
            return False

        # Candidate years to validate against (exact target_year if given, else inferred from literals)
        candidate_years: List[int] = []
        if target_year is not None:
            candidate_years.append(int(target_year))
        else:
            for cond in matching:
                for key in ("low", "value"):
                    raw = str(cond.get(key, ""))
                    m = re.match(r"^(\d{4})(?:-\d{2}-\d{2})?$", raw)
                    if m:
                        y = int(m.group(1))
                        if y not in candidate_years:
                            candidate_years.append(y)

        for y in candidate_years:
            try:
                start_str, end_str, next_day_str, is_calendar = (
                    self._compute_fiscal_year_bounds(y, start_pattern, end_pattern)
                )
            except ValueError:
                continue

            # 1. BETWEEN 'YYYY-01-01' AND 'YYYY-12-31'
            for cond in matching:
                if (
                    cond["type"] == "BETWEEN"
                    and str(cond.get("low")) == start_str
                    and str(cond.get("high")) == end_str
                ):
                    return True

            # 2. >= 'YYYY-01-01' AND (<= 'YYYY-12-31' OR < 'YYYY+1-01-01')
            has_lower = any(
                cond["type"] == "GTE" and str(cond.get("value")) == start_str
                for cond in matching
            )
            has_upper = any(
                (cond["type"] == "LTE" and str(cond.get("value")) == end_str)
                or (cond["type"] == "LT" and str(cond.get("value")) == next_day_str)
                for cond in matching
            )
            if has_lower and has_upper:
                return True

            # 3. Calendar-year extraction: strftime('%Y', col) = 'YYYY'
            if is_calendar and any(
                cond["type"] == "DATE_FUNC_EQ" and str(cond.get("value")) == str(y)
                for cond in matching
            ):
                return True

        return False

    def _expr_extracts_target_year(
        self,
        expr: Optional[Union[exp.Expression, exp.Expr]],
        scope_alias_map: Dict[str, str],
        canonical_target_col: str,
    ) -> bool:
        """Returns True if expr extracts the 4-digit calendar year from canonical_target_col."""
        if expr is None:
            return False
        for node in expr.walk():
            if self._is_year_extraction_expr(node):
                for inner in node.walk():
                    if isinstance(inner, exp.Column):
                        resolved = self._resolve_col_string(inner, scope_alias_map)
                        if self._cond_matches_column({"column": resolved}, canonical_target_col):
                            return True
        return False

    def _scope_groups_by_fiscal_year(
        self,
        scope: Scope,
        scope_alias_map: Dict[str, str],
        canonical_target_col: str,
    ) -> bool:
        """Returns True if scope groups or window-partitions by the year of canonical_target_col."""
        expr = scope.expression
        if not isinstance(expr, exp.Select):
            return False

        year_aliases: Set[str] = set()
        for proj in expr.expressions:
            if isinstance(proj, exp.Alias) and proj.alias:
                if self._expr_extracts_target_year(proj.this, scope_alias_map, canonical_target_col):
                    year_aliases.add(proj.alias.lower())

        def _matches_year_grouping(node: Optional[Union[exp.Expression, exp.Expr]]) -> bool:
            if node is None:
                return False
            if self._expr_extracts_target_year(node, scope_alias_map, canonical_target_col):
                return True
            if isinstance(node, exp.Column) and not node.table and node.name.lower() in year_aliases:
                return True
            return False

        group_node = expr.args.get("group")
        if isinstance(group_node, exp.Group):
            if any(_matches_year_grouping(g) for g in group_node.expressions):
                return True

        for win in expr.find_all(exp.Window):
            if win.find_ancestor(exp.Select) is not expr:
                continue
            for part_expr in win.args.get("partition_by") or []:
                if _matches_year_grouping(part_expr):
                    return True

        return False

    def _resolve_reference_date(self, context: Dict[str, Any]) -> Optional[date]:
        """Resolves reference_date from context (date, datetime, or ISO YYYY-MM-DD), defaulting to today."""
        raw = context.get("reference_date")
        if raw is None:
            return date.today()
        if isinstance(raw, datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        if isinstance(raw, str):
            try:
                return date.fromisoformat(raw.strip())
            except ValueError:
                return None
        return None

    def _scope_satisfies_relative_date(
        self,
        scope_conditions: List[Dict[str, Any]],
        canonical_target_col: str,
        window_days: int = 90,
        reference_date: Optional[date] = None,
    ) -> bool:
        """Checks whether a scope's direct WHERE AND conditions enforce a trailing window_days bound."""
        ref_date = reference_date or date.today()
        cutoff_date = ref_date - timedelta(days=window_days)
        min_gt_date = cutoff_date - timedelta(days=1)

        for cond in scope_conditions:
            if not self._cond_matches_column(cond, canonical_target_col):
                continue

            cond_type = cond["type"]
            if cond_type not in ("BETWEEN", "GTE", "GT"):
                continue

            rel_days = (
                cond.get("low_relative_days")
                if cond_type == "BETWEEN"
                else cond.get("relative_days")
            )
            if rel_days is not None:
                if 0 < rel_days <= window_days:
                    return True
                continue

            raw_bound = cond.get("low") if cond_type == "BETWEEN" else cond.get("value")
            if raw_bound is None:
                continue
            try:
                lower_bound = date.fromisoformat(str(raw_bound))
            except ValueError:
                continue

            if cond_type in ("GTE", "BETWEEN"):
                if cutoff_date <= lower_bound <= ref_date:
                    return True
            elif cond_type == "GT":
                if min_gt_date <= lower_bound < ref_date:
                    return True

        return False

    def _check_required_filter(
        self,
        rf: RequiredFilter,
        context: Dict[str, Any],
        concept: ConceptDefinition,
        root_scope: Optional[Scope] = None,
        rules: Optional[List[ConceptDefinition]] = None,
    ) -> Optional[RuleViolation]:
        """Validates that a required filter predicate is satisfied in every scope reading the target table.

        Args:
            rf: RequiredFilter constraint specification from OKF definition.
            context: Context parameters such as fiscal_year and reference_date.
            concept: ConceptDefinition declaring the requirement.
            root_scope: Optional SQLGlot Scope tree built from the parsed AST.
            rules: Optional list of all evaluated ConceptDefinition objects.

        Returns:
            RuleViolation if the filter is absent or unsatisfied in any scope; None if compliant.
        """
        canonical_target_col = self._canonical_col_name(rf.column)
        target_table = (
            canonical_target_col.split(".")[0] if "." in canonical_target_col else None
        )
        matching_scopes = self._find_scopes_reading_table(root_scope, target_table)

        # 1. Exact value equality or single IN equivalence
        if rf.operator == "=" and rf.value is not None:
            expected_val = str(rf.value).lower()
            if not matching_scopes:
                found = False
            else:
                found = all(
                    self._scope_satisfies_equality(
                        self._extract_scope_where_conditions(scope, s_alias),
                        canonical_target_col,
                        expected_val,
                    )
                    for scope, s_alias in matching_scopes
                )

            if not found:
                return RuleViolation(
                    rule_id=concept.id,
                    rule_version=concept.version,
                    violation_type="MISSING_FILTER",
                    message=f"Missing required filter: {canonical_target_col} = '{rf.value}'.",
                )

        # 2. Fiscal Year Range
        elif rf.type == "fiscal_year_range":
            is_multi_year = bool(context.get("multi_year"))
            raw_year = None if is_multi_year else (context.get("fiscal_year") or context.get("year"))
            target_year = int(raw_year) if raw_year is not None else None
            fiscal_years = context.get("fiscal_years")
            start_pattern, end_pattern = self._resolve_fiscal_year_patterns(rf, rules)

            if not matching_scopes:
                has_date_filter = False
            else:
                def _scope_satisfies_fiscal_or_multi_year(scope: Scope, s_alias: Dict[str, str]) -> bool:
                    conds = self._extract_scope_where_conditions(scope, s_alias)
                    if self._scope_satisfies_fiscal_year(
                        conds, canonical_target_col, target_year, start_pattern, end_pattern
                    ):
                        return True
                    if target_year is None and self._scope_groups_by_fiscal_year(
                        scope, s_alias, canonical_target_col
                    ):
                        return True
                    if is_multi_year and isinstance(fiscal_years, (list, tuple)) and len(fiscal_years) >= 2:
                        years_sorted = sorted(int(y) for y in fiscal_years)
                        s_str, _, _, _ = self._compute_fiscal_year_bounds(
                            years_sorted[0], start_pattern, end_pattern
                        )
                        _, e_str, next_day, _ = self._compute_fiscal_year_bounds(
                            years_sorted[-1], start_pattern, end_pattern
                        )
                        matching_conds = [
                            c for c in conds if self._cond_matches_column(c, canonical_target_col)
                        ]
                        if any(
                            c["type"] == "BETWEEN" and str(c.get("low")) == s_str and str(c.get("high")) == e_str
                            for c in matching_conds
                        ):
                            return True
                        has_lo = any(
                            c["type"] == "GTE" and str(c.get("value")) == s_str for c in matching_conds
                        )
                        has_hi = any(
                            (c["type"] == "LTE" and str(c.get("value")) == e_str)
                            or (c["type"] == "LT" and str(c.get("value")) == next_day)
                            for c in matching_conds
                        )
                        if has_lo and has_hi:
                            return True
                    return False

                has_date_filter = all(
                    _scope_satisfies_fiscal_or_multi_year(scope, s_alias)
                    for scope, s_alias in matching_scopes
                )

            if not has_date_filter:
                year_info = f" for fiscal year {target_year}" if target_year else ""
                return RuleViolation(
                    rule_id=concept.id,
                    rule_version=concept.version,
                    violation_type="MISSING_DATE_BOUNDS",
                    message=f"Missing required fiscal year date boundary filter on {canonical_target_col}{year_info}.",
                )

        # 3. Relative date range (e.g. trailing 90 days for active customer)
        elif rf.type == "relative_date_range":
            window_days = rf.window_days or 90
            reference_date = self._resolve_reference_date(context)
            if not matching_scopes or reference_date is None:
                has_window_filter = False
            else:
                has_window_filter = all(
                    self._scope_satisfies_relative_date(
                        self._extract_scope_where_conditions(scope, s_alias),
                        canonical_target_col,
                        window_days=window_days,
                        reference_date=reference_date,
                    )
                    for scope, s_alias in matching_scopes
                )

            if not has_window_filter:
                return RuleViolation(
                    rule_id=concept.id,
                    rule_version=concept.version,
                    violation_type="MISSING_DATE_BOUNDS",
                    message=f"Missing required trailing date filter on {canonical_target_col} (expected {window_days}-day activity window).",
                )

        return None

    def _check_required_join(
        self,
        rj: RequiredJoin,
        ast: Union[exp.Expression, exp.Expr],
        alias_map: Dict[str, str],
        concept: ConceptDefinition,
    ) -> Optional[RuleViolation]:
        """Validates that a required join relationship between two tables is satisfied in the AST.

        Args:
            rj: RequiredJoin constraint specification from OKF definition.
            ast: Parsed SQLGlot query AST.
            alias_map: Mapping of table aliases to canonical table names.
            concept: ConceptDefinition declaring the requirement.

        Returns:
            RuleViolation if both tables are referenced but unjoined; None if compliant.
        """
        tables_in_query = set(alias_map.values())
        req_from = rj.from_table.lower()
        req_to = rj.to_table.lower()

        # If both tables are present in the query, verify they are properly joined
        if req_from in tables_in_query and req_to in tables_in_query:
            has_join_condition = False
            for join_node in ast.find_all(exp.Join):
                if join_node.args.get("on"):
                    on_sql = str(join_node.args["on"]).lower()
                    if any(
                        alias in on_sql
                        for alias, t in alias_map.items()
                        if t in (req_from, req_to)
                    ):
                        has_join_condition = True
                        break

            if not has_join_condition:
                for where_node in ast.find_all(exp.Where):
                    for eq_node in where_node.find_all(exp.EQ):
                        if self._is_guarded_by_or_or_not(eq_node):
                            continue
                        left = eq_node.this
                        right = eq_node.expression
                        if isinstance(left, exp.Column) and isinstance(right, exp.Column):
                            t_left = self._resolve_col_table(left, alias_map)
                            t_right = self._resolve_col_table(right, alias_map)
                            if (t_left == req_from and t_right == req_to) or (
                                t_left == req_to and t_right == req_from
                            ):
                                has_join_condition = True
                                break
                    if has_join_condition:
                        break

            if not has_join_condition:
                return RuleViolation(
                    rule_id=concept.id,
                    rule_version=concept.version,
                    violation_type="MISSING_JOIN",
                    message=f"Missing required join condition between '{req_from}' and '{req_to}'. Relationship defined as: {rj.on}",
                )

        return None
