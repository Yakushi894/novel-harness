"""llm.detect_loop の回帰テスト（ルールA・C・Dと項目行の除外）。"""
import llm

_NORMAL = "".join(
    f"場面{i}では、登場人物{i}が港の市場を歩きながら、昨日の出来事{i}を思い返していた。"
    for i in range(30)
)


def test_normal_text_no_loop():
    assert llm.detect_loop(_NORMAL) is None


def test_rule_a_repeated_sentence():
    s = "彼は扉の前で立ち止まり、深く息を吸ってから、静かにノブへ手を伸ばした。"
    assert llm.detect_loop(s * 20) is not None


def test_rule_d_number_only_lines():
    text = "\n".join(f"記録 {900 + i} 件目" for i in range(8))
    r = llm.detect_loop(text)
    assert r is not None and r.get("rule") == "D"


def test_property_lines_are_excluded():
    text = _NORMAL + "\n" + "\n".join(["- 所持品: 特記なし"] * 10)
    assert llm.detect_loop(text) is None
