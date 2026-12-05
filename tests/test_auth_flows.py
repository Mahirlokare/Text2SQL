"""Independent tests for every authentication flow and edge case."""
import re
from unittest.mock import patch
from itsdangerous import SignatureExpired
import pytest


def _csrf(html: bytes) -> str:
    m = re.search(rb'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None
    return m.group(1).decode("ascii")


@pytest.fixture
def auth_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OFFLINE_SQL_ONLY", "1")
    monkeypatch.delenv("MAIL_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    import web
    web._engine = None
    web._cipher = None
    web._limiter.reset()
    web.USERS_DB = str(tmp_path / "users.db")
    web.init_db()
    web.app.config["TESTING"] = True
    return web.app.test_client()


def test_signup_validation_errors(auth_client):
    tok = _csrf(auth_client.get("/signup").data)
    # Invalid email
    r1 = auth_client.post("/signup", data={"csrf_token": tok, "name": "Alice", "email": "not-an-email", "password": "Password1!"})
    assert b"valid email" in r1.data
    # Missing name
    r2 = auth_client.post("/signup", data={"csrf_token": tok, "name": "   ", "email": "a@b.com", "password": "Password1!"})
    assert b"Enter your name" in r2.data
    # Too short password
    r3 = auth_client.post("/signup", data={"csrf_token": tok, "name": "Alice", "email": "a@b.com", "password": "Ab1!"})
    assert b"at least 8 characters" in r3.data


def test_duplicate_email_blocked(auth_client):
    tok = _csrf(auth_client.get("/signup").data)
    auth_client.post("/signup", data={"csrf_token": tok, "name": "A", "email": "dup@example.com", "password": "Password1!"})
    dup = auth_client.post("/signup", data={"csrf_token": tok, "name": "B", "email": "DUP@example.com", "password": "Password2!"})
    assert b"already exists" in dup.data


def test_unconfirmed_login_blocked_and_resend_works(auth_client):
    tok = _csrf(auth_client.get("/signup").data)
    auth_client.post("/signup", data={"csrf_token": tok, "name": "Bob", "email": "bob@example.com", "password": "Password1!"})

    tok = _csrf(auth_client.get("/login").data)
    r_login = auth_client.post("/login", data={"csrf_token": tok, "email": "bob@example.com", "password": "Password1!"})
    assert b"confirm your account first" in r_login.data

    # Resend for unknown email gives generic message (anti-enumeration)
    tok = _csrf(auth_client.get("/resend").data)
    r_unk = auth_client.post("/resend", data={"csrf_token": tok, "email": "nobody@example.com"}, follow_redirects=True)
    assert b"If that account exists" in r_unk.data

    # Resend for unconfirmed user issues a fresh confirmation link that works
    tok = _csrf(auth_client.get("/resend").data)
    r_res = auth_client.post("/resend", data={"csrf_token": tok, "email": "bob@example.com"})
    m = re.search(rb'href="([^"]*/confirm/[^"]+)"', r_res.data)
    assert m is not None
    conf = auth_client.get(m.group(1).decode("utf-8"), follow_redirects=True)
    assert b"Account confirmed!" in conf.data


def test_bad_and_expired_confirmation_tokens(auth_client):
    bad = auth_client.get("/confirm/invalid-token-xyz", follow_redirects=True)
    assert b"Invalid confirmation link" in bad.data

    import web
    with patch.object(web.ts, "loads", side_effect=SignatureExpired("expired")):
        exp = auth_client.get("/confirm/some-expired-token", follow_redirects=True)
        assert b"confirmation link expired" in exp.data


def test_login_logout_and_route_protection(auth_client):
    # Protected routes redirect to /login when logged out
    assert auth_client.get("/app").status_code == 302
    assert auth_client.get("/download.sql").status_code == 302

    # Register & confirm
    tok = _csrf(auth_client.get("/signup").data)
    r = auth_client.post("/signup", data={"csrf_token": tok, "name": "Carol", "email": "carol@example.com", "password": "Password1!"})
    m = re.search(rb'href="([^"]*/confirm/[^"]+)"', r.data)
    auth_client.get(m.group(1).decode("utf-8"), follow_redirects=True)

    # Login
    tok = _csrf(auth_client.get("/login").data)
    dash = auth_client.post("/login", data={"csrf_token": tok, "email": "carol@example.com", "password": "Password1!"}, follow_redirects=True)
    assert b"Hi, Carol" in dash.data

    # GET /logout is disallowed (POST-only CSRF-protected)
    assert auth_client.get("/logout").status_code == 405

    # POST /logout clears session
    tok = _csrf(dash.data)
    out = auth_client.post("/logout", data={"csrf_token": tok}, follow_redirects=True)
    assert b"Welcome back" in out.data
    assert auth_client.get("/app").status_code == 302
