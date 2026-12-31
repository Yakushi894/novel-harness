"""Chat 通知：HTTP エラー応答（4xx/5xx）を成功としてログに残さないこと。"""
import pytest

import db
import notify


@pytest.fixture(autouse=True)
def _restore_webhook_setting():
    """Webhook の設定を元に戻す（設定画面のスナップショット等に影響させない）。"""
    before = db.get_setting("chat_webhook_url", "")
    yield
    db.set_setting("chat_webhook_url", before)


class _Resp:
    def __init__(self, status_code):
        self.status_code = status_code


def _setup(monkeypatch, status_code):
    db.set_setting("chat_webhook_url", "http://chat.example.invalid/webhook?token=SECRET")
    monkeypatch.setattr(notify.httpx, "post", lambda *a, **k: _Resp(status_code))


def test_http_error_is_logged_as_error(monkeypatch, capsys):
    for code in (400, 401, 404, 500):
        _setup(monkeypatch, code)
        notify.notify("テスト通知")
        out = capsys.readouterr().out
        assert f"[notify:error] HTTP {code}" in out
        assert "[notify] テスト通知" not in out
        assert "SECRET" not in out  # URL（トークン入り）はログに出さない


def test_http_success_is_logged_as_success(monkeypatch, capsys):
    _setup(monkeypatch, 200)
    notify.notify("テスト通知")
    out = capsys.readouterr().out
    assert "[notify] テスト通知" in out
    assert "[notify:error]" not in out


def test_exception_is_still_logged_as_error(monkeypatch, capsys):
    db.set_setting("chat_webhook_url", "http://chat.example.invalid/webhook")

    def boom(*a, **k):
        raise notify.httpx.ConnectError("connection refused")
    monkeypatch.setattr(notify.httpx, "post", boom)
    notify.notify("テスト通知")
    out = capsys.readouterr().out
    assert "[notify:error]" in out



