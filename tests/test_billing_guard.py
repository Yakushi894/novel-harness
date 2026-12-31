"""#41 PR ④：課金ガード（#49 の数え方・さくらのプラン連動を含む）のテスト。

実キー・実通信は使わない。tests/test_external_provider.py と同じ偽の httpx.Client を使う。
"""
import json

import httpx
import pytest

import db
import llm
import pipeline
import popups
import providers
from conftest import make_work
from test_external_provider import FakeResp, _install, _sse, _use


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key='llm_provider'")
    db.run("DELETE FROM live_state WHERE key LIKE 'popup:%' OR key='live:effective_model'")
    monkeypatch.setattr(llm, "MOCK", False)
    monkeypatch.setattr(llm, "retry_wait", lambda attempt: 0)
    monkeypatch.setattr(llm, "_wait_before_retry", lambda s: None)
    for cv in (llm.RETRY_NOTICE, llm.LOOP_RETRY_NOTICE, llm.CANCEL_CHECK, llm.USAGE_SINK,
               llm.TRUNCATION_NOTICE, llm.MODEL_OVERRIDE, llm.FALLBACK, llm.CONGESTION_NOTICE,
               llm.FALLBACK_NOTICE):
        cv.set(None)
    providers.unpin()
    yield
    providers.unpin()
    llm.FALLBACK.set(None)
    db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key='llm_provider'")
    db.run("DELETE FROM live_state WHERE key LIKE 'popup:%' OR key='live:effective_model'")


PAID = "glm-5.3-flash"


def _paid(calls=10, tokens=100_000, model=PAID):
    _use("zai", model=model)
    if calls:
        db.set_setting("prov:zai:limit_calls", str(calls))
    if tokens:
        db.set_setting("prov:zai:limit_out_tokens", str(tokens))


def _ok(text="本文", usage=None):
    chunks = [{"choices": [{"delta": {"content": text}}]},
              {"choices": [{"delta": {}, "finish_reason": "stop"}]}]
    if usage:
        chunks.append({"choices": [], "usage": usage})
    return FakeResp(200, _sse(*chunks))


def _cut_after(text):
    req = httpx.Request("POST", "https://stub/")
    return FakeResp(200, [f"data: {json.dumps({'choices': [{'delta': {'content': text}}]})}",
                          httpx.RemoteProtocolError("peer closed", request=req)])


def _usage():
    return providers.billing_usage("zai")


# --- 対象の判定 -----------------------------------------------------------

def test_only_paid_models_are_billable():
    assert providers.is_billable("zai", "glm-4.7-flash") is False
    assert providers.is_billable("zai", "glm-4.5-flash") is False
    assert providers.is_billable("zai", PAID) is True
    assert providers.is_billable("zai", "custom-model") is True       # カタログ外は課金の可能性あり
    assert providers.is_billable("local", "anything") is False
    db.set_setting("prov:sakura:plan", "free")
    assert providers.is_billable("sakura", "gpt-oss-120b") is False   # 無償プラン
    db.set_setting("prov:sakura:plan", "paid")
    assert providers.is_billable("sakura", "gpt-oss-120b") is True    # 従量課金プラン


# --- 送信直前の照合 ---------------------------------------------------------

def test_counts_calls_and_tokens_from_usage(monkeypatch):
    _paid()
    _install(monkeypatch, [_ok("あいう", usage={"prompt_tokens": 9, "completion_tokens": 40})])
    assert llm.chat("auto", "s", "u") == "あいう"
    assert _usage() == (1, 40)  # usage の completion_tokens（推定の3より多い）


def test_estimates_tokens_when_usage_missing(monkeypatch):
    _paid()
    _install(monkeypatch, [_ok("あいうえお")])
    llm.chat("auto", "s", "u")
    assert _usage() == (1, 5)  # 受信文字数 × 1.0 トークン／字（多めの推定）


def test_call_limit_blocks_before_sending(monkeypatch):
    _paid(calls=1)
    calls = _install(monkeypatch, [_ok()])
    llm.chat("auto", "s", "u")
    with pytest.raises(llm.BillingLimitError, match="上限に達した"):
        llm.chat("auto", "s", "u")
    assert len(calls) == 1  # 2回目は HTTP を送らない


def test_token_limit_blocks_before_sending_and_caps_max_tokens(monkeypatch):
    _paid(tokens=50)
    calls = _install(monkeypatch, [_ok("あ" * 50)])
    llm.chat("auto", "s", "u", max_tokens=8192)
    assert calls[0]["json"]["max_tokens"] == 50  # 残りトークンで頭打ち
    with pytest.raises(llm.BillingLimitError):
        llm.chat("auto", "s", "u")
    assert len(calls) == 1


def test_missing_limits_block_paid_model(monkeypatch):
    _paid(calls=0, tokens=0)
    calls = _install(monkeypatch, [])
    with pytest.raises(llm.BillingLimitError, match="未設定"):
        llm.chat("auto", "s", "u")
    assert calls == []


def test_free_model_and_local_are_untouched(monkeypatch):
    _use("zai")  # GLM-4.7-Flash（無料）。上限は未設定のまま
    calls = _install(monkeypatch, [_ok("無料")])
    assert llm.chat("auto", "s", "u") == "無料"
    assert len(calls) == 1 and _usage() == (0, 0)
    db.set_setting("llm_provider", "local")
    assert providers.is_billable(providers.active_provider_id(), "x") is False


# --- #49：再試行の数え方 -----------------------------------------------------

