"""#16 段階0：主要ページの HTML スナップショット（構造変更の回帰網）。

期待ファイルは tests/snapshots/*.html。環境変数 UPDATE_SNAPSHOTS=1 で
再生成する（再生成したら差分を必ず目視確認してから固定すること）。
変動要素（ID・日時・相対時刻・サイドバー）は _normalize で伏せてから比較する。
対象は作品ページ・章ページ・設定・ログイン（内容をテスト側で統制できる
ページ）。トップページは全作品一覧を含むため対象外。
"""
import os
import re

import main
import pipeline
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)
SNAP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapshots")


def _normalize(s):
    s = re.sub(r"(<div class='sidebar'>).*?(</div><div class='main'>)",
               r"\1SIDEBAR\2", s, flags=re.S)
    s = re.sub(r"テスト作品\d+", "テスト作品N", s)
    s = re.sub(r"test-\d+", "test-N", s)
    s = re.sub(r"/works/\d+", "/works/N", s)
    s = re.sub(r"/chapters/\d+", "/chapters/N", s)
    s = re.sub(r"/artifacts/\d+", "/artifacts/N", s)
    s = re.sub(r"\d{4}[-/]\d{2}[-/]\d{2} \d{2}:\d{2}(:\d{2})?", "DT", s)
    s = re.sub(r"/tmp/nh-test-\w+", "/TMP", s)  # テスト用一時ディレクトリ
    s = re.sub(r"\d+分前|\d+時間前|\d+日前|\d+秒前|たった今", "AGE", s)
    s = re.sub(r"novel-harness v\d+\.\d+(\.\d+)?", "novel-harness vX.Y", s)  # 版番号は毎回変わる
    return s


def _check(name, html_text):
    path = os.path.join(SNAP_DIR, name)
    got = _normalize(html_text)
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        os.makedirs(SNAP_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(got)
        return
    with open(path, encoding="utf-8") as f:
        want = f.read()
    assert got == want, (f"スナップショット {name} が変わっています。"
                         "意図した変更なら UPDATE_SNAPSHOTS=1 で再生成し、"
                         "差分を目視確認してから固定すること")


def test_snapshot_pages():
    w = make_work(num_chapters=2)
    c1 = make_chapter(w, 1, title="始まり", outline="概要1")
    make_chapter(w, 2, title="続き", outline="概要2")
    pipeline.save_artifact(w, c1, "final", "ch001.txt", "最終本文")
    _check("work.html", client.get(f"/works/{w['id']}").text)
    _check("chapter.html", client.get(f"/chapters/{c1['id']}").text)
    _check("settings.html", client.get("/settings").text)
    _check("login_err.html", client.get("/login?err=1").text)
