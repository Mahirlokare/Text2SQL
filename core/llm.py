"""Universal NL-to-SQL Query Agent:
Generates SQL for ANY question, ANY domain/dataset in the world, and ANY major SQL dialect,
with or without a user-provided schema.
"""
from collections import OrderedDict
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from dotenv import load_dotenv

from .validator import DIALECT_MAP, clean_sql

load_dotenv()


class LLMRateLimitError(RuntimeError):
    """Raised when an upstream LLM provider returns a rate-limit cooldown (HTTP 402/429)."""

    def __init__(self, message: str, retry_after: int = 45):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


@dataclass
class GeneratedSQL:
    sql: str
    explanation: str
    assumed_schema: str
    source: str = "llm"
    model_name: str = ""
    rate_limited_retry: int = 0
    confident: bool = True


_RAW_SQL_PATTERNS = (
    re.compile(r"^SELECT\s+(?:\*|DISTINCT\b|[\w\"`\[\(]+.*\bFROM\b|\d+\b)", re.IGNORECASE | re.DOTALL),
    re.compile(r"^WITH\s+[a-z_]\w*\s+AS\s*\(", re.IGNORECASE | re.DOTALL),
    re.compile(r"^INSERT\s+INTO\s+[a-z_]\w*", re.IGNORECASE | re.DOTALL),
    re.compile(r"^UPDATE\s+[a-z_]\w*\s+SET\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"^DELETE\s+FROM\s+[a-z_]\w*", re.IGNORECASE | re.DOTALL),
    re.compile(r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW|INDEX|SCHEMA|DATABASE)\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"^ALTER\s+TABLE\s+[a-z_]\w*", re.IGNORECASE | re.DOTALL),
)


def _looks_like_raw_sql(raw: str) -> bool:
    s = (raw or "").strip()
    return any(p.match(s) for p in _RAW_SQL_PATTERNS)


def _build_system_prompt(dialect_label: str) -> str:
    return f"""You are QueryPilot AI, a world-class Universal Text-to-SQL Architect.
Your job is to generate clean, accurate, production-ready **{dialect_label}** SQL for ANY request in ANY domain or dataset in the world (finance, healthcare, aviation, e-commerce, social networks, gaming, HR, logistics, education, IoT, SaaS, analytics, DDL/schema design, window functions, CTEs, etc.).

Rules:
1. NEVER refuse a query and NEVER say UNANSWERABLE. Every prompt can be expressed as SQL.
2. If the user provides a schema or table/column names, strictly use them.
3. If the user does NOT provide a schema, design realistic, clean, industry-standard table and column names that fit the question naturally.
4. Use idiomatic **{dialect_label}** syntax, explicit JOINs, readable aliases, and clean indentation.
5. SQL accuracy rules:
   - For "never", "without", or "no <child>" queries, use `LEFT JOIN ... WHERE right.id IS NULL` or `NOT EXISTS`.
   - For Nth-highest or Nth-lowest queries, use `SELECT DISTINCT ... ORDER BY ... DESC|ASC LIMIT 1 OFFSET N-1` (or `DENSE_RANK()`).
   - For comparing rows above/below their group average, use a window function `AVG(...) OVER (PARTITION BY ...)` or a correlated/CTE group-average join.
   - For count thresholds ("more than N transactions/orders"), use `HAVING COUNT(*) > N` — NEVER confuse count thresholds with dollar/amount thresholds.
   - For sliding-window burst/fraud detection ("within N hours/days"), use a sliding window (`RANGE BETWEEN INTERVAL '24 hours' PRECEDING AND CURRENT ROW`) or self-join across the timestamp interval.
6. Conversation-context rule:
   - Only use recent conversation context if the user's new request explicitly references or modifies a previous query. For any standalone or new-domain question, ignore prior context completely.
7. Respond strictly as a JSON object with these 3 string keys:
   - "sql": the raw {dialect_label} SQL query (no markdown backticks)
   - "explanation": 1-3 concise sentences explaining how the query works
   - "assumed_schema": compact list of tables & key columns used (e.g. "flights(id, origin, destination, departure_time, status), bookings(id, flight_id, passenger_id, fare)")"""


