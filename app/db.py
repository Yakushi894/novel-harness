"""SQLite のスキーマと最低限のヘルパー。"""
import contextlib
import json
import os
import sqlite3
import threading
import time

DB_PATH = os.environ.get("DB_PATH", "/data/harness.db")
_lock = threading.Lock()

# スキーマの版管理（#12）。DB 側の版は PRAGMA user_version に記録する。
SCHEMA_VERSION = 2
DB_VERSION = 0          # init_db が読んだ実際の版
SCHEMA_TOO_NEW = False  # DB の版がアプリより新しい（移行もワーカーも止める）

SCHEMA = """
CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    request TEXT DEFAULT '',
    settings TEXT DEFAULT '',
    num_chapters INTEGER DEFAULT 3,
    stage TEXT DEFAULT 'draft',          -- draft/outlining/outline_review/analyzed/plans_ready/body_ready/wait_model/revising/done/failed/cancelled
    claude_ok INTEGER DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chapters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL REFERENCES works(id),
    number INTEGER NOT NULL,
    title TEXT DEFAULT '',
    outline TEXT DEFAULT '',
    status TEXT DEFAULT 'outline',       -- outline/outlined/generating/generated/revising/final
    UNIQUE(work_id, number)
);
CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL,
    chapter_id INTEGER,
    kind TEXT NOT NULL,                  -- save_artifact の振り分けで決まる（source/prompt/draft/state/think/summary/revised/final/log/plan/rev_outline/backup/check 等）
    path TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL,
    chapter_id INTEGER,
    kind TEXT NOT NULL,                  -- pipeline.HANDLERS のキー
    status TEXT DEFAULT 'queued',        -- queued/running/done/failed/cancelled
    payload TEXT DEFAULT '{}',
    error TEXT DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS glossary (
    term TEXT PRIMARY KEY,
    memo TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL,
    chapter_id INTEGER,
    source TEXT NOT NULL,                -- q4/muse/user
    body TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # chapters.work_id の参照整合性を効かせる（#12。効くのは chapters のみで、
    # artifacts/jobs/notices/reviews には REFERENCES が無い）
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")  # timeout=30 と同値の明示
    return conn


def _migrate_v1(c):
    """版1：従来 init_db が列の有無で足していた列追加と、#7 のインデックス。

    冪等（列・インデックスは存在チェック付き）なので、user_version=0 の
    既存 DB・新規 DB のどちらにもそのまま適用できる。
    """
    cols = [r[1] for r in c.execute("PRAGMA table_info(works)").fetchall()]
    if "fanfic" not in cols:
        c.execute("ALTER TABLE works ADD COLUMN fanfic INTEGER DEFAULT 0")
    if "mode" not in cols:
        c.execute("ALTER TABLE works ADD COLUMN mode TEXT DEFAULT 'switch'")
    if "min_chars" not in cols:
        c.execute("ALTER TABLE works ADD COLUMN min_chars INTEGER DEFAULT 0")
    if "web_search" not in cols:
        c.execute("ALTER TABLE works ADD COLUMN web_search INTEGER DEFAULT 1")
    if "continuation" not in cols:
        c.execute("ALTER TABLE works ADD COLUMN continuation INTEGER DEFAULT 0")
    if "erotic_level" not in cols:
        c.execute("ALTER TABLE works ADD COLUMN erotic_level INTEGER DEFAULT 1")
    ccols = [r[1] for r in c.execute("PRAGMA table_info(chapters)").fetchall()]
    if "erotic_level" not in ccols:
        c.execute("ALTER TABLE chapters ADD COLUMN erotic_level INTEGER")
    jcols = [r[1] for r in c.execute("PRAGMA table_info(jobs)").fetchall()]
    if "usage" not in jcols:
        c.execute("ALTER TABLE jobs ADD COLUMN usage TEXT DEFAULT ''")
    # 検索用インデックス（#7）
    c.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_lookup "
              "ON artifacts(work_id, chapter_id, kind, id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_work_status "
              "ON jobs(work_id, status)")


def _migrate_v2(c):
    """版2：live:* の揮発状態を設定テーブルから live_state 表へ分離する（#8）。

    生成中の逐次状態（live:phase:* や live:body_chars 等）は設定とは性質が
    違い、混ざっていると設定のバックアップ・棚卸しの邪魔になる。移行は
    行をそのまま移し、settings 側の live:* は削除する。
    """
    c.execute("CREATE TABLE IF NOT EXISTS live_state "
              "(key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')")
    c.execute("INSERT OR REPLACE INTO live_state(key, value) "
              "SELECT key, value FROM settings WHERE key LIKE 'live:%'")
    c.execute("DELETE FROM settings WHERE key LIKE 'live:%'")


MIGRATIONS = [(1, _migrate_v1), (2, _migrate_v2)]


def init_db():
    global DB_VERSION, SCHEMA_TOO_NEW
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with _lock, contextlib.closing(connect()) as c:
        c.executescript(SCHEMA)
        ver = c.execute("PRAGMA user_version").fetchone()[0]
        fresh = ver == 0  # 版0＝作ったばかりの DB（または版管理より前の旧 DB。作品の有無で見分ける）
        DB_VERSION = ver
        SCHEMA_TOO_NEW = ver > SCHEMA_VERSION
        if SCHEMA_TOO_NEW:
            # 新しい版の DB を古いコードで触らない。移行はスキップし、
            # 版番号も書き換えない（ワーカーの停止は main._startup 側）
            print(f"[novel-harness] 警告: DB のスキーマ版（{ver}）がアプリの"
                  f"対応版（{SCHEMA_VERSION}）より新しいため、移行をスキップします",
                  flush=True)
            return
        for target, fn in MIGRATIONS:
            if ver >= target:
                continue
            # 移行と版番号の更新は1トランザクションで包む（Python 3.12 の
            # sqlite3 は DDL の前に暗黙のトランザクションを開かないため、
            # 明示しないと「列だけ追加されて版が古いまま」になり得る）
            c.commit()
            c.execute("BEGIN")
            fn(c)
            c.execute(f"PRAGMA user_version={int(target)}")
            c.commit()
            ver = target
        DB_VERSION = ver
        if fresh:
            _default_web_search_off(c)


def _default_web_search_off(c):
    """新しい環境だけ、Web検索の既定を OFF にする（#39：LAN 完結の運用を既定にする）。

    init_db が作ったばかりの DB（版0から移行し、作品が無い）に限って
    web_search_enabled=0 を書く。既存の環境（版1以上、または作品がある旧 DB）には
    何も書かないので、未設定ならコード側の既定（ON）のまま、今の動作が保たれる。
    旧い版のバックアップを復元した場合も、版1以上か作品があるので同じく ON のまま。
    すでに値があれば触らない。スキーマの版は上げない（表の形は変えないため）。
    """
    if c.execute("SELECT 1 FROM settings WHERE key='web_search_enabled'").fetchone():
        return
    if c.execute("SELECT 1 FROM works LIMIT 1").fetchone() is not None:
        return
    c.execute("INSERT INTO settings(key, value) VALUES('web_search_enabled', '0')")
    c.commit()


def q(sql: str, args=()):
    # sqlite3 の with は commit/rollback だけで close しないため、
    # contextlib.closing で接続を確実に閉じる（#12）
    with _lock, contextlib.closing(connect()) as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def one(sql: str, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def run(sql: str, args=()) -> int:
    with _lock, contextlib.closing(connect()) as c:
        cur = c.execute(sql, args)
        c.commit()
        return cur.lastrowid


def run_count(sql: str, args=()) -> int:
    """UPDATE / DELETE を実行し、変更した行数を返す（条件付き更新の成否判定用・#22）。"""
    with _lock, contextlib.closing(connect()) as c:
        cur = c.execute(sql, args)
        c.commit()
        return cur.rowcount


@contextlib.contextmanager
def transaction():
    """複数の SQL を1接続・1トランザクションで実行する。失敗時は巻き戻す。"""
    with _lock, contextlib.closing(connect()) as c:
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise


def now() -> float:
    return time.time()


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def get_setting(key: str, default: str = "") -> str:
    row = one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str):
    run("INSERT INTO settings(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def get_live(key: str, default: str = "") -> str:
    """揮発状態（live:*）の読み取り（#8：live_state 表。版2移行後に使う）。"""
    row = one("SELECT value FROM live_state WHERE key=?", (key,))
    return row["value"] if row else default


def set_live(key: str, value: str):
    run("INSERT INTO live_state(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def get_int_setting(key: str, default: int) -> int:
    try:
        return int(get_setting(key, str(default)))
    except ValueError:
        return default


def get_float_setting(key: str, default: float) -> float:
    try:
        return float(get_setting(key, str(default)))
    except ValueError:
        return default
