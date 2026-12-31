"""#78：アプリが使う名前の素材が、解析結果や資料に上書きされないこと。"""
import os

import pytest
from fastapi.testclient import TestClient

import db
import main
import pipeline
from conftest import make_work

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
