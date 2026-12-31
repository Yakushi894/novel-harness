"""最終チェックの登場判定が、ほかの作品の用語を出さないこと（#83）。

用語DBは全作品共通。do_final_check が全件と照合していたため、
この作品で使っていない用語まで「本文に一度も登場しません」に出ていた。
LLM は差し替える（実通信なし）。
"""
import db
import pipeline
from conftest import make_chapter, make_work


def _memo(term):
    return f"【用語】{term}\n（テスト用のメモ）"


def _save_glossary(work, term):
    path = pipeline.save_artifact(work, None, "glossary", pipeline.glossary_filename(term),
                                  _memo(term))
    db.run("INSERT OR REPLACE INTO glossary(term, memo, created_at, updated_at) VALUES(?,?,?,?)",
           (term, _memo(term), db.now(), db.now()))
    return path


def _run_check(monkeypatch, work):
    monkeypatch.setattr(pipeline.llm, "chat", lambda *a, **k: "矛盾なし")
    pipeline.do_final_check({"id": 0}, work)
    art = pipeline.latest_artifact(work["id"], None, "check")
    return pipeline.read_text(art["path"])


def test_final_check_ignores_other_works_glossary_terms(monkeypatch):
    wa = make_work(title="作品A")
    wb = make_work(title="作品B")
    ch = make_chapter(wa, 1, title="始まり", outline="概要")
    pipeline.save_artifact(wa, ch, "draft", "ch001.txt", "主人公が港を歩く。")
    _save_glossary(wa, "自作品用語ABC")
    _save_glossary(wb, "他作品用語XYZ")
    text = _run_check(monkeypatch, wa)
    assert "他作品用語XYZ" not in text
    assert "自作品用語ABC：本文に一度も登場しません" in text


def test_final_check_still_reports_this_works_unused_term(monkeypatch):
    w = make_work()
    ch = make_chapter(w, 1, title="始まり", outline="概要")
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文に自作品用語ABCが出る。")
    _save_glossary(w, "自作品用語ABC")
    _save_glossary(w, "未登場用語DEF")
    text = _run_check(monkeypatch, w)
    assert "未登場用語DEF：本文に一度も登場しません" in text
    assert "自作品用語ABC：本文に一度も登場しません" not in text
