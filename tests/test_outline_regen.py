"""#80：各章概要の再生成で、確認なしに本文が外れないこと。"""
import contextlib

import pytest

import db
import main
import pipeline
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient

_OUTLINE_3 = (
    "第1章 新しい始まり\n新しい概要1。\n\n"
    "第2章 新しい途中\n新しい概要2。\n\n"
    "第3章 新しい終わり\n新しい概要3。\n"
)
_OUTLINE_2 = (
    "第1章 新しい始まり\n新しい概要1。\n\n"
    "第2章 新しい途中\n新しい概要2。\n"
)


def _fake_outline(text):
    def chat(*a, **kw):
        phase = kw.get("phase") or ""
        if "章概要" in phase:
            return text
        return ""
    return chat


def _chapters(work):
    return db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))


def _orphan_artifacts(work_id):
    return db.q(
        "SELECT a.* FROM artifacts a "
        "LEFT JOIN chapters c ON a.chapter_id=c.id "
        "WHERE a.work_id=? AND a.chapter_id IS NOT NULL AND c.id IS NULL",
        (work_id,))


def _work_with_bodies(num=3):
    w = make_work(num_chapters=num)
    chapters = []
    for n in range(1, num + 1):
        ch = make_chapter(w, n, title=f"旧題{n}", outline=f"旧概要{n}", status="final")
        pipeline.save_artifact(w, ch, "final", f"ch{n:03d}.txt", f"第{n}章の本文")
        chapters.append(ch)
    return w, chapters


def test_outline_regen_keeps_same_number_bodies(monkeypatch):
    w, old = _work_with_bodies(3)
    old_ids = [c["id"] for c in old]
    monkeypatch.setattr(pipeline.llm, "chat", _fake_outline(_OUTLINE_3))
    pipeline.do_outline({}, w)

    chs = _chapters(w)
    assert [c["id"] for c in chs] == old_ids
    assert [c["title"] for c in chs] == ["新しい始まり", "新しい途中", "新しい終わり"]
    assert [c["outline"] for c in chs] == ["新しい概要1。", "新しい概要2。", "新しい概要3。"]
    for n, ch in enumerate(chs, start=1):
        art = pipeline.latest_artifact(w["id"], ch["id"], "final")
        assert art is not None
        assert pipeline.read_text(art["path"]) == f"第{n}章の本文"
    assert _orphan_artifacts(w["id"]) == []

    text, used, _drafts = main.build_combined_text(w, include_draft=False)
    assert used == 3
    assert "第1章の本文" in text
    assert "第3章の本文" in text


def test_outline_regen_drops_removed_chapters_without_orphans(monkeypatch):
    w, old = _work_with_bodies(3)
    db.run("UPDATE works SET num_chapters=? WHERE id=?", (2, w["id"]))
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    dropped_id = old[2]["id"]
    monkeypatch.setattr(pipeline.llm, "chat", _fake_outline(_OUTLINE_2))
    pipeline.do_outline({}, w)

    chs = _chapters(w)
    assert [c["number"] for c in chs] == [1, 2]
    assert [c["id"] for c in chs] == [old[0]["id"], old[1]["id"]]
    assert db.one("SELECT id FROM chapters WHERE id=?", (dropped_id,)) is None
    assert db.q("SELECT id FROM artifacts WHERE chapter_id=?", (dropped_id,)) == []
    assert _orphan_artifacts(w["id"]) == []

    kept = pipeline.latest_artifact(w["id"], old[0]["id"], "final")
    assert pipeline.read_text(kept["path"]) == "第1章の本文"
    archived = pipeline.latest_artifact(w["id"], None, "backup")
    assert archived is not None
    assert "第3章の本文" in pipeline.read_text(archived["path"])


def test_outline_regen_keeps_chapter0(monkeypatch):
    w = make_work(num_chapters=2)
    db.run("UPDATE works SET continuation=1 WHERE id=?", (w["id"],))
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    c0 = make_chapter(w, 0, title="既存文書", outline="", status="final")
    pipeline.save_artifact(w, c0, "final", "ch000.txt", "読み込んだ原稿")
    c1 = make_chapter(w, 1, title="旧題1", outline="旧概要1", status="final")
    pipeline.save_artifact(w, c1, "final", "ch001.txt", "第1章の本文")
    make_chapter(w, 2, title="旧題2", outline="旧概要2", status="outlined")
    monkeypatch.setattr(pipeline.llm, "chat", _fake_outline(_OUTLINE_2))
    pipeline.do_outline({}, w)

    chs = _chapters(w)
    assert [c["number"] for c in chs] == [0, 1, 2]
    assert chs[0]["id"] == c0["id"]
    art0 = pipeline.latest_artifact(w["id"], c0["id"], "final")
    assert pipeline.read_text(art0["path"]) == "読み込んだ原稿"
    art1 = pipeline.latest_artifact(w["id"], c1["id"], "final")
    assert pipeline.read_text(art1["path"]) == "第1章の本文"


