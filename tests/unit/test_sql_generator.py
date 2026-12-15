"""
Unit tests for SQL Generator and Model Backends (sql_generator.py).
"""

import pytest
from sql_auditor.schema_inspector import inspect_schema
from sql_auditor.knowledge_loader import load_knowledge_bundle
from sql_auditor.sql_generator import GeminiBackend, MockGeneratorBackend, OllamaBackend, SQLGenerator


@pytest.fixture(scope="module")
def schema():
    return inspect_schema()


@pytest.fixture(scope="module")
def bundle(schema):
    return load_knowledge_bundle(schema=schema)


def test_build_prompt_contains_schema_and_rules(schema, bundle):
    backend = MockGeneratorBackend()
    generator = SQLGenerator(backend=backend, schema=schema)

    rules = [bundle.get("metric.departmental_spend")]
    prompt = generator.build_prompt(
        question="What was spend in 2024?",
        rules=rules,
        revision_feedback=None,
    )
    assert "DATABASE SCHEMA" in prompt
    assert "departments" in prompt
    assert "expenses" in prompt
    assert "MANDATORY BUSINESS RULES" in prompt
    assert "metric.departmental_spend" in prompt
    assert "expenses.status = 'approved'" in prompt


def test_build_prompt_includes_revision_feedback(schema, bundle):
    backend = MockGeneratorBackend()
    generator = SQLGenerator(backend=backend, schema=schema)

    rules = [bundle.get("metric.departmental_spend")]
    prompt = generator.build_prompt(
        question="What was spend in 2024?",
        rules=rules,
        revision_feedback="Missing required filter: expenses.status = 'approved'.",
    )
    assert "PREVIOUS ATTEMPT FAILED COMPLIANCE AUDIT" in prompt
    assert "Missing required filter: expenses.status = 'approved'." in prompt


def test_extract_sql_from_markdown():
    markdown_output = """
Here is the query:
```sql
SELECT id, name FROM departments;
```
Hope that helps!
    """
    extracted = SQLGenerator.extract_sql(markdown_output)
    assert extracted == "SELECT id, name FROM departments;"

    # Test unclosed code block
    unclosed = "```sql\nSELECT * FROM departments"
    assert SQLGenerator.extract_sql(unclosed) == "SELECT * FROM departments;"

    # Test double fence or backtick fragment
    double_fence = "```sql\n```sql\nSELECT 1;\n```"
    assert SQLGenerator.extract_sql(double_fence) == "SELECT 1;"

    # Test stray fence only
    assert SQLGenerator.extract_sql("```sql") == ""


def test_mock_generator_keyword_matching(schema, bundle):
    backend = MockGeneratorBackend(
        responses={"spend": "SELECT d.name, sum(e.amount) FROM departments d JOIN expenses e ON d.id=e.department_id GROUP BY d.name;"}
    )
    generator = SQLGenerator(backend=backend, schema=schema)

    res = generator.generate_candidate_sql(
        question="What was departmental spend?",
        rules=[bundle.get("metric.departmental_spend")],
    )
    assert "departments" in res.sql
    assert "expenses" in res.sql
    assert res.attempt == 1


def test_mock_generator_revision_switch(schema, bundle):
    backend = MockGeneratorBackend(
        responses={
            "spend": "SELECT sum(amount) FROM expenses;",
            "revised:missing required filter": "SELECT sum(amount) FROM expenses WHERE status = 'approved';",
        }
    )
    generator = SQLGenerator(backend=backend, schema=schema)

    # First attempt: without revision feedback
    res1 = generator.generate_candidate_sql(
        question="What was total spend?",
        rules=[bundle.get("metric.departmental_spend")],
        revision_feedback=None,
    )
    assert "WHERE status = 'approved'" not in res1.sql

    # Second attempt: with revision feedback
    res2 = generator.generate_candidate_sql(
        question="What was total spend?",
        rules=[bundle.get("metric.departmental_spend")],
        revision_feedback="Missing required filter: status = 'approved'",
        attempt=2,
    )
    assert "WHERE status = 'approved'" in res2.sql
    assert res2.attempt == 2


