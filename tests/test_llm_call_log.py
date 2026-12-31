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

import db
import httpx
import llm
import providers
import pytest
from test_external_provider import FakeResp, _install, _sse, _use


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


@pytest.mark.parametrize("value", ["0", "off", "false", "no"])
def test_disabled_by_env(tmp_path, monkeypatch, value):
    p = tmp_path / "llm_calls.jsonl"
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "harness.db"))
    monkeypatch.setattr(llm, "MOCK", True)

    # 既定の記録先なら書かれることを先に確かめる
    monkeypatch.delenv("LLM_CALL_LOG", raising=False)
    assert llm.call_log_path() == str(p)
    assert llm.chat("auto", "s", "u")
    assert len(_rows(p)) == 1
    p.unlink()

    monkeypatch.setenv("LLM_CALL_LOG", value)
    assert llm.call_log_path() == ""
    assert llm.chat("auto", "s", "u")
    assert not p.exists()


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


@pytest.fixture
def transport_env(monkeypatch):
    _local(monkeypatch)
    monkeypatch.setattr(providers, "external_active", lambda: False)
    monkeypatch.setattr(llm, "retry_max", lambda: 2)
    monkeypatch.setattr(llm, "_wait_before_retry", lambda s: None)
    tokens = []
    for cv in (llm.RETRY_NOTICE, llm.LOOP_RETRY_NOTICE, llm.CANCEL_CHECK, llm.USAGE_SINK,
               llm.TRUNCATION_NOTICE, llm.MODEL_OVERRIDE, llm.FALLBACK, llm.CONGESTION_NOTICE,
               llm.FALLBACK_NOTICE):
        tokens.append((cv, cv.set(None)))
    yield
    providers.unpin()
    for cv, token in reversed(tokens):
        cv.reset(token)


