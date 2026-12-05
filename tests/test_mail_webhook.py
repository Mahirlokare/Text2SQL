"""Independent tests for email delivery (HTTPS Gmail Apps Script webhook + SMTP + fallback)."""
import json
import re
from unittest.mock import MagicMock, patch
import pytest


def _csrf(html: bytes) -> str:
    m = re.search(rb'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None
    return m.group(1).decode("ascii")


@pytest.fixture
def mail_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OFFLINE_SQL_ONLY", "1")
    monkeypatch.delenv("MAIL_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("MAIL_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    import web
    web._engine = None
    web._cipher = None
    web._limiter.reset()
    web.USERS_DB = str(tmp_path / "users.db")
    web.init_db()
    web.app.config["TESTING"] = True
    return web.app.test_client()


def test_webhook_email_posts_json_and_hides_onscreen_link(mail_client, monkeypatch):
    monkeypatch.setenv("MAIL_WEBHOOK_URL", "https://script.google.com/macros/s/fake/exec")
    monkeypatch.setenv("MAIL_WEBHOOK_SECRET", "top-secret-123")

    fake_resp = MagicMock()
    fake_resp.status = 200
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False

    captured = {}
    def fake_urlopen(req, timeout=15):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return fake_resp

    tok = _csrf(mail_client.get("/signup").data)
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        r = mail_client.post("/signup", data={
            "csrf_token": tok, "name": "Priya", "email": "priya@example.com", "password": "Password1!"
        })

    assert r.status_code == 200
    assert b"Check your inbox" in r.data
    assert b"/confirm/" not in r.data  # Hidden when real email succeeds
    assert captured["url"] == "https://script.google.com/macros/s/fake/exec"
    assert captured["body"]["secret"] == "top-secret-123"
    assert captured["body"]["to"] == "priya@example.com"
    assert "/confirm/" in captured["body"]["html"]


def test_webhook_failure_falls_back_to_onscreen_confirmation(mail_client, monkeypatch):
    monkeypatch.setenv("MAIL_WEBHOOK_URL", "https://script.google.com/macros/s/fake/exec")
    tok = _csrf(mail_client.get("/signup").data)
    with patch("urllib.request.urlopen", side_effect=OSError("timeout")):
        r = mail_client.post("/signup", data={
            "csrf_token": tok, "name": "Raj", "email": "raj@example.com", "password": "Password1!"
        })
    assert r.status_code == 200
    assert b"Confirm my email" in r.data
    assert b"/confirm/" in r.data


def test_smtp_fallback_when_configured(mail_client, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USER", "sender@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-pass")

    fake_smtp = MagicMock()
    fake_smtp.__enter__.return_value = fake_smtp
    fake_smtp.__exit__.return_value = False

    tok = _csrf(mail_client.get("/signup").data)
    with patch("smtplib.SMTP", return_value=fake_smtp):
        r = mail_client.post("/signup", data={
            "csrf_token": tok, "name": "Neha", "email": "neha@example.com", "password": "Password1!"
        })
    assert b"Check your inbox" in r.data
    fake_smtp.starttls.assert_called_once()
    fake_smtp.login.assert_called_once_with("sender@example.com", "app-pass")
    fake_smtp.send_message.assert_called_once()
