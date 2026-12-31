"""#73 段階1：llm.chat 1回ごとの計測ログ（llm_calls.jsonl）のテスト。

- 呼び出しごとに1行追記され、phase・モデル・入力字数・トークン数・時間が残ること
- usage の cached_tokens、無ければ timings.cache_n を拾うこと
- 失敗した呼び出しも ok=false で残り、例外はそのまま伝わること
- LLM_CALL_LOG=0 で記録しないこと
- 記録先に書けなくても生成結果は変わらないこと
- ストリーミングで最初のトークンまでの秒数と finish_reason が残ること
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import llm
import pytest


@pytest.fixture
def log_path(tmp_path, monkeypatch):
    p = tmp_path / "llm_calls.jsonl"
    monkeypatch.setenv("LLM_CALL_LOG", str(p))
    return p


def _rows(p):
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]


def test_mock_call_is_logged(log_path):
    out = llm.chat("auto", "システム", "ユーザー", phase="第1章 本文を生成中")
    assert out
    rows = _rows(log_path)
    assert len(rows) == 1
    r = rows[0]
    assert r["phase"] == "第1章 本文を生成中"
    assert r["provider"] == "mock"
    assert r["input_chars"] == len("システム") + len("ユーザー")
    assert r["prompt_tokens"] == 1200
    assert r["completion_tokens"] == 800
    assert r["reasoning_tokens"] == 35
    assert r["ok"] is True
    assert isinstance(r["total_s"], (int, float))
    llm.chat("auto", "a", "b")
    assert len(_rows(log_path)) == 2  # 追記される


def test_disabled_by_env(tmp_path, monkeypatch):
    p = tmp_path / "off.jsonl"
    monkeypatch.setenv("LLM_CALL_LOG", "0")
    llm.chat("auto", "s", "u")
    assert not p.exists()
    assert llm.call_log_path() == ""


def test_log_write_failure_does_not_break_generation(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("LLM_CALL_LOG", str(blocker / "sub" / "log.jsonl"))
    assert llm.chat("auto", "s", "u")


def _local(monkeypatch):
    monkeypatch.setattr(llm, "MOCK", False)
    monkeypatch.setattr(llm, "base_url", lambda: "http://stub")
    monkeypatch.setattr(llm.providers, "active_provider_id", lambda: "local")


def test_usage_details_and_finish_reason(log_path, monkeypatch):
    _local(monkeypatch)
    j = {"model": "qwen", "choices": [{"message": {"content": "本文"}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 3000, "completion_tokens": 900,
                   "prompt_tokens_details": {"cached_tokens": 2500},
                   "completion_tokens_details": {"reasoning_tokens": 300}}}
    monkeypatch.setattr(llm, "_transport_local", lambda *a, **k: j)
    monkeypatch.setitem(llm._TRANSPORTS, "local", llm._transport_local)
    assert llm.chat("auto", "s", "u", phase="第2章 要約を作成中") == "本文"
    r = _rows(log_path)[0]
    assert r["model"] == "qwen"
    assert r["prompt_tokens"] == 3000
    assert r["cached_tokens"] == 2500
    assert r["completion_tokens"] == 900
    assert r["reasoning_tokens"] == 300
    assert r["finish_reason"] == "stop"
    assert r["estimated"] is False
    assert r["ttft_s"] is None  # 一括応答では最初のトークン時刻が分からない


def test_cached_tokens_from_timings_and_estimate(log_path, monkeypatch):
    _local(monkeypatch)
    j = {"model": "m", "choices": [{"message": {"content": "本文"}}],
         "timings": {"cache_n": 1234}, "_stream": {"chunks": 50, "finish_reason": "length"}}
    monkeypatch.setitem(llm._TRANSPORTS, "local", lambda *a, **k: j)
    llm.chat("auto", "あい", "うえおか", phase="x")
    r = _rows(log_path)[0]
    assert r["cached_tokens"] == 1234
    assert r["estimated"] is True
    assert r["prompt_tokens"] == round(6 / 1.5)
    assert r["completion_tokens"] == 50
    assert r["finish_reason"] == "length"


def test_failed_call_is_logged_and_reraised(log_path, monkeypatch):
    _local(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("だめ")

    monkeypatch.setitem(llm._TRANSPORTS, "local", boom)
    with pytest.raises(RuntimeError):
        llm.chat("auto", "s", "u", phase="失敗")
    r = _rows(log_path)[0]
    assert r["ok"] is False
    assert r["error"] == "RuntimeError"
    assert r["phase"] == "失敗"


class _SSE(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunks = [
            {"choices": [{"delta": {"reasoning_content": "考え"}}]},
            {"choices": [{"delta": {"content": "本文です"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                       "prompt_tokens_details": {"cached_tokens": 80}}},
        ]
        import time
        time.sleep(0.05)
        for c in chunks:
            self.wfile.write(("data: " + json.dumps(c, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")


def test_streaming_ttft_and_finish_reason(log_path, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SSE)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setattr(llm, "MOCK", False)
        monkeypatch.setattr(llm, "base_url", lambda: f"http://127.0.0.1:{srv.server_port}")
        monkeypatch.setattr(llm.providers, "active_provider_id", lambda: "local")
        monkeypatch.setattr(llm.providers, "external_active", lambda: False)
        assert llm.chat("auto", "s", "u", phase="stream") == "本文です"
    finally:
        srv.shutdown()
    r = _rows(log_path)[0]
    assert r["ok"] is True
    assert r["ttft_s"] is not None and r["ttft_s"] >= 0.04
    assert r["ttft_s"] <= r["total_s"]
    assert r["finish_reason"] == "stop"
    assert r["cached_tokens"] == 80
    assert r["prompt_tokens"] == 100
