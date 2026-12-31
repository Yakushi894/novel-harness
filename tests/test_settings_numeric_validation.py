"""設定画面の数値欄：範囲外・数値でない値を保存しない（#114）。"""
from fastapi.testclient import TestClient

import db
import main
import pytest

@pytest.fixture(autouse=True)
def _restore():
    # 設定の保存は多くのキーを書き換えるので、設定テーブル全体を元に戻す
    before = db.q("SELECT key, value FROM settings")
    yield
    db.run("DELETE FROM settings")
    for r in before:
        db.run("INSERT INTO settings(key, value) VALUES(?,?)", (r["key"], r["value"]))


def _post(**data):
    return TestClient(main.app).post("/settings", data=data, follow_redirects=False)


def test_negative_and_zero_are_rejected():
    db.set_setting("ctx_window", "65536")
    for bad in ("-5", "0", "1.5", "abc", "inf"):
        r = _post(ctx_window=bad)
        assert r.status_code == 303
        assert "err=number" in r.headers["location"], bad
        assert db.get_setting("ctx_window") == "65536", bad


def test_valid_values_are_saved():
    r = _post(ctx_window="131072", temperature="0", reasoning_budget_tokens="0")
    assert r.status_code == 303
    assert "err=" not in r.headers["location"]
    assert db.get_setting("ctx_window") == "131072"
    assert db.get_setting("temperature") == "0"
    assert db.get_setting("reasoning_budget_tokens") == "0"


def test_negative_temperature_and_budget_are_rejected():
    db.set_setting("temperature", "0.8")
    db.set_setting("reasoning_budget_tokens", "0")
    r = _post(temperature="-1", reasoning_budget_tokens="-3")
    assert "err=number" in r.headers["location"]
    assert db.get_setting("temperature") == "0.8"
    assert db.get_setting("reasoning_budget_tokens") == "0"


def test_error_message_is_shown():
    html = TestClient(main.app).get("/settings?err=number").text
    assert "数値の設定に使えない値" in html
