"""トースト通知（Issue #2 提案3・簡易版）の配信確認。

JS の挙動そのものは node のスタブ DOM で別途検証済み。ここでは
「対象フォームに data-toast が付く」「全ページにトースト用 JS/CSS が
配信される」ことを固定する。
"""
import main
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient


def _client():
    return TestClient(main.app)


def test_settings_form_has_toast():
    r = _client().get("/settings")
    assert r.status_code == 200
    assert "data-toast='設定を保存しました'" in r.text
    assert "nh:toast" in r.text  # トースト用スクリプト
    assert "#nhToast" in r.text  # トースト用 CSS


def test_work_and_chapter_forms_have_toast():
    w = make_work()
    ch = make_chapter(w, 1)
    r = _client().get(f"/works/{w['id']}")
    assert r.status_code == 200
    assert "data-toast='作品情報を保存しました'" in r.text
    assert "data-toast='概要を保存しました'" in r.text
    r = _client().get(f"/chapters/{ch['id']}")
    assert r.status_code == 200
    assert "data-toast='概要を保存しました'" in r.text
