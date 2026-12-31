"""工程ごとの reasoning_effort（#97 H）。既定は指定なしで、従来どおり送らない。"""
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


def test_default_does_not_send_effort():
    for phase in (None, "第1章 本文を生成中", "第1章 2次修正中", "章概要を作成中"):
        p = llm.build_payload("m", "s", "u", 100, 0.8, phase=phase)
        assert "reasoning_effort" not in p


def test_step_mapping():
    cases = {
        "章概要を作成中": "outline",
        "不足した章概要を補完中": "outline",
        "第2章 展開計画を作成中（再試行1）": "plan",
        "第1章 生成指示書を作成中": "design",
        "第3章 本文を生成中": "body",
        "第3章 本文を書き足し中": "body",
        "第1章 状態を更新中": "state",
        "第1章 状態（状態チェーン）を更新中": "state",
        "第2章 要約を作成中": "summary",
        "第1章 2次修正中": "revise",
        "文書を解析中": "analysis",
        "初期状態（状態チェーン）を抽出中": "analysis",
        "用語をチェック中": None,
        None: None,
    }
    for phase, step in cases.items():
        assert llm.reasoning_effort_step(phase) == step, phase


def test_configured_step_sends_effort_only_for_that_step():
    db.set_setting("reasoning_effort_body", "low")
    p = llm.build_payload("m", "s", "u", 100, 0.8, phase="第1章 本文を生成中")
    assert p["reasoning_effort"] == "low"
    p2 = llm.build_payload("m", "s", "u", 100, 0.8, phase="第1章 状態を更新中")
    assert "reasoning_effort" not in p2


def test_invalid_value_is_not_sent():
    db.set_setting("reasoning_effort_summary", "max")
    p = llm.build_payload("m", "s", "u", 100, 0.8, phase="第1章 要約を作成中")
    assert "reasoning_effort" not in p


def test_settings_form_saves_effort():
    from fastapi.testclient import TestClient
    import main
    c = TestClient(main.app)
    c.post("/settings", data={"reasoning_effort_body": "medium", "reasoning_effort_revise": "high"},
           follow_redirects=False)
    assert db.get_setting("reasoning_effort_body") == "medium"
    assert db.get_setting("reasoning_effort_revise") == "high"
    # 欄の無い送信では変えない
    c.post("/settings", data={}, follow_redirects=False)
    assert db.get_setting("reasoning_effort_body") == "medium"
    c.post("/settings", data={"reasoning_effort_body": "", "reasoning_effort_revise": "bogus"},
           follow_redirects=False)
    assert db.get_setting("reasoning_effort_body") == ""
    assert db.get_setting("reasoning_effort_revise") == ""
