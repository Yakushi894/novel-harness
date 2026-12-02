"""CSRF対策と UIトークン認証のテスト（Issue #4）。

TestClient は `with` なしで使う（startup を発火させずワーカーを起動しない）。
"""
import main
from conftest import make_work
from fastapi.testclient import TestClient


def _client():
    return TestClient(main.app)


def _post_job(client, wid, **kw):
    return client.post(f"/works/{wid}/jobs", data={"kind": "outline"},
                       follow_redirects=False, **kw)


def test_cross_origin_post_is_403():
    w = make_work()
    r = _post_job(_client(), w["id"], headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_cross_origin_referer_is_403():
    w = make_work()
    r = _post_job(_client(), w["id"], headers={"Referer": "http://evil.example/page"})
    assert r.status_code == 403


def test_same_origin_post_passes():
    w = make_work()
    r = _post_job(_client(), w["id"], headers={"Origin": "http://testserver"})
    assert r.status_code == 303


def test_no_origin_headers_passes():
    w = make_work()
    r = _post_job(_client(), w["id"])
    assert r.status_code == 303


def test_get_is_not_blocked_by_origin():
    r = _client().get("/", headers={"Origin": "http://evil.example"})
    assert r.status_code == 200


def test_allowed_origins_env(monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_ORIGINS", ["https://proxy.example"])
    w = make_work()
    r = _post_job(_client(), w["id"], headers={"Origin": "https://proxy.example"})
    assert r.status_code == 303


def test_login_cookie_attributes_and_token_check(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "test-secret")
    c = _client()
    r = c.post("/login", data={"token": "test-secret"},
               headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303
    cookie = r.headers.get("set-cookie", "")
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    # 正しいトークンの Cookie では画面が開く
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 200
    # 間違ったトークンではログインできない
    c2 = _client()
    r = c2.post("/login", data={"token": "wrong"},
                headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert "ui_token=test-secret" not in r.headers.get("set-cookie", "")
    r = c2.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


# --- Issue #17: 非ASCIIトークンと Referer のオリジン正規化 ---

def test_login_non_ascii_token_no_500(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "日本語トークン")
    c = _client()
    r = c.post("/login", data={"token": "日本語トークン"},
               headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303
    assert "ui_token=" in r.headers.get("set-cookie", "")
    # 不一致でも 500 にならず、Cookie は付かない
    c2 = _client()
    r = c2.post("/login", data={"token": "違うトークン"},
                headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303
    assert "ui_token=" not in r.headers.get("set-cookie", "")


def test_authed_non_ascii_cookie_no_500(monkeypatch):
    from starlette.requests import Request
    monkeypatch.setattr(main, "UI_TOKEN", "日本語トークン")
    scope = {"type": "http", "method": "GET", "path": "/",
             "headers": [(b"cookie", "ui_token=壊れた値".encode("utf-8"))]}
    # TypeError で落ちずに False を返す
    assert main.authed(Request(scope)) is False


def test_referer_with_path_matches_allowed_origin(monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_ORIGINS", ["http://proxy.example"])
    w = make_work()
    r = _post_job(_client(), w["id"],
                  headers={"Referer": "http://proxy.example/works/1"})
    assert r.status_code == 303


# --- Issue #14: ログイン失敗の表示・固定遅延・Cookie 派生値・Secure ---

def test_login_failure_redirects_with_message_and_no_cookie(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "test-secret")
    c = _client()
    r = c.post("/login", data={"token": "wrong"},
               headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?err=1"
    assert "ui_token=" not in r.headers.get("set-cookie", "")
    r = c.get("/login?err=1")
    assert r.status_code == 200
    assert "トークンが違います" in r.text


def test_login_cookie_is_derived_not_raw_token(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "test-secret")
    c = _client()
    r = c.post("/login", data={"token": "test-secret"},
               headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303
    cookie = r.headers["set-cookie"]
    assert "test-secret" not in cookie
    assert main._session_value() in cookie
    # 派生値の Cookie では画面が開く
    assert c.get("/", follow_redirects=False).status_code == 200
    # 旧形式（生トークン）の Cookie は受理しない
    c2 = _client()
    c2.cookies.set("ui_token", "test-secret")
    r = c2.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_login_cookie_invalidated_when_token_changes(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "token-A")
    c = _client()
    c.post("/login", data={"token": "token-A"},
           headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert c.get("/", follow_redirects=False).status_code == 200
    monkeypatch.setattr(main, "UI_TOKEN", "token-B")
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_login_cookie_secure_only_behind_https_proxy(monkeypatch):
    monkeypatch.setattr(main, "UI_TOKEN", "test-secret")
    c = _client()
    r = c.post("/login", data={"token": "test-secret"},
               headers={"Origin": "http://testserver",
                        "X-Forwarded-Proto": "https"}, follow_redirects=False)
    assert "Secure" in r.headers["set-cookie"]
    c2 = _client()
    r = c2.post("/login", data={"token": "test-secret"},
                headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert "Secure" not in r.headers["set-cookie"]


def test_login_failure_delay_is_async_sleep(monkeypatch):
    import asyncio

    monkeypatch.setattr(main, "UI_TOKEN", "test-secret")
    slept = []

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    c = _client()
    r = c.post("/login", data={"token": "wrong"},
               headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303
    assert slept == [main.LOGIN_FAIL_DELAY_SEC]
    # 成功時は遅延しない
    slept.clear()
    r = c.post("/login", data={"token": "test-secret"},
               headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303
    assert slept == []
