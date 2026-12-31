"""llm.detect_loop の回帰テスト（ルールA・C・Dと項目行の除外）。"""
import pytest

import llm

_NORMAL = "".join(
    f"場面{i}では、登場人物{i}が港の市場を歩きながら、昨日の出来事{i}を思い返していた。"
    for i in range(30)
)


def test_normal_text_no_loop():
    assert llm.detect_loop(_NORMAL) is None


def test_rule_a_repeated_sentence():
    s = "彼は扉の前で立ち止まり、深く息を吸ってから、静かにノブへ手を伸ばした。"
    r = llm.detect_loop(s * 20)
    assert r is not None and r.get("rule") == "A"


def test_rule_d_number_only_lines():
    text = "\n".join(f"記録 {900 + i} 件目" for i in range(8))
    r = llm.detect_loop(text)
    assert r is not None and r.get("rule") == "D"


def test_property_lines_are_excluded():
    text = _NORMAL + "\n" + "\n".join(["- 所持品: 特記なし"] * 10)
    assert llm.detect_loop(text) is None


# 校正の思考：1文ずつ点検して先へ進むが、直し方に迷った文だけ何度も引用する（ループではない）
_QUOTED = "灯は、答えは灯台に上れば分かるかもしれないと思った"
_WORDS = [a + b for a in "港丘坂店棚窓扉塔浜橋" for b in "朝昼夕夜春夏秋冬"]
_PROOFREAD = "".join(
    f"- 「灯は{w}の景色を眺めてから、静かに{w}へ歩いていった。」 助詞は正しいので、{w}の文はこのまま残す。\n"
    for w in _WORDS
) + "".join(f"- 「{_QUOTED}。」 {w}の案：語順を変えるか検討したが、{w}の意味は変わらない。\n"
            for w in _WORDS[:6])


def test_thinking_may_quote_the_same_sentence():
    assert llm.detect_loop(_PROOFREAD, thinking=True) is None
    llm._check_loops("", _PROOFREAD)  # 例外を投げない


def test_thinking_may_repeat_a_short_verdict_for_each_sentence():
    # 1文ずつ点検して進み、会話文のたびに短い判定だけが繰り返される（実測で誤検出した形）
    text = "\n\n".join(f'Maybe "灯は{w}の景色を眺めてから、静かに{w}へ歩いていった。" ok\n\nDialogue ok' for w in _WORDS)
    assert text[-4000:].count("Dialogue ok") >= 15
    assert llm.detect_loop(text, thinking=True) is None


def test_body_rule_c_is_unchanged():
    r = llm.detect_loop(_PROOFREAD)
    assert r is not None and r["unit"] == _QUOTED


def test_thinking_real_loops_are_still_detected():
    # 連続する同じ文（A）
    assert llm.detect_loop("この文は直したほうがよいか、もう一度考える。" * 40, thinking=True) is not None
    # 間に違う短い語が挟まり、A と B をすり抜けて同じ数文を回り続ける（C：占める割合）
    text = "".join(f"やはり語順を変えるべきかもしれない。案{i}。いや、このまま残すほうが安全だろう。"
                   for i in range(120))
    assert llm.detect_loop(text, thinking=True) is not None
    # 数字だけが増えていく行（D）
    assert llm.detect_loop("\n".join(f"記録 {900 + i} 件目" for i in range(8)), thinking=True)["rule"] == "D"


def test_check_loops_still_stops_looping_thinking():
    with pytest.raises(llm.LoopDetectedError):
        llm._check_loops("", "この文は直したほうがよいか、もう一度考える。" * 40)
