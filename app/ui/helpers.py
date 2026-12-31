"""表示用ヘルパー群（#16 段階3で main.py から分離）。

作品・章・ジョブの表示部品。core（db / pipeline / llm / jobs_meta）と
ui.layout のみに依存する。
"""
import json
import time
import time as _time
from datetime import datetime, timedelta, timezone

import db
import llm
import pipeline
from jobs_meta import ALL_JOB_LABELS, CHAPTER_JOB_LABELS
from ui.layout import (_ch_status_html, _loaded_model_html, _phase_text, model_caption_html,
                       _short_title, esc, fmt_dur)


STAGE_LABEL = {
    "draft": "1. 続き読み込み（素材）",
    "analyzing": "初期文書解析中",
    "analyzed": "初期文書解析済み",
    "outlining": "2. 次章の内容を生成中",
    "outline_review": "2. 次章の内容（確認・修正待ち）",
    "plans_ready": "2.5 各章の展開計画作成済み",
    "generating": "3. 1次出力中",
    "body_ready": "3. 本文生成済み（仕上げ待ち）",
    "wait_q4": "4. 2次修正（モデル切替待ち）",
    "wait_model": "4. 2次修正（モデル切替待ち）",
    "revising": "4. 2次修正中",
    "done": "5. 完了（PHP・TXT化できます）",
    "failed": "エラー",
    "cancelled": "停止済み（工程を再実行できます）",
}


def _display_stage(w) -> str:
    """表示用の状態（stage の「エラー」固定対策）。

    stage は一部の工程しか更新しないため、一度 failed／cancelled になると
    別の工程を再実行して成功しても表示が「エラー」のまま残ることがある。
    失敗・停止より後に成功したジョブがある、または実行中・実行待ちの
    ジョブがある場合は復旧済みとみなし、成果物から進み具合の状態を返す。
    """
    st = w["stage"] or "draft"
    if st not in ("failed", "cancelled"):
        return st
    wid = w["id"]
    active = db.one("SELECT id FROM jobs WHERE work_id=? AND status IN ('running','queued') LIMIT 1",
                    (wid,))
    last_bad = db.one("SELECT MAX(id) AS m FROM jobs WHERE work_id=? AND status IN ('failed','cancelled')",
                      (wid,))
    last_done = db.one("SELECT MAX(id) AS m FROM jobs WHERE work_id=? AND status='done'", (wid,))
    recovered = bool(active) or bool(
        last_done and last_done["m"]
        and (not last_bad or not last_bad["m"] or last_done["m"] > last_bad["m"]))
    if not recovered:
        return st
    if db.one("SELECT id FROM artifacts WHERE work_id=? AND kind='final' LIMIT 1", (wid,)):
        return "done"
    if db.one("SELECT id FROM artifacts WHERE work_id=? AND kind='draft' LIMIT 1", (wid,)):
        return "body_ready"
    if db.one("SELECT id FROM chapters WHERE work_id=? AND number>=1 AND outline<>'' LIMIT 1", (wid,)):
        return "outline_review"
    if db.one("SELECT id FROM artifacts WHERE work_id=? AND kind='analysis' LIMIT 1", (wid,)):
        return "analyzed"
    return "draft"


FLOW_STEPS = ["1. 続き読み込み", "2. 次章の内容", "3. 1次出力", "4. 2次修正", "5. PHP・TXT化"]


_PLAN_STATE_STYLE = {
    "未生成": "#888",
    "生成中": "#b97d1a",
    "生成済み": "#1a7f37",
    "再生成中": "#2471a3",
    "再生成済み": "#1a7f37",
    "再々生成済み": "#1a7f37",
}


