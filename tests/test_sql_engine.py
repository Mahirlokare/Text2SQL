"""Independent tests for the Universal Multi-Dialect Text-to-SQL Engine and LLM wrapper."""
import io
import json
import urllib.error
from unittest.mock import MagicMock, patch
import pytest

from core.engine import Text2SQLEngine
from core.llm import (FreeOpenLLMClient, GeneratedSQL, LLMRateLimitError,
                      SQLGenerator, UniversalSQLSynthesizer,
                      _parse_agent_response)
from core.validator import DIALECT_MAP, format_and_check_sql


def test_parse_agent_response_formats():
    # Pure JSON
    r1 = _parse_agent_response(json.dumps({
        "sql": "SELECT 1", "explanation": "Returns 1", "assumed_schema": "none"
    }))
    assert r1.sql == "SELECT 1"
    assert r1.explanation == "Returns 1"

    # Markdown-fenced JSON
    r2 = _parse_agent_response('Sure!\n```json\n{"sql": "SELECT * FROM flights", "explanation": "Lists flights", "assumed_schema": "flights(id)"}\n```')
    assert r2.sql == "SELECT * FROM flights"
    assert r2.assumed_schema == "flights(id)"

    # Plain SQL fallback
    r3 = _parse_agent_response("```sql\nSELECT COUNT(*) FROM patients;\n```")
    assert "SELECT COUNT(*) FROM patients" in r3.sql


