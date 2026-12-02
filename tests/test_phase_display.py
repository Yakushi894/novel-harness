"""生成中の「処理：…」表示の回帰テスト（v1.98〜v1.99 の NameError）。

#16 の分割で _phase_text が ui/layout.py に移った際、fmt_dur と time を
import し損ね、生成ジョブの実行中（live:phase_at がある間）に作品ページと
live.json が 500 になっていた。既存のスナップショットは実行中ジョブの無い
状態しか描かないため、ここで実行中の状態を作って描画を確かめる。
"""
import time

import db
import main
from conftest import make_work
from fastapi.testclient import TestClient
from ui import helpers, layout


def _set_running_phase(wid):
    db.set_live(f"live:phase:{wid}", "第1章 本文を生成中")
    db.set_live(f"live:phase_state:{wid}", "gen")
    db.set_live(f"live:phase_at:{wid}", str(int(time.time()) - 25))
    db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
           " VALUES(?,?,?,'{}',?,?)", (wid, "outline", "running", db.now(), db.now()))


def _clear(wid):
    for k in ("phase", "phase_state", "phase_at"):
        db.set_live(f"live:{k}:{wid}", "")
    db.run("UPDATE jobs SET status='done' WHERE work_id=? AND status='running'", (wid,))


def test_phase_text_with_elapsed():
    w = make_work()
    _set_running_phase(w["id"])
    try:
        text = layout._phase_text(w["id"])
        assert text.startswith("処理：第1章 本文を生成中・生成中（")
        assert "秒）" in text
    finally:
        _clear(w["id"])


def test_fmt_dur_shared_between_layout_and_helpers():
    assert helpers.fmt_dur is layout.fmt_dur
    assert layout.fmt_dur(5) == "5秒"
    assert layout.fmt_dur(125) == "2分5秒"
    assert layout.fmt_dur(3725) == "1時間2分"


def test_work_page_and_live_json_while_running():
    w = make_work()
    _set_running_phase(w["id"])
    try:
        # with を使わない＝lifespan（ワーカー起動）を走らせず、running の行を保つ
        client = TestClient(main.app)
        r = client.get(f"/works/{w['id']}")
        assert r.status_code == 200
        assert "いま：処理：第1章 本文を生成中" in r.text
        r = client.get(f"/works/{w['id']}/live.json")
        assert r.status_code == 200
    finally:
        _clear(w["id"])
