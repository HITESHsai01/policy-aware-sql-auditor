"""
SQL Generator Module for Policy-Aware SQL Auditor.

Constructs grounded prompts combining:
- User natural language question
- Live database schema
- Retrieved business rules and compliance constraints
- Optional revision feedback from prior failed rule audits

Interfaces with pluggable model backends:
- MockGeneratorBackend (for deterministic testing, CI/CD, and evaluation)
- OllamaBackend (for local LLMs like Llama 3, Qwen-Coder, Mistral)
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import os
import re
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.request

from sql_auditor.knowledge_loader import ConceptDefinition
from sql_auditor.schema_inspector import DatabaseSchema


@dataclass
class GenerationResult:
    """Encapsulates the output of a SQL synthesis cycle.

    Attributes:
        sql: Extracted candidate SQL query string.
        raw_output: Unprocessed text emitted by the LLM backend.
        model_name: Name/identifier of the generating LLM backend.
        prompt: Full prompt text submitted to the model.
        attempt: Attempt counter for tracking revision cycles (default: 1).
    """

    sql: str
    raw_output: str
    model_name: str
    prompt: str
    attempt: int = 1


class BaseLLMBackend(ABC):
    """Abstract interface defining required methods for language model generation backends."""

    @abstractmethod
    def generate(self, prompt: str) -> str:
        """Generates raw text response given a prompt.

        Args:
            prompt: Text prompt with instructions, schema, and rules.

        Returns:
            Raw textual completion string from the model.
        """
        pass

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Canonical name of the generation backend model."""
        pass


class MockGeneratorBackend(BaseLLMBackend):
    """Deterministic mock backend for testing, CI/CD, and offline verification.

    Matches query keywords or revision feedback phrases against pre-configured SQL statements.
    """

    def __init__(
        self,
        responses: Optional[Dict[str, str]] = None,
        default_response: Optional[str] = None,
    ):
        """Initializes the mock backend.

        Args:
            responses: Dictionary mapping trigger substrings to candidate SQL queries.
            default_response: Fallback SQL query if no trigger substring matches.
        """
        self._responses = responses or {}
        self._default_response = default_response or "SELECT 1;"
        self.call_history: List[str] = []

    @property
    def default_response(self) -> str:
        """Fallback SQL query string."""
        return self._default_response

    @default_response.setter
    def default_response(self, value: str) -> None:
        """Sets the fallback SQL query string."""
        self._default_response = value

    def set_response(self, key_substring: str, sql: str) -> None:
        """Registers a response mapping for a specific prompt substring.

        Args:
            key_substring: Trigger phrase to match (case-insensitive).
            sql: SQL query to return when triggered.
        """
        self._responses[key_substring.lower()] = sql

    def generate(self, prompt: str) -> str:
        """Matches prompt against configured canned responses and records history.

        Args:
            prompt: Generated prompt string.

        Returns:
            Fenced markdown SQL block matching configured response.
        """
        self.call_history.append(prompt)
        p_lower = prompt.lower()

        # Check revision feedback first if present
        if "failed compliance audit" in p_lower:
            for k, resp in self._responses.items():
                if k.startswith("revised:") and k[len("revised:"):].strip().lower() in p_lower:
                    return f"```sql\n{resp}\n```"

        # Check standard matching
        for k, resp in self._responses.items():
            if not k.startswith("revised:") and k in p_lower:
                return f"```sql\n{resp}\n```"

        return f"```sql\n{self._default_response}\n```"

    @property
    def model_name(self) -> str:
        """Returns mock generator model identifier."""
        return "mock-generator-v1"


