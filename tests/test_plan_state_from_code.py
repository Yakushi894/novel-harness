"""#97 B：展開計画の「章開始時の状態」「次章開始状態」をモデルに書き写させず、コードで埋める。

- プロンプトは2つの節を要求しない（PLAN_PROMPT_SECTIONS からも外す）
- 保存される計画では「章開始時の状態」＝入力した開始状態、「次章開始状態」＝「章終了時の状態」
- モデルが旧来どおり2つの節を書いても、コードで決めた内容に置き換える
- 2つの節が無くても「節が生成できませんでした」の通知は出ない
- 追加指定つき再生成では開始状態を固定し、「次章開始状態」を新しい終了状態にそろえる
- 次章の展開には、前章の「章終了時の状態」が開始状態として渡る
"""
import json

import db
import llm
import pipeline
import prompts
from conftest import make_chapter, make_work

START = "開始状態の本文：主人公は港町に到着した直後。"
END1 = "終了状態の本文：主人公は灯台に到着し、灯台守と面会する直前。"


def _job(w, ch=None, payload=None):
    data = payload if payload is not None else ({"chapter_id": ch["id"]} if ch else {})
    jid = db.run(
        "INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?)",
        (w["id"], "x", "running", json.dumps(data), db.now(), db.now()))
    return db.one("SELECT * FROM jobs WHERE id=?", (jid,))


def _plan_output(end=END1, extra_start=None, extra_next=None, final=False):
    parts = ["## 詳細概要\n詳細の文。"]
    if extra_start is not None:
        parts.append("## 章開始時の状態\n" + extra_start)
    parts += ["## 章終了時の目標状態\n目標の文。",
              "## 章内容詳細\n場面の流れ。",
              "## 章終了時の状態\n" + end]
    if extra_next is not None:
        parts.append("## 次章開始状態\n" + extra_next)
    if final:
        parts.append("## 終了状態\n物語の締め。")
    return "\n\n".join(parts)


def _capture(monkeypatch, outputs):
    calls = []
    seq = list(outputs)

    def fake(model, system, user, **kw):
        calls.append({"system": system, "user": user})
        return seq.pop(0) if seq else outputs[-1]

    monkeypatch.setattr(llm, "chat", fake)
    return calls


def _setup(n=3):
    w = make_work(n)
    chs = [make_chapter(w, i, title=f"第{i}章題", outline=f"概要{i}") for i in range(1, n + 1)]
    pipeline.save_artifact(w, None, "state", "state_initial.txt", START)
    return w, chs


def _notices(w):
    return "\n".join(r["body"] for r in db.q(
        "SELECT body FROM notices WHERE work_id=? ORDER BY id", (w["id"],)))


def test_prompts_do_not_ask_for_copied_states():
    assert "## 章開始時の状態" not in prompts.PLAN_EXPAND_SYSTEM
    assert "## 次章開始状態" not in prompts.PLAN_EXPAND_SYSTEM
    assert "## 次章開始状態" not in prompts.PLAN_REGEN_SYSTEM
    assert "章開始時の状態" not in pipeline.PLAN_PROMPT_SECTIONS
    assert "次章開始状態" not in pipeline.PLAN_PROMPT_SECTIONS
    # 保存形式と画面の節はそのまま
    assert "章開始時の状態" in pipeline.PLAN_SECTIONS
    assert "次章開始状態" in pipeline.PLAN_SECTIONS


def test_expand_fills_states_from_code(monkeypatch):
    w, chs = _setup()
    calls = _capture(monkeypatch, [_plan_output()])
    pipeline.do_expand_plans(_job(w), w)
    p1 = pipeline.get_plan(w, chs[0])
    assert p1["章開始時の状態"] == START
    assert p1["次章開始状態"] == END1
    assert p1["章終了時の状態"] == END1
    assert START in calls[0]["user"]  # 開始状態は入力として渡している
    assert "節が生成できませんでした" not in _notices(w)


def test_model_written_copies_are_replaced(monkeypatch):
    w, chs = _setup()
    _capture(monkeypatch, [_plan_output(extra_start="モデルが書き換えた開始状態",
                                        extra_next="モデルが書いた別の次章開始状態")])
    pipeline._expand_one_plan(w, chs[0], chs)
    p1 = pipeline.get_plan(w, chs[0])
    assert p1["章開始時の状態"] == START
    assert p1["次章開始状態"] == END1


def test_next_chapter_receives_previous_end_state(monkeypatch):
    w, chs = _setup()
    end2 = "第2章の終了状態。"
    calls = _capture(monkeypatch, [_plan_output(), _plan_output(end=end2)])
    pipeline._expand_one_plan(w, chs[0], chs)
    pipeline._expand_one_plan(w, chs[1], chs)
    assert END1 in calls[1]["user"]
    p2 = pipeline.get_plan(w, chs[1])
    assert p2["章開始時の状態"] == END1
    assert p2["次章開始状態"] == end2


def test_retry_headings_do_not_request_copied_states(monkeypatch):
    w, chs = _setup()
    calls = _capture(monkeypatch, ["形式が崩れた出力", _plan_output()])
    pipeline._expand_one_plan(w, chs[0], chs)
    assert len(calls) == 2
    retry = calls[1]["user"]
    assert "## 章内容詳細" in retry
    assert "## 章開始時の状態" not in retry
    assert "## 次章開始状態" not in retry


def test_regen_keeps_start_and_aligns_next_state(monkeypatch):
    w, chs = _setup()
    _capture(monkeypatch, [_plan_output()])
    pipeline._expand_one_plan(w, chs[0], chs)
    new_end = "作り直した後の終了状態。"
    regen = ("## 章内容詳細\n作り直した場面。\n\n## 章終了時の状態\n" + new_end
             + "\n\n## 次章開始状態\nモデルが書いた古い次章開始状態。")
    _capture(monkeypatch, [regen])
    pipeline.do_regen_plan(_job(w, chs[0], {"chapter_id": chs[0]["id"], "notes": "もっと静かに"}), w)
    p1 = pipeline.get_plan(w, chs[0])
    assert p1["章開始時の状態"] == START
    assert p1["章終了時の状態"] == new_end
    assert p1["次章開始状態"] == new_end
