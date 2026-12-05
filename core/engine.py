"""Universal Text-to-SQL Query Agent pipeline (no fixed database — works for any domain & schema)."""
import time
from dataclasses import dataclass

from .validator import DIALECT_MAP, format_and_check_sql


@dataclass
class QueryResult:
    question: str
    dialect: str = "postgresql"
    dialect_label: str = "PostgreSQL"
    sql: str = ""
    explanation: str = ""
    assumed_schema: str = ""
    source: str = "llm"
    model_name: str = ""
    fallback_notice: str | None = None
    syntax_valid: bool = True
    error: str | None = None
    latency_s: float = 0.0


class Text2SQLEngine:
    """Stateless universal query-giving agent — generates, validates & formats SQL for any domain."""

    def __init__(self, generator):
        self.gen = generator
        self.history: list[tuple[str, str]] = []

    def ask(
        self,
        question: str,
        dialect: str = "postgresql",
        schema_hint: str = "",
        history: list[tuple[str, str]] | None = None,
    ) -> QueryResult:
        t0 = time.time()
        d_key = (dialect or "postgresql").lower()
        if d_key not in DIALECT_MAP:
            d_key = "postgresql"
        _, d_label = DIALECT_MAP[d_key]
        res = QueryResult(question=question, dialect=d_key, dialect_label=d_label)

        active_hist = history if history is not None else self.history
        try:
            gen_out = self.gen.generate_universal(
                question=question,
                dialect=d_key,
                schema_hint=schema_hint,
                history=active_hist,
            )
            formatted_sql, valid, warn = format_and_check_sql(gen_out.sql, dialect=d_key)
            res.sql = formatted_sql
            res.explanation = gen_out.explanation
            res.assumed_schema = gen_out.assumed_schema
            res.source = getattr(gen_out, "source", "llm")
            res.model_name = getattr(gen_out, "model_name", "")
            retry_s = getattr(gen_out, "rate_limited_retry", 0)
            if res.source != "llm" and retry_s > 0:
                res.fallback_notice = (
                    f"The free keyless AI endpoint is currently in its 45-second rate-limit cooldown (~{retry_s}s remaining), "
                    f"so the built-in offline SQL synthesizer generated this query. Retry in ~{retry_s}s for the full AI model, "
                    f"or configure a free GEMINI_API_KEY / GROQ_API_KEY."
                )
            res.syntax_valid = valid
            if not formatted_sql:
                if res.source == "rate_limited" and retry_s > 0:
                    res.syntax_valid = False
                    res.error = (
                        f"The free keyless AI endpoint is cooling down (~{retry_s}s remaining). "
                        f"Please wait ~{retry_s}s and click Generate SQL again for a full AI answer, "
                        f"or configure a free GEMINI_API_KEY / GROQ_API_KEY."
                    )
                else:
                    res.error = warn or "Could not generate SQL for this prompt."
            elif history is None:
                self.history.append((question, formatted_sql))
        except Exception as e:
            res.error = str(e)
        res.latency_s = round(time.time() - t0, 2)
        return res