def _plan_sections_html(sections, active_sections, vers, plan_count):
    """展開計画の節一覧を、節ごとの状態チップ付きで描く。

    状態は節ごとに判定する：実行中ジョブの対象節（active_sections）に
    入っていれば 生成中／再生成中、その節の版数（vers＝本文が変わった
    回数）が2以上で 再生成済み、1で 生成済み、内容が無ければ 未生成。
    vers が未記録（旧データ）の章は計画全体の保存回数 plan_count で代用する。
    実行したところだけ状態が変わるよう、計画単位ではなく節単位で見る。
    """
    out = ""
    for name in pipeline.PLAN_SECTIONS:
        body = (sections or {}).get(name) or ""
        if name in (active_sections or set()):
            state = "再生成中" if body else "生成中"
        elif not body:
            state = "未生成"
        else:
            ver = (vers or {}).get(name)
            if ver is None:
                ver = plan_count
            state = "再生成済み" if int(ver or 0) >= 2 else "生成済み"
        chip = (f" <span style='color:{_PLAN_STATE_STYLE[state]};font-weight:700'>"
                f"（{state}）</span>")
        inner = (f"<pre>{esc(body)}</pre>" if body
                 else "<p class='muted'>まだ生成されていません。</p>")
        out += f"<details><summary>{esc(name)}{chip}</summary>{inner}</details>"
    return out


def _plan_active_sections(jobs, ch):
    """実行中ジョブが対象にする展開計画の節の集合（チップの 生成中／再生成中 用）。

    追加指定つき再生成（regen_plan）は作り直す節が決まっているのでその節だけ、
    展開計画の全体生成と「展開計画～終了状態まで自動再生成」は全節を対象にする。
    """
    secs = set()
    for j in jobs:
        if not _job_targets_chapter(j, ch):
            continue
        if j["kind"] == "regen_plan":
            secs |= set(pipeline.PLAN_REGEN_SECTIONS)
        elif j["kind"] in ("expand_plan_one", "expand_plans", "regen_full", "plan_design"):
            secs |= set(pipeline.PLAN_SECTIONS)
    return secs


MIN_CHARS_CHOICES = [0, 5000, 10000, 15000, 20000, 30000, 40000, 50000]


def min_chars_options(current) -> str:
    cur = int(current or 0)
    out = ""
    for v in MIN_CHARS_CHOICES:
        label = "指定なし" if v == 0 else f"{v}文字"
        out += f"<option value='{v}' {'selected' if v == cur else ''}>{label}</option>"
    return out


JOB_STATUS_STYLE = {
    "done": "color:#1a9e4b",       # 完了：緑
    "failed": "color:#e5484d",     # イレギュラーな停止：赤
    "cancelled": "color:#e8862e",  # 取消・異常終了：オレンジ
    "running": "color:#2e6fdb",    # 実行中：青
    "queued": "color:#8b93a1",     # 待機中：グレー
}


def status_html(status) -> str:
    style = JOB_STATUS_STYLE.get(status or "")
    if style:
        return f"<span style='{style};font-weight:bold'>{esc(status)}</span>"
    return esc(status)


