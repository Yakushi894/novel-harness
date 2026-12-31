[... earlier output omitted: 2409 lines, 91025 characters dropped from the start ...]
        new_model = llm.loaded_model()

    set_stage(work["id"], "revising")
    db.set_setting(f"work:{work['id']}:revise_model", str(new_model or ""))
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? AND number>=1 AND status='generated' ORDER BY number", (work["id"],))
    if not revise_chapters(job, work, chapters, model_changed=True):
        return
    set_stage(work["id"], "done")
    notify(f"【小説ハーネス】「{work['title']}」の2次修正が完了しました（使用モデル：{new_model}）。"
           "出力ページからダウンロードできます。")


def glossary_get(term):
    row = db.one("SELECT * FROM glossary WHERE term=?", (term,))
    return row["memo"] if row else None


def glossary_put(term, memo):
    db.run("INSERT INTO glossary(term, memo, created_at, updated_at) VALUES(?,?,?,?) "
           "ON CONFLICT(term) DO UPDATE SET memo=excluded.memo, updated_at=excluded.updated_at",
           (term, memo, db.now(), db.now()))


def glossary_filename(term) -> str:
    """用語メモのファイル名（#27）。読みやすさのため先頭40文字を残し、
    用語全体のハッシュ8桁を付けて、記号違い・41文字目以降違いの用語と衝突させない。"""
    head = re.sub(r"[^\w]+", "_", term)[:40]
    digest = hashlib.sha1(term.encode("utf-8")).hexdigest()[:8]
    return f"glossary_{head}_{digest}.txt"


def character_filename(name, origin="") -> str:
    """キャラクター資料のファイル名（#83）。同じ名前でも原作が違えば衝突させない。

    用語メモ（#27）と同じく、読みやすい先頭文字と名前＋原作のハッシュを付ける。
    """
    origin = origin or ""
    head = re.sub(r"[^\w]+", "_", name)[:40]
    origin_head = re.sub(r"[^\w]+", "_", origin)[:20]
    digest = hashlib.sha1(f"{name}\0{origin}".encode("utf-8")).hexdigest()[:8]
    if origin_head:
        return f"character_{head}_{origin_head}_{digest}.txt"
    return f"character_{head}_{digest}.txt"


def _legacy_glossary_filename(term) -> str:
    """v2.0 までの用語メモのファイル名（先頭40文字のみ。衝突し得る）。"""
    return "glossary_" + re.sub(r"[^\w]+", "_", term)[:40] + ".txt"


def glossary_artifacts_for(term, rows):
    """rows（kind='glossary' の成果物行）のうち、term の用語メモだけを返す（#27）。

    新しい名前はファイル名の完全一致で判定する。旧名（衝突し得る）は、
    ファイル先頭行が「【用語】{term}」（search.lookup_word の書式）の
    ものだけを本人と認め、別用語のメモを巻き込まない。
    """
    new, legacy = glossary_filename(term), _legacy_glossary_filename(term)
    out = []
    for a in rows:
        name = os.path.basename(a["path"] or "")
        if name == new:
            out.append(a)
        elif name == legacy:
            first = read_text(a["path"], limit=500).split("\n", 1)[0].strip()
            if first == f"【用語】{term}":
                out.append(a)
    return out


def resolve_term(work, term):
    """用語DBにあれば再検索せずそれを使い、なければWeb検索して用語DBに覚える。

    戻り値は (memo, 新規追加かどうか)。用語DBはワークスペースを消しても残る。
    """
    memo = glossary_get(term)
    if memo:
        return memo, False
    memo = search.lookup_word(term)
    glossary_put(term, memo)
    return memo, True


def add_notice(work, body):
    # 外部の接続先を使っている間は接続先名を添える（#41 PR ②。ローカルは従来の文面）
    body = body + providers.notice_suffix()
    # 直前と同文のお知らせは重ねて出さない（停止を繰り返した際の同文連投対策）
    last = db.one("SELECT body FROM notices WHERE work_id=? ORDER BY id DESC LIMIT 1",
                  (work["id"],))
    if last and last["body"] == body:
        return
    db.run("INSERT INTO notices(work_id, body, created_at) VALUES(?,?,?)",
           (work["id"], body, db.now()))


# お知らせ用の工程名は jobs_meta が正本（#8。range_generate の文言は
# 画面側「範囲指定の生成（概要＋本文）」に統一した）
from jobs_meta import NOTICE_JOB_LABELS


def _retry_notice_text(attempt, total, wait_s, chars, phase):
    """通信断リトライのお知らせ文（#6、llm.RETRY_NOTICE から呼ばれる）。"""
    label = phase or "生成"
    return (f"{label}：推論サーバーとの接続が切れたため再試行します"
            f"（{attempt}/{total}、切断までに約{chars}文字受信、{wait_s}秒後に再試行）")


def _truncation_notice_text(phase, chars, reason="length"):
    """本文系の出力が途中まで切れたときのお知らせ文（#41 仕様34・#59）。"""
    label = phase or "生成"
    if reason == "sensitive":
        return (f"{label}：接続先がセンシティブな内容を検出して生成を打ち切ったため、本文が約{chars}文字の"
                "途中で切れています。表現を和らげてから「続き」で書き足してください")
    return (f"{label}：出力上限（Max Tokens）に達したため、本文が約{chars}文字の途中で"
            "切れています。必要なら「続き」で書き足してください")


def _congestion_notice_text(attempt, total, wait_s, err, phase):
    """混雑リトライのお知らせ文（#41 統合仕様10）。"""
    label = phase or "生成"
    why = ("最初の応答が届かなかった" if getattr(err, "code", None) == "first_token_timeout"
           else "接続先が混雑している")
    return f"{label}：{why}ため再試行します（{attempt}/{total}、{wait_s}秒後）"


