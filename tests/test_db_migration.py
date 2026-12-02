"""db.init_db の移行テスト：旧スキーマDBに列が足され、既存データが壊れない。"""
import os
import sqlite3

import db

_OLD_SCHEMA = """
CREATE TABLE works (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL, slug TEXT NOT NULL UNIQUE,
    request TEXT DEFAULT '', settings TEXT DEFAULT '',
    num_chapters INTEGER DEFAULT 3, stage TEXT DEFAULT 'draft',
    claude_ok INTEGER DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE chapters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL, number INTEGER NOT NULL,
    title TEXT DEFAULT '', outline TEXT DEFAULT '', status TEXT DEFAULT 'outline',
    UNIQUE(work_id, number)
);
CREATE TABLE artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER NOT NULL,
    chapter_id INTEGER, kind TEXT NOT NULL, path TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER NOT NULL, chapter_id INTEGER,
    kind TEXT NOT NULL, status TEXT DEFAULT 'queued', payload TEXT DEFAULT '{}',
    error TEXT DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE glossary (term TEXT PRIMARY KEY, memo TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE notices (id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE reviews (id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER NOT NULL, chapter_id INTEGER, source TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL);
"""


def test_init_db_migrates_old_schema(tmp_path, monkeypatch):
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(_OLD_SCHEMA)
    conn.execute(
        "INSERT INTO works(title, slug, request, num_chapters, created_at, updated_at)"
        " VALUES('旧作品', 'old-1', '依頼文', 5, 1.0, 1.0)")
    conn.execute(
        "INSERT INTO chapters(work_id, number, title, outline) VALUES(1, 1, '第一章', '概要')")
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(old))
    db.init_db()

    conn = sqlite3.connect(old)
    wcols = [r[1] for r in conn.execute("PRAGMA table_info(works)")]
    ccols = [r[1] for r in conn.execute("PRAGMA table_info(chapters)")]
    jcols = [r[1] for r in conn.execute("PRAGMA table_info(jobs)")]
    row = conn.execute("SELECT title, fanfic, mode, erotic_level FROM works WHERE id=1").fetchone()
    ch = conn.execute("SELECT title, erotic_level FROM chapters WHERE id=1").fetchone()
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    idx = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    conn.close()
    assert ver == db.SCHEMA_VERSION == 2  # 旧 DB も現行版へ上がる（#12・版2は #8）
    assert {"idx_artifacts_lookup", "idx_jobs_status", "idx_jobs_work_status"} <= idx
    for col in ("fanfic", "mode", "min_chars", "web_search", "continuation", "erotic_level"):
        assert col in wcols, col
    assert "erotic_level" in ccols
    assert "usage" in jcols
    assert row == ("旧作品", 0, "switch", 1)  # 既存行は既定値で補完され壊れない
    assert ch == ("第一章", None)


# --- #12：スキーマ版管理・接続クローズ・外部キー -------------------------------

def test_fresh_db_gets_schema_version(tmp_path, monkeypatch):
    fresh = tmp_path / "fresh.db"
    monkeypatch.setattr(db, "DB_PATH", str(fresh))
    db.init_db()
    conn = sqlite3.connect(fresh)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()
    assert db.DB_VERSION == 2
    assert db.SCHEMA_TOO_NEW is False


def test_newer_db_is_left_untouched(tmp_path, monkeypatch):
    newer = tmp_path / "newer.db"
    conn = sqlite3.connect(newer)
    conn.executescript(db.SCHEMA)
    conn.execute("PRAGMA user_version=99")
    conn.execute(
        "INSERT INTO works(title, slug, created_at, updated_at)"
        " VALUES('新版の作品', 'new-1', 1.0, 1.0)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(newer))
    db.init_db()  # 例外なく終わり、移行も版番号の書き換えもしない
    assert db.SCHEMA_TOO_NEW is True
    assert db.DB_VERSION == 99
    conn = sqlite3.connect(newer)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 99
    assert conn.execute("SELECT title FROM works WHERE id=1").fetchone()[0] == "新版の作品"
    conn.close()
    # 後続テストへ状態を持ち越さない（実 DB で init_db し直して旗を戻す）
    monkeypatch.undo()
    db.init_db()
    assert db.SCHEMA_TOO_NEW is False


def test_connections_are_closed(monkeypatch):
    made = []
    real_connect = sqlite3.connect

    class TrackedConn(sqlite3.Connection):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def factory(*a, **kw):
        kw["factory"] = TrackedConn
        conn = real_connect(*a, **kw)
        made.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", factory)
    db.q("SELECT 1")
    db.set_setting("close_test_key", "1")
    db.run("DELETE FROM settings WHERE key='close_test_key'")
    db.init_db()
    assert len(made) >= 3
    assert all(c.closed for c in made)


def test_foreign_keys_enforced():
    import pytest
    with pytest.raises(sqlite3.IntegrityError):
        db.run("INSERT INTO chapters(work_id, number) VALUES(999999, 1)")


def test_migrate_v2_moves_live_keys(tmp_path, monkeypatch):
    """版2：settings の live:* が live_state 表へ移り、通常設定は残る（#8）。"""
    path = tmp_path / "v1.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO settings VALUES('live:phase:1', '本文を生成中')")
    conn.execute("INSERT INTO settings VALUES('live:body_chars', '1234')")
    conn.execute("INSERT INTO settings VALUES('ctx_window', '262144')")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(path))
    db.init_db()

    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    live = dict(conn.execute("SELECT key, value FROM live_state").fetchall())
    assert live == {"live:phase:1": "本文を生成中", "live:body_chars": "1234"}
    rest = dict(conn.execute("SELECT key, value FROM settings").fetchall())
    assert rest == {"ctx_window": "262144"}
    conn.close()


def test_live_accessors_roundtrip():
    db.set_live("live:test:roundtrip", "値")
    assert db.get_live("live:test:roundtrip") == "値"
    assert db.get_live("live:test:absent", "既定") == "既定"
    # 設定テーブル側には書かれていない
    assert db.get_setting("live:test:roundtrip", "") == ""


def test_no_live_keys_via_settings_in_sources():
    """live:* は live_state 表専用（#8）。settings 経由の残存をソースで防ぐ。"""
    import os
    import re

    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
    pat = re.compile(r"(?:get|set)_setting\(f?['\"]live:")
    loop_pat = re.compile(r"for\s+\w+\s+in\s*\(([^)]*)\)", re.S)
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if name.endswith(".py"):
                src = open(os.path.join(dirpath, name), encoding="utf-8").read()
                assert not pat.search(src), f"{name} に settings 経由の live: アクセスが残っています"
                # ループ変数経由（live: のタプルを回して _setting に渡す形）も防ぐ
                for m in loop_pat.finditer(src):
                    if "live:" in m.group(1):
                        body = src[m.end():m.end() + 200]
                        assert "_setting(" not in body, \
                            f"{name} にループ変数経由の live: アクセスが残っています"
