"""#81：最終チェックは、最後に更新した章ではなく最終章の終了状態を使う。"""
import pipeline
from conftest import make_chapter, make_work

CH1_STATE = "【途中章の人物】第1章の終了状態"
CH2_STATE = "【最終章の人物】第2章の終了状態"
CH1_STATE_UPDATED = "【途中章の人物】第1章を再生成したあとの終了状態"


def test_final_check_uses_last_chapter_state_after_earlier_regen(monkeypatch):
    w = make_work(num_chapters=2)
    ch1 = make_chapter(w, 1, title="一")
    ch2 = make_chapter(w, 2, title="二")
    pipeline.save_artifact(w, ch1, "draft", "ch001.txt", "第1章の本文。")
    pipeline.save_artifact(w, ch2, "draft", "ch002.txt", "第2章の本文。")
    pipeline.save_artifact(w, ch1, "state", "ch001_state.txt", CH1_STATE)
    pipeline.save_artifact(w, ch2, "state", "ch002_state.txt", CH2_STATE)
    # 第1章を後から更新すると、state 成果物の id は第1章の方が新しくなる
    pipeline.save_artifact(w, ch1, "state", "ch001_state.txt", CH1_STATE_UPDATED)

    captured = {}

    def fake_chat(model, system, user, **kw):
        captured["user"] = user
        return "問題なし"

    monkeypatch.setattr(pipeline.llm, "chat", fake_chat)
    monkeypatch.setattr(pipeline, "notify", lambda *a, **k: None)

    pipeline.do_final_check({"id": 0, "payload": "{}"}, w)

    assert "【最終章の終了状態】" in captured["user"]
    assert CH2_STATE in captured["user"]
    assert CH1_STATE_UPDATED not in captured["user"]
    assert CH1_STATE not in captured["user"]
