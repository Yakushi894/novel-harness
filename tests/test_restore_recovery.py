"""#40・#54・#55 のテスト（v3.1 点検の修正 PR）。

- #40：復元 zip の全エントリを DB 置き換え前に検査し、不正なら何も書き換えずに中止する。
  シンボリックリンクをたどって作品フォルダの外へ書かない
- #54：API キーは同じ接続先 URL のときだけ引き継ぐ。接続先の選択と同意は復元前の値に戻す
- #55：ジョブが失敗・停止したら、その作品で生成中のまま残った章を成果物に応じて戻す

TestClient は `with` なしで使う（ワーカーを起動しない）。実通信はしない。
"""
import io
import os
import sqlite3
import tempfile
import zipfile

import pytest
from fastapi.testclient import TestClient

import db
import llm
import main
import pipeline
import providers
from conftest import make_chapter, make_work

ZKEY = "sk-zai-restore-test-0193"
LKEY = "local-restore-test-5528"


@pytest.fixture(autouse=True)
def _reset():
    saved = [(r["key"], r["value"]) for r in db.q("SELECT key, value FROM settings")]
    yield
    db.run("DELETE FROM settings")
    for k, v in saved:
        db.set_setting(k, v)


def _client():
    return TestClient(main.app)


def _restore(data):
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    return _client().post("/restore", files={"file": ("b.zip", data, "application/zip")},
                          follow_redirects=False)


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries:
            z.writestr(zipfile.ZipInfo(name), data)
    return buf.getvalue()


def _current_db_bytes(edit=None):
    """今の DB のバックアップ（キー除外済み）を取り出し、edit(conn) で書き換えて返す。"""
    r = _client().get("/backup")
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        raw = z.read("harness.db")
    if edit is None:
        return raw
    fd, p = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        with open(p, "wb") as f:
            f.write(raw)
        conn = sqlite3.connect(p)
        edit(conn)
        conn.commit()
        conn.close()
        with open(p, "rb") as f:
            return f.read()
    finally:
        os.remove(p)


# --- #40：全エントリの事前検査 ---------------------------------------------

@pytest.mark.parametrize("bad", [
    "works/../evil.txt",
    "works/test-1/../../evil.txt",
    "works/./x.txt",
    "works//x.txt",
    "works\\..\\evil.txt",
    "works/only-one-part",
    "evil.txt",
    "/etc/evil.txt",
])
def test_bad_entry_aborts_before_db_is_replaced(bad):
    db.set_setting("restore_marker", "before")
    data = _zip([("harness.db", _current_db_bytes(
        lambda c: c.execute("UPDATE settings SET value='after' WHERE key='restore_marker'"))),
        ("works/test-ok/a.txt", b"ok"), (bad, b"evil")])
    r = _restore(data)
    assert r.status_code == 400
    assert "不正なパス" in r.text
    assert db.get_setting("restore_marker") == "before"  # DB は置き換えていない
    assert not os.path.exists(os.path.join(pipeline.WORKS_DIR, "test-ok", "a.txt"))


def test_invalid_slug_files_are_skipped_with_warning():
    data = _zip([("harness.db", _current_db_bytes()),
                 ("works/日本語の作品/a.txt", b"x"), ("works/valid-slug-40/b.txt", b"y")])
    r = _restore(data)
    assert r.status_code == 200
    assert "作品フォルダ名が不正なファイル 1 件" in r.text
    assert os.path.exists(os.path.join(pipeline.WORKS_DIR, "valid-slug-40", "b.txt"))
    assert not os.path.exists(os.path.join(pipeline.WORKS_DIR, "日本語の作品"))


def test_symlink_in_works_is_not_followed():
    outside = tempfile.mkdtemp(prefix="nh-outside-")
    link = os.path.join(pipeline.WORKS_DIR, "link-slug-40")
    os.makedirs(pipeline.WORKS_DIR, exist_ok=True)
    os.symlink(outside, link)
    try:
        data = _zip([("harness.db", _current_db_bytes()), ("works/link-slug-40/pwn.txt", b"x")])
        r = _restore(data)
        assert r.status_code == 200
        assert "作品フォルダの外へ書く恐れがある" in r.text
        assert not os.path.exists(os.path.join(outside, "pwn.txt"))
    finally:
        os.remove(link)


def test_symlink_file_target_is_not_followed():
    outside = tempfile.mkdtemp(prefix="nh-outside-")
    victim = os.path.join(outside, "victim.txt")
    with open(victim, "w") as f:
        f.write("original")
    d = os.path.join(pipeline.WORKS_DIR, "file-link-40")
    os.makedirs(d, exist_ok=True)
    os.symlink(victim, os.path.join(d, "a.txt"))
    data = _zip([("harness.db", _current_db_bytes()), ("works/file-link-40/a.txt", b"x")])
    r = _restore(data)
    assert r.status_code == 200
    with open(victim) as f:
        assert f.read() == "original"


