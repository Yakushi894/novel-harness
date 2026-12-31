"""スモークテスト：実アプリを通しで起動し、作品作成→概要ジョブ→画面表示まで。

TestClient の起動でワーカーも立ち上がるため、このファイルは最後に実行する
（他の単体テストはワーカー不在前提。順番は conftest.py で固定している）。
"""
import time

import db
import main
import pipeline
from fastapi.testclient import TestClient


def test_smoke_flow():
    # 他のテストが残した待機中のジョブを、ここで起動するワーカーに処理させない
    db.run("DELETE FROM jobs WHERE status='queued'")
    with TestClient(main.app) as client:
        r = client.get("/")
        assert r.status_code == 200
        r = client.get("/settings")
        assert r.status_code == 200
        assert f"novel-harness v{main.APP_VERSION}" in r.text

        r = client.post(
            "/works",
            data={"title": "スモーク作品", "request": "港町の物語", "num_chapters": 3},
            follow_redirects=False,
        )
        assert r.status_code == 303
        w = db.one("SELECT * FROM works WHERE title='スモーク作品'")
        assert w is not None
        wid = w["id"]

        r = client.post(f"/works/{wid}/jobs", data={"kind": "outline"}, follow_redirects=False)
        assert r.status_code == 303

        job = None
        deadline = time.time() + 60
        while time.time() < deadline:
            job = db.one(
                "SELECT * FROM jobs WHERE work_id=? AND kind='outline' ORDER BY id DESC", (wid,))
            if job and job["status"] in ("done", "failed"):
                break
            time.sleep(0.5)
        assert job is not None and job["status"] == "done", f"outline job: {job}"

        chs = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (wid,))
        assert len(chs) >= 3
        assert all((c["outline"] or "").strip() for c in chs)

        r = client.get(f"/works/{wid}")
        assert r.status_code == 200
        r = client.get(f"/chapters/{chs[0]['id']}")
        assert r.status_code == 200

        # /health（#13）：正常時は 200、ワーカー停止・DB 異常は 503
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["db"] is True and body["worker"] is True
        assert body["schema_too_new"] is False

        orig_alive = pipeline.worker_alive
        pipeline.worker_alive = lambda: False
        try:
            r = client.get("/health")
            assert r.status_code == 503
            assert r.json()["ok"] is False and r.json()["worker"] is False
        finally:
            pipeline.worker_alive = orig_alive

        orig_one = db.one

        def _boom(*a, **k):
            raise RuntimeError("db down")

        db.one = _boom
        try:
            r = client.get("/health")
            assert r.status_code == 503
            assert r.json()["ok"] is False and r.json()["db"] is False
        finally:
            db.one = orig_one
