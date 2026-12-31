"""#41 PR ③：混雑リトライ・4.7→4.5 フォールバック・ポップアップ、#50（ジョブ単位の固定）、
#59（センシティブ拒否）のテスト。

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
    waits = []
    monkeypatch.setattr(llm, "_wait_before_retry", lambda s: waits.append(s))
    for cv in (llm.RETRY_NOTICE, llm.LOOP_RETRY_NOTICE, llm.CANCEL_CHECK, llm.USAGE_SINK,
               llm.TRUNCATION_NOTICE, llm.MODEL_OVERRIDE, llm.FALLBACK, llm.CONGESTION_NOTICE,
               llm.FALLBACK_NOTICE):
        cv.set(None)
    providers.unpin()
    yield waits
    providers.unpin()
    llm.FALLBACK.set(None)
    db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key='llm_provider'")
    db.run("DELETE FROM live_state WHERE key LIKE 'popup:%' OR key='live:effective_model'")


def _busy(code="1305"):
    return FakeResp(429, body=json.dumps({"error": {"code": code, "message": "busy"}}).encode())


def _ok(text="本文"):
    return FakeResp(200, _sse({"choices": [{"delta": {"content": text}}]},
                              {"choices": [{"delta": {}, "finish_reason": "stop"}]}))


def _timeout():
    return httpx.ReadTimeout("timed out", request=httpx.Request("POST", "https://stub/"))


# --- 混雑リトライ層 -------------------------------------------------------

def test_congestion_is_retried_with_interval(_reset, monkeypatch):
    _use("zai")
    db.set_setting("prov:zai:congestion_wait", "15")
    got = []
    llm.CONGESTION_NOTICE.set(lambda a, t, w, e, p: got.append((a, t, w)))
    calls = _install(monkeypatch, [_busy(), _timeout(), _ok("回復")])
    assert llm.chat("auto", "s", "u") == "回復"
    assert len(calls) == 3
    assert got == [(1, 5, 15), (2, 5, 15)]
    assert _reset == [15, 15]  # 15秒間隔で待つ（待機は停止ボタンが効く _wait_before_retry）


@pytest.mark.parametrize("code,kind", [("1308", "quota"), ("1113", "quota")])
def test_quota_is_not_retried(monkeypatch, code, kind):
    _use("zai")
    calls = _install(monkeypatch, [_busy(code)])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u")
    assert ei.value.kind == kind and len(calls) == 1


def test_sakura_has_no_congestion_layer(monkeypatch):
    _use("sakura")
    # 従量課金プラン（課金の上限つき）では、混雑層も無償プランの待機も掛からない（④）
    db.set_setting("prov:sakura:plan", "paid")
    db.set_setting("prov:sakura:limit_calls", "10")
    db.set_setting("prov:sakura:limit_out_tokens", "100000")
    calls = _install(monkeypatch, [_busy("")])
    with pytest.raises(llm.ExternalAPIError):
        llm.chat("auto", "s", "u")
    assert len(calls) == 1


# --- フォールバック -------------------------------------------------------

def test_fallback_to_45_after_retries_and_kept_for_the_job(monkeypatch):
    _use("zai")
    db.set_setting("prov:zai:congestion_max", "1")
    events = []
    llm.FALLBACK_NOTICE.set(lambda ev, f, t, d, p: events.append((ev, f, t, d)))
    llm.begin_job()
    calls = _install(monkeypatch, [_busy(), _timeout(), _ok("4.5で生成"), _ok("次の呼び出し")])
    assert llm.chat("auto", "s", "u", max_tokens=500_000) == "4.5で生成"
    assert [c["json"]["model"] for c in calls] == ["glm-4.7-flash", "glm-4.7-flash", "glm-4.5-flash"]
    assert calls[2]["json"]["max_tokens"] <= 98_304  # 4.5 基準で計算し直す（統合仕様11）
    assert events == [("switched", "glm-4.7-flash", "glm-4.5-flash", "タイムアウトしたので")]
    assert llm.current_model() == "glm-4.5-flash"
    assert db.get_live("live:effective_model") == "glm-4.5-flash"
    assert "フォールバック中" in providers.banner_text()
    # 同じジョブの次の呼び出しは、最初から 4.5 で送る（無駄な再試行をしない）
    assert llm.chat("auto", "s", "u") == "次の呼び出し"
    assert calls[3]["json"]["model"] == "glm-4.5-flash"
    # 次のジョブは 4.7 に戻る（統合仕様27）
    llm.end_job()
    llm.begin_job()
    assert llm.current_model() == "glm-4.7-flash"
    assert db.get_live("live:effective_model") == ""


def test_no_fallback_from_45(monkeypatch):
    _use("zai", model="glm-4.5-flash")
    db.set_setting("prov:zai:congestion_max", "0")
    calls = _install(monkeypatch, [_busy()])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u")
    assert ei.value.kind == "congestion" and len(calls) == 1


def test_fallback_fails_when_input_does_not_fit_45(monkeypatch):
    _use("zai")
    db.set_setting("prov:zai:congestion_max", "0")
    events = []
    llm.FALLBACK_NOTICE.set(lambda ev, f, t, d, p: events.append(ev))
    calls = _install(monkeypatch, [_busy()])
    big = "あ" * 150_000  # 4.7（200k）には入るが、4.5（128k）には入らない
    with pytest.raises(providers.InputTooLongError) as ei:
        llm.chat("auto", "s", big, max_tokens=1000)
    assert "フォールバック" in str(ei.value)
    assert events == ["too_long"]
    assert len(calls) == 1  # 4.5 には送らない（切り詰めない）


def test_no_fallback_to_paid_model():
    # 切り替え先が無料でなければ返さない（黙って課金モデルへ移らない）
    assert providers.fallback_for("zai", "glm-4.7-flash") == "glm-4.5-flash"
    assert providers.fallback_for("zai", "glm-5.3-flash") is None
    assert providers.fallback_for("zai", "custom-model") is None


# --- #59 センシティブ ---------------------------------------------------------

def test_1301_is_sensitive_without_retry_or_fallback(monkeypatch):
    _use("zai")
    events = []
    llm.FALLBACK_NOTICE.set(lambda *a: events.append(a))
    calls = _install(monkeypatch, [FakeResp(400, body=json.dumps(
        {"error": {"code": "1301", "message": "unsafe"}}).encode())])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u", body=True)
    assert ei.value.kind == "sensitive"
    assert "表現を和らげる" in str(ei.value)
    assert len(calls) == 1 and events == []


def test_1301_in_stream_is_sensitive(monkeypatch):
    _use("zai")
    calls = _install(monkeypatch, [FakeResp(200, _sse(
        {"choices": [{"delta": {"content": "途中"}}]},
        {"error": {"code": "1301", "message": "unsafe"}}))])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u", body=True)
    assert ei.value.kind == "sensitive" and len(calls) == 1


def test_finish_reason_sensitive(monkeypatch):
    _use("zai")
    got = []
    llm.TRUNCATION_NOTICE.set(lambda *a: got.append(a))
    _install(monkeypatch, [
        FakeResp(200, _sse({"choices": [{"delta": {}, "finish_reason": "sensitive"}]})),
        FakeResp(200, _sse({"choices": [{"delta": {"content": "途中まで"}}]},
                           {"choices": [{"delta": {}, "finish_reason": "sensitive"}]})),
    ])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u", body=True)
    assert ei.value.kind == "sensitive"
    assert llm.chat("auto", "s", "u", body=True, phase="第1章") == "途中まで"
    assert got == [("第1章", 4, "sensitive")]


@pytest.mark.parametrize("text", [
    "申し訳ありませんが、そのご依頼にはお応えできません。",
    "すみませんが、この内容の文章は作成できません。",
    "I'm sorry, but I can't help with that.",
])
def test_refusal_text_fails(monkeypatch, text):
    _use("zai")
    _install(monkeypatch, [_ok(text)])
    with pytest.raises(llm.ExternalAPIError) as ei:
        llm.chat("auto", "s", "u", body=True)
    assert ei.value.kind == "sensitive" and ei.value.code == "refusal"


@pytest.mark.parametrize("text,body", [
    ("はい。", True),                                             # 短い正常な返答
    ("「申し訳ありませんが、それはできません」と彼は答えた。", True),  # 台詞
    ("申し訳ありませんが、そのご依頼にはお応えできません。", False),   # 本文系でない
    ("申し訳ありませんが" + "、彼は首を振った。" * 40, True),         # 長い本文
])
def test_normal_text_is_not_refusal(monkeypatch, text, body):
    _use("zai")
    _install(monkeypatch, [_ok(text)])
    assert llm.chat("auto", "s", "u", body=body) == text


# --- #50 ジョブ単位の固定 -------------------------------------------------------

def test_provider_and_model_are_pinned_for_the_job():
    _use("zai", model="glm-4.5-flash")
    providers.pin_for_job()
    db.set_setting("llm_provider", "local")
    db.set_setting("prov:zai:model", "glm-4.7-flash")
    assert providers.active_provider_id() == "zai"       # 実行中のジョブは開始時のまま
    assert providers.model("zai") == "glm-4.5-flash"
    providers.unpin()
    assert providers.active_provider_id() == "local"     # 次のジョブから効く


def test_consent_withdrawal_stops_sending_mid_job(monkeypatch):
    _use("zai")
    providers.pin_for_job()
    db.set_setting("prov:zai:consent", "0")
    calls = _install(monkeypatch, [])
    with pytest.raises(RuntimeError, match="同意が取り消された"):
        llm.chat("auto", "s", "u")
    assert calls == []


# --- ポップアップ -------------------------------------------------------------

def test_popups_push_group_and_ack():
    a = popups.push("fallback", "題", "本文<b>そのまま</b>\x00", group="fallback:1")
    b = popups.push("fallback", "題2", "新しい方", group="fallback:1")
    c = popups.push("info", "別", "別のジョブ", group="fallback:2")
    items = popups.unread()
    assert [i["id"] for i in items] == [b, c]       # 同じ group は最新1件に集約
    assert items[0]["body"] == "新しい方"
    assert popups.ack(b) and [i["id"] for i in popups.unread()] == [c]
    assert popups.ack("../x") is False
    assert a not in [i["id"] for i in popups.unread()]
    assert "\x00" not in json.dumps(popups.unread())


def test_popups_are_capped():
    for i in range(popups.MAX_UNREAD + 5):
        popups.push("info", "t", str(i))
    assert len(popups.unread()) == popups.MAX_UNREAD


# --- ワーカーとの結合 ---------------------------------------------------------

class _Stop(BaseException):
    pass


def _run_job(monkeypatch, handler):
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    w = dict(make_work())
    db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
           " VALUES(?, 'generate_chapters', 'queued', '{}', ?, ?)", (w["id"], db.now(), db.now()))
    monkeypatch.setitem(pipeline.HANDLERS, "generate_chapters", handler)

    def stop(_s):
        raise _Stop()

    monkeypatch.setattr(pipeline.time, "sleep", stop)
    pipeline.WORKER_PAUSED.clear()
    with pytest.raises(_Stop):
        pipeline.worker_loop()
    return w


def test_worker_fallback_popup_and_reset_between_jobs(monkeypatch):
    _use("zai")
    db.set_setting("prov:zai:congestion_max", "0")
    _install(monkeypatch, [_busy(), _ok("4.5で生成")])
    seen = {}

    def gen(job, work):
        seen["out"] = llm.chat("auto", "s", "u")
        seen["model"] = llm.current_model()

    w = _run_job(monkeypatch, gen)
    assert seen == {"out": "4.5で生成", "model": "glm-4.5-flash"}
    pops = popups.unread()
    assert len(pops) == 1 and pops[0]["title"] == "フォールバックしました"
    assert "GLM-4.5-Flash" in pops[0]["body"] and w["title"] in pops[0]["body"]
    notes = [r["body"] for r in db.q("SELECT body FROM notices WHERE work_id=?", (w["id"],))]
    assert any("フォールバックしました" in n for n in notes)
    # ジョブの終了で表示用の状態も消え、固定も外れる
    assert db.get_live("live:effective_model") == ""
    assert providers.pinned() is None and llm.FALLBACK.get() is None

    def second(job, work):
        seen["second"] = llm.current_model()

    _run_job(monkeypatch, second)
    assert seen["second"] == "glm-4.7-flash"  # 次のジョブは 4.7 から