@pytest.mark.parametrize("retry_result", ["stream", "once", "connection_error"])
def test_retry_logs_ttft_and_tokens_of_same_attempt(log_path, transport_env, monkeypatch, retry_result):
    import time as real_time

    clock = {"now": 100.0}

    class Clock:
        def __getattr__(self, name):
            return getattr(real_time, name)

        def monotonic(self):
            return clock["now"]

    monkeypatch.setattr(llm, "time", Clock())

    class Timed(FakeResp):
        def __init__(self, events):
            super().__init__()
            self.events = events

        def iter_lines(self):
            for advance, item in self.events:
                clock["now"] += advance
                if isinstance(item, Exception):
                    raise item
                yield "data: " + json.dumps(item, ensure_ascii=False)

    interrupted = Timed([
        (2, {"choices": [{"delta": {"content": "途中"}}]}),
        (1, {"choices": [{"delta": {"content": "まで"}}]}),
        (1, httpx.ReadError("切断")),
    ])
    script = [interrupted]
    if retry_result == "stream":
        script.append(Timed([
            (5, {"choices": [{"delta": {"content": "成功"}}]}),
            (1, {"choices": [{"delta": {}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 100, "completion_tokens": 20}}),
        ]))
    elif retry_result == "once":
        script.append(FakeResp(400))
    else:
        monkeypatch.setattr(llm, "retry_max", lambda: 1)
        script.append(httpx.ReadTimeout("timeout"))
    _install(monkeypatch, script)
    if retry_result == "once":
        monkeypatch.setattr(llm, "_chat_once", lambda payload, timeout_s: {
            "model": "m", "choices": [{"message": {"content": "成功"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}})
    monkeypatch.setattr(llm, "_wait_before_retry", lambda s: clock.__setitem__("now", clock["now"] + 60))

    if retry_result == "connection_error":
        # 2回目も接続失敗で一括受信へ移り、そこでも失敗する
        def fail(payload, timeout_s):
            raise RuntimeError("失敗")
        monkeypatch.setattr(llm, "_chat_once", fail)
        with pytest.raises(RuntimeError):
            llm.chat("m", "s", "u")
    else:
        assert llm.chat("m", "s", "u") == "成功"

    rows = _rows(log_path)
    assert len(rows) == 1
    r = rows[0]
    assert r["attempts"] == 2
    if retry_result == "connection_error":
        # 最後に受信した応答と TTFT は、どちらも最初の（途中切断された）試行のもの
        assert r["ok"] is False
        assert r["completion_tokens"] == 2
        assert r["ttft_s"] == 2
        assert r["discarded_completion_tokens"] == 0
    else:
        assert r["ok"] is True
        assert r["prompt_tokens"] == 100
        assert r["completion_tokens"] == 20
        assert r["discarded_completion_tokens"] == 2
        assert r["ttft_s"] == (5 if retry_result == "stream" else None)
        assert r["total_s"] >= 64


@pytest.mark.parametrize("response", [
    {"choices": [{"message": {"content": "本文です", "reasoning_content": "考え"}}]},
    {"choices": [{"message": {"content": "本文です"}}], "usage": {"prompt_tokens": 30}},
    {"choices": [{"message": {"content": "本文です"}}], "usage": {"prompt_tokens": 0, "completion_tokens": 0}},
    {"choices": [{"message": {"content": "本文です"}}], "usage": {"completion_tokens": 7}},
    {"choices": [{"message": {"content": "本文です"}}], "usage": {"prompt_tokens": 30},
     "_stream": {"chunks": 4}},
    {"choices": [], "usage": {"completion_tokens": 3}},
])
def test_token_estimates_match_reported_usage(log_path, monkeypatch, response):
    start = llm._call_log_start("x", "あい", "うえおか")
    reported = []
    token = llm.USAGE_SINK.set(reported.append)
    try:
        llm._report_usage(response, 100, req_chars=6)
    finally:
        llm.USAGE_SINK.reset(token)
        llm._call_log_finish(start, "m", True)
    r = _rows(log_path)[0]
    for key in ("prompt_tokens", "completion_tokens", "estimated"):
        assert r[key] == reported[0][key]


def test_non_streaming_call_without_usage_estimates_both(log_path, transport_env, monkeypatch):
    def unsupported(*a, **k):
        raise llm._StreamUnsupported("no stream")

    monkeypatch.setattr(llm, "_chat_streaming", unsupported)
    monkeypatch.setattr(llm, "_chat_once", lambda payload, timeout_s: {
        "choices": [{"message": {"content": "本文です", "reasoning_content": "考え"},
                     "finish_reason": "stop"}]})
    assert llm.chat("m", "あい", "うえおか") == "本文です"
    r = _rows(log_path)[0]
    assert r["prompt_tokens"] == round(6 / 1.5)
    assert r["completion_tokens"] == round(6 / 1.5)
    assert r["estimated"] is True


def test_log_rotation_keeps_bounded_files(log_path, monkeypatch):
    monkeypatch.setattr(llm, "MOCK", True)
    monkeypatch.setattr(llm, "_CALL_LOG_MAX_BYTES", 1500)
    for i in range(30):
        llm.chat("auto", "s", "u", phase=f"phase-{i}")
        assert len(list(log_path.parent.glob("llm_calls.jsonl*"))) <= 4
    from pathlib import Path
    files = [log_path] + [Path(f"{log_path}.{i}") for i in range(1, 4)]
    assert all(p.exists() for p in files)
    assert sorted(p.name for p in log_path.parent.glob("llm_calls.jsonl*")) == sorted(p.name for p in files)
    phases = []
    for p in reversed(files):
        assert p.stat().st_size <= 1500
        phases.extend(int(r["phase"].split("-")[1]) for r in _rows(p))
    assert phases[-1] == 29
    assert phases[0] > 0  # 古いものは削除される
    assert phases == list(range(phases[0], 30))  # 行が壊れず、順番も保たれる


def test_external_fallback_logs_switched_model(log_path, transport_env, monkeypatch):
    try:
        _use("zai")
        monkeypatch.setattr(providers, "active_provider_id", lambda: "zai")
        monkeypatch.setattr(providers, "congestion_retry_max", lambda pid: 0)
        busy = FakeResp(429, body=json.dumps({"error": {"code": "1305", "message": "busy"}}).encode())
        ok = FakeResp(200, _sse(
            {"choices": [{"delta": {"content": "切り替え先"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]}))
        calls = _install(monkeypatch, [busy, ok])
        assert llm.chat("auto", "s", "u") == "切り替え先"
        r = _rows(log_path)[0]
        assert [c["json"]["model"] for c in calls] == ["glm-4.7-flash", "glm-4.5-flash"]
        assert r["provider"] == "zai"
        assert r["model"] == "glm-4.5-flash"
        assert r["attempts"] == 2
        assert r["ok"] is True
        assert r["ttft_s"] is not None
    finally:
        db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key IN "
               "('llm_provider', 'reasoning_budget_tokens')")
        db.run("DELETE FROM live_state WHERE key LIKE 'popup:%' OR key='live:effective_model'")


class _LoopSSE(_SSE):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        c = {"choices": [{"delta": {"reasoning_content": "この文は直したほうがよいか、もう一度考える。"}}]}
        line = ("data: " + json.dumps(c, ensure_ascii=False) + "\n\n").encode()
        try:
            for _ in range(200):
                self.wfile.write(line)
                self.wfile.flush()
        except OSError:
            pass  # ループ検出で切断された


def test_loop_failure_keeps_token_counts(log_path, transport_env, monkeypatch):
    """ループ検出で止めた呼び出しも、止めた時点までの生成量を記録する（#144）。"""
    monkeypatch.setattr(llm, "loop_retry_max", lambda: 0)  # 作り直しなしで1回分の記録を見る
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _LoopSSE)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(llm, "base_url", lambda: f"http://127.0.0.1:{srv.server_port}")
        with pytest.raises(llm.LoopDetectedError):
            llm.chat("auto", "s", "u" * 30, phase="第1章 2次修正中")
    finally:
        srv.shutdown()
    rows = _rows(log_path)
    assert len(rows) == 1
    r = rows[0]
    assert r["ok"] is False and r["error"] == "LoopDetectedError"
    assert r["estimated"] is True
    assert r["completion_tokens"] > 0
    assert r["prompt_tokens"] > 0
    assert r["discarded_completion_tokens"] == 0
