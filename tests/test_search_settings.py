"""#51：設定画面の「Web検索で調べる辞典」。"""
import pytest
from fastapi.testclient import TestClient

import db
import main


@pytest.fixture(autouse=True)
def _reset():
    saved = [(r["key"], r["value"]) for r in db.q("SELECT key, value FROM settings")]
    db.run("DELETE FROM settings WHERE key='search_sources'")
    yield
    db.run("DELETE FROM settings")
    for k, v in saved:
        db.set_setting(k, v)


def _post(data):
    return TestClient(main.app).post("/settings", data=data, follow_redirects=False)


def test_settings_shows_all_sources_checked_by_default():
    html = TestClient(main.app).get("/settings").text
    for sid in ("wiktionary", "wikipedia", "pixiv", "nicopedia", "web"):
        assert f"name='search_source' value='{sid}' checked" in html


def test_save_subset_and_reject_all_off():
    r = _post({"search_sources_form": "1", "search_source": ["pixiv", "web"]})
    assert "err=" not in r.headers["location"]
    assert db.get_setting("search_sources") == "pixiv,web"
    r = _post({"search_sources_form": "1"})
    assert "sources" in r.headers["location"]
    assert db.get_setting("search_sources") == "pixiv,web"  # 全部 OFF は保存しない


def test_old_form_without_sources_field_changes_nothing():
    db.set_setting("search_sources", "wikipedia")
    _post({"temperature": "0.7"})
    assert db.get_setting("search_sources") == "wikipedia"