def usage_html(job) -> str:
    """ジョブの usage をメーターで出す。メーターは「直近の呼び出し」基準で、

    上限（max／budget）は1回ごとの値。ジョブ合計は別行に参考表示する。
    thinking の内訳はサーバーが usage に含めて返す場合だけ分かる。返らない場合は
    出力トークンで代替表示する（内訳は捏造しない）。
    """
    raw = job.get("usage") or ""
    if not raw:
        return ""
    try:
        u = json.loads(raw)
    except ValueError:
        return ""
    if not u.get("calls"):
        return ""
    budget = llm.reasoning_budget()
    mx = u.get("last_max_tokens")
    calls = u["calls"]
    # メーターは「直近の呼び出し」基準：上限（max／budget）は1回ごとの値なので、
    # ジョブ合計と並べると上限超過に見えてしまう。合計は別記する。
    last_rt = u.get("last_reasoning_tokens")
    last_comp = u.get("last_completion_tokens")
    if not isinstance(last_rt, int) and not isinstance(last_comp, int):
        # 旧形式（last_* なし）：合計しか分からないので上限とは並べない
        comp = u.get("completion_tokens")
        if not isinstance(comp, int):
            return ""
        return (f"<div class='usage'>output: 合計 {comp} tokens"
                f" ／ 入力 合計 {u.get('prompt_tokens', '―')} tokens"
                f"・API呼び出し {calls}回</div>")
    if isinstance(last_rt, int):
        main = f"thinking: 直近 {last_rt} of budget {budget if budget > 0 else '―'} (max {mx if mx else '―'}) tokens"
        pct = (last_rt / budget * 100) if budget > 0 else ((last_rt / mx * 100) if mx else 0)
    else:
        main = f"output: 直近 {last_comp} (max {mx if mx else '―'}) tokens（thinking 内訳はサーバー未提供）"
        pct = (last_comp / mx * 100) if mx else 0
    pct = max(0.0, min(100.0, pct))
    html_out = (f"<div class='usage'>{esc(main)} ／ 入力： 直近 {u.get('last_prompt_tokens', '―')} tokens</div>"
                f"<div class='meter'><div style='width:{pct:.0f}%'></div></div>")
    if calls > 1:
        html_out += (f"<div class='usage'>ジョブ合計： output {u.get('completion_tokens', '―')}"
                     f" ／ 入力 {u.get('prompt_tokens', '―')} tokens"
                     f"・API呼び出し {calls}回（1回最大 output {u.get('peak_completion_tokens', '―')}）</div>")
    return html_out


def _job_payload(j) -> dict:
    try:
        return json.loads(j["payload"] or "{}")
    except (ValueError, TypeError):
        return {}


def _job_label(j) -> str:
    """ジョブ履歴・現在の作業に出す工程名。

    履歴専用の種別（regen_state）も日本語で出す。search_term は用語検索と
    キャラクター検索の両方に使われるので、payload の mode で表示名を分ける。
    """
    if j["kind"] == "search_term":
        return "キャラクター検索" if _job_payload(j).get("mode") == "character" else "用語検索"
    return ALL_JOB_LABELS.get(j["kind"], j["kind"])


def _job_scope(j, by_id) -> str:
    """ジョブの対象範囲の説明（第○章／第○〜○章／第○章以降／全章）。履歴表示用。"""
    payload = _job_payload(j)
    cid = payload.get("chapter_id")
    if cid and cid in by_id:
        return f"第{by_id[cid]['number']}章"
    if j["kind"] == "range_generate":
        lo, hi = payload.get("from"), payload.get("to")
        if lo and hi:
            return f"第{lo}〜{hi}章" + ("・作り直し" if payload.get("redo") else "")
    if j["kind"] == "expand_plans" and payload.get("from_number"):
        return f"第{payload['from_number']}章以降"
    if j["kind"] in ("generate_chapters", "generate_thread", "revise_all",
                     "expand_plans", "outline"):
        return "全章"
    return ""


def _job_targets_chapter(j, ch) -> bool:
    """そのジョブがその章を処理対象に含むか（再生成表記の判定用）。"""
    payload = _job_payload(j)
    if payload.get("chapter_id") == ch["id"]:
        return True
    if j["kind"] == "range_generate":
        return int(payload.get("from") or 0) <= ch["number"] <= int(payload.get("to") or 0)
    if j["kind"] == "expand_plans":
        return ch["number"] >= max(int(payload.get("from_number") or 1), 1)
    if j["kind"] in ("generate_chapters", "generate_thread", "revise_all"):
        return ch["number"] >= 1
    return False


