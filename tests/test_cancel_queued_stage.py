"""待機中ジョブの取り消しで、作品の状態が「生成中」などのまま残らないこと（#83）。

work_job はジョブ登録前に状態を変える。ワーカーを起動しない TestClient で
待機中のまま取り消し、状態が成果物・章から再計算されることを確かめる。
"""
import db
import main
import pipeline
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)


def _stage(wid):
    return db.one("SELECT stage FROM works WHERE id=?", (wid,))["stage"]


def _latest_job(wid):
    return db.one("SELECT * FROM jobs WHERE work_id=? ORDER BY id DESC", (wid,))


def test_cancel_queued_generate_restores_draft():
    w = make_work()
    r = client.post(f"/works/{w['id']}/jobs", data={"kind": "generate_chapters"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert _stage(w["id"]) == "generating"
    job = _latest_job(w["id"])
    assert job["status"] == "queued"
    r = client.post(f"/jobs/{job['id']}/cancel", follow_redirects=False)
    assert r.status_code == 303
    assert db.one("SELECT status FROM jobs WHERE id=?", (job["id"],))["status"] == "cancelled"
    assert _stage(w["id"]) == "draft"


def test_cancel_queued_outline_restores_from_chapters():
    w = make_work()
    make_chapter(w, 1, title="始まり", outline="概要1")
    db.run("UPDATE works SET stage=? WHERE id=?", ("outline_review", w["id"]))
    client.post(f"/works/{w['id']}/jobs", data={"kind": "outline"}, follow_redirects=False)
    assert _stage(w["id"]) == "outlining"
    job = _latest_job(w["id"])
    client.post(f"/jobs/{job['id']}/cancel", follow_redirects=False)
    assert _stage(w["id"]) == "outline_review"


def test_cancel_queued_keeps_stage_while_another_job_active():
    w = make_work()
    client.post(f"/works/{w['id']}/jobs", data={"kind": "generate_chapters"},
                follow_redirects=False)
    # 別工程を待機列に足す（状態は generating のまま）
    pipeline.enqueue(w["id"], "outline")
    gen = db.one("SELECT * FROM jobs WHERE work_id=? AND kind='generate_chapters'", (w["id"],))
    client.post(f"/jobs/{gen['id']}/cancel", follow_redirects=False)
    assert _stage(w["id"]) == "generating"
    left = db.one("SELECT status FROM jobs WHERE work_id=? AND kind='outline'", (w["id"],))
    assert left["status"] == "queued"


def test_cancel_queued_generate_restores_plans_ready():
    w = make_work()
    ch = make_chapter(w, 1, title="始まり", outline="概要1")
    pipeline.save_artifact(w, ch, "plan", "ch001_plan.txt", "展開計画")
    db.run("UPDATE works SET stage=? WHERE id=?", ("plans_ready", w["id"]))
    client.post(f"/works/{w['id']}/jobs", data={"kind": "generate_chapters"},
                follow_redirects=False)
    assert _stage(w["id"]) == "generating"
    job = _latest_job(w["id"])
    client.post(f"/jobs/{job['id']}/cancel", follow_redirects=False)
    assert _stage(w["id"]) == "plans_ready"


def test_cancel_queued_revise_keeps_wait_model():
    w = make_work()
    ch = make_chapter(w, 1, title="始まり", outline="概要1", status="generated")
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文")
    db.run("UPDATE works SET stage=? WHERE id=?", ("wait_model", w["id"]))
    client.post(f"/works/{w['id']}/jobs", data={"kind": "revise_all"},
                follow_redirects=False)
    assert _stage(w["id"]) == "wait_model"
    job = _latest_job(w["id"])
    client.post(f"/jobs/{job['id']}/cancel", follow_redirects=False)
    assert _stage(w["id"]) == "wait_model"


def test_cancel_queued_search_does_not_rewrite_wait_model():
    w = make_work()
    ch = make_chapter(w, 1, title="始まり", outline="概要1", status="generated")
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文")
    db.run("UPDATE works SET stage=? WHERE id=?", ("wait_model", w["id"]))
    pipeline.enqueue(w["id"], "search_term", {"mode": "word", "term": "用語"})
    job = _latest_job(w["id"])
    client.post(f"/jobs/{job['id']}/cancel", follow_redirects=False)
    assert _stage(w["id"]) == "wait_model"


def test_progress_stage_prefers_plans_ready_over_outline_review():
    w = make_work()
    ch = make_chapter(w, 1, title="始まり", outline="概要1")
    pipeline.save_artifact(w, ch, "plan", "ch001_plan.txt", "展開計画")
    assert pipeline.progress_stage(w["id"]) == "plans_ready"


def test_cancel_queued_without_saved_stage_falls_back_to_plans_ready():
    w = make_work()
    ch = make_chapter(w, 1, title="始まり", outline="概要1")
    pipeline.save_artifact(w, ch, "plan", "ch001_plan.txt", "展開計画")
    db.run("UPDATE works SET stage=? WHERE id=?", ("generating", w["id"]))
    jid = db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
                 " VALUES(?,?,?,'{}',?,?)",
                 (w["id"], "generate_chapters", "queued", db.now(), db.now()))
    client.post(f"/jobs/{jid}/cancel", follow_redirects=False)
    assert _stage(w["id"]) == "plans_ready"


def test_cancel_running_job_does_not_restore_stage():
    w = make_work()
    db.run("UPDATE works SET stage=? WHERE id=?", ("generating", w["id"]))
    jid = db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
                 " VALUES(?,?,?,'{}',?,?)",
                 (w["id"], "generate_chapters", "running", db.now(), db.now()))
    client.post(f"/jobs/{jid}/cancel", follow_redirects=False)
    assert db.one("SELECT status FROM jobs WHERE id=?", (jid,))["status"] == "cancelled"
    # 実行中の停止はワーカー側が cancelled にする。ここでは状態を触らない
    assert _stage(w["id"]) == "generating"
