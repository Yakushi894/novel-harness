"""「書いてはいけない範囲」が、この章の到達点を作る出来事まで禁じないこと（#97）。

展開計画の「次章開始状態」は「章終了時の状態」と同じ内容で、本文生成の到達点に
あたる。そこへ至る出来事を禁じると、到達点の指示と矛盾する。
"""
import db
import llm
import pipeline
import pytest
from conftest import make_chapter, make_work

END = "灯台に着き、鍵を受け取った。"
JOB = {"id": 0, "payload": "{}"}


@pytest.fixture
def work2(monkeypatch):
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_cancelled", lambda job: False)
    w = make_work(num_chapters=2)
    ch = make_chapter(w, 1, title="港", outline="灯台へ向かう。")
    make_chapter(w, 2, title="嵐", outline="嵐の中で船を出す。")
    pipeline._save_plan(w, ch, {
        "詳細概要": "港を出る。", "章内容詳細": "灯台へ歩く。",
        "章終了時の状態": END, "次章開始状態": END})
    return w, ch


def _assert_scope(text):
    # 到達点を作る出来事は、この章で書くよう指示する（禁じない）
    before = text.split(END)[0]
    assert "この状態がこの章の到達点です" in before
    assert "ここへ至る出来事はこの章で書き" in before
    assert "この状態を作る出来事は次章の担当" not in text
    # その先と、次章の概要は引き続き禁じる
    assert "この状態より先の出来事は書かないでください" in before
    head, _, tail = text.partition("第2章「嵐」の概要")
    assert tail and "この章では書かないでください" in tail.split("嵐の中で船を出す。")[0]


def test_end_state_is_goal_not_forbidden(work2):
    _assert_scope(pipeline.forbidden_scope_text(*work2))


def test_body_and_continue_prompts(work2, monkeypatch):
    """本文生成と書き足しの両方に、矛盾しない文が渡る。"""
    w, ch = work2
    db.run("UPDATE works SET min_chars=1000 WHERE id=?", (w["id"],))
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    seen = {}

    def fake(model, system, user, phase="", **kw):
        seen[phase] = user
        return "続" * 1000 if "書き足し" in phase else "短い本文。"

    monkeypatch.setattr(llm, "chat", fake)
    assert pipeline._body_pass(JOB, w, [ch])
    for word in ("本文を生成中", "本文を書き足し中"):
        user = next(u for p, u in seen.items() if word in p)
        _assert_scope(user.split("# 書いてはいけない範囲（次章の内容）")[1])


def test_without_plan_only_next_outline(work2):
    w, _ = work2
    ch2 = db.one("SELECT * FROM chapters WHERE work_id=? AND number=2", (w["id"],))
    assert "次章の指定はありません" in pipeline.forbidden_scope_text(w, ch2)
    db.run("DELETE FROM artifacts WHERE work_id=? AND kind='plan'", (w["id"],))
    ch1 = db.one("SELECT * FROM chapters WHERE work_id=? AND number=1", (w["id"],))
    text = pipeline.forbidden_scope_text(w, ch1)
    assert "嵐の中で船を出す。" in text and "到達点です" not in text
