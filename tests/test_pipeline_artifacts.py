"""save_artifact（INSERT整合・前版バックアップ）と current_state（状態チェーン）。"""
import os

import db
import pipeline
from conftest import make_chapter, make_work


def test_save_artifact_insert_and_file():
    w = make_work()
    ch = make_chapter(w, 1)
    path = pipeline.save_artifact(w, ch, "plan", "ch001_plan.txt", "計画の本文")
    assert os.path.isfile(path)
    with open(path, encoding="utf-8") as f:
        assert f.read() == "計画の本文"
    row = pipeline.latest_artifact(w["id"], ch["id"], "plan")
    assert row is not None and row["path"] == path


def test_body_overwrite_creates_backup_but_plan_does_not():
    w = make_work()
    ch = make_chapter(w, 1)
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文v1")
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文v2")
    backups = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='backup'", (w["id"],))
    assert len(backups) == 1
    # plan は上書きしてもバックアップを作らない（本文系のみが対象）
    pipeline.save_artifact(w, ch, "plan", "ch001_plan.txt", "計画v1")
    pipeline.save_artifact(w, ch, "plan", "ch001_plan.txt", "計画v2")
    backups = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='backup'", (w["id"],))
    assert len(backups) == 1


def test_current_state_chain_with_chapter0_and_gap():
    w = make_work()
    ch0 = make_chapter(w, 0, title="既存文書", status="final")
    ch1 = make_chapter(w, 1)
    make_chapter(w, 3)  # 第2章は欠番
    pipeline.save_artifact(w, ch0, "state", "ch000_state.txt", "状態0")
    pipeline.save_artifact(w, ch1, "state", "ch001_state.txt", "状態1")
    assert pipeline.current_state(w, before_number=1) == "状態0"
    assert pipeline.current_state(w, before_number=2) == "状態1"
    assert pipeline.current_state(w, before_number=3) == "状態1"  # 欠番でも直前の最大番号
    assert pipeline.current_state(w) == "状態1"


def test_current_state_fallback_to_initial():
    w = make_work()
    pipeline.save_artifact(w, None, "state", "initial_state.txt", "初期状態")
    assert pipeline.current_state(w, before_number=1) == "初期状態"
    w2 = make_work()
    assert pipeline.current_state(w2, before_number=1) == ""
