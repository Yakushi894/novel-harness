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
