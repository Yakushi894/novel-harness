"""工程バッジの判定が、成果物一覧の表示上限（直近50件）に影響されないこと。"""
from conftest import make_work, make_chapter
import db
import main
import pipeline
from fastapi.testclient import TestClient


def test_badges_survive_many_newer_artifacts():
    w = make_work()
    chs = [make_chapter(w, i, status="final") for i in (1, 2, 3)]
    for ch in chs:
        for k in ("plan", "draft", "final"):
            pipeline.save_artifact(dict(w), dict(ch), k, f"ch{ch['number']:03d}.txt", "本文")
    c = TestClient(main.app)
    before = c.get(f"/works/{w['id']}").text.count("✔ 終了済み")
    assert before > 0
    for i in range(60):
        db.run("INSERT INTO artifacts(work_id, chapter_id, kind, path, created_at) VALUES(?,?,?,?,?)",
               (w["id"], chs[0]["id"], "log", f"/works/x/log{i}.txt", db.now()))
    after = c.get(f"/works/{w['id']}").text.count("✔ 終了済み")
    assert after == before
