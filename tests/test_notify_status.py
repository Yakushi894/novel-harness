"""Chat 通知：HTTP エラー応答（3xx/4xx/5xx）と本文の success: false を成功としてログに残さないこと。"""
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
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    @property
    def is_success(self):
        return 200 <= self.status_code < 300

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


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



def test_redirect_status_is_not_success(monkeypatch, capsys):
    _setup(monkeypatch, 302)
    notify.notify("テスト通知")
    out = capsys.readouterr().out
    assert "[notify:error] HTTP 302" in out


def test_http_200_with_success_false_is_failure(monkeypatch, capsys):
    db.set_setting("chat_webhook_url", "http://chat.example.invalid/webhook?token=SECRET")
    monkeypatch.setattr(notify.httpx, "post", lambda *a, **k: _Resp(200, {"success": False}))
    notify.notify("テスト通知")
    out = capsys.readouterr().out
    assert "[notify:error]" in out and "success: false" in out
    assert "[notify] テスト通知" not in out
    assert "SECRET" not in out


def test_http_200_with_success_true_is_success(monkeypatch, capsys):
    db.set_setting("chat_webhook_url", "http://chat.example.invalid/webhook")
    monkeypatch.setattr(notify.httpx, "post", lambda *a, **k: _Resp(200, {"success": True}))
    notify.notify("テスト通知")
    out = capsys.readouterr().out
    assert "[notify] テスト通知" in out
    assert "[notify:error]" not in out


def test_success_false_logs_error_code(monkeypatch, capsys):
    db.set_setting("chat_webhook_url", "http://chat.example.invalid/webhook?token=SECRET")
    monkeypatch.setattr(notify.httpx, "post",
                        lambda *a, **k: _Resp(200, {"success": False, "error": {"code": 117}}))
    notify.notify("テスト通知")
    out = capsys.readouterr().out
    assert "success: false（code=117）" in out
    assert "SECRET" not in out
