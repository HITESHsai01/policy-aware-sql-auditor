"""
SQL Guardrails Module for Policy-Aware SQL Auditor.

Provides deterministic, AST-level safety and schema verification using SQLGlot.
Enforces strict fail-closed security properties:
1. Exactly one SQL statement per submission (blocks semicolon injection / stacked queries).
2. Read-only / SELECT-only queries (blocks DDL, DML, PRAGMA, admin commands, and mutating CTEs).
3. Strict schema allowlisting (all referenced tables and columns must exist in live DatabaseSchema).
4. Disallowed system / high-risk functions (e.g., load_extension, eval, writefile).
5. Strict fail-closed semantics for unparseable or ambiguous SQL syntax.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple, Union
import sqlglot
from sqlglot import errors, exp
from sqlglot.optimizer.scope import Scope, ScopeType, build_scope

from sql_auditor.schema_inspector import DatabaseSchema

# Disallowed SQLite / system functions that could permit code execution, file I/O, or sandbox escape
DISALLOWED_FUNCTIONS: Set[str] = {
    "load_extension",
    "writefile",
    "readfile",
    "edit",
    "fts3_tokenizer",
    "eval",
}

# AST expression types that represent mutations, DDL schema alterations, or administrative commands
MUTATING_OR_ADMIN_NODES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.Command,
    exp.Pragma,
    exp.TruncateTable,
)


@dataclass
class GuardrailResult:
    """Outcome of static AST security and schema allowlist inspection.

    Attributes:
        is_valid: True if candidate query passed all guardrail checks; False if rejected.
        error_message: Detailed failure explanation if rejected.
        tables: Set of canonical table names referenced by the query.
        columns: Set of canonical column names referenced by the query.
        ast: Parsed SQLGlot AST Expression node.
    """

    is_valid: bool
    error_message: Optional[str] = None
    tables: Set[str] = field(default_factory=set)
    columns: Set[str] = field(default_factory=set)
    ast: Optional[Union[exp.Expression, exp.Expr]] = None


def _collect_select_aliases(expr: Union[exp.Expression, exp.Expr]) -> Set[str]:
    """Collects projection aliases (e.g. `SUM(x) AS total`) defined in a Select or Union branch."""
    aliases: Set[str] = set()
    if isinstance(expr, exp.Select):
        for proj in expr.expressions:
            if isinstance(proj, exp.Alias) and proj.alias:
                aliases.add(proj.alias.lower())
    elif isinstance(expr, exp.Union):
        if expr.left is not None:
            aliases.update(_collect_select_aliases(expr.left))
        if expr.right is not None:
            aliases.update(_collect_select_aliases(expr.right))
    return aliases


def _collect_cte_column_aliases(ast: Union[exp.Expression, exp.Expr]) -> Dict[str, Set[str]]:
    """Maps lowercased CTE names to any explicit column aliases declared on CTE headers."""
    aliases_by_cte: Dict[str, Set[str]] = {}
    for cte in ast.find_all(exp.CTE):
        cte_name = cte.alias_or_name.lower() if cte.alias_or_name else ""
        alias_node = cte.args.get("alias")
        if cte_name and isinstance(alias_node, exp.TableAlias):
            cols = {col.name.lower() for col in alias_node.columns if col.name}
            if cols:
                aliases_by_cte[cte_name] = cols
    return aliases_by_cte


def _get_scope_projected_columns(
    src_scope: Scope,
    cte_col_aliases: Dict[str, Set[str]],
    src_name: Optional[str] = None,
) -> Tuple[Set[str], bool]:
    """Returns (projected_column_names, has_wildcard) for a CTE or subquery Scope."""
    cols: Set[str] = set()
    has_wildcard = False

    if src_name and src_name.lower() in cte_col_aliases:
        cols.update(cte_col_aliases[src_name.lower()])

    expr = src_scope.expression
    while isinstance(expr, exp.Union):
        expr = expr.left

    if isinstance(expr, exp.Select):
        for proj in expr.expressions:
            if isinstance(proj, exp.Star):
                has_wildcard = True
            elif isinstance(proj, exp.Column):
                if isinstance(proj.this, exp.Star) or proj.name == "*":
                    has_wildcard = True
                elif proj.name:
                    cols.add(proj.name.lower())
            elif isinstance(proj, exp.Alias) and proj.alias:
                cols.add(proj.alias.lower())

    return cols, has_wildcard


def _is_in_alias_clause(col_node: exp.Column, stop_expr: Union[exp.Expression, exp.Expr]) -> bool:
    """Returns True if col_node appears inside query-level ORDER BY, GROUP BY, or HAVING (not OVER)."""
    curr = col_node.parent
    while curr is not None:
        if isinstance(curr, exp.Window):
            return False
        if isinstance(curr, (exp.Order, exp.Group, exp.Having)):
            return True
        if curr is stop_expr:
            break
        curr = curr.parent
    return False


def _validate_qualified_column(
    col_node: exp.Column,
    col_name: str,
    scope: Scope,
    cte_names: Set[str],
    cte_col_aliases: Dict[str, Set[str]],
    schema: DatabaseSchema,
    tables_found: Set[str],
    columns_found: Set[str],
    ast: Union[exp.Expression, exp.Expr],
) -> Optional[GuardrailResult]:
    """Validates a table/alias-qualified column against active scope qualifiers."""
    col_table = col_node.table.lower()
    curr: Optional[Scope] = scope

    while curr is not None:
        curr_qualifiers: Dict[str, Tuple[Optional[str], Optional[Scope]]] = {}
        curr_aliased_map: Dict[str, str] = {}

        for src_name, src_node in curr.sources.items():
            q_lower = src_name.lower()
            if isinstance(src_node, exp.Table):
                real_tbl = src_node.name.lower()
                is_cte = real_tbl in cte_names
                curr_qualifiers[q_lower] = (None if is_cte else real_tbl, None)
                if not is_cte and src_node.alias and src_node.alias.lower() != real_tbl:
                    curr_aliased_map[real_tbl] = src_node.alias
            elif isinstance(src_node, Scope):
                curr_qualifiers[q_lower] = (None, src_node)
            else:
                curr_qualifiers[q_lower] = (None, None)

        if col_table in curr_qualifiers:
            real_tbl, src_scope = curr_qualifiers[col_table]
            if src_scope is not None:
                if col_name == "*":
                    return None
                src_name = src_scope.expression.alias_or_name if hasattr(src_scope.expression, "alias_or_name") else col_table
                proj_cols, has_wildcard = _get_scope_projected_columns(
                    src_scope, cte_col_aliases, src_name or col_table
                )
                if not has_wildcard and proj_cols and col_name not in proj_cols:
                    return GuardrailResult(
                        is_valid=False,
                        error_message=f"Unknown column '{col_name}' does not exist in CTE or subquery '{col_table}'.",
                        tables=tables_found,
                        columns=columns_found,
                        ast=ast,
                    )
                return None
            if real_tbl is None:
                return None
            if col_name != "*" and not schema.has_column(real_tbl, col_name):
                return GuardrailResult(
                    is_valid=False,
                    error_message=f"Unknown column '{col_name}' does not exist in table '{real_tbl}'.",
                    tables=tables_found,
                    columns=columns_found,
                    ast=ast,
                )
            return None

        if col_table in curr_aliased_map:
            actual_alias = curr_aliased_map[col_table]
            target_col = "*" if col_name == "*" else col_node.name
            return GuardrailResult(
                is_valid=False,
                error_message=(
                    f"Unknown column qualifier '{col_node.table}' — table '{col_table}' "
                    f"is aliased as '{actual_alias}'; use '{actual_alias}.{target_col}' instead."
                ),
                tables=tables_found,
                columns=columns_found,
                ast=ast,
            )

        if curr.scope_type != ScopeType.SUBQUERY:
            break
        curr = curr.parent

    return GuardrailResult(
        is_valid=False,
        error_message=f"Column '{col_name}' references unknown table or alias '{col_table}'.",
        tables=tables_found,
        columns=columns_found,
        ast=ast,
    )


def _collect_scope_derived_columns(
    scope: Scope,
    cte_names: Set[str],
    cte_col_aliases: Dict[str, Set[str]],
) -> Tuple[Set[str], bool]:
    """Collects projected columns from CTE/subquery sources visible in scope and correlated parents."""
    derived_cols: Set[str] = set()
    has_untyped_or_wildcard = False
    curr: Optional[Scope] = scope
    while curr is not None:
        for src_name, src_node in curr.sources.items():
            if src_node is scope:
                continue
            if isinstance(src_node, Scope):
                proj_cols, has_wildcard = _get_scope_projected_columns(
                    src_node, cte_col_aliases, src_name
                )
                derived_cols.update(proj_cols)
                if has_wildcard or not proj_cols:
                    has_untyped_or_wildcard = True
            elif isinstance(src_node, exp.Table) and src_node.name.lower() in cte_names:
                has_untyped_or_wildcard = True
            elif not isinstance(src_node, exp.Table):
                has_untyped_or_wildcard = True
        if curr.scope_type != ScopeType.SUBQUERY:
            break
        curr = curr.parent
    return derived_cols, has_untyped_or_wildcard


def _scope_physical_tables(scope: Scope, cte_names: Set[str]) -> Set[str]:
    """Collects physical base tables visible in scope and its correlated enclosing scopes."""
    visible: Set[str] = set()
    curr: Optional[Scope] = scope
    while curr is not None:
        for src_node in curr.sources.values():
            if isinstance(src_node, exp.Table):
                real_tbl = src_node.name.lower()
                if real_tbl not in cte_names:
                    visible.add(real_tbl)
        if curr.scope_type != ScopeType.SUBQUERY:
            break
        curr = curr.parent
    return visible


def validate_sql(
    sql: str,
    schema: Optional[DatabaseSchema] = None,
    dialect: str = "sqlite",
) -> GuardrailResult:
    """Validates candidate SQL against deterministic safety guardrails and schema allowlists.

    Args:
        sql: Candidate SQL query string to evaluate.
        schema: Optional DatabaseSchema catalog for allowlist checks.
        dialect: SQLGlot dialect name (defaults to 'sqlite').

    Returns:
        GuardrailResult indicating validity, error details, and extracted identifiers.
    """
    cleaned_sql = sql.strip()
    if not cleaned_sql:
        return GuardrailResult(is_valid=False, error_message="Empty SQL statement.")

    # 1. Single Statement Check (Reject multiple semicolons or stacked queries)
    # Trailing semicolon is permitted, but internal semicolons or multiple statements are rejected
    stripped_trailing = cleaned_sql.rstrip(";")
    if ";" in stripped_trailing:
        return GuardrailResult(
            is_valid=False,
            error_message="Multiple SQL statements detected; only single statements are permitted.",
        )

    # Parse with SQLGlot
    try:
        statements = sqlglot.parse(cleaned_sql, read=dialect)
    except errors.ParseError as pe:
        return GuardrailResult(
            is_valid=False,
            error_message=f"SQL syntax parse error: {str(pe)}",
        )
    except Exception as e:
        return GuardrailResult(
            is_valid=False,
            error_message=f"Failed to parse SQL: {str(e)}",
        )

    if not statements or len(statements) != 1 or statements[0] is None:
        return GuardrailResult(
            is_valid=False,
            error_message="Exactly one SQL statement is required.",
        )

    ast = statements[0]

    # 2. SELECT-only & Read-only enforcement
    # The root statement must be a Select or Union
    if not isinstance(ast, (exp.Select, exp.Union)):
        return GuardrailResult(
            is_valid=False,
            error_message=f"Disallowed statement type: {type(ast).__name__}. Only SELECT queries are permitted.",
            ast=ast,
        )

    # Traverse AST to ensure no nested DML, DDL, or admin nodes anywhere (including inside CTEs or subqueries)
    for node in ast.walk():
        if isinstance(node, MUTATING_OR_ADMIN_NODES):
            return GuardrailResult(
                is_valid=False,
                error_message=f"Disallowed mutating or administrative operation: {type(node).__name__}.",
                ast=ast,
            )

        # 4. Disallowed System Functions
        if isinstance(node, exp.Anonymous):
            func_name = node.name.lower()
            if func_name in DISALLOWED_FUNCTIONS:
                return GuardrailResult(
                    is_valid=False,
                    error_message=f"Disallowed function call detected: {func_name}()",
                    ast=ast,
                )
        elif isinstance(node, exp.Func):
            func_name = node.sql_name().lower()
            if func_name in DISALLOWED_FUNCTIONS:
                return GuardrailResult(
                    is_valid=False,
                    error_message=f"Disallowed function call detected: {func_name}()",
                    ast=ast,
                )

    # Collect CTE names defined in query to allow CTE references
    cte_names = {
        cte.alias_or_name.lower()
        for cte in ast.find_all(exp.CTE)
        if cte.alias_or_name
    }

    # 3. Schema Allowlist Check
    tables_found: Set[str] = set()
    table_alias_map: Dict[str, str] = {}  # alias -> real_table_name

    for tbl_node in ast.find_all(exp.Table):
        tbl_name = tbl_node.name.lower()
        alias = tbl_node.alias.lower() if tbl_node.alias else tbl_name

        # Skip CTE names
        if tbl_name in cte_names:
            table_alias_map[alias] = tbl_name
            continue

        tables_found.add(tbl_name)
        table_alias_map[alias] = tbl_name

        if schema is not None:
            if not schema.has_table(tbl_name):
                return GuardrailResult(
                    is_valid=False,
                    error_message=f"Unknown table '{tbl_name}' is not in the schema allowlist.",
                    tables=tables_found,
                    ast=ast,
                )

    columns_found: Set[str] = set()

    # Verify column references against schema using scope-aware resolution
    if schema is not None:
        cte_col_aliases = _collect_cte_column_aliases(ast)
        try:
            root_scope = build_scope(ast)
        except Exception:
            root_scope = None

        if root_scope is not None:
            for scope in root_scope.traverse():
                scope_aliases = _collect_select_aliases(scope.expression)
                visible_tables = _scope_physical_tables(scope, cte_names)
                derived_cols, has_wildcard_derived = _collect_scope_derived_columns(
                    scope, cte_names, cte_col_aliases
                )

                # Validate qualified wildcards (e.g., `SELECT departments.* FROM departments AS T2`)
                if isinstance(scope.expression, exp.Select):
                    for proj in scope.expression.expressions:
                        if isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star) and proj.table:
                            err = _validate_qualified_column(
                                proj, "*", scope, cte_names, cte_col_aliases, schema, tables_found, columns_found, ast
                            )
                            if err is not None:
                                return err

                for col_node in scope.columns:
                    if isinstance(col_node.this, exp.Star) or col_node.name == "*":
                        continue

                    col_name = col_node.name.lower()
                    columns_found.add(col_name)

                    if col_node.table:
                        err = _validate_qualified_column(
                            col_node, col_name, scope, cte_names, cte_col_aliases, schema, tables_found, columns_found, ast
                        )
                        if err is not None:
                            return err
                    else:
                        if col_name in scope_aliases and _is_in_alias_clause(col_node, scope.expression):
                            continue
                        if col_name in derived_cols:
                            continue
                        if not any(schema.has_column(tbl_name, col_name) for tbl_name in visible_tables):
                            if not has_wildcard_derived:
                                return GuardrailResult(
                                    is_valid=False,
                                    error_message=f"Unknown column '{col_name}' not found in any referenced table: {sorted(tables_found)}.",
                                    tables=tables_found,
                                    columns=columns_found,
                                    ast=ast,
                                )
        else:
            flat_cte_cols = {c for cols in cte_col_aliases.values() for c in cols}
            select_aliases = {
                proj.alias.lower()
                for sel in ast.find_all(exp.Select)
                for proj in sel.expressions
                if isinstance(proj, exp.Alias) and proj.alias
            } | flat_cte_cols
            for col_node in ast.find_all(exp.Column):
                if isinstance(col_node.this, exp.Star) or col_node.name == "*":
                    continue
                col_name = col_node.name.lower()
                columns_found.add(col_name)
                col_table = col_node.table.lower() if col_node.table else None
                if col_table:
                    resolved_table = table_alias_map.get(col_table, col_table)
                    if resolved_table in cte_names:
                        continue
                    if not schema.has_table(resolved_table):
                        return GuardrailResult(
                            is_valid=False,
                            error_message=f"Column '{col_name}' references unknown table or alias '{col_table}'.",
                            tables=tables_found,
                            columns=columns_found,
                            ast=ast,
                        )
                    if not schema.has_column(resolved_table, col_name):
                        return GuardrailResult(
                            is_valid=False,
                            error_message=f"Unknown column '{col_name}' does not exist in table '{resolved_table}'.",
                            tables=tables_found,
                            columns=columns_found,
                            ast=ast,
                        )
                else:
                    if col_name in select_aliases and _is_in_alias_clause(col_node, ast):
                        continue
                    if not any(schema.has_column(tbl_name, col_name) for tbl_name in tables_found):
                        if not cte_names:
                            return GuardrailResult(
                                is_valid=False,
                                error_message=f"Unknown column '{col_name}' not found in any referenced table: {sorted(tables_found)}.",
                                tables=tables_found,
                                columns=columns_found,
                                ast=ast,
                            )

    return GuardrailResult(
        is_valid=True,
        tables=tables_found,
        columns=columns_found,
        ast=ast,
    )
