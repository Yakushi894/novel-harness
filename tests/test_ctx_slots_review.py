"""#140 レビュー対応：ctx=0 の扱い、/slots を待たない確認、モデル切替時のキャッシュ無効化。"""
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


def test_zero_context_falls_back_to_setting(monkeypatch):
    db.set_setting("ctx_window", "65536")
    monkeypatch.setattr(llm, "slots_status", lambda nonblocking=False: {"n_ctx": 262144})
    assert pipeline.effective_ctx_window(0) == 65536
    assert pipeline.ctx_budget_chars(0) == 65536 // 2


def test_zero_context_is_still_capped_by_smaller_server(monkeypatch):
    db.set_setting("ctx_window", "65536")
    monkeypatch.setattr(llm, "slots_status", lambda nonblocking=False: {"n_ctx": 20000})
    assert pipeline.effective_ctx_window(0) == 20000


def test_budget_uses_nonblocking_slots_lookup(monkeypatch):
    seen = []

    def fake(nonblocking=False):
        seen.append(nonblocking)
        return {"n_ctx": 32768}

    monkeypatch.setattr(llm, "slots_status", fake)
    db.set_setting("ctx_window", "262144")
    assert pipeline.effective_ctx_window() == 32768
    pipeline.tail_chars()
    assert seen and all(seen)


def test_invalidate_slots_cache_forces_refresh():
    llm._SLOTS_CACHE.update(at=10**12, value={"n_ctx": 1234})
    llm.invalidate_slots_cache()
    assert llm._SLOTS_CACHE["at"] == 0.0
    assert llm._SLOTS_CACHE["value"] is None


def test_revise_after_model_switch_invalidates_slots_cache(monkeypatch):
    from conftest import make_work
    w = make_work()
    calls = []
    monkeypatch.setattr(llm, "invalidate_slots_cache", lambda: calls.append(1))
    # 対象の章が無ければ、キャッシュ無効化の直後に戻る
    pipeline.revise_chapters({"id": 0}, dict(w), [], model_changed=True)
    assert calls == [1]
    pipeline.revise_chapters({"id": 0}, dict(w), [], model_changed=False)
    assert calls == [1]


def test_mock_default_slots_context_caps_revise_budget():
    # MOCK の /slots は既定で n_ctx=262144。2次修正用の 524288 はここで絞られる
    db.set_setting("ctx_window", "262144")
    db.set_setting("ctx_window_revise", "524288")
    assert pipeline.ctx_budget_chars(pipeline.ctx_window_revise()) == min(240000, 262144 // 2)