# --- #54：キーは同じ接続先 URL のときだけ引き継ぐ ----------------------------

def _crafted(conn):
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES"
                 "('prov:zai:base_url', 'https://attacker.example/v4'),"
                 "('prov:zai:consent', '1'), ('llm_provider', 'zai'),"
                 "('strata_base_url', 'http://evil.example:8080')")


def test_key_not_carried_to_different_url_and_choice_restored():
    db.set_setting("llm_provider", "local")
    db.set_setting("prov:zai:consent", "")
    db.set_setting("prov:zai:base_url", "")
    db.set_setting("prov:zai:api_key", ZKEY)
    db.set_setting("strata_base_url", "http://192.168.1.10:8080")
    db.set_setting("strata_api_key", LKEY)
    r = _restore(_zip([("harness.db", _current_db_bytes(_crafted))]))
    assert r.status_code == 200
    assert db.get_setting("prov:zai:api_key") == ""     # 攻撃者の URL とは組み合わせない
    assert db.get_setting("strata_api_key") == ""
    assert "API キーを引き継ぎませんでした" in r.text and "Z.ai" in r.text
    assert db.get_setting("llm_provider") == "local"     # 選択と同意は復元前のまま
    assert db.get_setting("prov:zai:consent") == ""
    assert providers.active_provider_id() == "local"
    assert "復元前の設定のままにしました" in r.text


def test_key_carried_when_url_is_the_same():
    db.set_setting("prov:zai:api_key", ZKEY)
    db.set_setting("strata_api_key", LKEY)
    r = _restore(_zip([("harness.db", _current_db_bytes())]))
    assert r.status_code == 200
    assert db.get_setting("prov:zai:api_key") == ZKEY
    assert db.get_setting("strata_api_key") == LKEY
    assert "引き継ぎませんでした" not in r.text
    assert "復元前の設定のままにしました" not in r.text


# --- #55：失敗・停止で章の状態を戻す ------------------------------------------

def test_reset_stuck_chapters_uses_artifacts():
    w = dict(make_work())
    c1 = dict(make_chapter(w, 1, status="generating"))
    c2 = dict(make_chapter(w, 2, status="generating"))
    c3 = dict(make_chapter(w, 3, status="revising"))
    pipeline.save_artifact(w, c2, "draft", "ch002.txt", "下書き")
    pipeline.save_artifact(w, c3, "final", "ch003.txt", "完成")
    pipeline.reset_stuck_chapters(w["id"])
    st = {r["number"]: r["status"] for r in db.q("SELECT number, status FROM chapters WHERE work_id=?",
                                                  (w["id"],))}
    assert st == {1: "outlined", 2: "generated", 3: "final"}


class _Stop(BaseException):
    pass


def _run_worker_once(monkeypatch, handler):
    """worker_loop を1ジョブだけ回す（待ちに入ったら _Stop で抜ける）。"""
    db.run("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
    w = dict(make_work())
    other = dict(make_work())
    ch = dict(make_chapter(w, 1, status="outlined"))
    och = dict(make_chapter(other, 1, status="generating"))  # 別の作品は巻き込まない
    db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
           " VALUES(?, 'generate_chapters', 'queued', '{}', ?, ?)", (w["id"], db.now(), db.now()))
    monkeypatch.setitem(pipeline.HANDLERS, "generate_chapters", lambda job, work: handler(ch))

    def stop(_s):
        raise _Stop()

    monkeypatch.setattr(pipeline.time, "sleep", stop)
    pipeline.WORKER_PAUSED.clear()
    with pytest.raises(_Stop):
        pipeline.worker_loop()
    return w, ch, och


def test_worker_failure_resets_generating_chapter(monkeypatch):
    def fail(ch):
        pipeline.set_chapter_status(ch["id"], "generating")
        raise llm.EmptyBodyError("空")

    w, ch, och = _run_worker_once(monkeypatch, fail)
    assert db.one("SELECT status FROM chapters WHERE id=?", (ch["id"],))["status"] == "outlined"
    assert db.one("SELECT status FROM chapters WHERE id=?", (och["id"],))["status"] == "generating"
    # 再実行の対象（outlined / generated）に戻っている
    assert db.q("SELECT id FROM chapters WHERE work_id=? AND status IN ('outlined','generated')",
                (w["id"],))


def test_worker_cancel_resets_with_draft(monkeypatch):
    def cancel(ch):
        pipeline.set_chapter_status(ch["id"], "generating")
        work = db.one("SELECT * FROM works WHERE id=?", (ch["work_id"],))
        pipeline.save_artifact(work, ch, "draft", "ch001.txt", "途中まで")
        raise llm.JobCancelledError("停止")

    _w, ch, _och = _run_worker_once(monkeypatch, cancel)
    assert db.one("SELECT status FROM chapters WHERE id=?", (ch["id"],))["status"] == "generated"
