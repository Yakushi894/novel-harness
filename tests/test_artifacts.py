"""成果物（artifacts）のインデックス・原子的書き込み・旧行整理のテスト（Issue #7・#18）。"""
import os
import threading

import db
import main
import pipeline
import pytest
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient


def _read(path):
    # 作品フォルダ外（tmp_path）のファイルは pipeline.read_text では読めない（#26）ため直接読む
    with open(path, encoding="utf-8") as f:
        return f.read()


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
    # 実運用の順序どおり、まず起動時移行で書き戻し＋整理する（#18 で一本化）
    pipeline.migrate_artifact_rows()
    assert len(_rows(w["id"], "plan")) == 1
    vers = pipeline.plan_section_versions(ch["id"])
    assert vers is not None and vers["詳細概要"] == 3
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


def test_atomic_write_failure_keeps_original(tmp_path, monkeypatch):
    path = str(tmp_path / "body.txt")
    pipeline.write_text_atomic(path, "元の本文")

    def boom(src, dst):
        raise OSError("simulated failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        pipeline.write_text_atomic(path, "新しい本文")
    assert _read(path) == "元の本文"
    assert [f for f in os.listdir(tmp_path) if f.endswith(".tmp")] == []


def test_atomic_write_concurrent(tmp_path):
    path = str(tmp_path / "body.txt")
    texts = ("A" * 2000, "B" * 2000)
    errors = []

    def writer(t):
        try:
            for _ in range(30):
                pipeline.write_text_atomic(path, t)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ths = [threading.Thread(target=writer, args=(t,)) for t in texts]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    assert errors == []
    assert _read(path) in texts


def test_atomic_write_fsyncs(tmp_path, monkeypatch):
    calls = []
    real_fsync = os.fsync

    def counting(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", counting)
    pipeline.write_text_atomic(str(tmp_path / "x.txt"), "本文")
    assert len(calls) >= 1


# --- #19：原子的書き込みで作るファイルの mode ---------------------------------

def _mode(path):
    return os.stat(path).st_mode & 0o777


def test_atomic_write_new_file_uses_default_mode(tmp_path):
    path = str(tmp_path / "new.txt")
    pipeline.write_text_atomic(path, "本文")
    # mkstemp の 0600 ではなく、従来の open() と同じ 0666 & ~umask
    assert _mode(path) == pipeline._default_file_mode()


def test_atomic_write_keeps_existing_mode(tmp_path):
    path = str(tmp_path / "body.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("元の本文")
    os.chmod(path, 0o640)
    pipeline.write_text_atomic(path, "新しい本文")
    assert _mode(path) == 0o640
    assert _read(path) == "新しい本文"


def test_fix_private_file_modes_once(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "WORKS_DIR", str(tmp_path))
    d = tmp_path / "work-1" / "final"
    d.mkdir(parents=True)
    private = d / "ch001.txt"
    private.write_text("本文", encoding="utf-8")
    os.chmod(private, 0o600)
    other = d / "ch002.txt"
    other.write_text("本文", encoding="utf-8")
    os.chmod(other, 0o640)  # 0600 以外は触らない
    db.set_setting("perm_fix_v19", "")

    assert pipeline.fix_private_file_modes() == 1
    assert _mode(str(private)) == pipeline._default_file_mode()
    assert _mode(str(other)) == 0o640

    # 一回限り：記録後は再度 0600 にしても触らない
    os.chmod(private, 0o600)
    assert pipeline.fix_private_file_modes() == 0
    assert _mode(str(private)) == 0o600
