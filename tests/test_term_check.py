"""#52：自動の用語チェックの対象と選り分け（A〜D）。

LLM と Web検索は差し替える（実通信なし）。
"""
import pytest

import db
import llm
import pipeline
from conftest import make_chapter, make_work


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    saved = db.get_setting("web_search_enabled", None)
    db.set_setting("web_search_enabled", "1")
    db.run("DELETE FROM settings WHERE key='term_check_max'")
    yield
    if saved is None:
        db.run("DELETE FROM settings WHERE key='web_search_enabled'")
    else:
        db.set_setting("web_search_enabled", saved)
    db.run("DELETE FROM settings WHERE key='term_check_max'")


def _fake(monkeypatch, out):
    prompts_seen, looked_up = [], []

    def chat(model, system, user, **kw):
        prompts_seen.append(user)
        return out

    def resolve(work, term):
        looked_up.append(term)
        return f"【用語】{term}\n（モック）", True

    monkeypatch.setattr(pipeline.llm, "chat", chat)
    monkeypatch.setattr(pipeline, "resolve_term", resolve)
    return prompts_seen, looked_up


def _work_with_everything():
    w = dict(make_work(request="依頼：主人公は配信者"))
    db.run("UPDATE works SET settings=? WHERE id=?", ("設定：舞台は東京", w["id"]))
    w = dict(db.one("SELECT * FROM works WHERE id=?", (w["id"],)))
    pipeline.save_artifact(w, None, "source", "src.txt", "資料：てぇてぇ配信")
    pipeline.save_artifact(w, None, "analysis", "analysis.txt", "分析：モデルが書いた分析")
    ch = dict(make_chapter(w, 1, title="t", outline="概要：モデルが書いた概要"))
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "下書き：モデルが書いた本文")
    return w


def test_a_only_user_written_text_is_checked(monkeypatch):
    seen, _ = _fake(monkeypatch, "なし")
    w = _work_with_everything()
    pipeline.run_term_check(w)
    text = seen[0]
    for s in ("設定：舞台は東京", "依頼：主人公は配信者", "資料：てぇてぇ配信"):
        assert s in text
    for s in ("分析：", "概要：", "下書き："):
        assert s not in text


def test_b_d_parse_and_filter():
    out = "\n".join([
        "てぇてぇ｜スラング",        # ひらがなだけでもスラングは残す
        "・「VTuber」｜略語",         # 箇条書き・かぎ括弧は外す
        "アリス｜登場人物",           # 種類が想定外
        "とても｜一般語",             # 種類が想定外
        "すごい｜専門用語",           # ひらがなだけで、スラング・略語でない
        "あ｜スラング",               # 1文字
        "123｜専門用語",              # 文字を含まない
        "書式の崩れた行",             # 「｜」が無い
        "既知語｜専門用語",           # 既知
        "量子もつれ|専門用語",        # 半角の | も受ける
        "てぇてぇ｜スラング",         # 重複
        "なし",
    ])
    assert pipeline.parse_term_lines(out, known=["既知語"]) == ["てぇてぇ", "VTuber", "量子もつれ"]


def test_d_limit_default_and_setting(monkeypatch):
    out = "\n".join(f"用語{i}｜専門用語" for i in range(10))
    _, looked = _fake(monkeypatch, out)
    w = _work_with_everything()
    pipeline.run_term_check(w)
    assert len(looked) == 5  # 既定は5語
    db.set_setting("term_check_max", "2")
    db.set_setting(f"work:{w['id']}:checked_terms", "[]")
    looked.clear()
    pipeline.run_term_check(w, force=True)
    assert len(looked) == 2
    db.set_setting("term_check_max", "abc")
    assert pipeline.term_check_max() == 5


def test_c_auto_skips_when_unchanged_but_manual_always_runs(monkeypatch):
    seen, _ = _fake(monkeypatch, "なし")
    w = _work_with_everything()
    pipeline.run_term_check(w)
    pipeline.run_term_check(w)            # 文章が同じ：工程の開始時の自動実行は飛ばす
    assert len(seen) == 1
    pipeline.do_term_check({"id": 0}, w)  # 手動は必ず実行
    assert len(seen) == 2
    db.run("UPDATE works SET settings=? WHERE id=?", ("設定：舞台は大阪", w["id"]))
    w2 = dict(db.one("SELECT * FROM works WHERE id=?", (w["id"],)))
    pipeline.run_term_check(w2)           # 文章が変われば自動でも実行
    assert len(seen) == 3


