"""ジョブ状態の条件付き更新（#22）。

- 停止（取消）は queued / running のジョブだけを cancelled にする
- ワーカーは queued のジョブだけを running にする（取り出し直後の停止を尊重）
- 終了時の done / failed は running のジョブだけを更新する（cancelled を上書きしない）
"""
import db
import main
import pipeline
from conftest import make_work
from fastapi.testclient import TestClient


def _job(wid, status):
    return db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
                  " VALUES(?,?,?,'{}',?,?)", (wid, "outline", status, db.now(), db.now()))


def _status(jid):
    return db.one("SELECT status FROM jobs WHERE id=?", (jid,))["status"]


def test_cancel_only_queued_or_running():
    w = make_work()
    ids = {s: _job(w["id"], s) for s in ("queued", "running", "done", "failed", "cancelled")}
    # with を使わない＝lifespan（ワーカー）を起動しない
    client = TestClient(main.app)
    for jid in ids.values():
        r = client.post(f"/jobs/{jid}/cancel", follow_redirects=False)
        assert r.status_code == 303
    assert _status(ids["queued"]) == "cancelled"
    assert _status(ids["running"]) == "cancelled"
    # 古い画面の「取消」でも、完了・失敗の履歴は変わらない
    assert _status(ids["done"]) == "done"
    assert _status(ids["failed"]) == "failed"
    assert _status(ids["cancelled"]) == "cancelled"


def test_claim_job_skips_cancelled():
    w = make_work()
    jid = _job(w["id"], "queued")
    db.run("UPDATE jobs SET status='cancelled' WHERE id=?", (jid,))  # 取り出し直後に停止
    assert pipeline.claim_job(jid) is False
    assert _status(jid) == "cancelled"

    jid2 = _job(w["id"], "queued")
    assert pipeline.claim_job(jid2) is True
    assert _status(jid2) == "running"
    assert pipeline.claim_job(jid2) is False  # 二重に取り出さない


def test_finish_job_does_not_overwrite_cancelled():
    w = make_work()
    jid = _job(w["id"], "running")
    db.run("UPDATE jobs SET status='cancelled' WHERE id=?", (jid,))  # 実行中に停止
    assert pipeline.finish_job(jid, "done") is False
    assert pipeline.finish_job(jid, "failed", "boom") is False
    assert _status(jid) == "cancelled"

    jid2 = _job(w["id"], "running")
    assert pipeline.finish_job(jid2, "failed", "boom") is True
    row = db.one("SELECT status, error FROM jobs WHERE id=?", (jid2,))
    assert row["status"] == "failed" and row["error"] == "boom"

    jid3 = _job(w["id"], "running")
    assert pipeline.finish_job(jid3, "done") is True
    assert _status(jid3) == "done"
