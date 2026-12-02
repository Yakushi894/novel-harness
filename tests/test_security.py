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
