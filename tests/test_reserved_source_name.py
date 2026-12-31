"""予約名の素材が解析結果などで上書きされないこと（#78）。

素材と解析結果・用語メモ・キャラクター資料は同じ source/ に保存され、
save_artifact は同じパスの古い行を消す。アップロード時に予約名を避ける。
LLM は MOCK_LLM=1（conftest）の疑似応答を使う。
"""
import os

import db
import main
import pipeline
from conftest import make_work
from fastapi.testclient import TestClient

SOURCE_TEXT = "素材の本文です。解析しても残る必要があります。"
client = TestClient(main.app)


def _upload(work, filename, text=SOURCE_TEXT):
    r = client.post(
        f"/works/{work['id']}/upload",
        files={"file": (filename, text.encode("utf-8"))},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return r


def _source_rows(work_id):
    return db.q(
        "SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id",
        (work_id,),
    )


def test_safe_source_name_avoids_reserved_app_names():
    assert pipeline.safe_source_name("analysis.txt") == "upload_analysis.txt"
    assert pipeline.safe_source_name("character_x.txt") == "upload_character_x.txt"
    assert pipeline.safe_source_name("glossary_foo.txt") == "upload_glossary_foo.txt"
    # 大文字小文字を区別しないファイルシステムでも予約名と衝突しない
    assert pipeline.safe_source_name("Analysis.txt") == "upload_Analysis.txt"
    assert pipeline.safe_source_name("Glossary_x.txt") == "upload_Glossary_x.txt"
    assert pipeline.safe_source_name("Character_x.txt") == "upload_Character_x.txt"
    # 予約名でない素材はそのまま
    assert pipeline.safe_source_name("原稿.txt") == "原稿.txt"
    assert pipeline.safe_source_name("analysis_notes.txt") == "analysis_notes.txt"


def test_reserved_name_clip_keeps_upload_prefix():
    long_name = "glossary_" + ("あ" * 300) + ".txt"
    saved = pipeline.safe_source_name(long_name)
    assert saved.startswith(pipeline.RESERVED_SOURCE_UPLOAD_PREFIX)
    assert not pipeline.is_reserved_source_name(saved)
    assert len(saved.encode("utf-8")) <= pipeline.SOURCE_NAME_MAX_BYTES
    assert saved.endswith(".txt")


def test_upload_analysis_txt_survives_analyze():
    w = make_work()
    _upload(w, "analysis.txt")
    sources = _source_rows(w["id"])
    assert len(sources) == 1
    saved_name = os.path.basename(sources[0]["path"])
    assert saved_name == "upload_analysis.txt"
    assert pipeline.read_text(sources[0]["path"]) == SOURCE_TEXT

    pipeline.do_analyze({}, w)

    sources = _source_rows(w["id"])
    assert len(sources) == 1
    assert os.path.basename(sources[0]["path"]) == "upload_analysis.txt"
    assert pipeline.read_text(sources[0]["path"]) == SOURCE_TEXT
    analysis = pipeline.latest_artifact(w["id"], None, "analysis")
    assert analysis is not None
    assert os.path.basename(analysis["path"]) == pipeline.ANALYSIS_SOURCE_NAME
    assert pipeline.read_text(analysis["path"]) != SOURCE_TEXT
    assert os.path.isfile(sources[0]["path"])
    assert os.path.isfile(analysis["path"])

    page = client.get(f"/works/{w['id']}")
    assert page.status_code == 200
    assert "upload_analysis.txt" in page.text
    art = client.get(f"/artifacts/{sources[0]['id']}")
    assert art.status_code == 200
    assert SOURCE_TEXT in art.text


def test_upload_character_name_is_renamed():
    w = make_work()
    _upload(w, "character_x.txt")
    sources = _source_rows(w["id"])
    assert len(sources) == 1
    assert os.path.basename(sources[0]["path"]) == "upload_character_x.txt"
    assert pipeline.read_text(sources[0]["path"]) == SOURCE_TEXT


def test_upload_glossary_name_is_renamed():
    w = make_work()
    _upload(w, "glossary_foo.txt")
    sources = _source_rows(w["id"])
    assert len(sources) == 1
    assert os.path.basename(sources[0]["path"]) == "upload_glossary_foo.txt"
    assert pipeline.read_text(sources[0]["path"]) == SOURCE_TEXT


def test_upload_analysis_txt_mixed_case_survives_analyze():
    w = make_work()
    _upload(w, "Analysis.txt")
    sources = _source_rows(w["id"])
    assert len(sources) == 1
    assert os.path.basename(sources[0]["path"]) == "upload_Analysis.txt"
    assert pipeline.read_text(sources[0]["path"]) == SOURCE_TEXT

    pipeline.do_analyze({}, w)

    sources = _source_rows(w["id"])
    assert len(sources) == 1
    assert os.path.basename(sources[0]["path"]) == "upload_Analysis.txt"
    assert pipeline.read_text(sources[0]["path"]) == SOURCE_TEXT
    analysis = pipeline.latest_artifact(w["id"], None, "analysis")
    assert analysis is not None
    assert os.path.basename(analysis["path"]) == pipeline.ANALYSIS_SOURCE_NAME
    assert pipeline.read_text(analysis["path"]) != SOURCE_TEXT
