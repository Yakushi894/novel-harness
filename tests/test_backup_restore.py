"""バックアップ／復元の堅牢化テスト（Issue #5）。

TestClient は `with` なしで使う（ワーカーを起動しない）。
共有テスト DB を実際に置き換えるテストを含むため、復元は
「いまの DB のバックアップを取り、作品を足してから戻す」形で検証する。
"""
import glob
import io
import os
import zipfile

import db
import main
import pipeline
from conftest import make_work
from fastapi.testclient import TestClient


def _client():
    return TestClient(main.app)


def _zip_bytes(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


def _restore(client, data: bytes):
    return client.post(
        "/restore",
        files={"file": ("backup.zip", data, "application/zip")},
        follow_redirects=False,
    )


def test_backup_zip_is_removed_after_download():
    before = set(glob.glob("/tmp/*.zip"))
    r = _client().get("/backup")
    assert r.status_code == 200
    assert zipfile.is_zipfile(io.BytesIO(r.content))
    after = set(glob.glob("/tmp/*.zip"))
    assert after <= before  # 送信後に一時 zip が残らない


def test_restore_roundtrip_and_evacuation():
    c = _client()
    r = c.get("/backup")
    assert r.status_code == 200
    backup = r.content
    w = make_work(title="復元で消える作品")
    r = _restore(c, backup)
    assert r.status_code == 200
    # DB がバックアップ時点へ巻き戻り、追加した作品が消えている
    assert db.one("SELECT id FROM works WHERE id=?", (w["id"],)) is None
    # 置き換え直前の DB が退避されている
    assert glob.glob(db.DB_PATH + ".before-restore-*")
    # ワーカーの一時停止が解除されている
    assert not pipeline.WORKER_PAUSED.is_set()


def test_restore_rejects_corrupt_db_and_writes_nothing():
    c = _client()
    marker = os.path.join(pipeline.WORKS_DIR, "corrupt-marker.txt")
    data = _zip_bytes({
        "harness.db": b"this is not a sqlite database at all",
        "works/corrupt-marker.txt": "書かれてはいけない",
    })
    r = _restore(c, data)
    assert r.status_code == 400
    assert not os.path.exists(marker)  # DB 検証が先なのでファイルも書かれない
    # 現在の DB は無事（作品が作れる）
    w = make_work(title="無事な作品")
    assert db.one("SELECT id FROM works WHERE id=?", (w["id"],)) is not None


def test_restore_rejects_non_zip():
    r = _restore(_client(), b"plain text")
    assert r.status_code == 400


def test_restore_blocked_while_job_queued():
    c = _client()
    w = make_work()
    jid = db.run(
        "INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
        " VALUES(?, 'outline', 'queued', '{}', ?, ?)", (w["id"], db.now(), db.now()))
    try:
        r = c.get("/backup")
        r = _restore(c, r.content)
        assert r.status_code == 400
    finally:
        db.run("DELETE FROM jobs WHERE id=?", (jid,))


def test_restore_rejects_newer_db(tmp_path):
    import sqlite3
    c = _client()
    r = c.get("/backup")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        members = {i.filename: z.read(i.filename) for i in z.infolist()
                   if not i.is_dir()}
    dbfile = tmp_path / "harness.db"
    dbfile.write_bytes(members["harness.db"])
    conn = sqlite3.connect(dbfile)
    conn.execute("PRAGMA user_version=99")
    conn.commit()
    conn.close()
    members["harness.db"] = dbfile.read_bytes()

    w = make_work(title="拒否で守られる作品")
    r = _restore(c, _zip_bytes(members))
    assert r.status_code == 400
    assert "新しい版" in r.text
    # 現在の DB は置き換わっていない
    assert db.one("SELECT id FROM works WHERE id=?", (w["id"],)) is not None


def test_backup_db_is_consistent_during_writes(tmp_path):
    """書き込みと並行してバックアップしても、zip 内の DB が整合している（#23）。"""
    import sqlite3
    import threading

    stop = threading.Event()

    def writer():
        while not stop.is_set():
            db.set_setting("test_backup_concurrent", "x" * 2000)

    before = {f for f in os.listdir("/tmp") if f.endswith(".db")}
    th = threading.Thread(target=writer)
    th.start()
    try:
        r = _client().get("/backup")
    finally:
        stop.set()
        th.join()
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        (tmp_path / "harness.db").write_bytes(z.read("harness.db"))
    conn = sqlite3.connect(tmp_path / "harness.db")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    # スナップショット用の一時 DB が /tmp に残らない
    after = {f for f in os.listdir("/tmp") if f.endswith(".db")}
    assert after <= before