def _strip_think_blocks(text: str) -> str:
    cleaned = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL | re.IGNORECASE)
    # Also handle an unclosed leading <think> if model output was truncated
    if "<think>" in cleaned.lower():
        cleaned = re.sub(r"<think>.*$", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
    return cleaned.strip()


def _parse_agent_response(raw: str) -> GeneratedSQL:
    text = _strip_think_blocks(raw or "")
    candidates = [text]
    m_json = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if m_json:
        candidates.insert(0, m_json.group(1))
    else:
        b_start = text.find("{")
        b_end = text.rfind("}")
        if b_start != -1 and b_end > b_start:
            candidates.insert(0, text[b_start:b_end + 1])

    for cand in candidates:
        try:
            obj = json.loads(cand, strict=False)
            if isinstance(obj, dict) and obj.get("sql"):
                return GeneratedSQL(
                    sql=clean_sql(str(obj.get("sql", ""))),
                    explanation=str(obj.get("explanation") or "Generated SQL query tailored to your request.").strip(),
                    assumed_schema=str(obj.get("assumed_schema") or "").strip(),
                )
        except Exception:
            continue

    # Recover if a broken JSON object contains `"sql": "..."` before `"explanation"`
    m_sql_field = re.search(
        r'"sql"\s*:\s*"(.*?)"\s*(?:,\s*"(?:explanation|assumed_schema)"|\})',
        text,
        re.DOTALL | re.IGNORECASE,
    )
    if m_sql_field:
        recovered = m_sql_field.group(1).replace('\\"', '"').replace("\\n", "\n").replace("\\t", "\t")
        sql = clean_sql(recovered)
        if sql:
            return GeneratedSQL(
                sql=sql,
                explanation="Generated idiomatic SQL query matching your prompt and target dialect.",
                assumed_schema="",
            )

    # Fallback if LLM returned plain SQL/markdown instead of JSON; strip trailing JSON fragments
    stripped = re.split(r',?\s*"(?:explanation|assumed_schema)"\s*:', text, maxsplit=1)[0]
    sql = clean_sql(stripped)
    return GeneratedSQL(
        sql=sql,
        explanation="Generated idiomatic SQL query matching your prompt and target dialect.",
        assumed_schema="",
    )


class UniversalSQLSynthesizer:
    """Offline universal NL-to-SQL synthesizer that infers tables, columns, joins, filters & aggregations
    for ANY domain in the world when no network LLM is reachable."""

    STOPWORDS = {
        "the", "a", "an", "of", "in", "on", "at", "for", "to", "from", "with", "by", "per", "each",
        "all", "any", "show", "give", "get", "find", "list", "select", "fetch", "display", "write",
        "query", "sql", "me", "who", "what", "which", "where", "when", "how", "many", "much",
        "is", "are", "was", "were", "have", "has", "had", "that", "this", "those", "these",
        "top", "bottom", "most", "least", "highest", "lowest", "largest", "smallest",
        "total", "sum", "average", "avg", "mean", "count", "number", "minimum", "min", "maximum", "max",
        "between", "over", "under", "more", "less", "than", "greater", "last", "past",
        "days", "months", "years", "year", "month", "day", "hours", "hour", "minutes", "minute",
        "and", "or", "not", "never", "without", "their", "its", "ordered", "sorted", "grouped",
        "paid", "active", "inactive", "recent", "latest", "best", "worst", "using", "window",
        "function", "functions", "detect", "calculate", "compute", "above", "below", "within",
        # Ordinals
        "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth",
        "1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th", "10th",
        # Common verbs & participles
        "placed", "place", "made", "make", "given", "give", "taken", "take", "grew", "grow", "growing",
        "delayed", "delay", "purchased", "purchase", "bought", "buy", "spent", "spend", "earned", "earn",
        "worked", "work", "joined", "join", "signed", "sign", "created", "create", "updated", "update",
        "deleted", "delete", "returned", "return", "flagged", "flag", "detected", "priced", "price",
        "earning", "spending", "having", "ordered", "order",
        # Meta / non-table words
        "table", "tables", "database", "databases", "schema", "schemas", "column", "columns",
        "row", "rows", "record", "records", "value", "values", "data", "result", "results",
        "rate", "ratio", "percentage", "percent", "share", "metric", "metrics", "report", "summary",
        "monthly", "daily", "weekly", "yearly", "annual", "quarterly", "recurring", "growth",
        "burst", "bursts", "high", "low", "new", "old", "current", "previous", "next",
        "whose", "there", "every", "only", "just", "also", "still", "already",
        "during", "since", "until", "before", "after", "across", "against", "around", "through",
        "into", "about", "like", "no", "zero",
        # Adjectives, verbs & structural terms that must not become table names
        "expensive", "cheapest", "cheap", "selling", "best", "running", "cumulative",
        "compare", "comparing", "comparison", "duplicate", "duplicates", "older", "younger",
        "names", "name", "increase", "decrease", "raise", "reduce", "remove", "delete",
        "update", "set", "arrival", "departure", "department", "category", "tier", "status",
    }

    ORDINALS = {
        "first": 1, "1st": 1,
        "second": 2, "2nd": 2,
        "third": 3, "3rd": 3,
        "fourth": 4, "4th": 4,
        "fifth": 5, "5th": 5,
        "sixth": 6, "6th": 6,
        "seventh": 7, "7th": 7,
        "eighth": 8, "8th": 8,
        "ninth": 9, "9th": 9,
        "tenth": 10, "10th": 10,
    }
    ORDINAL_NAMES = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth"}

    METRICS = (
        "salary", "salaries", "gpa", "revenue", "spend", "price", "amount", "score",
        "views", "rating", "age", "fare", "balance", "sales", "profit", "cost",
        "delay", "watch_time", "recovery", "income", "bonus", "budget", "weight", "height",
    )

    IRREGULAR_SINGULARS = {
        "people": "person",
        "children": "child",
        "men": "man",
        "women": "woman",
        "statuses": "status",
        "addresses": "address",
        "analyses": "analysis",
        "categories": "category",
        "companies": "company",
        "countries": "country",
        "cities": "city",
        "queries": "query",
        "stories": "story",
        "entries": "entry",
        "deliveries": "delivery",
    }

    @classmethod
    def _singular(cls, word: str) -> str:
        w = word.lower()
        if w in cls.IRREGULAR_SINGULARS:
            return cls.IRREGULAR_SINGULARS[w]
        if w.endswith("ies") and len(w) > 4:
            return w[:-3] + "y"
        if w.endswith(("ches", "shes", "xes", "zes", "sses")) and len(w) > 4:
            return w[:-2]
        if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3:
            return w[:-1]
        return w

    @classmethod
    def _plural(cls, word: str) -> str:
        w = word.lower()
        if w in cls.IRREGULAR_SINGULARS:
            return w
        if w in {"status"}:
            return "statuses"
        if w.endswith(("s", "x", "z", "ch", "sh")):
            return w if w.endswith("s") else w + "es"
        if w.endswith("y") and len(w) > 2 and w[-2] not in "aeiou":
            return w[:-1] + "ies"
        return w + "s"

    @classmethod
    def _parse_schema_tables(cls, schema_hint: str) -> list[tuple[str, list[str]]]:
        """Extracts [(table_name, [col1, col2, ...])] if user supplied a schema."""
        if not schema_hint or not schema_hint.strip():
            return []
        tables = []
        for m in re.finditer(r"(?:CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)?([a-zA-Z_]\w*)\s*\(([^)]+)\)", schema_hint, re.IGNORECASE):
            tname = m.group(1)
            if tname.upper() in {"COUNT", "SUM", "AVG", "MIN", "MAX", "COALESCE", "VARCHAR", "NUMERIC", "DECIMAL", "PRIMARY", "FOREIGN", "UNIQUE", "CHECK"}:
                continue
            cols = []
            for part in m.group(2).split(","):
                tok = part.strip().split()
                if not tok:
                    continue
                cname = tok[0].strip('"`[]')
                if cname.upper() not in {"PRIMARY", "FOREIGN", "CONSTRAINT", "UNIQUE", "KEY", "INDEX", "CHECK"}:
                    cols.append(cname)
            if cols:
                tables.append((tname, cols))
        return tables

    @classmethod
    def _extract_explicit_table(cls, q: str) -> str | None:
        m = re.search(r"\b(?:in|from|on|into)\s+(?:the\s+)?([a-z_][a-z0-9_]*)\s+table\b", q)
        if m:
            cand = m.group(1)
            if cand not in cls.STOPWORDS:
                return cls._plural(cls._singular(cand))
        return None

    @classmethod
    def _extract_metric(cls, q: str, main_cols: list[str] | None = None) -> str:
        if main_cols:
            val_col = next(
                (c for c in main_cols if any(k in c.lower() for k in ("salary", "price", "amount", "revenue", "score", "fare", "cost", "total", "balance", "views", "age", "gpa"))),
                None,
            )
            if val_col:
                return val_col
        for kw in cls.METRICS:
            if re.search(rf"\b{kw}\b", q):
                return cls._singular(kw)
        if "watch time" in q:
            return "watch_time_minutes"
        return "amount"

    def _result(self, sql: str, explanation: str, assumed_schema: str, confident: bool = True) -> GeneratedSQL:
        return GeneratedSQL(
            sql=sql,
            explanation=explanation,
            assumed_schema=assumed_schema,
            source="offline_synthesizer",
            model_name="Offline SQL Synthesizer",
            confident=confident,
        )

    def synthesize(self, question: str, dialect: str = "postgresql", schema_hint: str = "") -> GeneratedSQL:
        raw = (question or "").strip()
        _, dialect_label = DIALECT_MAP.get((dialect or "postgresql").lower(), ("postgres", "PostgreSQL"))

        # 1. Raw SQL passthrough (strict SQL grammar check so English "Delete all..." or "Update employee..." isn't treated as SQL)
        if _looks_like_raw_sql(raw):
            return self._result(
                sql=raw,
                explanation="Validated and formatted your SQL statement for the selected dialect.",
                assumed_schema=schema_hint,
            )

        q = raw.lower()
        parsed_tables = self._parse_schema_tables(schema_hint)
        explicit_table = self._extract_explicit_table(q)

        # Clean tokens and remove metric-only nouns when searching entity table names
        words = [re.sub(r"[^a-z0-9_]", "", w) for w in q.split()]
        nouns = [w for w in words if len(w) >= 3 and not w.isdigit() and w not in self.STOPWORDS]
        entity_nouns = [w for w in nouns if w not in set(self.METRICS) and not w.endswith("_rate")]

        if parsed_tables:
            main_table, main_cols = parsed_tables[0]
            sec_table, sec_cols = (parsed_tables[1] if len(parsed_tables) > 1 else (None, []))
        else:
            if explicit_table:
                main_table = explicit_table
            elif entity_nouns:
                main_table = self._plural(self._singular(entity_nouns[0]))
            elif nouns:
                main_table = self._plural(self._singular(nouns[0]))
            else:
                main_table = "records"
            sec_noun = next(
                (n for n in entity_nouns[1:] if self._plural(self._singular(n)) != main_table and (n.endswith("s") or n in {"order", "transaction", "booking", "ride", "payment", "patient", "sale", "post", "flight"})),
                None,
            )
            sec_table = self._plural(self._singular(sec_noun)) if sec_noun else None
            main_cols = ["id", "name", "status", "category", "amount", "created_at"]
            sec_cols = ["id", f"{self._singular(main_table)}_id", "amount", "quantity", "created_at"] if sec_table else []

        # 2. DDL / Schema Design
        if "create table" in q or ("create " in q and " tables" in q) or "design a schema" in q or "database schema for" in q:
            if any(k in q for k in ("ride", "uber", "lyft", "cab", "taxi")):
                sql = (
                    "CREATE TABLE users (\n"
                    "  id INT PRIMARY KEY,\n"
                    "  full_name VARCHAR(120) NOT NULL,\n"
                    "  email VARCHAR(255) NOT NULL UNIQUE,\n"
                    "  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP\n"
                    ");\n\n"
                    "CREATE TABLE drivers (\n"
                    "  id INT PRIMARY KEY,\n"
                    "  full_name VARCHAR(120) NOT NULL,\n"
                    "  vehicle_plate VARCHAR(32) NOT NULL UNIQUE,\n"
                    "  rating DECIMAL(3, 2) DEFAULT 5.00\n"
                    ");\n\n"
                    "CREATE TABLE rides (\n"
                    "  id INT PRIMARY KEY,\n"
                    "  rider_id INT NOT NULL REFERENCES users(id),\n"
                    "  driver_id INT REFERENCES drivers(id),\n"
                    "  pickup_location VARCHAR(255) NOT NULL,\n"
                    "  dropoff_location VARCHAR(255) NOT NULL,\n"
                    "  fare DECIMAL(10, 2),\n"
                    "  status VARCHAR(32) DEFAULT 'requested',\n"
                    "  requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP\n"
                    ");\n\n"
                    "CREATE TABLE payments (\n"
                    "  id INT PRIMARY KEY,\n"
                    "  ride_id INT NOT NULL REFERENCES rides(id),\n"
                    "  amount DECIMAL(10, 2) NOT NULL,\n"
                    "  method VARCHAR(32) NOT NULL,\n"
                    "  paid_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP\n"
                    ")"
                )
                return self._result(
                    sql=sql,
                    explanation=f"Designs a normalized relational schema in {dialect_label} with users, drivers, rides, and payments connected by foreign keys.",
                    assumed_schema="users(id, full_name, email), drivers(id, full_name, vehicle_plate, rating), rides(id, rider_id, driver_id, fare, status), payments(id, ride_id, amount, method)",
                )
            entity = explicit_table or (self._plural(self._singular(entity_nouns[-1])) if entity_nouns else "items")
            sql = (
                f"CREATE TABLE {entity} (\n"
                f"  id INT PRIMARY KEY,\n"
                f"  name VARCHAR(255) NOT NULL,\n"
                f"  status VARCHAR(50) DEFAULT 'active',\n"
                f"  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP\n"
                f")"
            )
            return self._result(
                sql=sql,
                explanation=f"Creates a normalized `{entity}` table with primary key, status, and audit timestamp.",
                assumed_schema=f"{entity}(id, name, status, created_at)",
            )

        val_col = self._extract_metric(q, main_cols if parsed_tables else None)
        if ("expensive" in q or "cheapest" in q) and val_col == "amount":
            val_col = "price"

        # 2b. Natural-language DELETE
        if re.match(r"^(?:delete|remove)\b", q):
            target_table = explicit_table or main_table
            del_wheres = []
            for st in ("inactive", "active", "cancelled", "expired", "deleted", "pending", "unpaid", "rejected"):
                if re.search(rf"\b{st}\b", q):
                    del_wheres.append(f"status = '{st}'")
            m_older = re.search(r"\bolder\s+than\s+(\d+)\s+(year|years|month|months|day|days)\b", q)
            if m_older:
                n_age = int(m_older.group(1))
                unit = m_older.group(2).rstrip("s").upper()
                del_wheres.append(f"created_at < CURRENT_DATE - INTERVAL '{n_age}' {unit}")
            yr_del = re.search(r"\bbefore\s+(20\d{2}|19\d{2})\b", q)
            if yr_del:
                del_wheres.append(f"created_at < '{yr_del.group(1)}-01-01'")
            if not del_wheres:
                del_wheres.append("status = 'inactive'")
            sql = f"DELETE FROM {target_table}\nWHERE " + " AND ".join(del_wheres)
            return self._result(
                sql=sql,
                explanation=f"Deletes matching rows from `{target_table}` satisfying the specified status and age conditions.",
                assumed_schema=f"{target_table}(id, status, created_at)",
            )

        # 2c. Natural-language UPDATE
        m_upd = re.match(r"^(?:update|increase|decrease|raise|reduce)\b", q)
        if m_upd:
            target_table = explicit_table or main_table
            set_col = val_col if val_col != "amount" else ("salary" if "salar" in q else ("price" if "price" in q else "amount"))
            is_down = any(w in q for w in ("decrease", "reduce", "lower", "cut"))
            m_pct = re.search(r"\bby\s+(\d+(?:\.\d+)?)\s*%", q)
            if m_pct:
                pct = float(m_pct.group(1))
                factor = 1.0 - (pct / 100.0) if is_down else 1.0 + (pct / 100.0)
                set_expr = f"{set_col} = {set_col} * {factor:.2f}"
            else:
                set_expr = f"{set_col} = {set_col} * 1.10" if not is_down else f"{set_col} = {set_col} * 0.90"
            upd_wheres = []
            m_dept = re.search(r"\bin\s+(?:the\s+)?([a-zA-Z0-9_-]+)\s+department\b", raw, re.IGNORECASE)
            if m_dept:
                upd_wheres.append(f"department = '{m_dept.group(1)}'")
            for st in ("active", "inactive", "pending", "approved"):
                if re.search(rf"\b{st}\b", q):
                    upd_wheres.append(f"status = '{st}'")
            where_part = ("\nWHERE " + " AND ".join(upd_wheres)) if upd_wheres else ""
            sql = f"UPDATE {target_table}\nSET {set_expr}{where_part}"
            return self._result(
                sql=sql,
                explanation=f"Updates `{set_col}` in `{target_table}`" + (" for matching rows." if upd_wheres else "."),
                assumed_schema=f"{target_table}(id, {set_col}, department)",
            )

        # 2d. Duplicate detection ("List duplicate emails in the users table")
        if re.search(r"\bduplicates?\b", q):
            target_table = explicit_table or main_table
            dup_col = "email"
            for cand_col in ("email", "phone", "username", "sku", "code", "name", "ssn", "account_number"):
                if re.search(rf"\b{cand_col}s?\b", q):
                    dup_col = cand_col
                    break
            sql = (
                f"SELECT {dup_col}, COUNT(*) AS duplicate_count\n"
                f"FROM {target_table}\n"
                f"GROUP BY {dup_col}\n"
                f"HAVING COUNT(*) > 1\n"
                f"ORDER BY duplicate_count DESC"
            )
            return self._result(
                sql=sql,
                explanation=f"Groups `{target_table}` by `{dup_col}` and filters `HAVING COUNT(*) > 1` to list duplicate values.",
                assumed_schema=f"{target_table}(id, {dup_col})",
            )

        # 2e. Running total / cumulative sum
        if re.search(r"\b(?:running\s+total|cumulative\s+(?:sum|total))\b", q):
            target_table = (
                "sales" if re.search(r"\bsales?\b", q)
                else ("orders" if re.search(r"\borders?\b", q)
                else ("transactions" if re.search(r"\btransactions?\b", q) else main_table))
            )
            metric_col = "amount" if val_col in ("sales", "sale", "amount") else val_col
            sql = (
                f"WITH daily_totals AS (\n"
                f"  SELECT CAST(created_at AS DATE) AS event_date, SUM({metric_col}) AS daily_total\n"
                f"  FROM {target_table}\n"
                f"  GROUP BY CAST(created_at AS DATE)\n"
                f")\n"
                f"SELECT event_date, daily_total,\n"
                f"       SUM(daily_total) OVER (ORDER BY event_date) AS running_total\n"
                f"FROM daily_totals\n"
                f"ORDER BY event_date"
            )
            return self._result(
                sql=sql,
                explanation=f"Aggregates daily totals from `{target_table}` and computes a cumulative sum via `SUM(...) OVER (ORDER BY event_date)`.",
                assumed_schema=f"{target_table}(id, {metric_col}, created_at)",
            )

        # 2f. Period comparison ("Compare this month sales with last month sales")
        if re.search(r"\b(?:this|current)\s+month\b.*\b(?:last|previous)\s+month\b", q) or ("compare" in q and "month" in q):
            target_table = (
                "sales" if re.search(r"\bsales?\b", q)
                else ("orders" if re.search(r"\borders?\b", q) else main_table)
            )
            metric_col = "amount" if val_col in ("sales", "sale", "amount") else val_col
            label = "sales" if "sale" in q else metric_col
            sql = (
                f"WITH monthly AS (\n"
                f"  SELECT DATE_TRUNC('month', created_at) AS month_start, SUM({metric_col}) AS total_{label}\n"
                f"  FROM {target_table}\n"
                f"  WHERE created_at >= DATE_TRUNC('month', CURRENT_DATE) - INTERVAL '1' MONTH\n"
                f"  GROUP BY DATE_TRUNC('month', created_at)\n"
                f")\n"
                f"SELECT\n"
                f"  SUM(CASE WHEN month_start = DATE_TRUNC('month', CURRENT_DATE) THEN total_{label} ELSE 0 END) AS this_month_{label},\n"
                f"  SUM(CASE WHEN month_start = DATE_TRUNC('month', CURRENT_DATE) - INTERVAL '1' MONTH THEN total_{label} ELSE 0 END) AS last_month_{label},\n"
                f"  SUM(CASE WHEN month_start = DATE_TRUNC('month', CURRENT_DATE) THEN total_{label} ELSE 0 END)\n"
                f"    - SUM(CASE WHEN month_start = DATE_TRUNC('month', CURRENT_DATE) - INTERVAL '1' MONTH THEN total_{label} ELSE 0 END) AS diff\n"
                f"FROM monthly"
            )
            return self._result(
                sql=sql,
                explanation=f"Aggregates `{target_table}` for the current and prior calendar months using `DATE_TRUNC` and computes the month-over-month difference.",
                assumed_schema=f"{target_table}(id, {metric_col}, created_at)",
            )

        # 2g. Self-join manager / hierarchy
        if re.search(r"\bmanagers?\b", q) and any(k in q for k in ("employee", "staff", "worker", "join")):
            target_table = "employees" if "employee" in q else main_table
            sql = (
                f"SELECT e.id, e.name AS employee_name, m.name AS manager_name\n"
                f"FROM {target_table} e\n"
                f"LEFT JOIN {target_table} m ON m.id = e.manager_id\n"
                f"ORDER BY e.id"
            )
            return self._result(
                sql=sql,
                explanation=f"Self-joins `{target_table}` via `manager_id` using a `LEFT JOIN` so employees without a manager are still returned.",
                assumed_schema=f"{target_table}(id, name, manager_id)",
            )

        # 3. Nth Highest / Nth Lowest (e.g. "second highest salary in the employees table")
        ord_pattern = "|".join(self.ORDINALS.keys())
        m_nth = re.search(rf"\b({ord_pattern})\s+(highest|largest|max|maximum|top|lowest|smallest|min|minimum)\b", q)
        if m_nth:
            n_val = self.ORDINALS[m_nth.group(1)]
            is_low = m_nth.group(2) in {"lowest", "smallest", "min", "minimum"}
            direction = "ASC" if is_low else "DESC"
            dir_word = "lowest" if is_low else "highest"
            ord_word = self.ORDINAL_NAMES.get(n_val, f"rank_{n_val}")
            target_table = explicit_table or main_table
            sql = (
                f"SELECT DISTINCT {val_col} AS {ord_word}_{dir_word}_{val_col}\n"
                f"FROM {target_table}\n"
                f"ORDER BY {val_col} {direction}\n"
                f"LIMIT 1 OFFSET {n_val - 1}"
            )
            return self._result(
                sql=sql,
                explanation=f"Selects distinct `{val_col}` values from `{target_table}`, sorts {direction}, and uses `OFFSET {n_val - 1}` to return the {ord_word}-{dir_word} value.",
                assumed_schema=f"{target_table}(id, {val_col})",
            )

        # 4. Anti-Join ("never placed an order", "without any...", "with no sales")
        m_anti = re.search(r"\b(?:never\s+[a-z]+\s+(?:an?\s+|any\s+)?|without\s+(?:an?\s+|any\s+)?|with\s+no\s+|have\s+no\s+)([a-z_][a-z0-9_]*)\b", q)
        if m_anti or ("never" in q and sec_table):
            child_word = m_anti.group(1) if m_anti else (sec_table or "orders")
            child_table = sec_table or self._plural(self._singular(child_word))
            if child_table == main_table and len(entity_nouns) > 1:
                child_table = self._plural(self._singular(entity_nouns[1]))
            p_alias = main_table[0]
            c_alias = child_table[0] if child_table[0] != p_alias else child_table[:2]
            fk = f"{self._singular(main_table)}_id"
            sql = (
                f"SELECT {p_alias}.id, {p_alias}.name\n"
                f"FROM {main_table} {p_alias}\n"
                f"LEFT JOIN {child_table} {c_alias} ON {c_alias}.{fk} = {p_alias}.id\n"
                f"WHERE {c_alias}.id IS NULL\n"
                f"ORDER BY {p_alias}.id"
            )
            return self._result(
                sql=sql,
                explanation=f"Uses a `LEFT JOIN` from `{main_table}` to `{child_table}` and filters `WHERE {c_alias}.id IS NULL` to find records with zero matching `{child_table}`.",
                assumed_schema=f"{main_table}(id, name), {child_table}(id, {fk}, created_at)",
            )

        # 5. Sliding Time-Window Fraud / Burst Detection
        m_win_time = re.search(r"\bwithin\s+(\d+)\s+(hour|hours|day|days|minute|minutes)\b", q)
        m_cnt_thresh = re.search(r"\b(?:more than|at least|over|>)\s*(\d+)\s+([a-z_][a-z0-9_]*)\b", q)
        if m_win_time and m_cnt_thresh:
            win_n = int(m_win_time.group(1))
            win_unit = m_win_time.group(2).rstrip("s").upper()
            cnt_thresh = int(m_cnt_thresh.group(1))
            child_entity = self._plural(self._singular(m_cnt_thresh.group(2)))
            parent_entity = main_table if main_table != child_entity else "accounts"
            fk = f"{self._singular(parent_entity)}_id"

            # Look specifically for an amount threshold after "over/above/$" that is NOT the count match
            amt_val = None
            for m_amt in re.finditer(r"(?:over|above|greater than|>)\s*\$?([\d,]+(?:\.\d+)?)", q):
                num_str = m_amt.group(1).replace(",", "")
                if num_str != str(cnt_thresh) or "$" in m_amt.group(0):
                    amt_val = num_str
                    break
            amt_filter = f"amount > {amt_val}" if amt_val else "amount > 0"
            t1_amt_filter = f"t1.{amt_filter}"
            t2_amt_filter = f"t2.{amt_filter}"

            sql = (
                f"WITH flagged AS (\n"
                f"  SELECT t1.{fk}, t1.id AS txn_id, COUNT(t2.id) AS window_count\n"
                f"  FROM {child_entity} t1\n"
                f"  JOIN {child_entity} t2 ON t2.{fk} = t1.{fk}\n"
                f"    AND {t2_amt_filter}\n"
                f"    AND t2.created_at BETWEEN t1.created_at - INTERVAL '{win_n}' {win_unit} AND t1.created_at\n"
                f"  WHERE {t1_amt_filter}\n"
                f"  GROUP BY t1.{fk}, t1.id\n"
                f"  HAVING COUNT(t2.id) > {cnt_thresh}\n"
                f")\n"
                f"SELECT DISTINCT {fk}, MAX(window_count) AS max_burst_count\n"
                f"FROM flagged\n"
                f"GROUP BY {fk}\n"
                f"ORDER BY max_burst_count DESC"
            )
            return self._result(
                sql=sql,
                explanation=f"Joins qualifying `{child_entity}` ({amt_filter}) within a rolling {win_n}-{win_unit.lower()} window per `{self._singular(parent_entity)}` and flags those exceeding {cnt_thresh} events.",
                assumed_schema=f"{child_entity}(id, {fk}, amount, created_at)",
            )

        # 6. Above / Below Group Average (e.g. "Students whose GPA is above their department average")
        m_cmp_avg = re.search(r"\b(above|greater than|higher than|more than|below|less than|lower than)\b.*\b(?:average|avg)\b", q)
        if m_cmp_avg:
            op = "<" if m_cmp_avg.group(1) in {"below", "less than", "lower than"} else ">"
            grp = "department"
            for candidate_grp in ("department", "category", "team", "region", "country", "hospital", "tier", "grade", "role", "airline"):
                if re.search(rf"\b{candidate_grp}\b", q):
                    grp = candidate_grp
                    break
            sql = (
                f"WITH group_stats AS (\n"
                f"  SELECT id, name, {grp}, {val_col},\n"
                f"         AVG({val_col}) OVER (PARTITION BY {grp}) AS avg_{val_col}\n"
                f"  FROM {main_table}\n"
                f")\n"
                f"SELECT id, name, {grp}, {val_col}, ROUND(avg_{val_col}, 2) AS group_avg_{val_col}\n"
                f"FROM group_stats\n"
                f"WHERE {val_col} {op} avg_{val_col}\n"
                f"ORDER BY {grp}, {val_col} DESC"
            )
            return self._result(
                sql=sql,
                explanation=f"Computes the average `{val_col}` per `{grp}` using a window function and filters `{main_table}` whose `{val_col}` is {m_cmp_avg.group(1)} their group average.",
                assumed_schema=f"{main_table}(id, name, {grp}, {val_col})",
            )

        # Detect limit
        lim_m = re.search(r"\b(?:top|first|bottom|limit)\s+(\d+)\b", q) or re.search(r"\b(\d+)\s+(?:most|least|highest|lowest)\b", q)
        m_each = re.search(r"\b(?:in each|per|for each)\s+([a-z_][a-z0-9_]*)\b", q)
        is_singular_extreme = bool(not lim_m and "top" not in q and m_each and re.search(r"\b(?:most\s+expensive|cheapest|highest|lowest)\b", q))
        limit_n = int(lim_m.group(1)) if lim_m else (1 if is_singular_extreme else (10 if "top" in q or "most" in q or "highest" in q else 50))
        asc = "ASC" if any(w in q for w in ("least", "lowest", "bottom", "cheapest", "oldest", "minimum")) else "DESC"

        # 7. Top-N Per Group / Window Functions (e.g. "Top 3 employees in each department", "most expensive product in each category")
        if "window" in q or "rank" in q or (m_each and ("top" in q or re.search(r"\b(?:most\s+expensive|cheapest|highest|lowest)\b", q))):
            part_col = self._singular(m_each.group(1)) if m_each else "department"
            alias = main_table[0]
            sql = (
                f"WITH ranked AS (\n"
                f"  SELECT {alias}.id, {alias}.name, {alias}.{part_col}, {alias}.{val_col},\n"
                f"         DENSE_RANK() OVER (PARTITION BY {alias}.{part_col} ORDER BY {alias}.{val_col} {asc}) AS rnk\n"
                f"  FROM {main_table} {alias}\n"
                f")\n"
                f"SELECT id, name, {part_col}, {val_col}, rnk\n"
                f"FROM ranked\n"
                f"WHERE rnk <= {limit_n}\n"
                f"ORDER BY {part_col}, rnk"
            )
            return self._result(
                sql=sql,
                explanation=f"Uses `DENSE_RANK()` partitioned by `{part_col}` to return the top {limit_n} `{main_table}` per group in {dialect_label}.",
                assumed_schema=f"{main_table}(id, name, {part_col}, {val_col})",
            )

        # 7b. Count how many <child> each <parent> ("Count how many orders each customer placed")
        m_how_each = re.search(r"\bhow\s+many\s+([a-z_][a-z0-9_]*)\s+each\s+([a-z_][a-z0-9_]*)\b", q)
        if m_how_each:
            child_tbl = self._plural(self._singular(m_how_each.group(1)))
            parent_tbl = self._plural(self._singular(m_how_each.group(2)))
            p_alias = parent_tbl[0]
            c_alias = child_tbl[0] if child_tbl[0] != p_alias else child_tbl[:2]
            fk = f"{self._singular(parent_tbl)}_id"
            count_col = f"{self._singular(child_tbl)}_count"
            sql = (
                f"SELECT {p_alias}.id, {p_alias}.name, COUNT({c_alias}.id) AS {count_col}\n"
                f"FROM {parent_tbl} {p_alias}\n"
                f"LEFT JOIN {child_tbl} {c_alias} ON {c_alias}.{fk} = {p_alias}.id\n"
                f"GROUP BY {p_alias}.id, {p_alias}.name\n"
                f"ORDER BY {count_col} DESC"
            )
            return self._result(
                sql=sql,
                explanation=f"Left-joins `{parent_tbl}` to `{child_tbl}` and counts matching `{child_tbl}` per `{self._singular(parent_tbl)}`.",
                assumed_schema=f"{parent_tbl}(id, name), {child_tbl}(id, {fk})",
            )

        # 7c. Highest selling / Best selling ("Find the top 10 highest selling products")
        if re.search(r"\b(?:highest|top|best)\s+selling\b", q):
            p_alias = main_table[0]
            fk = f"{self._singular(main_table)}_id"
            sql = (
                f"SELECT {p_alias}.id, {p_alias}.name,\n"
                f"       SUM(oi.quantity) AS units_sold,\n"
                f"       SUM(oi.quantity * oi.unit_price) AS total_revenue\n"
                f"FROM {main_table} {p_alias}\n"
                f"JOIN order_items oi ON oi.{fk} = {p_alias}.id\n"
                f"GROUP BY {p_alias}.id, {p_alias}.name\n"
                f"ORDER BY total_revenue DESC, units_sold DESC\n"
                f"LIMIT {limit_n}"
            )
            return self._result(
                sql=sql,
                explanation=f"Joins `{main_table}` with `order_items` and ranks the top {limit_n} by total revenue and units sold.",
                assumed_schema=f"{main_table}(id, name), order_items(id, {fk}, quantity, unit_price)",
            )

        # 7d. Total spend per parent entity ("Find customers who spent more than $5000")
        m_spent = re.search(r"\bspent\s+(?:more than|over|above|at least|>)\s*\$?([\d,]+(?:\.\d+)?)", q)
        if m_spent:
            thresh_amt = m_spent.group(1).replace(",", "")
            p_alias = main_table[0]
            child_tbl = sec_table or "orders"
            c_alias = child_tbl[0] if child_tbl[0] != p_alias else child_tbl[:2]
            fk = f"{self._singular(main_table)}_id"
            sql = (
                f"SELECT {p_alias}.id, {p_alias}.name, SUM({c_alias}.amount) AS total_spent\n"
                f"FROM {main_table} {p_alias}\n"
                f"JOIN {child_tbl} {c_alias} ON {c_alias}.{fk} = {p_alias}.id\n"
                f"GROUP BY {p_alias}.id, {p_alias}.name\n"
                f"HAVING SUM({c_alias}.amount) > {thresh_amt}\n"
                f"ORDER BY total_spent DESC"
            )
            return self._result(
                sql=sql,
                explanation=f"Sums `{child_tbl}` amounts per `{self._singular(main_table)}` and filters `HAVING SUM(...) > {thresh_amt}`.",
                assumed_schema=f"{main_table}(id, name), {child_tbl}(id, {fk}, amount)",
            )

        # 8. SaaS MRR & Churn / Month-over-Month Growth
        if any(k in q for k in ("mrr", "churn", "month-over-month", "monthly recurring revenue")):
            if "creator" in q or "engagement" in q or "follower" in q:
                sql = (
                    "WITH monthly_engagement AS (\n"
                    "  SELECT c.id, c.handle, DATE_TRUNC('month', m.metric_date) AS metric_month,\n"
                    "         AVG(m.engagement_rate) AS avg_engagement\n"
                    "  FROM creators c\n"
                    "  JOIN creator_metrics m ON m.creator_id = c.id\n"
                    "  WHERE c.followers > 10000\n"
                    "  GROUP BY c.id, c.handle, DATE_TRUNC('month', m.metric_date)\n"
                    "),\n"
                    "with_prev AS (\n"
                    "  SELECT id, handle, metric_month, avg_engagement,\n"
                    "         LAG(avg_engagement) OVER (PARTITION BY id ORDER BY metric_month) AS prev_engagement\n"
                    "  FROM monthly_engagement\n"
                    ")\n"
                    "SELECT id, handle, metric_month, avg_engagement, prev_engagement\n"
                    "FROM with_prev\n"
                    "WHERE prev_engagement IS NOT NULL AND avg_engagement > prev_engagement\n"
                    "ORDER BY metric_month DESC, avg_engagement DESC"
                )
                return self._result(
                    sql=sql,
                    explanation="Compares each creator's monthly engagement rate against the previous month via `LAG()` for accounts above 10,000 followers.",
                    assumed_schema="creators(id, handle, followers), creator_metrics(id, creator_id, engagement_rate, metric_date)",
                )
            sql = (
                "WITH monthly AS (\n"
                "  SELECT subscription_tier,\n"
                "         DATE_TRUNC('month', billing_date) AS billing_month,\n"
                "         SUM(CASE WHEN status = 'active' THEN amount ELSE 0 END) AS mrr,\n"
                "         COUNT(CASE WHEN status = 'cancelled' THEN 1 END) * 1.0 / NULLIF(COUNT(*), 0) AS churn_rate\n"
                "  FROM subscriptions\n"
                "  GROUP BY subscription_tier, DATE_TRUNC('month', billing_date)\n"
                ")\n"
                "SELECT subscription_tier, billing_month, mrr, ROUND(churn_rate * 100, 2) AS churn_pct,\n"
                "       LAG(mrr) OVER (PARTITION BY subscription_tier ORDER BY billing_month) AS prev_mrr\n"
                "FROM monthly\n"
                "ORDER BY billing_month DESC, subscription_tier"
            )
            return self._result(
                sql=sql,
                explanation="Aggregates monthly recurring revenue and cancellation churn rate by subscription tier alongside prior-month MRR.",
                assumed_schema="subscriptions(id, customer_id, subscription_tier, amount, status, billing_date)",
            )

        # Year / date filters
        wheres = []
        alias = main_table[0]
        yr_m = re.search(r"\b(20\d{2}|19\d{2})\b", q)
        date_col = next((c for c in main_cols if "date" in c.lower() or "time" in c.lower() or c.lower().endswith("_at")), "created_at")

        # 9. Rate / Ratio Queries (e.g. "Top 5 cardiologists by patient recovery rate in 2025")
        m_rate = re.search(r"\b([a-z_]+)\s+rate\b", q)
        if m_rate:
            rate_kind = self._singular(m_rate.group(1))
            status_map = {
                "recovery": "recovered",
                "completion": "completed",
                "approval": "approved",
                "cancellation": "cancelled",
                "conversion": "converted",
                "churn": "cancelled",
                "retention": "retained",
            }
            pos_status = status_map.get(rate_kind, f"{rate_kind}")
            ent_col = f"{self._singular(main_table)}_id"
            event_table = sec_table or ("patient_episodes" if "patient" in q else "records")
            ev_date = "created_at"
            yr_filter = ""
            if yr_m:
                yr = yr_m.group(1)
                yr_filter = f"\n  WHERE e.{ev_date} >= '{yr}-01-01' AND e.{ev_date} < '{int(yr) + 1}-01-01'"
            sql = (
                f"WITH stats AS (\n"
                f"  SELECT m.id, m.name,\n"
                f"         COUNT(CASE WHEN e.status = '{pos_status}' THEN 1 END) AS matched_count,\n"
                f"         COUNT(e.id) AS total_count,\n"
                f"         COUNT(CASE WHEN e.status = '{pos_status}' THEN 1 END) * 1.0 / NULLIF(COUNT(e.id), 0) AS {rate_kind}_rate\n"
                f"  FROM {main_table} m\n"
                f"  JOIN {event_table} e ON e.{ent_col} = m.id{yr_filter}\n"
                f"  GROUP BY m.id, m.name\n"
                f")\n"
                f"SELECT id, name, matched_count, total_count, ROUND({rate_kind}_rate * 100, 2) AS {rate_kind}_pct\n"
                f"FROM stats\n"
                f"WHERE total_count > 0\n"
                f"ORDER BY {rate_kind}_rate {asc}, total_count DESC\n"
                f"LIMIT {limit_n}"
            )
            return self._result(
                sql=sql,
                explanation=f"Computes `{rate_kind}_rate` across `{event_table}` per `{self._singular(main_table)}` using `NULLIF` for safe division and ranks the top {limit_n}.",
                assumed_schema=f"{main_table}(id, name), {event_table}(id, {ent_col}, status, {ev_date})",
            )

        # Build WHERE clauses cleanly for general queries
        if yr_m:
            yr = yr_m.group(1)
            wheres.append(f"{alias}.{date_col} >= '{yr}-01-01' AND {alias}.{date_col} < '{int(yr) + 1}-01-01'")
        m_past = re.search(r"\b(?:past|last)\s+(\d+)\s+(day|days|month|months|year|years)\b", q)
        if m_past:
            wheres.append(f"{alias}.{date_col} >= CURRENT_DATE - INTERVAL '{int(m_past.group(1))}' {m_past.group(2).rstrip('s').upper()}")

        # 10. BETWEEN X AND Y filter
        m_bet = re.search(r"\bbetween\s+\$?([\d,]+(?:\.\d+)?)\s+and\s+\$?([\d,]+(?:\.\d+)?)\b", q)
        if m_bet:
            lo = m_bet.group(1).replace(",", "")
            hi = m_bet.group(2).replace(",", "")
            wheres.append(f"{alias}.{val_col} BETWEEN {lo} AND {hi}")
        else:
            # Count-per-entity disambiguation ("with more than 3 orders") vs value comparison ("over $10,000")
            count_having = None
            m_count_rel = re.search(r"\b(?:with\s+)?(?:more than|at least|over|>)\s*(\d+)\s+([a-z_][a-z0-9_]*)\b", q)
            if m_count_rel and "$" not in m_count_rel.group(0) and m_count_rel.group(2) not in self.METRICS:
                count_having = (int(m_count_rel.group(1)), self._plural(self._singular(m_count_rel.group(2))))
            else:
                gt_m = re.search(r"(?:over|above|greater than|more than|>)\s*\$?([\d,]+(?:\.\d+)?)", q)
                if gt_m:
                    wheres.append(f"{alias}.{val_col} > {gt_m.group(1).replace(',', '')}")
                lt_m = re.search(r"(?:under|below|less than|<)\s*\$?([\d,]+(?:\.\d+)?)", q)
                if lt_m:
                    wheres.append(f"{alias}.{val_col} < {lt_m.group(1).replace(',', '')}")

            if count_having:
                thresh, child_tbl = count_having
                if child_tbl == main_table:
                    child_tbl = sec_table or "records"
                c_alias = child_tbl[0] if child_tbl[0] != alias else child_tbl[:2]
                fk = f"{self._singular(main_table)}_id"
                where_sql = (" WHERE " + " AND ".join(wheres)) if wheres else ""
                sql = (
                    f"SELECT {alias}.id, {alias}.name, COUNT({c_alias}.id) AS {self._singular(child_tbl)}_count\n"
                    f"FROM {main_table} {alias}\n"
                    f"JOIN {child_tbl} {c_alias} ON {c_alias}.{fk} = {alias}.id{where_sql}\n"
                    f"GROUP BY {alias}.id, {alias}.name\n"
                    f"HAVING COUNT({c_alias}.id) > {thresh}\n"
                    f"ORDER BY {self._singular(child_tbl)}_count DESC\n"
                    f"LIMIT {limit_n}"
                )
                return self._result(
                    sql=sql,
                    explanation=f"Joins `{main_table}` with `{child_tbl}` and uses `HAVING COUNT(...) > {thresh}` to keep records above the threshold.",
                    assumed_schema=f"{main_table}(id, name), {child_tbl}(id, {fk}, created_at)",
                )

        # 11. Count-per-entity ("Top 5 hospitals by number of patients")
        m_num_of = re.search(r"\b(?:by|per)\s+(?:the\s+)?(?:number|count)\s+of\s+([a-z_][a-z0-9_]*)\b", q) or re.search(
            r"\bby\s+([a-z_][a-z0-9_]*)\s+count\b", q
        )
        if m_num_of:
            child_tbl = self._plural(self._singular(m_num_of.group(1)))
            if child_tbl == main_table:
                child_tbl = sec_table or "items"
            c_alias = child_tbl[0] if child_tbl[0] != alias else child_tbl[:2]
            fk = f"{self._singular(main_table)}_id"
            for st in ("active", "inactive", "completed", "cancelled", "pending", "approved", "rejected", "delivered", "paid", "unpaid"):
                if re.search(rf"\b{st}\b", q):
                    wheres.append(f"{alias}.status = '{st}'")
            where_sql = (" WHERE " + " AND ".join(wheres)) if wheres else ""
            sql = (
                f"SELECT {alias}.id, {alias}.name, COUNT({c_alias}.id) AS {self._singular(child_tbl)}_count\n"
                f"FROM {main_table} {alias}\n"
                f"LEFT JOIN {child_tbl} {c_alias} ON {c_alias}.{fk} = {alias}.id{where_sql}\n"
                f"GROUP BY {alias}.id, {alias}.name\n"
                f"ORDER BY {self._singular(child_tbl)}_count {asc}\n"
                f"LIMIT {limit_n}"
            )
            return self._result(
                sql=sql,
                explanation=f"Counts related `{child_tbl}` per `{self._singular(main_table)}` and orders by that count.",
                assumed_schema=f"{main_table}(id, name), {child_tbl}(id, {fk})",
            )

        for st in ("active", "inactive", "completed", "cancelled", "pending", "approved", "rejected", "delivered", "paid", "unpaid"):
            if re.search(rf"\b{st}\b", q):
                wheres.append(f"{alias}.status = '{st}'")

        grp_col = None
        m_grp = re.search(r"\b(?:by|per|each)\s+([a-z_][a-z0-9_]*)\b", q)
        if m_grp and m_grp.group(1) not in {"the", "a", "an", "asc", "desc", "number", "count"}:
            grp_col = self._singular(m_grp.group(1))

        from_clause = f"FROM {main_table} {alias}"
        assumed = f"{main_table}({', '.join(main_cols[:6])})"
        if sec_table and not grp_col:
            s_alias = sec_table[0] if sec_table[0] != alias else sec_table[:2]
            fk = f"{self._singular(main_table)}_id"
            from_clause += f" JOIN {sec_table} {s_alias} ON {s_alias}.{fk} = {alias}.id"
            assumed += f", {sec_table}({', '.join(sec_cols[:5])})"

        where_sql = (" WHERE " + " AND ".join(wheres)) if wheres else ""
        is_confident = True

        if any(w in q for w in ("how many", "count", "number of")) and not grp_col:
            sql = f"SELECT COUNT(*) AS total_{main_table} {from_clause}{where_sql}"
        elif any(w in q for w in ("average", "avg", "mean")):
            if grp_col:
                sql = (
                    f"SELECT {alias}.{grp_col}, ROUND(AVG({alias}.{val_col}), 2) AS avg_{val_col}\n"
                    f"{from_clause}{where_sql}\n"
                    f"GROUP BY {alias}.{grp_col}\n"
                    f"ORDER BY avg_{val_col} {asc}"
                )
            elif re.search(r"\bwith\s+(?:the\s+)?(?:highest|lowest|max|min|top|bottom)\s+(?:average|avg|mean)\b", q):
                sql = (
                    f"SELECT {alias}.id, {alias}.name, ROUND(AVG({alias}.{val_col}), 2) AS avg_{val_col}\n"
                    f"{from_clause}{where_sql}\n"
                    f"GROUP BY {alias}.id, {alias}.name\n"
                    f"ORDER BY avg_{val_col} {asc}\n"
                    f"LIMIT {limit_n}"
                )
            else:
                sql = f"SELECT ROUND(AVG({alias}.{val_col}), 2) AS avg_{val_col} {from_clause}{where_sql}"
        elif any(w in q for w in ("total", "sum", "revenue", "spend", "sales")) or grp_col:
            has_sum_metric = any(w in q for w in ("total", "sum", "revenue", "spend", "sales", "amount", "salary", "delay", "watch"))
            agg_expr = f"SUM({alias}.{val_col}) AS total_{val_col}" if has_sum_metric else "COUNT(*) AS total_count"
            order_alias = f"total_{val_col}" if "SUM(" in agg_expr else "total_count"
            if grp_col:
                sql = (
                    f"SELECT {alias}.{grp_col}, {agg_expr}\n"
                    f"{from_clause}{where_sql}\n"
                    f"GROUP BY {alias}.{grp_col}\n"
                    f"ORDER BY {order_alias} {asc}\n"
                    f"LIMIT {limit_n}"
                )
            else:
                sql = f"SELECT {agg_expr} {from_clause}{where_sql}"
        else:
            is_confident = bool(parsed_tables or wheres)
            sel_cols = ", ".join(f"{alias}.{c}" for c in main_cols[:5])
            order_col = f"{alias}.{val_col}" if any(w in q for w in ("top", "most", "highest", "lowest", "least", val_col)) else f"{alias}.id"
            sql = f"SELECT {sel_cols} {from_clause}{where_sql} ORDER BY {order_col} {asc} LIMIT {limit_n}"

        return self._result(
            sql=sql,
            explanation=f"Generated a {dialect_label} query over `{main_table}` matching your filters and aggregations.",
            assumed_schema=assumed,
            confident=is_confident,
        )


def _extract_retry_after(body_text: str, headers, default: int) -> int:
    m = re.search(r"retry\s+after\s+(\d+)\s*s", body_text or "", re.IGNORECASE)
    if m:
        return max(1, int(m.group(1)))
    if headers is not None:
        hdr = headers.get("Retry-After") or headers.get("retry-after")
        if hdr and str(hdr).strip().isdigit():
            return max(1, int(str(hdr).strip()))
    return default


class FreeOpenLLMClient:
    """Zero-key, $0 open-access LLM client via Pollinations OpenAI-compatible endpoint."""
    ENDPOINT = "https://text.pollinations.ai/openai"
    AUTH_ENDPOINT = "https://gen.pollinations.ai/v1/chat/completions"

    def chat(self, system: str, user_prompt: str, timeout: int = 25) -> str:
        api_key = (os.getenv("POLLINATIONS_API_KEY") or "").strip()
        endpoint = self.AUTH_ENDPOINT if api_key else self.ENDPOINT
        model = os.getenv("POLLINATIONS_MODEL", "openai-fast")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "QueryPilotAI/2.1",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        last_err = None
        for attempt in range(3):
            body = {
                "model": model,
                "temperature": 0,
                "seed": random.randint(1, 999999),
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_prompt},
                ],
            }
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                choices = payload.get("choices") or []
                if choices:
                    content = ((choices[0].get("message") or {}).get("content") or "").strip()
                    if content:
                        return content
                raise RuntimeError("Empty response from free LLM endpoint")
            except urllib.error.HTTPError as e:
                last_err = e
                raw_err = ""
                try:
                    raw_err = e.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                if e.code in (402, 429):
                    retry_after = _extract_retry_after(raw_err, e.headers, 45 if e.code == 402 else 5)
                    if retry_after <= 25 and attempt == 0:
                        time.sleep(retry_after + 1)
                        continue
                    raise LLMRateLimitError(f"Pollinations HTTP {e.code}: retry after {retry_after}s", retry_after=retry_after)
                if e.code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
            except LLMRateLimitError:
                raise
            except Exception as e:
                last_err = e
                if attempt < 1:
                    time.sleep(1.5)
                    continue
                break
        raise RuntimeError(f"Free LLM call failed: {last_err}")


