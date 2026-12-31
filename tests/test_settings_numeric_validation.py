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
        assert r.headers["location"] == "/settings?err=number_ctx_window", bad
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
    assert "number_temperature" in r.headers["location"]
    assert "number_reasoning_budget_tokens" in r.headers["location"]
    assert db.get_setting("temperature") == "0.8"
    assert db.get_setting("reasoning_budget_tokens") == "0"


def test_error_message_is_shown():
    html = TestClient(main.app).get("/settings?err=number").text
    assert "数値の設定に使えない値" in html


_TOKEN_KEYS = ("max_tokens_outline", "max_tokens_design", "max_tokens_chapter",
               "max_tokens_summary", "max_tokens_revise")


@pytest.mark.parametrize("bad", ["-5", "0", "1_000", "abc"])
def test_invalid_context_does_not_reallocate_tokens(bad):
    db.set_setting("ctx_window", "65536")
    for i, k in enumerate(_TOKEN_KEYS):
        db.set_setting(k, str(8000 + i))
    r = _post(ctx_window=bad)
    assert r.status_code == 303
    assert db.get_setting("ctx_window") == "65536"
    for i, k in enumerate(_TOKEN_KEYS):
        assert db.get_setting(k) == str(8000 + i), k

    # 一緒に送った手入力の Max Tokens も、自動再配置で消えない
    r = _post(ctx_window=bad, max_tokens_outline="9000")
    assert db.get_setting("max_tokens_outline") == "9000"


def test_valid_context_still_reallocates_tokens():
    import pipeline
    db.set_setting("ctx_window", "65536")
    r = _post(ctx_window="131072")
    assert r.status_code == 303
    alloc = pipeline.allocate_tokens(131072)
    assert db.get_setting("max_tokens_outline") == str(alloc["max_tokens_outline"])


@pytest.mark.parametrize("key", ["ctx_window", "ctx_window_revise", "max_tokens_outline",
                                 "reasoning_budget_tokens", "llm_retry_wait_1"])
def test_underscores_are_rejected(key):
    db.set_setting(key, "100")
    r = _post(**{key: "1_000"})
    assert r.headers["location"] == f"/settings?err=number_{key}"
    assert db.get_setting(key) == "100"


def test_temperature_range():
    for good in ("0", "0.8", "2", "2.0"):
        r = _post(temperature=good)
        assert "err=" not in r.headers["location"], good
        assert db.get_setting("temperature") == good
    for bad in ("-0.1", "2.01", "3", "nan", "inf", "0_1"):
        r = _post(temperature=bad)
        assert r.headers["location"] == "/settings?err=number_temperature", bad
        assert db.get_setting("temperature") == "2.0"


def test_reasoning_budget_empty_keeps_value_and_zero_is_saved():
    db.run("DELETE FROM settings WHERE key='reasoning_budget_tokens'")
    _post(reasoning_budget_tokens="")
    assert db.get_setting("reasoning_budget_tokens", None) is None
    db.set_setting("reasoning_budget_tokens", "2048")
    _post(reasoning_budget_tokens="")
    assert db.get_setting("reasoning_budget_tokens") == "2048"
    _post(reasoning_budget_tokens="0")
    assert db.get_setting("reasoning_budget_tokens") == "0"


@pytest.mark.parametrize("key,good,bad", [
    ("term_check_max", ["1", "20"], ["0", "21", "abc", "1.5"]),
    ("llm_retry_max", ["0", "3"], ["-1", "abc", "1_0"]),
    ("loop_retry_max", ["0", "2"], ["-1", "abc", "1_0"]),
    ("llm_retry_wait_1", ["0", "60"], ["-1", "1.5", "x"]),
    ("llm_retry_wait_2", ["0", "300"], ["-10", "inf"]),
])
def test_term_check_and_retry_settings(key, good, bad):
    for v in good:
        r = _post(**{key: v})
        assert r.status_code == 303
        assert "err=" not in r.headers["location"], v
        assert db.get_setting(key) == v
    last = good[-1]
    for v in bad:
        r = _post(**{key: v})
        assert r.headers["location"] == f"/settings?err=number_{key}", v
        assert db.get_setting(key) == last


def test_empty_retry_settings_still_reset_to_default():
    import llm
    db.set_setting("llm_retry_max", "5")
    db.set_setting("term_check_max", "7")
    r = _post(llm_retry_max="", term_check_max="")
    assert "err=" not in r.headers["location"]
    assert db.get_setting("llm_retry_max") == ""
    assert llm.retry_max() == 2
    assert db.get_setting("term_check_max") == "7"


def test_error_names_each_bad_field():
    r = _post(ctx_window="-5", temperature="3", term_check_max="99")
    html = TestClient(main.app).get(r.headers["location"]).text
    assert "「Context Window」は1以上の整数" in html
    assert "「Temperature」は0〜2の数値" in html
    assert "「用語チェック：1回に調べる語の上限」は1〜20の整数" in html
