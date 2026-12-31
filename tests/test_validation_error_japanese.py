"""フォームの入力が不正なとき、日本語の案内を返す（#116）。"""
from fastapi.testclient import TestClient

import main
from conftest import make_work

HTML = {"accept": "text/html,application/xhtml+xml"}


def test_form_validation_error_is_japanese_html():
    w = make_work()
    c = TestClient(main.app)
    for path, data in ((f"/works/{w['id']}/add_chapter", {"number": "abc"}),
                       (f"/works/{w['id']}/erotic_level", {"level": "abc"}),
                       (f"/works/{w['id']}/fanfic", {"fanfic": "abc"})):
        r = c.post(path, data=data, headers=HTML)
        assert r.status_code == 422, path
        assert "text/html" in r.headers["content-type"], path
        assert "入力が正しくありません" in r.text, path
        assert "Input should" not in r.text, path


def test_non_html_request_keeps_json():
    w = make_work()
    r = TestClient(main.app).post(f"/works/{w['id']}/add_chapter", data={"number": "abc"},
                                  headers={"accept": "application/json"})
    assert r.status_code == 422
    assert "detail" in r.json()


def test_create_work_validation_error_uses_japanese_label():
    import db
    before = len(db.q("SELECT id FROM works"))
    c = TestClient(main.app)
    r = c.post("/works", data={"title": "新しい作品", "num_chapters": "abc"}, headers=HTML)
    assert r.status_code == 422
    assert "text/html" in r.headers["content-type"]
    assert "入力が正しくありません" in r.text
    assert "対象の項目：章数" in r.text
    assert "数値の欄には数字を入れてください" in r.text
    assert "<div class='sidebar'>" in r.text  # ほかの画面と同じ共通レイアウト
    assert len(db.q("SELECT id FROM works")) == before


def test_non_numeric_error_does_not_mention_numbers():
    c = TestClient(main.app)
    r = c.post("/works", data={"request": "タイトルなし"}, headers=HTML)
    assert r.status_code == 422
    assert "対象の項目：タイトル" in r.text
    assert "必須の項目を入力してください" in r.text
    assert "数値の欄には数字を" not in r.text


def test_unknown_field_falls_back_to_escaped_name():
    assert main._validation_field_name({"loc": ("body", "custom_field")}) == "custom_field"
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request
    import asyncio

    req = Request({"type": "http", "method": "POST", "path": "/works",
                   "headers": [(b"accept", b"text/html")]})
    exc = RequestValidationError([{"type": "missing", "loc": ("body", "<x>&"), "msg": "bad"}])
    r = asyncio.run(main._validation_error(req, exc))
    assert r.status_code == 422
    html = r.body.decode()
    assert "&lt;x&gt;&amp;" in html
    assert "<x>&" not in html


def test_form_fetch_gets_japanese_plain_text():
    c = TestClient(main.app)
    r = c.post("/works", data={"title": "t", "num_chapters": "abc"},
               headers={"accept": "*/*"})
    assert r.status_code == 422
    assert r.headers["content-type"].startswith("text/plain")
    assert "対象の項目：章数" in r.text


def test_unauthenticated_login_error_does_not_show_works(monkeypatch):
    make_work()
    monkeypatch.setattr(main, "UI_TOKEN", "secret-token")
    r = TestClient(main.app).get("/login?err=abc", headers=HTML)
    assert r.status_code == 422
    assert "入力が正しくありません" in r.text
    assert "<div class='sidebar'>" not in r.text
