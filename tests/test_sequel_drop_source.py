"""続き物で、解析後は展開計画と2次修正から既存文書の全文を外す設定（#97 D）。"""
import pytest

import db
import pipeline
from conftest import make_work, make_chapter
from fastapi.testclient import TestClient
import main

@pytest.fixture(autouse=True)
def _restore_settings():
    before = db.q("SELECT key, value FROM settings")
    yield
    db.run("DELETE FROM settings")
    for r in before:
        db.run("INSERT INTO settings(key, value) VALUES(?,?)", (r["key"], r["value"]))


SOURCE = "既存文書の全文ここだけの目印SOURCEBODY"


def _sequel(with_analysis=True):
    w = make_work()
    ch = make_chapter(w, 1)
    pipeline.save_artifact(dict(w), None, "source", "source.txt", SOURCE)
    if with_analysis:
        pipeline.save_artifact(dict(w), None, "analysis", "analysis.txt", "解析結果の本文")
    return w, ch


def test_default_off_keeps_source_text():
    w, ch = _sequel()
    text = pipeline.settings_text(dict(w), ch=ch, omit_source=True)
    assert SOURCE in text


def test_flag_on_drops_source_only_when_requested_and_analyzed():
    w, ch = _sequel()
    db.set_setting("drop_source_after_analysis", "1")
    dropped = pipeline.settings_text(dict(w), ch=ch, omit_source=True)
    assert SOURCE not in dropped
    assert "解析結果の本文" in dropped
    assert "省略しています" in dropped
    kept = pipeline.settings_text(dict(w), ch=ch)
    assert SOURCE in kept

    w2, ch2 = _sequel(with_analysis=False)
    assert SOURCE in pipeline.settings_text(dict(w2), ch=ch2, omit_source=True)


def test_settings_checkbox_saves_flag():
    c = TestClient(main.app)
    c.post("/settings", data={"drop_source_after_analysis": "1"}, follow_redirects=False)
    assert db.get_setting("drop_source_after_analysis") == "1"
    c.post("/settings", data={}, follow_redirects=False)
    assert db.get_setting("drop_source_after_analysis") == "0"
    db.set_setting("drop_source_after_analysis", "0")
