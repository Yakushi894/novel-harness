"""素材 TXT の文字コード判定とサイズ上限のテスト（Issue #10）。

TestClient は `with` なしで使う（ワーカーを起動しない）。
"""
import db
import main
import pipeline
import pytest
from conftest import make_work
from fastapi.testclient import TestClient

JP = "これは日本語のテキストです。"


def _client():
    return TestClient(main.app)


def _source_text(work_id):
    a = pipeline.latest_artifact(work_id, None, "source")
    return pipeline.read_text(a["path"]) if a else None


def test_decode_upload_variants():
    assert pipeline.decode_upload(JP.encode("utf-8")) == (JP, "utf-8")
    bom = b"\xef\xbb\xbf" + JP.encode("utf-8")
    text, enc = pipeline.decode_upload(bom)
    assert (text, enc) == (JP, "utf-8")  # BOM は残らない
    assert pipeline.decode_upload(JP.encode("cp932")) == (JP, "cp932")
    with pytest.raises(ValueError):
        pipeline.decode_upload(b"\x82")  # cp932 のリードバイト単体は両方で失敗


def test_create_work_with_cp932_source():
    c = _client()
    r = c.post("/works", data={"title": "CP932作品"},
               files={"source_file": ("genko.txt", JP.encode("cp932"))},
               follow_redirects=False)
    assert r.status_code == 303
    wid = int(r.headers["location"].rsplit("/", 1)[1])
    assert _source_text(wid) == JP
    notices = db.q("SELECT * FROM notices WHERE work_id=?", (wid,))
    assert any("Shift_JIS" in n["body"] for n in notices)


def test_upload_bom_and_cp932_notice():
    w = make_work()
    c = _client()
    r = c.post(f"/works/{w['id']}/upload",
               files={"file": ("a.txt", b"\xef\xbb\xbf" + JP.encode("utf-8"))},
               follow_redirects=False)
    assert r.status_code == 303
    assert _source_text(w["id"]) == JP
    r = c.post(f"/works/{w['id']}/upload",
               files={"file": ("b.txt", JP.encode("cp932"))},
               follow_redirects=False)
    assert r.status_code == 303
    assert _source_text(w["id"]) == JP
    notices = db.q("SELECT * FROM notices WHERE work_id=?", (w["id"],))
    assert any("Shift_JIS" in n["body"] for n in notices)


def test_upload_undecodable_rejected():
    w = make_work()
    r = _client().post(f"/works/{w['id']}/upload",
                       files={"file": ("x.txt", b"\x82\x20")},
                       follow_redirects=False)
    assert r.status_code == 400
    assert _source_text(w["id"]) is None  # 文字化けしたまま取り込まない


def test_upload_oversize_rejected(monkeypatch):
    monkeypatch.setattr(pipeline, "UPLOAD_MAX_BYTES", 10)
    w = make_work()
    r = _client().post(f"/works/{w['id']}/upload",
                       files={"file": ("big.txt", b"a" * 20)},
                       follow_redirects=False)
    assert r.status_code == 400
    assert _source_text(w["id"]) is None


def test_single_act_with_cp932_file():
    w = make_work()
    r = _client().post(f"/works/{w['id']}/single_act", data={"notes": ""},
                       files={"file": ("s.txt", JP.encode("cp932"))},
                       follow_redirects=False)
    assert r.status_code == 303
    assert _source_text(w["id"]) == JP


def test_upload_empty_file_rejected():
    w = make_work()
    r = _client().post(f"/works/{w['id']}/upload",
                       files={"file": ("empty.txt", b"")},
                       follow_redirects=False)
    assert r.status_code == 400
    assert _source_text(w["id"]) is None
