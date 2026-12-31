"""ジョブ種別の表示名の正本（#8）。

main（画面）と pipeline（お知らせ）の両方から import する。種別を追加・
変更するときはここだけを直すこと。整合性は tests/test_jobs_meta.py が
両方向で担保する（HANDLERS の全種別に表示名があること／表示名だけの
種別は履歴専用として明示されていること）。
"""

# 現行のジョブ種別と表示名（pipeline.HANDLERS のキーと一致する）
JOB_LABELS = {"analyze": "初期文書解析", "outline": "各章概要の生成",
              "expand_plans": "各章を展開", "expand_plan_one": "展開計画の生成（この章のみ）",
              "plan_design": "展開計画・生成指示書の再生成（この章のみ）",
              "regen_plan": "展開計画の再生成", "generate_chapters": "本文生成（1次出力）",
              "generate_thread": "章ごとスレッド生成", "revise_all": "2次修正",
              "regen_chapter": "本文の再生成",
              "regen_full": "展開計画〜終了状態まで自動再生成",
              "revise_outline": "修正概要の作成",
              "revise_more": "修正概要への追記＋本文の再生成",
              "revise_append": "修正概要への追記（概要のみ）",
              "outline_chapter": "概要の再生成", "search_term": "キャラクター検索",
              "term_check": "用語チェック", "final_check": "最終チェック",
              "range_generate": "範囲指定の生成（概要＋本文）"}

# 廃止済みで、過去のジョブ履歴の表示のためにだけ残す種別（新規には作られない）
HISTORY_JOB_LABELS = {"regen_state": "終了状態の再生成"}

# 画面の履歴表示用（現行＋履歴専用）
ALL_JOB_LABELS = {**JOB_LABELS, **HISTORY_JOB_LABELS}

# お知らせ用：現行種別のみ（履歴専用は含めない）
NOTICE_JOB_LABELS = dict(JOB_LABELS)

# 章ページの工程表示用（章単位のジョブ。履歴専用の regen_state も含む）
CHAPTER_JOB_LABELS = {k: ALL_JOB_LABELS[k] for k in (
    "regen_chapter", "regen_state", "regen_full", "revise_outline",
    "revise_more", "revise_append", "expand_plan_one", "plan_design",
    "outline_chapter")}
CHAPTER_JOB_KINDS = tuple(CHAPTER_JOB_LABELS)


def search_term_label(payload):
    """search_term ジョブの表示名。payload の mode で用語検索とキャラクター検索を分ける。

    payload は JSON 文字列でも dict でもよい。壊れている・dict でない場合は用語検索。
    """
    import json
    if isinstance(payload, str):
        try:
            payload = json.loads(payload or "{}")
        except ValueError:
            payload = None
    mode = payload.get("mode") if isinstance(payload, dict) else None
    return "キャラクター検索" if mode == "character" else "用語検索"
