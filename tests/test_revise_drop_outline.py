"""#97 E：2次修正の入力から全章の概要を外す。

- 2次修正のプロンプトに「# 全章の概要」と各章の概要が入らない
- 設定資料・章の描写レベル・対象章の本文はそのまま渡る
- ほかの工程（展開計画など）の全章概要は変えない
"""
import db
import llm
import pipeline
import prompts
from conftest import make_chapter, make_work

JOB = {"id": 0, "payload": "{}"}
MARKS = ["概要マーカー一", "概要マーカー二", "概要マーカー三"]


def _setup():
    w = make_work(num_chapters=3)
    db.run("UPDATE works SET settings=? WHERE id=?", ("設定資料マーカー", w["id"]))
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    chs = [make_chapter(w, i, title=f"題{i}", outline=MARKS[i - 1]) for i in range(1, 4)]
    for ch in chs:
        pipeline.save_artifact(w, ch, "draft", f"ch{ch['number']:03d}.txt", f"本文マーカー{ch['number']}。")
    return w, chs


def _spy(monkeypatch):
    seen = []
    real = llm.chat

    def spy(model, system, user, **kw):
        seen.append((kw.get("phase") or "", system, user))
        return real(model, system, user, **kw)

    monkeypatch.setattr(llm, "chat", spy)
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_cancelled", lambda job: False)
    return seen


def test_revise_prompt_has_no_outlines_placeholder():
    assert "{outlines}" not in prompts.REVISE_USER
    assert "全章の概要" not in prompts.REVISE_USER


def test_revise_input_drops_all_chapter_outlines(monkeypatch):
    w, chs = _setup()
    seen = _spy(monkeypatch)
    assert pipeline.revise_chapters(JOB, w, chs) is not False
    rev = [(s, u) for phase, s, u in seen if "2次修正中" in phase]
    assert len(rev) == 3
    for i, (s, u) in enumerate(rev, start=1):
        assert "# 全章の概要" not in u
        for m in MARKS:
            assert m not in u and m not in s
        assert "設定資料マーカー" in u
        assert f"本文マーカー{i}。" in u
        assert f"第{i}章 題{i}" in u


def test_plan_still_gets_all_chapter_outlines(monkeypatch):
    w, chs = _setup()
    seen = _spy(monkeypatch)
    pipeline._expand_one_plan(w, chs[0], chs)
    plan = [u for phase, s, u in seen if "展開計画を作成中" in phase]
    assert plan and all(m in plan[0] for m in MARKS)
