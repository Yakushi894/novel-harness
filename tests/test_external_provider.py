"""#41 PR ②：外部の接続先（Z.ai・さくら）の送受信・頭打ち・表示のテスト。

実キー・実通信は使わない。llm.httpx.Client を偽物に差し替え、SSE の行や
エラー応答を台本どおりに返す。共有テスト DB の設定は各テストの後に消す。
"""
import json

import httpx
import pytest

import db
import llm
import providers

KEY = "sk-test-not-a-real-key-41"


def _clear():
    db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key IN "
           "('llm_provider', 'reasoning_budget_tokens')")


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _clear()
    monkeypatch.setattr(llm, "MOCK", False)
    monkeypatch.setattr(llm, "retry_wait", lambda attempt: 0)
    for cv in (llm.RETRY_NOTICE, llm.LOOP_RETRY_NOTICE, llm.CANCEL_CHECK, llm.USAGE_SINK,
               llm.TRUNCATION_NOTICE, llm.MODEL_OVERRIDE, llm.FALLBACK, llm.CONGESTION_NOTICE,
               llm.FALLBACK_NOTICE):
        cv.set(None)
    providers.unpin()
    yield
    _clear()


def _use(pid="zai", model=None):
    db.set_setting("llm_provider", pid)
    db.set_setting(f"prov:{pid}:consent", "1")
    db.set_setting(f"prov:{pid}:api_key", KEY)
    if pid == "sakura":
        # ④ で、さくらの従量課金プラン（既定）は課金ガードの対象になったため、送受信を見る
        # テストでは無償プランにする（課金ガードは tests/test_billing_guard.py で確かめる）
        db.set_setting("prov:sakura:plan", "free")
    if model:
        db.set_setting(f"prov:{pid}:model", model)


# --- 偽の httpx.Client ----------------------------------------------------

class FakeResp:
    def __init__(self, status=200, lines=(), body=b"", ctype="text/event-stream"):
        self.status_code = status
        self.headers = {"content-type": ctype}
        self._lines = list(lines)
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body

    def iter_lines(self):
        for ln in self._lines:
            if isinstance(ln, Exception):
                raise ln
            yield ln


def _sse(*chunks):
    return [f"data: {json.dumps(c, ensure_ascii=False)}" for c in chunks] + ["data: [DONE]"]


def _install(monkeypatch, script):
    calls = []

    class FakeClient:
        def __init__(self, timeout=None, **kw):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, method, url, headers=None, json=None):
            calls.append({"url": url, "headers": headers, "json": json})
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    monkeypatch.setattr(llm.httpx, "Client", FakeClient)

    def no_once(*a, **k):
        raise AssertionError("外部で一括受信に切り替えてはいけない（仕様33）")

    monkeypatch.setattr(llm, "_chat_once", no_once)
    return calls


def _req():
    return httpx.Request("POST", "https://stub/chat/completions")


# --- 接続先の選択 ---------------------------------------------------------

def test_default_is_local_and_external_needs_consent():
    assert providers.active_provider_id() == "local"
    db.set_setting("llm_provider", "zai")
    assert providers.active_provider_id() == "local"  # 同意なし
    db.set_setting("prov:zai:consent", "1")
    assert providers.active_provider_id() == "zai"
    db.set_setting("llm_provider", "unknown")
    assert providers.active_provider_id() == "local"
    for pid in ("zai", "sakura"):
        assert providers.PROVIDERS[pid]["selectable"] is True


def test_free_label_follows_pricing_and_plan():
    assert providers.model_label("zai", "glm-4.7-flash") == "GLM-4.7-Flash（無料）"
    assert providers.model_label("zai", "glm-5.3-flash") == "GLM-5.3-Flash"  # 課金扱い
    assert providers.is_free("zai", "my-custom-model") is False  # カタログ外
    assert providers.sakura_plan() == "paid"  # 既定は安全側
    assert providers.is_free("sakura", "gpt-oss-120b") is False
    db.set_setting("prov:sakura:plan", "free")
    assert providers.model_label("sakura", "gpt-oss-120b") == "gpt-oss-120b（無料）"


