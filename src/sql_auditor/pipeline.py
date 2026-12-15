"""
Policy-Aware SQL Auditor End-to-End Pipeline.

Orchestrates the complete 7-stage evaluation flow:
1. Intent Classification & Ambiguity Detection (Router)
2. Lexical Concept & Rule Retrieval (BM25 Retriever)
3. Prompt Construction & Candidate SQL Generation (SQL Generator)
4. Deterministic AST Guardrail Verification (SQL Guardrails)
5. Semantic Business Rule Audit (Rule Auditor)
6. Controlled Revision Loop (re-prompting on Rule Audit failure)
7. Safe Read-Only SQLite Execution (Safe Executor)
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from sql_auditor.executor import ExecutionResult, SafeExecutor
from sql_auditor.knowledge_loader import ConceptDefinition, KnowledgeBundle
from sql_auditor.retrieval import BM25Retriever
from sql_auditor.router import IntentClassification, IntentRouter, IntentType
from sql_auditor.rule_auditor import AuditStatus, RuleAuditResult, RuleAuditor
from sql_auditor.schema_inspector import DatabaseSchema
from sql_auditor.sql_generator import SQLGenerator
from sql_auditor.sql_guardrails import GuardrailResult, validate_sql


@dataclass
class PipelineResult:
    """Comprehensive diagnostic container holding all outputs across pipeline stages.

    Attributes:
        question: Original natural-language question submitted by user.
        intent: Classified operational intent category.
        executed: True if query was verified and executed; False otherwise.
        final_sql: Candidate or approved SQL query text.
        execution_result: Result of executing the SQL query in SQLite.
        guardrail_result: Result of AST deterministic safety checks.
        rule_audit_result: Result of semantic business compliance audit.
        retrieved_rule_ids: List of OKF rule tags ('<id>@v<version>') applied.
        revisions_attempted: Number of self-correction cycles executed.
        clarification_prompt: Clarification message if query was ambiguous or unsupported.
        error_message: Error string if execution or verification failed.
        audit_trail: Step-by-step diagnostic telemetry list for debugging and auditing.
    """

    question: str
    intent: IntentType
    executed: bool
    final_sql: Optional[str] = None
    execution_result: Optional[ExecutionResult] = None
    guardrail_result: Optional[GuardrailResult] = None
    rule_audit_result: Optional[RuleAuditResult] = None
    retrieved_rule_ids: List[str] = field(default_factory=list)
    revisions_attempted: int = 0
    clarification_prompt: Optional[str] = None
    error_message: Optional[str] = None
    audit_trail: List[Dict[str, Any]] = field(default_factory=list)


def filter_applicable_rules(
    raw_rules: List[ConceptDefinition], question: str
) -> List[ConceptDefinition]:
    """Filters retrieved rules to those semantically relevant to the question's operational domain.

    Matches query keywords against concept tags, title tokens, and morphological synonyms
    so that new OKF definitions in the catalog activate dynamically without hardcoded IDs.

    Args:
        raw_rules: Candidate list of OKF concepts retrieved via lexical search.
        question: User query string.

    Returns:
        Filtered list of applicable ConceptDefinition objects.
    """
    q_lower = question.lower()
    applicable: List[ConceptDefinition] = []

    for r in raw_rules:
        if r.type not in ("metric", "policy"):
            applicable.append(r)
            continue

        if r.id == "metric.departmental_spend":
            if any(w in q_lower for w in ("spend", "spent", "spending", "expense", "expenses", "cost", "costs")):
                applicable.append(r)
            continue

        if r.id == "metric.active_customer":
            if any(w in q_lower for w in ("active", "activity", "recent buyer", "recent buyers")):
                applicable.append(r)
            continue

        if r.id in ("policy.fiscal_year", "policy.expense_reimbursement"):
            if any(w in q_lower for w in ("spend", "spent", "spending", "expense", "expenses", "reimbursement", "cost", "costs", "fiscal year")):
                applicable.append(r)
            continue

        # Extract semantic trigger terms from tags, title, and morphological synonyms
        domain_keywords = set()
        for tag in r.tags:
            clean_tag = tag.lower().replace("_", " ")
            domain_keywords.add(clean_tag)
            domain_keywords.update(clean_tag.split())
        for word in r.title.lower().split():
            if len(word) > 2:
                domain_keywords.add(word)

        if any(kw in q_lower for kw in domain_keywords):
            applicable.append(r)
        elif not domain_keywords:
            applicable.append(r)

    return applicable


_MULTI_YEAR_PHRASES = (
    "each fiscal year",
    "each year",
    "per fiscal year",
    "per year",
    "by fiscal year",
    "by year",
    "every fiscal year",
    "every year",
    "all fiscal years",
    "all years",
    "across all years",
    "across years",
    "year over year",
    "year-over-year",
    "yearly",
)

_RECOVERABLE_EXEC_PHRASES = (
    "misuse of aliased window function",
    "misuse of window function",
    "misuse of aggregate",
    "no such column",
    "no such table",
    "ambiguous column name",
    "syntax error",
    "unrecognized token",
    'near "',
)

_NON_RECOVERABLE_EXEC_PHRASES = (
    "readonly",
    "timed out",
    "not authorized",
    "authorization",
    "does not exist",
    "permission",
)


def _is_multi_year_question(question: str, detected_years: List[int]) -> bool:
    """Returns True when the user requests multi-year aggregation, comparison, or ranking."""
    if len(detected_years) >= 2:
        return True
    q_lower = question.lower()
    return any(phrase in q_lower for phrase in _MULTI_YEAR_PHRASES)


def _is_recoverable_execution_error(error_message: Optional[str]) -> bool:
    """Returns True for SQLite syntax/semantic execution errors safe to send back for revision."""
    if not error_message:
        return False
    err_lower = error_message.lower()
    if any(p in err_lower for p in _NON_RECOVERABLE_EXEC_PHRASES):
        return False
    return any(p in err_lower for p in _RECOVERABLE_EXEC_PHRASES)


def _build_execution_feedback(error_message: str, previous_sql: Optional[str] = None) -> str:
    """Builds targeted SQLite revision feedback from an execution error message."""
    sql_ctx = f"\nPrevious SQL:\n{previous_sql}" if previous_sql else ""
    if "window function" in error_message.lower():
        return (
            f"Your previous SQL failed in SQLite with: {error_message}\n"
            "SQLite does not allow window functions or their aliases in WHERE or HAVING clauses. "
            "Wrap the aggregated query with DENSE_RANK() inside a CTE (`WITH ranked AS (...)`) "
            "and filter `WHERE rnk <= N` in the outer SELECT. "
            "Keep your existing valid schema columns and expressions (such as `strftime('%Y', e.expense_date)` and `SUM(e.amount)` inside `OVER(...)`)."
            f"{sql_ctx}"
        )
    return (
        f"Your previous SQL failed in SQLite with: {error_message}\n"
        "Fix the SQL query so it executes cleanly in SQLite while preserving all required business rules."
        f"{sql_ctx}"
    )


class AuditorPipeline:
    """End-to-end execution pipeline with deterministic guardrails and rule revision."""

    def __init__(
        self,
        schema: DatabaseSchema,
        bundle: KnowledgeBundle,
        generator: SQLGenerator,
        executor: SafeExecutor,
        retriever: Optional[BM25Retriever] = None,
        router: Optional[IntentRouter] = None,
        rule_auditor: Optional[RuleAuditor] = None,
    ):
        """Initializes the pipeline with required backend components.

        Args:
            schema: DatabaseSchema catalog for live relational grounding.
            bundle: KnowledgeBundle containing loaded OKF business rules.
            generator: SQLGenerator for prompt building and model queries.
            executor: SafeExecutor for read-only database query execution.
            retriever: Optional BM25Retriever; defaults to bundle retriever.
            router: Optional IntentRouter; defaults to intent classifier.
            rule_auditor: Optional RuleAuditor; defaults to schema rule auditor.
        """
        self.schema = schema
        self.bundle = bundle
        self.generator = generator
        self.executor = executor
        self.retriever = retriever or BM25Retriever(bundle=bundle)
        self.router = router or IntentRouter(bundle=bundle, retriever=self.retriever)
        self.rule_auditor = rule_auditor or RuleAuditor(schema=schema)

    def run(
        self,
        question: str,
        context: Optional[Dict[str, Any]] = None,
        max_revisions: int = 1,
    ) -> PipelineResult:
        """Executes the question through the full audited pipeline.

        Args:
            question: Natural language question.
            context: Optional context parameters (e.g., fiscal_year=2024).
            max_revisions: Maximum allowable revision attempts on rule failure (default: 1).

        Returns:
            PipelineResult detailing audit outcomes, executed SQL, and query records.
        """
        context = dict(context or {})
        audit_trail: List[Dict[str, Any]] = []

        # 1. Intent Classification
        classification: IntentClassification = self.router.classify(question)
        audit_trail.append({
            "stage": "intent_classification",
            "intent": classification.intent.value,
            "confidence": classification.confidence,
            "detected_entities": classification.detected_entities,
        })

        # Early exit on ambiguous or unsupported questions
        if classification.intent == IntentType.AMBIGUOUS:
            return PipelineResult(
                question=question,
                intent=classification.intent,
                executed=False,
                clarification_prompt=classification.clarification_prompt,
                error_message="Question is ambiguous; clarification needed.",
                audit_trail=audit_trail,
            )

        if classification.intent == IntentType.UNSUPPORTED:
            return PipelineResult(
                question=question,
                intent=classification.intent,
                executed=False,
                clarification_prompt=classification.clarification_prompt,
                error_message="Question is out-of-scope or unsupported.",
                audit_trail=audit_trail,
            )

        # 2. Rule & Concept Retrieval
        retrieved_concepts = self.retriever.retrieve(question, top_k=3, expand_related=True)
        raw_rules: List[ConceptDefinition] = [r.concept for r in retrieved_concepts]
        rules = filter_applicable_rules(raw_rules, question)
        retrieved_ids = [f"{r.id}@v{r.version}" for r in rules if r.type != "index"]

        # Enrich prompt context with table domain docs for tables referenced by retrieved concepts
        prompt_rules: List[ConceptDefinition] = list(rules)
        seen_ids = {r.id for r in prompt_rules}
        for r in rules:
            for tbl in r.tables:
                for tbl_concept in self.bundle.list_by_table(tbl):
                    if tbl_concept.type == "table" and tbl_concept.id not in seen_ids:
                        prompt_rules.append(tbl_concept)
                        seen_ids.add(tbl_concept.id)

        # Resolve single-year vs multi-year fiscal context (explicit question years override defaults)
        detected_years: List[int] = []
        for entity in classification.detected_entities:
            if entity.startswith("year:"):
                try:
                    year_val = int(entity.split(":")[1])
                    if year_val not in detected_years:
                        detected_years.append(year_val)
                except ValueError:
                    pass

        if _is_multi_year_question(question, detected_years):
            context.pop("fiscal_year", None)
            context.pop("year", None)
            context["multi_year"] = True
            if len(detected_years) >= 2:
                context["fiscal_years"] = detected_years
        elif len(detected_years) == 1:
            context["fiscal_year"] = detected_years[0]

        audit_trail.append({
            "stage": "retrieval",
            "retrieved_rules": retrieved_ids,
            "context": context,
        })

        # 3. Generation & Guardrail/Rule Audit Loop
        revisions_attempted = 0
        candidate_sql = ""
        last_guardrail_res: Optional[GuardrailResult] = None
        last_rule_res: Optional[RuleAuditResult] = None
        feedback: Optional[str] = None

        while revisions_attempted <= max_revisions:
            # Generate candidate SQL
            gen_res = self.generator.generate_candidate_sql(
                question=question,
                rules=prompt_rules,
                revision_feedback=feedback,
                context=context,
                attempt=revisions_attempted + 1,
            )
            candidate_sql = gen_res.sql

            # 4. Deterministic Guardrails Check
            guardrail_res = validate_sql(candidate_sql, schema=self.schema)
            last_guardrail_res = guardrail_res

            if not guardrail_res.is_valid:
                err_msg = guardrail_res.error_message or ''
                err_lower = err_msg.lower()

                is_recoverable_schema_error = any(
                    phrase in err_lower
                    for phrase in ("unknown column", "unknown table", "syntax error", "parse error")
                )
                audit_trail.append({
                    "stage": "guardrails",
                    "attempt": revisions_attempted + 1,
                    "status": "FAIL",
                    "error": guardrail_res.error_message,
                    "sql": candidate_sql,
                })
                if is_recoverable_schema_error and revisions_attempted < max_revisions:
                    revisions_attempted += 1
                    feedback = (
                        f"Your previous SQL failed schema validation: {err_msg}\n"
                        "Fix the SQL using ONLY the exact table and column names present in the database schema. "
                        "Do not invent column names (for example, check whether the primary key is `id` instead of `<table_name>_id`)."
                        f"\nPrevious SQL:\n{candidate_sql}"
                    )
                    continue
                # Guardrail failure: fail closed immediately without revision
                return PipelineResult(
                    question=question,
                    intent=classification.intent,
                    executed=False,
                    final_sql=candidate_sql,
                    guardrail_result=guardrail_res,
                    retrieved_rule_ids=retrieved_ids,
                    revisions_attempted=revisions_attempted,
                    error_message=f"Guardrail violation: {guardrail_res.error_message}",
                    audit_trail=audit_trail,
                )

            # 5. Semantic Rule Audit
            rule_res = self.rule_auditor.audit(candidate_sql, rules=rules, context=context)
            last_rule_res = rule_res

            audit_trail.append({
                "stage": "rule_audit",
                "attempt": revisions_attempted + 1,
                "status": rule_res.status.value,
                "sql": candidate_sql,
                "violations": [v.message for v in rule_res.violations],
                "passed_rules": rule_res.passed_rules,
            })

            # If rule audit fails, trigger revision if budget remains
            if not rule_res.is_compliant:
                if revisions_attempted < max_revisions:
                    revisions_attempted += 1
                    feedback = rule_res.summary_message()
                    continue
                # Max revisions reached; reject query and refuse execution
                return PipelineResult(
                    question=question,
                    intent=classification.intent,
                    executed=False,
                    final_sql=candidate_sql,
                    guardrail_result=guardrail_res,
                    rule_audit_result=rule_res,
                    retrieved_rule_ids=retrieved_ids,
                    revisions_attempted=revisions_attempted,
                    error_message=f"Rule compliance failure after {revisions_attempted} revision attempt(s): {rule_res.summary_message()}",
                    audit_trail=audit_trail,
                )

            # 6. Safe Read-Only Execution (only reached if both Guardrail and Rule Audit pass)
            exec_res = self.executor.execute(candidate_sql)
            if exec_res.success:
                audit_trail.append({
                    "stage": "execution",
                    "attempt": revisions_attempted + 1,
                    "success": True,
                    "row_count": exec_res.row_count,
                    "execution_time_ms": exec_res.execution_time_ms,
                    "truncated": exec_res.truncated,
                })
                return PipelineResult(
                    question=question,
                    intent=classification.intent,
                    executed=True,
                    final_sql=candidate_sql,
                    execution_result=exec_res,
                    guardrail_result=last_guardrail_res,
                    rule_audit_result=last_rule_res,
                    retrieved_rule_ids=retrieved_ids,
                    revisions_attempted=revisions_attempted,
                    audit_trail=audit_trail,
                )

            exec_err = exec_res.error_message or ""
            if _is_recoverable_execution_error(exec_err) and revisions_attempted < max_revisions:
                revisions_attempted += 1
                audit_trail.append({
                    "stage": "execution",
                    "attempt": revisions_attempted,
                    "success": False,
                    "retrying": True,
                    "error": exec_err,
                    "sql": candidate_sql,
                })
                feedback = _build_execution_feedback(exec_err, candidate_sql)
                continue

            audit_trail.append({
                "stage": "execution",
                "attempt": revisions_attempted + 1,
                "success": False,
                "row_count": exec_res.row_count,
                "execution_time_ms": exec_res.execution_time_ms,
                "truncated": exec_res.truncated,
                "error": exec_err,
            })
            return PipelineResult(
                question=question,
                intent=classification.intent,
                executed=False,
                final_sql=candidate_sql,
                execution_result=exec_res,
                guardrail_result=last_guardrail_res,
                rule_audit_result=last_rule_res,
                retrieved_rule_ids=retrieved_ids,
                revisions_attempted=revisions_attempted,
                error_message=exec_res.error_message,
                audit_trail=audit_trail,
            )

        return PipelineResult(
            question=question,
            intent=classification.intent,
            executed=False,
            final_sql=candidate_sql,
            guardrail_result=last_guardrail_res,
            rule_audit_result=last_rule_res,
            retrieved_rule_ids=retrieved_ids,
            revisions_attempted=revisions_attempted,
            error_message="Pipeline exhausted revision attempts.",
            audit_trail=audit_trail,
        )
