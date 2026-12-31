"""存在しない作品への工程実行・用語検索・設定変更が、書き込まずに 404 を返すこと。"""
import pytest

import db
import main
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient


def _client():
    return TestClient(main.app)


def _jobs(work_id):
    return db.q("SELECT * FROM jobs WHERE work_id=?", (work_id,))


def test_job_for_missing_work_is_404_and_not_enqueued():
    r = _client().post("/works/99999/jobs", data={"kind": "outline"}, follow_redirects=False)
    assert r.status_code == 404
    assert _jobs(99999) == []


def test_search_for_missing_work_is_404_and_not_enqueued():
    r = _client().post("/works/99998/search", data={"term": "x"}, follow_redirects=False)
    assert r.status_code == 404
    assert _jobs(99998) == []


def test_job_for_existing_work_still_enqueued():
    w = make_work()
    r = _client().post("/works/%d/jobs" % w["id"], data={"kind": "outline"}, follow_redirects=False)
    assert r.status_code == 303
    assert len(_jobs(w["id"])) == 1


@pytest.mark.parametrize("route,data", [
    ("jobs", {"kind": "outline"}),
    ("jobs", {"kind": "analyze"}),
    ("search", {"term": "x"}),
    ("meta", {"request": "変更"}),
    ("meta", {"num_chapters": "0"}),
    ("meta", {"mode": "single"}),
    ("fanfic", {"fanfic": "1"}),
    ("websearch", {"web_search": "1"}),
    ("erotic_level", {"level": "2"}),
    ("plan_cascade", {"chapter_id": "1"}),
])
def test_deleted_work_writes_are_404(route, data):
    w = make_work()
    ch = make_chapter(w, 1)
    c = _client()
    r = c.post(f"/works/{w['id']}/delete", follow_redirects=False)
    assert r.status_code == 303
    data = dict(data)
    if route == "plan_cascade":
        data["chapter_id"] = str(ch["id"])
    before_works = db.q("SELECT * FROM works ORDER BY id")
    before_jobs = db.q("SELECT * FROM jobs ORDER BY id")
    r = c.post(f"/works/{w['id']}/{route}", data=data, follow_redirects=False)
    assert r.status_code == 404
    assert db.q("SELECT * FROM works ORDER BY id") == before_works
    assert db.q("SELECT * FROM jobs ORDER BY id") == before_jobs


@pytest.mark.parametrize("route,data,column,expected", [
    ("meta", {"request": "変更"}, "request", "変更"),
    ("fanfic", {"fanfic": "1"}, "fanfic", 1),
    ("websearch", {"web_search": "0"}, "web_search", 0),
    ("erotic_level", {"level": "2"}, "erotic_level", 2),
])
def test_existing_work_settings_still_saved(route, data, column, expected):
    w = make_work()
    r = _client().post(f"/works/{w['id']}/{route}", data=data, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/works/{w['id']}"
    assert db.one("SELECT * FROM works WHERE id=?", (w["id"],))[column] == expected


def test_existing_work_search_and_plan_cascade_still_enqueued():
    w = make_work()
    ch = make_chapter(w, 1)
    c = _client()
    r = c.post(f"/works/{w['id']}/search", data={"term": "x"}, follow_redirects=False)
    assert r.status_code == 303
    r = c.post(f"/works/{w['id']}/plan_cascade", data={"chapter_id": ch["id"]}, follow_redirects=False)
    assert r.status_code == 303
    assert [j["kind"] for j in _jobs(w["id"])] == ["search_term", "expand_plans"]
