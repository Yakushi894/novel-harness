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


def test_restore_continues_when_works_write_fails(tmp_path):
    """works/ の書き戻しで一部が失敗しても 500 にせず、後処理と警告まで進む（#37）。

    zip に works/<名前> というファイルと works/<名前>/c の両方を入れると、
    2件目は「親がファイル」のため書き込めない（NotADirectoryError）。
    """
    import shutil
    import sqlite3

    c = _client()
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    r = c.get("/backup")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        dbbytes = z.read("harness.db")
    # 復元側の DB に目印の作品と、範囲外を指す成果物（#26 の警告用）を入れる
    dbfile = tmp_path / "harness.db"
    dbfile.write_bytes(dbbytes)
    conn = sqlite3.connect(dbfile)
    conn.execute("INSERT INTO works(title, slug, request, settings, num_chapters, created_at, updated_at)"
                 " VALUES('復元側の目印', 'restore-mark-37', '', '', 1, 0, 0)")
    conn.execute("INSERT INTO artifacts(work_id, chapter_id, kind, path, created_at) "
                 "VALUES(999937, NULL, 'analysis', '/etc/hostname', 0)")
    conn.commit()
    conn.close()
    collide = "x<b>37"  # 画面表示のエスケープも確かめるため < > を含める
    data = _zip_bytes({
        "harness.db": dbfile.read_bytes(),
        "works/restore-ok-37.txt": "書き戻せる".encode("utf-8"),
        f"works/{collide}": b"file",
        f"works/{collide}/c": b"child",  # 親がファイルなので失敗する
    })
    try:
        r = _restore(c, data)
        assert r.status_code == 200
        # DB は復元側に置き換わっている
        assert db.one("SELECT id FROM works WHERE slug='restore-mark-37'") is not None
        # 書き戻せたファイルは書き戻され、失敗は件数とパス（エスケープ済み）で出る
        assert os.path.exists(os.path.join(pipeline.WORKS_DIR, "restore-ok-37.txt"))
        assert "書き戻せなかったファイルが 1 件" in r.text
        assert "works/x&lt;b&gt;37/c" in r.text
        assert "<b>37" not in r.text
        # 後処理（init_db・移行・#26 の範囲外警告）も実行されている
        assert "作品フォルダの外を指す成果物が" in r.text
        # ワーカーの一時停止は解除されている
        assert not pipeline.WORKER_PAUSED.is_set()
    finally:
        db.run("DELETE FROM works WHERE slug='restore-mark-37'")
        db.run("DELETE FROM artifacts WHERE work_id=999937")
        for name in ("restore-ok-37.txt", collide):
            p = os.path.join(pipeline.WORKS_DIR, name)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            elif os.path.exists(p):
                os.remove(p)


def _broken_deflate_entry(members: dict, broken_name: str) -> bytes:
    """broken_name の deflate ストリーム先頭を壊した zip を作る（読むと zlib.error）。

    圧縮の効かないランダムデータで作り、ローカルヘッダ直後の数バイトを反転する。
    """
    data = bytearray(_zip_bytes(members))
    info = zipfile.ZipFile(io.BytesIO(bytes(data))).getinfo(broken_name)
    off = info.header_offset
    name_len = int.from_bytes(data[off + 26:off + 28], "little")
    extra_len = int.from_bytes(data[off + 28:off + 30], "little")
    start = off + 30 + name_len + extra_len
    for k in range(4):
        data[start + k] ^= 0xFF
    return bytes(data)


def test_restore_continues_on_broken_deflate_entry(monkeypatch):
    """deflate が壊れたエントリ（zlib.error）でも 500 にせず続行し、断片を残さない（#37）。

    あわせて、失敗の後ろにあるファイルも書き戻されること、後処理（audit_paths）が
    ワーカーの一時停止が解ける前に実行されることを確かめる。
    """
    c = _client()
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    r = c.get("/backup")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        dbbytes = z.read("harness.db")
    broken = "works/broken-deflate-37.bin"
    data = _broken_deflate_entry({
        "harness.db": dbbytes,
        broken: os.urandom(64 * 1024),
        "works/after-broken-37.txt": "失敗の後ろのファイル".encode("utf-8"),
    }, broken)
    # 前提の確認：このエントリは zlib.error で読めない
    import zlib
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        try:
            z.read(broken)
            raise AssertionError("壊れていない")
        except zlib.error:
            pass

    paused_during_audit = []
    real_audit = pipeline.audit_paths

    def audit_spy():
        paused_during_audit.append(pipeline.WORKER_PAUSED.is_set())
        return real_audit()

    monkeypatch.setattr(pipeline, "audit_paths", audit_spy)
    broken_path = os.path.join(pipeline.WORKS_DIR, "broken-deflate-37.bin")
    after_path = os.path.join(pipeline.WORKS_DIR, "after-broken-37.txt")
    try:
        r = _restore(c, data)
        assert r.status_code == 200
        assert "書き戻せなかったファイルが 1 件" in r.text
        assert broken in r.text
        assert not os.path.exists(broken_path)  # 書きかけの断片を残さない
        assert os.path.exists(after_path)  # 失敗の後ろのファイルも書き戻される
        assert paused_during_audit == [True]  # 後処理は一時停止の内側
        assert not pipeline.WORKER_PAUSED.is_set()  # 最後には解除されている
    finally:
        for p in (broken_path, after_path):
            if os.path.exists(p):
                os.remove(p)
