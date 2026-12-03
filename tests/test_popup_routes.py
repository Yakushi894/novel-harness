"""#41 PR ③：ポップアップの受け渡し（/popups.json・ack・/popups.js）と全ページへの組み込み。"""
import pytest
from fastapi.testclient import TestClient

import db
import main
import popups


@pytest.fixture(autouse=True)
def _clean():
    db.run("DELETE FROM live_state WHERE key LIKE 'popup:%'")
    yield
    db.run("DELETE FROM live_state WHERE key LIKE 'popup:%'")


def test_popups_json_and_ack():
    c = TestClient(main.app)
    pid = popups.push("fallback", "フォールバックしました", "<script>alert(1)</script>本文")
    r = c.get("/popups.json")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    items = r.json()["popups"]
    assert items[0]["id"] == pid
    # 本文はプレーンテキストのまま渡し、画面では textContent で入れる（HTML として解釈させない）
    assert items[0]["body"] == "<script>alert(1)</script>本文"
    assert c.post(f"/popups/{pid}/ack").json() == {"ok": True}
    assert c.get("/popups.json").json()["popups"] == []


def test_popups_js_uses_text_content():
    r = TestClient(main.app).get("/popups.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    assert "textContent" in r.text and "innerHTML" not in r.text


def test_every_page_loads_popup_script():
    c = TestClient(main.app)
    for path in ("/", "/settings", "/glossary"):
        assert "<script src='/popups.js' defer></script>" in c.get(path).text
