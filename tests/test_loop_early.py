"""思考のループを早めに検出する設定 loop_early（#97 段階2）。既定 OFF では従来どおり。"""
import pytest

import db
import llm


@pytest.fixture(autouse=True)
def _restore_settings():
    before = db.q("SELECT key, value FROM settings")
    yield
    db.run("DELETE FROM settings")
    for r in before:
        db.run("INSERT INTO settings(key, value) VALUES(?,?)", (r["key"], r["value"]))


SENT = "彼は扉の前で立ち止まり、深く息を吸ってから、静かにノブへ手を伸ばした。"
NORMAL = "".join(
    f"場面{i}では、登場人物{i}が港の市場を歩きながら、昨日の出来事{i}を思い返していた。"
    for i in range(30)
)


def test_default_off_keeps_current_thresholds():
    four = "前置きの文章です。" * 20 + SENT * 4
    assert llm.detect_loop(four) is None
    assert llm.detect_loop(SENT * 20) is not None
    with pytest.raises(llm.LoopDetectedError):
        llm._check_loops("", SENT * 20)
    llm._check_loops("", four)  # 既定では思考の4回連続では止めない


def test_early_detects_thinking_sooner():
    db.set_setting("loop_early", "1")
    four = "前置きの文章です。" * 20 + SENT * 4
    with pytest.raises(llm.LoopDetectedError) as e:
        llm._check_loops("", four)
    assert e.value.where == "thinking"


def test_early_does_not_change_body_detection():
    db.set_setting("loop_early", "1")
    four = "前置きの文章です。" * 20 + SENT * 4
    llm._check_loops(four, "")  # 本文は従来の条件のまま


def test_early_keeps_normal_text():
    assert llm.detect_loop(NORMAL, early=True) is None
    props = NORMAL + "\n" + "\n".join(["- 所持品: 特記なし"] * 10)
    assert llm.detect_loop(props, early=True) is None


def test_early_periodic_shorter_span():
    unit = "同じ考えを何度も繰り返している。"
    text = "導入の文章。" * 10 + unit * 40
    # 末尾 400〜800 字の周期一致は early のときだけ拾う
    assert llm.detect_loop(text, early=True) is not None


def test_settings_checkbox_saves_loop_early():
    from fastapi.testclient import TestClient
    import main
    c = TestClient(main.app)
    c.post("/settings", data={"loop_detect": "1", "loop_early": "1"}, follow_redirects=False)
    assert db.get_setting("loop_early") == "1"
    c.post("/settings", data={"loop_detect": "1"}, follow_redirects=False)
    assert db.get_setting("loop_early") == "0"
