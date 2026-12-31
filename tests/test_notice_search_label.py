"""ジョブ開始・終了のお知らせで、用語検索を「キャラクター検索」と出さない（#123 の残り）。"""
import pytest

import db
import pipeline
from conftest import make_work


class _Stop(Exception):
    pass


def _notices(work_id):
    return [r["body"] for r in db.q(
        "SELECT body FROM notices WHERE work_id=? ORDER BY id", (work_id,))]


def _run(monkeypatch, payload):
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    w = make_work()
    pipeline.enqueue(w["id"], "search_term", payload)
    monkeypatch.setitem(pipeline.HANDLERS, "search_term", lambda job, work: None)

    def stop(_s):
        raise _Stop()

    monkeypatch.setattr(pipeline.time, "sleep", stop)
    pipeline.WORKER_PAUSED.clear()
    with pytest.raises(_Stop):
        pipeline.worker_loop()
    return _notices(w["id"])


def test_word_search_notice_says_term_search(monkeypatch):
    notes = _run(monkeypatch, {"mode": "word", "term": "x"})
    assert any("「用語検索」を開始しました" in n for n in notes)
    assert any("「用語検索」が終了しました" in n for n in notes)
    assert not any("キャラクター検索" in n for n in notes)


def test_character_search_notice_keeps_character_label(monkeypatch):
    notes = _run(monkeypatch, {"mode": "character", "term": "x"})
    assert any("「キャラクター検索」を開始しました" in n for n in notes)
