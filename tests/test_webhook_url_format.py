"""Synology Chat の Webhook URL は http(s) の URL だけ保存する（#115）。"""
import pytest
from fastapi.testclient import TestClient

import db
import main

GOOD = "https://nas.example/webapi/entry.cgi?api=SYNO.Chat.External&token=abc"


@pytest.fixture(autouse=True)
def _restore():
    before = db.q("SELECT key, value FROM settings")
    yield
    db.run("DELETE FROM settings")
    for r in before:
        db.run("INSERT INTO settings(key, value) VALUES(?,?)", (r["key"], r["value"]))


def _post(**data):
    return TestClient(main.app).post("/settings", data=data, follow_redirects=False)


def test_invalid_webhook_urls_are_rejected():
    db.set_setting("chat_webhook_url", GOOD)
    for bad in ("javascript:alert(1)", "ftp://x", "not a url", "http://", "https:///path"):
        r = _post(chat_webhook_url=bad)
        assert r.status_code == 303
        assert "err=webhook" in r.headers["location"], bad
        assert db.get_setting("chat_webhook_url") == GOOD, bad


def test_http_and_https_are_saved():
    for good in (GOOD, "http://chat.local/webhook?token=abc"):
        r = _post(chat_webhook_url=good)
        assert "err=" not in r.headers["location"]
        assert db.get_setting("chat_webhook_url") == good


def test_error_message_is_shown():
    html = TestClient(main.app).get("/settings?err=webhook").text
    assert "Webhook URL は http://" in html
