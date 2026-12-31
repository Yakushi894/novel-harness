"""#97 段階0：計測ログ（llm_calls.jsonl）に作品 ID とジョブ ID を残す。

- ワーカーがジョブを実行している間の呼び出しには、その作品 ID とジョブ ID が残る
- ジョブが終わった後や、ジョブ以外からの呼び出しでは null になる
- 失敗した呼び出しにも残る
"""
import json

import db
import llm
import pipeline
import pytest
from conftest import make_chapter, make_work


class _Stop(BaseException):
    pass


def _rows(p):
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture
def log_path(tmp_path, monkeypatch):
    p = tmp_path / "llm_calls.jsonl"
    monkeypatch.setenv("LLM_CALL_LOG", str(p))
    return p


def _run_worker_once(monkeypatch, handler):
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    w = dict(make_work())
    make_chapter(w, 1, status="outlined")
    jid = db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
                 " VALUES(?, 'generate_chapters', 'queued', '{}', ?, ?)", (w["id"], db.now(), db.now()))
    monkeypatch.setitem(pipeline.HANDLERS, "generate_chapters", lambda job, work: handler())

    def stop(_s):
        raise _Stop()

    monkeypatch.setattr(pipeline.time, "sleep", stop)
    pipeline.WORKER_PAUSED.clear()
    with pytest.raises(_Stop):
        pipeline.worker_loop()
    return w, jid


def test_worker_job_ids_are_logged(log_path, monkeypatch):
    w, jid = _run_worker_once(monkeypatch, lambda: llm.chat("auto", "s", "u", phase="第1章 本文を生成中"))
    rows = _rows(log_path)
    assert len(rows) == 1
    assert rows[0]["work_id"] == w["id"]
    assert rows[0]["job_id"] == jid
    assert rows[0]["phase"] == "第1章 本文を生成中"

    # ジョブの外の呼び出しには持ち越さない
    llm.chat("auto", "s", "u")
    rows = _rows(log_path)
    assert rows[-1]["work_id"] is None
    assert rows[-1]["job_id"] is None


def test_failed_job_call_keeps_ids_and_next_job_is_separate(log_path, monkeypatch):
    def boom():
        llm.chat("auto", "s", "u")
        raise RuntimeError("失敗")

    w1, j1 = _run_worker_once(monkeypatch, boom)
    w2, j2 = _run_worker_once(monkeypatch, lambda: llm.chat("auto", "s", "u"))
    rows = _rows(log_path)
    assert [(r["work_id"], r["job_id"]) for r in rows] == [(w1["id"], j1), (w2["id"], j2)]
    assert rows[0]["ok"] is True  # 呼び出し自体は成功し、工程の側で失敗している


def test_call_outside_job_has_null_ids(log_path):
    llm.set_call_log_job(None, None)
    llm.chat("auto", "s", "u")
    r = _rows(log_path)[0]
    assert "work_id" in r and r["work_id"] is None
    assert "job_id" in r and r["job_id"] is None
