"""#9 第2段：形式崩れの自動再プロンプト（概要・展開計画）と部分成功のテスト。

llm.chat はフェーズ名で振り分けるフェイクに差し替える（用語チェックや
終了状態の作成など、対象外の呼び出しは既定応答で受ける）。
"""
import pytest

import db
import pipeline
from conftest import make_chapter, make_work

_VALID_OUTLINE = (
    "第1章 始まり\n本文1の内容。\n\n"
    "第2章 途中\n本文2の内容。\n\n"
    "第3章 終わり\n本文3の内容。\n"
)
_GARBAGE = "これは形式の崩れた出力です。見出しがありません。"


def _fake(mapping, default=""):
    state = {"n": 0}

    def chat(*a, **kw):
        phase = kw.get("phase") or ""
        for key, outs in mapping.items():
            if key in phase:
                state["n"] += 1
                return outs.pop(0)
        return default

    chat.state = state
    return chat


def _chapters(work):
    return db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))


def test_outline_retry_recovers(monkeypatch):
    work = make_work(num_chapters=3)
    fake = _fake({"章概要を作成中": [_GARBAGE, _VALID_OUTLINE]})
    monkeypatch.setattr(pipeline.llm, "chat", fake)
    pipeline.do_outline({}, work)
    assert fake.state["n"] == 2
    assert [c["number"] for c in _chapters(work)] == [1, 2, 3]


def test_outline_retry_disabled_by_setting(monkeypatch):
    work = make_work(num_chapters=3)
    fake = _fake({"章概要を作成中": [_GARBAGE]})
    monkeypatch.setattr(pipeline.llm, "chat", fake)
    db.set_setting("parser_retry", "0")
    try:
        with pytest.raises(RuntimeError):
            pipeline.do_outline({}, work)
    finally:
        db.set_setting("parser_retry", "1")
    assert fake.state["n"] == 1


def test_outline_retry_exhausts_and_raises(monkeypatch):
    work = make_work(num_chapters=3)
    fake = _fake({"章概要を作成中": [_GARBAGE, _GARBAGE, _GARBAGE]})
    monkeypatch.setattr(pipeline.llm, "chat", fake)
    with pytest.raises(RuntimeError):
        pipeline.do_outline({}, work)
    assert fake.state["n"] == 3  # 初回＋再試行2回


_PLAN_FULL = (
    "## 詳細概要\n詳細の文。\n\n## 章開始時の状態\n開始の文。\n\n"
    "## 章終了時の目標状態\n目標の文。\n\n## 章内容詳細\n内容の文。\n\n"
    "## 章終了時の状態\n終了の文。\n\n## 次章開始状態\n次章の文。\n"
)
_PLAN_PARTIAL = (
    "## 章開始時の状態\n開始の文。\n\n## 章終了時の目標状態\n目標の文。\n\n"
    "## 章内容詳細\n内容の文。\n\n## 章終了時の状態\n終了の文。\n\n"
    "## 次章開始状態\n次章の文。\n"
)


def test_expand_plan_retry_recovers(monkeypatch):
    work = make_work(num_chapters=3)
    ch = make_chapter(work, 1, title="第一章", outline="概要1")
    chapters = _chapters(work)
    fake = _fake({"展開計画を作成中": [_GARBAGE, _PLAN_FULL]}, default="終了状態の文。")
    monkeypatch.setattr(pipeline.llm, "chat", fake)
    pipeline._expand_one_plan(work, ch, chapters)
    assert fake.state["n"] == 2
    plan = pipeline.get_plan(work, ch)
    assert plan["章内容詳細"] == "内容の文。"


def test_expand_plan_partial_success_notices_missing(monkeypatch):
    work = make_work(num_chapters=3)
    ch = make_chapter(work, 1, title="第一章", outline="概要1")
    chapters = _chapters(work)
    fake = _fake({"展開計画を作成中": [_PLAN_PARTIAL]}, default="終了状態の文。")
    monkeypatch.setattr(pipeline.llm, "chat", fake)
    pipeline._expand_one_plan(work, ch, chapters)
    assert fake.state["n"] == 1  # 必須の節はあるので再試行しない
    plan = pipeline.get_plan(work, ch)
    assert plan["章内容詳細"] == "内容の文。"
    notices = db.q("SELECT body FROM notices WHERE work_id=?", (work["id"],))
    assert any("詳細概要" in n["body"] for n in notices)
