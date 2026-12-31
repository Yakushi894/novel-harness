"""#79：章の題名・概要を保存しても、完成済みの章状態を outlined に戻さない。"""
import db
import main
import pipeline
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient

NOTICE = "本文に反映するには本文の再生成を実行してください"


def _client():
    return TestClient(main.app)


def _chapter(ch_id):
    return db.one("SELECT * FROM chapters WHERE id=?", (ch_id,))


def _notices(work_id):
    return [r["body"] for r in db.q(
        "SELECT body FROM notices WHERE work_id=? ORDER BY id", (work_id,))]


def _save(ch, title, outline):
    r = _client().post(f"/chapters/{ch['id']}",
                       data={"title": title, "outline": outline},
                       follow_redirects=False)
    assert r.status_code == 303
    return r


def test_title_only_keeps_generated():
    w = make_work(num_chapters=1)
    ch = make_chapter(w, 1, title="旧題", outline="港へ向かう。", status="generated")
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文")
    _save(ch, "新題", "港へ向かう。")
    got = _chapter(ch["id"])
    assert got["title"] == "新題"
    assert got["outline"] == "港へ向かう。"
    assert got["status"] == "generated"
    assert not any(NOTICE in n for n in _notices(w["id"]))


def test_title_only_keeps_final():
    w = make_work(num_chapters=1)
    db.run("UPDATE works SET stage=? WHERE id=?", ("done", w["id"]))
    ch = make_chapter(w, 1, title="旧題", outline="港へ向かう。", status="final")
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "下書き")
    pipeline.save_artifact(w, ch, "final", "ch001.txt", "完成本文")
    _save(ch, "新題", "港へ向かう。")
    got = _chapter(ch["id"])
    assert got["title"] == "新題"
    assert got["status"] == "final"
    assert db.one("SELECT stage FROM works WHERE id=?", (w["id"],))["stage"] == "done"
    assert pipeline.read_text(
        pipeline.latest_artifact(w["id"], ch["id"], "final")["path"]) == "完成本文"


def test_outline_change_on_final_keeps_status_and_notices():
    w = make_work(num_chapters=1)
    ch = make_chapter(w, 1, title="題", outline="旧概要", status="final")
    pipeline.save_artifact(w, ch, "final", "ch001.txt", "完成本文")
    _save(ch, "題", "新しい概要")
    got = _chapter(ch["id"])
    assert got["outline"] == "新しい概要"
    assert got["status"] == "final"
    notices = _notices(w["id"])
    assert any(NOTICE in n and "第1章" in n for n in notices)
    assert pipeline.read_text(
        pipeline.latest_artifact(w["id"], ch["id"], "final")["path"]) == "完成本文"


def test_outline_change_on_generated_keeps_status_and_notices():
    w = make_work(num_chapters=1)
    ch = make_chapter(w, 1, title="題", outline="旧概要", status="generated")
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文")
    _save(ch, "新題", "新しい概要")
    got = _chapter(ch["id"])
    assert got["title"] == "新題"
    assert got["outline"] == "新しい概要"
    assert got["status"] == "generated"
    assert any(NOTICE in n for n in _notices(w["id"]))


def test_outline_change_without_body_sets_outlined():
    w = make_work(num_chapters=1)
    ch = make_chapter(w, 1, title="題", outline="旧概要", status="outlined")
    _save(ch, "題", "新しい概要")
    got = _chapter(ch["id"])
    assert got["outline"] == "新しい概要"
    assert got["status"] == "outlined"
    assert db.one("SELECT stage FROM works WHERE id=?", (w["id"],))["stage"] == "outline_review"
    assert not any(NOTICE in n for n in _notices(w["id"]))


def test_title_only_crlf_outline_is_not_treated_as_change():
    w = make_work(num_chapters=1)
    outline = "港へ向かう。\n灯台を見る。"
    ch = make_chapter(w, 1, title="旧題", outline=outline, status="generated")
    pipeline.save_artifact(w, ch, "draft", "ch001.txt", "本文")
    _save(ch, "新題", outline.replace("\n", "\r\n"))
    got = _chapter(ch["id"])
    assert got["title"] == "新題"
    assert got["outline"] == outline
    assert got["status"] == "generated"
    assert not any(NOTICE in n for n in _notices(w["id"]))


def test_save_during_generating_keeps_status():
    w = make_work(num_chapters=1)
    ch = make_chapter(w, 1, title="題", outline="概要", status="generating")
    _save(ch, "新題", "概要")
    got = _chapter(ch["id"])
    assert got["title"] == "新題"
    assert got["status"] == "generating"
    _save(ch, "新題", "書き換えた概要")
    got = _chapter(ch["id"])
    assert got["outline"] == "書き換えた概要"
    assert got["status"] == "generating"
    assert any(NOTICE in n for n in _notices(w["id"]))
