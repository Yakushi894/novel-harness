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
    conn.close()
    for col in ("fanfic", "mode", "min_chars", "web_search", "continuation", "erotic_level"):
        assert col in wcols, col
    assert "erotic_level" in ccols
    assert "usage" in jcols
    assert row == ("旧作品", 0, "switch", 1)  # 既存行は既定値で補完され壊れない
    assert ch == ("第一章", None)
