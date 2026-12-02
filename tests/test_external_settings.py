"""#41 PR ②：設定画面（接続先の選択・同意・接続テスト）と、
API キーのバックアップ除外（仕様31）・復元時の引き継ぎ（仕様32）のテスト。

TestClient は `with` なしで使う（ワーカーを起動しない）。実通信はしない。
"""
import io
import os
import sqlite3
import tempfile
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

import db
import main
import providers
from routers import settings as settings_router

ZKEY = "sk-zai-test-key-should-not-leak-7731"
LKEY = "local-strata-key-should-not-leak-9152"


def _clear():
    db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key IN "
           "('llm_provider', 'strata_api_key')")


@pytest.fixture(autouse=True)
def _reset():
    # /settings への POST はチェックボックス系（parser_retry 等）も書き換えるため、
    # 設定表を丸ごと控えて戻す（共有テスト DB で後続のテストに漏らさない）
    saved = [(r["key"], r["value"]) for r in db.q("SELECT key, value FROM settings")]
    _clear()
    yield
    db.run("DELETE FROM settings")
    for k, v in saved:
        db.set_setting(k, v)


def _client():
    return TestClient(main.app)


def _form(**kw):
    base = {"llm_provider": "local", "zai_model": "glm-4.7-flash",
            "sakura_model": "gpt-oss-120b", "sakura_plan": "paid", "zai_thinking": "1"}
    base.update(kw)
    return base


def test_external_requires_consent():
    r = _client().post("/settings", data=_form(llm_provider="zai", zai_api_key=ZKEY),
                       follow_redirects=False)
    assert r.status_code == 303 and "err=consent" in r.headers["location"]
    assert providers.active_provider_id() == "local"
    assert db.get_setting("llm_provider") == "local"
    assert db.get_setting("prov:zai:api_key") == ZKEY  # キーなど他の設定は保存される
    page = _client().get("/settings?err=consent").text
    assert "同意" in page and "nh:toast" in page


def test_external_with_consent_shows_banner_everywhere():
    r = _client().post("/settings", data=_form(llm_provider="zai", ext_consent="1",
                                               zai_api_key=ZKEY), follow_redirects=False)
    assert r.status_code == 303 and "err=" not in r.headers["location"]
    assert providers.active_provider_id() == "zai"
    for path in ("/", "/settings", "/glossary"):
        html = _client().get(path).text
        assert "外部送信中：Z.ai（GLM-4.7-Flash（無料））" in html
        assert ZKEY not in html  # キーは画面に再表示しない
    # ローカルに戻すと帯は消える
    _client().post("/settings", data=_form(llm_provider="local"), follow_redirects=False)
    assert "外部送信中" not in _client().get("/").text


def test_model_list_marks_free_and_custom_model():
    html = _client().get("/settings").text
    assert "GLM-4.7-Flash（無料）" in html and "GLM-4.5-Flash（無料）" in html
    assert "GLM-5.3-Flash（無料）" not in html  # 料金表で無料と確かめていない
    _client().post("/settings", data=_form(zai_model="__custom__",
                                           zai_model_custom="glm-custom-x"),
                   follow_redirects=False)
    assert db.get_setting("prov:zai:model") == "glm-custom-x"
    assert providers.is_free("zai", "glm-custom-x") is False


def test_non_https_url_is_rejected():
    r = _client().post("/settings", data=_form(zai_base_url="http://example.com/v4"),
                       follow_redirects=False)
    assert "err=url" in r.headers["location"]
    assert db.get_setting("prov:zai:base_url") == ""


def test_old_form_without_provider_fields_changes_nothing():
    db.set_setting("llm_provider", "zai")
    db.set_setting("prov:zai:consent", "1")
    _client().post("/settings", data={"temperature": "0.7"}, follow_redirects=False)
    assert db.get_setting("llm_provider") == "zai"


def test_connection_test(monkeypatch):
    db.set_setting("prov:zai:api_key", ZKEY)
    db.set_setting("prov:zai:model", "glm-5.3-flash")  # 課金モデルを選んでいても
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.update(url=url, json=json)
        return httpx.Response(200, request=httpx.Request("POST", url), json={})

    monkeypatch.setattr(settings_router.httpx, "post", fake_post)
    html = _client().post("/settings/test/zai").text
    assert "接続OK" in html and ZKEY not in html
    assert sent["json"]["model"] == "glm-4.7-flash"  # テストは無料モデルで行う
    assert sent["json"]["max_tokens"] == 16

    def busy(url, headers=None, json=None, timeout=None):
        return httpx.Response(429, request=httpx.Request("POST", url),
                              json={"error": {"code": "1305", "message": "busy"}})

    monkeypatch.setattr(settings_router.httpx, "post", busy)
    html = _client().post("/settings/test/zai").text
    assert "混雑" in html and "1305" in html

    db.set_setting("prov:sakura:api_key", "sk-sakura")
    got = {}

    def fake_get(url, headers=None, timeout=None):
        got["url"] = url
        return httpx.Response(200, request=httpx.Request("GET", url), json={"data": []})

    monkeypatch.setattr(settings_router.httpx, "get", fake_get)
    assert "接続OK" in _client().post("/settings/test/sakura").text
    assert got["url"] == "https://api.ai.sakura.ad.jp/v1/models"
    assert _client().post("/settings/test/local").status_code == 404


# --- バックアップの API キー除外・復元時の引き継ぎ ------------------------

def _backup_db_bytes():
    r = _client().get("/backup")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        return r.content, z.read("harness.db")


def test_backup_excludes_api_keys_in_raw_bytes():
    db.set_setting("strata_api_key", LKEY)
    db.set_setting("prov:zai:api_key", ZKEY)
    db.set_setting("prov:zai:model", "glm-4.5-flash")
    _zip, raw = _backup_db_bytes()
    assert LKEY.encode() not in raw and ZKEY.encode() not in raw
    # ほかの設定は残る
    fd, p = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        with open(p, "wb") as f:
            f.write(raw)
        conn = sqlite3.connect(p)
        rows = dict(conn.execute("SELECT key, value FROM settings").fetchall())
        conn.close()
    finally:
        os.remove(p)
    assert rows.get("prov:zai:model") == "glm-4.5-flash"
    assert "prov:zai:api_key" not in rows and "strata_api_key" not in rows
    # 本番の DB のキーには触らない
    assert db.get_setting("prov:zai:api_key") == ZKEY


def _restore(data):
    # 復元は実行中・待機中のジョブがあると断られるため、他のテストの残りを片付ける
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    return _client().post("/restore", files={"file": ("b.zip", data, "application/zip")},
                          follow_redirects=False)


def test_restore_carries_over_current_keys():
    db.set_setting("strata_api_key", LKEY)
    db.set_setting("prov:zai:api_key", ZKEY)
    zipped, _raw = _backup_db_bytes()
    assert _restore(zipped).status_code == 200
    assert db.get_setting("strata_api_key") == LKEY
    assert db.get_setting("prov:zai:api_key") == ZKEY


def test_restore_prefers_keys_in_backup():
    db.set_setting("prov:zai:api_key", ZKEY)
    _zip, raw = _backup_db_bytes()
    fd, p = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        with open(p, "wb") as f:
            f.write(raw)
        conn = sqlite3.connect(p)
        conn.execute("INSERT INTO settings(key, value) VALUES('prov:zai:api_key', 'from-backup')")
        conn.commit()
        conn.close()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.write(p, "harness.db")
    finally:
        os.remove(p)
    assert _restore(buf.getvalue()).status_code == 200
    assert db.get_setting("prov:zai:api_key") == "from-backup"