def test_outline_job_requires_confirm_when_body_exists():
    w, _chs = _work_with_bodies(2)
    client = TestClient(main.app)

    page = client.get(f"/works/{w['id']}")
    assert page.status_code == 200
    assert "confirm_outline" in page.text
    assert "本文のある章があります" in page.text

    r = client.post(f"/works/{w['id']}/jobs", data={"kind": "outline"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.q("SELECT id FROM jobs WHERE work_id=? AND kind='outline'", (w["id"],)) == []
    notices = db.q("SELECT body FROM notices WHERE work_id=?", (w["id"],))
    assert any("確認してから実行" in n["body"] for n in notices)

    r = client.post(
        f"/works/{w['id']}/jobs",
        data={"kind": "outline", "confirm_outline": "1"},
        follow_redirects=False)
    assert r.status_code == 303
    jobs = db.q("SELECT id FROM jobs WHERE work_id=? AND kind='outline'", (w["id"],))
    assert len(jobs) == 1


def test_outline_job_without_body_needs_no_confirm():
    w = make_work(num_chapters=2)
    make_chapter(w, 1, title="始まり", outline="概要1")
    client = TestClient(main.app)

    page = client.get(f"/works/{w['id']}")
    assert "confirm_outline" not in page.text

    r = client.post(f"/works/{w['id']}/jobs", data={"kind": "outline"},
                    follow_redirects=False)
    assert r.status_code == 303
    jobs = db.q("SELECT id FROM jobs WHERE work_id=? AND kind='outline'", (w["id"],))
    assert len(jobs) == 1


def _backup_texts(work_id):
    rows = db.q(
        "SELECT path FROM artifacts WHERE work_id=? AND chapter_id IS NULL AND kind='backup' "
        "ORDER BY id", (work_id,))
    return [pipeline.read_text(r["path"]) for r in rows]


def test_outline_regen_keeps_previous_removed_backups(monkeypatch):
    w, old = _work_with_bodies(3)
    db.run("UPDATE works SET num_chapters=? WHERE id=?", (2, w["id"]))
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    monkeypatch.setattr(pipeline.llm, "chat", _fake_outline(_OUTLINE_2))
    pipeline.do_outline({}, w)
    first = _backup_texts(w["id"])
    assert any("第3章の本文" in t for t in first)

    c3 = make_chapter(w, 3, title="再び", outline="概要3", status="final")
    pipeline.save_artifact(w, c3, "final", "ch003.txt", "第3章の新しい本文")
    pipeline.do_outline({}, w)
    texts = _backup_texts(w["id"])
    assert any("第3章の本文" in t for t in texts)
    assert any("第3章の新しい本文" in t for t in texts)
    assert _orphan_artifacts(w["id"]) == []


def test_outline_regen_archives_revised_and_draft(monkeypatch):
    w = make_work(num_chapters=2)
    c1 = make_chapter(w, 1, title="旧題1", outline="旧概要1", status="final")
    c2 = make_chapter(w, 2, title="旧題2", outline="旧概要2", status="final")
    pipeline.save_artifact(w, c1, "final", "ch001.txt", "第1章の本文")
    pipeline.save_artifact(w, c2, "draft", "ch002.txt", "第2章の下書き")
    pipeline.save_artifact(w, c2, "revised", "ch002.txt", "第2章の修正稿")
    pipeline.save_artifact(w, c2, "final", "ch002.txt", "第2章の完成稿")
    db.run("UPDATE works SET num_chapters=? WHERE id=?", (1, w["id"]))
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    monkeypatch.setattr(pipeline.llm, "chat", _fake_outline(
        "第1章 新しい始まり\n新しい概要1。\n"))
    pipeline.do_outline({}, w)

    texts = _backup_texts(w["id"])
    assert any("第2章の下書き" in t for t in texts)
    assert any("第2章の修正稿" in t for t in texts)
    assert any("第2章の完成稿" in t for t in texts)
    assert db.q("SELECT id FROM artifacts WHERE chapter_id=?", (c2["id"],)) == []
    assert _orphan_artifacts(w["id"]) == []
    kept = pipeline.latest_artifact(w["id"], c1["id"], "final")
    assert pipeline.read_text(kept["path"]) == "第1章の本文"


def test_outline_save_rolls_back_on_error(monkeypatch):
    w, old = _work_with_bodies(3)
    real = db.transaction

    class _FailingConn:
        def __init__(self, conn):
            self._conn = conn
            self._n = 0

        def execute(self, sql, args=()):
            self._n += 1
            if self._n >= 2:
                raise RuntimeError("injected")
            return self._conn.execute(sql, args)

    @contextlib.contextmanager
    def failing():
        with real() as conn:
            yield _FailingConn(conn)

    monkeypatch.setattr(pipeline.db, "transaction", failing)
    with pytest.raises(RuntimeError, match="injected"):
        pipeline.save_outline_chapters(w, {1: ("新1", "概要1"), 2: ("新2", "概要2")})

    chs = _chapters(w)
    assert [c["id"] for c in chs] == [c["id"] for c in old]
    for n, ch in enumerate(old, start=1):
        art = pipeline.latest_artifact(w["id"], ch["id"], "final")
        assert art is not None
        assert pipeline.read_text(art["path"]) == f"第{n}章の本文"


def test_outline_regen_cancels_queued_jobs_for_dropped_chapter(monkeypatch):
    w, old = _work_with_bodies(3)
    dropped_id = old[2]["id"]
    db.run(
        "INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?)",
        (w["id"], "regen_chapter", "queued",
         db.dumps({"chapter_id": dropped_id}), db.now(), db.now()))
    db.run("UPDATE works SET num_chapters=? WHERE id=?", (2, w["id"]))
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    monkeypatch.setattr(pipeline.llm, "chat", _fake_outline(_OUTLINE_2))
    pipeline.do_outline({}, w)

    job = db.one("SELECT status FROM jobs WHERE work_id=? AND kind='regen_chapter'", (w["id"],))
    assert job["status"] == "cancelled"
    with pytest.raises(RuntimeError, match="見つかりません"):
        pipeline.do_regen_chapter(
            {"payload": db.dumps({"chapter_id": dropped_id})}, w)
