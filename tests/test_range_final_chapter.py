"""#76：範囲指定の生成で、範囲の最後の章を物語の最終章とみなさない。

最終章かどうかは、予定章数（works.num_chapters）と今ある章の最大番号の
大きい方で判断する。モックの展開計画は、指示に「最終章です」があるときだけ
「終了状態」を付ける。
"""
import json

import db
import llm
import pipeline
from conftest import make_chapter, make_work

FINAL_NOTE = "この章は物語の最終章です"
NOT_FINAL_NOTE = "この章は最終章ではありません"


def _job(work, lo, hi):
    jid = db.run(
        "INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?)",
        (work["id"], "range_generate", "running",
         json.dumps({"from": lo, "to": hi}), db.now(), db.now()))
    return db.one("SELECT * FROM jobs WHERE id=?", (jid,))


def _chapter(work, number):
    return db.one("SELECT * FROM chapters WHERE work_id=? AND number=?",
                  (work["id"], number))


def _plan_prompts(calls, number):
    phase = f"第{number}章 展開計画を作成中"
    got = [user for p, user in calls if p == phase]
    assert got, f"「{phase}」の呼び出しがない：{[p for p, _ in calls]}"
    return got


def test_range_generate_does_not_treat_partial_last_as_finale(monkeypatch):
    """10章作品で第1〜3章を範囲生成しても、第3章は最終章にしない。第10章は最終章。"""
    work = make_work(num_chapters=10)
    calls = []
    real = llm.chat

    def spy(model, system, user, **kw):
        calls.append((kw.get("phase") or "", user))
        return real(model, system, user, **kw)

    monkeypatch.setattr(llm, "chat", spy)
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)

    pipeline.do_range_generate(_job(work, 1, 3), work)

    for n in (1, 2, 3):
        for user in _plan_prompts(calls, n):
            assert FINAL_NOTE not in user
            assert NOT_FINAL_NOTE in user
    plan3 = pipeline.get_plan(work, _chapter(work, 3))
    assert not (plan3.get("終了状態") or "").strip()

    calls.clear()
    pipeline.do_range_generate(_job(work, 4, 10), work)

    for n in range(4, 10):
        for user in _plan_prompts(calls, n):
            assert FINAL_NOTE not in user
            assert NOT_FINAL_NOTE in user
    for user in _plan_prompts(calls, 10):
        assert FINAL_NOTE in user
        assert NOT_FINAL_NOTE not in user
    plan10 = pipeline.get_plan(work, _chapter(work, 10))
    assert (plan10.get("終了状態") or "").strip()


def test_final_note_uses_planned_count_when_later_chapters_missing():
    work = make_work(num_chapters=10)
    chapters = [make_chapter(work, n, title=f"第{n}章", outline=f"概要{n}")
                for n in (1, 2, 3)]
    assert FINAL_NOTE not in pipeline._final_note(work, chapters[2], chapters)
    assert pipeline._last_chapter_number(work, chapters) == 10


def test_incomplete_outline_does_not_mark_last_existing_as_finale():
    """予定10章で第1〜8章しか無いとき、第8章は最終章にしない。"""
    work = make_work(num_chapters=10)
    chapters = [make_chapter(work, n, title=f"第{n}章", outline=f"概要{n}")
                for n in range(1, 9)]
    assert pipeline._last_chapter_number(work, chapters) == 10
    assert FINAL_NOTE not in pipeline._final_note(work, chapters[-1], chapters)
    assert NOT_FINAL_NOTE in pipeline._final_note(work, chapters[-1], chapters)


def test_chapter_beyond_planned_count_is_finale():
    """予定10章でも第11章があれば、最終章は第11章。"""
    work = make_work(num_chapters=10)
    chapters = [make_chapter(work, n, title=f"第{n}章", outline=f"概要{n}")
                for n in range(1, 12)]
    assert pipeline._last_chapter_number(work, chapters) == 11
    assert FINAL_NOTE not in pipeline._final_note(work, chapters[9], chapters)
    assert FINAL_NOTE in pipeline._final_note(work, chapters[-1], chapters)


def test_final_note_single_mode_uses_existing_max():
    work = make_work(num_chapters=10)
    db.run("UPDATE works SET mode=?, num_chapters=? WHERE id=?",
           ("single", 1, work["id"]))
    work = db.one("SELECT * FROM works WHERE id=?", (work["id"],))
    ch = make_chapter(work, 1, title="完結", outline="一話で終わる。")
    assert FINAL_NOTE in pipeline._final_note(work, ch, [ch])
    assert pipeline._last_chapter_number(work, [ch]) == 1
