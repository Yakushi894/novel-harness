"""原稿の保護と、途中で欠けた本文を完成扱いにしないこと。"""
import http.server
import json
import threading

import pytest
from fastapi.testclient import TestClient

import db
import llm
import main
import pipeline
from conftest import make_chapter, make_work

MANUSCRIPT = "著者の原稿。" * 20


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)


def _work(num=2, **cols):
    w = make_work(num)
    for k, v in cols.items():
        db.run(f"UPDATE works SET {k}=? WHERE id=?", (v, w["id"]))
    return db.one("SELECT * FROM works WHERE id=?", (w["id"],))


def _continuation(mode="switch"):
    w = _work(continuation=1, mode=mode)
    pipeline.save_artifact(w, None, "source", "novel.txt", MANUSCRIPT)
    pipeline._register_prologue_chapter(w, "状態0")
    return w, db.one("SELECT * FROM chapters WHERE work_id=? AND number=0", (w["id"],))


def _job(w, **payload):
    jid = db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
                 " VALUES(?,'x','running',?,?,?)", (w["id"], json.dumps(payload), db.now(), db.now()))
    return db.one("SELECT * FROM jobs WHERE id=?", (jid,))


def _text(w, ch, kind):
    a = pipeline.latest_artifact(w["id"], ch["id"], kind)
    return pipeline.read_text(a["path"]) if a else None


def _status(ch):
    return db.one("SELECT status FROM chapters WHERE id=?", (ch["id"],))["status"]


def _patch_chat(monkeypatch, fn):
    real = llm.chat
    phases = []

    def chat(model, system, user, **kw):
        phase = kw.get("phase") or ""
        phases.append(phase)
        r = fn(phase, phases)
        return real(model, system, user, **kw) if r is None else r

    monkeypatch.setattr(llm, "chat", chat)
    return phases


# --- 第0章（読み込んだ原稿）を書き換えない ---

@pytest.mark.parametrize("mode", ["switch", "thread"])
def test_revise_all_keeps_chapter0(mode):
    w, c0 = _continuation(mode)
    c1 = make_chapter(w, 1, status="generated")
    pipeline.save_artifact(w, c1, "draft", "ch001.txt", "第1章の本文")
    pipeline.do_revise_all(_job(w), w)
    assert _text(w, c0, "final") == MANUSCRIPT
    assert _text(w, c1, "final")
    assert _status(c1) == "final"


def test_revise_all_external_keeps_chapter0(monkeypatch):
    w, c0 = _continuation()
    monkeypatch.setattr(pipeline.providers, "is_external", lambda pid: True)
    monkeypatch.setattr(pipeline.providers, "model", lambda pid: "m")
    monkeypatch.setattr(pipeline.providers, "revise_model", lambda pid: "m2")
    monkeypatch.setattr(llm, "MOCK", False)
    called = _patch_chat(monkeypatch, lambda p, ps: "書き換え")
    pipeline.do_revise_all(_job(w), w)
    assert not called
    assert _text(w, c0, "final") == MANUSCRIPT


def test_revise_skips_chapter_without_body(monkeypatch):
    w = _work()
    c = make_chapter(w, 1, status="generated")
    called = _patch_chat(monkeypatch, lambda p, ps: None)
    assert pipeline.revise_chapters(_job(w), w, [c])
    assert not called
    assert _text(w, c, "final") is None
    assert _status(c) == "generated"


def test_single_act_on_continuation_starts_chapter1():
    w, _c0 = _continuation("single")
    c = TestClient(main.app)
    c.post(f"/works/{w['id']}/single_act", data={"notes": "続き"}, follow_redirects=False)
    kinds = [j["kind"] for j in db.q("SELECT kind FROM jobs WHERE work_id=? ORDER BY id", (w["id"],))]
    assert kinds == ["outline", "generate_thread"]
    # 第1章ができた後は第1章を作り直す
    db.run("DELETE FROM jobs WHERE work_id=?", (w["id"],))
    c1 = make_chapter(w, 1, status="generated")
    c.post(f"/works/{w['id']}/single_act", data={"notes": "直して"}, follow_redirects=False)
    j = db.one("SELECT * FROM jobs WHERE work_id=?", (w["id"],))
    assert j["kind"] == "regen_chapter"
    assert json.loads(j["payload"])["chapter_id"] == c1["id"]


@pytest.mark.parametrize("handler", [pipeline.do_regen_chapter, pipeline.do_regen_full])
def test_regen_refuses_chapter0(handler):
    w, c0 = _continuation()
    with pytest.raises(RuntimeError, match="第0章"):
        handler(_job(w, chapter_id=c0["id"]), w)
    assert _text(w, c0, "final") == MANUSCRIPT
    assert _status(c0) == "generated"


# --- 途中で失敗した章を生成済みにしない ---

def _fail_second_continue(phase, phases):
    if "書き足し" in phase:
        if sum("書き足し" in p for p in phases) > 1:
            raise RuntimeError("切断")
        return "あ" * 600
    if "本文を生成中" in phase:
        return "い" * 3000
    return None


def _fail_summary(phase, _phases):
    if "要約" in phase:
        raise RuntimeError("切断")
    return None


@pytest.mark.parametrize("thread", [False, True])
@pytest.mark.parametrize("fail,min_chars", [(_fail_second_continue, 5000), (_fail_summary, 0)])
def test_interrupted_chapter_is_regenerated(monkeypatch, thread, fail, min_chars):
    w = _work(1, min_chars=min_chars, mode="thread" if thread else "switch")
    c = make_chapter(w, 1, status="outlined")
    run = pipeline.do_generate_thread if thread else pipeline.do_generate_chapters
    with monkeypatch.context() as m:
        _patch_chat(m, fail)
        with pytest.raises(RuntimeError, match="切断"):
            run(_job(w), w)
    pipeline._reset_after_job(w)
    assert _text(w, c, "draft")  # 下書きは残す
    assert _status(c) == "outlined"
    # 再実行で最後まで作られ、印も残らない
    with monkeypatch.context() as m:
        _patch_chat(m, lambda p, ps: "う" * 6000 if "本文を生成中" in p else None)
        run(_job(w), w)
    assert _status(c) == "generated"
    assert _text(w, c, "summary")
    assert not pipeline.body_incomplete(c["id"])


@pytest.mark.parametrize("exc", [RuntimeError, llm.JobCancelledError])
def test_interrupted_regen_with_partial_draft(monkeypatch, exc):
    w = _work(1, min_chars=5000)
    c = make_chapter(w, 1, status="generated")
    pipeline.save_artifact(w, c, "draft", "ch001.txt", "元" * 6000)

    def fail(phase, phases):
        try:
            return _fail_second_continue(phase, phases)
        except RuntimeError:
            raise exc("中断")

    _patch_chat(monkeypatch, fail)
    with pytest.raises(exc):
        pipeline.do_regen_chapter(_job(w, chapter_id=c["id"]), w)
    pipeline._reset_after_job(w)
    assert _status(c) == "outlined"


def test_failed_regen_before_any_save_keeps_generated(monkeypatch):
    w = _work(1)
    c = make_chapter(w, 1, status="generated")
    pipeline.save_artifact(w, c, "draft", "ch001.txt", "元の本文")

    def fail(_p, _ps):
        raise RuntimeError("切断")

    _patch_chat(monkeypatch, fail)
    with pytest.raises(RuntimeError):
        pipeline.do_regen_chapter(_job(w, chapter_id=c["id"]), w)
    pipeline._reset_after_job(w)
    assert _status(c) == "generated"
    assert _text(w, c, "draft") == "元の本文"