@pytest.mark.parametrize("dialect", list(DIALECT_MAP.keys()))
def test_engine_generates_valid_sql_in_every_supported_dialect(dialect, monkeypatch):
    monkeypatch.setenv("OFFLINE_SQL_ONLY", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    eng = Text2SQLEngine(SQLGenerator())
    res = eng.ask("Top 5 doctors by recovery score in 2025", dialect=dialect)
    assert res.error is None
    assert res.syntax_valid is True
    assert res.sql.endswith(";")
    assert res.dialect == dialect


def test_synthesizer_handles_window_functions_ddl_and_passthrough():
    syn = UniversalSQLSynthesizer()

    win = syn.synthesize("Top 3 highest paid employees in each department using window functions", "postgresql")
    assert "DENSE_RANK()" in win.sql
    assert "PARTITION BY" in win.sql

    ddl = syn.synthesize("Create table for ride requests", "postgresql")
    assert "CREATE TABLE" in ddl.sql.upper()

    raw = syn.synthesize("SELECT id, name FROM astronauts ORDER BY missions DESC LIMIT 3", "mysql")
    assert "FROM astronauts" in raw.sql


def test_free_llm_used_when_available_and_falls_back_on_error(monkeypatch):
    monkeypatch.delenv("OFFLINE_SQL_ONLY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    gen = SQLGenerator()
    assert gen.mode == "free-llm"

    mock_json = json.dumps({
        "sql": "SELECT origin, AVG(delay_min) AS avg_delay FROM flights GROUP BY origin",
        "explanation": "Computes average delay per origin airport.",
        "assumed_schema": "flights(id, origin, delay_min)",
    })
    with patch.object(FreeOpenLLMClient, "chat", return_value=mock_json):
        out = gen.generate_universal("Average delay per origin airport", dialect="postgresql")
        assert "AVG(delay_min)" in out.sql
        assert "flights" in out.assumed_schema

    # Network failure falls back smoothly to offline synthesizer without crashing
    with patch.object(FreeOpenLLMClient, "chat", side_effect=RuntimeError("network down")):
        out2 = gen.generate_universal("Top 5 flights by delay", dialect="mysql")
        assert "SELECT" in out2.sql.upper()


def test_engine_tracks_multi_turn_history_and_handles_unknown_dialect(monkeypatch):
    monkeypatch.setenv("OFFLINE_SQL_ONLY", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    eng = Text2SQLEngine(SQLGenerator())
    r = eng.ask("Count active users", dialect="nonexistent_dialect")
    assert r.dialect == "postgresql"
    assert len(eng.history) == 1


def test_parse_agent_response_multiline_and_think_blocks():
    raw = (
        "<think>Thinking step by step about SQL...</think>\n"
        '{"sql": "SELECT id,\n  name\nFROM users", "explanation": "Lists users.", "assumed_schema": "users(id, name)"}'
    )
    parsed = _parse_agent_response(raw)
    assert "SELECT id" in parsed.sql
    assert "FROM users" in parsed.sql
    assert "explanation" not in parsed.sql


def test_free_llm_402_rate_limit_behavior(monkeypatch):
    monkeypatch.delenv("POLLINATIONS_API_KEY", raising=False)
    client = FreeOpenLLMClient()

    # Retry after 38s -> raises LLMRateLimitError immediately without sleeping
    body_38 = json.dumps({"error": {"code": "FREE_LIMIT", "message": "Free limit reached. Retry after 38s"}}).encode()
    err_38 = urllib.error.HTTPError(client.ENDPOINT, 402, "Payment Required", {}, io.BytesIO(body_38))
    with patch("urllib.request.urlopen", side_effect=err_38) as mock_open:
        with pytest.raises(LLMRateLimitError) as exc:
            client.chat("sys", "usr")
        assert exc.value.retry_after == 38
        assert mock_open.call_count == 1

    # Retry after 1s -> sleeps briefly and succeeds on retry
    body_1 = json.dumps({"error": {"code": "FREE_LIMIT", "message": "Retry after 1s"}}).encode()
    err_1 = urllib.error.HTTPError(client.ENDPOINT, 402, "Payment Required", {}, io.BytesIO(body_1))
    ok_resp = MagicMock()
    ok_resp.__enter__.return_value = ok_resp
    ok_resp.read.return_value = json.dumps({"choices": [{"message": {"content": '{"sql":"SELECT 1","explanation":"ok","assumed_schema":""}'}}]}).encode()
    with patch("urllib.request.urlopen", side_effect=[err_1, ok_resp]) as mock_open, patch("time.sleep") as mock_sleep:
        out = client.chat("sys", "usr")
        assert "SELECT 1" in out
        assert mock_open.call_count == 2
        mock_sleep.assert_called_once_with(2)


def test_generator_lru_cache_and_fallback_rate_limit_notice(monkeypatch):
    monkeypatch.delenv("OFFLINE_SQL_ONLY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    gen = SQLGenerator()

    llm_json = json.dumps({"sql": "SELECT DISTINCT salary FROM employees ORDER BY salary DESC LIMIT 1 OFFSET 1", "explanation": "ok", "assumed_schema": "employees(id, salary)"})
    with patch.object(FreeOpenLLMClient, "chat", return_value=llm_json) as mock_chat:
        g1 = gen.generate_universal("What is the second highest salary in the employees table", "postgresql")
        g2 = gen.generate_universal("What is the second highest salary in the employees table", "postgresql")
        assert g1.source == "llm"
        assert g2.source == "llm"
        assert g2.sql == g1.sql
        assert mock_chat.call_count == 1

    # Fallback on rate limit is NOT cached and surfaces retry_after via engine notice
    eng = Text2SQLEngine(gen)
    with patch.object(FreeOpenLLMClient, "chat", side_effect=LLMRateLimitError("cooldown", retry_after=35)) as mock_chat:
        r1 = eng.ask("Find customers who never placed an order", dialect="postgresql")
        r2 = eng.ask("Find customers who never placed an order", dialect="postgresql")
        assert r1.source == "offline_synthesizer"
        assert r1.fallback_notice is not None and "35s" in r1.fallback_notice
        assert mock_chat.call_count == 2


@pytest.mark.parametrize("query,must_contain,must_not_contain", [
    ("What is the second highest salary in the employees table", ["employees", "salary", "OFFSET 1"], ["seconds"]),
    ("Find customers who never placed an order", ["customers", "orders", "LEFT JOIN", "IS NULL"], []),
    ("Detect accounts with more than 3 transactions over $10,000 within 24 hours", ["10000", "24", "3"], ["amount > 3"]),
    ("Students whose GPA is above their department average", ["students", "gpa", "AVG", "department"], []),
    ("Top 5 hospitals by number of patients", ["hospitals", "patients", "COUNT"], ["GROUP BY h.number"]),
    ("Top 5 cardiologists by patient recovery rate in 2025", ["2025", "NULLIF", "LIMIT 5"], []),
    ("Products priced between 50 and 150", ["BETWEEN 50 AND 150"], []),
    ("Show all employees who joined in 2024", ["FROM employees", "2024-01-01"], []),
    ("Find the top 10 highest selling products", ["FROM products", "JOIN order_items", "LIMIT 10"], ["sellings"]),
    ("List duplicate emails in the users table", ["FROM users", "GROUP BY email", "HAVING COUNT(*) > 1"], ["JOIN emails"]),
    ("Delete all inactive users older than 1 year", ["DELETE FROM users", "status = 'inactive'", "INTERVAL '1' YEAR"], ["older than 1 year;"]),
    ("Update employee salaries by 10% in the Engineering department", ["UPDATE employees", "SET salary = salary * 1.10", "department = 'Engineering'"], ["by 10%;"]),
    ("Routes with the highest average arrival delay over the past 90 days", ["FROM routes", "AVG(", "INTERVAL '90' DAY", "GROUP BY"], []),
    ("Find the most expensive product in each category", ["FROM products", "DENSE_RANK()", "PARTITION BY", "category", "price"], ["expensives"]),
    ("Count how many orders each customer placed", ["FROM customers", "LEFT JOIN orders", "GROUP BY"], []),
    ("Find customers who spent more than $5000", ["FROM customers", "JOIN orders", "HAVING SUM", "5000"], []),
    ("Show running total of daily sales", ["FROM sales", "SUM(daily_total) OVER (ORDER BY"], ["runnings"]),
    ("Compare this month sales with last month sales", ["FROM sales", "DATE_TRUNC", "INTERVAL '1' MONTH"], ["compares"]),
    ("Join employees with their manager names", ["FROM employees", "LEFT JOIN employees", "manager_id"], ["JOIN names"]),
])
def test_synthesizer_tricky_real_world_queries(query, must_contain, must_not_contain):
    syn = UniversalSQLSynthesizer()
    res = syn.synthesize(query, dialect="postgresql")
    assert res.source == "offline_synthesizer"
    sql_upper = res.sql.upper()
    for token in must_contain:
        assert token.upper() in sql_upper, f"Expected {token!r} in SQL for {query!r}:\n{res.sql}"
    for bad in must_not_contain:
        assert bad.upper() not in sql_upper, f"Unexpected {bad!r} in SQL for {query!r}:\n{res.sql}"

    for d_key in DIALECT_MAP:
        formatted, ok, err = format_and_check_sql(res.sql, dialect=d_key)
        assert ok is True and not err and formatted.endswith(";")


def test_rate_limited_low_confidence_prompt_refuses_guess(monkeypatch):
    monkeypatch.delenv("OFFLINE_SQL_ONLY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    eng = Text2SQLEngine(SQLGenerator())
    with patch.object(FreeOpenLLMClient, "chat", side_effect=LLMRateLimitError("cooldown", retry_after=40)):
        r = eng.ask("Recommend an index strategy for partitioned event logs", dialect="postgresql")
        assert r.source == "rate_limited"
        assert r.sql == ""
        assert r.syntax_valid is False
        assert r.error is not None and "40s" in r.error
