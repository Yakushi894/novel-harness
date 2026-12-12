"""画面表示用の推論サーバー確認（/v1/models・/slots）が、サーバーの応答待ちで
ページを止めないこと（前回の値をすぐ返し、裏で取り直す）のテスト。実通信はしない。"""
import threading
import time

import httpx
import pytest

import db
import llm


@pytest.fixture
def slow_server(monkeypatch):
    monkeypatch.setattr(llm, "MOCK", False)
    db.set_setting("strata_base_url", "http://127.0.0.1:9")
    gate = threading.Event()
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        gate.wait(5)  # 推論サーバーが長いプロンプトを読み込み中で応答しない状況
        if url.endswith("/slots"):
            return httpx.Response(200, request=httpx.Request("GET", url),
                                  json=[{"n_ctx": 262144, "n_prompt_tokens": 9, "is_processing": True}])
        return httpx.Response(200, request=httpx.Request("GET", url), json={"data": [{"id": "new-model"}]})

    monkeypatch.setattr(llm.httpx, "get", fake_get)
    for c in (llm._MODEL_CACHE, llm._SLOTS_CACHE):
        monkeypatch.setitem(c, "busy", False)
    yield gate, calls
    gate.set()
    db.set_setting("strata_base_url", "")


def _wait(cond, t=3):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_nonblocking_returns_stale_value_immediately(slow_server, monkeypatch):
    gate, calls = slow_server
    monkeypatch.setitem(llm._MODEL_CACHE, "at", 1.0)  # 古い控え
    monkeypatch.setitem(llm._MODEL_CACHE, "value", "old-model")
    t0 = time.time()
    assert llm.loaded_model(nonblocking=True) == "old-model"
    assert llm.loaded_model(nonblocking=True) == "old-model"
    assert time.time() - t0 < 0.5  # 応答を待たない
    assert _wait(lambda: len(calls) >= 1)
    time.sleep(0.1)
    assert len(calls) == 1  # 取り直しは1本だけ
    gate.set()
    assert _wait(lambda: llm._MODEL_CACHE["value"] == "new-model")
    assert llm.loaded_model(nonblocking=True) == "new-model"


def test_slots_nonblocking(slow_server, monkeypatch):
    gate, calls = slow_server
    monkeypatch.setitem(llm._SLOTS_CACHE, "at", 1.0)
    monkeypatch.setitem(llm._SLOTS_CACHE, "value", None)
    t0 = time.time()
    assert llm.slots_status(nonblocking=True) is None
    assert time.time() - t0 < 0.5
    gate.set()
    assert _wait(lambda: (llm._SLOTS_CACHE["value"] or {}).get("n_ctx") == 262144)


def test_blocking_default_still_checks_now(slow_server, monkeypatch):
    """モデル切替の検知など（既定の呼び方）は、その場で確かめる。"""
    gate, calls = slow_server
    monkeypatch.setitem(llm._MODEL_CACHE, "at", 1.0)
    monkeypatch.setitem(llm._MODEL_CACHE, "value", "old-model")
    gate.set()
    assert llm.loaded_model() == "new-model"


def test_first_check_is_synchronous(slow_server, monkeypatch):
    """一度も確かめていない（起動直後）ときは、画面用でもその場で確かめる。"""
    gate, calls = slow_server
    monkeypatch.setitem(llm._MODEL_CACHE, "at", 0.0)
    monkeypatch.setitem(llm._MODEL_CACHE, "value", None)
    gate.set()
    assert llm.loaded_model(nonblocking=True) == "new-model"