def _jobs_html(w, jobs) -> str:
    """作品ページのジョブ一覧フラグメント（ページ本体と live.json で共用）。"""
    now_ts = time.time()
    by_id = {c["id"]: c for c in db.q("SELECT id, number FROM chapters WHERE work_id=?", (w["id"],))}
    rows = ""
    for j in jobs:
        if j["status"] == "running":
            dur = f"（実行中・経過 {fmt_dur(now_ts - j['created_at'])}）"
            if j["kind"] == "revise_all" and w["stage"] == "wait_model":
                dur += " モデル切替待ちです：XeStrata 側でモデルを切り替えると自動で始まります（この間 running のままが正常です）"
        elif j["status"] == "queued":
            dur = "（待機中）"
        elif j["status"] in ("done", "failed", "cancelled"):
            dur = f"（所要 {fmt_dur(j['updated_at'] - j['created_at'])}）"
        else:
            dur = ""
        scope = _job_scope(j, by_id)
        rows += (
            f"<div>#{j['id']} {esc(_job_label(j))}"
            f"{('（' + scope + '）') if scope else ''} ― {status_html(j['status'])} {dur} {esc(j['error'])}"
            + (f" <form method='post' action='/jobs/{j['id']}/cancel' style='display:inline'><button>取消</button></form>"
               if j["status"] in ("queued", "running") else "") + "</div>"
            + usage_html(j))
        if j["status"] == "running":
            ph = _phase_text(w["id"])
            if ph:
                rows += f"<div style='color:#7fd4a8;font-weight:600'>{esc(ph)}</div>"
    return rows or "<p>なし</p>"


def _peek_text(work, ch):
    """止まった場所のちら見せ用テキスト（生成途中→異常終了ログ→保存済み本文の順）。

    戻り値は (ラベル, 本文, 異常終了ログの成果物ID or None)。
    """
    if ch is None:
        return "", "", None
    body, _t = pipeline.read_partial(work, ch)
    if body:
        return "生成途中の本文（末尾）", body, None
    log = pipeline.latest_artifact(work["id"], ch["id"], "log")
    if log:
        return "異常終了時用の確認出力（末尾）", pipeline.read_text(log["path"]), log["id"]
    art = (pipeline.latest_artifact(work["id"], ch["id"], "final")
           or pipeline.latest_artifact(work["id"], ch["id"], "draft"))
    if art:
        return "保存済みの本文（末尾）", pipeline.read_text(art["path"]), None
    return "", "", None


def _work_progress_text(w, chapters) -> str:
    """現在の進み具合を1行で表す（概要・本文・2次修正がどこまで作成済みか）。

    章番号が1から連続していれば「第X章まで」、欠けがあれば「Y章分」と
    数え方を変え、実態と違う「まで」表記にならないようにする。第0章
    （読み込んだ文書）は生成対象ではないので数に入れない。
    """
    gen = [c for c in chapters if c["number"] >= 1]
    if not gen:
        return "現在：章がまだありません。"

    def upto(nums):
        s = set(nums)
        if not s:
            return "未作成"
        m = 0
        while m + 1 in s:
            m += 1
        if s == set(range(1, m + 1)):
            return f"第{m}章まで作成済み"
        return f"{len(s)}章分作成済み"

    outlines = [c["number"] for c in gen if (c["outline"] or "").strip()]
    drafts, finals = [], []
    for c in gen:
        if pipeline.latest_artifact(w["id"], c["id"], "final"):
            finals.append(c["number"])
            drafts.append(c["number"])
        elif pipeline.latest_artifact(w["id"], c["id"], "draft"):
            drafts.append(c["number"])
    return (f"現在：概要 {upto(outlines)}・本文 {upto(drafts)}・"
            f"2次修正 {upto(finals)}（全{len(gen)}章）")


