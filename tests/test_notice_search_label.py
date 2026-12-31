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
    was_paused = pipeline.WORKER_PAUSED.is_set()
    pipeline.WORKER_PAUSED.clear()
    try:
        with pytest.raises(_Stop):
            pipeline.worker_loop()
    finally:
        if was_paused:
            pipeline.WORKER_PAUSED.set()
    return _notices(w["id"])


def test_word_search_notice_says_term_search(monkeypatch):
    notes = _run(monkeypatch, {"mode": "word", "term": "x"})
    assert any("「用語検索」を開始しました" in n for n in notes)
    assert any("「用語検索」が終了しました" in n for n in notes)
    assert not any("キャラクター検索" in n for n in notes)


def test_character_search_notice_keeps_character_label(monkeypatch):
    notes = _run(monkeypatch, {"mode": "character", "term": "x"})
    assert any("「キャラクター検索」を開始しました" in n for n in notes)


def test_character_search_end_notice_keeps_character_label(monkeypatch):
    notes = _run(monkeypatch, {"mode": "character", "term": "x"})
    assert any("「キャラクター検索」が終了しました" in n for n in notes)


def test_missing_mode_is_term_search(monkeypatch):
    notes = _run(monkeypatch, {"term": "x"})
    assert any("「用語検索」を開始しました" in n for n in notes)
    assert not any("キャラクター検索" in n for n in notes)


def test_broken_payload_is_term_search(monkeypatch):
    for raw in ("null", "[]", "{broken"):
        db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
        w = make_work()
        pipeline.enqueue(w["id"], "search_term", {})
        db.run("UPDATE jobs SET payload=? WHERE work_id=?", (raw, w["id"]))
        monkeypatch.setitem(pipeline.HANDLERS, "search_term", lambda job, work: None)

        def stop(_s):
            raise _Stop()

        monkeypatch.setattr(pipeline.time, "sleep", stop)
        was_paused = pipeline.WORKER_PAUSED.is_set()
        pipeline.WORKER_PAUSED.clear()
        try:
            with pytest.raises(_Stop):
                pipeline.worker_loop()
        finally:
            if was_paused:
                pipeline.WORKER_PAUSED.set()
        notes = _notices(w["id"])
        assert any("「用語検索」を開始しました" in n for n in notes), raw


def test_error_notice_uses_search_label(monkeypatch):
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    w = make_work()
    pipeline.enqueue(w["id"], "search_term", {"mode": "word", "term": "x"})

    def boom(job, work):
        raise RuntimeError("検索に失敗")

    monkeypatch.setitem(pipeline.HANDLERS, "search_term", boom)

    def stop(_s):
        raise _Stop()

    monkeypatch.setattr(pipeline.time, "sleep", stop)
    was_paused = pipeline.WORKER_PAUSED.is_set()
    pipeline.WORKER_PAUSED.clear()
    try:
        with pytest.raises(_Stop):
            pipeline.worker_loop()
    finally:
        if was_paused:
            pipeline.WORKER_PAUSED.set()
    notes = _notices(w["id"])
    assert any("「用語検索」がエラーで終了しました" in n for n in notes), notes
