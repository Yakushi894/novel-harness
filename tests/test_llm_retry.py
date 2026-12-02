"""#6：推論サーバー通信断リトライ（llm.chat 全体を覆う再試行）のテスト。"""
import httpx
import llm
import pytest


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
    calls = {"stream": 0}

    def stream(payload, model, max_tokens, timeout_s, progress=None):
        calls["stream"] += 1
        raise llm.LoopDetectedError("本文", {"unit": "x", "repeats": 6, "chars": 10}, "b", "")

    monkeypatch.setattr(llm, "_chat_streaming", stream)
    with pytest.raises(llm.LoopDetectedError):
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
