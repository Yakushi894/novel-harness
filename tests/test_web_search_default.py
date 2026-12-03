"""#39：Web検索の既定 OFF（新しい環境だけ）と、既存環境の動作の維持。"""
import sqlite3

import db


def _value(path):
    conn = sqlite3.connect(path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key='web_search_enabled'").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_new_db_defaults_to_off(tmp_path, monkeypatch):
    p = tmp_path / "new.db"
    monkeypatch.setattr(db, "DB_PATH", str(p))
    db.init_db()
    assert _value(p) == "0"


def test_existing_db_is_not_touched(tmp_path, monkeypatch):
    """版1以上の既存 DB（旧い版：未設定）には書かず、コード側の既定（ON）のまま。"""
    p = tmp_path / "existing.db"
    monkeypatch.setattr(db, "DB_PATH", str(p))
    db.init_db()
    conn = sqlite3.connect(p)
    conn.execute("DELETE FROM settings WHERE key='web_search_enabled'")  # 旧い版：未設定
    conn.commit()
    conn.close()
    db.init_db()
    assert _value(p) is None
    assert db.get_setting("web_search_enabled", "1") == "1"  # pipeline.web_search_on の既定


def test_old_unversioned_db_with_works_is_not_touched(tmp_path, monkeypatch):
    """版管理より前（版0）でも、作品がある DB は既存の環境として扱う。"""
    p = tmp_path / "v0.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE works (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,"
                 " slug TEXT NOT NULL UNIQUE, request TEXT DEFAULT '', settings TEXT DEFAULT '',"
                 " num_chapters INTEGER DEFAULT 3, stage TEXT DEFAULT 'draft',"
                 " created_at REAL NOT NULL, updated_at REAL NOT NULL)")
    conn.execute("INSERT INTO works(title, slug, created_at, updated_at) VALUES('旧', 'old-39', 0, 0)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(db, "DB_PATH", str(p))
    db.init_db()
    assert _value(p) is None


def test_explicit_setting_is_never_overwritten(tmp_path, monkeypatch):
    p = tmp_path / "explicit.db"
    monkeypatch.setattr(db, "DB_PATH", str(p))
    db.init_db()
    conn = sqlite3.connect(p)
    conn.execute("UPDATE settings SET value='1' WHERE key='web_search_enabled'")
    conn.execute("PRAGMA user_version=0")  # 版0に見えても、値があれば触らない
    conn.commit()
    conn.close()
    db.init_db()
    assert _value(p) == "1"
