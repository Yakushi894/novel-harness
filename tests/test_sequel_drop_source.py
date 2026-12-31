"""続き物で、解析後は展開計画と2次修正から既存文書の全文を外す設定（#97 D）。

#141 レビュー対応：続き物だけ・解析結果が空でない・解析後に文書が変わっていない、
のときだけ外し、外すときも末尾は残す。
"""
import json

import pytest

import db
import llm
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


HEAD = "先頭だけの目印SOURCEHEAD"
TAIL = "末尾だけの目印SOURCETAIL"
SOURCE = HEAD + "あ" * 20000 + TAIL


def _sequel(with_analysis=True, continuation=True, analysis="解析結果の本文", source=SOURCE):
    w = make_work()
    if continuation:
        db.run("UPDATE works SET continuation=1 WHERE id=?", (w["id"],))
    ch = make_chapter(w, 1, title="第1章題", outline="概要1")
    pipeline.save_artifact(dict(w), None, "source", "source.txt", source)
    if with_analysis:
        pipeline.save_artifact(dict(w), None, "analysis", "analysis.txt", analysis)
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    return w, ch


def _on():
    db.set_setting("drop_source_after_analysis", "1")


def test_default_off_keeps_source_text():
    w, ch = _sequel()
    text = pipeline.settings_text(dict(w), ch=ch, omit_source=True)
    assert HEAD in text and TAIL in text


def test_flag_on_drops_source_only_when_requested_and_analyzed():
    w, ch = _sequel()
    _on()
    dropped = pipeline.settings_text(dict(w), ch=ch, omit_source=True)
    assert HEAD not in dropped
    assert TAIL in dropped  # 末尾は残す
    assert "解析結果の本文" in dropped
    assert "末尾だけを載せています" in dropped
    kept = pipeline.settings_text(dict(w), ch=ch)
    assert HEAD in kept and TAIL in kept

    w2, ch2 = _sequel(with_analysis=False)
    assert HEAD in pipeline.settings_text(dict(w2), ch=ch2, omit_source=True)


def test_not_continuation_keeps_source():
    w, ch = _sequel(continuation=False)
    _on()
    assert HEAD in pipeline.settings_text(dict(w), ch=ch, omit_source=True)


def test_empty_analysis_keeps_source():
    w, ch = _sequel(analysis="   \n")
    _on()
    assert HEAD in pipeline.settings_text(dict(w), ch=ch, omit_source=True)


def test_source_added_after_analysis_keeps_source():
    w, ch = _sequel()
    _on()
    pipeline.save_artifact(dict(w), None, "source", "source2.txt", "あとから足した文書")
    assert HEAD in pipeline.settings_text(dict(w), ch=ch, omit_source=True)


def test_short_source_is_kept_whole():
    w, ch = _sequel(source="短い文書" + TAIL)
    _on()
    assert "短い文書" in pipeline.settings_text(dict(w), ch=ch, omit_source=True)


def test_settings_checkbox_saves_flag():
    c = TestClient(main.app)
    c.post("/settings", data={"drop_source_after_analysis": "1"}, follow_redirects=False)
    assert db.get_setting("drop_source_after_analysis") == "1"
    c.post("/settings", data={}, follow_redirects=False)
    assert db.get_setting("drop_source_after_analysis") == "0"


def _capture(monkeypatch):
    calls = []
    real = llm.chat

    def fake(model, system, user, **kw):
        calls.append({"system": system, "user": user, "phase": kw.get("phase")})
        return real(model, system, user, **kw)

    monkeypatch.setattr(llm, "chat", fake)
    return calls


def _job(w, kind, payload=None):
    jid = db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
                 " VALUES(?,?,?,?,?,?)",
                 (w["id"], kind, "running", json.dumps(payload or {}), db.now(), db.now()))
    return db.one("SELECT * FROM jobs WHERE id=?", (jid,))


def _prompts_by_step(monkeypatch, w, ch):
    out = {}
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (w["id"],))
    calls = _capture(monkeypatch)
    try:
        pipeline._expand_one_plan(dict(w), dict(ch), chapters)
    except Exception:
        pass
    out["plan"] = "\n".join(c["user"] + c["system"] for c in calls)

    calls = _capture(monkeypatch)
    try:
        pipeline.do_regen_plan(_job(w, "regen_plan", {"chapter_id": ch["id"]}), dict(w))
    except Exception:
        pass
    out["regen"] = "\n".join(c["user"] + c["system"] for c in calls)

    calls = _capture(monkeypatch)
    try:
        pipeline._body_pass(_job(w, "generate"), dict(w),
                            db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (w["id"],)))
    except Exception:
        pass
    out["body"] = "\n".join(c["user"] + c["system"] for c in calls)

    ch_now = db.one("SELECT * FROM chapters WHERE id=?", (ch["id"],))
    if not pipeline.latest_artifact(w["id"], ch["id"], "draft"):
        pipeline.save_artifact(dict(w), dict(ch_now), "draft", "ch001.txt", "本文の下書き。")
    db.run("UPDATE chapters SET status='generated' WHERE id=?", (ch["id"],))
    calls = _capture(monkeypatch)
    try:
        pipeline.revise_chapters(_job(w, "revise"), dict(w),
                                 [db.one("SELECT * FROM chapters WHERE id=?", (ch["id"],))])
    except Exception:
        pass
    out["revise"] = "\n".join(c["user"] + c["system"] for c in calls)
    return out


def test_steps_send_expected_source_text(monkeypatch):
    w, ch = _sequel()
    _on()
    got = _prompts_by_step(monkeypatch, w, ch)
    for step in ("plan", "regen", "revise"):
        assert got[step], step
        assert HEAD not in got[step], step
        assert TAIL in got[step], step
    assert got["body"], "body"
    assert HEAD in got["body"] and TAIL in got["body"]


def test_steps_keep_source_when_flag_off(monkeypatch):
    w, ch = _sequel()
    got = _prompts_by_step(monkeypatch, w, ch)
    for step in ("plan", "regen", "revise", "body"):
        assert HEAD in got[step], step
