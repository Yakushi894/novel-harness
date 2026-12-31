"""不正な工程・モードの 400 を日本語で返す（#118）。"""
from fastapi.testclient import TestClient

import main
from conftest import make_work


def test_bad_kind_and_mode_are_japanese():
    w = make_work()
    c = TestClient(main.app)
    r = c.post(f"/works/{w['id']}/jobs", data={"kind": "no_such_kind"})
    assert r.status_code == 400
    assert r.text == "不正な工程です"
    r = c.post(f"/works/{w['id']}/range", data={"range_mode": "no_such_mode"})
    assert r.status_code == 400
    assert r.text == "不正なモードです"