def _on_fallback(work, job_id, event, frm, to, detail, phase):
    """フォールバックの記録：お知らせとポップアップ（統合仕様10・11・13、変更E）。

    同じジョブのポップアップは group で最新1件に集約する。
    """
    pid = providers.active_provider_id()
    to_label = providers.model_label(pid, to)
    from_label = providers.model_label(pid, frm)
    if event == "switched":
        title = "フォールバックしました"
        body = f"{detail}、{to_label} にフォールバックしました（{from_label} から。このジョブの間は {to_label} を使います）"
    else:
        title = "フォールバックできませんでした"
        body = f"{from_label} が混雑していたため {to_label} へのフォールバックを試みましたが、失敗しました：{detail}"
    if phase:
        body += f"【発生箇所：{phase}】"
    if work:
        body_with_title = f"「{work['title']}」：{body}"
        add_notice(work, body)
    else:
        body_with_title = body
    popups.push("fallback", title, body_with_title, group=f"fallback:{job_id}")


def _queue_left(work_id):
    """その作品で実行待ち（queued）のジョブ数。"""
    rows = db.q("SELECT COUNT(*) AS n FROM jobs WHERE work_id=? AND status='queued'",
                (work_id,))
    return rows[0]["n"] if rows else 0


def checked_terms(work):
    try:
        return json.loads(db.get_setting(f"work:{work['id']}:checked_terms", "[]"))
    except ValueError:
        return []


# 用語検索が通信エラーのまま続くときの打ち切り回数（#82）
TERM_FAIL_MAX = 3


