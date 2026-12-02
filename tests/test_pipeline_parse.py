"""pipeline.parse_outline_text の回帰テスト（DESIGN §98 の5ケース）。

概要パースは過去に「漢数字の取りこぼし」「本文中の言及での誤分割」で
章が欠ける不具合を起こした場所。形式の揺れを固定する。
"""
import pipeline


def _nums(parsed):
    return [int(n) for n, _t, _b in parsed]


def test_mock_format():
    text = (
        "第1章 始まりの街\n主人公が港町に到着し、謎の手紙を受け取る。\n\n"
        "第2章 古い灯台\n灯台守との出会いと、隠された地図の発見。\n\n"
        "第3章 嵐の夜\n嵐の中で船出の決断を迫られる。\n"
    )
    p = pipeline.parse_outline_text(text)
    assert _nums(p) == [1, 2, 3]
    assert p[0][1] == "始まりの街"
    assert "手紙" in p[0][2]


def test_kanji_only_tenth_chapter():
    lines = [f"第{i}章 タイトル{i}\n本文{i}の内容。" for i in range(1, 10)]
    lines.append("第十章 タイトル10\n本文10の内容。")
    p = pipeline.parse_outline_text("\n\n".join(lines))
    assert _nums(p) == list(range(1, 11))


def test_markdown_headings():
    text = "## 第1章 始まり\n本文1の内容。\n\n## 第2章 続き\n本文2の内容。\n"
    p = pipeline.parse_outline_text(text)
    assert _nums(p) == [1, 2]
    assert p[1][1] == "続き"


def test_mention_in_body_does_not_split():
    text = (
        "第1章 始まり\nこの伏線は第2章で回収される予定である。まだ終わらない。\n\n"
        "第2章 回収\n伏線を回収する場面。\n"
    )
    p = pipeline.parse_outline_text(text)
    assert _nums(p) == [1, 2]
    assert "回収される予定" in p[0][2]


def test_fullwidth_digits():
    text = "第１章 始まり\n本文1の内容。\n\n第２章 続き\n本文2の内容。\n"
    p = pipeline.parse_outline_text(text)
    assert _nums(p) == [1, 2]


# --- #9：正規化・見出しの表記ゆれ・「1.」形式の代替 -----------------------------

def test_crlf_and_zero_width():
    text = "第1章 始まり\r\n本文1の内容。\r\n\r\n第​2章 続き\r\n本文2の内容。\r\n"
    p = pipeline.parse_outline_text(text)
    assert _nums(p) == [1, 2]


def test_bracket_headings():
    text = "【第1章】始まり\n本文1の内容。\n\n【第2章】続き\n本文2の内容。\n"
    p = pipeline.parse_outline_text(text)
    assert _nums(p) == [1, 2]
    assert p[0][1] == "始まり"


def test_numbered_headings_adopted_when_count_matches():
    text = "1. 始まり\n本文1の内容。\n2. 途中\n本文2の内容。\n3. 終わり\n本文3の内容。\n"
    p = pipeline.parse_outline_text(text, expected=3)
    assert _nums(p) == [1, 2, 3]
    assert p[1][1] == "途中"


def test_numbered_headings_rejected_when_count_differs():
    text = "1. 始まり\n本文1の内容。\n2. 途中\n本文2の内容。\n3. 終わり\n本文3の内容。\n"
    assert pipeline.parse_outline_text(text, expected=2) == []
    assert pipeline.parse_outline_text(text) == []


def test_numbered_list_in_body_not_split():
    text = ("第1章 始まり\n1. 主人公が港へ行く\n2. 手紙を受け取る\n\n"
            "第2章 続き\n本文2の内容。\n")
    p = pipeline.parse_outline_text(text, expected=2)
    assert _nums(p) == [1, 2]
    assert "手紙を受け取る" in p[0][2]


# --- #9：展開計画の見出しゆれ -------------------------------------------------

def _plan_text(head_fmt):
    parts = []
    for name in ("詳細概要", "章開始時の状態", "章終了時の目標状態",
                 "章内容詳細", "章終了時の状態", "次章開始状態"):
        parts.append(head_fmt.format(name=name) + f"\n{name}の本文。")
    return "\n\n".join(parts)


def test_plan_fullwidth_hash():
    s = pipeline.parse_plan(_plan_text("＃＃ {name}"))
    assert s["章内容詳細"] == "章内容詳細の本文。"
    assert s["章終了時の状態"] == "章終了時の状態の本文。"


def test_plan_bracket_and_colon_headings():
    s = pipeline.parse_plan(_plan_text("【{name}】"))
    assert s["章内容詳細"] == "章内容詳細の本文。"
    s = pipeline.parse_plan(_plan_text("{name}："))
    assert s["章終了時の状態"] == "章終了時の状態の本文。"


def test_plan_fuzzy_heading():
    text = _plan_text("## {name}").replace("## 章終了時の状態", "## 章終了時の状熊")
    s = pipeline.parse_plan(text)
    assert s["章終了時の状態"] == "章終了時の状態の本文。"


def test_plan_unknown_heading_folded_into_body():
    text = "## 章内容詳細\n内容の文。\n\n## 小見出し\n小見出しの文。\n\n## 章終了時の状態\n状態の文。\n"
    s = pipeline.parse_plan(text)
    assert "小見出しの文" in s["章内容詳細"]
    assert s["章終了時の状態"] == "状態の文。"


# --- 保存する文面を書き換えない（全角数字・本文中の漢数字の章言及） ---------

def test_outline_body_keeps_fullwidth_digits_and_kanji_mentions():
    text = ("第１章 出会い\n主人公は２０歳。この伏線は第三章で回収する。\n\n"
            "第２章 別れ\n１０年後に再会する。\n")
    p = pipeline.parse_outline_text(text, expected=2)
    assert _nums(p) == [1, 2]  # 見出しの検出は全角数字でも従来どおり
    assert p[0][2] == "主人公は２０歳。この伏線は第三章で回収する。"
    assert p[1][2] == "１０年後に再会する。"


def test_outline_title_keeps_fullwidth_digits():
    p = pipeline.parse_outline_text("第1章 ３つの鍵\n本文。\n第2章 ２人の旅\n本文。\n")
    assert [t for _n, t, _b in p] == ["３つの鍵", "２人の旅"]


def test_plan_body_keeps_fullwidth_digits():
    s = pipeline.parse_plan("## 章内容詳細\n主人公は２０歳。\n\n## 章終了時の状態\n１０年後。\n")
    assert s["章内容詳細"] == "主人公は２０歳。"
    assert s["章終了時の状態"] == "１０年後。"
