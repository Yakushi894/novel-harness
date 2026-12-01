"""main.enqueue の二重投入防止と main._display_stage の復旧表示（DESIGN §97・§95）。"""
import db
import main
import pipeline
from conftest import make_chapter, make_work


def _jobs(wid, kind):
    return db.q("SELECT * FROM jobs WHERE work_id=? AND kind=? ORDER BY id", (wid, kind))


def _insert_job(wid, kind, status):
    return db.run(
        "INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
        " VALUES(?,?,?,'{}',?,?)", (wid, kind, status, db.now(), db.now()))


def test_enqueue_dedup_and_rerun_after_done():
    w = make_work()
    for _ in range(3):
        main.enqueue(w["id"], "outline")
    assert len(_jobs(w["id"], "outline")) == 1  # 連投しても1件だけ
    main.enqueue(w["id"], "outline", {"chapter_id": 999})
    assert len(_jobs(w["id"], "outline")) == 2  # payload が違えば別ジョブ
    db.run("UPDATE jobs SET status='done' WHERE work_id=? AND kind='outline'", (w["id"],))
    main.enqueue(w["id"], "outline")
    assert len(_jobs(w["id"], "outline")) == 3  # 終了後は再実行できる


def test_display_stage_recovered_after_later_success():
    w = make_work()
    db.run("UPDATE works SET stage='failed' WHERE id=?", (w["id"],))
    _insert_job(w["id"], "outline", "failed")
    _insert_job(w["id"], "regen_chapter", "done")  # 失敗より後に成功
    ch = make_chapter(w, 1)
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文")
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    assert main._display_stage(w) == "body_ready"


def test_display_stage_stays_failed_without_recovery():
    w = make_work()
    db.run("UPDATE works SET stage='failed' WHERE id=?", (w["id"],))
    _insert_job(w["id"], "outline", "failed")
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    assert main._display_stage(w) == "failed"