def term_fail_counts(work):
    try:
        data = json.loads(db.get_setting(f"work:{work['id']}:term_fail_counts", "{}"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _term_not_found(exc):
    """検索はできたがヒットが無かった（従来どおり確認済みにして再検索しない）。"""
    return isinstance(exc, search.LookupNotFound)


# 用語チェックで受け付ける「種類」（#52 B）。これ以外の種類・書式の崩れた行は捨てる
TERM_KINDS = {"スラング", "略語", "実在の固有名詞", "専門用語"}
_HIRAGANA_ONLY = re.compile(r"[\u3041-\u309fー]+")
_HAS_LETTER = re.compile(r"[A-Za-zＡ-Ｚａ-ｚ\u3041-\u30ff\u4e00-\u9fff]")


def term_check_max():
    """1回の用語チェックで調べる語の上限（#52 D。設定 term_check_max、既定5、1〜20）。"""
    try:
        return max(1, min(20, int(db.get_setting("term_check_max", "") or 5)))
    except ValueError:
        return 5


def parse_term_lines(out, known=()):
    """用語チェックの出力（「語｜種類」）から、調べる語を取り出す（#52 B・D）。

    - 種類が TERM_KINDS 以外、または「｜」の無い行は捨てる
    - 1文字の語、文字を含まない語（数字・記号だけ）は捨てる
    - ひらがなだけの語は一般語のことが多いので捨てる。ただし種類が「スラング」「略語」なら残す
      （「てぇてぇ」「ぴえん」などのネットスラングはひらがなだけで書かれるため）
    - 既知の語・重複は除く
    """
    known = set(known)
    terms = []
    for line in (out or "").splitlines():
        line = re.sub(r"^[・\-*\s　]+", "", line).strip()
        if not line or line == "なし":
            continue
        m = re.split(r"[｜|]", line, maxsplit=1)
        if len(m) != 2:
            continue
        t = m[0].strip().strip("「」『』")
        kind = m[1].strip().strip("「」『』（）()")
        if kind not in TERM_KINDS:
            continue
        if not (2 <= len(t) <= 50) or not _HAS_LETTER.search(t):
            continue
        if _HIRAGANA_ONLY.fullmatch(t) and kind not in ("スラング", "略語"):
            continue
        if t in known or t in terms:
            continue
        terms.append(t)
    return terms


def term_check_text(work):
    """用語チェックの対象：利用者が入れた文章（設定・依頼・読み込んだ資料）だけ（#52 A）。

    分析・章の概要・本文の下書きはモデル自身が書いたものなので含めない
    （自分で書いた言葉を「知らない」として検索するのを防ぐ）。
    """
    texts = [work["settings"] or "", work["request"] or ""]
    for a in db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id", (work["id"],)):
        texts.append(read_text(a["path"]))
    return "\n\n".join(t for t in texts if t)[:ctx_budget_chars()]


def run_term_check(work, force=False):
    """モデルに調べる必要のある語を指摘させ、用語DB→Web検索の順で解決する。

    #52：対象は利用者が入れた文章だけ（A）。指示を絞り「語｜種類」で選り分ける（B）。
    工程の開始時の自動実行（force=False）は、対象の文章が前回から変わっていなければ
    飛ばす（C）。手動の「用語チェック」（force=True）は必ず実行する。上限は設定（D）。
    検索が成功した語（見つからなかった語を含む）だけ確認済みにし、通信エラーの語は
    次回また調べる。失敗が TERM_FAIL_MAX 回続いた語は確認済み扱いにする（#82）。
    """
    if not web_search_on(work):
        return
    blob = term_check_text(work)
    if not blob.strip():
        return
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    hkey = f"work:{work['id']}:term_check_hash"
    if not force and db.get_setting(hkey, "") == digest:
        return
    known = [r["term"] for r in db.q("SELECT term FROM glossary ORDER BY term")]
    checked = checked_terms(work)
    known_all = sorted(set(known) | set(checked))
    out = llm.chat(
        "auto", prompts.TERM_EXTRACT_SYSTEM,
        prompts.TERM_EXTRACT_USER.format(known="\n".join(known_all) or "（なし）", text=blob),
        max_tokens=1024, temperature=0.2, phase="用語をチェック中")
    terms = parse_term_lines(out, known_all)[:term_check_max()]
    if not terms:
        db.set_setting(hkey, digest)
        return
    added, cached = [], []
    existing = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='glossary'", (work["id"],))
    fail_counts = term_fail_counts(work)
    pending_fail = False
    for t in terms:
        try:
            memo, is_new = resolve_term(work, t)
        except Exception as e:
            # 「見つからなかった」は検索できた結果なので、従来どおり確認済みにする（#82）
            if _term_not_found(e):
                checked.append(t)
                fail_counts.pop(t, None)
                continue
            # 通信エラー以外（用語DBへの書き込み失敗など）もここに来る。原因調査用に残す
            print(f"[novel-harness] 用語検索に失敗: {t}: {e}", flush=True)
            n = int(fail_counts.get(t, 0) or 0) + 1
            fail_counts[t] = n
            if n >= TERM_FAIL_MAX:
                checked.append(t)
            else:
                pending_fail = True
            continue
        fail_counts.pop(t, None)
        checked.append(t)
        # 既にこの用語のメモがあれば作らない（別用語の似た名前と取り違えない・#27）
        if not glossary_artifacts_for(t, existing):
            save_artifact(work, None, "glossary", glossary_filename(t), memo)
        (added if is_new else cached).append(t)
    db.set_setting(f"work:{work['id']}:checked_terms", json.dumps(checked, ensure_ascii=False))
    db.set_setting(f"work:{work['id']}:term_fail_counts", json.dumps(fail_counts, ensure_ascii=False))
    # 通信エラーで未確認の語が残っている間はハッシュを保存せず、自動の再実行でも調べ直す（#82）。
    # その間は用語抽出の llm.chat も再実行される。失敗上限で収束するが、外部接続先では呼び出しが増える
    if not pending_fail:
        db.set_setting(hkey, digest)
    if added:
        body = "知らない言葉があったので検索し、用語DBに追加しました：" + "、".join(added)
        add_notice(work, body)
        notify(f"【小説ハーネス】「{work['title']}」{body}")
    if cached:
        add_notice(work, "用語DBに既存のメモがあり、再検索せず使用しました：" + "、".join(cached))


def do_term_check(job, work):
    run_term_check(work, force=True)  # 手動の用語チェックは、文章が変わっていなくても必ず実行（#52 C）


def do_search_term(job, work):
    """Web検索：用語の意味、またはキャラクター概要を調べて資料化する。

    外部へ送るのは検索語（単語・キャラ名）だけ。原稿本文は送らない。
    """
    if not web_search_on(work):
        raise RuntimeError("Web検索がOFFになっています（全体設定、またはこのワークスペースのトグル）。")
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    mode = payload.get("mode", "word")
    term = (payload.get("term") or "").strip()
    if not term:
        raise RuntimeError("検索語が空です。")
    if mode == "character":
        if not is_fanfic(work):
            raise RuntimeError("キャラクター検索は二次創作ONのワークスペースで使えます。")
        origin = (payload.get("origin") or "").strip()
        material = search.gather_character_material(term, origin)
        profile = llm.chat(
            "auto", prompts.CHARACTER_PROFILE_SYSTEM.replace("{name}", term) + sys_note(work),
            prompts.CHARACTER_PROFILE_USER.format(
                label=f"{origin} {term}".strip(), material=material),
            max_tokens=max_tokens("max_tokens_design", "MAX_TOKENS_DESIGN", 8192),
            temperature=temperature(), phase="用語の意味を検索中")
        fname = character_filename(term, origin)
        _move_reserved_sources(work)  # 起動時の改名に失敗していても、素材に上書きしない（#78）
        save_artifact(work, None, "character", fname, profile)
        notify(f"【小説ハーネス】「{work['title']}」のキャラクター概要（{term}）を作成しました。")
    else:
        memo, is_new = resolve_term(work, term)
        save_artifact(work, None, "glossary", glossary_filename(term), memo)
        if is_new:
            add_notice(work, f"知らない言葉があったので検索し、用語DBに追加しました：{term}")
        notify(f"【小説ハーネス】「{work['title']}」の用語メモ（{term}）を作成しました。")


def _restore_status(work, ch, prev_status):
    """再生成が中断した章の状態を戻す。書き足しの途中保存で下書きが欠けていたり、
    final を消した後だったりするので、元が本文ありの状態なら成果物から決め直す。"""
    if prev_status in ("generated", "final"):
        reset_stuck_chapters(work["id"])
    else:
        set_chapter_status(ch["id"], prev_status)


def do_regen_chapter(job, work):
    """章ページの「修正要綱」からの再生成：要綱を生成指示に含めて、その章だけを作り直す。

    入力状態（前章の終了状態／初期状態）は変えずに本文を作り直し、終了状態と要約も
    新しい本文に合わせて更新する。2次修正済みだった場合は revised/final が古くなるので消す。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("再生成する章が見つかりません。")
    if ch["number"] < 1:
        raise RuntimeError("第0章（読み込んだ文書）は再生成できません。")
    notes = (payload.get("notes") or "").strip()
    prev_status = ch["status"]
    set_chapter_status(ch["id"], "generating")
    rev_outline = ""
    if payload.get("use_rev_outline"):
        rev_art = latest_artifact(work["id"], ch["id"], "rev_outline")
        if rev_art:
            rev_outline = read_text(rev_art["path"]).strip()
    if rev_outline:
        # 修正概要フロー：生成指示書も修正概要に合わせて作り直し（別スレッド実行）、
        # 本文は修正概要に従って生成する。正規の章概要（chapters.outline）は変えない。
        intent = (work["request"] or "")
        if notes:
            intent = (intent + f"\n\n【修正要綱】\n{notes}").strip()
        base_instruction = design_prompt(work, ch, intent)
        instruction = (base_instruction + plan_instruction(work, ch)
                       + "\n\n【重要】この章は下記の「修正概要」に従って書いてください。"
                         "全章概要にある同章の記述より修正概要を優先します。"
                       + f"\n\n【修正概要】\n{rev_outline}")
        if notes:
            instruction = (instruction + f"\n\n【修正要綱】\n{notes}").strip()
    else:
        design = latest_artifact(work["id"], ch["id"], "prompt")
        base_instruction = read_text(design["path"]) if design else ""
        instruction = base_instruction + plan_instruction(work, ch)
        if notes:
            instruction = (instruction + f"\n\n【修正要綱】\n{notes}").strip()
    prev_state = current_state(work, ch["number"])
    pw = progress_writer(work, ch, "再生成")
    try:
        body = llm.chat(
            "auto", prompts.CHAPTER_SYSTEM + sys_note(work, ch),
            prompts.CHAPTER_USER.format(
                instruction=instruction, settings=settings_text(work, ch=ch),
                state=prev_state,
                outlines=outlines_text(work),
                summaries=summaries_text(work, ch["number"]),
                prev_tail=prev_tail(work, ch["number"]) if work_mode(work) != "thread" else "",
                number=ch["number"], title=ch["title"],
                outline=rev_outline or ch["outline"],
                forbidden=forbidden_scope_text(work, ch),
                min_chars_note=min_chars_note(work)),
            max_tokens=body_max_tokens(),
            temperature=temperature(), progress=pw, body=True, phase=f"第{ch['number']}章 本文を生成中")
        save_think(work, ch)
        body = ensure_min_chars(job, work, ch, body, progress=pw)
        save_artifact(work, ch, "draft", f"ch{ch['number']:03d}.txt", body)
        bump_body_version(ch["id"], "draft")
        mark_body_incomplete(ch["id"], False)
        clear_partial(work, ch)
        for kind in ("revised", "final"):
            for a in db.q("SELECT * FROM artifacts WHERE work_id=? AND chapter_id=? AND kind=?",
                          (work["id"], ch["id"], kind)):
                try:
                    old = read_text(a["path"])
                    if old:
                        _save_backup(work, ch, kind, old)
                except OSError:
                    pass
                remove_work_file(a["path"])
                db.run("DELETE FROM artifacts WHERE id=?", (a["id"],))
        if payload.get("with_state", True):
            update_state(work, ch, body, prev_state)
            summary = llm.chat(
                "auto", prompts.SUMMARY_SYSTEM,
                prompts.SUMMARY_USER.format(number=ch["number"], title=ch["title"], text=body),
                max_tokens=max_tokens("max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096),
                temperature=temperature(), phase=f"第{ch['number']}章 要約を作成中")
            save_artifact(work, ch, "summary", f"ch{ch['number']:03d}.txt", summary)
    except llm.LoopDetectedError as e:
        save_loop_log(work, ch, "章の再生成", e)
        clear_partial(work, ch)
        _restore_status(work, ch, prev_status)
        raise
    except llm.JobCancelledError:
        clear_partial(work, ch)
        _restore_status(work, ch, prev_status)
        raise
    except Exception:
        clear_partial(work, ch)
        raise
    set_chapter_status(ch["id"], "generated")
    notify(f"【小説ハーネス】「{work['title']}」第{ch['number']}章を修正要綱つきで再生成しました。")


def do_revise_outline(job, work):
    """修正要綱フロー第1段：修正要綱に沿って、その章の「修正概要」を作り直す。

    正規の章概要（chapters.outline）は上書きせず、成果物 kind='rev_outline' に
    保存する。章ページで内容を確認・編集し、OKなら第2段（本文の再生成）へ進む。
    使った修正要綱は設定 rev_outline_notes:<章ID> に残し、画面に併記する。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("修正概要を作る章が見つかりません。")
    notes = (payload.get("notes") or "").strip()
    if not notes:
        raise RuntimeError("修正要綱が空です。直したい点を入力してください。")
    text = _make_rev_outline(work, ch, ch["outline"], notes,
                             f"第{ch['number']}章 修正概要を作成中")
    save_artifact(work, ch, "rev_outline", f"ch{ch['number']:03d}_rev_outline.txt", text)
    db.set_setting(f"rev_outline_notes:{ch['id']}", notes)
    notify(f"【小説ハーネス】「{work['title']}」第{ch['number']}章の修正概要ができました。"
           "章ページで確認し、よければ本文を再生成してください。")


def _rebuild_start_state(work, ch, prev_state, base_outline):
    """軽量モード用：前章終了時の状態と土台の概要から、この章の開始状態を作り直す。

    結果は修正概要づくりの材料に使うだけで、展開計画や状態チェーンへは保存しない。
    生成結果が空なら前章終了時の状態をそのまま使う。
    """
    try:
        text = llm.chat(
            "auto", prompts.REV_START_STATE_SYSTEM,
            prompts.REV_START_STATE_USER.format(
                prev_state=prev_state or "（なし）",
                number=ch["number"], title=ch["title"], outline=base_outline),
            max_tokens=max_tokens("max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096),
            temperature=temperature(), phase=f"第{ch['number']}章 開始状態を作り直し中")
    except llm.LoopDetectedError as e:
        save_loop_log(work, ch, "開始状態の作り直し", e)
        raise
    return text.strip() or prev_state


def _rev_outline_user_slim(work, ch, base_outline, notes):
    """軽量モードのユーザープロンプト：全章概要と展開計画の全文を使わず、
    前章終了時の状態と章開始時の状態（作り直し）で前後のつながりを担保する。

    第1章（前章がない）では作り直しをせず、初期状態／current_state の結果を
    そのまま開始状態として使う。
    """
    prev_state = current_state(work, ch["number"])
    if ch["number"] > 1:
        start_state = _rebuild_start_state(work, ch, prev_state, base_outline)
    else:
        start_state = prev_state
    return prompts.REV_OUTLINE_USER_SLIM.format(
        request=work["request"], settings=settings_text(work, ch=ch),
        prev_state=prev_state or "（なし）", start_state=start_state or "（なし）",
        number=ch["number"], title=ch["title"], outline=base_outline, notes=notes)


def _make_rev_outline(work, ch, base_outline, notes, phase, slim=False):
    """修正概要の本文を生成して返す（保存は呼び出し側）。

    base_outline は作り直しの土台：通常は正規の章概要、追記ラウンドでは
    前回の修正概要を渡す。slim=True（追記のみの軽量モード）では全章概要と
    展開計画の全文を入れず、前後の状態だけで作る（_rev_outline_user_slim）。
    """
    if slim:
        user = _rev_outline_user_slim(work, ch, base_outline, notes)
    else:
        user = _rev_outline_user(work, ch, base_outline, notes)
    try:
        text = llm.chat(
            "auto", prompts.REV_OUTLINE_SYSTEM + sys_note(work, ch), user,
            max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
            temperature=temperature(), phase=phase)
    except llm.LoopDetectedError as e:
        save_loop_log(work, ch, "修正概要の作成", e)
        raise
    if not text.strip():
        raise RuntimeError("修正概要の生成結果が空でした。もう一度お試しください。")
    return text


def _rev_outline_user(work, ch, base_outline, notes):
    """従来のユーザープロンプト：全章概要と展開計画の全文を材料に入れる。"""
    plan_secs = get_plan(work, ch)
    plan_text = plan_to_text(plan_secs) if plan_secs else "（なし）"
    return prompts.REV_OUTLINE_USER.format(
        request=work["request"], settings=settings_text(work, ch=ch),
        outlines=outlines_text(work),
        state=current_state(work, ch["number"]),
        number=ch["number"], title=ch["title"], outline=base_outline,
        plan=plan_text, notes=notes)


def _revise_target(job, work):
    """追記系ジョブの対象章と追記文を取り出す（検証込み）。"""
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("修正概要へ追記する章が見つかりません。")
    notes = (payload.get("notes") or "").strip()
    if not notes:
        raise RuntimeError("追記の修正指示が空です。追加で直したい点を入力してください。")
    return ch, notes


def _append_rev_outline(work, ch, notes, slim=False):
    """今の修正概要へ追記を反映した新しい修正概要を保存し、累積要綱を返す。

    追記は単発で渡さず、前回までの修正指示へ「【1回目】【2回目】…」と
    回数マーカー付きで積み増した累積要綱をまとめ、修正概要の作り直しには
    その累積要綱ごと入れ込む（過去の回の指示が作り直しで薄れないように）。
    累積要綱は rev_outline_notes に保存され、章ページの「使った修正要綱」
    に各回の追記内容が残る。旧形式の【追記N】マーカーも回数に数える。
    """
    prev_art = latest_artifact(work["id"], ch["id"], "rev_outline")
    prev_text = read_text(prev_art["path"]).strip() if prev_art else ""
    if not prev_text:
        raise RuntimeError("追記する修正概要がまだありません。"
                           "先にステップ1で修正概要を作成してください。")
    old_notes = db.get_setting(f"rev_outline_notes:{ch['id']}", "")
    n = len(re.findall(r"【追記\d+】|【\d+回目】", old_notes)) + 1
    if old_notes:
        cumulative = (old_notes + f"\n【{n}回目】\n{notes}").strip()
    else:
        cumulative = f"【{n}回目】\n{notes}"
    text = _make_rev_outline(work, ch, prev_text, cumulative,
                             f"第{ch['number']}章 修正概要へ追記中", slim=slim)
    save_artifact(work, ch, "rev_outline", f"ch{ch['number']:03d}_rev_outline.txt", text)
    db.set_setting(f"rev_outline_notes:{ch['id']}", cumulative)
    return cumulative


def do_revise_append(job, work):
    """修正概要への追記のみ（本文は再生成しない）。

    新しい修正概要を確認してから、ステップ2で本文を再生成する使い方。
    payload の slim が真なら軽量モード（全章概要・展開計画の全文を使わず、
    前後の状態だけで作り直す）。
    """
    ch, notes = _revise_target(job, work)
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    _append_rev_outline(work, ch, notes, slim=bool(payload.get("slim")))
    notify(f"【小説ハーネス】「{work['title']}」第{ch['number']}章の修正概要へ追記しました。"
           "章ページで確認し、よければ本文を再生成してください。")


def do_revise_more(job, work):
    """修正概要への追記＋本文の再生成（2回目以降の修正ラウンド）。

    今の修正概要を土台に、追記の修正指示を反映した新しい修正概要を作り、
    続けてその修正概要で本文を再生成する（do_regen_chapter の修正概要
    経路を共用）。正規の章概要は変えない。
    """
    ch, notes = _revise_target(job, work)
    cumulative = _append_rev_outline(work, ch, notes)
    sub_job = dict(job)
    sub_job["payload"] = json.dumps(
        {"chapter_id": ch["id"], "notes": cumulative, "use_rev_outline": True})
    do_regen_chapter(sub_job, work)


def do_regen_full(job, work):
    """「展開計画〜終了状態まで自動再生成」：この章の展開計画を作り直し、
    続けて本文＋終了状態・要約を再生成する（本文側は do_regen_chapter 本体を共用）。

    v1.62 で「終了状態のみ（再）生成」を廃止し（ユーザー指示）、計画から
    やり直す一括導線として追加した。計画は前章までの状態から作り直されるため、
    本文も新しい計画に沿って生成される。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("再生成する章が見つかりません。")
    if ch["number"] < 1:
        raise RuntimeError("第0章（読み込んだ文書）は再生成できません。")
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))
    _expand_one_plan(work, ch, chapters)
    do_regen_chapter(job, work)


def do_outline_chapter(job, work):
    """章ごとの概要再生成：指定した1章の概要だけを作り直して chapters を更新する。

    全体生成の概要が途中で切れて1章だけ壊れた場合などの救済用。前後の章との
    つながりは現状の全章概要を渡して合わせる。パースできない場合は生出力を
    章のログ成果物に残してエラーにする（全体概要生成と同じ方針）。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("概要を再生成する章が見つかりません。")
    user = prompts.OUTLINE_ONE_USER.format(
        request=work["request"], settings=settings_text(work, ch=ch),
        outlines=outlines_text(work), number=ch["number"])
    if is_continuation(work):
        user += ("\n\n【重要】設定資料に含まれる既存文書は「第0章」として既に書かれた前文です。"
                 "この章の概要は、その続きとして新しい出来事を進める内容にしてください。"
                 "既存文書の内容を要約・再構成しないでください。")
    text = llm.chat(
        "auto", prompts.OUTLINE_SYSTEM + sys_note(work, ch), user,
        max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
        temperature=temperature(), phase=f"第{ch['number']}章 概要を作成中")
    found = parse_outline_text(text)
    picked = None
    for num, title, body in found:
        if int(num) == int(ch["number"]):
            picked = (title, body)
            break
    if picked is None and found:
        picked = (found[0][1], found[0][2])
    if picked is None:
        save_artifact(work, ch, "log", f"ch{ch['number']:03d}_outline_failed.txt", text)
        raise RuntimeError("概要のパースに失敗しました（モデルの生出力を章の成果物ログに保存しました）")
    db.run("UPDATE chapters SET title=?, outline=? WHERE id=?",
           (picked[0].strip(), picked[1].strip(), ch["id"]))
    notify(f"【小説ハーネス】「{work['title']}」第{ch['number']}章の概要を再生成しました。")


HANDLERS = {"analyze": do_analyze, "outline": do_outline,
            "generate_chapters": do_generate_chapters, "revise_all": do_revise_all,
            "search_term": do_search_term, "term_check": do_term_check,
            "generate_thread": do_generate_thread, "regen_chapter": do_regen_chapter,
            "regen_full": do_regen_full,
            "expand_plans": do_expand_plans, "regen_plan": do_regen_plan,
            "expand_plan_one": do_expand_plan_one, "plan_design": do_plan_design,
            "final_check": do_final_check,
            "range_generate": do_range_generate,
            "revise_outline": do_revise_outline, "revise_more": do_revise_more,
            "revise_append": do_revise_append,
            "outline_chapter": do_outline_chapter}


def _cancelled(job):
    row = db.one("SELECT status FROM jobs WHERE id=?", (job["id"],))
    return not row or row["status"] == "cancelled"


def _write_phase(wid, label, state):
    """現在の処理フェーズを live 設定へ書く（画面表示用、llm.PHASE_SINK）。"""
    db.set_live(f"live:phase:{wid}", label)
    db.set_live(f"live:phase_state:{wid}", state)
    db.set_live(f"live:phase_at:{wid}", str(int(time.time())))


llm.PHASE_SINK = _write_phase


def _usage_sink_for(job_id):
    """そのジョブ中の LLM 呼び出しの usage を jobs.usage に累計するコールバック。"""
    def sink(rec):
        row = db.one("SELECT usage FROM jobs WHERE id=?", (job_id,))
        try:
            acc = json.loads(row["usage"] or "{}") if row else {}
        except ValueError:
            acc = {}
        acc["calls"] = acc.get("calls", 0) + 1
        for k in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
            v = rec.get(k)
            if isinstance(v, int):
                acc[k] = acc.get(k, 0) + v if isinstance(acc.get(k), int) else v
                acc["last_" + k] = v
        v = rec.get("completion_tokens")
        if isinstance(v, int):
            acc["peak_completion_tokens"] = max(acc.get("peak_completion_tokens", 0), v)
        acc["last_max_tokens"] = rec.get("max_tokens")
        if rec.get("model"):
            acc["model"] = rec["model"]
        db.run("UPDATE jobs SET usage=? WHERE id=?",
               (json.dumps(acc, ensure_ascii=False), job_id))
        # サイドバー表示用：直近の呼び出しのコンテキスト量と処理速度を全体にも残す
        try:
            if isinstance(rec.get("prompt_tokens"), int):
                db.set_live("live:prompt_tokens", str(rec["prompt_tokens"]))
            if isinstance(rec.get("completion_tokens"), int):
                db.set_live("live:completion_tokens", str(rec["completion_tokens"]))
            if isinstance(rec.get("prefill_tps"), (int, float)):
                db.set_live("live:prefill_tps", f"{rec['prefill_tps']:.1f}")
            if isinstance(rec.get("decode_tps"), (int, float)):
                db.set_live("live:decode_tps", f"{rec['decode_tps']:.1f}")
            if rec.get("model"):
                db.set_live("live:model", str(rec["model"]))
            db.set_live("live:call_at", str(time.time()))
        except Exception:
            pass
    return sink


# セット中はワーカーが新規ジョブを拾わない（DB 復元の競合防止用、Issue #5）。
WORKER_PAUSED = threading.Event()

# ワーカーのスレッド実体（/health の生死確認用、Issue #13）。
WORKER_THREAD = None


def worker_alive():
    """生成ワーカーのスレッドが生きているか。未起動（新版 DB 検知時など）は False。"""
    return WORKER_THREAD is not None and WORKER_THREAD.is_alive()


def claim_job(job_id) -> bool:
    """queued のジョブを running にする。取り出しから更新までの間に停止された
    （queued でなくなった）ジョブは実行しない（#22）。"""
    return db.run_count("UPDATE jobs SET status='running', updated_at=? "
                        "WHERE id=? AND status='queued'", (db.now(), job_id)) > 0


def finish_job(job_id, status, error=None) -> bool:
    """running のジョブだけを終了状態（done / failed / cancelled）にする（#22）。

    停止（cancelled）済みのジョブを done / failed で上書きしないよう、
    状態条件つきの1文で更新する。更新できたら True。
    """
    if error is None:
        return db.run_count("UPDATE jobs SET status=?, updated_at=? "
                            "WHERE id=? AND status='running'", (status, db.now(), job_id)) > 0
    return db.run_count("UPDATE jobs SET status=?, error=?, updated_at=? "
                        "WHERE id=? AND status='running'",
                        (status, error, db.now(), job_id)) > 0


def worker_loop():
    while True:
        if WORKER_PAUSED.is_set():
            time.sleep(0.5)
            continue
        try:
            job = db.one("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1")
            if not job:
                time.sleep(2)
                continue
            if not claim_job(job["id"]):
                continue  # 取り出した直後に停止された（#22）
            work = db.one("SELECT * FROM works WHERE id=?", (job["work_id"],))
            # ジョブ単位の状態の初期化（#41 統合仕様27・#50）：接続先とモデルを固定し、
            # フォールバックを戻す（前のジョブのフォールバックを持ち越さない）
            providers.pin_for_job()
            llm.begin_job()
            llm.set_call_log_job(job["work_id"], job["id"])
            llm.USAGE_SINK.set(_usage_sink_for(job["id"]))
            llm.CANCEL_CHECK.set((lambda jid: lambda: _cancelled({"id": jid}))(job["id"]))
            if work:
                llm.RETRY_NOTICE.set((lambda w: lambda attempt, total, wait_s, chars, phase:
                                      add_notice(w, _retry_notice_text(
                                          attempt, total, wait_s, chars, phase)))(work))
                llm.TRUNCATION_NOTICE.set((lambda w: lambda phase, chars, reason="length":
                                           add_notice(w, _truncation_notice_text(phase, chars, reason)))(work))
                llm.CONGESTION_NOTICE.set((lambda w: lambda attempt, total, wait_s, err, phase:
                                           add_notice(w, _congestion_notice_text(
                                               attempt, total, wait_s, err, phase)))(work))
            llm.FALLBACK_NOTICE.set((lambda w, jid: lambda event, frm, to, detail, phase:
                                     _on_fallback(w, jid, event, frm, to, detail, phase))(work, job["id"]))
            llm._PHASE_WID.set(job["work_id"])
            label = NOTICE_JOB_LABELS.get(job["kind"], job["kind"])
            if job["kind"] == "search_term":
                # 用語検索とキャラクター検索で同じ種別を使う（#123 の履歴表示と同じ分け方）
                try:
                    _mode = json.loads(job.get("payload") or "{}").get("mode")
                except (ValueError, AttributeError):
                    _mode = None
                label = "キャラクター検索" if _mode == "character" else "用語検索"
            if work:
                add_notice(work, f"「{label}」を開始しました。生成中です"
                                 f"（キューの残り：{_queue_left(work['id'])}件）")
            try:
                HANDLERS[job["kind"]](job, work)
                if finish_job(job["id"], "done"):
                    if work:
                        add_notice(work, f"「{label}」が終了しました"
                                         f"（キューの残り：{_queue_left(work['id'])}件）")
            except llm.JobCancelledError:
                # ユーザーの停止：生成中の接続は llm 側で切断済み。failed にはしない。
                finish_job(job["id"], "cancelled")
                if work:
                    _reset_after_job(work)
                    set_stage(work["id"], "cancelled")
                    add_notice(work, "工程が停止ボタンで中断されました。途中まで生成された章は再実行できます。")
            except Exception as e:
                traceback.print_exc()
                err = str(e)
                if isinstance(e, llm.BillingLimitError):
                    # 課金の上限：再試行せずにジョブを止め、全画面で知らせる（#41 ④・統合仕様16）
                    try:
                        popups.push("billing", "課金の上限に達しました",
                                    (f"「{work['title']}」：" if work else "") + err, group="billing")
                    except Exception:
                        traceback.print_exc()
                if work:
                    _reset_after_job(work)
                    ph = db.get_live(f"live:phase:{work['id']}", "")
                    if ph:
                        err = f"{err}【発生箇所：{ph}】"
                if not finish_job(job["id"], "failed", err[:500]):
                    # 停止ボタンの直後に別の例外で落ちた：停止として扱い、
                    # cancelled を failed で上書きしない（#22）
                    if work:
                        set_stage(work["id"], "cancelled")
                        add_notice(work, "工程が停止ボタンで中断されました。途中まで生成された章は再実行できます。")
                elif work:
                    add_notice(work, f"「{label}」がエラーで終了しました：{str(e)[:80]}"
                                     f"（キューの残り：{_queue_left(work['id'])}件）")
                    if isinstance(e, llm.LoopDetectedError) and not e.saved_log:
                        # 章に紐づかない工程（概要・解析・状態・要約など）でループした場合は
                        # 作品レベルの異常終了ログを成果物に残す
                        try:
                            save_loop_log(work, None, job["kind"], e)
                        except Exception:
                            traceback.print_exc()
                    set_stage(work["id"], "failed")
                    notify(f"【小説ハーネス】「{work['title']}」の工程でエラーが発生しました：{str(e)[:200]}")
            finally:
                llm.USAGE_SINK.set(None)
                llm.CANCEL_CHECK.set(None)
                llm.RETRY_NOTICE.set(None)
                llm.TRUNCATION_NOTICE.set(None)
                llm.CONGESTION_NOTICE.set(None)
                llm.FALLBACK_NOTICE.set(None)
                llm.end_job()
                providers.unpin()
                llm._PHASE_WID.set(None)
                llm.set_call_log_job(None, None)
                if work:
                    for key in (f"live:phase:{work['id']}", f"live:phase_state:{work['id']}",
                                f"live:phase_at:{work['id']}"):
                        db.set_live(key, "")
        except Exception:
            # ワーカースレッド自体は絶対に落とさない（ジョブが running のまま固まる事故を防ぐ）
            traceback.print_exc()
            time.sleep(2)


def recover_stale_jobs():
    """起動時の回収：前プロセスで running のまま残ったジョブを failed に戻す。

    コンテナ再起動で中断されたジョブが running 表示のまま固まるのを防ぐ。
    途中状態のまま実行中ジョブが存在しない作品の stage も failed に戻す。
    """
    for j in db.q("SELECT * FROM jobs WHERE status='running'"):
        db.run("UPDATE jobs SET status='failed', error=?, updated_at=? WHERE id=?",
               ("コンテナ再起動により中断しました。工程を再実行してください。", db.now(), j["id"]))
    for w in db.q("SELECT * FROM works WHERE stage IN ('analyzing','outlining','generating','revising','wait_model')"):
        active = db.one("SELECT id FROM jobs WHERE work_id=? AND status IN ('queued','running') LIMIT 1",
                        (w["id"],))
        if not active:
            set_stage(w["id"], "failed")
    # 生成中・修正中のまま残った章も、成果物の有無に応じた状態へ戻す
    reset_stuck_chapters(skip_active=True)


def reset_stuck_chapters(work_id=None, skip_active=False):
    """生成中・修正中のまま残った章を、成果物の有無に応じた状態へ戻す（#55）。

    final があれば final、下書きがあれば generated、どちらも無ければ outlined。
    ただし本文が未完成の印（mark_body_incomplete）が付いた章は、下書きがあっても
    outlined に戻す（短い章や、終了状態・要約の無い章を生成済みにしない）。
    起動時の回復（recover_stale_jobs）と、ワーカーでジョブが失敗・停止した直後に使う。
    工程ごとの except に頼らず、ここで一括して戻す（本文生成・範囲生成・単章生成・
    スレッドモード・2次修正のどれで落ちても効く。今後工程が増えても漏れない）。
    work_id を渡すとその作品だけ。skip_active=True なら実行中・待機中のジョブが
    ある作品は触らない（起動時用。ワーカーの単一スレッドで、落ちたジョブの直後に
    呼ぶ場合は、その作品の章を握っているジョブは他に無いので False でよい）。
    """
    if work_id is None:
        rows = db.q("SELECT * FROM chapters WHERE status IN ('generating','revising')")
    else:
        rows = db.q("SELECT * FROM chapters WHERE work_id=? AND status IN ('generating','revising')",
                    (work_id,))
    for ch in rows:
        if skip_active and db.one("SELECT id FROM jobs WHERE work_id=? AND status IN ('queued','running') LIMIT 1",
                                  (ch["work_id"],)):
            continue
        has_final = db.one("SELECT id FROM artifacts WHERE work_id=? AND chapter_id=? AND kind='final' LIMIT 1",
                           (ch["work_id"], ch["id"]))
        has_draft = db.one("SELECT id FROM artifacts WHERE work_id=? AND chapter_id=? AND kind='draft' LIMIT 1",
                           (ch["work_id"], ch["id"]))
        complete = has_draft and not body_incomplete(ch["id"])
        set_chapter_status(ch["id"], "final" if has_final else ("generated" if complete else "outlined"))


def _reset_after_job(work):
    """失敗・停止したジョブの直後に、その作品で生成中のまま残った章を戻す（#55）。"""
    try:
        reset_stuck_chapters(work["id"])
    except Exception:
        traceback.print_exc()


def start_worker():
    global WORKER_THREAD
    recover_stale_jobs()
    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()
    WORKER_THREAD = t


# --- ジョブ投入（旧 main.py から移設：#16 段階4） ---


def enqueue(work_id: int, kind: str, payload: dict | None = None):
    """ジョブをキューに入れる。同じ作品・工程・対象が実行待ち／実行中なら、
    二重押し（連打・フォーム再送信）による多重ジョブを防ぐため追加しない。
    終了済みの工程は従来どおり再実行できる。"""
    payload_json = db.dumps(payload or {})
    dup = db.one("SELECT id FROM jobs WHERE work_id=? AND kind=? AND payload=?"
                 " AND status IN ('queued','running') LIMIT 1",
                 (work_id, kind, payload_json))
    if dup:
        return
    db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
           " VALUES(?,?,'queued',?,?,?)",
           (work_id, kind, payload_json, db.now(), db.now()))


def _active_jobs(work_id):
    """実行中・待機中のジョブ（削除ガード用・#11）。"""
    return db.q("SELECT * FROM jobs WHERE work_id=? "
                "AND status IN ('queued','running') ORDER BY id", (work_id,))