class OpenAICompatClient:
    """Client for optional $0 OpenAI-compatible API keys (Groq / OpenRouter)."""

    def __init__(self, endpoint: str, api_key: str, model: str, display_name: str):
        self.endpoint = endpoint
        self.api_key = api_key
        self.model = model
        self.display_name = display_name

    def chat(self, system: str, user_prompt: str, timeout: int = 25) -> str:
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_prompt},
            ],
        }
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": "QueryPilotAI/2.1",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        choices = payload.get("choices") or []
        if choices:
            content = ((choices[0].get("message") or {}).get("content") or "").strip()
            if content:
                return content
        raise RuntimeError(f"Empty response from {self.display_name}")


_FOLLOWUP_CUES = (
    "now ", "also ", "instead", "same ", "filter it", "filter that",
    "sort it", "sort that", "add a ", "change it", "previous",
)


def _is_followup(question: str) -> bool:
    q = (question or "").strip().lower()
    return any(cue in q for cue in _FOLLOWUP_CUES)


class SQLGenerator:
    """Universal multi-dialect SQL generator for any prompt and any schema in the world."""

    CACHE_MAX = 256

    def __init__(self, api_key: str | None = None, model: str | None = None):
        gemini_key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
        groq_key = (os.getenv("GROQ_API_KEY") or "").strip()
        openrouter_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()

        self._synthesizer = UniversalSQLSynthesizer()
        self._free_llm = None if os.getenv("OFFLINE_SQL_ONLY") == "1" else FreeOpenLLMClient()
        self.client = None
        self.model = model or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        self._compat_clients: list[OpenAICompatClient] = []
        self._cache: OrderedDict[tuple[str, str, str], GeneratedSQL] = OrderedDict()
        self._cache_lock = threading.Lock()

        if os.getenv("OFFLINE_SQL_ONLY") != "1":
            if groq_key:
                self._compat_clients.append(
                    OpenAICompatClient(
                        endpoint="https://api.groq.com/openai/v1/chat/completions",
                        api_key=groq_key,
                        model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
                        display_name="Groq Llama-3.3-70B",
                    )
                )
            if openrouter_key:
                self._compat_clients.append(
                    OpenAICompatClient(
                        endpoint="https://openrouter.ai/api/v1/chat/completions",
                        api_key=openrouter_key,
                        model=os.getenv("OPENROUTER_MODEL", "openrouter/free"),
                        display_name="OpenRouter Free LLM",
                    )
                )

        if gemini_key:
            from google import genai
            self.client = genai.Client(api_key=gemini_key)
            self.mode = "gemini"
        elif self._compat_clients:
            self.mode = "compat-llm"
        elif self._free_llm is not None:
            self.mode = "free-llm"
        else:
            self.mode = "synthesizer"

    def _cache_get(self, key: tuple[str, str, str]) -> GeneratedSQL | None:
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return GeneratedSQL(
                    sql=hit.sql,
                    explanation=hit.explanation,
                    assumed_schema=hit.assumed_schema,
                    source=hit.source,
                    model_name=hit.model_name,
                    rate_limited_retry=0,
                )
        return None

    def _cache_put(self, key: tuple[str, str, str], val: GeneratedSQL) -> None:
        if val.source != "llm" or not val.sql:
            return
        with self._cache_lock:
            self._cache[key] = val
            self._cache.move_to_end(key)
            while len(self._cache) > self.CACHE_MAX:
                self._cache.popitem(last=False)

    def generate_universal(
        self,
        question: str,
        dialect: str = "postgresql",
        schema_hint: str = "",
        history: list[tuple[str, str]] | None = None,
    ) -> GeneratedSQL:
        d_key = (dialect or "postgresql").lower()
        _, dialect_label = DIALECT_MAP.get(d_key, ("postgres", "PostgreSQL"))
        cacheable = (not history) or (not _is_followup(question))
        cache_key = (re.sub(r"\s+", " ", (question or "").strip().lower()), d_key, (schema_hint or "").strip())

        if cacheable:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached

        sys_prompt = _build_system_prompt(dialect_label)
        parts = [f"Target SQL Dialect: {dialect_label}"]
        if schema_hint and schema_hint.strip():
            parts.append(f"User-Provided Schema / Tables:\n{schema_hint.strip()}")
        else:
            parts.append("Schema: None provided — infer clean, realistic, industry-standard table and column names for this domain.")
        if history and _is_followup(question):
            parts.append("Recent conversation context:\n" + "\n".join(f"Q: {q}\nSQL: {s}" for q, s in history[-2:]))
        parts.append(f"User Request: {question}\nRespond with JSON {{\"sql\": \"...\", \"explanation\": \"...\", \"assumed_schema\": \"...\"}}:")
        user_prompt = "\n\n".join(parts)

        if self.client is not None:
            try:
                from google.genai import types
                r = self.client.models.generate_content(
                    model=self.model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(system_instruction=sys_prompt, temperature=0),
                )
                parsed = _parse_agent_response(r.text or "")
                if parsed.sql and not parsed.sql.upper().startswith("UNANSWERABLE"):
                    parsed.source = "llm"
                    parsed.model_name = "Gemini 2.5 Flash" if self.model == "gemini-2.5-flash" else f"Gemini ({self.model})"
                    if cacheable:
                        self._cache_put(cache_key, parsed)
                    return parsed
            except Exception:
                pass

        for compat in self._compat_clients:
            try:
                raw = compat.chat(sys_prompt, user_prompt)
                parsed = _parse_agent_response(raw)
                if parsed.sql and not parsed.sql.upper().startswith("UNANSWERABLE"):
                    parsed.source = "llm"
                    parsed.model_name = compat.display_name
                    if cacheable:
                        self._cache_put(cache_key, parsed)
                    return parsed
            except Exception:
                pass

        retry_after = 0
        if self._free_llm is not None:
            try:
                raw = self._free_llm.chat(sys_prompt, user_prompt)
                parsed = _parse_agent_response(raw)
                if parsed.sql and not parsed.sql.upper().startswith("UNANSWERABLE"):
                    parsed.source = "llm"
                    parsed.model_name = "Pollinations GPT-OSS-20B"
                    if cacheable:
                        self._cache_put(cache_key, parsed)
                    return parsed
            except LLMRateLimitError as e:
                retry_after = e.retry_after
            except Exception:
                pass

        fallback = self._synthesizer.synthesize(question, dialect=d_key, schema_hint=schema_hint)
        if retry_after > 0 and not fallback.confident:
            return GeneratedSQL(
                sql="",
                explanation="",
                assumed_schema="",
                source="rate_limited",
                model_name="AI Cooldown",
                rate_limited_retry=retry_after,
                confident=False,
            )
        fallback.rate_limited_retry = retry_after
        return fallback
