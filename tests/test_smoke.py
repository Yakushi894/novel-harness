"""スモークテスト：実アプリを通しで起動し、作品作成→概要ジョブ→画面表示まで。

TestClient の起動でワーカーも立ち上がるため、このファイルが最後に
実行されるよう名前を後にしている（他の単体テストはワーカー不在前提）。
"""
import time

import db
import main
from fastapi.testclient import TestClient


def test_smoke_flow():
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