def test_banner_and_notice_suffix():
    assert providers.banner_text() == "" and providers.notice_suffix() == ""
    _use("zai")
    assert providers.banner_text() == "外部送信中：Z.ai（GLM-4.7-Flash（無料））"
    assert "Z.ai" in providers.notice_suffix() and "glm-4.7-flash" in providers.notice_suffix()


# --- 出力上限の頭打ち（変更D）-------------------------------------------

def test_cap_is_min_of_allocated_max_out_and_room():
    cap = providers.cap_max_tokens
    assert cap("zai", "glm-4.7-flash", 500_000, 1000) == 131_072          # max_out
    assert cap("zai", "glm-4.5-flash", 500_000, 1000) == 98_304
    assert cap("zai", "glm-4.7-flash", 8192, 1000) == 8192                # 配分値
    # ctx − 入力見積もり（1.0字／トークン）− 余白1,024
    assert cap("zai", "glm-4.7-flash", 500_000, 150_000) == 200_000 - 150_000 - 1024
    assert cap("zai", "unknown-model", 12345, 10**7) == 12345              # カタログ外は配分値


def test_input_too_long_fails_without_truncating():
    with pytest.raises(providers.InputTooLongError):
        providers.cap_max_tokens("zai", "glm-4.5-flash", 8192, 128_000)


# --- ペイロード ---------------------------------------------------------

def test_external_payload_has_no_reasoning_budget_and_thinking_switch():
    db.set_setting("reasoning_budget_tokens", "4096")
    p = llm.build_payload_external("zai", "glm-4.7-flash", "s", "u", 100, 0.7)
    assert "reasoning_budget_tokens" not in p and "thinking" not in p
    db.set_setting("prov:zai:thinking", "0")
    assert llm.build_payload_external("zai", "glm-4.5-flash", "s", "u", 100, 0.7)["thinking"] == \
        {"type": "disabled"}
    # 強制のモデルには付けない
    assert "thinking" not in llm.build_payload_external("zai", "glm-4.7-flash", "s", "u", 100, 0.7)


# --- 送受信 -------------------------------------------------------------

