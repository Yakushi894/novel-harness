"""ドラッグ＆ドロップのアップロード：失敗時にエラー内容を表示する分岐があること。"""
import main
from conftest import make_work
from fastapi.testclient import TestClient
from ui import scripts


def test_work_drop_checks_response_status():
    assert "if (!r.ok)" in scripts.DROP_SCRIPT_WORK
    assert "alert(" in scripts.DROP_SCRIPT_WORK
    w = make_work()
    html = TestClient(main.app).get(f"/works/{w['id']}").text
    assert "if (!r.ok)" in html


def test_index_drop_checks_response_status():
    assert "if (!r.ok)" in scripts.DROP_SCRIPT_INDEX
    assert "alert(" in scripts.DROP_SCRIPT_INDEX
