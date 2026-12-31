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