def test_external_stream_success(monkeypatch):
    _use("zai")
    db.set_setting("reasoning_budget_tokens", "4096")
    usage = []
    llm.USAGE_SINK.set(usage.append)
    calls = _install(monkeypatch, [FakeResp(200, _sse(
        {"choices": [{"delta": {"reasoning_content": "考え中"}}]},
        {"choices": [{"delta": {"content": "本文です"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 9}},
    ))])
    assert llm.chat("auto", "sys", "user", max_tokens=500_000) == "本文です"
    assert llm.LAST_THINKING.get() == "考え中"
    c = calls[0]
    assert c["url"] == "https://api.z.ai/api/paas/v4/chat/completions"
    assert c["headers"]["Authorization"] == f"Bearer {KEY}"
    assert c["json"]["model"] == "glm-4.7-flash"
    assert c["json"]["stream"] is True
    assert "reasoning_budget_tokens" not in c["json"]
    assert c["json"]["max_tokens"] <= 131_072
    assert usage and usage[-1]["completion_tokens"] == 9


def _no_congestion_layer():
    # ③ で混雑の再試行・フォールバックが入ったため、ここでは送受信の層だけを見る
    # （再試行とフォールバックは tests/test_fallback_popup.py で確かめる）
    db.set_setting("prov:zai:congestion_max", "0")
    db.set_setting("prov:zai:model", "glm-4.5-flash")  # 切り替え先の無いモデル


def test_429_is_congestion_sent_once_without_oneshot(monkeypatch):
    _use("zai")
    _no_congestion_layer()
    calls = _install(monkeypatch, [FakeResp(
        429, body=json.dumps({"error": {"code": "1305", "message": "busy"}}).encode())])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u")
    assert ei.value.kind == "congestion" and ei.value.code == "1305"
    assert len(calls) == 1  # 同じ要求を2回送らない（仕様33）
    assert KEY not in str(ei.value)


def test_first_token_timeout_is_congestion(monkeypatch):
    _use("zai")
    _no_congestion_layer()
    calls = _install(monkeypatch, [httpx.ReadTimeout("timed out", request=_req())])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u")
    assert ei.value.kind == "congestion" and ei.value.code == "first_token_timeout"
    assert len(calls) == 1


def test_503_uses_disconnect_retry(monkeypatch):
    _use("zai")
    calls = _install(monkeypatch, [
        FakeResp(503, body=b"{}"),
        FakeResp(200, _sse({"choices": [{"delta": {"content": "回復"}}]})),
    ])
    assert llm.chat("auto", "s", "u") == "回復"
    assert len(calls) == 2


@pytest.mark.parametrize("status,body,kind", [
    (429, {"error": {"code": "1308", "message": "limit"}}, "quota"),
    (429, {"error": {"code": "1113"}}, "quota"),
    (429, {}, "congestion"),                       # 業務コードが読めない 429 も混雑扱い
    (401, {"error": {"code": "1001"}}, "config"),
    (400, {"error": {"code": "1210", "message": "max_tokens range"}}, "config"),
    (400, {"error": {"code": "1261"}}, "too_long"),
    (500, {}, "server"),
])
def test_error_classification(status, body, kind):
    e = llm._external_error(status, json.dumps(body).encode(), where="Z.ai")
    assert e.kind == kind
    assert "Z.ai" in str(e)


def test_finish_length_with_empty_body_fails(monkeypatch):
    _use("zai")
    _install(monkeypatch, [FakeResp(200, _sse(
        {"choices": [{"delta": {"reasoning_content": "考え" * 10}}]},
        {"choices": [{"delta": {}, "finish_reason": "length"}]},
    ))])
    with pytest.raises(llm.OutputTruncatedError):
        llm.chat("auto", "s", "u", body=True)


def test_finish_length_partial_body_notifies(monkeypatch):
    _use("zai")
    got = []
    llm.TRUNCATION_NOTICE.set(lambda phase, chars: got.append((phase, chars)))
    _install(monkeypatch, [FakeResp(200, _sse(
        {"choices": [{"delta": {"content": "途中まで"}}]},
        {"choices": [{"delta": {}, "finish_reason": "length"}]},
    ))])
    assert llm.chat("auto", "s", "u", body=True, phase="第1章 本文を生成中") == "途中まで"
    assert got == [("第1章 本文を生成中", 4)]


def test_missing_key_fails_before_sending(monkeypatch):
    _use("zai")
    db.set_setting("prov:zai:api_key", "")
    calls = _install(monkeypatch, [])
    with pytest.raises(RuntimeError, match="API キー"):
        llm.chat("auto", "s", "u")
    assert calls == []


# --- 実効モデル -----------------------------------------------------------

def test_external_model_without_http(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("外部では /v1/models・/slots を叩かない")

    monkeypatch.setattr(llm.httpx, "get", boom)
    _use("zai", model="glm-4.5-flash")
    assert llm.loaded_model() == "glm-4.5-flash"
    assert llm.slots_status() is None
    assert llm.current_model() == "glm-4.5-flash"
    tok = llm.MODEL_OVERRIDE.set("glm-5.3-flash")
    try:
        assert llm.current_model() == "glm-5.3-flash"
    finally:
        llm.MODEL_OVERRIDE.reset(tok)
    assert llm.wait_for_model("q4", should_stop=lambda: False) is True  # 待たない


def test_sakura_url_and_reasoning_field(monkeypatch):
    _use("sakura")
    calls = _install(monkeypatch, [FakeResp(200, _sse(
        {"choices": [{"delta": {"reasoning": "思考"}}]},
        {"choices": [{"delta": {"content": "答え"}}]},
    ))])
    assert llm.chat("auto", "s", "u") == "答え"
    assert llm.LAST_THINKING.get() == "思考"
    assert calls[0]["url"] == "https://api.ai.sakura.ad.jp/v1/chat/completions"
    assert calls[0]["json"]["model"] == "gpt-oss-120b"


# --- 2次修正（外部はモデル切替を待たない）---------------------------------

def test_external_revise_uses_revise_model_without_waiting(monkeypatch):
    import pipeline
    from conftest import make_work
    _use("zai")
    db.set_setting("prov:zai:revise_model", "glm-4.5-flash")
    seen = {}

    def fake_revise(job, work, chapters, model_changed=False):
        seen["model"] = llm.current_model()
        seen["changed"] = model_changed
        return True

    def no_wait(*a, **k):
        raise AssertionError("外部ではモデル切替を待たない")

    monkeypatch.setattr(pipeline, "revise_chapters", fake_revise)
    monkeypatch.setattr(llm, "wait_for_model_change", no_wait)
    monkeypatch.setattr(llm, "wait_for_model", no_wait)
    w = dict(make_work())
    pipeline.do_revise_all({"id": 0}, w)
    assert seen == {"model": "glm-4.5-flash", "changed": True}
    assert llm.MODEL_OVERRIDE.get() is None  # 終わったら戻す
    assert db.get_setting(f"work:{w['id']}:revise_model") == "glm-4.5-flash"


def test_notices_carry_provider_name():
    import pipeline
    from conftest import make_work
    w = dict(make_work())
    pipeline.add_notice(w, "ローカルのお知らせ")
    _use("zai")
    pipeline.add_notice(w, "外部のお知らせ")
    rows = [r["body"] for r in db.q("SELECT body FROM notices WHERE work_id=? ORDER BY id",
                                    (w["id"],))]
    assert rows[0] == "ローカルのお知らせ"
    assert rows[1].startswith("外部のお知らせ") and "Z.ai" in rows[1]


# --- #47：応答中のエラー・空の本文 ----------------------------------------

def test_error_event_in_stream_is_raised(monkeypatch):
    _use("zai")
    _no_congestion_layer()
    _install(monkeypatch, [FakeResp(200, _sse(
        {"choices": [{"delta": {"reasoning_content": "考え"}}]},
        {"error": {"code": "1305", "message": "busy"}},
    ))])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u", body=True)
    assert ei.value.kind == "congestion" and ei.value.code == "1305"


def test_json_200_without_choices_is_external_error(monkeypatch):
    _use("zai")
    _install(monkeypatch, [FakeResp(200, body=json.dumps({"id": "x"}).encode(),
                                    ctype="application/json")])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u")
    assert ei.value.kind == "other" and ei.value.status == 200


def test_json_200_with_error_is_classified(monkeypatch):
    _use("zai")
    _install(monkeypatch, [FakeResp(200, body=json.dumps(
        {"error": {"code": "1308", "message": "limit"}}).encode(), ctype="application/json")])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u")
    assert ei.value.kind == "quota"


def test_external_empty_body_fails_but_short_body_passes(monkeypatch):
    _use("zai")
    _install(monkeypatch, [
        FakeResp(200, _sse({"choices": [{"delta": {"reasoning_content": "考え"}}]},
                           {"choices": [{"delta": {}, "finish_reason": "stop"}]})),
        FakeResp(200, _sse({"choices": [{"delta": {"content": "はい。"}}]},
                           {"choices": [{"delta": {}, "finish_reason": "stop"}]})),
        FakeResp(200, _sse({"choices": [{"delta": {"content": "  "}}]})),
    ])
    with pytest.raises(llm.EmptyBodyError):
        llm.chat("auto", "s", "u", body=True)
    assert llm.chat("auto", "s", "u", body=True) == "はい。"  # 短くても中身があれば通す
    assert llm.chat("auto", "s", "u") == "  "  # 本文系でない呼び出しは従来どおり


def _local_reply(content):
    def fake(payload, model, max_tokens, timeout_s, progress=None, **kw):
        return {"choices": [{"message": {"content": content}}]}
    return fake


def test_local_empty_body_fails(monkeypatch):
    monkeypatch.setattr(llm, "base_url", lambda: "http://local.test")
    monkeypatch.setattr(llm, "_chat_streaming", _local_reply(""))
    with pytest.raises(llm.EmptyBodyError):
        llm.chat("m", "s", "u", body=True)
    assert llm.chat("m", "s", "u") == ""  # 本文系でなければ従来どおり
    monkeypatch.setattr(llm, "_chat_streaming", _local_reply("短い本文"))
    assert llm.chat("m", "s", "u", body=True) == "短い本文"


def test_empty_continuation_counts_as_stall(monkeypatch):
    import pipeline
    from conftest import make_work, make_chapter
    w = dict(make_work())
    ch = dict(make_chapter(w, 1, title="t", outline="o"))
    monkeypatch.setattr(pipeline, "work_min_chars", lambda work: 5000)
    monkeypatch.setattr(pipeline, "_cancelled", lambda job: False)
    calls = []

    def empty_chat(*a, **k):
        calls.append(1)
        raise llm.EmptyBodyError("空")

    monkeypatch.setattr(pipeline.llm, "chat", empty_chat)
    with pytest.raises(RuntimeError, match="最低文字数に届きませんでした"):
        pipeline.ensure_min_chars({"id": 0}, w, ch, "書き出し")
    assert len(calls) == 2  # 空の書き足しは「進まなかった回」として2回で打ち切る


def test_local_finish_length_partial_body_notifies(monkeypatch):
    # ローカル（XeStrata）でも finish_reason: length を拾う（仕様34のローカル適用）。
    # ストリーミング経路は _stream.finish_reason に入る
    monkeypatch.setattr(llm, "base_url", lambda: "http://local.test")
    got = []
    llm.TRUNCATION_NOTICE.set(lambda phase, chars: got.append((phase, chars)))

    def fake(payload, model, max_tokens, timeout_s, progress=None, **kw):
        return {"choices": [{"message": {"content": "途中まで"}}],
                "_stream": {"finish_reason": "length"}}

    monkeypatch.setattr(llm, "_chat_streaming", fake)
    assert llm.chat("m", "s", "u", body=True, phase="第1章 本文を生成中") == "途中まで"
    assert got == [("第1章 本文を生成中", 4)]


def test_local_finish_length_with_empty_body_fails(monkeypatch):
    # 一括受信フォールバック経路は choices[0].finish_reason に入る
    monkeypatch.setattr(llm, "base_url", lambda: "http://local.test")

    def fake(payload, model, max_tokens, timeout_s, progress=None, **kw):
        return {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}

    monkeypatch.setattr(llm, "_chat_streaming", fake)
    with pytest.raises(llm.OutputTruncatedError):
        llm.chat("m", "s", "u", body=True)


def test_local_finish_stop_does_not_notify(monkeypatch):
    monkeypatch.setattr(llm, "base_url", lambda: "http://local.test")
    got = []
    llm.TRUNCATION_NOTICE.set(lambda phase, chars: got.append((phase, chars)))

    def fake(payload, model, max_tokens, timeout_s, progress=None, **kw):
        return {"choices": [{"message": {"content": "完結した本文"}}],
                "_stream": {"finish_reason": "stop"}}

    monkeypatch.setattr(llm, "_chat_streaming", fake)
    assert llm.chat("m", "s", "u", body=True) == "完結した本文"
    assert got == []
