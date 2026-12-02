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


def test_phase_text_and_work_page_while_running():
    """生成中（live:phase あり）の作品ページが落ちないこと（v1.100 の回帰）。

    _phase_text が fmt_dur / time を引けず NameError になり、生成中の
    作品ページが 500 になっていた（#16 段階2の移設時の依存漏れ）。
    """
    import time as _t

    from fastapi.testclient import TestClient

    import main
    from ui import layout

    w = make_work(num_chapters=1)
    now = db.now()
    db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
           " VALUES(?, 'body', 'running', '{}', ?, ?)", (w["id"], now, now))
    db.set_live(f"live:phase:{w['id']}", "第1章 本文を生成中")
    db.set_live(f"live:phase_state:{w['id']}", "gen")
    db.set_live(f"live:phase_at:{w['id']}", str(int(_t.time()) - 65))
    try:
        text = layout._phase_text(w["id"])
        assert "第1章 本文を生成中" in text and "1分" in text
        r = TestClient(main.app).get(f"/works/{w['id']}")
        assert r.status_code == 200
        assert "処理：" in r.text
    finally:
        db.set_live(f"live:phase:{w['id']}", "")
        db.set_live(f"live:phase_state:{w['id']}", "")
        db.set_live(f"live:phase_at:{w['id']}", "")
        db.run("DELETE FROM jobs WHERE work_id=?", (w["id"],))
