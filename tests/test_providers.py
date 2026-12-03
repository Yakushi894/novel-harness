"""#41 PR ①：接続先の抽象化（挙動は変えない）のテスト。

既存のローカル（XeStrata）の送受信・再試行のテストは無変更で通すことが条件。
ここでは、新しく切り出した部分（URL の組み立て・ペイロード・送受信の振り分け・
カタログ）だけを確かめる。
"""
import llm
import providers


def test_active_provider_defaults_to_local():
    # 既定はローカル（PR ② で外部が選べるようになっても、設定が無ければローカル）。
    # PR ① の時点では selectable=False も確かめていたが、PR ② で外部を選べるように
    # したため外した（外部の選択・同意の関所は test_external_provider.py で確かめる）
    assert providers.active_provider_id() == "local"
    assert providers.provider_spec()["external"] is False


def test_local_urls_match_legacy(monkeypatch):
    for base in ("http://192.168.1.10:8080", "http://192.168.1.10:8080/"):
        monkeypatch.setattr(llm, "_setting", lambda k, b=base: b if k == "strata_base_url" else "")
        b = llm.base_url()
        assert llm._chat_url() == f"{b}/v1/chat/completions"
        assert llm._models_url() == f"{b}/v1/models"
        assert llm._slots_url() == f"{b}/slots"


def test_external_url_paths():
    # Z.ai は /v1 を含まない（Phase 0 の一次情報）
    z, s = providers.PROVIDERS["zai"], providers.PROVIDERS["sakura"]
    assert providers.join_url(z["base_url"], z["chat_path"]) == \
        "https://api.z.ai/api/paas/v4/chat/completions"
    assert providers.join_url(s["base_url"], s["chat_path"]) == \
        "https://api.ai.sakura.ad.jp/v1/chat/completions"


def test_build_payload_matches_legacy(monkeypatch):
    monkeypatch.setattr(llm, "reasoning_budget", lambda: 0)
    p = llm.build_payload("m", "sys", "user", 1000, 0.5)
    assert p == {"model": "m",
                 "messages": [{"role": "system", "content": "sys"},
                              {"role": "user", "content": "user"}],
                 "max_tokens": 1000, "temperature": 0.5}
    monkeypatch.setattr(llm, "reasoning_budget", lambda: 2048)
    assert llm.build_payload("m", "s", "u", 10, 0.1)["reasoning_budget_tokens"] == 2048


def test_chat_uses_local_transport(monkeypatch):
    calls = []

    def fake_transport(payload, model, max_tokens, timeout_s, progress=None, phase=None):
        calls.append((payload["model"], max_tokens, phase))
        return {"model": "m", "choices": [{"message": {"content": "本文",
                                                         "reasoning_content": ""}}]}

    monkeypatch.setattr(llm, "MOCK", False)
    monkeypatch.setattr(llm, "base_url", lambda: "http://stub")
    monkeypatch.setitem(llm._TRANSPORTS, "local", fake_transport)
    llm.CANCEL_CHECK.set(None)
    llm.USAGE_SINK.set(None)
    assert llm.chat("m", "sys", "user", max_tokens=500, phase="第1章") == "本文"
    assert calls == [("m", 500, "第1章")]


def test_catalog_free_models_and_fallback():
    zai = providers.MODELS["zai"]
    free = {m["id"] for m in zai if m.get("free")}
    # 公式料金ページ（2026-12-02）で無料のテキストモデルはこの2つだけ
    assert free == {"glm-4.7-flash", "glm-4.5-flash"}
    assert providers.find_model("zai", "glm-5.3-flash")["free"] is False
    fb = providers.find_model("zai", "glm-4.7-flash")["fallback"]
    assert providers.find_model("zai", fb) is not None
    # Phase 0 の実測：max_tokens の合法な上限
    assert providers.find_model("zai", "glm-4.7-flash")["max_out"] == 131_072
    assert providers.find_model("zai", "glm-4.5-flash")["max_out"] == 98_304
    assert providers.find_model("zai", "unknown-model") is None
