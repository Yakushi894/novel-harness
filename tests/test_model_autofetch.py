"""外部の接続先のモデル一覧の自動取得と、閲覧のみモード（DB が新しい版）の書き込み拒否のテスト。

実通信はしない（httpx.get を差し替える）。MOCK_LLM=1 の間は取得しない作りなので、
取得を試すテストだけ MOCK_LLM=0 にする。
"""
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import db
import main
import providers
from routers import settings as settings_router


@pytest.fixture(autouse=True)
def _reset():
    saved = [(r["key"], r["value"]) for r in db.q("SELECT key, value FROM settings")]
    db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key = 'llm_provider'")
    yield
    db.run("DELETE FROM settings")
    for k, v in saved:
        db.set_setting(k, v)


def _client():
    return TestClient(main.app)


def _fake_models(monkeypatch, ids, status=200, calls=None):
    def fake_get(url, headers=None, timeout=None):
        if calls is not None:
            calls.append({"url": url, "headers": headers})
        return httpx.Response(status, request=httpx.Request("GET", url),
                              json={"object": "list", "data": [{"id": i} for i in ids]})
    monkeypatch.setattr(httpx, "get", fake_get)


def test_parse_models_response_dedupes_and_cleans():
    ids = providers.parse_models_response(
        {"data": [{"id": "glm-4.7-flash"}, {"id": "glm-4.7-flash"}, {"id": "bad\x00id"}, {"x": 1}, "glm-x"]})
    assert ids == ["glm-4.7-flash", "badid", "glm-x"]
    with pytest.raises(ValueError):
        providers.parse_models_response({"data": "nope"})


def test_refresh_models_stores_and_lists_unknown_as_billable(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "0")
    db.set_setting("prov:zai:api_key", "sk-test")
    calls = []
    _fake_models(monkeypatch, ["glm-4.7-flash", "glm-9-new"], calls=calls)
    ok, msg = providers.refresh_models("zai")
    assert ok and "2 件" in msg
    assert calls[0]["url"] == "https://api.z.ai/api/paas/v4/models"
    assert calls[0]["headers"]["Authorization"] == "Bearer sk-test"
    assert providers.fetched_models("zai") == ["glm-4.7-flash", "glm-9-new"]
    assert not providers.models_stale("zai")
    choices = providers.model_choices("zai")
    assert choices[-1] == "glm-9-new" and choices.count("glm-4.7-flash") == 1
    # 取得したがカタログに無いモデルは、従来どおり課金の可能性ありとして扱う
    assert providers.is_billable("zai", "glm-9-new")
    html = _client().get("/settings").text
    assert "glm-9-new（自動取得・課金の可能性あり）" in html
    assert "（取得した一覧に無し）" in html  # 一覧から消えたカタログのモデルに印
    assert "sk-test" not in html


def test_refresh_failure_keeps_old_list(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "0")
    db.set_setting("prov:zai:api_key", "sk-test")
    providers.store_models("zai", ["glm-old"])
    _fake_models(monkeypatch, [], status=401)
    ok, msg = providers.refresh_models("zai")
    assert not ok and "HTTP 401" in msg
    assert providers.fetched_models("zai") == ["glm-old"]
    assert "HTTP 401" in _client().get("/settings").text


def test_no_key_or_mock_does_not_send(monkeypatch):
    calls = []
    _fake_models(monkeypatch, ["x"], calls=calls)
    assert providers.refresh_models("zai")[0] is False  # MOCK_LLM=1
    monkeypatch.setenv("MOCK_LLM", "0")
    assert providers.refresh_models("zai")[0] is False  # キー未設定
    assert providers.refresh_models("local")[0] is False
    assert calls == []


def test_saving_key_fetches_models(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "0")
    calls = []
    _fake_models(monkeypatch, ["gpt-oss-120b", "qwen-new"], calls=calls)
    r = _client().post("/settings", data={"llm_provider": "local", "sakura_api_key": "sk-sak",
                                          "sakura_model": "gpt-oss-120b", "sakura_plan": "paid"},
                       follow_redirects=False)
    assert r.status_code == 303
    assert calls and calls[0]["url"] == "https://api.ai.sakura.ad.jp/v1/models"
    assert providers.fetched_models("sakura") == ["gpt-oss-120b", "qwen-new"]


def test_url_change_clears_cached_models(monkeypatch):
    db.set_setting("prov:zai:api_key", "sk-test")
    providers.store_models("zai", ["glm-old"])
    _client().post("/settings", data={"llm_provider": "local", "zai_model": "glm-4.7-flash",
                                      "zai_base_url": "https://other.example/v4",
                                      "sakura_plan": "paid"}, follow_redirects=False)
    assert providers.fetched_models("zai") == []


def test_save_and_fetch_button(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "0")
    db.set_setting("prov:zai:api_key", "sk-test")
    calls = []
    _fake_models(monkeypatch, ["glm-4.5-flash"], calls=calls)
    _client().post("/settings", data={"llm_provider": "local", "zai_model": "glm-4.7-flash",
                                      "sakura_plan": "paid", "models_refresh": "zai"},
                   follow_redirects=False)
    assert len(calls) == 1 and providers.fetched_models("zai") == ["glm-4.5-flash"]