def test_disconnect_retry_counts_both_sends_and_partial_tokens(monkeypatch):
    _paid()
    calls = _install(monkeypatch, [_cut_after("途中まで"), _ok("回復した", usage={"completion_tokens": 30})])
    assert llm.chat("auto", "s", "u") == "回復した"
    assert len(calls) == 2
    assert _usage() == (2, 4 + 30)  # 2回とも数え、切断した回の部分（4字）も加算


def test_paid_model_disconnect_retry_is_at_most_once(monkeypatch):
    _paid()
    db.set_setting("llm_retry_max", "5")
    calls = _install(monkeypatch, [_cut_after("一"), _cut_after("二"), _ok("三")])
    with pytest.raises(Exception):
        llm.chat("auto", "s", "u")
    assert len(calls) == 2  # 設定の5回より優先して最大1回
    db.run("DELETE FROM settings WHERE key='llm_retry_max'")


def test_paid_model_loop_retry_is_at_most_once(monkeypatch):
    _paid()
    db.set_setting("loop_retry_max", "5")
    sent = "彼は扉の前で立ち止まり、深く息を吸ってから、静かにノブへ手を伸ばした。"
    loop = FakeResp(200, _sse({"choices": [{"delta": {"content": sent * 20}}]}))
    calls = _install(monkeypatch, [loop, loop, _ok("三")])
    with pytest.raises(llm.LoopDetectedError):
        llm.chat(PAID, "s", "u")  # 明示モデルでも送信モデルで課金判定する
    assert len(calls) == 2  # 設定の5回より優先して最大1回
    assert _usage()[0] == 2  # 作り直しも送信回数に数える
    db.run("DELETE FROM settings WHERE key='loop_retry_max'")


def test_limit_stops_disconnect_retry(monkeypatch):
    _paid(calls=1)
    calls = _install(monkeypatch, [_cut_after("途中"), _ok()])
    with pytest.raises(llm.BillingLimitError):
        llm.chat("auto", "s", "u")
    assert len(calls) == 1  # 再試行の直前の照合で止まる


def test_congestion_retries_are_counted(monkeypatch):
    _paid()
    busy = FakeResp(429, body=json.dumps({"error": {"code": "1305"}}).encode())
    calls = _install(monkeypatch, [busy, _ok("回復", usage={"completion_tokens": 7})])
    assert llm.chat("auto", "s", "u") == "回復"
    assert len(calls) == 2 and _usage() == (2, 7)


def test_no_fallback_from_paid_model(monkeypatch):
    _paid()
    db.set_setting("prov:zai:congestion_max", "0")
    busy = FakeResp(429, body=json.dumps({"error": {"code": "1305"}}).encode())
    calls = _install(monkeypatch, [busy])
    with pytest.raises(llm.ExternalAPIError):
        llm.chat("auto", "s", "u")
    assert len(calls) == 1 and llm.current_model() == PAID  # 課金モデルからは切り替えない


# --- さくらのプラン連動 ------------------------------------------------------

def test_sakura_free_plan_no_guard_and_429_guidance(monkeypatch):
    _use("sakura")  # 無償プラン
    busy = FakeResp(429, body=b"{}")
    calls = _install(monkeypatch, [busy, busy])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u")
    assert len(calls) == 2  # 1回だけ待って再試行
    assert ei.value.kind == "quota" and "無償枠" in str(ei.value)
    assert providers.billing_usage("sakura") == (0, 0)  # 課金ガードは数えない
    assert providers.sakura_month_calls() == 2           # 今月の送信の目安は数える


def test_sakura_paid_plan_is_guarded(monkeypatch):
    _use("sakura")
    db.set_setting("prov:sakura:plan", "paid")
    calls = _install(monkeypatch, [])
    with pytest.raises(llm.BillingLimitError):
        llm.chat("auto", "s", "u")
    assert calls == []


def test_sakura_monthly_warning_popup(monkeypatch):
    _use("sakura")
    db.set_setting("prov:sakura:month", providers._this_month())
    db.set_setting("prov:sakura:month_calls", str(providers.SAKURA_WARN_AT - 1))
    _install(monkeypatch, [_ok(), _ok()])
    llm.chat("auto", "s", "u")
    llm.chat("auto", "s", "u")
    pops = [p for p in popups.unread() if p["kind"] == "sakura_quota"]
    assert len(pops) == 1 and "無償枠" in pops[0]["title"]  # 月に1回だけ


# --- ワーカーとの結合 ---------------------------------------------------------

class _Stop(BaseException):
    pass


def test_worker_job_fails_with_popup_when_limit_reached(monkeypatch):
    _paid(calls=1)
    _install(monkeypatch, [_ok("1回目")])
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    w = dict(make_work())
    db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
           " VALUES(?, 'generate_chapters', 'queued', '{}', ?, ?)", (w["id"], db.now(), db.now()))

    def gen(job, work):
        llm.chat("auto", "s", "u")
        llm.chat("auto", "s", "u")  # ここで上限

    monkeypatch.setitem(pipeline.HANDLERS, "generate_chapters", gen)

    def stop(_s):
        raise _Stop()

    monkeypatch.setattr(pipeline.time, "sleep", stop)
    pipeline.WORKER_PAUSED.clear()
    with pytest.raises(_Stop):
        pipeline.worker_loop()
    job = db.one("SELECT * FROM jobs WHERE work_id=? ORDER BY id DESC LIMIT 1", (w["id"],))
    assert job["status"] == "failed" and "上限" in job["error"]
    pops = [p for p in popups.unread() if p["kind"] == "billing"]
    assert len(pops) == 1 and pops[0]["title"] == "課金の上限に達しました"
    assert w["title"] in pops[0]["body"]