def test_c_hash_not_saved_when_llm_fails(monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise llm.ExternalAPIError("congestion", 429, "1305", "busy", where="Z.ai")

    monkeypatch.setattr(pipeline.llm, "chat", boom)
    w = _work_with_everything()
    with pytest.raises(llm.ExternalAPIError):
        pipeline.run_term_check(w)
    assert db.get_setting(f"work:{w['id']}:term_check_hash", "") == ""
    with pytest.raises(llm.ExternalAPIError):
        pipeline.run_term_check(w)        # 失敗した回は「確認済み」にしない
    assert len(calls) == 2


def test_web_search_off_does_nothing(monkeypatch):
    seen, _ = _fake(monkeypatch, "てぇてぇ｜スラング")
    db.set_setting("web_search_enabled", "0")
    pipeline.run_term_check(_work_with_everything(), force=True)
    assert seen == []


def _extract_and_resolve(monkeypatch, out, resolve):
    monkeypatch.setattr(pipeline.llm, "chat", lambda *a, **k: out)
    monkeypatch.setattr(pipeline, "resolve_term", resolve)


def test_comm_error_retries_same_term_on_next_check(monkeypatch):
    """#82：1回目が通信エラーでも、次の用語チェックで同じ語を検索する。"""
    looked = []
    state = {"fail": True}

    def resolve(work, term):
        looked.append(term)
        if state["fail"]:
            raise pipeline.search.LookupNetworkError(pipeline.search.LOOKUP_NETWORK)
        return f"【用語】{term}\n（モック）", True

    _extract_and_resolve(monkeypatch, "量子もつれ｜専門用語", resolve)
    w = _work_with_everything()
    pipeline.run_term_check(w)
    assert looked == ["量子もつれ"]
    assert "量子もつれ" not in pipeline.checked_terms(w)
    assert db.get_setting(f"work:{w['id']}:term_check_hash", "") == ""

    state["fail"] = False
    looked.clear()
    pipeline.run_term_check(w)  # ハッシュ未保存なので自動でも再実行する
    assert looked == ["量子もつれ"]
    assert "量子もつれ" in pipeline.checked_terms(w)

    looked.clear()
    pipeline.do_term_check({"id": 0}, w)  # 手動でも、確認済みなら再検索しない
    assert looked == []


def test_not_found_term_is_not_searched_again(monkeypatch):
    """#82：「見つからなかった」語は従来どおり再検索しない。"""
    looked = []

    def resolve(work, term):
        looked.append(term)
        raise pipeline.search.LookupNotFound(
            pipeline.search.LOOKUP_NOT_FOUND + "。単語の表記を確認してください。")

    _extract_and_resolve(monkeypatch, "架空語xyz｜専門用語", resolve)
    w = _work_with_everything()
    pipeline.run_term_check(w)
    assert looked == ["架空語xyz"]
    assert "架空語xyz" in pipeline.checked_terms(w)
    assert db.get_setting(f"work:{w['id']}:term_check_hash", "") != ""

    looked.clear()
    pipeline.run_term_check(w)
    assert looked == []
    pipeline.do_term_check({"id": 0}, w)
    assert looked == []


def test_term_fail_cap_stops_retrying(monkeypatch):
    """#82：通信エラーが上限まで続いた語は確認済み扱いにして、毎回の再検索を止める。"""
    looked = []

    def resolve(work, term):
        looked.append(term)
        raise ConnectionError("offline")

    _extract_and_resolve(monkeypatch, "回線用語｜専門用語", resolve)
    w = _work_with_everything()
    for i in range(pipeline.TERM_FAIL_MAX):
        pipeline.run_term_check(w, force=True)
        if i + 1 < pipeline.TERM_FAIL_MAX:
            assert "回線用語" not in pipeline.checked_terms(w)
            assert db.get_setting(f"work:{w['id']}:term_check_hash", "") == ""
    assert looked == ["回線用語"] * pipeline.TERM_FAIL_MAX
    assert "回線用語" in pipeline.checked_terms(w)
    assert db.get_setting(f"work:{w['id']}:term_check_hash", "") != ""

    looked.clear()
    pipeline.run_term_check(w, force=True)
    assert looked == []