class OllamaBackend(BaseLLMBackend):
    """Backend connecting to a local Ollama instance (e.g. Llama 3.2, Qwen2.5-Coder)."""

    def __init__(
        self,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout_seconds: float = 90.0,
        num_ctx: int = 4096,
        num_predict: int = 512,
    ):
        """Initializes Ollama HTTP client.

        Args:
            model: Model tag registered in local Ollama instance (defaults to OLLAMA_MODEL env var or 'llama3.2').
            base_url: Base endpoint URL for Ollama service (defaults to OLLAMA_BASE_URL env var or 'http://localhost:11434').
            timeout_seconds: HTTP request timeout in seconds (default 90s to accommodate cold model load).
            num_ctx: Context window size passed to Ollama (default 4096 to avoid excessive 128k KV-cache allocation).
            num_predict: Maximum tokens to generate per SQL query response (default 512).
        """
        self._model = model or os.environ.get("OLLAMA_MODEL") or "llama3.2"
        resolved_url = base_url or os.environ.get("OLLAMA_BASE_URL") or "http://localhost:11434"
        self.base_url = resolved_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.num_ctx = num_ctx
        self.num_predict = num_predict

    @property
    def model_name(self) -> str:
        """Returns model identifier formatted as 'ollama/<model>'."""
        return f"ollama/{self._model}"

    def _request_json(
        self,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Executes an HTTP JSON request against the Ollama server."""
        url = f"{self.base_url}{path}"
        data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        method = "POST" if payload is not None else "GET"
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)

        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
            try:
                error_detail = json.loads(err_body).get("error", err_body)
            except Exception:
                error_detail = err_body or str(e)
            if e.code == 404 and "not found" in str(error_detail).lower():
                raise RuntimeError(
                    f"Ollama model '{self._model}' not found at {self.base_url} (HTTP 404: {error_detail}). "
                    f"Run 'ollama pull {self._model}' or select an installed model."
                ) from e
            raise RuntimeError(f"Ollama API request failed at {url} (HTTP {e.code}): {error_detail}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise RuntimeError(f"Failed to connect to Ollama at {url}: {str(e)}") from e

    def list_models(self) -> List[str]:
        """Queries Ollama's /api/tags endpoint and returns installed model tags."""
        data = self._request_json("/api/tags", timeout=min(self.timeout_seconds, 10.0))
        return [m.get("name", "") for m in data.get("models", []) if m.get("name")]

    def ensure_model_available(self) -> None:
        """Verifies the Ollama server is reachable and the configured model tag is installed."""
        available = self.list_models()
        candidates = {self._model}
        if ":" not in self._model:
            candidates.add(f"{self._model}:latest")

        if not any(tag in available for tag in candidates):
            available_str = ", ".join(available) if available else "none"
            raise RuntimeError(
                f"Ollama model '{self._model}' is not installed at {self.base_url}. "
                f"Available models: {available_str}. "
                f"Run 'ollama pull {self._model}' or select an installed model via --model / OLLAMA_MODEL."
            )

    def generate(self, prompt: str) -> str:
        """Submits prompt to Ollama's /api/generate endpoint.

        Args:
            prompt: Text prompt string.

        Returns:
            Raw response text generated by Ollama.

        Raises:
            RuntimeError: If connection to Ollama fails, times out, or returns an HTTP error.
        """
        data = self._request_json(
            "/api/generate",
            payload={
                "model": self._model,
                "prompt": prompt,
                "stream": False,
                "options": {
                    "temperature": 0.0,
                    "num_ctx": self.num_ctx,
                    "num_predict": self.num_predict,
                },
            },
        )
        return data.get("response", "")


class GeminiBackend(BaseLLMBackend):
    """Backend connecting to the Google Gemini REST API (e.g. gemini-2.5-flash, gemini-1.5-flash)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "gemini-2.5-flash",
        timeout_seconds: float = 60.0,
    ):
        """Initializes Gemini API client.

        Args:
            api_key: Google Gemini API key. Falls back to GEMINI_API_KEY environment variable.
            model: Gemini model identifier (default: 'gemini-2.5-flash').
            timeout_seconds: HTTP request timeout in seconds (default: 30s).
        """
        if api_key is not None:
            self.api_key = api_key
        else:
            self.api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        self._model = model
        self.timeout_seconds = timeout_seconds

    @property
    def model_name(self) -> str:
        """Returns model identifier formatted as 'gemini/<model>'."""
        return f"gemini/{self._model}"

    def generate(self, prompt: str) -> str:
        """Submits prompt to Google Gemini's generateContent endpoint.

        Args:
            prompt: Text prompt string.

        Returns:
            Raw response text generated by Gemini.

        Raises:
            RuntimeError: If connection fails or API returns an error.
            ValueError: If no API key is provided.
        """
        if not self.api_key:
            raise ValueError(
                "Gemini API key is required. Please set the GEMINI_API_KEY environment variable in your .env file."
            )

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self._model}:generateContent"
        gen_config: Dict[str, Any] = {"temperature": 0.0}
        if "2.5" in self._model:
            gen_config["thinkingConfig"] = {"thinkingBudget": 0}

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt}
                    ]
                }
            ],
            "generationConfig": gen_config,
        }

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

        def _clean_err(text: str) -> str:
            if self.api_key and self.api_key in text:
                text = text.replace(self.api_key, "[REDACTED]")
            import re
            return re.sub(r"AIza[0-9A-Za-z\-_]{35}", "[REDACTED]", text)

        payload_bytes = json.dumps(payload).encode("utf-8")
        import time
        max_attempts = 3
        for attempt_idx in range(max_attempts):
            req = urllib.request.Request(
                url,
                data=payload_bytes,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    candidates = data.get("candidates", [])
                    if not candidates:
                        return ""
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if not parts:
                        return ""
                    return parts[0].get("text", "")
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8") if e.fp else str(e)
                # Automatically retry temporary 503 high-demand spikes and 429 rate limits
                if e.code in (503, 429) and attempt_idx < max_attempts - 1:
                    time.sleep(1.5 * (attempt_idx + 1))
                    continue
                try:
                    parsed_err = json.loads(err_body)
                    error_detail = parsed_err.get("error", {}).get("message", err_body)
                except Exception:
                    error_detail = err_body
                raise RuntimeError(_clean_err(f"Gemini API request failed (HTTP {e.code}): {error_detail}"))
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt_idx < max_attempts - 1:
                    time.sleep(1.0)
                    continue
                raise RuntimeError(_clean_err(f"Failed to connect to Gemini API: {str(e)}"))

        raise RuntimeError("Failed to generate response from Gemini API after retries.")


class SQLGenerator:
    """Manages prompt engineering, compliance context injection, and candidate SQL generation."""

    def __init__(self, backend: BaseLLMBackend, schema: DatabaseSchema):
        """Initializes the generator with a model backend and database schema.

        Args:
            backend: BaseLLMBackend implementation for generating text.
            schema: DatabaseSchema catalog providing live schema context.
        """
        self.backend = backend
        self.schema = schema

    def build_prompt(
        self,
        question: str,
        rules: List[ConceptDefinition],
        revision_feedback: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Constructs an audited prompt including schema and business compliance rules.

        Args:
            question: Natural language question asked by user.
            rules: List of retrieved OKF concepts to inject into the prompt.
            revision_feedback: Optional error feedback from prior failed rule audit.
            context: Optional dictionary of context parameters (e.g., fiscal_year).

        Returns:
            Fully assembled prompt string ready for LLM generation.
        """
        context = context or {}
        lines = [
            "You are an expert SQL developer for SQLite.",
            "Generate ONLY a single valid read-only SQLite SELECT query answering the user question.",
            "Do NOT include explanations, comments, or multiple statements.",
            "Never use unbound SQL parameters like :param or ?; always use literal values.",
            "",
            "### DATABASE SCHEMA",
            self.schema.to_prompt_str(),
            "",
        ]

        policy_rules = [r for r in rules if r.type in ("metric", "policy")]
        table_docs = [r for r in rules if r.type == "table"]

        # Add business rules
        if policy_rules:
            lines.append("### MANDATORY BUSINESS RULES & COMPLIANCE POLICIES")
            for r in policy_rules:
                lines.append(f"Rule ID: {r.id} (v{r.version}) - {r.title}")
                lines.append(f"Description: {r.description}")
                for rf in r.required_filters:
                    if rf.type == "fiscal_year_range":
                        if context.get("multi_year"):
                            fiscal_years = context.get("fiscal_years")
                            if isinstance(fiscal_years, (list, tuple)) and len(fiscal_years) >= 2:
                                years_str = ", ".join(str(y) for y in fiscal_years)
                                lines.append(
                                    f"  - Multi-year query: cover fiscal years {years_str} and group/partition by strftime('%Y', {rf.column}) (do NOT filter to a single fiscal year)."
                                )
                            else:
                                lines.append(
                                    f"  - Multi-year query: group or partition across all fiscal years using strftime('%Y', {rf.column}) (do NOT filter {rf.column} to a single fiscal year)."
                                )
                        else:
                            target_y = context.get("fiscal_year") or context.get("year")
                            if target_y:
                                lines.append(
                                    f"  - MUST filter: {rf.column} BETWEEN '{target_y}-01-01' AND '{target_y}-12-31' for fiscal year {target_y}."
                                )
                            else:
                                lines.append(
                                    f"  - MUST filter: {rf.column} within the target fiscal year boundaries (Jan 1 to Dec 31)."
                                )
                    elif rf.type == "relative_date_range":
                        window_days = rf.window_days or 90
                        ref_raw = context.get("reference_date")
                        ref_dt: Optional[date] = None
                        if isinstance(ref_raw, datetime):
                            ref_dt = ref_raw.date()
                        elif isinstance(ref_raw, date):
                            ref_dt = ref_raw
                        elif isinstance(ref_raw, str) and ref_raw.strip():
                            try:
                                ref_dt = date.fromisoformat(ref_raw.strip())
                            except ValueError:
                                ref_dt = None

                        if ref_dt is not None:
                            cutoff = (ref_dt - timedelta(days=window_days)).isoformat()
                            lines.append(
                                f"  - MUST filter: {rf.column} >= '{cutoff}' (reference date {ref_dt.isoformat()})"
                            )
                        else:
                            lines.append(
                                f"  - MUST filter: {rf.column} within trailing {window_days} days."
                            )
                    elif rf.operator == "=" and rf.value is not None:
                        lines.append(f"  - MUST filter: {rf.column} = '{rf.value}'")
                for fs in r.forbidden_substitutes:
                    lines.append(f"  - FORBIDDEN: Do NOT use '{fs.column}'. Reason: {fs.reason}")
                for rj in r.required_joins:
                    lines.append(f"  - Required Join: {rj.from_table} to {rj.to_table} ON {rj.on}")
                if r.body and r.body.strip():
                    lines.append(r.body.strip())
            lines.append("")

        if table_docs:
            lines.append("### TABLE & DOMAIN NOTES")
            for tbl_doc in table_docs:
                lines.append(f"Table: {', '.join(tbl_doc.tables) or tbl_doc.title}")
                lines.append(tbl_doc.body.strip() if tbl_doc.body and tbl_doc.body.strip() else tbl_doc.description)
            lines.append("")

        prompt_context = {
            k: v for k, v in context.items() if k not in ("reference_date", "multi_year")
        }
        if prompt_context:
            lines.append(f"Context parameters: {json.dumps(prompt_context)}")
            lines.append("")

        # Add revision feedback if previous attempt failed audit
        if revision_feedback:
            lines.append("### PREVIOUS ATTEMPT FAILED COMPLIANCE AUDIT")
            lines.append("Your previous SQL query violated the following business rules:")
            lines.append(revision_feedback)
            lines.append("Fix the query so that ALL violated rules and missing filters are strictly satisfied.")
            lines.append("")

        lines.append(f"User Question: {question}")
        lines.append("Output your final SQL inside a ```sql ... ``` code block.")

        return "\n".join(lines)

    def generate_candidate_sql(
        self,
        question: str,
        rules: List[ConceptDefinition],
        revision_feedback: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        attempt: int = 1,
    ) -> GenerationResult:
        """Builds prompt, invokes model backend, and extracts cleaned candidate SQL.

        Args:
            question: Natural language question.
            rules: Applicable OKF concepts.
            revision_feedback: Diagnostic feedback if this is a revision cycle.
            context: Context parameters.
            attempt: Attempt counter for tracking revisions.

        Returns:
            GenerationResult containing extracted SQL, prompt, and model metadata.
        """
        prompt = self.build_prompt(
            question=question,
            rules=rules,
            revision_feedback=revision_feedback,
            context=context,
        )
        raw_output = self.backend.generate(prompt)
        extracted_sql = self.extract_sql(raw_output)

        return GenerationResult(
            sql=extracted_sql,
            raw_output=raw_output,
            model_name=self.backend.model_name,
            prompt=prompt,
            attempt=attempt,
        )

    @staticmethod
    def extract_sql(raw_text: str) -> str:
        """Extracts and cleans SQL query from markdown code fences or raw LLM output.

        Args:
            raw_text: Model output text potentially containing markdown code fences.

        Returns:
            Cleaned SQL query terminating with a single semicolon.
        """
        if not raw_text or not raw_text.strip():
            return ""

        cleaned = raw_text.strip()

        # 1. Search for standard markdown code block: ```sql ... ``` or ``` ... ```
        m = re.search(r"```(?:sql)?\s*\n?(.*?)\n?```", cleaned, re.DOTALL | re.IGNORECASE)
        in_code_block = False
        if m and m.group(1).strip():
            candidate = m.group(1).strip()
            in_code_block = True
        else:
            # 2. Strip leading/trailing code fence markers if unclosed
            candidate = re.sub(r"^```(?:sql)?\s*", "", cleaned, flags=re.IGNORECASE).strip()
            candidate = re.sub(r"\s*```$", "", candidate).strip()

        # 3. Strip any stray markdown backtick fences from individual lines
        clean_lines = [
            line for line in candidate.splitlines()
            if not line.strip().startswith("```") and line.strip() != "```"
        ]
        candidate = "\n".join(clean_lines).strip()

        # 4. Only strip conversational preamble if not in code block and preamble has no statements/mutations
        if not in_code_block:
            sql_match = re.search(r"\b(SELECT|WITH)\b.*", candidate, re.DOTALL | re.IGNORECASE)
            if sql_match:
                preamble = candidate[:sql_match.start()].strip()
                mutating_words = {"DROP", "DELETE", "INSERT", "UPDATE", "CREATE", "ALTER", "PRAGMA", "ATTACH", "DETACH", "TRUNCATE"}
                words = set(re.findall(r"\b[A-Za-z]+\b", preamble.upper()))
                if ";" not in preamble and not (words & mutating_words):
                    candidate = sql_match.group(0).strip()

        # 5. Clean residual backtick fragments or literal ```sql markers
        candidate = re.sub(r"```(?:sql)?", "", candidate, flags=re.IGNORECASE).strip()

        if not candidate or not candidate.rstrip(";").strip():
            return ""

        return candidate.rstrip(";") + ";"
