"""#41 PR ④：設定画面の課金ガード（上限の必須化・警告ポップアップ・使用量の表示とリセット）。"""
import pytest
from fastapi.testclient import TestClient

import db
import main
import popups
import providers


@pytest.fixture(autouse=True)
def _reset():
    saved = [(r["key"], r["value"]) for r in db.q("SELECT key, value FROM settings")]
    db.run("DELETE FROM settings WHERE key LIKE 'prov:%' OR key='llm_provider'")
    db.run("DELETE FROM live_state WHERE key LIKE 'popup:%'")
    yield
    db.run("DELETE FROM settings")
    for k, v in saved:
        db.set_setting(k, v)
    db.run("DELETE FROM live_state WHERE key LIKE 'popup:%'")


def _post(**kw):
    data = {"llm_provider": "zai", "zai_consent": "1", "zai_api_key": "sk-test",
            "zai_model": "glm-5.3-flash", "sakura_model": "gpt-oss-120b", "sakura_plan": "paid"}
    data.update(kw)
    return TestClient(main.app).post("/settings", data=data, follow_redirects=False)


def test_paid_model_without_limits_cannot_be_used():
    r = _post()
    assert "limits" in r.headers["location"]
    assert providers.active_provider_id() == "local"
    pops = popups.unread()
    assert pops and pops[-1]["title"] == "課金の上限を設定してください"
    assert "glm-5.3-flash" in pops[-1]["body"] and "$0.15" in pops[-1]["body"]
    assert "課金モデルを使うには" in TestClient(main.app).get("/settings?" + r.headers["location"].split("?", 1)[1]).text


def test_paid_model_with_limits_warns_once():
    r = _post(zai_limit_calls="20", zai_limit_out_tokens="200000")
    assert "err=" not in r.headers["location"]
    assert providers.active_provider_id() == "zai"
    assert providers.billing_limits("zai") == (20, 200_000)
    pops = popups.unread()
    assert pops[-1]["title"] == "課金モデルが選ばれています"
    assert "呼び出し 20 回" in pops[-1]["body"]
    # 同じ設定のまま保存し直しても、警告を積み増さない
    db.run("DELETE FROM live_state WHERE key LIKE 'popup:%'")
    _post(zai_limit_calls="20", zai_limit_out_tokens="200000")
    assert popups.unread() == []


def test_free_model_needs_no_limits():
    r = _post(zai_model="glm-4.7-flash")
    assert "err=" not in r.headers["location"]
    assert providers.active_provider_id() == "zai"
    assert popups.unread() == []


def test_inactive_paid_sakura_does_not_block_saving():
    # 使っていない接続先（従量課金プランのさくら）の上限が未設定でも、保存は止めない
    r = _post(llm_provider="local")
    assert "err=" not in r.headers["location"]


def test_usage_card_and_reset():
    db.set_setting("prov:zai:usage_calls", "7")
    db.set_setting("prov:zai:usage_out_tokens", "12345")
    html = TestClient(main.app).get("/settings").text
    assert "課金モデルへの送信 7 回・出力 12,345 トークン" in html
    r = TestClient(main.app).post("/settings/usage/zai/reset", follow_redirects=False)
    assert r.status_code == 303
    assert providers.billing_usage("zai") == (0, 0)
    assert TestClient(main.app).post("/settings/usage/local/reset").status_code == 404
