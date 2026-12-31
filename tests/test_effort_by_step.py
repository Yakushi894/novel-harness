"""工程別の思考の強さ（reasoning_effort、#97 H）。"""
import json
import pathlib
import re

import db
import llm
import main
import providers
import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _restore_settings():
    before = db.q("SELECT key, value FROM settings")
    yield
    db.run("DELETE FROM settings")
    for r in before:
        db.run("INSERT INTO settings(key, value) VALUES(?,?)", (r["key"], r["value"]))


@pytest.fixture
def sent(monkeypatch):
    """ローカルへ送る本文を記録する。"""
    calls = []

    def fake(payload, model, max_tokens, timeout_s, progress=None, phase=None):
        calls.append(payload)
        return {"model": "m", "choices": [{"message": {"content": "本文", "reasoning_content": ""}}]}

    monkeypatch.setattr(llm, "MOCK", False)
    monkeypatch.setattr(llm, "base_url", lambda: "http://stub")
    monkeypatch.setattr(providers, "active_provider_id", lambda: "local")
    monkeypatch.setattr(providers, "external_active", lambda: False)
    monkeypatch.setitem(llm._TRANSPORTS, "local", fake)
    return calls


@pytest.mark.parametrize("phase,step", [
    ("第3章 状態（状態チェーン）を更新中", "state"),
    ("第3章 終了状態を作成中", "state"),
    ("第3章 要約を作成中", "state"),
    ("第3章 本文を生成中", "body"),
    ("第3章 本文を書き足し中", "body"),
    ("第3章 2次修正中", "revise"),
    ("第3章 生成指示書を作成中", "design"),
    ("文書を解析中", "design"),
    ("初期状態（状態チェーン）を抽出中", "design"),
    ("最終チェック中", "design"),
    ("章概要を作成中（再試行1）", "outline"),
    ("第3章 修正概要を作成中", "outline"),
    ("第3章 展開計画を作り直し中", "outline"),
    ("用語の意味を検索中", "term"),
    (None, None),
])
def test_step_from_phase(phase, step):
    assert llm.effort_step(phase) == step


def test_every_phase_label_in_pipeline_has_a_step():
    """工程のラベルが増えたり変わったりしたとき、設定が黙って効かなくなるのを防ぐ。"""
    src = (pathlib.Path(llm.__file__).parent / "pipeline.py").read_text(encoding="utf-8")
    labels = re.findall(r'phase=f?"([^"]+)"', src)
    # _make_rev_outline のように、位置引数で渡すラベルも拾う
    labels += re.findall(r'f?"(第\{ch\[\'number\'\]\}章 [^"]*中)"', src)
    assert len(labels) >= 15
    assert any("修正概要" in x for x in labels)
    assert [x for x in labels if llm.effort_step(x) is None] == []


def test_default_sends_nothing(sent):
    llm.chat("auto", "s", "u", phase="第1章 2次修正中")
    assert "reasoning_effort" not in sent[0]


def test_only_the_configured_step_is_changed(sent, tmp_path, monkeypatch):
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("LLM_CALL_LOG", str(log))
    db.set_setting("reasoning_effort_state", "medium")
    llm.chat("auto", "s", "u", phase="第1章 要約を作成中")
    llm.chat("auto", "s", "u", phase="第1章 本文を生成中")
    assert sent[0]["reasoning_effort"] == "medium"
    assert "reasoning_effort" not in sent[1]
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert [r["reasoning_effort"] for r in rows] == ["medium", None]


def test_unknown_stored_value_is_not_sent(sent):
    db.set_setting("reasoning_effort_revise", "ultra")
    llm.chat("auto", "s", "u", phase="第1章 2次修正中")
    assert "reasoning_effort" not in sent[0]


def test_external_payload_never_has_effort():
    db.set_setting("reasoning_effort_body", "low")
    p = llm.build_payload_external("zai", "glm-4.7-flash", "s", "u", 100, 0.7)
    assert "reasoning_effort" not in p


def test_settings_form_saves_and_shows():
    c = TestClient(main.app)
    c.post("/settings", data={"reasoning_effort_state": "medium"}, follow_redirects=False)
    assert db.get_setting("reasoning_effort_state") == "medium"
    html = c.get("/settings").text
    assert "<option value='medium' selected>" in html
    # 欄の無い送信・選択肢に無い値では変えない
    c.post("/settings", data={}, follow_redirects=False)
    assert db.get_setting("reasoning_effort_state") == "medium"
    c.post("/settings", data={"reasoning_effort_state": "ultra"}, follow_redirects=False)
    assert db.get_setting("reasoning_effort_state") == "medium"
    # 「サーバー任せ」に戻せる
    c.post("/settings", data={"reasoning_effort_state": "default"}, follow_redirects=False)
    assert db.get_setting("reasoning_effort_state") == ""
