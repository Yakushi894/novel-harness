"""復元した DB のパスを無条件に信用しない（#26）。

artifacts.path／works.slug が作品フォルダ（WORKS_DIR）の外を指していても、
読み取り（read_text・成果物表示）と削除（成果物削除・章削除・作品削除）が
範囲外のファイルに触れないことを確かめる。TestClient は with なし（ワーカー無し）。
"""
import io
import os
import sqlite3
import zipfile

import db
import main
import pipeline
from conftest import make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)


def _outside_file(tmp_path, text="外部の秘密"):
    p = tmp_path / "secret.txt"
    p.write_text(text, encoding="utf-8")
    return str(p)


def _art(work_id, path, kind="analysis"):
    return db.run("INSERT INTO artifacts(work_id, chapter_id, kind, path, created_at) "
                  "VALUES(?,?,?,?,?)", (work_id, None, kind, path, db.now()))


def test_valid_slug():
    for ok in ("work-123-4", "test-1", "abc", "A_b-9"):
        assert pipeline.valid_slug(ok)
    for ng in ("", "..", "../x", "a/b", "-x", ".hidden", "a b", None, "x" * 201):
        assert not pipeline.valid_slug(ng)


def test_within_works_and_symlink(tmp_path):
    inside = os.path.join(pipeline.WORKS_DIR, "test-guard", "source", "a.txt")
    os.makedirs(os.path.dirname(inside), exist_ok=True)
    with open(inside, "w", encoding="utf-8") as f:
        f.write("中")
    assert pipeline.within_works(inside)
    outside = _outside_file(tmp_path)
    assert not pipeline.within_works(outside)
    assert not pipeline.within_works(os.path.join(pipeline.WORKS_DIR, "..", "x.txt"))
    assert not pipeline.within_works(pipeline.WORKS_DIR)  # フォルダ自体は対象外
    # 作品フォルダ内のリンクが外を指していても、外として扱う
    link = os.path.join(pipeline.WORKS_DIR, "test-guard", "source", "link.txt")
    if os.path.lexists(link):
        os.remove(link)
    os.symlink(outside, link)
    assert not pipeline.within_works(link)
    assert pipeline.read_text(link) == ""


def test_read_text_and_view_ignore_outside(tmp_path):
    outside = _outside_file(tmp_path)
    assert pipeline.read_text(outside) == ""
    w = make_work()
    aid = _art(w["id"], outside)
    r = client.get(f"/artifacts/{aid}")
    assert r.status_code == 200
    assert "外部の秘密" not in r.text


def test_artifact_delete_keeps_outside_file(tmp_path):
    outside = _outside_file(tmp_path)
    w = make_work()
    aid = _art(w["id"], outside)
    r = client.post(f"/artifacts/{aid}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert os.path.exists(outside)  # 範囲外のファイルは消さない
    assert db.one("SELECT id FROM artifacts WHERE id=?", (aid,)) is None  # 行は消える


def test_work_delete_with_bad_slug_keeps_outside(tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("残る", encoding="utf-8")
    rel = os.path.relpath(str(victim), pipeline.WORKS_DIR)  # ../.. を含む相対パス
    wid = db.run("INSERT INTO works(title, slug, request, settings, num_chapters, created_at, updated_at)"
                 " VALUES(?,?,?,?,?,?,?)", ("細工された作品", rel, "", "", 1, db.now(), db.now()))
    r = client.post(f"/works/{wid}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert (victim / "keep.txt").exists()  # rmtree が外に出ない
    assert db.one("SELECT id FROM works WHERE id=?", (wid,)) is None


def test_restore_warns_about_outside_paths(tmp_path):
    # 他のテストが残した待機中ジョブがあると復元が拒否されるため片付ける
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    r = client.get("/backup")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        members = {i.filename: z.read(i.filename) for i in z.infolist() if not i.is_dir()}
    dbfile = tmp_path / "harness.db"
    dbfile.write_bytes(members["harness.db"])
    conn = sqlite3.connect(dbfile)
    conn.execute("INSERT INTO artifacts(work_id, chapter_id, kind, path, created_at) "
                 "VALUES(999999, NULL, 'analysis', '/etc/hostname', 0)")
    conn.commit()
    conn.close()
    members["harness.db"] = dbfile.read_bytes()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    r = client.post("/restore", files={"file": ("backup.zip", buf.getvalue(), "application/zip")},
                    follow_redirects=False)
    assert r.status_code == 200
    assert "作品フォルダの外を指す成果物が" in r.text
    db.run("DELETE FROM artifacts WHERE work_id=999999")  # 共有 DB を元に戻す


def test_valid_slug_rejects_trailing_newline():
    # `$` は末尾の改行の手前にもマッチするため、fullmatch で判定する（Grok の指摘）
    assert pipeline.valid_slug("abc-1")
    assert not pipeline.valid_slug("abc-1\n")
    assert not pipeline.valid_slug("a" * 201)
