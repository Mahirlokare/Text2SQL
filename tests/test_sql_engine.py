"""Independent tests for the Universal Multi-Dialect Text-to-SQL Engine and LLM wrapper."""
import json
from unittest.mock import MagicMock, patch
import pytest

from core.engine import Text2SQLEngine
from core.llm import (FreeOpenLLMClient, GeneratedSQL, SQLGenerator,
                      UniversalSQLSynthesizer, _parse_agent_response)
from core.validator import DIALECT_MAP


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
