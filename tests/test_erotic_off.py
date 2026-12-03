"""#63：描写レベル（R-18）に OFF（キー4）を追加する。

- レベル4の誘導文が、作品の既定・章の上書きの両方から erotic_note／
  sys_note に入ること
- 作品ページ・章ページの選択肢に OFF が出ること（先頭）
- 既存の 0〜3 の挙動が変わらないこと
"""
import db
import main
import pipeline
from conftest import make_chapter, make_work
from fastapi.testclient import TestClient

client = TestClient(main.app)


def _set_work_level(w, level):
    db.run("UPDATE works SET erotic_level=? WHERE id=?", (level, w["id"]))
    return db.one("SELECT * FROM works WHERE id=?", (w["id"],))


def _set_chapter_level(ch, level):
    db.run("UPDATE chapters SET erotic_level=? WHERE id=?", (level, ch["id"]))
    return db.one("SELECT * FROM chapters WHERE id=?", (ch["id"],))


def test_off_is_first_level():
    assert list(pipeline.EROTIC_LEVELS.items())[0] == (4, "OFF")
    assert pipeline.EROTIC_LEVELS[0] == "抑えめ"
    assert pipeline.EROTIC_LEVELS[3] == "最強"


def test_off_note_from_work_default():
    w = _set_work_level(make_work(), 4)
    note = pipeline.erotic_note(w)
    assert "全年齢向け" in note
    assert "一切書かない" in note
    assert "計画段階でも" in note
    assert note in pipeline.sys_note(w)


def test_off_note_from_chapter_override():
    w = _set_work_level(make_work(), 1)
    ch = _set_chapter_level(make_chapter(w, 1), 4)
    assert pipeline.erotic_level(w, ch) == 4
    assert "全年齢向け" in pipeline.erotic_note(w, ch)
    assert "全年齢向け" in pipeline.sys_note(w, ch)


def test_off_note_chapter_inherits_work_default():
    w = _set_work_level(make_work(), 4)
    ch = make_chapter(w, 1)
    assert pipeline.erotic_level(w, ch) == 4
    assert "全年齢向け" in pipeline.erotic_note(w, ch)


def test_existing_levels_unchanged():
    w = _set_work_level(make_work(), 1)
    assert pipeline.erotic_note(w) == ""  # 標準は誘導なし（従来どおり）
    for lv, word in ((0, "抑えめ"), (2, "強め"), (3, "最強")):
        w = _set_work_level(make_work(), lv)
        assert word in pipeline.erotic_note(w)


def test_off_option_on_work_and_chapter_pages():
    w = _set_work_level(make_work(), 4)
    ch = make_chapter(w, 1)
    work_html = client.get(f"/works/{w['id']}").text
    assert "<option value='4' selected>OFF</option>" in work_html
    assert "外部API（Z.ai等）で使う作品は OFF を推奨" in work_html
    ch_html = client.get(f"/chapters/{ch['id']}").text
    assert "<option value='4'>OFF</option>" in ch_html
    assert "描写レベル：OFF" in ch_html


def test_off_level_saved_via_post():
    w = make_work()
    r = client.post(f"/works/{w['id']}/erotic_level", data={"level": "4"},
                    follow_redirects=False)
    assert r.status_code in (200, 303)
    got = db.one("SELECT erotic_level FROM works WHERE id=?", (w["id"],))
    assert int(got["erotic_level"]) == 4


def test_off_level_saved_via_chapter_post():
    w = make_work()
    ch = make_chapter(w, 1)
    r = client.post(f"/chapters/{ch['id']}/erotic_level", data={"level": "4"},
                    follow_redirects=False)
    assert r.status_code in (200, 303)
    got = db.one("SELECT erotic_level FROM chapters WHERE id=?", (ch["id"],))
    assert int(got["erotic_level"]) == 4
