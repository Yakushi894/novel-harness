"""同じ名前のキャラクターでも、原作が違えば資料が上書きされないこと（#83）。

ファイル名が character_<名前>.txt で原作名が入っていなかった。
用語メモの #27 と同じく、原作名とハッシュをファイル名に入れる。
Web検索と LLM は差し替える（実通信なし）。
"""
import json
import os

import db
import pipeline
import pytest
from conftest import make_work


@pytest.fixture
def _web_search_on():
    saved = db.get_setting("web_search_enabled", None)
    db.set_setting("web_search_enabled", "1")
    yield
    if saved is None:
        db.run("DELETE FROM settings WHERE key='web_search_enabled'")
    else:
        db.set_setting("web_search_enabled", saved)


def test_character_filenames_differ_by_origin():
    assert pipeline.character_filename("アリス", "作品甲") != pipeline.character_filename("アリス", "作品乙")
    assert pipeline.character_filename("アリス", "作品甲") != pipeline.character_filename("アリス")
    assert pipeline.character_filename("C++", "作品") != pipeline.character_filename("C#", "作品")


def test_same_name_different_origin_keeps_both_profiles(monkeypatch, _web_search_on):
    w = make_work()
    db.run("UPDATE works SET fanfic=1, web_search=1 WHERE id=?", (w["id"],))
    w = dict(db.one("SELECT * FROM works WHERE id=?", (w["id"],)))

    monkeypatch.setattr(pipeline.search, "gather_character_material",
                        lambda name, origin="": f"素材:{origin}:{name}")

    def fake_chat(model, system, user, **kw):
        return "概要:" + user

    monkeypatch.setattr(pipeline.llm, "chat", fake_chat)

    pipeline.do_search_term(
        {"payload": json.dumps({"mode": "character", "term": "アリス", "origin": "作品甲"})}, w)
    pipeline.do_search_term(
        {"payload": json.dumps({"mode": "character", "term": "アリス", "origin": "作品乙"})}, w)

    rows = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='character' ORDER BY id",
                (w["id"],))
    assert len(rows) == 2
    names = {pipeline.character_filename("アリス", "作品甲"),
             pipeline.character_filename("アリス", "作品乙")}
    assert {os.path.basename(r["path"]) for r in rows} == names
    texts = [pipeline.read_text(r["path"]) for r in rows]
    assert any("作品甲" in t for t in texts)
    assert any("作品乙" in t for t in texts)
