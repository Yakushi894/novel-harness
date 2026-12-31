"""テスト共通の土台。

DB_PATH / WORKS_DIR / MOCK_LLM は app モジュールの import 時に環境変数から
読まれるため、import より前に一時ディレクトリへ差し替える。
実データ（/data・/works）には一切触れない。
"""
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "app"))

_TMP = tempfile.mkdtemp(prefix="nh-test-")
os.environ["DB_PATH"] = os.path.join(_TMP, "data", "harness.db")
os.environ["WORKS_DIR"] = os.path.join(_TMP, "works")
os.environ["MOCK_LLM"] = "1"
os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
os.environ.setdefault("no_proxy", "127.0.0.1,localhost")

import db  # noqa: E402

db.init_db()

_counter = {"n": 0}


def make_work(num_chapters=3, **kw):
    _counter["n"] += 1
    n = _counter["n"]
    wid = db.run(
        "INSERT INTO works(title, slug, request, settings, num_chapters, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (kw.get("title", f"テスト作品{n}"), f"test-{n}",
         kw.get("request", "テスト用の依頼文"), "", num_chapters, db.now(), db.now()))
    return db.one("SELECT * FROM works WHERE id=?", (wid,))


def make_chapter(work, number, title="", outline="", status="outlined"):
    cid = db.run(
        "INSERT INTO chapters(work_id, number, title, outline, status) VALUES(?,?,?,?,?)",
        (work["id"], number, title, outline, status))
    return db.one("SELECT * FROM chapters WHERE id=?", (cid,))


def pytest_collection_modifyitems(items):
    """test_smoke.py を必ず最後に実行する。

    スモークテストは実アプリを起動し、ワーカーのスレッドは終了まで動き続ける。
    後ろに別のテストがあると、残っている待機中のジョブをワーカーが同時に処理し、
    通知やログが混ざって失敗することがある。ファイル名の順には頼らない。
    """
    items.sort(key=lambda it: it.path.name == "test_smoke.py")
