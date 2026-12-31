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
