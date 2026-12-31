"""用語DBのリンクが URL エンコードされ、「C++」「R&D」でも開けること（#83）。

一覧の href は esc() だけで、+ や & がクエリとして壊れて 404 になっていた。
"""
import db
import main
from fastapi.testclient import TestClient
from urllib.parse import quote

client = TestClient(main.app)


def _put(term, memo="メモ"):
    db.run("INSERT OR REPLACE INTO glossary(term, memo, created_at, updated_at) VALUES(?,?,?,?)",
           (term, memo, db.now(), db.now()))


def test_glossary_links_quote_special_terms():
    _put("C++", "シープラスプラス")
    _put("R&D", "研究開発")
    html = client.get("/glossary").text
    assert f"/glossary/view?term={quote('C++', safe='')}" in html
    assert f"/glossary/view?term={quote('R&D', safe='')}" in html
    # 生の + や & がクエリに残っていない
    assert "term=C++" not in html
    assert "term=R&D" not in html
    assert "term=R&amp;D" not in html


def test_glossary_view_opens_cpp_and_rd():
    _put("C++", "シープラスプラスのメモ")
    _put("R&D", "研究開発のメモ")
    r1 = client.get("/glossary/view", params={"term": "C++"})
    assert r1.status_code == 200
    assert "シープラスプラスのメモ" in r1.text
    r2 = client.get("/glossary/view", params={"term": "R&D"})
    assert r2.status_code == 200
    assert "研究開発のメモ" in r2.text
    # 一覧のリンクをそのまま辿っても 404 にならない
    r3 = client.get(f"/glossary/view?term={quote('C++', safe='')}")
    assert r3.status_code == 200
    r4 = client.get(f"/glossary/view?term={quote('R&D', safe='')}")
    assert r4.status_code == 200
