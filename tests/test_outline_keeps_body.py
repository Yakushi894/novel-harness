"""#80：各章概要の再生成で、既存の本文が作品から外れないこと。"""
import os

import pytest
from fastapi.testclient import TestClient

import db
import llm
import main
import pipeline
from conftest import make_chapter, make_work

client = TestClient(main.app)


@pytest.fixture(autouse=True)
def _outline(monkeypatch):
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "第1章 新題\n新しい概要1\n\n第2章 新題2\n新しい概要2")


def _chapter(w, n):
    return db.one("SELECT * FROM chapters WHERE work_id=? AND number=?", (w["id"], n))


def _backups(w):
    return db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='backup' ORDER BY id", (w["id"],))


def _written(w, n):
    c = make_chapter(w, n, status="final")
    for kind in ("draft", "final"):
        pipeline.save_artifact(w, c, kind, f"ch{n:03d}.txt", f"{kind}{n}")
    pipeline.save_artifact(w, c, "state", f"ch{n:03d}_state.txt", "古い状態")
    pipeline.save_artifact(w, c, "plan", f"ch{n:03d}_plan.txt", "古い計画")
    pipeline.bump_body_version(c["id"], "final")
    return c


def test_body_moves_to_backup_and_can_be_restored():
    w = make_work(2)
    c = _written(w, 1)
    final_path = pipeline.latest_artifact(w["id"], c["id"], "final")["path"]
    pipeline.do_outline({}, w)
    now = _chapter(w, 1)
    assert (now["id"], now["title"], now["status"]) == (c["id"], "新題", "outlined")
    assert [pipeline.read_text(a["path"]) for a in _backups(w)] == ["draft1", "final1"]
    # 古い本文・計画・状態は新しい概要の生成に混ざらない
    kinds = {a["kind"] for a in db.q("SELECT kind FROM artifacts WHERE chapter_id=?", (c["id"],))}
    assert kinds == {"backup"}
    assert not os.path.exists(final_path)
    assert db.get_setting(f"body_ver:{c['id']}", "") == ""
    assert db.one("SELECT id FROM notices WHERE work_id=? AND body LIKE '%前版%'", (w["id"],))
    # 前版から戻せる
    client.post(f"/artifacts/{_backups(w)[1]['id']}/restore", follow_redirects=False)
    assert "final1" in client.get(f"/works/{w['id']}/download").text


def test_dropped_chapter_keeps_backup_without_orphans():
    w = make_work(2)
    c3 = _written(w, 3)
    pipeline.do_outline({}, w)
    assert _chapter(w, 3) is None
    assert not db.q("SELECT id FROM artifacts WHERE chapter_id=?", (c3["id"],))
    b = _backups(w)
    assert [pipeline.read_text(a["path"]) for a in b] == ["draft3", "final3"]
    page = client.get(f"/artifacts/{b[1]['id']}").text
    assert "final3" in page and "/restore" not in page  # 戻す先の章が無い


def test_chapter0_is_untouched():
    w = make_work(2)
    c0 = make_chapter(w, 0, status="generated")
    pipeline.save_artifact(w, c0, "final", "ch000.txt", "著者の原稿")
    pipeline.do_outline({}, w)
    assert pipeline.read_text(pipeline.latest_artifact(w["id"], c0["id"], "final")["path"]) == "著者の原稿"
    assert not _backups(w)


def test_failed_outline_keeps_everything(monkeypatch):
    w = make_work(2)
    c = _written(w, 1)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "読めない出力")
    with pytest.raises(RuntimeError):
        pipeline.do_outline({}, w)
    assert pipeline.latest_artifact(w["id"], c["id"], "final")
    assert _chapter(w, 1)["status"] == "final"


def test_confirm_only_when_body_exists():
    w = make_work(2)
    c = make_chapter(w, 1)
    assert "既に本文があります" not in client.get(f"/works/{w['id']}").text
    pipeline.save_artifact(w, c, "draft", "ch001.txt", "本文")
    assert "既に本文があります" in client.get(f"/works/{w['id']}").text
