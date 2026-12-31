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
    for bad in ("javascript:alert(1)", "ftp://x", "not a url", "http://", "https:///path", "http://[::1", "http://[bad]/",
               "https://a b/", "http://nas.example:abc/webhook"):
        r = _post(chat_webhook_url=bad)
        assert r.status_code == 303
        assert "err=webhook" in r.headers["location"], bad
        assert db.get_setting("chat_webhook_url") == GOOD, bad


def test_http_and_https_are_saved():
    for good in (GOOD, "http://chat.local/webhook?token=abc", "http://[::1]:8080/webhook"):
        r = _post(chat_webhook_url=good)
        assert r.status_code == 303
        assert "err=" not in r.headers["location"]
        assert db.get_setting("chat_webhook_url") == good


def test_error_message_is_shown():
    html = TestClient(main.app).get("/settings?err=webhook").text
    assert "Webhook URL は http://" in html


def test_rejected_url_error_does_not_expose_url():
    bad = "http://[::1?token=SECRET-BAD-TOKEN"
    r = _post(chat_webhook_url=bad)
    assert r.status_code == 303
    assert "err=webhook" in r.headers["location"]
    assert "SECRET-BAD-TOKEN" not in r.headers["location"]
    html = TestClient(main.app).get(r.headers["location"]).text
    assert "Webhook URL は http://" in html
    assert "SECRET-BAD-TOKEN" not in html


@pytest.mark.parametrize("bad", ["http://[::1?token=SECRET-OLD", "ftp://old.example/?token=SECRET-OLD"])
def test_invalid_stored_or_env_webhook_warns_and_is_not_sent(monkeypatch, capsys, bad):
    import notify

    def fail_post(*a, **k):
        raise AssertionError("不正な URL へ送信してはいけない")

    monkeypatch.setattr(notify.httpx, "post", fail_post)
    c = TestClient(main.app)

    monkeypatch.setattr(notify, "ENV_WEBHOOK", bad)
    db.set_setting("chat_webhook_url", "")
    html = c.get("/settings").text
    assert "環境変数 CHAT_WEBHOOK_URL の形式が不正です" in html
    assert "環境変数で設定済み" not in html
    assert "SECRET-OLD" not in html
    notify.notify("環境変数の通知")

    db.set_setting("chat_webhook_url", bad)
    monkeypatch.setattr(notify, "ENV_WEBHOOK", GOOD)
    html = c.get("/settings").text
    assert "保存済みの URL の形式が不正です" in html
    assert "SECRET-OLD" not in html
    notify.notify("保存値の通知")

    out = capsys.readouterr().out
    # 背景ワーカーが他のテストのジョブ完了通知を同じ標準出力へ出すことがあるため、
    # 接頭辞の総数ではなく、このテスト自身の通知文が付いた行だけを数える
    assert out.count("[notify:error] Webhook URL の形式が不正です / 環境変数の通知") == 1
    assert out.count("[notify:error] Webhook URL の形式が不正です / 保存値の通知") == 1
    assert "SECRET-OLD" not in out

    # 正しい URL を入れ直すと、通常の表示に戻る
    assert _post(chat_webhook_url=GOOD).status_code == 303
    assert "URL の形式が不正です" not in c.get("/settings").text
    assert "設定済み" in c.get("/settings").text