def test_gemini_backend_initialization_and_empty_key():
    backend = GeminiBackend(api_key="", model="gemini-2.5-flash")
    assert backend.model_name == "gemini/gemini-2.5-flash"
    with pytest.raises(ValueError, match="Gemini API key is required"):
        backend.generate("SELECT 1;")


def test_gemini_backend_custom_model():
    backend = GeminiBackend(api_key="fake-key", model="gemini-1.5-flash")
    assert backend.model_name == "gemini/gemini-1.5-flash"
    assert backend.api_key == "fake-key"


def test_ollama_backend_env_defaults(monkeypatch):
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5-coder")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11435/")
    backend = OllamaBackend()
    assert backend.model_name == "ollama/qwen2.5-coder"
    assert backend.base_url == "http://127.0.0.1:11435"


def test_ollama_backend_404_model_not_found(monkeypatch):
    import io
    import urllib.error

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url,
            404,
            "Not Found",
            hdrs=None,
            fp=io.BytesIO(b'{"error":"model \'llama3\' not found"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    backend = OllamaBackend(model="llama3")
    with pytest.raises(RuntimeError, match="Ollama model 'llama3' not found"):
        backend.generate("SELECT 1;")


def test_ollama_backend_ensure_model_available(monkeypatch):
    import io
    import json

    class FakeResp:
        def __init__(self, payload: bytes):
            self._buf = io.BytesIO(payload)

        def read(self):
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=None: FakeResp(
            json.dumps({"models": [{"name": "llama3.2:latest"}]}).encode("utf-8")
        ),
    )

    # Implicit :latest tag resolves cleanly
    OllamaBackend(model="llama3.2").ensure_model_available()

    # Missing model raises clear message with available models
    with pytest.raises(RuntimeError, match="Available models: llama3.2:latest"):
        OllamaBackend(model="llama3").ensure_model_available()


def test_ollama_backend_generate_passes_bounded_options(monkeypatch):
    import json

    captured = {}

    class FakeResp:
        def read(self):
            return json.dumps({"response": "SELECT 1;"}).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    backend = OllamaBackend(model="llama3.2", num_ctx=4096, num_predict=256)
    out = backend.generate("SELECT 1;")
    assert out == "SELECT 1;"
    assert captured["payload"]["options"] == {
        "temperature": 0.0,
        "num_ctx": 4096,
        "num_predict": 256,
    }


def test_build_prompt_surfaces_okf_bodies_and_hides_reference_date(schema, bundle):
    backend = MockGeneratorBackend()
    generator = SQLGenerator(backend=backend, schema=schema)

    rules = [bundle.get("metric.active_customer"), bundle.get("table.departments")]
    prompt = generator.build_prompt(
        question="Count active customers.",
        rules=rules,
        context={"reference_date": "2025-03-31", "fiscal_year": 2025},
    )
    assert "MUST filter: orders.order_date >= '2024-12-31' (reference date 2025-03-31)" in prompt
    assert "2025-01-01" not in prompt
    assert "TABLE & DOMAIN NOTES" in prompt
    assert "Legal & Compliance" in prompt
    assert "Context parameters: {\"fiscal_year\": 2025}" in prompt


def test_build_prompt_relative_date_range_with_and_without_reference_date(schema, bundle):
    backend = MockGeneratorBackend()
    generator = SQLGenerator(backend=backend, schema=schema)

    active_rule = bundle.get("metric.active_customer")
    assert active_rule is not None

    # With explicit reference_date in context, cutoff date is derived dynamically
    prompt_with_ref = generator.build_prompt(
        question="List active customers.",
        rules=[active_rule],
        context={"reference_date": "2025-03-31"},
    )
    assert (
        "MUST filter: orders.order_date >= '2024-12-31' (reference date 2025-03-31)"
        in prompt_with_ref
    )

    # Without reference_date in context, keep the generic trailing-days wording
    prompt_without_ref = generator.build_prompt(
        question="List active customers.",
        rules=[active_rule],
        context={},
    )
    assert "MUST filter: orders.order_date within trailing 90 days." in prompt_without_ref
    assert "(reference date" not in prompt_without_ref





