"""入力の上限計算で、設定値とローカルサーバーの n_ctx の小さい方を使う（#73 段階2）。"""
import pytest

import db
import llm
import pipeline


@pytest.fixture(autouse=True)
def _restore_settings():
    before = db.q("SELECT key, value FROM settings")
    yield
    db.run("DELETE FROM settings")
    for r in before:
        db.run("INSERT INTO settings(key, value) VALUES(?,?)", (r["key"], r["value"]))


def _slots(monkeypatch, value):
    monkeypatch.setattr(llm, "slots_status", lambda nonblocking=False: value)


def test_smaller_server_context_limits_input_budget(monkeypatch):
    db.set_setting("ctx_window", "262144")
    _slots(monkeypatch, {"n_ctx": 32768})
    assert pipeline.effective_ctx_window() == 32768
    assert pipeline.ctx_budget_chars() == 32768 // 2
    assert pipeline.tail_chars() == max(800, min(6000, 32768 // 24))


def test_larger_server_context_keeps_setting(monkeypatch):
    db.set_setting("ctx_window", "65536")
    _slots(monkeypatch, {"n_ctx": 262144})
    assert pipeline.effective_ctx_window() == 65536
    assert pipeline.ctx_budget_chars() == 65536 // 2


def test_probe_failure_falls_back_to_setting(monkeypatch):
    db.set_setting("ctx_window", "65536")
    for value in (None, {"n_ctx": 0}):
        _slots(monkeypatch, value)
        assert pipeline.effective_ctx_window() == 65536

    def boom(nonblocking=False):
        raise RuntimeError("down")
    monkeypatch.setattr(llm, "slots_status", boom)
    assert pipeline.ctx_budget_chars() == 65536 // 2


def test_explicit_revise_context_is_also_capped(monkeypatch):
    db.set_setting("ctx_window", "65536")
    _slots(monkeypatch, {"n_ctx": 20000})
    assert pipeline.ctx_budget_chars(524288) == 10000
