"""#77：本文のある章で展開計画だけ作り直しても、本文から作った終了状態を残す。

本文（draft / final）と state が揃っている章では、計画の「章終了時の状態」で
state を上書きしない。本文の無い章、および本文はあるが state がまだ無い章では、
従来どおり計画の終了状態を state として次章へ渡す。
モデルは MOCK_LLM のモック応答を使う。
"""
import json

import db
import pipeline
from conftest import make_chapter, make_work

BODY_STATE = "本文から作った終了状態：主人公は灯台の中にいる。"
PLAN_END_MARK = "（モック）主人公：灯台に到着。灯台守：面会直前。未解決：手紙の差出人。"
REGEN_END_MARK = "（モック再生成）灯台守：決意を固めた。主人公：港に残留。未解決：地図の印。"


def _job(w, ch=None, payload=None):
    data = payload if payload is not None else {"chapter_id": ch["id"]}
    jid = db.run(
        "INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?)",
        (w["id"], "x", "running", json.dumps(data), db.now(), db.now()))
    return db.one("SELECT * FROM jobs WHERE id=?", (jid,))


def _setup(body_kind=None):
    w = make_work(2)
    ch1 = make_chapter(w, 1, title="第一章", outline="概要1")
    ch2 = make_chapter(w, 2, title="第二章", outline="概要2")
    if body_kind:
        pipeline.save_artifact(w, ch1, body_kind, "ch001.txt", "第1章の本文")
        pipeline.save_artifact(w, ch1, "state", "ch001_state.txt", BODY_STATE)
    return w, ch1, ch2


def test_plan_design_keeps_body_state_when_draft_exists():
    w, ch1, ch2 = _setup("draft")
    pipeline.do_plan_design(_job(w, ch1), w)
    assert pipeline.chapter_end_state(w, ch1) == BODY_STATE
    assert pipeline.current_state(w, before_number=2) == BODY_STATE
    plan = pipeline.get_plan(w, ch1)
    assert plan["章終了時の状態"] == PLAN_END_MARK
    assert pipeline.latest_artifact(w["id"], ch1["id"], "draft") is not None
    assert pipeline.read_text(
        pipeline.latest_artifact(w["id"], ch1["id"], "draft")["path"]) == "第1章の本文"


def test_expand_plan_one_keeps_body_state_when_final_exists():
    w, ch1, _ch2 = _setup("final")
    pipeline.do_expand_plan_one(_job(w, ch1), w)
    assert pipeline.chapter_end_state(w, ch1) == BODY_STATE
    assert pipeline.get_plan(w, ch1)["章終了時の状態"] == PLAN_END_MARK


def test_regen_plan_keeps_body_state():
    w, ch1, _ch2 = _setup("draft")
    sections = {name: f"既存-{name}" for name in pipeline.PLAN_SECTIONS if name != "終了状態"}
    pipeline.save_artifact(w, ch1, "plan", "ch001_plan.txt", pipeline.plan_to_text(sections))
    pipeline.do_regen_plan(_job(w, ch1), w)
    assert pipeline.chapter_end_state(w, ch1) == BODY_STATE
    assert pipeline.get_plan(w, ch1)["章終了時の状態"] == REGEN_END_MARK


def test_expand_plans_keeps_body_state_and_still_chains_unwritten_chapter():
    w, ch1, ch2 = _setup("draft")
    pipeline.do_expand_plans(_job(w, payload={}), w)
    assert pipeline.get_plan(w, ch1)["章終了時の状態"] == PLAN_END_MARK
    assert pipeline.chapter_end_state(w, ch1) == BODY_STATE
    # 本文の無い第2章は、計画の終了状態が state になる
    assert pipeline.chapter_end_state(w, ch2) == PLAN_END_MARK
    assert pipeline.get_plan(w, ch2)["章終了時の状態"] == PLAN_END_MARK


def test_plan_without_body_saves_end_state_for_next_chapter():
    w, ch1, _ch2 = _setup()
    pipeline.do_expand_plan_one(_job(w, ch1), w)
    assert pipeline.chapter_end_state(w, ch1) == PLAN_END_MARK
    assert pipeline.current_state(w, before_number=2) == PLAN_END_MARK
    assert pipeline.get_plan(w, ch1)["章終了時の状態"] == PLAN_END_MARK


def test_plan_fills_state_when_body_exists_but_state_is_missing():
    w, ch1, _ch2 = _setup()
    pipeline.save_artifact(w, ch1, "draft", "ch001.txt", "第1章の本文")
    assert pipeline.latest_artifact(w["id"], ch1["id"], "state") is None
    pipeline.do_expand_plan_one(_job(w, ch1), w)
    assert pipeline.chapter_end_state(w, ch1) == PLAN_END_MARK
    assert pipeline.current_state(w, before_number=2) == PLAN_END_MARK
    assert pipeline.get_plan(w, ch1)["章終了時の状態"] == PLAN_END_MARK
