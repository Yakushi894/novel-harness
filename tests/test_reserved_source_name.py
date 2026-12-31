"""#78：アプリが使う名前の素材が、解析結果や資料に上書きされないこと。"""
import os

import pytest
from fastapi.testclient import TestClient

import db
import llm
import main
import pipeline
from conftest import make_work
from test_restore_recovery import _current_db_bytes, _restore, _zip

client = TestClient(main.app)


def _sources(w):
    return [(os.path.basename(a["path"]), pipeline.read_text(a["path"])) for a in db.q(
        "SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id", (w["id"],))]


@pytest.mark.parametrize("name", ["analysis.txt", "Analysis.TXT", "glossary_x.txt", "character_レイ.txt"])
def test_reserved_names_are_prefixed(name):
    assert pipeline.safe_source_name(name) == "source_" + name


@pytest.mark.parametrize("name", ["my_analysis.txt", "analysis.md", "character.txt", "原稿.txt"])
def test_other_names_are_unchanged(name):
    assert pipeline.safe_source_name(name) == name


def test_reserved_long_name_stays_within_limit():
    name = pipeline.safe_source_name("character_" + "あ" * 300 + ".txt")
    assert len(name.encode("utf-8")) <= pipeline.SOURCE_NAME_MAX_BYTES


def test_uploaded_analysis_txt_survives_analyze():
    w = make_work(1)
    client.post(f"/works/{w['id']}/upload", files={"file": ("analysis.txt", "僕の原稿".encode())},
                follow_redirects=False)
    pipeline.do_analyze({}, w)
    assert _sources(w) == [("source_analysis.txt", "僕の原稿")]
    assert pipeline.latest_artifact(w["id"], None, "analysis")


def test_existing_reserved_source_is_moved_in_place():
    """修正前に登録された素材も、並び順を変えずに守る。"""
    w = make_work(1)
    pipeline.save_artifact(w, None, "source", "analysis.txt", "一つ目")
    pipeline.save_artifact(w, None, "source", "source_analysis.txt", "二つ目")
    pipeline.do_analyze({}, w)
    pipeline.do_analyze({}, w)  # 2回目も変わらない
    assert _sources(w) == [("source2_analysis.txt", "一つ目"), ("source_analysis.txt", "二つ目")]


# --- 登録済みの素材の改名（起動時・復元後） ---

def test_startup_moves_existing_sources_of_all_works(monkeypatch):
    monkeypatch.setattr(pipeline, "start_worker", lambda: None)
    works = [make_work(1), make_work(1)]
    for w in works:
        pipeline.save_artifact(w, None, "source", "character_レイ.txt", "素材")
    main._startup()
    main._startup()  # 冪等
    for w in works:
        assert _sources(w) == [("source_character_レイ.txt", "素材")]
        assert os.listdir(os.path.join(pipeline.work_dir(w["slug"]), "source")) == ["source_character_レイ.txt"]


def test_restore_moves_existing_sources():
    w = make_work(1)
    path = pipeline.save_artifact(w, None, "source", "analysis.txt", "素材")
    data = _zip([("harness.db", _current_db_bytes()),
                 (f"works/{w['slug']}/source/analysis.txt", "素材".encode())])
    os.remove(path)  # 素材はバックアップの中にだけある
    assert _restore(data).status_code == 200
    assert _sources(w) == [("source_analysis.txt", "素材")]


def test_character_search_without_analysis_keeps_source(monkeypatch):
    w = make_work(1)
    db.run("UPDATE works SET fanfic=1 WHERE id=?", (w["id"],))
    w = db.one("SELECT * FROM works WHERE id=?", (w["id"],))
    pipeline.save_artifact(w, None, "source", "character_レイ.txt", "素材")
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.search, "gather_character_material", lambda *a: "資料")
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "キャラクター資料")
    db.set_setting("web_search_enabled", "1")
    try:
        pipeline.do_search_term({"payload": '{"mode":"character","term":"レイ","origin":"作品"}'}, w)
    finally:
        db.set_setting("web_search_enabled", "0")
    assert _sources(w) == [("source_character_レイ.txt", "素材")]
    assert pipeline.latest_artifact(w["id"], None, "character")


def test_failed_move_keeps_source_and_does_not_stop_others(monkeypatch):
    bad, good = make_work(1), make_work(1)
    for w in (bad, good):
        pipeline.save_artifact(w, None, "source", "analysis.txt", "素材")
    bad_id = pipeline.latest_artifact(bad["id"], None, "source")["id"]
    real = db.run

    def run(sql, args=()):
        if sql.startswith("UPDATE artifacts SET path") and args[1] == bad_id:
            raise RuntimeError("DB の失敗")
        return real(sql, args)

    with monkeypatch.context() as m:
        m.setattr(db, "run", run)
        pipeline.migrate_reserved_sources()
    # 失敗した作品は元のまま（複製も残らない）、ほかの作品は改名される
    assert _sources(bad) == [("analysis.txt", "素材")]
    assert os.listdir(os.path.join(pipeline.work_dir(bad["slug"]), "source")) == ["analysis.txt"]
    assert _sources(good) == [("source_analysis.txt", "素材")]
    pipeline.migrate_reserved_sources()  # 次の機会に改名される
    assert _sources(bad) == [("source_analysis.txt", "素材")]


def test_new_name_avoids_row_without_file():
    w = make_work(1)
    pipeline.save_artifact(w, None, "source", "analysis.txt", "素材")
    os.remove(pipeline.save_artifact(w, None, "source", "source_analysis.txt", "消えたファイル"))
    pipeline.migrate_reserved_sources()
    names = [os.path.basename(a["path"]) for a in db.q(
        "SELECT path FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id", (w["id"],))]
    assert names == ["source2_analysis.txt", "source_analysis.txt"]
