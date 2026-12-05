"""実行中ジョブの行に現在の処理フェーズ（live:phase）を出す。

サイドバーだけに出ていた「処理：第N章 …を生成中」を、作品ページと
章ページのジョブ一覧フラグメントの実行中行にも出す（オーナー要望）。
ページ全体だとサイドバーの同表示と区別できないため、フラグメント
生成関数を直接検証する。
"""
import time

import db
from conftest import make_work
from ui import helpers


def _job(wid, status="running", kind="regen_full"):
    jid = db.run(
        "INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
        " VALUES(?,?,?,'{}',?,?)", (wid, kind, status, db.now(), db.now()))
    return db.one("SELECT * FROM jobs WHERE id=?", (jid,))


def _set_phase(wid, label="第11章 本文を生成中"):
    db.set_live(f"live:phase:{wid}", label)
    db.set_live(f"live:phase_state:{wid}", "gen")
    db.set_live(f"live:phase_at:{wid}", str(int(time.time())))


def _clear_phase(wid):
    for k in ("phase", "phase_state", "phase_at"):
        db.set_live(f"live:{k}:{wid}", "")


def test_phase_shown_under_running_job_work_fragment():
    w = make_work()
    j = _job(w["id"])
    _set_phase(w["id"])
    html = helpers._jobs_html(w, [j])
    assert "処理：第11章 本文を生成中" in html
    _clear_phase(w["id"])


def test_phase_shown_under_running_job_chapter_fragment():
    w = make_work()
    j = _job(w["id"])
    _set_phase(w["id"])
    html = helpers._chapter_jobs_html([j])
    assert "処理：第11章 本文を生成中" in html
    _clear_phase(w["id"])


def test_phase_not_shown_for_done_job():
    w = make_work()
    j = _job(w["id"], status="done")
    _set_phase(w["id"])
    html = helpers._jobs_html(w, [j])
    assert "処理：" not in html
    _clear_phase(w["id"])


def test_no_phase_no_line():
    w = make_work()
    j = _job(w["id"])
    _clear_phase(w["id"])
    html = helpers._jobs_html(w, [j])
    assert "処理：" not in html
