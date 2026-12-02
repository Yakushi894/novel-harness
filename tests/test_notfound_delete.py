"""存在しない ID の扱いと削除ガードのテスト（Issue #11）。

TestClient は `with` なしで使う（ワーカーを起動しない）。
"""
import time

import db
import main
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient


def _client():
    return TestClient(main.app)


def _add_job(work_id, status="queued"):
    db.run("INSERT INTO jobs (work_id, kind, status, payload, created_at, updated_at) "
           "VALUES (?, 'outline', ?, '{}', ?, ?)", (work_id, status, time.time(), time.time()))


def test_download_missing_work_404():
    r = _client().get("/works/9999/download")
    assert r.status_code == 404


def test_upload_missing_work_404():
    r = _client().post("/works/9999/upload",
                       files={"file": ("a.txt", b"hello")})
    assert r.status_code == 404


def test_single_act_missing_work_404():
    r = _client().post("/works/9999/single_act", data={"notes": ""})
    assert r.status_code == 404


def test_work_delete_blocked_by_active_job():
    w = make_work()
    _add_job(w["id"], "queued")
    c = _client()
    r = c.post(f"/works/{w['id']}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/works/{w['id']}"
    assert db.one("SELECT * FROM works WHERE id=?", (w["id"],)) is not None
    # ジョブが終われば従来どおり削除できる
    db.run("UPDATE jobs SET status='done' WHERE work_id=?", (w["id"],))
    r = c.post(f"/works/{w['id']}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert db.one("SELECT * FROM works WHERE id=?", (w["id"],)) is None


def test_chapter_delete_blocked_by_work_job():
    w = make_work()
    ch = make_chapter(w, 1)
    _add_job(w["id"], "running")
    c = _client()
    r = c.post(f"/chapters/{ch['id']}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert db.one("SELECT * FROM chapters WHERE id=?", (ch["id"],)) is not None
    db.run("DELETE FROM jobs WHERE work_id=?", (w["id"],))
    r = c.post(f"/chapters/{ch['id']}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert db.one("SELECT * FROM chapters WHERE id=?", (ch["id"],)) is None