def _current_work_html(w) -> str:
    """「現在の作業」パネル：実行中／停止した工程と、本文の途中経過をちら見せする。"""
    jobs = db.q("SELECT * FROM jobs WHERE work_id=? ORDER BY id DESC LIMIT 5", (w["id"],))
    if not jobs:
        return "<p>まだ工程は実行されていません。</p>"
    chapters = db.q("SELECT * FROM chapters WHERE work_id=?", (w["id"],))

    def job_chapter(j):
        try:
            payload = json.loads(j.get("payload") or "{}")
        except ValueError:
            payload = {}
        cid = payload.get("chapter_id")
        if cid:
            return next((c for c in chapters if c["id"] == cid), None)
        if db.get_live("live:work_id", "") == str(w["id"]):
            num = db.get_live("live:chapter", "")
            if num.isdigit():
                return next((c for c in chapters if c["number"] == int(num)), None)
        return None

    def peek_html(j, ch):
        label, text, log_id = _peek_text(w, ch)
        if not text:
            return ""
        tail = text[-1200:]
        note = "（末尾1,200字を表示）" if len(text) > 1200 else ""
        del_btn = ""
        if log_id:
            del_btn = (f" <form method='post' action='/artifacts/{log_id}/delete' style='display:inline'>"
                       "<button>この異常終了ログを削除</button></form>")
        return (f"<p style='margin:.6em 0 .3em'>{esc(label)}{note}{del_btn}</p>"
                f"<pre style='max-height:15em;overflow:auto'>{esc(tail)}</pre>")

    active = next((j for j in jobs if j["status"] in ("queued", "running")), None)
    j = active or jobs[0]
    ch = job_chapter(j)
    label = _job_label(j)
    if j["kind"] == "range_generate":
        scope = _job_scope(j, {c["id"]: c for c in chapters})
        if scope:
            label += f"（{scope}）"
    ch_note = f"第{ch['number']}章" if ch else ""
    if active:
        if active["status"] == "queued":
            head = f"<p>待機中：{esc(label)}{('（' + ch_note + '）') if ch_note else ''} の開始待ちです。</p>"
        else:
            dur = fmt_dur(time.time() - j["created_at"])
            live_label = db.get_live("live:label", "") if db.get_live("live:work_id", "") == str(w["id"]) else ""
            head = (f"<p><b style='color:#b97d1a'>● 作業中</b>：{esc(label)}"
                    f"{('（' + ch_note + ('・' + esc(live_label) if live_label else '') + '）') if ch_note else ''}"
                    f" ― 開始から {dur}</p>")
            ph = _phase_text(w["id"])
            if ph:
                head += f"<p style='color:#2e7d32'><b>いま：{esc(ph)}</b></p>"
        return head + peek_html(j, ch)
    # 実行中でないときは、直近ジョブの成否を作品の状態として出し続けず、
    # 「現在の進み具合」＋「最後に実行した結果」を出す（1回のエラーで
    # 作品がエラーのままに見える、というユーザー指摘への対応）。
    prog = _work_progress_text(w, chapters)
    when = _fmt_ts(j["updated_at"])
    if j["status"] == "done":
        return (f"<p>{prog}</p>"
                f"<p class='muted'>最後に実行した結果：「{esc(label)}」は完了しています"
                f"{('（' + when + '）') if when else ''}。</p>")
    if j["status"] == "cancelled":
        head = (f"<p>{prog}</p>"
                f"<p class='muted'>最後に実行した結果：「{esc(label)}」"
                f"{('（' + ch_note + '）') if ch_note else ''}は停止ボタンで中断されました"
                f"{('（' + when + '）') if when else ''}。止まった場所は下の本文で確認できます。</p>")
        return head + peek_html(j, ch)
    head = (f"<p>{prog}</p>"
            f"<p class='muted'>最後に実行した結果：「{esc(label)}」"
            f"{('（' + ch_note + '）') if ch_note else ''}はエラー終了しました"
            f"{('（' + when + '）') if when else ''}。"
            f"<br>{esc((j['error'] or '')[:200])}</p>")
    return head + peek_html(j, ch)


def _work_head_html(w) -> str:
    """作品ページ冒頭の状態・モデル表示フラグメント。"""
    draft_model = db.get_setting(f"work:{w['id']}:draft_model", "")
    revise_model = db.get_setting(f"work:{w['id']}:revise_model", "")
    return (f"<p>状態：{esc(STAGE_LABEL.get(_display_stage(w), _display_stage(w)))}</p>"
            f"<p class='steps'>工程：{' ⇒ '.join(FLOW_STEPS)}</p>"
            f"<p>{model_caption_html()}"
            f" ／ 1次出力モデル：{esc(draft_model) or '―'} ／ 2次修正モデル：{esc(revise_model) or '―'}</p>")


