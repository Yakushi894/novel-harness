"""成果物（artifacts）のインデックス・原子的書き込み・旧行整理のテスト（Issue #7）。"""
import os

import db
import main
import pipeline
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient


def _rows(work_id, kind):
    return db.q("SELECT * FROM artifacts WHERE work_id=? AND kind=? ORDER BY id",
                (work_id, kind))


def _dup_row(work_id, chapter_id, kind, path):
    db.run("INSERT INTO artifacts(work_id, chapter_id, kind, path, created_at) "
           "VALUES(?,?,?,?,?)", (work_id, chapter_id, kind, path, db.now()))


def test_indexes_exist():
    names = {r["name"] for r in db.q(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_artifacts_lookup" in names
    assert "idx_jobs_status" in names
    assert "idx_jobs_work_status" in names


def test_save_artifact_atomic_and_old_rows_cleaned():
    w = make_work()
    ch = make_chapter(w, 1)
    path = pipeline.save_artifact(w, ch, "draft", "ch001.txt", "初版の本文")
    first_id = _rows(w["id"], "draft")[0]["id"]
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "改訂した本文")
    rows = _rows(w["id"], "draft")
    assert len(rows) == 1  # 同一 path の旧行は整理される
    assert rows[0]["id"] != first_id
    assert db.one("SELECT * FROM artifacts WHERE id=?", (first_id,)) is None
    assert pipeline.read_text(path) == "改訂した本文"
    assert not os.path.exists(path + ".tmp")  # 一時ファイルは残らない


def test_plan_versions_preserved_when_rows_cleaned():
    w = make_work()
    ch = make_chapter(w, 1)
    sections = {name: f"内容-{name}" for name in pipeline.PLAN_SECTIONS}
    pipeline._save_plan(w, ch, sections)
    # 旧データ（plan 行が3件・plan_sec_ver 未記録）を模す
    path = _rows(w["id"], "plan")[0]["path"]
    _dup_row(w["id"], ch["id"], "plan", path)
    _dup_row(w["id"], ch["id"], "plan", path)
    db.set_setting(f"plan_sec_ver:{ch['id']}", "")
    assert pipeline.plan_section_versions(ch["id"]) is None
    assert len(_rows(w["id"], "plan")) == 3
    # 1節だけ変えて保存し直す
    sections2 = dict(sections)
    sections2["章内容詳細"] = "作り直した内容詳細"
    pipeline._save_plan(w, ch, sections2)
    assert len(_rows(w["id"], "plan")) == 1
    vers = pipeline.plan_section_versions(ch["id"])
    assert vers is not None
    assert vers["章内容詳細"] == 4  # 書き戻し3＋今回の変更1
    assert vers["詳細概要"] == 3    # 変わっていない節は書き戻した件数のまま


def test_migrate_artifact_rows_idempotent():
    w = make_work()
    ch = make_chapter(w, 1)
    path = pipeline.save_artifact(w, ch, "state", "ch001_state.txt", "状態1")
    _dup_row(w["id"], ch["id"], "state", path)
    _dup_row(w["id"], ch["id"], "state", path)
    assert len(_rows(w["id"], "state")) == 3
    pipeline.migrate_artifact_rows()
    rows = _rows(w["id"], "state")
    assert len(rows) == 1
    pipeline.migrate_artifact_rows()  # 冪等
    assert len(_rows(w["id"], "state")) == 1


def test_export_combined_atomic():
    w = make_work()
    ch = make_chapter(w, 1)
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "下書き本文")
    r = TestClient(main.app).post(f"/works/{w['id']}/export_combined",
                                  follow_redirects=False)
    assert r.status_code == 303
    path = os.path.join(pipeline.work_dir(w["slug"]), "まとめ.txt")
    assert "下書き本文" in pipeline.read_text(path)
    assert not os.path.exists(path + ".tmp")
