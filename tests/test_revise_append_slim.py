"""#70：修正概要の追記（本文はまだ）に軽量モードを追加する。

- slim 経路では、修正概要づくりのプロンプトに全章概要と展開計画の全文が入らないこと
- slim 経路では開始状態の作り直しが修正概要づくりより先に行われ、第1章では行われないこと
- slim でも累積の修正要綱（【N回目】マーカー）が保たれること
- slim=OFF の従来経路が変わらないこと（全章概要・計画全文が入り、作り直しは呼ばれない）
- 章ページのフォームと route が slim を payload に渡すこと（未チェックなら従来の payload）
"""
import json

import db
import main
import pipeline
import prompts
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)

OTHER_OUTLINE = "OTHERCHAPTER_OUTLINE_MARK"
PLAN_MARK = "PLAN_BODY_MARK"
PREV_STATE = "PREV_END_STATE_MARK"
REBUILT = "REBUILT_START_STATE_MARK"
BASE = "BASE_REV_OUTLINE_MARK"


def _setup(number=2):
    """number 章を対象に、他章の概要・計画・前章の終了状態・前回の修正概要を用意する。"""
    w = make_work()
    chapters = {}
    for n in (1, 2, 3):
        outline = f"第{n}章の{OTHER_OUTLINE}"
        chapters[n] = make_chapter(w, n, title=f"章{n}", outline=outline)
    ch = chapters[number]
    if number > 1:
        prev = chapters[number - 1]
        pipeline.save_artifact(w, prev, "state", f"ch{prev['number']:03d}_state.txt", PREV_STATE)
    else:
        pipeline.save_artifact(w, None, "state", "initial_state.txt", PREV_STATE)
    name = pipeline.PLAN_SECTIONS[0]
    pipeline.save_artifact(w, ch, "plan", f"ch{number:03d}_plan.txt", f"## {name}\n{PLAN_MARK}")
    pipeline.save_artifact(w, ch, "rev_outline", f"ch{number:03d}_rev_outline.txt", BASE)
    db.set_setting(f"rev_outline_notes:{ch['id']}", "【1回目】\n最初の修正指示")
    return w, ch


def _capture(monkeypatch):
    calls = []

    def fake_chat(model, system, user, **kw):
        calls.append({"system": system, "user": user, "phase": kw.get("phase", ""),
                      "max_tokens": kw.get("max_tokens")})
        if system == prompts.REV_START_STATE_SYSTEM:
            return REBUILT
        return "新しい修正概要"

    monkeypatch.setattr(pipeline.llm, "chat", fake_chat)
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)
    return calls


def _job(ch, notes, slim):
    payload = {"chapter_id": ch["id"], "notes": notes}
    if slim is not None:
        payload["slim"] = slim
    return {"id": 0, "payload": json.dumps(payload)}


def test_slim_excludes_outlines_and_plan(monkeypatch):
    w, ch = _setup(2)
    calls = _capture(monkeypatch)
    pipeline.do_revise_append(_job(ch, "二回目の指示", True), w)
    rev = calls[-1]
    assert rev["system"].startswith(prompts.REV_OUTLINE_SYSTEM)
    assert OTHER_OUTLINE not in rev["user"]
    assert PLAN_MARK not in rev["user"]
    assert PREV_STATE in rev["user"]
    assert REBUILT in rev["user"]
    assert BASE in rev["user"]
    assert "前章終了時の状態" in rev["user"]
    art = pipeline.latest_artifact(w["id"], ch["id"], "rev_outline")
    assert pipeline.read_text(art["path"]) == "新しい修正概要"


def test_slim_rebuilds_start_state_first(monkeypatch):
    w, ch = _setup(2)
    calls = _capture(monkeypatch)
    pipeline.do_revise_append(_job(ch, "二回目の指示", True), w)
    assert len(calls) == 2
    first, second = calls
    assert first["system"] == prompts.REV_START_STATE_SYSTEM
    assert PREV_STATE in first["user"] and BASE in first["user"]
    assert "開始状態を作り直し中" in first["phase"]
    assert first["max_tokens"] == pipeline.max_tokens(
        "max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096)
    assert second["system"].startswith(prompts.REV_OUTLINE_SYSTEM)
    # 作り直した開始状態は保存しない（状態チェーン・計画は変わらない）
    states = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='state' AND chapter_id=?",
                  (w["id"], ch["id"]))
    assert states == []
    assert PLAN_MARK in pipeline.plan_to_text(pipeline.get_plan(w, ch))


def test_slim_first_chapter_skips_rebuild(monkeypatch):
    w, ch = _setup(1)
    calls = _capture(monkeypatch)
    pipeline.do_revise_append(_job(ch, "二回目の指示", True), w)
    assert len(calls) == 1
    assert calls[0]["system"].startswith(prompts.REV_OUTLINE_SYSTEM)
    assert REBUILT not in calls[0]["user"]
    assert PREV_STATE in calls[0]["user"]  # 初期状態をそのまま使う


def test_slim_keeps_cumulative_notes(monkeypatch):
    w, ch = _setup(2)
    calls = _capture(monkeypatch)
    pipeline.do_revise_append(_job(ch, "二回目の指示", True), w)
    notes = db.get_setting(f"rev_outline_notes:{ch['id']}", "")
    assert "【1回目】\n最初の修正指示" in notes
    assert "【2回目】\n二回目の指示" in notes
    assert "【1回目】" in calls[-1]["user"] and "【2回目】" in calls[-1]["user"]


def test_default_path_unchanged(monkeypatch):
    for slim in (None, False):
        w, ch = _setup(2)
        calls = _capture(monkeypatch)
        pipeline.do_revise_append(_job(ch, "二回目の指示", slim), w)
        assert len(calls) == 1
        rev = calls[0]
        expected = prompts.REV_OUTLINE_USER.format(
            request=w["request"], settings=pipeline.settings_text(w),
            outlines=pipeline.outlines_text(w),
            state=pipeline.current_state(w, ch["number"]),
            number=ch["number"], title=ch["title"], outline=BASE,
            plan=pipeline.plan_to_text(pipeline.get_plan(w, ch)),
            notes=db.get_setting(f"rev_outline_notes:{ch['id']}", ""))
        assert rev["user"] == expected
        assert OTHER_OUTLINE in rev["user"] and PLAN_MARK in rev["user"]


def _last_job(w):
    return db.one("SELECT * FROM jobs WHERE work_id=? AND kind='revise_append'"
                  " ORDER BY id DESC LIMIT 1", (w["id"],))


def test_route_passes_slim_flag():
    w, ch = _setup(2)
    r = client.post(f"/chapters/{ch['id']}/revise_append",
                    data={"notes": "軽量で", "slim": "1"}, follow_redirects=False)
    assert r.status_code in (200, 303)
    assert json.loads(_last_job(w)["payload"]) == {
        "chapter_id": ch["id"], "notes": "軽量で", "slim": True}


def test_route_without_slim_keeps_old_payload():
    w, ch = _setup(2)
    r = client.post(f"/chapters/{ch['id']}/revise_append",
                    data={"notes": "従来どおり"}, follow_redirects=False)
    assert r.status_code in (200, 303)
    assert json.loads(_last_job(w)["payload"]) == {"chapter_id": ch["id"], "notes": "従来どおり"}


def test_chapter_page_shows_slim_checkbox():
    w, ch = _setup(2)
    html = client.get(f"/chapters/{ch['id']}").text
    assert "name='slim'" in html
    assert "軽量モード（全章概要を使わず、前後の状態だけで作る）" in html
