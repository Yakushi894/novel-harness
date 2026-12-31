"""ジョブ履歴の工程名：履歴専用の種別と用語検索を日本語で表示すること。"""
import db
import main
from conftest import make_work
from fastapi.testclient import TestClient


def _add_job(work, kind, payload="{}"):
    db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at) VALUES(?,?,?,?,?,?)",
           (work["id"], kind, "done", payload, db.now(), db.now()))


def _page(work):
    return TestClient(main.app).get(f"/works/{work['id']}").text


def test_history_only_kind_has_japanese_label():
    w = make_work()
    _add_job(w, "regen_state")
    html = _page(w)
    assert "終了状態の再生成" in html
    assert "regen_state ―" not in html


def test_word_search_is_labeled_as_term_search():
    w = make_work()
    _add_job(w, "search_term", '{"mode": "word", "term": "x"}')
    html = _page(w)
    assert "用語検索" in html
    assert "キャラクター検索" not in html


def test_character_search_keeps_character_label():
    w = make_work()
    _add_job(w, "search_term", '{"mode": "character", "term": "x"}')
    assert "キャラクター検索" in _page(w)