def test_settings_page_refreshes_stale_list_in_background(monkeypatch):
    monkeypatch.setenv("MOCK_LLM", "0")
    monkeypatch.setattr(settings_router, "_LAST_TRY", {})
    db.set_setting("prov:zai:api_key", "sk-test")
    calls = []
    _fake_models(monkeypatch, ["glm-bg"], calls=calls)
    assert _client().get("/settings").status_code == 200
    for _ in range(50):
        if providers.fetched_models("zai"):
            break
        time.sleep(0.05)
    assert providers.fetched_models("zai") == ["glm-bg"]
    calls.clear()
    _client().get("/settings")  # 新しい控えがあれば取り直さない
    time.sleep(0.1)
    assert calls == []


def test_sakura_connection_test_stores_models(monkeypatch):
    db.set_setting("prov:sakura:api_key", "sk-sak")
    _fake_models(monkeypatch, ["gpt-oss-120b", "llm-x"])
    assert "2 件を控えました" in _client().post("/settings/test/sakura").text
    assert providers.fetched_models("sakura") == ["gpt-oss-120b", "llm-x"]


# --- 閲覧のみ（DB がアプリより新しい版） --------------------------------------

def test_readonly_mode_rejects_writes(monkeypatch):
    monkeypatch.setattr(db, "SCHEMA_TOO_NEW", True)
    c = _client()
    r = c.post("/works", data={"title": "x", "request": "y"}, follow_redirects=False)
    assert r.status_code == 409 and "閲覧のみ" in r.text
    assert c.post("/settings", data={"llm_provider": "local"},
                  follow_redirects=False).status_code == 409
    assert c.get("/settings").status_code == 200  # 閲覧はできる
    # 古いバックアップへ戻す復元は通す（中身の検証は復元処理側）
    r = c.post("/restore", files={"file": ("b.zip", b"not a zip", "application/zip")})
    assert r.status_code != 409


def test_writes_allowed_normally():
    r = _client().post("/settings", data={"llm_provider": "local"}, follow_redirects=False)
    assert r.status_code == 303


# --- OpenAI 互換 API（Z.ai・さくらはプリセット、その他は例外なく課金扱い） ----------

def _compat_form(**kw):
    base = {"llm_provider": "openai", "openai_service": "compat", "sakura_plan": "paid",
            "zai_model": "glm-4.7-flash", "compat_base_url": "https://llm.example/v1",
            "compat_api_key": "sk-compat", "compat_model": "__custom__",
            "compat_model_custom": "my-model", "compat_consent": "1"}
    base.update(kw)
    return base


def test_openai_radio_maps_to_preset_service():
    r = _client().post("/settings", data={"llm_provider": "openai", "openai_service": "zai",
                                          "zai_model": "glm-4.7-flash", "zai_api_key": "k",
                                          "zai_consent": "1", "sakura_plan": "paid"},
                       follow_redirects=False)
    assert r.status_code == 303 and "err" not in r.headers["location"]
    assert providers.active_provider_id() == "zai"


def test_compat_has_no_billing_guard():
    """その他の OpenAI 互換 API は例外なく、無料・有料の判定も課金の上限もない。"""
    assert not providers.is_billable("compat", "gpt-4o")
    assert not providers.is_free("compat", "gpt-4o")  # 「（無料）」とも表示しない
    assert providers.model_label("compat", "gpt-4o") == "gpt-4o"
    r = _client().post("/settings", data=_compat_form(), follow_redirects=False)  # 上限なしで使える
    assert "err" not in r.headers["location"]
    assert providers.active_provider_id() == "compat"
    assert providers.model("compat") == "my-model"
    assert "外部送信中：その他の OpenAI 互換 API" in providers.banner_text()
    page = _client().get("/settings").text
    assert "無料・有料の判定も課金の上限（課金ガード）もありません" in page
    assert "name='compat_limit_calls'" not in page
    assert "/settings/usage/compat/reset" not in page


def test_compat_send_skips_billing_guard(monkeypatch):
    import llm
    db.set_setting("prov:compat:usage_calls", "0")
    providers.count_send("compat", providers.is_billable("compat", "x"))
    assert providers.billing_usage("compat") == (0, 0)
    assert providers.billing_limits("compat") is None


def test_compat_needs_url_and_https():
    r = _client().post("/settings", data=_compat_form(compat_base_url="", compat_limit_calls="1",
                                                      compat_limit_out_tokens="1"),
                       follow_redirects=False)
    assert "compat_incomplete" in r.headers["location"]
    assert providers.active_provider_id() == "local"
    r = _client().post("/settings", data=_compat_form(compat_base_url="http://llm.example/v1"),
                       follow_redirects=False)
    assert "url" in r.headers["location"]
    assert providers.base_url("compat") == ""


def test_compat_connection_test_fetches_models(monkeypatch):
    db.set_setting("prov:compat:api_key", "sk-compat")
    db.set_setting("prov:compat:base_url", "https://llm.example/v1")
    calls = []
    _fake_models(monkeypatch, ["m1", "m2"], calls=calls)
    html = _client().post("/settings/test/compat").text
    assert "接続OK" in html and "sk-compat" not in html
    assert calls[0]["url"] == "https://llm.example/v1/models"
    assert providers.fetched_models("compat") == ["m1", "m2"]
    page = _client().get("/settings").text
    assert "m1（自動取得）" in page and "m1（自動取得・課金" not in page
    assert "OpenAI 互換 API：その他（URL を指定）" in page


def test_compat_key_not_in_backup():
    db.set_setting("prov:compat:api_key", "sk-compat-secret-123")
    import io
    import zipfile
    r = _client().get("/backup")
    assert r.status_code == 200
    raw = zipfile.ZipFile(io.BytesIO(r.content)).read("harness.db")
    assert b"sk-compat-secret-123" not in raw
