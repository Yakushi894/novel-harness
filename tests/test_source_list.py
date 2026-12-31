"""成果物が50件を超えても、アップロード済み素材が作品ページに残ること（#83）。

work_detail は成果物を最新50件だけ読む。素材一覧もその結果を使っていたため、
新しい成果物が増えると古い素材が画面から消えていた。
"""
import db
import main
import pipeline
from conftest import make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)


def test_uploaded_source_stays_listed_after_many_artifacts():
    w = make_work()
    pipeline.save_artifact(w, None, "source", "material.txt", "素材の本文")
    for i in range(51):
        pipeline.save_artifact(w, None, "glossary", f"glossary_term{i}.txt", f"メモ{i}")
    n = db.one("SELECT COUNT(*) AS n FROM artifacts WHERE work_id=?", (w["id"],))["n"]
    assert n > 50
    html = client.get(f"/works/{w['id']}").text
    assert "アップロード済みファイル：" in html
    assert "material.txt" in html


def test_single_mode_lists_source_after_many_artifacts():
    w = make_work()
    db.run("UPDATE works SET mode='single' WHERE id=?", (w["id"],))
    pipeline.save_artifact(w, None, "source", "notes.txt", "単章の素材")
    for i in range(51):
        pipeline.save_artifact(w, None, "glossary", f"glossary_s{i}.txt", f"メモ{i}")
    html = client.get(f"/works/{w['id']}").text
    assert "添付済み：" in html
    assert "notes.txt" in html