def _single_gen_html(w, sch) -> str:
    """単章パネルの生成欄フラグメント（ページ本体と live.json で共用）。"""
    if sch is None:
        return "<p>まだ生成されていません。上の指示を送ると、概要作成から生成まで一括で進みます。</p>"
    s_final = pipeline.latest_artifact(w["id"], sch["id"], "final")
    s_draft = pipeline.latest_artifact(w["id"], sch["id"], "draft")
    s_body_art = s_final or s_draft
    s_think = pipeline.latest_artifact(w["id"], sch["id"], "think")
    sp_body, sp_think = pipeline.read_partial(w, sch)
    if sp_body is not None and sch["status"] in ("generating", "revising"):
        gen_inner = (f"<p>生成中（逐次表示）：本文 {len(sp_body):,}字 ／ Think {len(sp_think or ''):,}字</p>"
                     f"<pre>{esc(sp_body)}</pre>")
        if sp_think:
            gen_inner += (f"<details><summary>Think（生成中・逐次）</summary>"
                          f"<pre>{esc(sp_think)}</pre></details>")
        return gen_inner
    if s_body_art:
        gen_inner = f"<pre>{esc(pipeline.read_text(s_body_art['path']))}</pre>"
        if s_think:
            gen_inner += (f"<details><summary>Think（思考過程）</summary>"
                          f"<pre>{esc(pipeline.read_text(s_think['path']))}</pre></details>")
        return gen_inner
    return "<p>まだ生成されていません。上の指示を送ると生成が始まります。</p>"


def _chapter_live_html(w, ch) -> str:
    """章ページの生成中（逐次表示）カード。生成中でなければ空文字。"""
    partial_body, partial_think = pipeline.read_partial(w, ch)
    if partial_body is None or ch["status"] not in ("generating", "revising"):
        return ""
    live_think = (f"<details><summary>Think（生成中・逐次）</summary><pre>{esc(partial_think)}</pre></details>"
                  if partial_think else "")
    regen = (pipeline.latest_artifact(w["id"], ch["id"], "final")
             or pipeline.latest_artifact(w["id"], ch["id"], "draft"))
    return (f"<div class='card' style='border:2px solid #e8b34b'><h2>生成中（逐次表示）{'※再生成' if regen else ''}</h2>"
            f"<p>本文 {len(partial_body):,}字 ／ Think {len(partial_think or ''):,}字"
            "（このページは自動更新されます。ブラウザを閉じても生成は続きます）</p>"
            f"<pre>{esc(partial_body)}</pre>{live_think}</div>")


def _chapter_jobs_html(jobs, by_id=None) -> str:
    """章ページの再生成系ジョブ一覧フラグメント。対象章が分かるよう範囲も出す。"""
    by_id = by_id or {}
    out = ""
    for j in jobs:
        scope = _job_scope(j, by_id)
        out += (f"<div>#{j['id']} {CHAPTER_JOB_LABELS.get(j['kind'], j['kind'])}"
                f"{('（' + scope + '）') if scope else ''} ― "
                f"{status_html(j['status'])} {esc(j['error'])}</div>" + usage_html(j))
        if j["status"] == "running":
            ph = _phase_text(j["work_id"])
            if ph:
                out += f"<div style='color:#7fd4a8;font-weight:600'>{esc(ph)}</div>"
    return out


def _fmt_ts(ts):
    """成果物の作成時刻（epoch秒）を日本時間の 'YYYY-MM-DD HH:MM' で返す。"""
    try:
        return datetime.fromtimestamp(float(ts), timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


def _num_row(label, name, value, note=""):
    return (f"<div class='row'>{label}<input type='text' name='{name}' value='{esc(value)}' "
            f"style='width:10em' oninput='HCheck()'> {esc(note)}</div>")


