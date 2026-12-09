"""Independent tests for UI routes, static assets, brand home link, history, and .sql export."""
import re
import pytest


def _csrf(html: bytes) -> str:
    m = re.search(rb'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None
    return m.group(1).decode("ascii")


@pytest.fixture
def ui_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OFFLINE_SQL_ONLY", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    import web
    web._engine = None
    web._cipher = None
    web._limiter.reset()
    web.USERS_DB = str(tmp_path / "users.db")
    web.init_db()
    web.app.config["TESTING"] = True
    return web.app.test_client()


def test_health_and_home_redirects_and_brand_logo(ui_client):
    h = ui_client.get("/health")
    assert h.status_code == 200
    assert h.data == b"ok"

    # Logged out: / renders the editorial landing page with interactive SQL preview & auth CTAs
    root = ui_client.get("/")
    assert root.status_code == 200
    assert b"Create free account" in root.data
    assert b"Sign in to workbench" in root.data
    assert b'id="landingPreviewCode"' in root.data

    # Brand logo in corner is a clickable link to home ("/")
    login_html = ui_client.get("/login").data
    assert b'<a class="logo" href="/">Query<span>Pilot</span> AI</a>' in login_html

    # Zero inline onclick= or style= attributes in HTML (strict CSP compliance)
    for page in ("/", "/login", "/signup", "/resend"):
        body = ui_client.get(page).data
        assert b"onclick=" not in body
        assert b"style=" not in body
        assert b"fonts.googleapis.com" not in body


def test_static_assets_served_and_clean(ui_client):
    css = ui_client.get("/static/style.css")
    js = ui_client.get("/static/app.js")
    fav = ui_client.get("/static/favicon.svg")
    logo = ui_client.get("/static/logo.svg")
    assert css.status_code == 200
    assert js.status_code == 200
    assert fav.status_code == 200 and b"<svg" in fav.data
    assert logo.status_code == 200 and b"<svg" in logo.data
    assert b"googleapis" not in css.data
    assert b"copyBtn" in js.data
    assert b"highlightSQL" in js.data


def test_workspace_has_no_db_or_csv_upload_and_persists_history(ui_client):
    tok = _csrf(ui_client.get("/signup").data)
    r = ui_client.post("/signup", data={"csrf_token": tok, "name": "Dev", "email": "dev@example.com", "password": "Password1!"})
    m = re.search(rb'href="([^"]*/confirm/[^"]+)"', r.data)
    ui_client.get(m.group(1).decode("utf-8"), follow_redirects=True)

    tok = _csrf(ui_client.get("/login").data)
    dash = ui_client.post("/login", data={"csrf_token": tok, "email": "dev@example.com", "password": "Password1!"}, follow_redirects=True)

    # Logged in: / redirects to /app
    assert "/app" in ui_client.get("/").headers["Location"]

    # No file upload input or schema textarea required
    assert b'type="file"' not in dash.data
    assert b"schema_hint" not in dash.data

    # /download.sql redirects back to /app when no query has been run yet
    assert ui_client.get("/download.sql").status_code == 302

    # Check empty-state dashboard has zero inline scripts/styles too
    assert b"onclick=" not in dash.data
    assert b"style=" not in dash.data
    assert b"fonts.googleapis.com" not in dash.data

    # Run a query and verify explanation, model badge, Copy/Download controls, and decrypted history
    tok = _csrf(dash.data)
    res = ui_client.post("/app", data={"csrf_token": tok, "dialect": "postgresql", "question": "Top 5 hospitals by number of patients"})
    assert res.status_code == 200
    assert b'id="sqlOut"' in res.data
    assert b'id="copyBtn"' in res.data
    assert b"AST Syntax Verified" in res.data
    assert b"Offline SQL Synthesizer" in res.data
    assert b"Top 5 hospitals by number of patients" in res.data
    assert b"onclick=" not in res.data
    assert b"style=" not in res.data

    # Reload /app and confirm encrypted history decrypts properly
    again = ui_client.get("/app")
    assert b"Top 5 hospitals by number of patients" in again.data

    # Download .sql works
    dl = ui_client.get("/download.sql")
    assert dl.status_code == 200
    assert "attachment; filename=query.sql" in dl.headers.get("Content-Disposition", "")

    # POST /history/clear removes stored encrypted history and clears last_sql
    tok = _csrf(again.data)
    cleared = ui_client.post("/history/clear", data={"csrf_token": tok}, follow_redirects=True)
    assert cleared.status_code == 200
    assert b"Encrypted query history cleared." in cleared.data
    assert b"Top 5 hospitals by number of patients" not in cleared.data
    assert ui_client.get("/download.sql").status_code == 302
