# QueryPilot AI — Universal Text-to-SQL Workbench

A production-hardened, \$0-hosted web application that converts any natural-language question for any domain in the world into formatted, AST-verified SQL across 7 dialects (`PostgreSQL`, `MySQL`, `SQLite`, `SQL Server T-SQL`, `BigQuery`, `Snowflake`, `Oracle`) — with no database upload, CSV upload, or schema setup required.

**Live App:** https://querypilot-ai-g3rf.onrender.com

## Architecture
- **Bespoke SQL Workbench & Auth (`web.py`, `templates/`, `static/`)**:
  - Editorial warm-paper and emerald terminal UI rendered with pure OS system fonts (zero Google Fonts, zero external CDNs).
  - Split-screen authentication shell with live password-strength rules, interactive dialect pill bar synced to `<select>`, multi-line composer (`Ctrl+Enter` to submit), DOM-safe vanilla JS SQL syntax highlighter, Copy SQL, Download `.sql`, and a sticky **Encrypted Vault** sidebar with one-click **Reuse**, **Copy**, and CSRF-protected **Clear** (`POST /history/clear`).
- **Universal AI SQL Engine (`core/llm.py`, `core/engine.py`, `core/validator.py`)**:
  - Zero-key free LLM (`GPT-OSS-20B` via Pollinations OpenAI-compatible endpoint) with an in-memory LRU cache (`CACHE_MAX = 256`), HTTP `402`/`429` cooldown awareness, and optional free-tier key support (`GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `POLLINATIONS_API_KEY`).
  - Built-in `UniversalSQLSynthesizer` supporting Nth-highest/lowest, anti-joins, sliding-window fraud detection, window functions (`DENSE_RANK`), group averages, duplicate detection, running totals, period comparisons, self-joins, rate/ratio queries, and multi-table DDL; refuses to fabricate guesses on low-confidence prompts during live rate-limit cooldown.
  - Verifies & formats SQL for the target dialect via `sqlglot` AST transpilation.
- **Security & Encryption (`core/security.py`)**:
  - Fernet AEAD (`AES-128-CBC + HMAC-SHA256`) encryption at rest for user PII and query history, plus `HMAC-SHA256` blind indexing for email lookups (zero plaintext PII in SQLite).
  - Salted `scrypt` password hashing, strong password policy, single-use confirmation tokens, CSRF protection on all `POST` routes (`/login`, `/signup`, `/resend`, `/app`, `/logout`, `/history/clear`), IP sliding-window rate limiting (`429`), 5-strike 15-minute account lockout, 32 KB payload cap (`413`), and strict CSP/HSTS/XFO/Referrer-Policy headers.
- **Optional Free Email Delivery**: Supports HTTPS Gmail Apps Script webhook (`MAIL_WEBHOOK_URL` + `MAIL_WEBHOOK_SECRET`) or local SMTP; falls back to a single-use on-screen confirmation link when unconfigured.

## Run Locally
```powershell
pip install -r requirements.txt
copy .env.example .env
python web.py          # http://127.0.0.1:5000
python -m pytest -v    # run all independent test suites
```

## Test Suites (`tests/`)
- `test_security.py` — Encryption at rest, blind index, CSP, zero Google Fonts, CSRF (all `POST` endpoints), lockout, rate limiting, payload cap.
- `test_auth_flows.py` — Sign-up validation, duplicate email, confirmation tokens, resend, login/logout, route protection.
- `test_sql_engine.py` — Multi-dialect SQL generation (all 7 dialects), `<think>`/multiline JSON parsing, 402 rate-limit handling, LRU cache, 19 tricky real-world query accuracy checks across all 7 dialects, and low-confidence cooldown refusal.
- `test_validator.py` — `sqlglot` cleaning, dialect transpilation, multi-domain DDL/DML support.
- `test_routes_and_ui.py` — `/health`, home redirects, clickable logo, strict CSP HTML checks, static SVG/CSS/JS assets, `.sql` download, encrypted history persistence, and `/history/clear`.
- `test_mail_webhook.py` — HTTPS webhook JSON payload, SMTP STARTTLS, graceful fallback.
- `test_app_e2e.py` — Full end-to-end journey across 7 world domains and 7 SQL dialects.
