"""#72：章ごとの描写レベルの上書きが、章単位の全工程で効くこと。

作品「強め」・章「OFF」のとき、章単位の呼び出しに作品側の誘導文が混ざらず、
章側の誘導文が入ることを、llm.chat に渡る引数で確かめる。
"""
import db
import llm
import pipeline
import pytest
from conftest import make_chapter, make_work

STRONG = pipeline._EROTIC_NOTES[2]
OFF = pipeline._EROTIC_NOTES[4]
JOB = {"id": 0, "payload": "{}"}


@pytest.fixture
def calls(monkeypatch):
    """llm.chat に渡った (phase, system＋user) を記録する。応答は従来のモックのまま。"""
    seen = []
    real = llm.chat

    def spy(model, system, user, **kw):
        seen.append((kw.get("phase") or "", system + "\n" + user))
        return real(model, system, user, **kw)

    monkeypatch.setattr(llm, "chat", spy)
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_cancelled", lambda job: False)
    return seen


def _work(work_level, chapter_level, min_chars=0):
    w = make_work(num_chapters=1)
    db.run("UPDATE works SET erotic_level=?, min_chars=? WHERE id=?",
           (work_level, min_chars, w["id"]))
    ch = make_chapter(w, 1, title="港", outline="灯台へ向かう。")
    db.run("UPDATE chapters SET erotic_level=? WHERE id=?", (chapter_level, ch["id"]))
    return (db.one("SELECT * FROM works WHERE id=?", (w["id"],)),
            db.one("SELECT * FROM chapters WHERE id=?", (ch["id"],)))


def _prompts(calls, word):
    got = [p for phase, p in calls if word in phase]
    assert got, f"「{word}」の呼び出しがない：{[phase for phase, _ in calls]}"
    return got


def _assert_only_off(prompts):
    for p in prompts:
        assert OFF in p
        assert STRONG not in p


def test_plan_and_body_use_chapter_level(calls):
    w, ch = _work(2, 4)
    pipeline._expand_one_plan(w, ch, [ch])
    pipeline._body_pass(JOB, w, [ch])
    for word in ("展開計画を作成中", "生成指示書を作成中", "本文を生成中"):
        _assert_only_off(_prompts(calls, word))


def test_continue_uses_chapter_level(calls, monkeypatch):
    w, ch = _work(2, 4, min_chars=1000)
    spy = llm.chat

    def long_reply(model, system, user, **kw):
        spy(model, system, user, **kw)
        return "海" * 1200

    monkeypatch.setattr(llm, "chat", long_reply)
    pipeline.ensure_min_chars(JOB, w, ch, "短い本文。")
    _assert_only_off(_prompts(calls, "本文を書き足し中"))


def test_revise_uses_chapter_level(calls):
    w, ch = _work(2, 4)
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "港の朝。")
    pipeline.revise_chapters(JOB, w, [ch])
    _assert_only_off(_prompts(calls, "2次修正中"))


def test_range_outline_uses_chapter_level(calls):
    w, ch = _work(2, 4)
    pipeline._range_one_outline(w, ch)
    _assert_only_off(_prompts(calls, "概要を作成中"))


def test_without_override_work_level_applies(calls):
    """上書きが無い章は従来どおり：system と設定資料の両方に作品のレベルが入る。"""
    w, ch = _work(2, None)
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "港の朝。")
    pipeline._body_pass(JOB, w, [ch])
    pipeline.revise_chapters(JOB, w, [ch])
    for word in ("本文を生成中", "2次修正中"):
        for p in _prompts(calls, word):
            assert p.count(STRONG) == 2


def test_settings_text_follows_chapter():
    w, ch = _work(2, 4)
    assert STRONG in pipeline.settings_text(w)
    _assert_only_off([pipeline.settings_text(w, ch=ch)])


def test_standard_chapter_drops_work_note():
    """章を「標準」に上書きしたら、作品側の誘導文はどこにも入らない。"""
    w, ch = _work(2, 1)
    assert STRONG not in pipeline.settings_text(w, ch=ch)
    assert STRONG not in pipeline.sys_note(w, ch)
