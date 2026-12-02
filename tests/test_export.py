"""#15：書き出し統一（build_combined_text・filename*・章別ダウンロード）のテスト。"""
import os
from urllib.parse import quote

import db
import main
import pipeline
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)


def _work_with_bodies():
    w = make_work(num_chapters=3)
    c1 = make_chapter(w, 1, title="始まり", outline="o1")
    c2 = make_chapter(w, 2, title="途中", outline="o2")
    c3 = make_chapter(w, 3, title="終わり", outline="o3")
    pipeline.save_artifact(w, c1, "final", "ch001.txt", "最終本文1")
    pipeline.save_artifact(w, c2, "draft", "ch002.txt", "下書き本文2")
    pipeline.save_artifact(w, c3, "final", "ch003.txt", "最終本文3")
    return w, c1, c2, c3


def test_download_final_only_and_headers():
    w, _c1, _c2, _c3 = _work_with_bodies()
    r = client.get(f"/works/{w['id']}/download")
    assert r.status_code == 200
    expected = "\n".join([
        w["title"], "",
        "第1章　始まり", "", "最終本文1", "",
        "第3章　終わり", "", "最終本文3", "",
    ])
    assert r.text == expected
    assert "下書き本文2" not in r.text
    cd = r.headers["content-disposition"]
    assert f'filename="{w["slug"]}.txt"' in cd
    assert "filename*=UTF-8''" in cd
    assert quote(w["title"] + ".txt", safe="") in cd


def test_download_with_draft_param():
    w, _c1, _c2, _c3 = _work_with_bodies()
    r = client.get(f"/works/{w['id']}/download", params={"draft": 1})
    assert r.status_code == 200
    assert "第2章　途中（下書き）" in r.text
    assert "下書き本文2" in r.text
    body, used, drafts = main.build_combined_text(w, include_draft=True)
    assert (used, drafts) == (3, 1)
    assert r.text == body


def test_export_matches_draft_included_download():
    w, _c1, _c2, _c3 = _work_with_bodies()
    r = client.post(f"/works/{w['id']}/export_combined", follow_redirects=False)
    assert r.status_code == 303
    path = os.path.join(pipeline.work_dir(w["slug"]), "まとめ.txt")
    assert pipeline.read_text(path) == client.get(
        f"/works/{w['id']}/download", params={"draft": 1}).text


def test_export_no_body_notices_and_writes_nothing():
    w = make_work(num_chapters=1)
    make_chapter(w, 1, title="始まり", outline="o1")
    r = client.post(f"/works/{w['id']}/export_combined", follow_redirects=False)
    assert r.status_code == 303
    path = os.path.join(pipeline.work_dir(w["slug"]), "まとめ.txt")
    assert not os.path.exists(path)
    notices = db.q("SELECT body FROM notices WHERE work_id=?", (w["id"],))
    assert any("書き出せる本文" in n["body"] for n in notices)


def test_download_no_body_returns_title_only():
    w = make_work(num_chapters=1)
    make_chapter(w, 1, title="始まり", outline="o1")
    r = client.get(f"/works/{w['id']}/download")
    assert r.status_code == 200
    assert r.text == w["title"] + "\n"


def test_chapter_download_final_preferred():
    w, c1, _c2, _c3 = _work_with_bodies()
    pipeline.save_artifact(w, c1, "draft", "ch001.txt", "下書き本文1")
    r = client.get(f"/chapters/{c1['id']}/download")
    assert r.status_code == 200
    assert r.text == "最終本文1"
    cd = r.headers["content-disposition"]
    assert f'filename="{w["slug"]}-ch001.txt"' in cd
    assert "filename*=UTF-8''" in cd
    assert quote(f"{w['title']}_第1章.txt", safe="") in cd


def test_chapter_download_draft_fallback_and_404():
    w, _c1, c2, _c3 = _work_with_bodies()
    r = client.get(f"/chapters/{c2['id']}/download")
    assert r.status_code == 200
    assert r.text == "下書き本文2"
    c9 = make_chapter(w, 9, title="未生成", outline="o9")
    assert client.get(f"/chapters/{c9['id']}/download").status_code == 404
    assert client.get("/chapters/999999/download").status_code == 404


def test_chapter_zero_filename():
    w = make_work(num_chapters=1)
    c0 = make_chapter(w, 0, title="既存文書", outline="")
    pipeline.save_artifact(w, c0, "final", "ch000.txt", "既存文書の本文")
    r = client.get(f"/chapters/{c0['id']}/download")
    assert r.status_code == 200
    assert quote(f"{w['title']}_第0章.txt", safe="") in r.headers["content-disposition"]
