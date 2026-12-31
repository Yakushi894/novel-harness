"""#6：推論サーバー通信断リトライ（llm.chat 全体を覆う再試行）のテスト。

#144：ループ検出時の作り直し（loop_retry_max）と、失敗時の計測ログもここで見る。
"""
import json

import httpx
import llm
import pytest
from test_external_provider import FakeResp, _install, _sse


def _ok_j(text="応答本文"):
    return {"model": "m",
            "choices": [{"message": {"content": text, "reasoning_content": ""}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def _req():
    return httpx.Request("POST", "http://stub/v1/chat/completions")


@pytest.fixture(autouse=True)
def _no_mock(monkeypatch):
    monkeypatch.setattr(llm, "MOCK", False)
    monkeypatch.setattr(llm, "base_url", lambda: "http://stub")
    monkeypatch.setattr(llm, "retry_wait", lambda attempt: 0)
    llm.RETRY_NOTICE.set(None)
    llm.LOOP_RETRY_NOTICE.set(None)
    llm.CANCEL_CHECK.set(None)
    llm.USAGE_SINK.set(None)


def _unsupported(payload, model, max_tokens, timeout_s, progress=None):
    raise llm._StreamUnsupported("no stream")


def test_retry_on_connect_error(monkeypatch):
    calls = {"once": 0}
    notices = []

    def once(payload, timeout_s):
        calls["once"] += 1
        if calls["once"] == 1:
            raise httpx.ConnectError("refused", request=_req())
        return _ok_j()

    monkeypatch.setattr(llm, "_chat_streaming", _unsupported)
    monkeypatch.setattr(llm, "_chat_once", once)
    llm.RETRY_NOTICE.set(lambda a, t, w, c, p: notices.append((a, t, w, c, p)))
    assert llm.chat("m", "sys", "user", phase="第1章 本文を生成中") == "応答本文"
    assert calls["once"] == 2
    assert len(notices) == 1 and notices[0][0] == 1 and notices[0][4] == "第1章 本文を生成中"


def test_retry_on_503_and_no_retry_on_400(monkeypatch):
    calls = {"once": 0}

    def once503(payload, timeout_s):
        calls["once"] += 1
        if calls["once"] == 1:
            raise httpx.HTTPStatusError("err", request=_req(),
                                        response=httpx.Response(503, request=_req()))
        return _ok_j()

    monkeypatch.setattr(llm, "_chat_streaming", _unsupported)
    monkeypatch.setattr(llm, "_chat_once", once503)
    assert llm.chat("m", "sys", "user") == "応答本文"
    assert calls["once"] == 2

    def once400(payload, timeout_s):
        calls["once"] += 1
        raise httpx.HTTPStatusError("err", request=_req(),
                                    response=httpx.Response(400, request=_req()))

    calls["once"] = 0
    monkeypatch.setattr(llm, "_chat_once", once400)
    with pytest.raises(httpx.HTTPStatusError):
        llm.chat("m", "sys", "user")
    assert calls["once"] == 1


def test_no_retry_on_timeout(monkeypatch):
    calls = {"once": 0}

    def once(payload, timeout_s):
        calls["once"] += 1
        raise httpx.ReadTimeout("slow", request=_req())

    monkeypatch.setattr(llm, "_chat_streaming", _unsupported)
    monkeypatch.setattr(llm, "_chat_once", once)
    with pytest.raises(httpx.ReadTimeout):
        llm.chat("m", "sys", "user")
    assert calls["once"] == 1


def test_no_retry_on_loop_detected(monkeypatch):
    """通信断リトライはループを再試行しない。loop_retry_max=0 なら作り直しもしない。"""
    calls = {"stream": 0}

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        raise llm.LoopDetectedError("本文", {"unit": "x", "repeats": 6, "chars": 10}, "b", "")

    monkeypatch.setattr(llm, "loop_retry_max", lambda: 0)
    monkeypatch.setattr(llm, "_chat_streaming", stream)
    with pytest.raises(llm.LoopDetectedError):
        llm.chat("m", "sys", "user")
    assert calls["stream"] == 1


def _loop_err(where="本文", content="ループ本文", think=""):
    return llm.LoopDetectedError(where, {"rule": "A", "unit": "x", "repeats": 6, "chars": 10},
                                 content, think)


def test_loop_retry_succeeds_on_second_attempt(monkeypatch):
    calls = {"stream": 0}
    notices = []

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        if calls["stream"] == 1:
            raise _loop_err()
        return _ok_j()

    monkeypatch.setattr(llm, "loop_retry_max", lambda: 1)
    monkeypatch.setattr(llm, "_chat_streaming", stream)
    llm.LOOP_RETRY_NOTICE.set(lambda a, t, p: notices.append((a, t, p)))
    assert llm.chat("m", "sys", "user", phase="第1章 本文を生成中") == "応答本文"
    assert calls["stream"] == 2
    assert notices == [(1, 1, "第1章 本文を生成中")]


def test_loop_retry_exhausted_raises(monkeypatch):
    calls = {"stream": 0}

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        raise _loop_err(content=f"失敗{calls['stream']}")

    monkeypatch.setattr(llm, "loop_retry_max", lambda: 1)
    monkeypatch.setattr(llm, "_chat_streaming", stream)
    with pytest.raises(llm.LoopDetectedError) as ei:
        llm.chat("m", "sys", "user")
    assert calls["stream"] == 2  # 初回 + 作り直し1回
    assert ei.value.content_text == "失敗2"  # 最終失敗の内容を残す


def test_loop_retry_max_zero_disables(monkeypatch):
    calls = {"stream": 0}

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        raise _loop_err()

    monkeypatch.setattr(llm, "loop_retry_max", lambda: 0)
    monkeypatch.setattr(llm, "_chat_streaming", stream)
    with pytest.raises(llm.LoopDetectedError):
        llm.chat("m", "sys", "user")
    assert calls["stream"] == 1


def test_loop_retry_notice_text():
    import pipeline
    assert pipeline._loop_retry_notice_text(1, 1, "第1章 本文を生成中") == (
        "第1章 本文を生成中：ループを検出したため作り直し中（1/1）")
    assert "ループを検出したため作り直し中（1/1）" in pipeline._loop_retry_notice_text(1, 1, None)


def test_loop_then_other_failure_omits_loop_fields(log_path, monkeypatch):
    """1回目ループ → 2回目が別理由で失敗したとき、jsonl にループ項目を残さない。"""
    calls = {"stream": 0}

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        if calls["stream"] == 1:
            raise _loop_err()
        raise RuntimeError("作り直し中に失敗")

    monkeypatch.setattr(llm, "loop_retry_max", lambda: 1)
    monkeypatch.setattr(llm, "_chat_streaming", stream)
    with pytest.raises(RuntimeError):
        llm.chat("m", "sys", "user")
    r = _rows(log_path)[0]
    assert r["ok"] is False
    assert r["error"] == "RuntimeError"
    assert r["loop_retries"] == 1
    assert "loop_where" not in r
    assert "loop_rule" not in r
    assert "content_chars" not in r
    assert "thinking_chars" not in r


def test_loop_then_cancel_omits_loop_fields(log_path, monkeypatch):
    """1回目ループ → 2回目の生成中に停止したとき、ループ失敗として記録しない。"""
    calls = {"stream": 0}

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        if calls["stream"] == 1:
            raise _loop_err()
        raise llm.JobCancelledError("ユーザーにより停止されました")

    monkeypatch.setattr(llm, "loop_retry_max", lambda: 1)
    monkeypatch.setattr(llm, "_chat_streaming", stream)
    with pytest.raises(llm.JobCancelledError):
        llm.chat("m", "sys", "user")
    r = _rows(log_path)[0]
    assert r["error"] == "JobCancelledError"
    assert r["loop_retries"] == 1
    assert "loop_where" not in r


def test_job_cancelled_during_loop_retry_stops_immediately(monkeypatch):
    calls = {"stream": 0}

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        raise _loop_err()

    monkeypatch.setattr(llm, "loop_retry_max", lambda: 1)
    monkeypatch.setattr(llm, "_chat_streaming", stream)
    llm.CANCEL_CHECK.set(lambda: calls["stream"] >= 1)
    with pytest.raises(llm.JobCancelledError):
        llm.chat("m", "sys", "user")
    assert calls["stream"] == 1


def test_stream_interrupted_retried_with_chars(monkeypatch):
    calls = {"stream": 0}
    notices = []

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        if calls["stream"] == 1:
            raise llm._StreamInterrupted("中断", chars=1234)
        return _ok_j()

    monkeypatch.setattr(llm, "_chat_streaming", stream)
    llm.RETRY_NOTICE.set(lambda a, t, w, c, p: notices.append(c))
    assert llm.chat("m", "sys", "user") == "応答本文"
    assert calls["stream"] == 2
    assert notices == [1234]


def test_retry_exhaustion(monkeypatch):
    calls = {"once": 0}

    def once(payload, timeout_s):
        calls["once"] += 1
        raise httpx.ConnectError("refused", request=_req())

    monkeypatch.setattr(llm, "_chat_streaming", _unsupported)
    monkeypatch.setattr(llm, "_chat_once", once)
    with pytest.raises(httpx.ConnectError):
        llm.chat("m", "sys", "user")
    assert calls["once"] == 3  # 初回 + 既定リトライ2回


def test_cancel_during_retry_wait(monkeypatch):
    state = {"n": 0}

    def check():
        state["n"] += 1
        return state["n"] > 1

    llm.CANCEL_CHECK.set(check)
    monkeypatch.setattr(llm, "_chat_streaming", _unsupported)
    monkeypatch.setattr(llm, "_chat_once",
                        lambda p, t: (_ for _ in ()).throw(
                            httpx.ConnectError("refused", request=_req())))
    monkeypatch.setattr(llm, "retry_wait", lambda attempt: 60)
    with pytest.raises(llm.JobCancelledError):
        llm.chat("m", "sys", "user")


class _FakeResp:
    status_code = 200
    headers = {"content-type": "text/event-stream"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_lines(self):
        yield ('data: {"choices": [{"delta": {"content": "あ"}}],'
               ' "usage": {"prompt_tokens": 3, "completion_tokens": 2}}')
        raise httpx.ReadError("boom", request=_req())


class _FakeClient:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def stream(self, *a, **k):
        return _FakeResp()


def test_interrupted_stream_reports_partial_usage(monkeypatch):
    records = []
    llm.USAGE_SINK.set(records.append)
    monkeypatch.setattr(llm.httpx, "Client", _FakeClient)
    payload = {"model": "m", "messages": [{"role": "user", "content": "依頼文"}]}
    with pytest.raises(llm._StreamInterrupted) as ei:
        llm._chat_streaming(payload, "m", 100, 10.0)
    assert ei.value.chars == 1
    assert records and records[0]["completion_tokens"] == 2


def test_contextvars_isolation():
    """#8 項目4：llm のジョブ単位状態はコンテキストごとに独立する。"""
    import contextvars

    llm.LAST_THINKING.set("外側")
    seen = {}

    def inner():
        seen["initial"] = llm.LAST_THINKING.get()
        llm.LAST_THINKING.set("内側")
        seen["sink"] = llm.USAGE_SINK.get()

    contextvars.Context().run(inner)
    assert seen["initial"] == ""       # 別コンテキストでは既定値
    assert seen["sink"] is None
    assert llm.LAST_THINKING.get() == "外側"  # 外側は汚染されない


@pytest.mark.parametrize("exc", [
    httpx.UnsupportedProtocol("Request URL is missing an 'http://' or 'https://' protocol."),
    httpx.LocalProtocolError("Illegal header value"),
])
def test_no_retry_on_configuration_errors(monkeypatch, exc):
    """接続先 URL の書き間違いなど、待っても直らない失敗は再試行しない。"""
    calls = {"once": 0}
    notices = []

    def once(payload, timeout_s):
        calls["once"] += 1
        raise exc

    monkeypatch.setattr(llm, "_chat_streaming", _unsupported)
    monkeypatch.setattr(llm, "_chat_once", once)
    llm.RETRY_NOTICE.set(lambda a, t, w, c, p: notices.append(a))
    with pytest.raises(Exception):
        llm.chat("m", "sys", "user")
    assert calls["once"] == 1
    assert notices == []


def test_is_retryable_classification():
    assert llm._is_retryable(httpx.ConnectError("refused", request=_req()))
    assert llm._is_retryable(httpx.RemoteProtocolError("peer closed", request=_req()))
    assert not llm._is_retryable(httpx.UnsupportedProtocol("no scheme"))
    assert not llm._is_retryable(httpx.LocalProtocolError("bad header"))
    assert not llm._is_retryable(httpx.ReadTimeout("timeout", request=_req()))
    assert not llm._is_retryable(_loop_err())


_LOOP_SENT = "彼は扉の前で立ち止まり、深く息を吸ってから、静かにノブへ手を伸ばした。"
_LOOP_BODY = _LOOP_SENT * 20


def _rows(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _loop_chunks(text, field="content"):
    """ループする本文（または thinking）を 50 字ずつ流す SSE。"""
    chunks = []
    for i in range(0, len(text), 50):
        chunks.append({"choices": [{"delta": {field: text[i:i + 50]}}]})
    return FakeResp(200, _sse(*chunks))


def _ok_stream(text="回復した本文"):
    return FakeResp(200, _sse(
        {"choices": [{"delta": {"content": text}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 10, "completion_tokens": 8}}))


@pytest.fixture
def log_path(tmp_path, monkeypatch):
    p = tmp_path / "llm_calls.jsonl"
    monkeypatch.setenv("LLM_CALL_LOG", str(p))
    monkeypatch.setattr(llm.providers, "active_provider_id", lambda: "local")
    monkeypatch.setattr(llm.providers, "external_active", lambda: False)
    return p


def test_loop_failure_jsonl_has_tokens_and_where(log_path, monkeypatch):
    monkeypatch.setattr(llm, "loop_retry_max", lambda: 0)
    _install(monkeypatch, [_loop_chunks(_LOOP_BODY)])
    with pytest.raises(llm.LoopDetectedError) as ei:
        llm.chat("m", "sys", "user", phase="第2章 要約を作成中")
    assert ei.value.where == "本文"
    r = _rows(log_path)[0]
    assert r["ok"] is False
    assert r["error"] == "LoopDetectedError"
    assert r["loop_where"] == "本文"
    assert r["loop_rule"] == "A"
    assert r["content_chars"] == len(ei.value.content_text)
    assert r["thinking_chars"] == 0
    assert isinstance(r["completion_tokens"], int) and r["completion_tokens"] > 0
    assert r["loop_retries"] == 0


def test_thinking_loop_failure_jsonl_records_thinking(log_path, monkeypatch):
    monkeypatch.setattr(llm, "loop_retry_max", lambda: 0)
    _install(monkeypatch, [_loop_chunks(_LOOP_BODY, field="reasoning_content")])
    with pytest.raises(llm.LoopDetectedError) as ei:
        llm.chat("m", "sys", "user")
    assert ei.value.where == "thinking"
    r = _rows(log_path)[0]
    assert r["loop_where"] == "thinking"
    assert r["thinking_chars"] == len(ei.value.think_text)
    assert r["thinking_chars"] > 0
    assert isinstance(r["completion_tokens"], int) and r["completion_tokens"] > 0


def test_loop_retry_success_logs_discarded_tokens(log_path, monkeypatch):
    monkeypatch.setattr(llm, "loop_retry_max", lambda: 1)
    _install(monkeypatch, [_loop_chunks(_LOOP_BODY), _ok_stream()])
    assert llm.chat("m", "sys", "user") == "回復した本文"
    r = _rows(log_path)[0]
    assert r["ok"] is True
    assert r["loop_retries"] == 1
    assert r["completion_tokens"] == 8
    assert r["discarded_completion_tokens"] > 0
    assert "loop_where" not in r


def test_external_loop_failure_jsonl_records_partial(log_path, monkeypatch):
    import db
    from test_external_provider import _use

    monkeypatch.setattr(llm, "loop_retry_max", lambda: 0)
    try:
        _use("zai")
        monkeypatch.setattr(llm.providers, "active_provider_id", lambda: "zai")
        monkeypatch.setattr(llm.providers, "external_active", lambda: True)
        _install(monkeypatch, [_loop_chunks(_LOOP_BODY, field="reasoning_content")])
        with pytest.raises(llm.LoopDetectedError):
            llm.chat("auto", "s", "u", phase="第2章 要約を作成中")
        r = _rows(log_path)[0]
        assert r["ok"] is False
        assert r["loop_where"] == "thinking"
        assert isinstance(r["completion_tokens"], int) and r["completion_tokens"] > 0
        assert r["thinking_chars"] > 0
    finally:
        db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key IN "
               "('llm_provider', 'reasoning_budget_tokens')")
