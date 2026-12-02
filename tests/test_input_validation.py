"""異常な入力で 500 にしない（#25）。

素材ファイル名（`..`・`.`・長すぎる名前）と、章数・章番号・範囲の上限を確かめる。
TestClient は with なし（ワーカーを起動しない）。
"""
import db
import main
import pipeline
import pytest
from conftest import make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)
TXT = "本文のテストです。".encode("utf-8")


def test_safe_source_name():
    assert pipeline.safe_source_name("原稿.txt") == "原稿.txt"
    assert pipeline.safe_source_name(None) == "source.txt"
    assert pipeline.safe_source_name(".env") == "_env"
    assert "/" not in pipeline.safe_source_name("../../x.txt")
    for bad in ("..", ".", "..."):
        with pytest.raises(ValueError):
            pipeline.safe_source_name(bad)
    # 記号だけの名前は修正前どおり保存できる（拒否はドットだけの名前に限る）
    assert pipeline.safe_source_name("★★") == "_"
    assert pipeline.safe_source_name("★★.txt") == "_.txt"
    long_jp = pipeline.safe_source_name("あ" * 300 + ".txt")
    assert len(long_jp.encode("utf-8")) <= pipeline.SOURCE_NAME_MAX_BYTES
    assert long_jp.endswith(".txt")


@pytest.mark.parametrize("name", ["..", ".", "あ" * 300 + ".txt", "a" * 400])
def test_upload_odd_filenames_do_not_500(name):
    w = make_work()
    r = client.post(f"/works/{w['id']}/upload", files={"file": (name, TXT)},
                    follow_redirects=False)
    assert r.status_code in (303, 400)


def test_add_chapter_huge_number():
    w = make_work()
    r = client.post(f"/works/{w['id']}/add_chapter", data={"number": "1" + "0" * 25},
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.one("SELECT COUNT(*) AS c FROM chapters WHERE work_id=?", (w["id"],))["c"] == 0


@pytest.mark.parametrize("n", ["0", "-5", str(pipeline.MAX_CHAPTERS + 1)])
def test_create_work_rejects_bad_chapter_count(n):
    before = db.one("SELECT COUNT(*) AS c FROM works")["c"]
    r = client.post("/works", data={"title": "範囲外", "num_chapters": n},
                    follow_redirects=False)
    assert r.status_code == 400
    assert db.one("SELECT COUNT(*) AS c FROM works")["c"] == before


def test_work_meta_rejects_bad_chapter_count():
    w = make_work(num_chapters=3)
    r = client.post(f"/works/{w['id']}/meta", data={"num_chapters": "100000000"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.one("SELECT num_chapters FROM works WHERE id=?", (w["id"],))["num_chapters"] == 3


def test_range_rejects_huge_values():
    w = make_work()
    r = client.post(f"/works/{w['id']}/range",
                    data={"range_mode": "first", "x": "100000000"}, follow_redirects=False)
    assert r.status_code == 303
    assert not db.q("SELECT id FROM jobs WHERE work_id=? AND kind='range_generate'", (w["id"],))
