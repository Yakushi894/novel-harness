"""用語メモのファイル名衝突（#27）。

先頭40文字（記号除去後）が同じ2用語、記号だけ違う2用語でも、
作成・削除が互いに干渉しないことを確かめる。旧名（v2.0 まで）のメモは
先頭行「【用語】{用語}」で本人確認してから消す。
"""
import os

import db
import main
import pipeline
from conftest import make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)

LONG_A = "あ" * 40 + "甲"
LONG_B = "あ" * 40 + "乙"


def _memo(term):
    return f"【用語】{term}\n（テスト用のメモ）"


def _save(work, term, legacy=False):
    name = pipeline._legacy_glossary_filename(term) if legacy else pipeline.glossary_filename(term)
    path = pipeline.save_artifact(work, None, "glossary", name, _memo(term))
    db.run("INSERT OR REPLACE INTO glossary(term, memo, created_at, updated_at) VALUES(?,?,?,?)",
           (term, _memo(term), db.now(), db.now()))
    return path


def _paths(work):
    return {a["path"] for a in db.q(
        "SELECT path FROM artifacts WHERE work_id=? AND kind='glossary'", (work["id"],))}


def test_filenames_are_distinct():
    assert pipeline.glossary_filename(LONG_A) != pipeline.glossary_filename(LONG_B)
    assert pipeline.glossary_filename("C++") != pipeline.glossary_filename("C#")
    # 旧名は衝突していた（前提の確認）
    assert pipeline._legacy_glossary_filename(LONG_A) == pipeline._legacy_glossary_filename(LONG_B)


def test_delete_one_term_keeps_the_other():
    w = make_work()
    pa, pb = _save(w, LONG_A), _save(w, LONG_B)
    r = client.post("/glossary/delete", data={"term": LONG_A}, follow_redirects=False)
    assert r.status_code == 303
    assert not os.path.exists(pa)
    assert os.path.exists(pb)
    assert _paths(w) == {pb}


def test_legacy_name_deleted_only_for_its_own_term():
    w = make_work()
    pb = _save(w, LONG_B, legacy=True)  # 旧名。LONG_A の旧名と同じファイル名
    rows = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='glossary'", (w["id"],))
    assert pipeline.glossary_artifacts_for(LONG_A, rows) == []  # 別用語は巻き込まない
    assert [a["path"] for a in pipeline.glossary_artifacts_for(LONG_B, rows)] == [pb]
